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
