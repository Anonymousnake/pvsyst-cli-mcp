"""Bounded multi-elevation layout; pack in one rigid frame and wire globally."""
from __future__ import annotations

from copy import deepcopy
from itertools import zip_longest
from pathlib import Path
from typing import Any

from pvsyst_auto.scene._roof_planes import prepare_planes, slab_from_sheet, validate_house_topology
from pvsyst_auto.scene.roof_geometry import extract_mesh_roof_surface, rotate_obstacles_xy, rotate_xy
from pvsyst_auto.scene.roof_layout import (
    _build_string_layout, _target_modules_for_blocks, plan_roof_auto_layout,
)


def _point(point, pivot, degrees):
    x, y = rotate_xy(point[0]-pivot[0], point[1]-pivot[1], degrees)
    return [x+pivot[0], y+pivot[1], *point[2:]]


def _mesh(mesh, pivot, degrees):
    return {**mesh, "vertices": [_point(v, pivot, degrees) for v in mesh["vertices"]]}


def _pack_gable_faces(planes, pivot, cfg, workspace, geom, series, obstacles, shading, exact, budget):
    """Normalize each face for the single-plane planner, then select its whole strings."""
    if cfg.get("mode") != "roof_flush" or budget < 2:
        raise ValueError("Gable requires roof_flush and max_tables >= 2")
    if exact is not None and (set(exact) != {1, 2} or any(type(k) is not int for k in exact) or any(
        type(n) is not int or n <= 0 or n % series for n in exact.values()
    )):
        raise ValueError("Exact gable totals require positive whole strings on both orientations")
    wp = float(geom.get("nom_power", 0))
    target = cfg.get("target_dc_kw")
    if target is not None and wp <= 0:
        raise ValueError("target_dc_kw requires positive module power")
    args_by_face, angles, raw, capacities = [], [], [], []
    ridge = planes[0]["gable_ridge"]
    elevations = []
    for p in planes:
        sheet = p["gable_surface_mesh"]
        ctx = extract_mesh_roof_surface([sheet], roof_mesh_name=sheet["name"])
        ox, oy, oz = ctx["origin_3d"]
        nx, ny, nz = ctx["normal"]
        heights = [oz - ((x-ox)*nx + (y-oy)*ny)/nz for x, y in (ridge["start_xy"], ridge["end_xy"])]
        if elevations and max(abs(a-b) for a, b in zip(elevations, heights)) > 1e-5:
            raise ValueError("Gable roof meshes must meet at the same elevation along the ridge")
        elevations = heights
        angle = ctx["rotation_deg"]
        angles.append(angle)
        roof = {k: v for k, v in p["roof"].items()
                if k not in ("length_m", "width_m", "roof_polygon", "dxf_name")}
        roof.update(roof_mesh=sheet["name"], roof_azimuth_deg=0.)
        roof["exclusion_zones"] = [[_point(xy, pivot, -angle) for xy in ring]
                                   for ring in roof.get("exclusion_zones") or ()]
        part_cfg = dict(cfg, roof=roof, max_tables=min(budget-1, p["cap"]))
        part_cfg.pop("planes", None)
        part_cfg.pop("target_dc_kw", None)
        args = dict(workspace=workspace, auto_layout=part_cfg, module_geometry=geom,
                    modules_per_string=series, shading_mode=shading,
                    existing_house={"kind": "mesh", "meshes": [_mesh(sheet, pivot, -angle)]},
                    existing_obstacles=rotate_obstacles_xy(obstacles or [], *pivot, -angle))
        args_by_face.append(args)

        def collect(blocks, **kw):
            raw.append((blocks, kw))
            return []
        plan_roof_auto_layout(**args, _block_selector=collect)
        if target is not None and exact is None:
            blocks, kw = raw[-1]
            available = _target_modules_for_blocks(blocks, **kw)
            capacities.append(sum(b["rows"]*b["cols"] for b in available)//series)
    if capacities:
        goal = min(sum(capacities), int((float(target)*1000+1e-6)/(series*wp)))
        if goal < 2:
            raise ValueError("target_dc_kw cannot fit one string on each gable face")
        k = max(1, goal-capacities[1], min(goal-1, capacities[0], round(goal*capacities[0]/sum(capacities))))
        exact = {1: k*series, 2: (goal-k)*series}

    def select(i, cap):
        blocks, kw = raw[i]
        stats = {}
        chosen = _target_modules_for_blocks(blocks[:cap], **{
            **kw, "max_tables": cap, "exact_total": exact[i+1] if exact else None, "alignment_stats": stats})
        return chosen, stats.get("modules_removed", 0)

    caps = [a["auto_layout"]["max_tables"] for a in args_by_face]
    chosen = [select(i, cap) for i, cap in enumerate(caps)]
    if sum(len(blocks) for blocks, _ in chosen) > budget:
        # Search only the two small lists of candidate blocks, not the roof grids.
        best = None
        for c in range(max(1, budget-caps[1]), min(caps[0], budget-1)+1):
            try:
                pair = [select(0, c), select(1, budget-c)]
            except ValueError:
                continue
            score = sum(b["rows"]*b["cols"] for blocks, _ in pair for b in blocks)
            if best is None or score > best[0]:
                best = score, pair
        if best is None:
            raise ValueError("Gable whole strings cannot fit the combined max_tables budget")
        chosen = best[1]
    packed = []
    for args, (blocks, _) in zip(args_by_face, chosen):
        part = plan_roof_auto_layout(**args, _block_selector=lambda *a, **kw: blocks)
        if abs(part["coordinate_transform"]["rot_delta_deg"]) > 1e-6:
            raise ValueError("Unexpected rotation in gable face packing")
        packed.append(part)
    return packed, angles, sum(removed for _, removed in chosen)


def _gable_layout(planes, pivot, cfg, workspace, geom, series, house, obstacles, shading, exact, budget):
    """Author meshes, obstacles and tables in the common native scene frame of face 1."""
    packed, angles, removed = _pack_gable_faces(planes, pivot, cfg, workspace, geom, series, obstacles,
                                                shading, exact, budget)
    wp = float(geom.get("nom_power", 0))
    anchor = angles[0]
    selected = {p["mesh"]["name"] for p in planes if p.get("mesh")}
    meshes = [_mesh(m, pivot, -anchor) for m in (house or {}).get("meshes", []) if m["name"] not in selected]
    walls, tables, wiring, subs, rows, orientations = [], [], [], [], [], []
    start = 1
    for oid, (p, angle, part) in enumerate(zip(planes, angles, packed), 1):
        name = p["name"]
        # Native table_profiles uses source.azimuth - group.azimuth in house XY.
        delta = angle-anchor
        # The sheet normal is ENU: rotation_deg is positive toward east,
        # whereas electrical PVsyst azimuth is positive toward west.
        az = (180-angle) % 360-180
        tilt = part["orientations"][0]["tilt_deg"]
        orientations.append(dict(id=oid, orientation_id=oid, tilt_deg=tilt, azimuth_deg=az))
        meshes.extend(_mesh(p[k], pivot, -anchor) for k in ("gable_slab_mesh", "gable_surface_mesh"))
        group = [{**t, "name": name+"_"+t["name"], "orientation_id": oid, "source_subarray_id": oid,
                  "origin_m": _point(t["origin_m"], pivot, delta)} for t in part["layout"]["tables"]]
        tables.extend(group)
        mapped, size = _build_string_layout(group, subarray_id=oid, modules_per_string=series, start_string_id=start)
        wiring.extend(mapped)
        start += size
        subs.append(dict(subarray_id=oid, orientation_id=oid, n_mod_serie=series, n_string_ch=size))
        info = part["summary"]
        for j, wall in enumerate(rotate_obstacles_xy((part["obstacles"] or [])[:info["parapet_wall_count"]],
                                                      *pivot, delta), 1):
            walls.append({**wall, "name": f"RoofParapet_{name}_{j:02}"})
        rows.append(dict(name=name, orientation_id=oid, tilt_deg=tilt, azimuth_deg=az,
                         eave_height_m=p["roof"]["eave_height_m"], modules=size*series, module_count=size*series,
                         **{k: info[k] for k in ("installed_dc_kw", "table_count", "roof_area_m2", "roof_gross_area_m2")}))
    obs = walls + rotate_obstacles_xy(obstacles or [], *pivot, -anchor)
    if len(obs) > 64 or len({m["name"].casefold() for m in meshes}) != len(meshes):
        raise ValueError("Gable obstacle limit or mesh name collision")
    out = {"kind": "mesh", "meshes": meshes}
    validate_house_topology(out, tables, obs)
    transform = dict(mode="roof_flush", uv_center_xy=list(pivot), rotation_center_xy=list(pivot),
                     world_center_xy=list(pivot), origin_3d_xy=[0., 0.], rot_delta_deg=-anchor,
                     roof_azimuth_deg=0.,
                     applied_azimuth_deg=orientations[0]["azimuth_deg"], auto_optimized=False,
                     tilt_deg=orientations[0]["tilt_deg"], module_geometry={k: geom[k] for k in ("width_m", "length_m")})
    total = (start-1)*series
    area = round(sum(r["roof_area_m2"] for r in rows), 2)
    collector = round(total*geom["width_m"]*geom["length_m"], 2)
    ridge = deepcopy(planes[0]["gable_ridge"])
    summary = dict(mode="roof_flush", roof_source="multi_plane", multi_plane=True, gable=True, stepped=False,
                   gable_ridge=ridge, ridge=deepcopy(ridge), ridge_coordinate_frame="input_enu",
                   plane_count=2, planes=rows, orientations=deepcopy(orientations),
                   table_count=len(tables), total_modules=total, total_strings=start-1, modules_per_string=series,
                   installed_dc_kw=round(total*wp/1000, 4), parapet_wall_count=len(walls), roof_area_m2=area,
                   roof_gross_area_m2=round(sum(r["roof_gross_area_m2"] for r in rows), 2), collector_area_m2=collector,
                   gcr=round(collector/area, 4) if area else 0., pitch_m=packed[0]["summary"]["pitch_m"],
                   shading_mode=shading or "module_layout", coordinate_transform=deepcopy(transform))
    if cfg.get("string_aligned_tables"):
        summary.update(string_aligned_tables=True, modules_removed_for_string_alignment=removed,
                       dc_kw_removed_for_string_alignment=round(removed*wp/1000, 4))
    return dict(house=out, layout={"tables": tables}, obstacles=obs or None, orientations=orientations,
                subarrays=subs, string_layout={"tables": wiring} if summary["shading_mode"] == "module_layout" else None,
                coordinate_transform=transform, shading_mode=summary["shading_mode"], summary=summary)


def plan_multiplane_roof_auto_layout(
    *, workspace: Path, auto_layout: dict[str, Any], module_geometry: dict[str, Any],
    modules_per_string: int, existing_house: dict[str, Any] | None = None,
    existing_obstacles: list[dict[str, Any]] | None = None, shading_mode: str | None = None,
    exact_modules_by_orient: dict[int, int] | None = None,
) -> dict[str, Any]:
    if existing_house is not None and existing_house.get("kind") != "mesh":
        raise ValueError("Multi-plane layouts can only extend an existing mesh house")
    source_cfg = deepcopy(auto_layout)
    dxf_obstacles, dxf_exclusions, coverage = [], [], None
    if source_cfg.get("dxf_layers") is not None:
        from pvsyst_auto.scene._roof_dxf_planes import resolve_dxf_multiplane_bundle

        resolved_specs, dxf_obstacles, dxf_exclusions, coverage = resolve_dxf_multiplane_bundle(
            workspace, source_cfg,
        )
        source_cfg["planes"] = resolved_specs
        for plane in source_cfg["planes"]:
            if dxf_exclusions:
                plane["exclusion_zones"] = [
                    *(plane.get("exclusion_zones") or ()), *deepcopy(dxf_exclusions)
                ]
        for key in ("dxf_name", "dxf_unit_scale", "dxf_layers", "dxf_layer"):
            source_cfg.pop(key, None)
        planes, pivot = prepare_planes(source_cfg, existing_house, workspace=workspace)
        if coverage is not None:
            planes[0]["dxf_cad_coverage"] = coverage
    else:
        planes, pivot = prepare_planes(source_cfg, existing_house, workspace=workspace)
        coverage = planes[0].get("dxf_cad_coverage")
        for key in ("dxf_name", "dxf_unit_scale", "dxf_layers", "dxf_layer"):
            source_cfg.pop(key, None)
    auto_layout = source_cfg
    combined_obstacles = [*dxf_obstacles, *(existing_obstacles or ())]
    budget = auto_layout.get("max_tables", 64)
    if type(budget) is not int or not 1 <= budget <= 64:
        raise ValueError("max_tables must be 1..64")
    if type(modules_per_string) is not int or modules_per_string < 1:
        raise ValueError("modules_per_string must be a positive integer")
    if len(combined_obstacles) > 64:
        raise ValueError("Combined obstacle count exceeds 64")
    if len(planes) == 2 and all(p.get("gable") for p in planes):
        result = _gable_layout(planes, pivot, auto_layout, workspace, module_geometry, modules_per_string,
                             existing_house, combined_obstacles, shading_mode, exact_modules_by_orient, budget)
        if coverage is not None:
            result["summary"]["cad_coverage"] = coverage
        return result
    mode = auto_layout.get("mode", "roof_flat_tilted")
    # Arbitrary physical roof-flush orientations are handled by a dedicated
    # scene helper.  Keep the one-cluster and established gable paths untouched.
    if mode == "roof_flush":
        from pvsyst_auto.scene._roof_multi_orient import cluster_orientations, plan_arbitrary_roof_flush
        if len(cluster_orientations(planes)) > 1:
            result = plan_arbitrary_roof_flush(
                workspace=workspace, auto_layout=auto_layout, planes=planes, pivot=pivot,
                module_geometry=module_geometry, modules_per_string=modules_per_string,
                existing_house=existing_house, existing_obstacles=combined_obstacles,
                shading_mode=shading_mode, exact_modules_by_orient=exact_modules_by_orient,
            )
            if coverage is not None:
                result["summary"]["cad_coverage"] = coverage
            return result
    faces = 2 if mode == "roof_flat_dome" else 1
    if exact_modules_by_orient is not None and (
        set(exact_modules_by_orient) != set(range(1, faces+1)) or
        len(set(exact_modules_by_orient.values())) != 1
    ):
        raise ValueError("Exact totals must cover every orientation (equal totals for dome)")
    aligned = bool(auto_layout.get("string_aligned_tables"))
    wp = float(module_geometry.get("nom_power", 0.0))
    targets = auto_layout.get("target_dc_kw")
    if targets is not None and wp <= 0:
        raise ValueError("target_dc_kw requires positive module power")
    step = None

    def plan(p, selector):
        # Both passes use exactly the same frame and deterministic candidate grid.
        cfg = {k: v for k, v in auto_layout.items() if k != "planes"}
        cfg.update(roof=p["roof"], max_tables=max(faces, min(budget, p["cap"])))
        return plan_roof_auto_layout(
            workspace=workspace, auto_layout=cfg, module_geometry=module_geometry,
            modules_per_string=modules_per_string, shading_mode=shading_mode,
            existing_house={"kind": "mesh", "meshes": [p["mesh"]]} if p["mesh"] else None,
            existing_obstacles=combined_obstacles, _world_pivot=pivot, _block_selector=selector,
        )

    batches = []
    for p in planes:
        def collect(blocks, **kw):
            nonlocal step
            step = kw["col_step_u"]
            batches.append([dict(b, plane=p["name"]) for b in blocks[:p["cap"]//faces]])
            return []
        plan(p, collect)
    # Allocate paired dome faces atomically; a large first plane cannot starve its peers.
    pool = [b for row in zip_longest(*batches) for b in row if b is not None][:budget//faces]
    stats = {}
    kept = _target_modules_for_blocks(
        pool, n_mod_serie=modules_per_string, exact_total=(exact_modules_by_orient or {}).get(1),
        target_dc_kw=None if targets is None else targets/faces, module_wp=wp, col_step_u=step,
        max_tables=budget//faces, orient_label="Multi-plane roof", string_aligned_tables=aligned,
        alignment_stats=stats,
    )
    meshes, tables, parapets, rows = [], [], [], []
    transform = orientations = first = None
    for p in planes:
        name = p["name"]
        blocks = [b for b in kept if b["plane"] == name]
        if len(blocks)*faces > p["cap"]:
            raise ValueError(f"String-aligned split exceeds {name} max_tables")
        part = plan(p, lambda *a, **kw: blocks)
        if first is None:
            first = part["summary"]
            transform = deepcopy(part["coordinate_transform"])
            transform.update(rotation_center_xy=list(pivot), world_center_xy=list(pivot),
                             uv_center_xy=list(pivot), origin_3d_xy=[0., 0.])
            transform.pop("plane_basis", None)  # no single 3-D origin describes every roof
            orientations = part["orientations"]
        rename = {}
        for m in part["house"]["meshes"]:
            old = m["name"]
            if p["mesh"] and old == p["mesh"]["name"]:
                meshes.append(slab_from_sheet(m, f"RoofSlab_{name}"))
                new = "RoofSurface_" + name
            else:
                prefix, sep, idx = old.rpartition("_")
                new = f"{prefix}_{name}_{idx}" if sep and idx.isdigit() else f"{old}_{name}"
            meshes.append({**m, "name": new})
            rename[old] = new
        count = 0
        for t in part["layout"]["tables"]:
            tables.append({**t, "name": name + "_" + t["name"], "roof_mesh": rename[t["roof_mesh"]]})
            count += t["module_columns"]*t["module_rows"]
        info = part["summary"]
        for j, wall in enumerate((part["obstacles"] or [])[:info["parapet_wall_count"]], 1):
            parapets.append({**wall, "name": f"RoofParapet_{name}_{j:02}"})
        rows.append(dict(name=name, eave_height_m=p["roof"]["eave_height_m"],
                         roof_gross_area_m2=info["roof_gross_area_m2"], roof_area_m2=info["roof_area_m2"],
                         table_count=info["table_count"], module_count=count, installed_dc_kw=round(count*wp/1000, 4)))

    delta = transform["rot_delta_deg"]
    originals = {p["mesh"]["name"] for p in planes if p["mesh"]}
    for m in (existing_house or {}).get("meshes", []):
        if m["name"] not in originals:
            rotated = rotate_obstacles_xy([{**m, "kind": "mesh"}], *pivot, delta)[0]
            meshes.append({**m, "vertices": rotated["vertices"]})
    if len({m["name"].casefold() for m in meshes}) != len(meshes):
        raise ValueError("House mesh name collision")
    obs = parapets + rotate_obstacles_xy(combined_obstacles, *pivot, delta)
    if len(obs) > 64:
        raise ValueError("Combined parapet and roof obstacles exceed 64")
    house = {"kind": "mesh", "meshes": meshes}
    validate_house_topology(house, tables, obs)
    strings, subs, start = [], [], 1
    shading = shading_mode or "module_layout"
    for oid in range(1, faces+1):
        group = [t for t in tables if t.get("orientation_id", 1) == oid]
        mapped, size = _build_string_layout(group, subarray_id=oid, modules_per_string=modules_per_string,
                                            start_string_id=start)
        strings.extend(mapped)
        subs.append(dict(subarray_id=oid, orientation_id=oid, n_mod_serie=modules_per_string, n_string_ch=size))
        start += size
    count = sum(r["module_count"] for r in rows)
    area = round(sum(r["roof_area_m2"] for r in rows), 2)
    collector = round(count*module_geometry["width_m"]*module_geometry["length_m"], 2)
    summary = dict(mode=mode, roof_source="multi_plane", multi_plane=True, plane_count=len(planes), planes=rows,
                   gable=False, stepped=len({r["eave_height_m"] for r in rows}) > 1,
                   roof_area_m2=area, roof_gross_area_m2=round(sum(r["roof_gross_area_m2"] for r in rows), 2),
                   table_count=len(tables), total_modules=count, modules_per_string=modules_per_string,
                   total_strings=start-1, parapet_wall_count=len(parapets), installed_dc_kw=round(count*wp/1000, 4),
                   pitch_m=first["pitch_m"], collector_area_m2=collector, gcr=round(collector/area, 4) if area else 0,
                   shading_mode=shading, coordinate_transform=deepcopy(transform))
    if coverage is not None:
        summary["cad_coverage"] = coverage
    if aligned:
        removed = stats.get("modules_removed", 0)*faces
        summary.update(string_aligned_tables=True, modules_removed_for_string_alignment=removed,
                       dc_kw_removed_for_string_alignment=round(removed*wp/1000, 4))
    return dict(house=house, layout={"tables": tables}, obstacles=obs or None, orientations=orientations,
                subarrays=subs, string_layout={"tables": strings} if shading == "module_layout" else None,
                coordinate_transform=transform, shading_mode=shading, summary=summary)
