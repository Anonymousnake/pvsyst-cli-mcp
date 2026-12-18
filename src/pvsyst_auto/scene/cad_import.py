"""Pure-stdlib .pvc (COLLADA 1.4.1 / PVcase) parser, 3D shading builder, and CAD workflow router."""
from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from pvsyst_auto.project.paths import safe_filename
from pvsyst_auto.scene._cad_coverage import (
    CadCoverage,
    check_obstacle_capacity,
    merge_obstacles,
    pvc_obstacle_mesh,
)
from pvsyst_auto.scene._pvc_capacity import _infer_grid_counts, pvc_capacity
from pvsyst_auto.scene.author import MAX_OBSTACLES
from pvsyst_auto.scene.dxf_import import (
    downsample_xyz_points,
    normalize_dxf_layers,
    parse_ascii_dxf,
    read_bounded_cad_bytes,
)
from pvsyst_auto.scene.exclusions import MAX_EXCLUSION_ZONES
from pvsyst_auto.scene.pvc_clustering import (
    MAX_PVC_ORIENTATION_TOLERANCE_DEG,
    MIN_PVC_ORIENTATION_TOLERANCE_DEG,
    circular_azimuth_diff_deg,
    cluster_fixed_pvc_orientations,
    estimate_pvc_pitch as _estimate_pvc_pitch,
    filter_pvc_subset,
    normalize_azimuth_deg,
)
from pvsyst_auto.scene.reader import build_ground_3d_shading
from pvsyst_auto.scene.terrain import build_terrain_mesh
from pvsyst_auto.scene.tracker_layout import build_tracker_3d_shading
from pvsyst_auto.validation import SYNTH_VERSION, finite_number as _finite
from pvsyst_auto.validation import is_finite_number as _is_number

from pvsyst_auto.scene._cad_pvc_parser import (
    COLLADA_141_NS, MAX_CAD_TABLES, MAX_PVC_NODE_DEPTH, MAX_PVC_INSTANCES,
    MAX_PVC_TERRAIN_POINTS, _EPS, _TERRAIN_RE, _sub, _dot, _cross, _norm, _clamp,
    _mat_flip_xy, _mat_identity, _mat_mul, _mat_rotate, _mat_apply, _parse_pvc_geometries,
    _pvc_module_params, _extract_top_quad, _fixed_table_from_pvc, _tracker_table_from_pvc,
    parse_pvc_141 as _parse_pvc_141,
)


def parse_pvc_141(
    workspace: Path, pvc_name: str, *, pvc_subset: str | None = None,
    coordinate_system: str = "gis_enu", site_latitude: float | None = None,
) -> dict[str, Any]:
    return _parse_pvc_141(
        workspace, pvc_name, pvc_subset=pvc_subset, coordinate_system=coordinate_system, site_latitude=site_latitude,
        _max_node_depth=MAX_PVC_NODE_DEPTH, _max_instances=MAX_PVC_INSTANCES, _max_terrain_points=MAX_PVC_TERRAIN_POINTS,
    )


def build_pvc_3d_shading(parsed: dict[str, Any], *, module_name: str, obstacles: list[dict[str, Any]] | None = None,
                         terrain_mesh: Any = None, electrical_shading: Any = None, series_modules: int | None = None,
                         is_half_cut: bool = False, version: str = SYNTH_VERSION) -> list[str]:
    """Build native PVsyst pvShading lines directly from a parsed .pvc 1.4.1 scene."""
    if parsed["scene_kind"] == "mixed":
        raise ValueError("Mixed fixed + tracker .pvc scenes are not supported in a single utility variant")
    rep, tables = parsed["module_spec"], parsed["tables"]
    if parsed["scene_kind"] == "fixed":
        return build_ground_3d_shading(
            tables, module_name=module_name, module_width_m=rep["module_width_m"], module_length_m=rep["module_length_m"],
            module_orient=rep["module_orient"], spacing_x_m=rep["spacing_x_m"], spacing_y_m=rep["spacing_y_m"],
            obstacles=obstacles, terrain_mesh=terrain_mesh, electrical_shading=electrical_shading,
            series_modules=series_modules, is_half_cut=is_half_cut, version=version,
        )
    lines, _ = build_tracker_3d_shading(
        tables, module_name=module_name, module_width_m=rep["module_width_m"], module_length_m=rep["module_length_m"],
        module_orient=rep["module_orient"], spacing_x_m=rep["spacing_x_m"], spacing_y_m=rep["spacing_y_m"],
        ground_clearance_m=0.0, obstacles=obstacles,
        terrain_mesh=terrain_mesh, terrain_opts={"drape_tables": False},
        electrical_shading=electrical_shading, series_modules=series_modules, is_half_cut=is_half_cut, version=version,
    )
    return lines


def validate_cad_ground_layout(layout: dict, scope: str, mode: str, bad: Any) -> None:
    """Validate pvc_name / dxf_name / dxf_layers / dxf_unit_scale on ground_layout."""
    pvc_name, dxf_name = layout.get("pvc_name"), layout.get("dxf_name")
    if pvc_name is not None and dxf_name is not None:
        bad("ground_layout.dxf_name", "pvc_name and dxf_name are mutually exclusive")
    for key, val, ext in (("pvc_name", pvc_name, ".pvc"), ("dxf_name", dxf_name, ".dxf")):
        if val is None:
            continue
        if not isinstance(val, str):
            bad(f"ground_layout.{key}", f"{key} must be a UserData {ext} filename")
        else:
            try:
                safe_filename(val, ext)
            except ValueError as exc:
                bad(f"ground_layout.{key}", str(exc))
        if key == "pvc_name" and scope == "ground_dome":
            bad("ground_layout.pvc_name", "pvc_name is supported for scope='ground_sheds' or 'ground_tracker'")
        if layout.get("model_mode") == "unlimited":
            bad("ground_layout.model_mode", f"{key} requires 3D layout (omit model_mode or set model_mode='3d')")
        for conflict in ("site_polygon", "sub_orientations"):
            if layout.get(conflict) is not None:
                suffix = "supplies the boundary polygon and " if key == "dxf_name" else ""
                bad(f"ground_layout.{conflict}", f"{key} {suffix}cannot be combined with {conflict}")
    if pvc_name is not None and layout.get("exclusion_zones"):
        bad("ground_layout.exclusion_zones", "pvc_name supplies pre-placed PV tables and cannot be combined with exclusion_zones")
    if layout.get("dxf_layers") is not None:
        if dxf_name is None:
            bad("ground_layout.dxf_layers", "dxf_layers requires ground_layout.dxf_name")
        else:
            try:
                normalize_dxf_layers(layout["dxf_layers"])
            except ValueError as exc:
                bad("ground_layout.dxf_layers", exc)
    if layout.get("dxf_unit_scale") is not None:
        val = layout["dxf_unit_scale"]
        if dxf_name is None:
            bad("ground_layout.dxf_unit_scale", "dxf_unit_scale requires ground_layout.dxf_name")
        elif not _is_number(val) or float(val) <= 0:
            bad("ground_layout.dxf_unit_scale", "dxf_unit_scale must be a positive finite number")
    pvc_subset = layout.get("pvc_subset")
    if pvc_subset is not None:
        if pvc_name is None:
            bad("ground_layout.pvc_subset", "pvc_subset requires ground_layout.pvc_name")
        elif pvc_subset not in ("fixed", "tracker"):
            bad("ground_layout.pvc_subset", "pvc_subset must be 'fixed' or 'tracker'")
        elif pvc_subset == "fixed" and scope != "ground_sheds":
            bad("ground_layout.pvc_subset", "pvc_subset='fixed' requires scope='ground_sheds'")
        elif pvc_subset == "tracker" and scope != "ground_tracker":
            bad("ground_layout.pvc_subset", "pvc_subset='tracker' requires scope='ground_tracker'")
    pvc_cs = layout.get("pvc_coordinate_system")
    if pvc_cs is not None:
        if pvc_name is None:
            bad("ground_layout.pvc_coordinate_system", "pvc_coordinate_system requires ground_layout.pvc_name")
        elif pvc_cs not in ("gis_enu", "pvsyst"):
            bad("ground_layout.pvc_coordinate_system", "pvc_coordinate_system must be 'gis_enu' or 'pvsyst'")
    tol = layout.get("pvc_orientation_tolerance_deg")
    if tol is not None:
        if pvc_name is None:
            bad("ground_layout.pvc_orientation_tolerance_deg", "pvc_orientation_tolerance_deg requires ground_layout.pvc_name")
        elif scope != "ground_sheds":
            bad("ground_layout.pvc_orientation_tolerance_deg", "pvc_orientation_tolerance_deg is only supported for scope='ground_sheds' fixed tables")
        elif pvc_subset == "tracker":
            bad("ground_layout.pvc_orientation_tolerance_deg", "pvc_orientation_tolerance_deg cannot be combined with pvc_subset='tracker'")
        elif not _is_number(tol) or not (MIN_PVC_ORIENTATION_TOLERANCE_DEG <= float(tol) <= MAX_PVC_ORIENTATION_TOLERANCE_DEG):
            bad(
                "ground_layout.pvc_orientation_tolerance_deg",
                f"pvc_orientation_tolerance_deg must lie in {MIN_PVC_ORIENTATION_TOLERANCE_DEG}..{MAX_PVC_ORIENTATION_TOLERANCE_DEG} degrees",
            )


def _merge_obstacles(cad_obs: list[dict[str, Any]], user_obs: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
    return merge_obstacles(cad_obs, user_obs)


def _merge_exclusion_zones(
    cad_ex: list[list[list[float]]],
    user_ex: list[list[list[float]]] | None,
) -> list[list[list[float]]] | None:
    if not cad_ex and not user_ex:
        return None
    merged = [*cad_ex, *(user_ex or ())]
    if len(merged) > MAX_EXCLUSION_ZONES:
        raise ValueError(
            f"Combined DXF ({len(cad_ex)}) and inline ({len(user_ex or ())}) exclusion zones "
            f"({len(merged)}) exceed the maximum of {MAX_EXCLUSION_ZONES}"
        )
    return merged


def resolve_cad_synthesis_inputs(
    store: Any, *, field_type: str, pvc_name: str | None, dxf_name: str | None, dxf_layers: dict[str, Any] | None,
    dxf_unit_scale: float | None, tilt_deg: float, azimuth_deg: float, axis_azimuth_deg: float, pitch_m: float,
    tilt_explicit: bool, azimuth_explicit: bool, obstacles: list[dict[str, Any]] | None,
    exclusion_zones: list[list[list[float]]] | None = None, terrain: dict[str, Any] | None = None,
    module_name: str, electrical_shading: Any = None, series_modules: int | None = None,
    series_modules_by_orientation: dict[int, int] | None = None, is_half_cut: bool = False,
    version: str = "", pvc_subset: str | None = None, pvc_orientation_tolerance_deg: float | None = None,
    pvc_coordinate_system: str | None = None, site_latitude: float | None = None,
    pan_dimensions_m: tuple[float, float] | None = None,
) -> dict[str, Any]:
    """Resolve .pvc 1.4.1 or ASCII .dxf inputs for synthesize_utility_project."""
    ws = getattr(getattr(store, "components", None), "workspace", None)
    if ws is None:
        raise ValueError("CAD import requires a workspace-backed store")
    if dxf_name is not None:
        parsed = parse_ascii_dxf(ws, dxf_name, dxf_layers=dxf_layers, unit_scale=dxf_unit_scale)
        eff_terrain = terrain if terrain is not None else (
            {"name": f"DXF_{Path(dxf_name).stem}"[:40], "points": parsed["terrain_points"], "drape_tables": True, "follow_slope": True}
            if len(parsed["terrain_points"]) >= 3 else None
        )
        return {
            "mode": "dxf", "site_polygon": parsed["site_polygon"],
            "exclusion_zones": _merge_exclusion_zones(parsed["exclusion_zones"], exclusion_zones),
            "obstacles": _merge_obstacles(parsed["obstacles"], obstacles), "terrain": eff_terrain,
            "cad_summary": {k: parsed[k] for k in ("format", "file_name", "unit_scale", "insunits_code", "layers", "site_area_m2", "boundary_simplified", "bounds_m", "cad_coverage")}
            | {"exclusion_zone_count": len(parsed["exclusion_zones"]), "obstacle_count": len(parsed["obstacles"]), "terrain_point_count": len(parsed["terrain_points"])},
        }

    assert pvc_name is not None
    if exclusion_zones:
        raise ValueError("pvc_name supplies pre-placed PV tables and cannot be combined with exclusion_zones")
    parsed = parse_pvc_141(ws, pvc_name, pvc_subset=pvc_subset, coordinate_system=pvc_coordinate_system or "gis_enu", site_latitude=site_latitude)
    if parsed["scene_kind"] == "mixed":
        raise ValueError(
            f"{pvc_name} mixes fixed tables and trackers; pass ground_layout.pvc_subset='fixed' or 'tracker', "
            "or split into separate fixed and tracker .pvc files"
        )
    if parsed["scene_kind"] == "fixed" and field_type != "RegularSheds":
        raise ValueError(f"{pvc_name} contains fixed PV tables and requires scope='ground_sheds'")
    if parsed["scene_kind"] == "tracker" and field_type != "TrackHorizNSAxis":
        raise ValueError(f"{pvc_name} contains single-axis trackers and requires scope='ground_tracker'")

    pvc_clusters: list[dict[str, Any]] | None = None
    if pvc_orientation_tolerance_deg is not None:
        if parsed["scene_kind"] != "fixed":
            raise ValueError("pvc_orientation_tolerance_deg is only supported for fixed .pvc tables")
        tagged_tables, pvc_clusters = cluster_fixed_pvc_orientations(parsed["tables"], pvc_orientation_tolerance_deg, is_south=(parsed.get("hemisphere") == "south"))
        if series_modules_by_orientation:
            for tbl in tagged_tables:
                if (sm := series_modules_by_orientation.get(int(tbl.get("orientation_id") or 1))) is not None:
                    tbl["series_modules"] = sm
        parsed = {**parsed, "tables": tagged_tables}

    if pan_dimensions_m:
        parsed.update(pvc_capacity(parsed["tables"], pan_dimensions_m))
        for cluster in pvc_clusters or ():
            members = [t for t in parsed["tables"] if t["orientation_id"] == cluster["orientation_id"]]
            cluster.update(pvc_capacity(members, pan_dimensions_m))
        if parsed.get("slot_diagnostic"):
            parsed["warnings"].append(parsed["slot_diagnostic"])

    eff_tilt, eff_azim, eff_axis = tilt_deg, azimuth_deg, axis_azimuth_deg
    if parsed["scene_kind"] == "fixed":
        if pvc_clusters is not None and len(pvc_clusters) > 1:
            eff_tilt = float(pvc_clusters[0]["tilt_deg"])
            eff_azim = float(pvc_clusters[0]["azimuth_deg"])
        else:
            dom_t = float(pvc_clusters[0]["tilt_deg"]) if pvc_clusters else parsed["dominant_tilt_deg"]
            dom_a = float(pvc_clusters[0]["azimuth_deg"]) if pvc_clusters else parsed["dominant_azimuth_deg"]
            if tilt_explicit and abs(tilt_deg - dom_t) > 5.0:
                raise ValueError(f"spec.tilt ({tilt_deg}°) differs from .pvc frame tilt ({dom_t}°) by > 5°")
            if azimuth_explicit and circular_azimuth_diff_deg(azimuth_deg, dom_a) > 5.0:
                raise ValueError(f"spec.azimuth ({azimuth_deg}°) differs from .pvc frame azimuth ({dom_a}°) by > 5°")
            eff_tilt = dom_t if not tilt_explicit else tilt_deg
            eff_azim = dom_a if not azimuth_explicit else azimuth_deg
    else:
        dom_ax = parsed["dominant_axis_azimuth_deg"]
        if azimuth_explicit and circular_azimuth_diff_deg(axis_azimuth_deg, dom_ax) > 5.0:
            raise ValueError(f"axis azimuth ({axis_azimuth_deg}°) differs from .pvc tracker axis ({dom_ax}°) by > 5°")
        if not azimuth_explicit:
            eff_axis = dom_ax

    eff_obs = _merge_obstacles(parsed["obstacles"], obstacles)
    eff_terrain_mesh = terrain_summary = None
    if terrain is not None:
        eff_terrain_mesh = build_terrain_mesh(terrain, workspace=ws)
        terrain_summary = eff_terrain_mesh.summary()
    elif parsed.get("terrain_triangles") and parsed.get("terrain_mesh_vertices"):
        from pvsyst_auto.scene.terrain import TerrainMesh
        eff_terrain_mesh = TerrainMesh(parsed["terrain_mesh_vertices"], parsed["terrain_triangles"], name=f"PVC_{Path(pvc_name).stem}"[:40])
        terrain_summary = eff_terrain_mesh.summary()
    elif len(parsed["terrain_points"]) >= 3:
        eff_terrain_mesh = build_terrain_mesh({"name": f"PVC_{Path(pvc_name).stem}"[:40], "points": parsed["terrain_points"], "drape_tables": False}, workspace=ws)
        terrain_summary = eff_terrain_mesh.summary()

    shading_lines = build_pvc_3d_shading(parsed, module_name=module_name, obstacles=eff_obs, terrain_mesh=eff_terrain_mesh,
                                         electrical_shading=electrical_shading, series_modules=series_modules, is_half_cut=is_half_cut, version=version)
    rep = parsed["module_spec"]
    chord_mod = rep["module_length_m"] if rep["module_orient"] == "moPortrait" else rep["module_width_m"]
    coll_w = round(rep["module_rows"] * chord_mod + max(0, rep["module_rows"] - 1) * rep["spacing_y_m"], 3)
    raw_pitch = parsed.get("pitch_estimate_m") or (pvc_clusters[0].get("pitch_estimate_m") if pvc_clusters else None)
    eff_pitch = raw_pitch if (raw_pitch is not None and raw_pitch > coll_w) else max(pitch_m, coll_w + 0.5)
    cad_summary = {k: parsed[k] for k in ("format", "file_name", "scene_kind", "unit_name", "unit_meter", "coordinate_system",
                                          "xy_rotated_180_to_pvsyst", "hemisphere", "table_count", "inferred_module_count",
                                          "collector_area_m2", "module_face_area_m2", "slot_basis", "available_slots", "bounds_m", "pitch_estimate_m", "module_spec", "cad_coverage")} | {
        "obstacle_count": len(parsed["obstacles"]), "terrain_point_count": len(parsed["terrain_points"]),
        "dominant_tilt_deg": eff_tilt if parsed["scene_kind"] == "fixed" else 0.0,
        "dominant_azimuth_deg": eff_azim if parsed["scene_kind"] == "fixed" else eff_axis, "warnings": list(parsed.get("warnings") or ())}
    if pvc_subset is not None:
        cad_summary.update(pvc_subset=pvc_subset, original_scene_kind=parsed.get("original_scene_kind"), filtered_out_table_count=parsed.get("filtered_out_table_count", 0))
    if pvc_clusters is not None:
        cad_summary.update(orientation_tolerance_deg=float(pvc_orientation_tolerance_deg), orientation_count=len(pvc_clusters), orientations=pvc_clusters)
    return {
        "mode": "pvc", "shading_lines": shading_lines, "tilt_deg": eff_tilt, "azimuth_deg": eff_azim, "axis_azimuth_deg": eff_axis,
        "pitch_m": max(eff_pitch, 0.2), "collector_width_m": coll_w, "shed_count": parsed["table_count"],
        "module_rows": rep["module_rows"], "module_columns": rep["module_columns"], "module_orient": rep["module_orient"],
        "obstacles": eff_obs, "min_phi_deg": parsed.get("min_phi_deg", -60.0), "max_phi_deg": parsed.get("max_phi_deg", 60.0),
        "terrain_summary": terrain_summary, "cad_summary": cad_summary, "first_table": parsed["tables"][0],
        **({"pvc_orientations": pvc_clusters} if pvc_clusters is not None else {}),
    }


def read_cad_scene_preview(components: Any, scene_name: str) -> dict[str, Any]:
    """Read UserData *.pvc (1.4.1) or ASCII *.dxf into structured preview metadata for read_house_pv_scene."""
    result: dict[str, Any] = {"status": "unsupported", "issues": [], "diagnostics": [], "required_inputs": [],
                              "source_verified": False, "imported": False, "native_consumption_verified": False}
    try:
        lower = scene_name.lower()
        if lower.endswith(".pvc"):
            parsed = parse_pvc_141(components.workspace, scene_name)
            scope = "ground_sheds" if parsed["scene_kind"] == "fixed" else ("ground_tracker" if parsed["scene_kind"] == "tracker" else None)
            pvc_warns = list(parsed.get("warnings") or ())
            result.update({
                "status": "ready", "format": "pvc_1.4.1", "scene_name": scene_name,
                "geometry": {k: parsed[k] for k in ("scene_kind", "table_count", "fixed_count", "tracker_count",
                                                    "inferred_module_count", "collector_area_m2", "module_face_area_m2", "slot_basis", "available_slots",
                                                    "obstacle_count", "terrain_point_count", "bounds_m", "unit_name", "unit_meter",
                                                    "module_spec", "pitch_estimate_m")}
                | ({k: parsed[k] for k in ("dominant_tilt_deg", "dominant_azimuth_deg") if k in parsed})
                | ({k: parsed[k] for k in ("dominant_axis_azimuth_deg", "min_phi_deg", "max_phi_deg") if k in parsed})
                | ({"available_subsets": ["fixed", "tracker"]} if parsed["scene_kind"] == "mixed" else {})
                | {"warnings": pvc_warns},
                "warnings": pvc_warns,
                "diagnostics": [*result["diagnostics"], *pvc_warns],
                "recommended_design_args": {**({"scope": scope} if scope else {}), "ground_layout": {"pvc_name": scene_name, "model_mode": "3d"}},
            })
        elif lower.endswith(".dxf"):
            parsed = parse_ascii_dxf(components.workspace, scene_name)
            result.update({
                "status": "ready", "format": "ascii_dxf", "scene_name": scene_name,
                "exclusion_zones": parsed["exclusion_zones"],
                "geometry": {
                    "site_area_m2": parsed["site_area_m2"], "boundary_vertices": len(parsed["site_polygon"]),
                    "boundary_simplified": parsed["boundary_simplified"],
                    "exclusion_zone_count": len(parsed["exclusion_zones"]),
                    "exclusion_zones": parsed["exclusion_zones"],
                    "obstacle_count": len(parsed["obstacles"]),
                    "terrain_point_count": len(parsed["terrain_points"]), "layers": parsed["layers"],
                    "entity_counts": parsed["entity_counts"], "unit_scale": parsed["unit_scale"],
                    "insunits_code": parsed["insunits_code"], "bounds_m": parsed["bounds_m"], "site_polygon": parsed["site_polygon"],
                },
                "recommended_design_args": {"scope": "ground_sheds", "ground_layout": {"dxf_name": scene_name, "model_mode": "3d"}},
            })
        else:
            raise ValueError("Unsupported CAD scene extension")
    except (ValueError, OSError, ET.ParseError, UnicodeError) as exc:
        result["issues"].append(str(exc))
        result["diagnostics"] = [{"code": "cad_read", "path": "scene_name", "message": str(exc)}]
    return result


def check_pvc_electrical_area(
    cad_meta: dict[str, Any] | None,
    utility_summary: dict[str, Any],
    electrical_modules: int,
    warnings: list[str],
) -> None:
    """Validate that electrical PV area fits inside imported .pvc collector area and warn if counts differ."""
    if not isinstance(cad_meta, dict) or cad_meta.get("format") != "pvc_1.4.1":
        return
    elec_mods = int(electrical_modules)
    mod_area = float(utility_summary["module_width_m"]) * float(utility_summary["module_length_m"])
    elec_area = round(elec_mods * mod_area, 2)
    cad_area = float(cad_meta["collector_area_m2"])
    if cad_meta.get("slot_basis") == "table_grid_counts" and elec_mods > cad_meta["available_slots"]:
        raise ValueError(f"Electrical modules ({elec_mods}) exceed .pvc collector area or grid slots ({cad_meta['available_slots']})")
    if elec_area > cad_area * 1.001:
        raise ValueError(
            f"Electrical module area ({elec_area:.2f} m2 for {elec_mods} modules) exceeds imported .pvc 3D collector area ({cad_area:.2f} m2)"
        )
    cad_meta["electrical_area_m2"] = elec_area
    cad_meta["area_utilization"] = util = round(elec_area / cad_area, 4) if cad_area > 0 else 0.0
    if util < 0.85:
        warnings.append(
            f"Imported .pvc collector area ({cad_area:.1f} m2) is significantly larger than subarray module area ({elec_area:.1f} m2, {util * 100:.1f}%); PVsystCLI may block simulation."
        )
    elif int(cad_meta["inferred_module_count"]) != elec_mods:
        warnings.append(
            f"Imported .pvc scene geometry suggests {cad_meta['inferred_module_count']} modules ({cad_area:.1f} m2) "
            f"while electrical sizing places {elec_mods} modules ({elec_area:.1f} m2)."
        )
    cad_orients = cad_meta.get("orientations")
    sub_orients = utility_summary.get("sub_orientations")
    if isinstance(cad_orients, list) and isinstance(sub_orients, list) and len(cad_orients) == len(sub_orients) >= 2:
        sub_by_id = {int(s["orientation_id"]): s for s in sub_orients}
        for cl in cad_orients:
            oid = int(cl["orientation_id"])
            if (sub := sub_by_id.get(oid)) is None:
                continue
            sub_area = round(int(sub["module_count"]) * mod_area, 2)
            cl_area = float(cl["collector_area_m2"])
            cl["electrical_area_m2"] = sub_area
            cl["area_utilization"] = round(sub_area / cl_area, 4) if cl_area > 0 else 0.0
            if sub_area > cl_area * 1.001:
                raise ValueError(
                    f".pvc orientation #{oid} ({cl['label']}) electrical module area ({sub_area:.2f} m2) "
                    f"exceeds its clustered 3D collector area ({cl_area:.2f} m2)"
                )

