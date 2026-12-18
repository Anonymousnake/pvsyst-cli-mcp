"""Normalize preview geometry and evidence without inventing positions."""
from __future__ import annotations

import math
from pathlib import Path
from typing import Any
from pvsyst_auto.contracts.preview import (PreviewCoordinateAudit, PreviewMeshObstacle, PreviewScenePayload, PreviewStringAssignment)
from pvsyst_auto.scene.author import obstacle_profiles, _tree_proxy_mesh, _box_faces
from pvsyst_auto.scene.terrain import build_terrain_mesh
from pvsyst_auto.workflows._preview_interact import sanitize_table_meta


def _coords(values, size):
    if not isinstance(values, (list, tuple)) or len(values) != size or not all(
        type(v) in (float, int) and math.isfinite(v) for v in values
    ):
        raise ValueError(f"expected {size} finite coordinates")
    return tuple(values)


def preview_mesh(raw, index):
    if not isinstance(raw, dict):
        raise ValueError("obstacle must be an object")
    kind = raw.get("kind", raw.get("type", "mesh"))
    if not isinstance(kind, str):
        raise ValueError("expected obstacle kind")
    name = str(raw.get("name") or f"{kind}_{index + 1}")
    spec = dict(raw.get("spec") or raw)
    if "vertices" in raw or "triangles" in raw:
        geom = raw
    elif kind == "tree":
        origin = _coords(raw.get("origin_m"), 3)
        top, crown = _coords([raw.get("top_height_m"), raw.get("crown_diameter_m")], 2)
        trunk, diam, rot = _coords([raw.get("trunk_height_m", top/3),
                                    raw.get("trunk_diameter_m", crown/8), raw.get("rotation_deg", 0)], 3)
        if not 0 < trunk < top or min(diam, crown) <= 0:
            raise ValueError("invalid tree dimensions")
        verts, faces = _tree_proxy_mesh(origin, top, trunk, crown, diam, rot)
        geom = {"vertices": verts, "triangles": faces}
    elif kind in {"building", "wall"}:
        geom = obstacle_profiles([{**raw, "name": name}])[0]
    elif kind == "box" or "x" in raw or "x_m" in raw:
        x, y, z = _coords([raw.get("x", raw.get("x_m")), raw.get("y", raw.get("y_m")), raw.get("z", raw.get("z_m", 0))], 3)
        width, depth, height = _coords([raw.get("width_m", raw.get("w")), raw.get("depth_m", raw.get("d")), raw.get("height_m", raw.get("h"))], 3)
        if min(width, depth, height) <= 0:
            raise ValueError("invalid box dimensions")
        geom = {"vertices": [(x+dx*width/2, y+dy*depth/2, z+dz*height) for dz in (0, 1)
                             for dx, dy in ((-1,-1), (1,-1), (1,1), (-1,1))], "triangles": _box_faces()}
    else:
        raise ValueError("missing positioned geometry")
    verts = tuple(_coords(v, 3) for v in geom["vertices"])
    tris = tuple(tuple(f) for f in geom["triangles"])
    if not verts or not tris or any(len(f) != 3 or any(type(i) is not int or not 0 <= i < len(verts) for i in f) for f in tris):
        raise ValueError("missing or invalid triangle indices")
    axes = list(zip(*verts))
    bbox = _coords(raw["bbox"], 6) if "bbox" in raw else tuple(min(a) for a in axes) + tuple(max(a) for a in axes)
    meta = {k: spec[k] for k in ("start_m", "end_m", "height_m", "width_m", "length_m", "thickness_m", "top_height_m",
                                  "trunk_height_m", "trunk_diameter_m", "crown_diameter_m", "roof") if k in spec}
    for key in ("start_m", "end_m"):
        if key in meta:
            _coords(meta[key], 3)
    for key in ("width_m","length_m","height_m","thickness_m","trunk_height_m","trunk_diameter_m","top_height_m","crown_diameter_m"):
        if key in meta:
            _coords([meta[key]], 1)
    _coords([spec.get("rotation_deg", 0)], 1)
    return PreviewMeshObstacle(name, kind, verts, tris, _coords(spec["origin_m"], 3) if "origin_m" in spec else None,
                               rotation_deg=spec.get("rotation_deg", 0), bbox=bbox, meta=meta)


def mesh_collection(rows, skipped):
    result = []
    for index, raw in enumerate(rows or ()):
        try:
            result.append(preview_mesh(raw, index))
        except (ValueError, TypeError, KeyError, IndexError, OverflowError) as exc:
            skipped.append({"index": index, "name": raw.get("name") if isinstance(raw, dict) else None, "reason": str(exc)})
    return tuple(result)


def audit_for(sc):
    raw = sc.get("coordinate_audit") or sc.get("coordinate_frame")
    if not isinstance(raw, dict):
        return None
    az = raw.get("north_azimuth_deg", raw.get("turn_enu_deg", 0))
    rad = math.radians(az)
    vector = _coords(raw.get("true_north_vector_xy", (math.sin(rad), math.cos(rad))), 2)
    return PreviewCoordinateAudit(raw.get("input_frame", "unspecified"), raw.get("scene_frame", "unspecified"),
                                  az, raw.get("applied_azimuth_deg"), raw.get("rotation_center_xy"), vector,
                                  raw.get("source", "coordinate_frame"))


def wiring_for(sc):
    mapping = (sc.get("roof_evidence") or {}).get("module_mapping") or {}
    collisions = list(sc.get("collisions") or [])
    groups = {}
    for cell in mapping.get("modules", []):
        name, owner = cell["table"], cell["subarray_id"]
        group = groups.setdefault((name, owner), [])
        group.append(cell.get("global_string"))
        if cell.get("obstacle_contacts"):
            collisions.append({k: cell[k] for k in ("table", "row", "col", "obstacle_contacts") if k in cell})
    rows = list(sc.get("string_assignments") or [])
    if not rows:
        rows = [dict(table_name=name, subarray_id=owner, string_ids=sorted({i for i in ids if i}), module_count=len(ids),
                     verified=mapping.get("stored_membership_verified") is True and all(ids)) for (name, owner), ids in groups.items()]
    hit = {c.get("table", c.get("table_name")) for c in collisions if isinstance(c, dict)}
    return tuple(PreviewStringAssignment(r["table_name"], r["subarray_id"], tuple(r.get("string_ids", ())),
                                         r.get("module_count", 0), r.get("verified") is True,
                                         r.get("has_contact") is True or r["table_name"] in hit) for r in rows), collisions


def _finite_opt(val: Any) -> float | None:
    if val is None or isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    return round(f, 2) if math.isfinite(f) else None


def _normalize_3d_scene_payload(scene: dict[str, Any] | None, *, workspace: Path | None = None) -> dict[str, Any]:
    """Normalize site polygon, exclusions, DEM TIN mesh, PV tables/roofs, and obstacles for standalone JS 3D view."""
    sc = dict(scene or {})
    site_poly = [[round(float(p[0]), 3), round(float(p[1]), 3)] for p in (sc.get("site_polygon") or ())]
    exclusions: list[list[list[float]]] = []
    for item in (sc.get("exclusion_zones") or ()):
        poly = item.get("polygon") if isinstance(item, dict) else item
        if isinstance(poly, (list, tuple)) and len(poly) >= 3:
            exclusions.append([[round(float(p[0]), 3), round(float(p[1]), 3)] for p in poly])

    terrain_verts: list[list[float]] = []
    terrain_tris: list[list[int]] = []
    terrain_slopes: list[float] = []
    elev_range = [0.0, 0.0]

    raw_terrain = sc.get("terrain")
    raw_tm = sc.get("terrain_mesh")
    mesh_verts: list[tuple[float, float, float]] = []
    mesh_tris: list[tuple[int, int, int]] = []
    if isinstance(raw_tm, dict) and raw_tm.get("vertices") and raw_tm.get("triangles"):
        mesh_verts = [(float(v[0]), float(v[1]), float(v[2])) for v in raw_tm["vertices"]]
        mesh_tris = [(int(t[0]), int(t[1]), int(t[2])) for t in raw_tm["triangles"]]
    elif raw_tm is not None and hasattr(raw_tm, "vertices") and hasattr(raw_tm, "triangles"):
        mesh_verts = list(raw_tm.vertices)
        mesh_tris = list(raw_tm.triangles)
    elif isinstance(raw_terrain, dict):
        mesh = build_terrain_mesh(raw_terrain, workspace=workspace)
        mesh_verts, mesh_tris = list(mesh.vertices), list(mesh.triangles)
    elif isinstance(sc.get("terrain_points"), list) and len(sc["terrain_points"]) >= 3:
        mesh = build_terrain_mesh({"points": sc["terrain_points"]}, workspace=workspace)
        mesh_verts, mesh_tris = list(mesh.vertices), list(mesh.triangles)

    if mesh_verts and mesh_tris:
        terrain_verts = [[round(v[0], 2), round(v[1], 2), round(v[2], 2)] for v in mesh_verts]
        terrain_tris = [[int(a), int(b), int(c)] for a, b, c in mesh_tris]
        zs = [v[2] for v in mesh_verts]
        elev_range = [round(min(zs), 2), round(max(zs), 2)]
        for a, b, c in mesh_tris:
            va, vb, vc = mesh_verts[a], mesh_verts[b], mesh_verts[c]
            ux, uy, uz = vb[0] - va[0], vb[1] - va[1], vb[2] - va[2]
            vx, vy, vz = vc[0] - va[0], vc[1] - va[1], vc[2] - va[2]
            nx = uy * vz - uz * vy
            ny = uz * vx - ux * vz
            nz = ux * vy - uy * vx
            norm = math.sqrt(nx * nx + ny * ny + nz * nz) or 1.0
            cos_s = min(1.0, max(0.0, abs(nz) / norm))
            terrain_slopes.append(round(math.degrees(math.acos(cos_s)), 2))

    from pvsyst_auto.workflows.report_layout import _table_corners_3d

    tables: list[dict[str, Any]] = []
    shd_list = sc.get("table_shading_pct") if isinstance(sc.get("table_shading_pct"), list) else None
    grp_list = sc.get("table_mppt_group") if isinstance(sc.get("table_mppt_group"), list) else None
    grd_list = sc.get("table_grading_m") if isinstance(sc.get("table_grading_m"), list) else None
    for t_idx, tbl in enumerate(sc.get("tables") or ()):
        if not isinstance(tbl, dict):
            continue
        is_native = any(k in tbl for k in ("origin_m", "long_shed_m", "larg_shed_m", "footprint", "polygon", "kind", "axis_azimuth_deg"))
        if is_native:
            corners_3d = _table_corners_3d(tbl, t_idx)
        else:
            tx, ty, tz = float(tbl.get("x", tbl.get("x_m", 0.0))), float(tbl.get("y", tbl.get("y_m", 0.0))), float(tbl.get("z", tbl.get("z_m", 0.8)))
            tw, td = float(tbl.get("width_m", tbl.get("length_m", tbl.get("w", 10.0)))), float(tbl.get("depth_m", tbl.get("chord_m", tbl.get("d", 3.5))))
            corners_3d = _table_corners_3d({
                "origin_m": [tx + 0.5 * tw, ty, tz], "long_shed_m": tw, "larg_shed_m": td,
                "tilt_deg": float(tbl.get("tilt_deg", tbl.get("tilt", 20.0))), "azimuth_deg": float(tbl.get("azimuth_deg", tbl.get("azimuth", 0.0))),
            }, t_idx)
        entry_t: dict[str, Any] = {"corners": [[round(c[0], 3), round(c[1], 3), round(c[2], 3)] for c in corners_3d]}
        if "axis_azimuth_deg" in tbl or "axis_tilt_deg" in tbl:
            entry_t["tracker"] = True
        sv = tbl.get("shade", shd_list[t_idx] if (shd_list and t_idx < len(shd_list)) else None)
        if isinstance(sv, (int, float)) and not isinstance(sv, bool) and math.isfinite(float(sv)):
            entry_t["shade"] = round(float(sv), 3)
        gv = tbl.get("mppt_group", tbl.get("group", grp_list[t_idx] if (grp_list and t_idx < len(grp_list)) else None))
        if isinstance(gv, int) and not isinstance(gv, bool) and gv >= 0:
            entry_t["group"] = int(gv)
        grv = tbl.get("grading_m", grd_list[t_idx] if (grd_list and t_idx < len(grd_list)) else None)
        if isinstance(grv, (int, float)) and not isinstance(grv, bool) and math.isfinite(float(grv)):
            entry_t["grading_m"] = round(float(grv), 3)
        entry_t.update(sanitize_table_meta(tbl))
        tables.append(entry_t)

    skipped = list(sc.get("skipped_obstacles") or [])
    obstacles = mesh_collection(sc.get("obstacles"), skipped)
    roofs = mesh_collection(sc.get("roof_meshes"), skipped)
    assignments, collisions = wiring_for(sc)
    by_name = {a.table_name: a for a in assignments}
    contacts = {c.get("table", c.get("table_name")) for c in collisions if isinstance(c, dict)}
    for t in tables:
        if a := by_name.get(t.get("name")):
            t.update(a.to_dict())
        if t.get("name") in contacts:
            t["has_contact"] = True
    payload = PreviewScenePayload(tuple(site_poly), tuple(exclusions), tuple(tables), obstacles, roofs,
                                  audit_for(sc), assignments, tuple(collisions), sc.get("house_run_manifest"))
    from pvsyst_auto.scene._scene_prep_rust import pack_webgl_instances_if_rust
    webgl_packed = pack_webgl_instances_if_rust(tables, terrain_verts, terrain_tris)
    lat_raw = sc.get("latitude_deg")
    lat = float(lat_raw) if (isinstance(lat_raw, (int, float)) and not isinstance(lat_raw, bool) and math.isfinite(float(lat_raw))) else 35.0
    return {
        **payload.to_dict(), "skipped_obstacles": skipped,
        "terrain_verts": terrain_verts, "terrain_tris": terrain_tris, "terrain_slopes": terrain_slopes, "elev_range": elev_range,
        "latitude_deg": round(lat, 4), "webgl_packed": webgl_packed,
        "installed_dc_kw": _finite_opt(sc.get("installed_dc_kw")), "area_m2": _finite_opt(sc.get("area_m2")),
        "max_slope_deg": round(max(terrain_slopes), 2) if terrain_slopes else 0.0,
        "has_shading_data": any("shade" in t for t in tables), "has_mppt_groups": any("group" in t for t in tables),
        "has_grading_data": any("grading_m" in t for t in tables),
        "shade_mppt_summary": sc.get("shade_mppt_summary") if isinstance(sc.get("shade_mppt_summary"), dict) else None,
        "mv_routes": sc.get("mv_routes") if isinstance(sc.get("mv_routes"), list) else [],
        "mv_transformers": sc.get("mv_transformers") if isinstance(sc.get("mv_transformers"), list) else [],
        "civil_roads": sc.get("civil_roads") if isinstance(sc.get("civil_roads"), list) else [],
        "civil_fence": sc.get("civil_fence") if isinstance(sc.get("civil_fence"), list) else [],
    }

