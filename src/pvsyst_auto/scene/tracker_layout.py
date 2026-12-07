"""Polygon-clipped 3D single-axis tracker layout planner with integer-string row alignment."""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto._accel import require_rust_core
from pvsyst_auto.scene.author import obstacle_profiles
from pvsyst_auto.scene.exclusions import validate_exclusion_zones
from pvsyst_auto.scene.partition import (
    compute_table_partition_dims,
    normalize_electrical_shading,
    shading_header_kwargs,
)
from pvsyst_auto.scene.reader import (
    emit_shading_obstacles,
    polygon_area,
    pv_shading_header,
    validate_site_polygon,
)
from pvsyst_auto.validation import SEED_RECORD_VERSION, SYNTH_VERSION, finite_number as _finite


def tracker_columns_per_string(n_mod_serie: int | None, module_rows: int) -> int:
    """Return minimum columns along tracker axis yielding exact whole electrical strings."""
    if type(module_rows) is not int or module_rows < 1:
        raise ValueError("module_rows must be a strict positive integer")
    if n_mod_serie is None:
        return 1
    if type(n_mod_serie) is not int or n_mod_serie < 1:
        raise ValueError("n_mod_serie must be a strict positive integer")
    return n_mod_serie // math.gcd(n_mod_serie, module_rows)


def plan_tracker_polygon_layout(
    site_polygon: list[list[float]],
    *,
    axis_azimuth_deg: float = 0.0,
    pitch_ew_m: float,
    module_width_m: float,
    module_length_m: float,
    module_rows: int = 1,
    module_orientation: str = "portrait",
    spacing_x_m: float = 0.02,
    spacing_y_m: float = 0.02,
    setback_m: float = 0.0,
    ground_clearance_m: float = 1.5,
    max_table_columns: int | None = None,
    n_mod_serie: int | None = None,
    exclusion_zones: list[list[list[float]]] | None = None,
) -> dict[str, Any]:
    """Place N-S tracker tables inside a polygon, clipping each row to integer string multiples."""
    poly_world = validate_site_polygon(site_polygon)
    excl_world = validate_exclusion_zones(exclusion_zones)
    axis_azim = _finite(axis_azimuth_deg, "axis_azimuth_deg")
    pitch_ew = _finite(pitch_ew_m, "pitch_ew_m", positive=True)
    mw = _finite(module_width_m, "module_width_m", positive=True)
    ml = _finite(module_length_m, "module_length_m", positive=True)
    sx = _finite(spacing_x_m, "spacing_x_m", minimum=0.0)
    sy = _finite(spacing_y_m, "spacing_y_m", minimum=0.0)
    setback = _finite(setback_m, "setback_m", minimum=0.0)
    clearance = _finite(ground_clearance_m, "ground_clearance_m", minimum=0.0)
    if not -180.0 <= axis_azim <= 180.0:
        raise ValueError("axis_azimuth_deg must lie in -180..180")
    if module_orientation not in ("portrait", "landscape"):
        raise ValueError("module_orientation must be 'portrait' or 'landscape'")
    if max_table_columns is not None and (type(max_table_columns) is not int or max_table_columns < 1):
        raise ValueError("max_table_columns must be a positive integer")

    col_quantum = tracker_columns_per_string(n_mod_serie, module_rows)
    if max_table_columns is not None and max_table_columns < col_quantum:
        raise ValueError(
            f"max_table_columns ({max_table_columns}) is smaller than one whole string quantum ({col_quantum} columns)"
        )

    chord_mod, length_mod = (ml, mw) if module_orientation == "portrait" else (mw, ml)
    long_shed = module_rows * chord_mod + max(0, module_rows - 1) * sy
    if pitch_ew <= long_shed:
        raise ValueError(f"pitch_m ({pitch_ew:.3f} m) must exceed tracker chord width ({long_shed:.3f} m)")

    tables: list[dict[str, Any]] = []
    row_idx = 0
    rs = require_rust_core()
    rs_rows = rs.plan_tracker_polygon_layout_rs(
        poly_world, excl_world, axis_azim, pitch_ew, length_mod, sx,
        setback, long_shed, col_quantum, max_table_columns,
    )
    for r_i, t_i, fitted, span, wx, wy in rs_rows:
        row_idx = r_i
        mod_cnt = module_rows * fitted
        tables.append({
            "name": f"TrackerRow{r_i:02d}_T{t_i:02d}",
            "row_index": r_i,
            "module_rows": module_rows,
            "module_columns": fitted,
            "module_count": mod_cnt,
            "string_count": (mod_cnt // n_mod_serie) if n_mod_serie is not None else None,
            "long_shed_m": round(long_shed, 6),
            "larg_shed_m": round(span, 6),
            "origin_m": [round(wx, 6), round(wy, 6), round(clearance, 6)],
            "axis_azimuth_deg": axis_azim,
            "axis_tilt_deg": 0.0,
        })

    if not tables:
        raise ValueError(
            "No integer-string tracker tables fit inside site_polygon with the requested pitch_m, setback_m, and string length"
        )
    site_area = polygon_area(poly_world)
    total_modules = sum(int(t["module_count"]) for t in tables)
    total_strings = sum(int(t["string_count"]) for t in tables) if n_mod_serie is not None else None
    collector_area = sum(float(t["long_shed_m"]) * float(t["larg_shed_m"]) for t in tables)
    return {
        "tables": tables,
        "row_count": row_idx,
        "tracker_count": len(tables),
        "table_count": len(tables),
        "total_modules": total_modules,
        "total_strings": total_strings,
        "columns_per_string": col_quantum,
        "site_area_m2": round(site_area, 2),
        "collector_area_m2": round(collector_area, 2),
        "gcr": round(collector_area / site_area, 4) if site_area > 0.0 else 0.0,
        "chord_width_m": round(long_shed, 4),
        "exclusion_zone_count": len(excl_world),
        "exclusion_area_m2": round(sum(polygon_area(p) for p in excl_world), 2),
    }


def analyze_tracker_terrain_following(
    tables: list[dict[str, Any]],
    terrain_mesh: Any,
    *,
    pitch_m: float | None = None,
    max_axis_tilt_deg: float = 15.0,
) -> dict[str, Any]:
    """Compute east-west cross-slope anti-shading pitch metrics & slope-exceedance audit for 3D trackers."""
    rs_idx = getattr(terrain_mesh, "_rs_index", None)
    if not tables or terrain_mesh is None or rs_idx is None:
        return {"tracker_count": len(tables), "exceeding_axis_slope_count": 0, "max_abs_axis_tilt_deg": 0.0, "max_abs_cross_slope_deg": 0.0, "slope_shading_risk": "low"}
    chord_w = max(float(t.get("long_shed_m") or 2.2) for t in tables)
    est_pitch = float(pitch_m) if (pitch_m is not None and pitch_m > 0) else (chord_w * 2.5)
    rs = require_rust_core()
    rs_inp = [
        (float(t["origin_m"][0]), float(t["origin_m"][1]), float(t.get("axis_azimuth_deg", 0.0)), float(t.get("larg_shed_m") or 20.0))
        for t in tables
    ]
    exceed_cnt, max_ax, max_cross = rs.analyze_tracker_terrain_rs(rs_idx, rs_inp, est_pitch, max_axis_tilt_deg)
    # Horizontal pitch_m is already in XY plan; cross-slope beta increases slope distance to pitch/cos(beta)
    # and introduces a vertical inter-row step delta_z = pitch * tan(beta) that increases cross-slope shading!
    rad_c = math.radians(max_cross)
    slope_dist = est_pitch / max(0.1, math.cos(rad_c))
    vert_step = est_pitch * math.tan(rad_c)
    risk = "high" if max_cross >= 10.0 else ("moderate" if max_cross >= 5.0 else "low")
    return {
        "tracker_count": len(tables),
        "exceeding_axis_slope_count": exceed_cnt,
        "max_abs_axis_tilt_deg": round(max_ax, 3),
        "max_abs_cross_slope_deg": round(max_cross, 3),
        "nominal_horizontal_pitch_m": round(est_pitch, 3),
        "slope_plane_pitch_m": round(slope_dist, 3),
        "inter_row_vertical_step_m": round(vert_step, 3),
        "slope_shading_risk": risk,
    }


def drape_tracker_tables_on_terrain(
    tables: list[dict[str, Any]],
    terrain_mesh: Any,
    *,
    ground_clearance_m: float = 1.5,
    follow_slope: bool = True,
    max_axis_tilt_deg: float = 15.0,
    articulated_segments: int = 1,
    max_joint_angle_deg: float = 2.0,
    avoid_exceeding_slope: bool = False,
) -> list[dict[str, Any]]:
    """Drape tracker tables onto 3D DEM terrain with continuous articulated terrain-following & exact DC module conservation."""
    clearance = _finite(ground_clearance_m, "ground_clearance_m", minimum=0.0)
    max_tilt = _finite(max_axis_tilt_deg, "max_axis_tilt_deg", minimum=0.0, maximum=45.0)
    n_seg_req = max(1, min(8, int(articulated_segments)))
    joint_lim = _finite(max_joint_angle_deg, "max_joint_angle_deg", minimum=0.1, maximum=15.0)
    if not tables:
        return []
    rs_idx = getattr(terrain_mesh, "_rs_index", None)
    if rs_idx is None:
        raise ValueError("terrain_mesh must be a compiled TerrainMesh with a Rust spatial index")
    rs = require_rust_core()
    rs_in = [
        (
            float(t["origin_m"][0]), float(t["origin_m"][1]), float(t["larg_shed_m"]),
            float(t.get("axis_azimuth_deg", 0.0)), float(t.get("axis_tilt_deg", 0.0)),
            int(t.get("module_rows") or 1), int(t.get("module_columns") or 0), int(t.get("module_count") or 0),
        )
        for t in tables
    ]
    rs_out = rs.drape_tracker_tables_rs(
        rs_idx, rs_in, clearance, follow_slope, max_tilt, n_seg_req, joint_lim, avoid_exceeding_slope,
    )
    draped_rs: list[dict[str, Any]] = []
    for ((src_i, seg_i, seg_cnt, scols, smods), (sl, rx, ry, rz, atilt, rslope, jdeg, jz0, jz1, mclr), (gcol, sexc)) in rs_out:
        base = dict(tables[src_i])
        if seg_i > 0:
            base["name"] = f"{base.get('name', 'Tracker')}_S{seg_i}"
            base["segment_index"] = seg_i
            base["segment_count"] = seg_cnt
            base["larg_shed_m"] = round(sl, 6)
            if int(tables[src_i].get("module_columns") or 0) > 0:
                base["module_columns"] = scols
                base["module_count"] = smods
            elif int(tables[src_i].get("module_count") or 0) > 0:
                base["module_count"] = smods
            base["joint_angle_deg"] = round(jdeg, 3)
            base["joint_z_start_m"] = round(jz0, 4)
            base["joint_z_end_m"] = round(jz1, 4)
        base["origin_m"] = [round(rx, 6), round(ry, 6), round(rz, 6)]
        base["axis_tilt_deg"] = round(atilt, 3)
        base["raw_terrain_slope_deg"] = round(rslope, 3)
        base["min_clearance_m"] = round(mclr, 4)
        base["ground_collision"] = gcol
        base["slope_exceeded"] = sexc
        draped_rs.append(base)
    return draped_rs


def build_tracker_3d_shading(
    tables: list[dict[str, Any]],
    *,
    module_name: str,
    module_width_m: float,
    module_length_m: float,
    module_orient: str = "moPortrait",
    spacing_x_m: float = 0.02,
    spacing_y_m: float = 0.02,
    ground_clearance_m: float = 1.5,
    obstacles: list[dict[str, Any]] | None = None,
    terrain_mesh: Any = None,
    terrain_opts: dict[str, Any] | None = None,
    orientation_id: int = 1,
    electrical_shading: Any = None,
    series_modules: int | None = None,
    is_half_cut: bool = False,
    version: str = SYNTH_VERSION,
) -> tuple[list[str], dict[str, Any] | None]:
    """Emit PVObject_Ombrage=pvShading for variable-length 3D trackers + optional terrain/obstacles."""
    if not tables:
        raise ValueError("build_tracker_3d_shading requires at least one tracker table")
    cfg = normalize_electrical_shading(electrical_shading)
    clearance = _finite(ground_clearance_m, "ground_clearance_m", minimum=0.0)
    max_axis_tilt = _finite((terrain_opts or {}).get("max_axis_tilt_deg", 15.0), "max_axis_tilt_deg", minimum=0.0, maximum=45.0)
    parsed_obs = obstacle_profiles(obstacles) if obstacles else []
    drape = terrain_mesh is not None and bool((terrain_opts or {}).get("drape_tables", True))
    follow_slope = bool((terrain_opts or {}).get("follow_slope", True))
    art_seg = int((terrain_opts or {}).get("articulated_segments", 1))
    max_joint = float((terrain_opts or {}).get("max_joint_angle_deg", 2.0))
    avoid_slope = bool((terrain_opts or {}).get("avoid_exceeding_slope", False))
    if drape:
        work_tables = drape_tracker_tables_on_terrain(
            tables,
            terrain_mesh,
            ground_clearance_m=clearance,
            follow_slope=follow_slope,
            max_axis_tilt_deg=max_axis_tilt,
            articulated_segments=art_seg,
            max_joint_angle_deg=max_joint,
            avoid_exceeding_slope=avoid_slope,
        )
        if not work_tables:
            raise ValueError("All tracker tables exceeded max_axis_tilt_deg under avoid_exceeding_slope=True")
    else:
        work_tables = [dict(t) for t in tables]
    total_objs = len(work_tables) + len(parsed_obs) + (1 if terrain_mesh is not None else 0)
    lines = pv_shading_header("Finite 3D N-S tracker polygon shading scene", total_objs, **shading_header_kwargs(cfg))
    flags = "        Flags=$02208064" if terrain_mesh is not None else "        Flags=$02200074"
    tracker_summaries: list[dict[str, Any]] = []

    obj_idx = 0
    for idx_t, tbl in enumerate(work_tables, start=1):
        obj_idx += 1
        ox, oy, oz = [float(v) for v in tbl["origin_m"]]
        axis_az = float(tbl.get("axis_azimuth_deg", 0.0))
        axis_tilt = float(tbl.get("axis_tilt_deg", 0.0))
        tracker_summaries.append({
            "index": idx_t,
            "name": tbl["name"],
            "origin_m": [round(ox, 3), round(oy, 3), round(oz, 3)],
            "axis_tilt_deg": round(axis_tilt, 3),
            "module_columns": int(tbl["module_columns"]),
        })
        tbl_orient = str(tbl.get("module_orient") or module_orient)
        if cfg["mode"] == "partition":
            dx_mod, dy_mod, _, _ = compute_table_partition_dims(
                long_shed_m=float(tbl["long_shed_m"]),
                larg_shed_m=float(tbl["larg_shed_m"]),
                module_rows=int(tbl["module_rows"]),
                module_columns=int(tbl["module_columns"]),
                module_orient=tbl_orient,
                is_tracker=True,
                electrical_shading=cfg,
                series_modules=series_modules,
                is_half_cut=is_half_cut,
            )
        else:
            tbl_chord_mod = module_length_m if tbl_orient in ("moPortrait", "portrait") else module_width_m
            dx_mod = tbl_chord_mod + spacing_y_m
            dy_mod = float(tbl["larg_shed_m"])
        lines.extend([
            f"      PVObject_{obj_idx}=pvShdArrayTracking",
            f"        Comment={tbl['name']}",
            f"        Version={version}",
            flags,
            f"        NoObjCreated={obj_idx}",
            "        ColorTechn=$00FF0000",
            "        ColorSurf=$00FF9999",
            "        ColorBord=$00505050",
            f"        DOrigine={ox:.6f},{oy:.6f},{oz:.6f}",
            f"        DInclin={axis_tilt:.6f}",
            "        BaseSlope=0.000000",
            f"        DAzimut={axis_az:.6f}",
            "        Source=osPVsyst",
            "      NElemChamps=1",
            f"      NoOrient={orientation_id}",
            f"      PanneauPVName={module_name};{module_width_m:.3f};{module_length_m:.3f}",
            f"      ModSpacingX={spacing_x_m:.3f}",
            f"      ModSpacingY={spacing_y_m:.3f}",
            f"      NModInHeight={tbl['module_rows']}",
            f"      NModInWidth={tbl['module_columns']}",
            f"      ModuleOrient={tbl_orient}",
            f"      DXModule={dx_mod:.3f}",
            f"      DYModule={dy_mod:.3f}",
            f"        LongShed={tbl['long_shed_m']:.6f}",
            f"        LargShed={tbl['larg_shed_m']:.6f}",
            "        Cadre=0.000,0.000,0.000,0.000,",
            # TypeOrigine=7 anchors DOrigine at rectangle center, matching plan_tracker_polygon_layout.
            "        TypeOrigine=7",
            "        PitchNS=0.000",
            "        PitchEW=0.000",
            "        AxisOrig=2",
            "      End of PVObject pvShdArrayTracking",
        ])

    terrain_summary = None
    if terrain_mesh is not None:
        from pvsyst_auto.scene.terrain import emit_pvshd_ground
        obj_idx += 1
        lines.extend(emit_pvshd_ground(terrain_mesh, object_index=obj_idx, version=SEED_RECORD_VERSION))
        terrain_summary = {
            "terrain": terrain_mesh.summary(),
            "tracker_count": len(work_tables),
            "input_tracker_count": len(tables),
            "articulated_segments": art_seg,
            "terrain_following_audit": analyze_tracker_terrain_following(
                work_tables, terrain_mesh, pitch_m=(terrain_opts or {}).get("pitch_m"), max_axis_tilt_deg=max_axis_tilt,
            ),
            "trackers": tracker_summaries,
        }
    lines.extend(emit_shading_obstacles(parsed_obs, start_index=obj_idx + 1))
    return [*lines, "    End of ListeObjets", "  End of PVObject pvShading"], terrain_summary
