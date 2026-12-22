"""Arbitrary multi-orientation roof-flush helpers.

This module deliberately depends only on scene geometry/layout primitives.  It is
kept separate from workflow APIs so callers can use the geometry contracts in
offline tests and in the native workflow.
"""
from __future__ import annotations

from copy import deepcopy
import math
from typing import Any

from pvsyst_auto.scene.reader import validate_site_polygon
from pvsyst_auto.scene.roof_geometry import (
    ensure_ccw,
    extrude_roof_prism,
    net_polygon_area_2d,
    planar_roof_surface_mesh,
    rotate_obstacles_xy,
    rotate_xy,
)
from pvsyst_auto.validation import finite_number


_ORIENT_TOLERANCE_DEG = 0.5


def angular_delta(a: float, b: float) -> float:
    """Smallest absolute angular distance in degrees."""
    return abs((float(a) - float(b) + 180.0) % 360.0 - 180.0)


def _plane_angles(plane: dict[str, Any]) -> tuple[float, float]:
    roof = plane.get("roof") or plane
    return float(roof.get("roof_tilt_deg", plane.get("tilt", 0.0))), float(
        roof.get("roof_azimuth_deg", plane.get("az", 0.0))
    )


def cluster_orientations(
    planes: list[dict[str, Any]], tolerance_deg: float = _ORIENT_TOLERANCE_DEG
) -> list[dict[str, Any]]:
    """Greedily cluster planes by tilt and circular azimuth.

    The first plane in a cluster is its stable representative.  This avoids
    averaging headings across 180-degree wrap-around and keeps IDs deterministic.
    """
    if not planes:
        return []
    if tolerance_deg <= 0:
        raise ValueError("orientation tolerance must be positive")
    clusters: list[dict[str, Any]] = []
    for index, plane in enumerate(planes):
        tilt, az = _plane_angles(plane)
        found = None
        for cluster in clusters:
            if (
                abs(tilt - cluster["tilt_deg"]) <= tolerance_deg
                and angular_delta(az, cluster["azimuth_deg"]) <= tolerance_deg
            ):
                found = cluster
                break
        if found is None:
            found = {
                "id": len(clusters) + 1,
                "orientation_id": len(clusters) + 1,
                "tilt_deg": tilt,
                "azimuth_deg": az,
                "plane_indices": [],
                "plane_names": [],
            }
            clusters.append(found)
        found["plane_indices"].append(index)
        found["plane_names"].append(str(plane.get("name", index + 1)))
    return clusters


def _rotation(point: tuple[float, float], pivot: tuple[float, float], degrees: float) -> tuple[float, float]:
    x, y = rotate_xy(point[0] - pivot[0], point[1] - pivot[1], degrees)
    return pivot[0] + x, pivot[1] + y


def rotate_polygon(
    polygon: list[tuple[float, float]], pivot: tuple[float, float], degrees: float
) -> list[tuple[float, float]]:
    return [tuple(_rotation((float(x), float(y)), pivot, degrees)) for x, y in polygon]


def rotate_mesh_xy(mesh: dict[str, Any], pivot: tuple[float, float], degrees: float) -> dict[str, Any]:
    out = deepcopy(mesh)
    verts = []
    for v in mesh.get("vertices", []):
        x, y = _rotation((float(v[0]), float(v[1])), pivot, degrees)
        verts.append([round(x, 6), round(y, 6), *v[2:]])
    out["vertices"] = verts
    return out


def _slope_height(plane: dict[str, Any], x: float, y: float) -> float:
    """Height of a roof plane, with azimuth zero rising along +Y."""
    tilt, az = _plane_angles(plane)
    poly = plane["poly"]
    rad = math.radians(az)
    proj = [(px * math.sin(rad) + py * math.cos(rad)) for px, py in poly]
    base = min(proj)
    eave = float((plane.get("roof") or {}).get("eave_height_m", 4.0))
    return eave + (x * math.sin(rad) + y * math.cos(rad) - base) * math.tan(math.radians(tilt))


def _overlap_exists(a: list[tuple[float, float]], b: list[tuple[float, float]]) -> bool:
    if not a or not b:
        return False
    # net_polygon_area_2d is the project's bounded polygon clipping primitive.
    return net_polygon_area_2d(a, [b]) < abs(net_polygon_area_2d(a, [])) - 1e-8


def add_overlap_exclusions(planes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Add higher overlapping footprints as keep-outs on lower planes.

    Whole-footprint exclusions are conservative and match the existing stepped
    roof contract.  Inputs are copied, so caller configuration is never mutated.
    """
    out = deepcopy(planes)
    for p in out:
        p.setdefault("roof", {}).setdefault("exclusion_zones", [])
    for i, p in enumerate(out):
        for j, q in enumerate(out):
            if i == j or not _overlap_exists(p["poly"], q["poly"]):
                continue
            # Compare at the overlap's footprint centroid.  A tiny epsilon keeps
            # equal-height coplanar sheets fail-closed rather than double packed.
            pts = q["poly"]
            cx = sum(x for x, _ in pts) / len(pts)
            cy = sum(y for _, y in pts) / len(pts)
            if _slope_height(q, cx, cy) > _slope_height(p, cx, cy) + 1e-6:
                if q["poly"] not in p["roof"]["exclusion_zones"]:
                    p["roof"]["exclusion_zones"].append(deepcopy(q["poly"]))
                p.setdefault("tags", {})["stepped"] = True
    return out


def validate_upward_sheet(mesh: dict[str, Any]) -> dict[str, Any]:
    """Validate a roof sheet's triangle winding and upward normal."""
    verts, faces = mesh.get("vertices"), mesh.get("triangles")
    if not isinstance(verts, list) or not isinstance(faces, list) or not faces:
        raise ValueError("roof sheet must contain vertices and triangles")
    for face in faces:
        if len(face) != 3:
            raise ValueError("roof sheet triangles must have three vertices")
        a, b, c = (verts[i] for i in face)
        ux, uy, uz = b[0] - a[0], b[1] - a[1], b[2] - a[2]
        vx, vy, vz = c[0] - a[0], c[1] - a[1], c[2] - a[2]
        nz = ux * vy - uy * vx
        if nz <= 1e-9:
            raise ValueError("roof sheet contains a non-upward face")
    return mesh


def construct_oriented_sheet(
    plane: dict[str, Any], *, name: str | None = None
) -> dict[str, Any]:
    """Build an upward planar sheet in the plane's physical azimuth."""
    poly = ensure_ccw(validate_site_polygon(plane["poly"]))
    tilt, az = _plane_angles(plane)
    roof = plane.get("roof") or {}
    eave = finite_number(roof.get("eave_height_m", 4.0), "eave_height_m", positive=True)
    pivot = (
        sum(x for x, _ in poly) / len(poly),
        sum(y for _, y in poly) / len(poly),
    )
    # PVsyst azimuth is CW from South (-90=East, +90=West), while rotate_xy is CCW.
    # Rotate world -> South-facing local by +az, build sheet, then rotate back by -az.
    local_poly = rotate_polygon(poly, pivot, az)
    sheet = planar_roof_surface_mesh(name or f"RoofSurface_{plane.get('name', 'Plane')}",
                                     local_poly, eave_height_m=eave, roof_tilt_deg=tilt)
    return validate_upward_sheet(rotate_mesh_xy(sheet, pivot, -az))


def construct_oriented_slab(
    plane: dict[str, Any], *, name: str | None = None
) -> dict[str, Any]:
    """Build a watertight slab beneath an upward oriented roof sheet."""
    sheet = construct_oriented_sheet(plane, name=name or f"RoofSurface_{plane.get('name', 'Plane')}")
    verts = sheet["vertices"]
    n = len(verts)
    # Keep the project's convention: bottom at z=0 and reversed winding.
    edges = set()
    for a, b, c in sheet["triangles"]:
        for i, j in ((a, b), (b, c), (c, a)):
            if (j, i) in edges:
                edges.remove((j, i))
            else:
                edges.add((i, j))
    bottom = [[v[0], v[1], 0.0] for v in verts]
    faces = [[a + n, b + n, c + n] for a, b, c in sheet["triangles"]]
    faces.extend([[a, c, b] for a, b, c in sheet["triangles"]])
    for i, j in sorted(edges):
        faces.extend(([i, j, j + n], [i, j + n, i + n]))
    return {"name": f"RoofSlab_{plane.get('name', 'Plane')}",
            "vertices": bottom + deepcopy(verts), "triangles": faces}


def prepare_multi_orientation_planes(
    planes: list[dict[str, Any]], *, tolerance_deg: float = _ORIENT_TOLERANCE_DEG
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Validate, annotate and overlap-gate arbitrary roof-flush planes."""
    if not isinstance(planes, list) or not 2 <= len(planes) <= 8:
        raise ValueError("roof_flush multi-orientation requires 2..8 planes")
    out = []
    for idx, raw in enumerate(planes, start=1):
        p = deepcopy(raw)
        poly = ensure_ccw(validate_site_polygon(p.get("poly") or p.get("roof", {}).get("roof_polygon")))
        p["poly"] = poly
        p.setdefault("roof", {})["roof_polygon"] = poly
        tilt, az = _plane_angles(p)
        finite_number(tilt, "roof_tilt_deg", minimum=0.0, maximum=60.0)
        finite_number(az, "roof_azimuth_deg", minimum=-180.0, maximum=180.0)
        p["tags"] = {**(p.get("tags") or {}), "sheet_upward": True, "stepped": False, "gable": False}
        p["plane_id"] = idx
        out.append(p)
    out = add_overlap_exclusions(out)
    clusters = cluster_orientations(out, tolerance_deg)
    by_index = {i: c for c in clusters for i in c["plane_indices"]}
    for idx, p in enumerate(out):
        c = by_index[idx]
        p["orientation_id"] = c["id"]
        p["orientation_cluster_id"] = c["id"]
        p["roof"]["orientation_id"] = c["id"]
        p["tags"]["orientation_id"] = c["id"]
        p["tags"]["orientation_cluster_id"] = c["id"]
        p["tags"]["stepped"] = bool(p["tags"].get("stepped"))
    return out, clusters


def plan_arbitrary_roof_flush(
    *,
    workspace,
    auto_layout: dict[str, Any],
    planes: list[dict[str, Any]],
    pivot: tuple[float, float],
    module_geometry: dict[str, Any],
    modules_per_string: int,
    existing_house: dict[str, Any] | None = None,
    existing_obstacles: list[dict[str, Any]] | None = None,
    shading_mode: str | None = None,
    exact_modules_by_orient: dict[int, int] | None = None,
) -> dict[str, Any]:
    """Pack 2..8 independent roof-flush sheets and merge them in one frame."""
    # Imports are intentionally local: this scene helper must remain free of
    # workflow/API imports at module import time.
    from pvsyst_auto.scene.roof_layout import _build_string_layout, plan_roof_auto_layout
    from pvsyst_auto.scene._roof_planes import validate_house_topology

    annotated, clusters = prepare_multi_orientation_planes(planes)
    budget = int(auto_layout.get("max_tables", 64))
    if not 1 <= budget <= 64:
        raise ValueError("max_tables must be 1..64")
    if type(modules_per_string) is not int or modules_per_string < 1:
        raise ValueError("modules_per_string must be a positive integer")
    if len(existing_obstacles or ()) > 64:
        raise ValueError("Combined obstacle count exceeds 64")

    # Keep at least one table slot for every sheet.  The regular planner is
    # still responsible for exact whole-string trimming and all geometry gates.
    remaining = budget
    caps: list[int] = []
    for index, plane in enumerate(annotated):
        slots_left = len(annotated) - index - 1
        cap = min(int(plane.get("cap", budget)), remaining - slots_left)
        if cap < 1:
            raise ValueError("max_tables is too small for all roof orientations")
        caps.append(cap)
        remaining -= cap

    meshes: list[dict[str, Any]] = []
    tables: list[dict[str, Any]] = []
    parapets: list[dict[str, Any]] = []
    tables_by_oid: dict[int, list[dict[str, Any]]] = {int(c["id"]): [] for c in clusters}
    planes_per_oid: dict[int, int] = {}
    for plane in annotated:
        planes_per_oid[int(plane["orientation_id"])] = planes_per_oid.get(int(plane["orientation_id"]), 0) + 1
    rem_by_oid: dict[int, int] = {}
    for key, value in (exact_modules_by_orient or {}).items():
        if type(value) is not int or value < 0 or value % modules_per_string:
            raise ValueError("exact_modules_by_orient values must be non-negative multiples of modules_per_string")
        rem_by_oid[int(key)] = int(value)
    rows: list[dict[str, Any]] = []
    anchor = -float(clusters[0]["azimuth_deg"]) if clusters else 0.0
    for p, cap in zip(annotated, caps):
        pid = int(p["plane_id"])
        oid = int(p["orientation_id"])
        tilt, az = _plane_angles(p)
        angle = -az
        delta = angle - anchor
        poly = p["poly"]
        local_poly = rotate_polygon(poly, pivot, -angle)
        roof = deepcopy(p.get("roof") or {})
        for key in ("roof_mesh", "length_m", "width_m", "origin_xy_m", "dxf_name", "dxf_layer", "orientation_id"):
            roof.pop(key, None)
        local_exclusions = []
        for ring in roof.get("exclusion_zones") or ():
            local_exclusions.append(rotate_polygon(ring, pivot, -angle))
        roof["exclusion_zones"] = local_exclusions
        roof.update(roof_polygon=local_poly, roof_tilt_deg=tilt,
                    roof_azimuth_deg=0.0, eave_height_m=roof.get("eave_height_m", 4.0))
        cfg = {k: deepcopy(v) for k, v in auto_layout.items() if k != "planes"}
        if auto_layout.get("target_dc_kw") is not None:
            areas = [
                abs(net_polygon_area_2d(q["poly"], (q.get("roof") or {}).get("exclusion_zones") or []))
                for q in annotated
            ]
            total_area = sum(areas) or float(len(annotated))
            cfg["target_dc_kw"] = float(auto_layout["target_dc_kw"]) * areas[pid - 1] / total_area
        cfg.update(mode="roof_flush", roof=roof, max_tables=cap)
        exact = None
        if exact_modules_by_orient:
            exact = exact_modules_by_orient.get(oid)
            if exact is None:
                exact = exact_modules_by_orient.get(pid)
        local_obstacles = rotate_obstacles_xy(existing_obstacles or [], *pivot, -angle)
        multi_budget = oid in rem_by_oid and planes_per_oid.get(oid, 1) > 1
        if multi_budget:
            rem = rem_by_oid[oid]
            part = plan_roof_auto_layout(
                workspace=workspace, auto_layout=cfg, module_geometry=module_geometry,
                modules_per_string=modules_per_string, existing_house=None,
                existing_obstacles=local_obstacles, shading_mode=shading_mode,
                exact_modules_by_orient=None,
            )
            avail = sum(int(t.get("module_rows", 0)) * int(t.get("module_columns", 0)) for t in part["layout"]["tables"])
            if rem <= 0:
                part["layout"]["tables"] = []
            elif avail <= rem:
                rem_by_oid[oid] = rem - avail
            else:
                part = plan_roof_auto_layout(
                    workspace=workspace, auto_layout=cfg, module_geometry=module_geometry,
                    modules_per_string=modules_per_string, existing_house=None,
                    existing_obstacles=local_obstacles, shading_mode=shading_mode,
                    exact_modules_by_orient={1: rem},
                )
                rem_by_oid[oid] = 0
        else:
            part = plan_roof_auto_layout(
                workspace=workspace, auto_layout=cfg, module_geometry=module_geometry,
                modules_per_string=modules_per_string, existing_house=None,
                existing_obstacles=local_obstacles, shading_mode=shading_mode,
                exact_modules_by_orient={1: int(exact)} if exact is not None else None,
            )
        rename: dict[str, str] = {}
        for mesh in part["house"]["meshes"]:
            old_name = mesh["name"]
            suffix = "Surface" if "Surface" in old_name else "Slab"
            new_name = f"Roof{suffix}_{p['name']}"
            if any(m["name"] == new_name for m in meshes):
                new_name = f"{new_name}_{pid}"
            rotated = rotate_mesh_xy(mesh, pivot, delta)
            meshes.append({
                "name": new_name,
                "vertices": rotated["vertices"],
                "triangles": rotated["triangles"],
            })
            rename[old_name] = new_name
        part_tables = []
        for table in part["layout"]["tables"]:
            t = deepcopy(table)
            t["name"] = f"{p['name']}_{t['name']}"
            t["roof_mesh"] = rename.get(t["roof_mesh"], t["roof_mesh"])
            rx, ry = _rotation((float(t["origin_m"][0]), float(t["origin_m"][1])), pivot, delta)
            t["origin_m"] = [round(rx, 6), round(ry, 6), float(t["origin_m"][2])]
            t["orientation_id"] = oid
            t["source_subarray_id"] = oid
            part_tables.append(t)
            tables.append(t)
            tables_by_oid[oid].append(t)
        info = part["summary"]
        for j, wall in enumerate(rotate_obstacles_xy((part.get("obstacles") or [])[:info.get("parapet_wall_count", 0)], *pivot, delta), 1):
            wall_out = deepcopy(wall)
            wall_out["name"] = f"RoofParapet_{p['name']}_{j:02d}"
            parapets.append(wall_out)
        count = sum(t["module_rows"] * t["module_columns"] for t in part_tables)
        rows.append({
            "name": p["name"], "plane_id": pid, "orientation_id": oid,
            "orientation_cluster_id": oid, "tilt_deg": tilt, "azimuth_deg": az,
            "eave_height_m": float((p.get("roof") or {}).get("eave_height_m", 4.0)),
            "module_count": count, "modules": count,
            "table_count": len(part_tables),
            "installed_dc_kw": round(count * float(module_geometry.get("nom_power", 0.0)) / 1000.0, 4),
            "roof_area_m2": info["roof_area_m2"], "roof_gross_area_m2": info["roof_gross_area_m2"],
            "pitch_m": info.get("pitch_m", 0.0),
            "stepped": bool((p.get("tags") or {}).get("stepped")),
        })

    subarrays: list[dict[str, Any]] = []
    strings: list[dict[str, Any]] = []
    start_string = 1
    for c in clusters:
        oid = int(c["id"])
        group_tables = tables_by_oid.get(oid) or []
        mapped, n_strings = _build_string_layout(
            group_tables, subarray_id=oid, modules_per_string=modules_per_string,
            start_string_id=start_string,
        )
        strings.extend(mapped)
        start_string += n_strings
        subarrays.append({
            "subarray_id": oid, "orientation_id": oid,
            "n_mod_serie": modules_per_string, "n_string_ch": n_strings,
        })

    for oid, rem in rem_by_oid.items():
        if planes_per_oid.get(oid, 1) > 1 and rem > 0:
            raise ValueError(f"exact_modules_by_orient budget exceeds capacity for orientation {oid}")
    source_names = {str(p.get("mesh", {}).get("name")) for p in annotated if p.get("mesh")}
    for mesh in (existing_house or {}).get("meshes", []):
        if mesh.get("name") not in source_names:
            rot_m = rotate_mesh_xy(mesh, pivot, -anchor)
            meshes.append({"name": rot_m["name"], "vertices": rot_m["vertices"], "triangles": rot_m["triangles"]})
    all_obstacles = [*parapets, *rotate_obstacles_xy(existing_obstacles or [], *pivot, -anchor)]
    if len(all_obstacles) > 64:
        raise ValueError("Combined parapet and roof obstacles exceed 64")
    house = {"kind": "mesh", "meshes": meshes}
    validate_house_topology(house, tables, all_obstacles)

    count = sum(row["module_count"] for row in rows)
    wp = float(module_geometry.get("nom_power", 0.0))
    roof_area = round(sum(row["roof_area_m2"] for row in rows), 2)
    gross_area = round(sum(row["roof_gross_area_m2"] for row in rows), 2)
    collector = round(count * float(module_geometry["width_m"]) * float(module_geometry["length_m"]), 2)
    stepped = any(row["stepped"] for row in rows) or len({row["eave_height_m"] for row in rows}) > 1
    orientations = []
    for c in clusters:
        orientations.append({
            "id": c["id"], "orientation_id": c["id"], "tilt_deg": c["tilt_deg"],
            "azimuth_deg": c["azimuth_deg"],
        })
    transform = {
        "mode": "roof_flush", "uv_center_xy": list(pivot), "rotation_center_xy": list(pivot),
        "world_center_xy": list(pivot), "origin_3d_xy": [0.0, 0.0], "rot_delta_deg": -anchor,
        "roof_azimuth_deg": 0.0,
        "applied_azimuth_deg": orientations[0]["azimuth_deg"] if orientations else 0.0,
        "auto_optimized": False, "tilt_deg": orientations[0]["tilt_deg"] if orientations else 0.0,
        "module_geometry": {k: module_geometry[k] for k in ("width_m", "length_m")},
    }
    summary = {
        "mode": "roof_flush", "roof_source": "multi_plane", "multi_plane": True,
        "multi_orientation": True, "orientation_count": len(clusters),
        "plane_count": len(annotated), "planes": rows, "orientations": deepcopy(orientations),
        "gable": False, "stepped": stepped, "table_count": len(tables),
        "total_modules": count, "total_strings": start_string - 1,
        "modules_per_string": modules_per_string, "installed_dc_kw": round(count * wp / 1000.0, 4),
        "parapet_wall_count": len(parapets), "roof_area_m2": roof_area,
        "roof_gross_area_m2": gross_area, "collector_area_m2": collector,
        "gcr": round(collector / roof_area, 4) if roof_area else 0.0,
        "pitch_m": rows[0]["pitch_m"] if rows else 0.0,
        "shading_mode": shading_mode or "module_layout", "coordinate_transform": deepcopy(transform),
    }
    return {
        "house": house, "layout": {"tables": tables}, "obstacles": all_obstacles or None,
        "orientations": orientations, "subarrays": subarrays,
        "string_layout": {"tables": strings} if (shading_mode or "module_layout") == "module_layout" else None,
        "coordinate_transform": transform, "shading_mode": shading_mode or "module_layout",
        "summary": summary,
    }


# Common aliases used by geometry callers.
cluster_roof_orientations = cluster_orientations
build_oriented_sheet = construct_oriented_sheet
build_oriented_slab = construct_oriented_slab
