"""Normalize named roofs in a common site frame before packing."""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
import math
import re

from pvsyst_auto.scene._surface_topology import face_normal, validate_scene_surfaces
from pvsyst_auto.scene.reader import validate_site_polygon
from pvsyst_auto.scene.roof_geometry import ensure_ccw, extract_mesh_roof_surface, net_polygon_area_2d
from pvsyst_auto.validation import finite_number


def prepare_planes(cfg, house, *, workspace=None):
    specs = cfg.get("planes")
    if not isinstance(specs, list) or not 2 <= len(specs) <= 8 or cfg.get("roof") is not None:
        raise ValueError("Provide 2..8 named planes instead of roof")
    from ._roof_dxf_planes import resolve_dxf_plane_specs
    specs, coverage = resolve_dxf_plane_specs(workspace, cfg)
    if cfg.get("auto_optimize_azimuth"):
        raise ValueError("Multi-plane layouts require one fixed shared azimuth")
    mode = cfg.get("mode", "roof_flat_tilted")
    from ._roof_gable import is_gable_plane_pair, prepare_gable_pair

    if cfg.get("gable_ridge_axis") is not None and (mode != "roof_flush" or len(specs) != 2):
        raise ValueError("gable_ridge_axis requires mode='roof_flush' with 2 opposite-slope planes sharing a ridge")
    measured_azimuths = {}
    parts = (house or {}).get("meshes", [])
    out, names, sources = [], set(), set()
    for spec in specs:
        if not isinstance(spec, dict) or not isinstance(spec.get("name"), str):
            raise ValueError("Each plane must declare a string name")
        roof = {k: deepcopy(v) for k, v in spec.items() if v is not None}
        name = re.sub(r"[^A-Za-z0-9_]+", "_", roof.pop("name", "")).strip("_")
        if not name or len(name) > 64 or name.casefold() in names:
            raise ValueError("Plane names must be nonempty and unique after sanitizing")
        names.add(name.casefold())
        source = roof.get("roof_mesh")
        box = "length_m" in roof or "width_m" in roof
        if sum((source is not None, box, "roof_polygon" in roof)) != 1:
            raise ValueError(f"{name}: choose a polygon, length/width, or roof_mesh")
        if not box and "origin_xy_m" in roof:
            raise ValueError("origin_xy_m is only valid with length_m and width_m")
        mesh = None
        if source is not None:
            matches = [m for m in parts if m["name"] == source]
            if len(matches) != 1 or source in sources:
                raise ValueError(f"Unknown, ambiguous or reused roof_mesh {source!r}")
            sources.add(source)
            mesh = matches[0]
            ctx = extract_mesh_roof_surface([mesh], roof_mesh_name=source)
            if any(face_normal(mesh["vertices"], f)[2] <= 0 for f in mesh["triangles"]):
                raise ValueError(f"{source}: selected roof sheet contains a non-upward face")
            poly = [tuple(ctx["origin_3d"][k] + u*ctx["u_hat"][k] + v*ctx["v_hat"][k]
                          for k in (0, 1)) for u, v in ctx["polygon_uv"]]
            measured_azimuths[name] = ((180.0 - ctx["rotation_deg"]) % 360.0) - 180.0
            roof.update(roof_tilt_deg=ctx["tilt_deg"], eave_height_m=ctx["z_floor"])
        elif box:
            if "length_m" not in roof or "width_m" not in roof:
                raise ValueError("length_m and width_m are both required")
            x, y = (finite_number(v, "origin_xy_m") for v in roof.pop("origin_xy_m", [0.0, 0.0]))
            l = finite_number(roof.pop("length_m"), "length_m", positive=True)
            w = finite_number(roof.pop("width_m"), "width_m", positive=True)
            poly = [[x, y], [x+l, y], [x+l, y+w], [x, y+w]]
        else:
            poly = roof["roof_polygon"]
        poly = ensure_ccw(validate_site_polygon(poly))
        if source is None:
            roof["roof_polygon"] = poly
        finite_number(roof.setdefault("eave_height_m", 4.0), "eave_height_m", positive=True)
        tilt = roof.setdefault("roof_tilt_deg", 0.0)
        az = roof.setdefault("roof_azimuth_deg", 0.0)
        finite_number(tilt, "roof_tilt_deg", minimum=0, maximum=60)
        finite_number(az, "roof_azimuth_deg", minimum=-180, maximum=180)
        if mode != "roof_flush" and abs(tilt) > 1e-6:
            raise ValueError(f"{mode} requires flat roof planes")
        cap = roof.pop("max_tables", 64)
        if type(cap) is not int or not 1 <= cap <= 64:
            raise ValueError("Plane max_tables must be 1..64")
        out.append(dict(name=name, roof=roof, poly=poly, mesh=mesh, cap=cap, tilt=tilt, az=az))

    if coverage is not None:
        out[0]["dxf_cad_coverage"] = coverage

    # A mesh's physical normal, not the historical default heading, establishes
    # whether two mesh-backed faces form a gable. Keep legacy planes unchanged.
    candidate = [dict(p, az=measured_azimuths[p["name"]])
                 if p["mesh"] and "roof_azimuth_deg" not in spec else p
                 for p, spec in zip(out, specs)]
    if is_gable_plane_pair(candidate, cfg):
        for p in candidate:
            p["roof"]["roof_azimuth_deg"] = p["az"]
        points = [pt for p in candidate for pt in p["poly"]]
        pivot = tuple(sum(pt[k] for pt in points)/len(points) for k in (0, 1))
        return prepare_gable_pair(candidate, cfg), pivot
    if cfg.get("gable_ridge_axis") is not None:
        raise ValueError("gable_ridge_axis requires mode='roof_flush' with 2 opposite-slope planes sharing a ridge")

    def intercept(r):
        return r["roof"]["eave_height_m"] - min(y for _, y in r["poly"])*math.tan(math.radians(r["roof"]["roof_tilt_deg"]))

    # Flat roof modes have historically shared one orientation.  roof_flush
    # additionally accepts independent physical sheets; the arbitrary-orientation
    # workflow annotates and packs those sheets after this normalization.
    if mode != "roof_flush":
        for i, p in enumerate(out):
            for q in out[:i]:
                if abs(p["tilt"]-q["tilt"]) > 0.5 or abs((p["az"]-q["az"]+180)%360-180) > 0.5:
                    raise ValueError("All planes require one shared roof tilt and azimuth (within 0.5 degrees)")
            p["roof"]["roof_azimuth_deg"] = out[0]["az"]
            if not p["mesh"]:
                p["roof"]["roof_tilt_deg"] = out[0]["tilt"]
    else:
        # Keep same-orientation roof_flush byte-for-byte compatible: normalize
        # only values that are already within the legacy clustering tolerance.
        from ._roof_multi_orient import cluster_orientations
        clusters = cluster_orientations(out)
        if len(clusters) == 1:
            p0 = out[0]
            for p in out:
                p["roof"]["roof_azimuth_deg"] = p0["az"]
                if not p["mesh"]:
                    p["roof"]["roof_tilt_deg"] = p0["tilt"]
    # Independent roof-flush orientations use the dedicated z-aware overlap
    # gate. This handles equal eave heights with different headings, which the
    # historical shared-intercept check correctly rejected.
    if mode == "roof_flush" and len(clusters) > 1:
        from ._roof_multi_orient import prepare_multi_orientation_planes
        prepared, _ = prepare_multi_orientation_planes(out)
        points = [pt for p in prepared for pt in p["poly"]]
        return prepared, tuple(sum(pt[k] for pt in points) / len(points) for k in (0, 1))
    for p in out:
        cuts = p["roof"].setdefault("exclusion_zones", [])
        for q in out:
            if q is p:
                continue
            gross = net_polygon_area_2d(p["poly"], [])
            if gross - net_polygon_area_2d(p["poly"], [q["poly"]]) < 1e-8:
                continue
            # Compare both planes over the footprint; sloping planes with
            # different intercepts are ordered by height at a common Y.
            diff = intercept(q) - intercept(p)
            if abs(diff) < 1e-6:
                raise ValueError("Overlapping coplanar roofs are ambiguous")
            if diff > 0:
                cuts.append(q["poly"])
    points = [pt for p in out for pt in p["poly"]]
    return out, tuple(sum(pt[k] for pt in points)/len(points) for k in (0, 1))


def slab_from_sheet(sheet, name):
    """Extrude the actual triangulated roof, including all courtyard boundaries."""
    top = sheet["vertices"]
    n = len(top)
    faces, edges = [], set()
    for a, b, c in sheet["triangles"]:
        faces.extend(([a+n, b+n, c+n], [a, c, b]))
        for i, j in ((a, b), (b, c), (c, a)):
            if (j, i) in edges:
                edges.remove((j, i))
            else:
                edges.add((i, j))
    for i, j in sorted(edges):
        faces.extend(([i, j, j+n], [i, j+n, i+n]))
    return {"name": name, "vertices": [[x, y, 0.] for x, y, _ in top] + deepcopy(top), "triangles": faces}

def validate_house_topology(house, tables, obstacles=None):
    """Apply the shared surface gate, plus the stronger generated-solid/sheet contracts."""
    result = validate_scene_surfaces(house, obstacles)
    by_name = {mesh["name"]: mesh for mesh in house["meshes"]}
    for name, mesh in by_name.items():
        if not name.startswith("RoofSlab_"):
            continue
        directed = Counter((i, j) for face in mesh["triangles"] for i, j in zip(face, face[1:] + face[:1]))
        if any(n != 1 or directed[j, i] != 1 for (i, j), n in directed.items()):
            raise ValueError(f"{name}: generated slab is not watertight")
    for name in {table["roof_mesh"] for table in tables}:
        mesh = by_name[name]
        if any(face_normal(mesh["vertices"], f)[2] <= 0 for f in mesh["triangles"]):
            raise ValueError(f"{name}: table supports must be upward-facing")
        extract_mesh_roof_surface([mesh], roof_mesh_name=name)
    return result
