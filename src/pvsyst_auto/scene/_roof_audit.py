"""Read-only coordinate provenance and outer-edge audit of an authored roof scene."""
from __future__ import annotations

from copy import deepcopy
from itertools import chain
import math

from pvsyst_auto.scene.author import obstacle_profiles
from pvsyst_auto.scene.geometry import cross, subtract

_VERTICAL_M = 1e-6


def _affine(center, angle):
    """Two affine rows operate on [x, y, 1] (column vector); Z is unchanged."""
    x, y = center
    c, s = math.cos(math.radians(angle)), math.sin(math.radians(angle))
    return {
        "center_xy": list(center), "rotation_deg": angle,
        "formula": "p' = c + R(rotation_deg) (p - c)",
        "matrix_2x3": [[c, -s, x - c*x + s*y], [s, c, y - s*x - c*y]],
    }


def _apply(affine, point):
    x, y = point[:2]
    return [a*x + b*y + t for a, b, t in affine["matrix_2x3"]]


def _coordinate_frame(transform, anchor, points):
    center = list(transform.get("rotation_center_xy", [0.0, 0.0]))
    delta = float(transform.get("rot_delta_deg", 0.0))
    # The planner deliberately skips sub-tolerance rotations.
    actual = delta if abs(delta) > 1e-6 else 0.0
    fwd = _affine(center, actual)
    inv = _affine(center, -actual)
    # Authored vertices are already in the scene frame: go back to caller XY
    # first and reconstruct the scene. Check independent basis probes as well.
    error = max((math.dist(p[:2], _apply(fwd, _apply(inv, p))) for p in points), default=0.0)
    for p in (center, [center[0]+1, center[1]], [center[0], center[1]+1]):
        error = max(error, math.dist(p, _apply(inv, _apply(fwd, p))))
    return {
        "units": "m",
        "input_frame": "Caller roof/obstacle XY in plan, +Z up. Mesh UV is relative to its plane origin.",
        "scene_frame": "COLLADA/PVsyst house XYZ after packing; shared anchor turn about +Z at (0,0) maps scene to ENU.",
        "enu_frame": {"east": "+X", "north": "+Y", "up": "+Z"},
        "north_convention": "True north 0, clockwise degrees: east 90, south 180, west 270. atan2(dE,dN) mod 360.",
        "source_azimuth_deg": anchor, "turn_enu_deg": 180.0 - anchor,
        "azimuth_convention": "Layout angles use PVsyst south-zero; the source anchor is a compass angle. "
                              "Scene XY to ENU: R(180 - source_azimuth_deg), Z unchanged.",
        "mode": transform.get("mode", "explicit_scene"),
        "rotation_center_xy": center, "world_center_xy": list(transform.get("world_center_xy", center)),
        "uv_center_xy": list(transform.get("uv_center_xy", center)),
        "origin_3d_xy": list(transform.get("origin_3d_xy", [0.0, 0.0])),
        "roof_azimuth_deg": transform.get("roof_azimuth_deg"),
        "applied_azimuth_deg": transform.get("applied_azimuth_deg"),
        "auto_optimized": bool(transform.get("auto_optimized")),
        **{k: deepcopy(transform[k]) for k in ("east_azimuth_deg", "dome_axis_azimuth_deg", "plane_basis") if k in transform},
        "rot_delta_deg": delta, "forward": fwd, "inverse": inv,
        "affine_scope": "Input XY to scene XY (CCW about world center) and back; excludes scene-to-ENU turn.",
        "roundtrip_max_error_m": error, "roundtrip_verified": error < 1e-6,
    }


def _outer_edges(vertices, triangles):
    """Discard seams between coplanar triangles, retaining open rims and solid creases."""
    # Weld coincident corners: some exporters give each triangle its own indices.
    canonical = {}
    indices = [canonical.setdefault(v, i) for i, v in enumerate(vertices)]
    edges = {}
    for face in triangles:
        a, b, c = (indices[i] for i in face)
        normal = cross(subtract(vertices[b], vertices[a]), subtract(vertices[c], vertices[a]))
        norm = math.hypot(*normal)
        if not norm:
            continue
        unit = tuple(d / norm for d in normal)
        for i, j in ((a, b), (b, c), (c, a)):
            key = (min(i, j), max(i, j))
            if key not in edges:
                edges[key] = (i, j, unit, 1, False)
                continue
            first, last, prev, count, crease = edges[key]
            # Ignore winding and tolerate six-decimal serialization of sloping planes.
            crease |= math.hypot(*cross(prev, unit)) > 1e-5
            edges[key] = (first, last, prev, count + 1, crease)
    for i, j, _, count, crease in edges.values():
        if count == 1 or crease:
            yield i, j


def _entity(identifier, name, vertices, triangles, verbose):
    axes = list(zip(*vertices))
    bbox = [min(axis) for axis in axes] + [max(axis) for axis in axes]
    edges = _outer_edges(vertices, triangles) if triangles else ((i, (i + 1) % 4) for i in range(4))
    headings = []
    details = []
    for i, j in edges:
        start, end = vertices[i], vertices[j]
        east, north, up = subtract(end, start)
        horizontal = math.hypot(east, north)
        heading = None
        if horizontal > _VERTICAL_M:
            heading = math.degrees(math.atan2(east, north)) % 360.0
            if heading == 360.0:  # floating-point modulo of a tiny negative angle
                heading = 0.0
            headings.append(heading)
        if verbose:
            details.append({
                "vertex_indices": [i, j], "start_enu_m": list(start), "end_enu_m": list(end),
                "length_m": math.hypot(horizontal, up), "horizontal_m": horizontal,
                "heading_true_north_deg": heading,
            })
    # Distinct directed headings, circularly merged for coordinate rounding noise.
    distinct = []
    for angle in sorted(headings):
        if not distinct or angle - distinct[-1] > 1e-4:
            distinct.append(angle)
    if len(distinct) > 1 and distinct[0] + 360 - distinct[-1] <= 1e-4:
        distinct.pop()
    return {
        "id": identifier, "name": name, "bbox_enu_m": bbox,
        "headings_true_north_deg": distinct,
        **({"edges": details} if verbose else {}),
    }


def _table_inputs(layout, transform):
    """Support normalized table_profiles and pre-hydration planner results."""
    raw = layout.get("tables", [layout] if "module_rows" in layout else [])
    for item in raw:
        t = dict(item)
        if "tilt_deg" not in t:
            t["tilt_deg"] = transform.get("tilt_deg", layout.get("tilt_deg"))
        if t["tilt_deg"] is None:
            raise ValueError("Roof audit requires table tilt_deg from table_profiles or the planner transform")
        if transform.get("mode") == "roof_flat_dome" and t.get("orientation_id") == 2:
            t.setdefault("rotation_deg", -180.0)
        panel = t.get("module_geometry") or layout.get("module_geometry") or layout.get("modules")
        if not panel and "column_span_m" in t and "slope_span_m" in t:
            # Author profiles for the shared PAN carry exact spans instead of PAN data.
            rows, cols = t["module_rows"], t["module_columns"]
            across = (t["column_span_m"] - (cols - 1)*t.get("column_spacing_m", 0.0)) / cols
            along = (t["slope_span_m"] - (rows - 1)*t.get("row_spacing_m", 0.0)) / rows
            if t["orientation"] == "landscape":
                across, along = along, across
            panel = {"width_m": across, "length_m": along}
        t["module_geometry"] = panel or transform.get("module_geometry")
        if not t["module_geometry"]:
            raise ValueError("Roof audit requires table spans or module_geometry; no dimensions are guessed")
        yield t


def build_roof_coordinate_audit(
    *, house: dict, layout: dict, obstacles: list[dict] | None,
    source_azimuth_deg: float = 0.0, auto_layout_transform: dict | None = None,
    verbose: bool = False,
) -> tuple[dict, dict]:
    """Audit final scene geometry, not unrotated input. No request or checkpoint writes.

    Pass the validated house, layout={"tables": table_profiles(...)}, and obstacles
    with the snapshot's actual source azimuth. A planner result with its separate
    coordinate_transform is also supported. No layout rotation is applied again.
    """
    from pvsyst_auto.modeling.scene import build_scene_from_house

    transform = auto_layout_transform or {}
    anchor = float(source_azimuth_deg)
    if not math.isfinite(anchor):
        raise ValueError("source_azimuth_deg must be finite")
    profiles = []
    for obs in obstacles or ():
        if "vertices" in obs and "triangles" in obs:
            profiles.append(obs)
        else:
            profiles.extend(obstacle_profiles([obs]))
    tables = list(_table_inputs(layout, transform))
    scene = build_scene_from_house(house, tables, profiles, {"azimuth_deg": anchor}, {})
    points = (v for obj in [*house.get("meshes", []), *profiles] for v in obj["vertices"])
    origins = (t.get("origin_m", [0, 0, 0]) for t in tables)
    frame = _coordinate_frame(transform, anchor, chain(points, origins))
    audit = {
        "roof_meshes": [_entity(s.surface_id, s.name, s.vertices, s.triangles, verbose) for s in scene.surfaces],
        "obstacles": [_entity(o.obstacle_id, o.name, o.vertices, o.triangles, verbose) for o in scene.obstacles],
        "pv_tables": [_entity(t.table_id, t.name, t.corner_points_enu(), None, verbose) for t in scene.tables],
    }
    # Scene IDs sanitize punctuation, so distinct names can otherwise collide.
    for records in audit.values():
        seen = {}
        for row in records:
            key = row["id"]
            seen[key] = seen.get(key, 0) + 1
            if seen[key] > 1:
                row["id"] = f"{key}#{seen[key]}"
    return frame, audit
