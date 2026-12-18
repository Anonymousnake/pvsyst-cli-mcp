"""Bounded multi-elevation layout; pack in one rigid frame and wire globally."""
from __future__ import annotations

from copy import deepcopy
from itertools import zip_longest
from pathlib import Path
from typing import Any

from pvsyst_auto.scene._roof_planes import prepare_planes, slab_from_sheet, validate_house_topology
from pvsyst_auto.scene.roof_geometry import rotate_obstacles_xy
from pvsyst_auto.scene.roof_layout import (
    _build_string_layout, _target_modules_for_blocks, plan_roof_auto_layout,
)


def plan_multiplane_roof_auto_layout(
    *, workspace: Path, auto_layout: dict[str, Any], module_geometry: dict[str, Any],
    modules_per_string: int, existing_house: dict[str, Any] | None = None,
    existing_obstacles: list[dict[str, Any]] | None = None, shading_mode: str | None = None,
    exact_modules_by_orient: dict[int, int] | None = None,
) -> dict[str, Any]:
    if existing_house is not None and existing_house.get("kind") != "mesh":
        raise ValueError("Multi-plane layouts can only extend an existing mesh house")
    planes, pivot = prepare_planes(auto_layout, existing_house)
    budget = auto_layout.get("max_tables", 64)
    if type(budget) is not int or not 1 <= budget <= 64:
        raise ValueError("max_tables must be 1..64")
    if type(modules_per_string) is not int or modules_per_string < 1:
        raise ValueError("modules_per_string must be a positive integer")
    if len(existing_obstacles or ()) > 64:
        raise ValueError("Combined obstacle count exceeds 64")
    mode = auto_layout.get("mode", "roof_flat_tilted")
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
            existing_obstacles=existing_obstacles, _world_pivot=pivot, _block_selector=selector,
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
    obs = parapets + rotate_obstacles_xy(existing_obstacles or [], *pivot, delta)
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
                   roof_area_m2=area, roof_gross_area_m2=round(sum(r["roof_gross_area_m2"] for r in rows), 2),
                   table_count=len(tables), total_modules=count, modules_per_string=modules_per_string,
                   total_strings=start-1, parapet_wall_count=len(parapets), installed_dc_kw=round(count*wp/1000, 4),
                   pitch_m=first["pitch_m"], collector_area_m2=collector, gcr=round(collector/area, 4) if area else 0,
                   shading_mode=shading, coordinate_transform=deepcopy(transform))
    if aligned:
        removed = stats.get("modules_removed", 0)*faces
        summary.update(string_aligned_tables=True, modules_removed_for_string_alignment=removed,
                       dc_kw_removed_for_string_alignment=round(removed*wp/1000, 4))
    return dict(house=house, layout={"tables": tables}, obstacles=obs or None, orientations=orientations,
                subarrays=subs, string_layout={"tables": strings} if shading == "module_layout" else None,
                coordinate_transform=transform, shading_mode=shading, summary=summary)
