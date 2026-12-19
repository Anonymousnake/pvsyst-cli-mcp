"""Bind named roof planes to bounded, closed 2D polylines in one UserData DXF."""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path

from pvsyst_auto.project.paths import is_reparse_point, workspace_file
from pvsyst_auto.scene.dxf_import import (
    _INSUNITS_TO_M, _expand_dxf_entities, read_bounded_cad_bytes, require_rust_core,
)
from pvsyst_auto.scene.exclusions import (
    MAX_EXCLUSION_ZONES, is_self_intersecting_polygon, point_in_polygon, polygon_area, segments_intersect,
)
from pvsyst_auto.scene.reader import validate_site_polygon
from pvsyst_auto.validation import finite_number


def _polylines(entities):
    for entity in entities:
        kind = entity["type"]
        if kind == "INSERT" or (kind == "LWPOLYLINE" and entity["closed"]):
            yield entity
        elif kind == "POLYLINE" and entity["flag"] & 1 and not entity["flag"] & (8 | 16 | 64):
            yield entity


def _boundaries(raw, override, wanted):
    if raw.lstrip().startswith(b"AutoCAD Binary DXF"):
        raise ValueError("Roof layer binding requires ASCII DXF")
    units, blocks, roots = require_rust_core().parse_dxf_document_rs(raw.decode("utf-8-sig"))
    scale = (_INSUNITS_TO_M.get(units, 1.) if override is None else
             finite_number(override, "dxf_unit_scale", positive=True))
    blocks = {k: dict(b, entities=list(_polylines(b["entities"]))) for k, b in blocks.items()}
    expanded, _ = _expand_dxf_entities(list(_polylines(roots)), blocks)
    rings, names = {}, {}
    for item in expanded:
        key = item["layer"].casefold()
        if item["type"] != "CURVE" or not item["closed"]:
            continue
        names.setdefault(key, item["layer"])
        if key not in wanted:
            continue
        pts = item["pts"]
        if max(p[2] for p in pts) - min(p[2] for p in pts) > 1e-6 / scale:
            raise ValueError("Non-horizontal DXF footprint on layer " + item["layer"])
        xy = [(x*scale, y*scale) for x, y, _ in pts]
        if len(xy) > 1 and xy[0] == xy[-1]:
            xy.pop()
        poly = validate_site_polygon(xy)
        if is_self_intersecting_polygon(poly):
            raise ValueError("Self-intersecting DXF polygon on layer " + item["layer"])
        layer = rings.setdefault(key, [])
        if len(layer) >= MAX_EXCLUSION_ZONES + 1:
            raise ValueError("Too many DXF polygons on layer " + item["layer"])
        layer.append(poly)
    return scale, rings, names


def _nested_rings(rings, layer):
    if not rings:
        raise ValueError(f"No closed 2D polyline on layer {layer!r}")
    outer, *holes = sorted(rings, key=polygon_area, reverse=True)
    # A simple ring lies strictly inside another iff they do not intersect
    # and one point is inside. Unlike vertex-only tests this handles concavities.
    edges = list(zip(outer, outer[1:] + outer[:1]))
    for hole in holes:
        if not point_in_polygon(*hole[0], outer) or any(
            segments_intersect(*a, *b, *c, *d) for a, b in edges
            for c, d in zip(hole, hole[1:] + hole[:1])
        ):
            raise ValueError(f"DXF layer {layer!r} requires exactly one outer boundary with strictly interior holes")
    return outer, holes


def resolve_dxf_plane_specs(workspace: Path, cfg: dict) -> tuple[list[dict], dict | None]:
    specs = cfg["planes"]
    if any(not isinstance(p, dict) for p in specs):
        raise ValueError("Each plane must be an object")
    name = cfg.get("dxf_name")
    layers = [p["dxf_layer"] for p in specs if p.get("dxf_layer") is not None]
    if name is None:
        if layers:
            raise ValueError("planes[].dxf_layer requires auto_layout.dxf_name")
        return specs, None
    if workspace is None:
        raise ValueError("auto_layout.dxf_name requires a workspace")
    if any(not isinstance(layer, str) or not layer.strip() for layer in layers):
        raise ValueError("dxf_layer must be a nonempty layer name")
    workspace_file(workspace, "UserData", name, ".dxf")
    path = workspace / "UserData" / name
    if is_reparse_point(path) or is_reparse_point(path.parent):
        raise ValueError("DXF source must not use symbolic links")
    _, raw = read_bounded_cad_bytes(workspace, name, ".dxf")
    wanted = {layer.casefold() for layer in layers}
    scale, rings, names = _boundaries(raw, cfg.get("dxf_unit_scale"), wanted)
    result, matched, count = deepcopy(specs), {}, 0
    for p in result:
        layer = p.pop("dxf_layer", None)
        if layer is None:
            continue
        if any(p.get(k) is not None for k in ("roof_polygon", "length_m", "width_m", "roof_mesh")):
            raise ValueError("dxf_layer cannot be combined with another plane geometry source")
        key = layer.casefold()
        outer, holes = _nested_rings(rings.get(key), layer)
        p["roof_polygon"] = outer
        p["exclusion_zones"] = list(p.get("exclusion_zones") or []) + holes
        count += len(holes)
        matched[p["name"]] = names[key]
    return result, dict(source="dxf_multiplane", dxf_name=Path(name).name, unit_scale=scale,
                        planes_bound=list(matched), holes_extracted=count, layers_matched=matched,
                        unmatched_closed_layers=sorted(names[k] for k in names.keys() - wanted),
                        fidelity_status="verified")


_DXF_MULTIPLANE_DEFAULT_OBSTACLE_HEIGHT_M = 1.5


def _validate_dxf_role_layers(cfg: dict, plane_specs: list[dict]) -> tuple[set[str], set[str]]:
    """Validate the narrow multi-plane role map without silently classifying layers."""
    roles = cfg.get("dxf_layers")
    if roles is None:
        return set(), set()
    if not isinstance(roles, dict):
        raise ValueError("dxf_layers must be an object with obstacles and/or exclusions")
    unknown = set(roles) - {"obstacles", "exclusions"}
    if unknown:
        raise ValueError("dxf_layers only supports 'obstacles' and 'exclusions' for multi-plane roofs")
    out: dict[str, set[str]] = {}
    for role in ("obstacles", "exclusions"):
        raw = roles.get(role)
        if raw is None:
            out[role] = set()
            continue
        values = [raw] if isinstance(raw, str) else raw if isinstance(raw, list) else None
        if not values or any(not isinstance(v, str) or not v.strip() for v in values):
            raise ValueError(f"dxf_layers.{role} must be a non-empty layer name or list of names")
        out[role] = {v.strip().casefold() for v in values}
    if out["obstacles"] & out["exclusions"]:
        raise ValueError("dxf_layers obstacle and exclusion layers overlap")
    roof_layers = {
        str(p.get("dxf_layer")).strip().casefold()
        for p in plane_specs if isinstance(p, dict) and p.get("dxf_layer") is not None
    }
    overlap = (out["obstacles"] | out["exclusions"]) & roof_layers
    if overlap:
        raise ValueError("dxf_layers role layer overlaps a roof plane layer")
    return out["obstacles"], out["exclusions"]


def _watertight_obstacle(mesh: dict) -> None:
    """Fail closed unless every obstacle prism edge has exactly two incident faces."""
    verts, faces = mesh.get("vertices"), mesh.get("triangles")
    if not isinstance(verts, list) or not isinstance(faces, list) or not faces:
        raise ValueError("DXF obstacle prism is empty")
    edges: dict[tuple[int, int], int] = {}
    for face in faces:
        if not isinstance(face, (list, tuple)) or len(face) != 3:
            raise ValueError("DXF obstacle prism contains an invalid triangle")
        for a, b in zip(face, face[1:] + face[:1]):
            if a == b or not (0 <= a < len(verts) and 0 <= b < len(verts)):
                raise ValueError("DXF obstacle prism contains an invalid edge")
            edge = tuple(sorted((a, b)))
            edges[edge] = edges.get(edge, 0) + 1
    if any(count != 2 for count in edges.values()):
        raise ValueError("DXF obstacle prism is not watertight")


def _obstacle_roof_base_z(xy: list[tuple[float, float]], resolved_planes: list[dict] | None) -> float:
    if not resolved_planes or not xy:
        return 0.0
    cx = sum(p[0] for p in xy) / len(xy)
    cy = sum(p[1] for p in xy) / len(xy)
    for plane in resolved_planes:
        poly = plane.get("roof_polygon")
        if poly and point_in_polygon(cx, cy, poly):
            return float(plane.get("eave_height_m") or 0.0)
    return 0.0


def _extract_dxf_obstacle_exclusions(
    raw: bytes,
    *,
    unit_scale: float,
    obstacle_layers: set[str],
    exclusion_layers: set[str],
    resolved_planes: list[dict] | None = None,
) -> tuple[list[dict], list[list[tuple[float, float]]], dict[str, int]]:
    """Extract selected closed DXF polygons into solid obstacle meshes and keepout polygons."""
    if not obstacle_layers and not exclusion_layers:
        return [], [], {"obstacles": 0, "exclusions": 0, "assumed_heights": 0}
    from pvsyst_auto.scene.dxf_geometry import _extrude_3d_prism

    units, blocks, roots = require_rust_core().parse_dxf_document_rs(raw.decode("utf-8-sig"))
    blocks = {k: dict(b, entities=list(_polylines(b["entities"]))) for k, b in blocks.items()}
    expanded, _ = _expand_dxf_entities(list(_polylines(roots)), blocks)
    found: dict[str, int] = {key: 0 for key in obstacle_layers | exclusion_layers}
    obstacles, exclusions = [], []
    serial = 0
    for item in expanded:
        if item.get("type") != "CURVE" or not item.get("closed"):
            continue
        layer = str(item.get("layer", "0"))
        key = layer.casefold()
        if key not in found:
            continue
        pts = item.get("pts") or []
        if len(pts) < 3:
            continue
        xy = [(float(x) * unit_scale, float(y) * unit_scale) for x, y, _ in pts]
        if key in exclusion_layers:
            if max(float(p[2]) for p in pts) - min(float(p[2]) for p in pts) > 1e-6 / unit_scale:
                raise ValueError("Non-horizontal DXF exclusion polygon on layer " + layer)
            poly = validate_site_polygon(xy)
            if is_self_intersecting_polygon(poly):
                raise ValueError("Self-intersecting DXF exclusion polygon on layer " + layer)
            exclusions.append(poly)
            found[key] += 1
            continue

        zs = [float(z) * unit_scale for _, _, z in pts]
        zmin, zmax = min(zs), max(zs)
        if zmax > zmin + 1e-9:
            z_base, height, assumed = zmin, zmax - zmin, False
        elif zmin > 0.0:
            z_base, height, assumed = 0.0, zmin, False
        else:
            z_base = _obstacle_roof_base_z(xy, resolved_planes)
            height, assumed = _DXF_MULTIPLANE_DEFAULT_OBSTACLE_HEIGHT_M, True
        poly3 = [(x * unit_scale, y * unit_scale, z_base) for x, y, _ in pts]
        prism = _extrude_3d_prism(poly3, (0.0, 0.0, height))
        if prism is None:
            raise ValueError("DXF obstacle layer " + layer + " does not define a valid prism")
        verts, faces = prism
        serial += 1
        mesh = {"kind": "mesh", "name": f"DXF_Obs_{serial}", "vertices": verts, "triangles": faces}
        _watertight_obstacle(mesh)
        obstacles.append(mesh)
        found[key] += 1
        if assumed:
            found.setdefault("__assumed_heights__", 0)
            found["__assumed_heights__"] += 1

    missing = [layer for layer, n in found.items() if not layer.startswith("__") and n == 0]
    if missing:
        raise ValueError("Unknown or empty DXF layer(s): " + ", ".join(sorted(missing)))
    return obstacles, exclusions, {
        "obstacles": len(obstacles),
        "exclusions": len(exclusions),
        "assumed_heights": found.get("__assumed_heights__", 0),
    }


def resolve_dxf_multiplane_bundle(
    workspace: Path, cfg: dict,
) -> tuple[list[dict], list[dict], list[list[tuple[float, float]]], dict | None]:
    """Resolve roof planes plus explicitly mapped obstacle/exclusion DXF layers in one read."""
    specs = cfg.get("planes")
    if not isinstance(specs, list):
        raise ValueError("planes must be a list")
    obstacle_layers, exclusion_layers = _validate_dxf_role_layers(cfg, specs)
    if obstacle_layers or exclusion_layers:
        if not cfg.get("dxf_name"):
            raise ValueError("dxf_layers requires auto_layout.dxf_name")
        if workspace is None:
            raise ValueError("auto_layout.dxf_name requires a workspace")
    # Preserve the original two-tuple resolver contract for callers not using role layers.
    if not obstacle_layers and not exclusion_layers:
        resolved, coverage = resolve_dxf_plane_specs(workspace, cfg)
        return resolved, [], [], coverage

    name = cfg.get("dxf_name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("dxf_name must be a nonempty filename")
    workspace_file(workspace, "UserData", name, ".dxf")
    path = workspace / "UserData" / name
    if is_reparse_point(path) or is_reparse_point(path.parent):
        raise ValueError("DXF source must not use symbolic links")
    _, raw = read_bounded_cad_bytes(workspace, name, ".dxf")
    wanted = {
        str(p["dxf_layer"]).casefold()
        for p in specs
        if isinstance(p, dict) and p.get("dxf_layer") is not None
    }
    if any(not isinstance(p, dict) or not isinstance(p.get("dxf_layer"), str) or not p["dxf_layer"].strip()
           for p in specs if isinstance(p, dict) and p.get("dxf_layer") is not None):
        raise ValueError("dxf_layer must be a nonempty layer name")
    if not wanted:
        raise ValueError("dxf_layers requires at least one plane with dxf_layer")
    scale, rings, names = _boundaries(raw, cfg.get("dxf_unit_scale"), wanted)
    resolved, matched, count = deepcopy(specs), {}, 0
    for p in resolved:
        layer = p.pop("dxf_layer", None)
        if layer is None:
            continue
        if any(p.get(k) is not None for k in ("roof_polygon", "length_m", "width_m", "roof_mesh")):
            raise ValueError("dxf_layer cannot be combined with another plane geometry source")
        key = layer.casefold()
        outer, holes = _nested_rings(rings.get(key), layer)
        p["roof_polygon"] = outer
        p["exclusion_zones"] = list(p.get("exclusion_zones") or []) + holes
        count += len(holes)
        matched[p["name"]] = names[key]
    obstacles, exclusions, counts = _extract_dxf_obstacle_exclusions(
        raw, unit_scale=scale, obstacle_layers=obstacle_layers, exclusion_layers=exclusion_layers,
        resolved_planes=resolved,
    )
    covered = dict(source="dxf_multiplane", dxf_name=Path(name).name, unit_scale=scale,
                   planes_bound=list(matched), holes_extracted=count, layers_matched=matched,
                   unmatched_closed_layers=sorted(
                       names[k] for k in names.keys() - wanted - obstacle_layers - exclusion_layers
                   ), fidelity_status="verified",
                   dxf_obstacles_extracted=counts["obstacles"],
                   dxf_exclusions_extracted=counts["exclusions"],
                   dxf_obstacles_assumed_height=counts["assumed_heights"],
                   dxf_obstacle_default_height_m=_DXF_MULTIPLANE_DEFAULT_OBSTACLE_HEIGHT_M)
    return resolved, obstacles, exclusions, covered
