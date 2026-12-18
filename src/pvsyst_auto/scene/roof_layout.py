"""Rooftop PV auto-layout planner: obstacle clipping, string-aligned trimming, and cell wiring."""
from __future__ import annotations

import copy
import math
from pathlib import Path
from typing import Any

from pvsyst_auto.scene.dxf_import import parse_ascii_dxf
from pvsyst_auto.scene.exclusions import (
    validate_exclusion_zones,
)
from pvsyst_auto.scene.reader import validate_site_polygon
from pvsyst_auto.scene.roof_geometry import (
    layout_coordinate_transform,
    net_polygon_area_2d,
    signed_area_2d,
    ensure_ccw,
    extract_mesh_roof_surface,
    extrude_roof_prism,
    make_support_plane_mesh,
    obstacle_cutout_polygons,
    parapet_walls,
    parapet_walls_3d,
    planar_roof_surface_mesh,
    rotate_obstacles_xy,
    rotate_xy,
)
from pvsyst_auto.validation import finite_number as _finite

MAX_ROOF_TABLES = 64
MAX_ROOF_OBSTACLES = 64
_VALID_MODES = ("roof_flush", "roof_flat_tilted", "roof_flat_dome")
_EPS = 1e-6


def _pack_roof_grid(
    poly_2d: list[tuple[float, float]],
    *,
    cutouts: list[list[tuple[float, float]]],
    setback_m: float,
    cell_w: float,
    cell_along: float,
    column_spacing_m: float,
    row_pitch_m: float,
    merge_rows: bool,
    max_table_columns: int | None,
    max_tables: int,
    u_offset: float = 0.0,
    v_offset: float = 0.0,
) -> list[dict[str, Any]]:
    from pvsyst_auto.scene._roof_rust import pack_roof_grid_fast

    return pack_roof_grid_fast(
        poly_2d, cutouts=cutouts, setback_m=setback_m, cell_w=cell_w, cell_along=cell_along,
        column_spacing_m=column_spacing_m, row_pitch_m=row_pitch_m, merge_rows=merge_rows,
        max_table_columns=max_table_columns, max_tables=max_tables, u_offset=u_offset, v_offset=v_offset,
    )[0]


def _trim_blocks_to_exact_modules(
    blocks: list[dict[str, Any]],
    *,
    target_modules: int,
    col_step_u: float,
    max_tables: int,
) -> list[dict[str, Any]]:
    total = sum(b["rows"] * b["cols"] for b in blocks)
    if target_modules <= 0 or target_modules > total:
        raise ValueError(f"Requested {target_modules} modules exceeds placed capacity {total}")
    excess = total - target_modules
    if excess == 0:
        return [dict(b) for b in blocks]

    kept = [dict(b) for b in blocks]
    while excess > 0 and kept:
        last = kept.pop()
        mods = last["rows"] * last["cols"]
        if mods <= excess:
            excess -= mods
            continue
        rem, excess = mods - excess, 0
        rows, cols = last["rows"], last["cols"]
        if rem % rows == 0:
            last["cols"], last["modules"] = rem // rows, rem
            kept.append(last)
        elif rem % cols == 0:
            last["rows"], last["modules"] = rem // cols, rem
            kept.append(last)
        else:
            full_cols, extra_rows = divmod(rem, rows)
            if full_cols > 0:
                kept.append({**last, "cols": full_cols, "modules": full_cols * rows})
            if extra_rows > 0:
                if len(kept) >= max_tables:
                    raise ValueError(f"String-aligned split exceeds max_tables={max_tables}")
                kept.append({
                    **last,
                    "u0": last["u0"] + full_cols * col_step_u,
                    "rows": extra_rows,
                    "cols": 1,
                    "modules": extra_rows,
                })
    return kept


def _build_string_layout(
    placed_entries: list[dict[str, Any]],
    *,
    subarray_id: int,
    modules_per_string: int,
    start_string_id: int = 1,
) -> tuple[list[dict[str, Any]], int]:
    cur_string, in_string, out_tables = start_string_id, 0, []
    for tbl in placed_entries:
        cells: list[dict[str, int]] = []
        for r in range(1, tbl["module_rows"] + 1):
            for c in range(1, tbl["module_columns"] + 1):
                cells.append({"row": r, "col": c, "global_string": cur_string})
                in_string += 1
                if in_string == modules_per_string:
                    cur_string += 1
                    in_string = 0
        out_tables.append({"name": tbl["name"], "subarray_id": subarray_id, "cells": cells})
    if in_string != 0:
        raise ValueError(f"Incomplete string remainder ({in_string}/{modules_per_string}) on subarray {subarray_id}")
    return out_tables, cur_string - start_string_id


def _align_blocks_to_string_multiple(
    raw_blocks: list[dict[str, Any]],
    *,
    n_mod_serie: int,
    col_step_u: float,
) -> tuple[list[dict[str, Any]], int]:
    """Trim each table block down to an exact multiple of n_mod_serie so native pvModuleLayout needs no cross-table strings."""
    aligned: list[dict[str, Any]] = []
    removed_mods = 0
    for b in raw_blocks:
        rows = int(b["rows"])
        cols = int(b["cols"])
        orig_mods = rows * cols
        best_cols = 0
        for c in range(cols, 0, -1):
            if (rows * c) % n_mod_serie == 0:
                best_cols = c
                break
        if best_cols <= 0:
            removed_mods += orig_mods
            continue
        removed_mods += orig_mods - (rows * best_cols)
        nb = dict(b)
        nb["cols"] = best_cols
        nb["modules"] = rows * best_cols
        if "width_m" in nb:
            nb["width_m"] = round(best_cols * col_step_u, 4)
        aligned.append(nb)
    return aligned, removed_mods


def _select_string_aligned_blocks(
    raw_blocks: list[dict[str, Any]],
    *,
    target_mods: int,
    n_mod_serie: int,
    col_step_u: float,
    max_tables: int,
    orient_label: str,
) -> list[dict[str, Any]]:
    """Select (and optionally trim in whole-string quanta) blocks whose modules sum exactly to target_mods."""
    if target_mods % n_mod_serie != 0:
        raise ValueError(f"{orient_label} target ({target_mods}) must be divisible by NModSerie ({n_mod_serie})")
    ordered = sorted(raw_blocks, key=lambda x: (-x["modules"], x["v0"], x["u0"]))
    if sum(b["modules"] for b in ordered) == target_mods and len(ordered) <= max_tables:
        return [dict(b) for b in ordered]

    target_s = target_mods // n_mod_serie
    dp: dict[int, int] = {0: 0}
    choices: list[dict[int, tuple[int, int]]] = []
    block_steps: list[int] = []
    for b in ordered:
        rows = int(b["rows"])
        step_mods = math.lcm(rows, n_mod_serie)
        step_s = step_mods // n_mod_serie
        max_k = int(b["modules"]) // step_mods
        block_steps.append(step_mods)
        next_dp = dict(dp)
        step_choice: dict[int, tuple[int, int]] = {}
        for cur_s, cur_cnt in dp.items():
            if cur_cnt >= max_tables:
                continue
            for k in range(1, max_k + 1):
                ns = cur_s + k * step_s
                if ns > target_s:
                    break
                nc = cur_cnt + 1
                if nc < next_dp.get(ns, max_tables + 1):
                    next_dp[ns] = nc
                    step_choice[ns] = (cur_s, k)
        dp = next_dp
        choices.append(step_choice)

    if target_s not in dp:
        best_s = max(dp.keys()) if dp else 0
        raise ValueError(
            f"{orient_label} string-aligned tables could not compose {target_mods} modules "
            f"(closest valid sum: {best_s * n_mod_serie})"
        )

    chosen: list[dict[str, Any]] = []
    rem_s = target_s
    for idx in range(len(ordered) - 1, -1, -1):
        picked = choices[idx].get(rem_s)
        if picked is None:
            continue
        prev_s, k = picked
        b = ordered[idx]
        rows = int(b["rows"])
        new_mods = k * block_steps[idx]
        new_cols = new_mods // rows
        nb = dict(b)
        nb["cols"] = new_cols
        nb["modules"] = new_mods
        if "width_m" in nb:
            nb["width_m"] = round(new_cols * col_step_u, 4)
        chosen.append(nb)
        rem_s = prev_s
    chosen.reverse()
    return chosen


def _target_modules_for_blocks(
    raw_blocks: list[dict[str, Any]],
    *,
    n_mod_serie: int,
    exact_total: int | None,
    target_dc_kw: float | None,
    module_wp: float,
    col_step_u: float,
    max_tables: int,
    orient_label: str,
    string_aligned_tables: bool = False,
    alignment_stats: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    if string_aligned_tables:
        raw_blocks, rem_mods = _align_blocks_to_string_multiple(raw_blocks, n_mod_serie=n_mod_serie, col_step_u=col_step_u)
        if alignment_stats is not None:
            alignment_stats["modules_removed"] = alignment_stats.get("modules_removed", 0) + rem_mods
    max_avail = sum(b["modules"] for b in raw_blocks)
    if exact_total is not None:
        target_mods = int(exact_total)
        if target_mods % n_mod_serie != 0:
            raise ValueError(f"{orient_label} total ({target_mods}) must be divisible by NModSerie ({n_mod_serie})")
    else:
        n_strings = max_avail // n_mod_serie
        if target_dc_kw is not None and module_wp > 0:
            capped_strings = max(1, math.floor((float(target_dc_kw) * 1000.0 + 1e-6) / (n_mod_serie * module_wp)))
            n_strings = min(n_strings, capped_strings)
        if n_strings < 1:
            raise ValueError(f"Usable roof area fits {max_avail} modules (< 1 string of {n_mod_serie})")
        target_mods = n_strings * n_mod_serie
    if string_aligned_tables:
        return _select_string_aligned_blocks(
            raw_blocks,
            target_mods=target_mods,
            n_mod_serie=n_mod_serie,
            col_step_u=col_step_u,
            max_tables=max_tables,
            orient_label=orient_label,
        )
    return _trim_blocks_to_exact_modules(
        raw_blocks, target_modules=target_mods, col_step_u=col_step_u, max_tables=max_tables
    )


def plan_roof_auto_layout(
    *,
    workspace: Path,
    auto_layout: dict[str, Any],
    module_geometry: dict[str, Any],
    modules_per_string: int,
    existing_house: dict[str, Any] | None = None,
    existing_obstacles: list[dict[str, Any]] | None = None,
    shading_mode: str | None = None,
    exact_modules_by_orient: dict[int, int] | None = None,
    _block_selector=None,
    _world_pivot=None,
) -> dict[str, Any]:
    """Auto-plan rooftop house meshes, parapet obstacles, placed tables, and string_layout."""
    mode = str(auto_layout.get("mode") or "roof_flat_tilted")
    if mode not in _VALID_MODES:
        raise ValueError(f"auto_layout.mode must be one of {_VALID_MODES}")
    orient = str(auto_layout.get("orientation") or "portrait")
    if orient not in ("portrait", "landscape"):
        raise ValueError("auto_layout.orientation must be 'portrait' or 'landscape'")
    n_mod_serie = int(modules_per_string)
    if n_mod_serie < 1:
        raise ValueError("modules_per_string must be a positive integer")

    mod_w, mod_l = float(module_geometry["width_m"]), float(module_geometry["length_m"])
    mod_wp = float(module_geometry.get("nom_power", 0.0))
    cell_w = mod_l if orient == "landscape" else mod_w
    cell_along = mod_w if orient == "landscape" else mod_l
    row_sp = round(float(auto_layout.get("row_spacing_m", 0.02)), 3)
    col_sp = round(float(auto_layout.get("column_spacing_m", 0.02)), 3)
    clearance_m = float(auto_layout.get("clearance_m", 0.15))
    string_aligned = bool(auto_layout.get("string_aligned_tables", False))
    alignment_stats: dict[str, int] = {"modules_removed": 0}
    max_tables = int(auto_layout.get("max_tables", MAX_ROOF_TABLES))
    max_table_cols = auto_layout.get("max_table_columns")
    target_dc_kw = auto_layout.get("target_dc_kw")
    user_obstacles = list(existing_obstacles or ())
    roof_cfg = dict(auto_layout.get("roof") or {})

    mesh_ctx: dict[str, Any] | None = None
    if roof_cfg.get("dxf_name") is not None:
        parsed_dxf = parse_ascii_dxf(
            workspace, str(roof_cfg["dxf_name"]), dxf_layers=roof_cfg.get("dxf_layers"), unit_scale=roof_cfg.get("dxf_unit_scale")
        )
        poly_world = ensure_ccw(validate_site_polygon(parsed_dxf["site_polygon"]))
        excl_polys = validate_exclusion_zones(parsed_dxf.get("exclusion_zones") or None)
        if roof_cfg.get("exclusion_zones"):
            excl_polys.extend(validate_exclusion_zones(roof_cfg["exclusion_zones"]))
        user_obstacles = [*(parsed_dxf.get("obstacles") or ()), *user_obstacles]
        source_kind = "dxf"
    elif roof_cfg.get("roof_polygon") is not None:
        poly_world = ensure_ccw(validate_site_polygon(roof_cfg["roof_polygon"]))
        excl_polys = validate_exclusion_zones(roof_cfg.get("exclusion_zones"))
        source_kind = "parametric_polygon"
    elif roof_cfg.get("length_m") is not None and roof_cfg.get("width_m") is not None:
        l_m = _finite(roof_cfg["length_m"], "auto_layout.roof.length_m", positive=True)
        w_m = _finite(roof_cfg["width_m"], "auto_layout.roof.width_m", positive=True)
        poly_world = [(0.0, 0.0), (l_m, 0.0), (l_m, w_m), (0.0, w_m)]
        excl_polys = validate_exclusion_zones(roof_cfg.get("exclusion_zones"))
        source_kind = "parametric_box"
    elif existing_house is not None and existing_house.get("kind") == "mesh":
        mesh_ctx = extract_mesh_roof_surface(existing_house["meshes"], roof_mesh_name=roof_cfg.get("roof_mesh"))
        poly_world = mesh_ctx["polygon_uv"]
        excl_polys = validate_exclusion_zones(roof_cfg.get("exclusion_zones"))
        source_kind = "existing_mesh"
    else:
        raise ValueError("Provide auto_layout.roof (length_m/width_m, roof_polygon, or dxf_name) or an existing house mesh")

    eave_h = _finite(
        roof_cfg["eave_height_m"] if roof_cfg.get("eave_height_m") is not None else (mesh_ctx["z_floor"] if mesh_ctx is not None else 4.0),
        "eave_height_m",
        positive=True,
    )
    parapet_h = _finite(roof_cfg.get("parapet_height_m", 0.0), "parapet_height_m", minimum=0.0)
    parapet_t = _finite(roof_cfg.get("parapet_thickness_m", 0.25), "parapet_thickness_m", positive=True)
    roof_tilt = _finite(mesh_ctx["tilt_deg"] if mesh_ctx is not None else roof_cfg.get("roof_tilt_deg", 0.0), "roof_tilt_deg", minimum=0.0, maximum=60.0)
    roof_azim = _finite(roof_cfg.get("roof_azimuth_deg", 0.0), "roof_azimuth_deg", minimum=-180.0, maximum=180.0)
    if mode in ("roof_flat_tilted", "roof_flat_dome") and roof_tilt > 1e-3:
        raise ValueError(f"{mode} requires a flat roof (roof_tilt_deg == 0, got {roof_tilt})")
    if mode == "roof_flush" and mesh_ctx is not None and roof_tilt > 1e-3 and abs(mesh_ctx["rotation_deg"]) > 1e-3:
        raise ValueError(
            f"Existing roof_mesh {mesh_ctx['mesh_name']!r} is sloped away from South (rotation_deg={mesh_ctx['rotation_deg']}); "
            "single-orientation roof_flush requires South-facing (+Y upslope) orientation alignment"
        )
    parapet_half = (0.5 * parapet_t + 0.02) if parapet_h > 0.0 else 0.0
    raw_setback = roof_cfg.get("setback_m")
    setback_m = (
        _finite(raw_setback, "setback_m", minimum=0.0)
        if raw_setback is not None
        else (max(0.5, round(max(parapet_h * 0.5, parapet_half), 3)) if parapet_h > 0.0 else 0.5)
    )
    pack_setback_m = max(setback_m, parapet_half)

    roof_z_floor = (mesh_ctx["z_floor"] if mesh_ctx is not None else eave_h) - 0.1
    raw_cutouts = [*excl_polys, *obstacle_cutout_polygons(user_obstacles, roof_z_floor=roof_z_floor)]
    if mesh_ctx is not None:
        o3_xy, u_hat_xy = mesh_ctx["origin_3d"], mesh_ctx["u_hat"]
        v2_xy = (-u_hat_xy[1], u_hat_xy[0])
        cos_mesh = max(1e-6, math.cos(math.radians(roof_tilt)))
        all_cutouts = [
            [
                (
                    (px - o3_xy[0]) * u_hat_xy[0] + (py - o3_xy[1]) * u_hat_xy[1],
                    ((px - o3_xy[0]) * v2_xy[0] + (py - o3_xy[1]) * v2_xy[1]) / cos_mesh,
                )
                for px, py in poly
            ]
            for poly in raw_cutouts
        ]
        all_cutouts.extend(mesh_ctx.get("hole_polygons_uv") or ())
    else:
        all_cutouts = raw_cutouts
    cx = sum(p[0] for p in poly_world) / len(poly_world)
    cy = sum(p[1] for p in poly_world) / len(poly_world)

    if _world_pivot is not None:
        ox, oy = mesh_ctx["origin_3d"][:2] if mesh_ctx else (0, 0)
        cx, cy = _world_pivot[0] - ox, _world_pivot[1] - oy
    select = _block_selector or _target_modules_for_blocks
    # Multi-plane wiring is assigned after all planes have been packed.
    wire = _build_string_layout if _block_selector is None else lambda *a, **kw: ([], 0)

    placed_tables: list[dict[str, Any]] = []
    support_meshes: list[dict[str, Any]] = []
    orient_specs: list[dict[str, Any]] = []
    subarray_specs: list[dict[str, Any]] = []
    string_tables: list[dict[str, Any]] = []
    parapets: list[dict[str, Any]] = []
    col_step_u = cell_w + col_sp
    eff_pitch_m = 0.0
    az_opt_summary: dict[str, Any] | None = None
    auto_opt_az = bool(auto_layout.get("auto_optimize_azimuth", False))
    opt_steps = int(auto_layout.get("offset_search_steps", 3))

    if mode == "roof_flush":
        cos_plan = math.cos(math.radians(roof_tilt)) if (mesh_ctx is None and roof_tilt > 1e-3) else 1.0
        cell_along_pack = cell_along * cos_plan
        row_pitch = (cell_along + row_sp) * cos_plan
        eff_pitch_m = cell_along + row_sp
        raw_blocks = _pack_roof_grid(
            poly_world, cutouts=all_cutouts, setback_m=pack_setback_m, cell_w=cell_w, cell_along=cell_along_pack,
            column_spacing_m=col_sp, row_pitch_m=row_pitch, merge_rows=True, max_table_columns=max_table_cols, max_tables=max_tables,
        )
        trimmed = select(
            raw_blocks, n_mod_serie=n_mod_serie,
            exact_total=(exact_modules_by_orient.get(1) if exact_modules_by_orient else None),
            target_dc_kw=target_dc_kw, module_wp=mod_wp, col_step_u=col_step_u, max_tables=max_tables, orient_label="Flush roof",
            string_aligned_tables=string_aligned, alignment_stats=alignment_stats,
        )
        if mesh_ctx is not None:
            house_out = existing_house
            target_mesh = mesh_ctx["mesh_name"]
            o3, u_hat, v_hat, n_vec = mesh_ctx["origin_3d"], mesh_ctx["u_hat"], mesh_ctx["v_hat"], mesh_ctx["normal"]
            perim_3d = [[o3[k] + u * u_hat[k] + v * v_hat[k] for k in range(3)] for u, v in poly_world]
            parapets = parapet_walls_3d(perim_3d, parapet_height_m=parapet_h, thickness_m=parapet_t)
            for idx, b in enumerate(trimmed, start=1):
                orig = [
                    round(o3[k] + b["u0"] * u_hat[k] + b["v0"] * v_hat[k] + clearance_m * n_vec[k], 6)
                    for k in range(3)
                ]
                placed_tables.append({
                    "name": f"RoofFlush_T{idx:02d}", "module_rows": b["rows"], "module_columns": b["cols"],
                    "orientation": orient, "row_spacing_m": row_sp, "column_spacing_m": col_sp,
                    "origin_m": orig, "roof_mesh": target_mesh,
                })
        else:
            slab = extrude_roof_prism("RoofSlab", poly_world, eave_height_m=eave_h, roof_tilt_deg=roof_tilt)
            surface = planar_roof_surface_mesh("RoofSurface", poly_world, eave_height_m=eave_h, roof_tilt_deg=roof_tilt)
            parapets = parapet_walls(poly_world, eave_height_m=eave_h, parapet_height_m=parapet_h, thickness_m=parapet_t, roof_tilt_deg=roof_tilt)
            y_poly_min = min(p[1] for p in poly_world)
            slope_tan = math.tan(math.radians(roof_tilt))
            z_clear = max(0.15, clearance_m) / max(0.5, math.cos(math.radians(roof_tilt)))
            for idx, b in enumerate(trimmed, start=1):
                z_base = eave_h + (b["v0"] - y_poly_min) * slope_tan + z_clear
                placed_tables.append({
                    "name": f"RoofFlush_T{idx:02d}", "module_rows": b["rows"], "module_columns": b["cols"],
                    "orientation": orient, "row_spacing_m": row_sp, "column_spacing_m": col_sp,
                    "origin_m": [round(b["u0"], 6), round(b["v0"], 6), round(z_base, 6)], "roof_mesh": "RoofSurface",
                })
            house_out = {"kind": "mesh", "meshes": [slab, surface]}
        orient_specs = [{"id": 1, "tilt_deg": roof_tilt, "azimuth_deg": roof_azim}]
        string_tables, n_str = wire(placed_tables, subarray_id=1, modules_per_string=n_mod_serie)
        subarray_specs = [{"subarray_id": 1, "orientation_id": 1, "n_mod_serie": n_mod_serie, "n_string_ch": n_str}]

    elif mode == "roof_flat_tilted":
        arr_tilt = _finite(auto_layout.get("tilt_deg", 15.0), "auto_layout.tilt_deg", positive=True, maximum=60.0)
        arr_azim = _finite(auto_layout.get("azimuth_deg", roof_azim), "auto_layout.azimuth_deg", minimum=-180.0, maximum=180.0)
        down_m = cell_along * math.cos(math.radians(arr_tilt))
        drop_m = cell_along * math.sin(math.radians(arr_tilt))
        if auto_layout.get("pitch_m") is not None:
            row_pitch = _finite(auto_layout["pitch_m"], "auto_layout.pitch_m", positive=True)
            if row_pitch <= down_m + 0.05:
                raise ValueError(f"auto_layout.pitch_m ({row_pitch:.2f} m) must exceed rack depth ({down_m:.2f} m)")
        elif auto_layout.get("gcr") is not None:
            gcr_val = _finite(auto_layout["gcr"], "auto_layout.gcr", positive=True, maximum=0.95)
            row_pitch = max(down_m + 0.25, round(cell_along / gcr_val, 3))
        else:
            sol_alt = max(12.0, min(60.0, 90.0 - abs(float(auto_layout.get("latitude_deg", 31.2))) - 23.45))
            row_pitch = round(down_m + max(0.3, drop_m / math.tan(math.radians(sol_alt))), 3)
        eff_pitch_m = row_pitch

        if auto_opt_az:
            from pvsyst_auto.scene._roof_rust import optimize_roof_packing
            opt = optimize_roof_packing(
                poly_world, cutouts_world=all_cutouts, roof_azim=roof_azim, setback_m=pack_setback_m,
                cell_w=cell_w, cell_along=down_m, column_spacing_m=col_sp, row_pitch_m=row_pitch,
                merge_rows=False, max_table_columns=max_table_cols, max_tables=max_tables,
                pack_fn_py=_pack_roof_grid, azimuth_offset_deg=0.0, offset_steps=opt_steps, symmetric_180=False,
            )
            arr_azim = float(opt["best_azimuth_deg"])
            raw_blocks = opt["blocks"]
            az_opt_summary = {k: opt[k] for k in ("best_azimuth_deg", "best_u_offset_m", "best_v_offset_m", "best_total_modules", "evaluated_candidates", "backend")}

        rot_delta = arr_azim - roof_azim
        def _to_arr_pt(pt: tuple[float, float]) -> tuple[float, float]:
            if abs(rot_delta) <= 1e-6:
                return pt
            rx, ry = rotate_xy(pt[0] - cx, pt[1] - cy, rot_delta)
            return (cx + rx, cy + ry)

        poly_arr = ensure_ccw([_to_arr_pt(p) for p in poly_world])
        cutouts_arr = [[_to_arr_pt(p) for p in poly] for poly in all_cutouts]
        if not auto_opt_az:
            raw_blocks = _pack_roof_grid(
                poly_arr, cutouts=cutouts_arr, setback_m=pack_setback_m, cell_w=cell_w, cell_along=down_m,
                column_spacing_m=col_sp, row_pitch_m=row_pitch, merge_rows=False, max_table_columns=max_table_cols, max_tables=max_tables,
            )
        trimmed = select(
            raw_blocks, n_mod_serie=n_mod_serie,
            exact_total=(exact_modules_by_orient.get(1) if exact_modules_by_orient else None),
            target_dc_kw=target_dc_kw, module_wp=mod_wp, col_step_u=col_step_u, max_tables=max_tables, orient_label="Flat tilted roof",
            string_aligned_tables=string_aligned, alignment_stats=alignment_stats,
        )
        off_x, off_y = (mesh_ctx["origin_3d"][0], mesh_ctx["origin_3d"][1]) if mesh_ctx is not None else (0.0, 0.0)
        z_slab = mesh_ctx["z_floor"] if mesh_ctx is not None else eave_h
        z_support = z_slab + 0.05
        dz_gap = max(0.15, clearance_m) / max(0.5, math.cos(math.radians(arr_tilt)))
        z_table = z_support + dz_gap
        for idx, b in enumerate(trimmed, start=1):
            sname = f"RackPlane_{idx:02d}"
            span = b["cols"] * cell_w + (b["cols"] - 1) * col_sp
            support_orig = [round(off_x + b["u0"], 6), round(off_y + b["v0"], 6), round(z_support, 6)]
            table_orig = [support_orig[0], support_orig[1], round(z_table, 6)]
            support_meshes.append(make_support_plane_mesh(sname, support_orig, span, cell_along, arr_tilt, 0.0))
            placed_tables.append({
                "name": f"RoofTilt_T{idx:02d}", "module_rows": 1, "module_columns": b["cols"],
                "orientation": orient, "row_spacing_m": row_sp, "column_spacing_m": col_sp,
                "origin_m": table_orig, "roof_mesh": sname,
            })
        if mesh_ctx is not None:
            base_meshes = copy.deepcopy(existing_house["meshes"])
            if abs(rot_delta) > 1e-6:
                cx_w, cy_w = off_x + cx, off_y + cy
                for m_obj in base_meshes:
                    m_obj["vertices"] = [[round(cx_w + rotate_xy(v[0] - cx_w, v[1] - cy_w, rot_delta)[0], 6), round(cy_w + rotate_xy(v[0] - cx_w, v[1] - cy_w, rot_delta)[1], 6), v[2]] for v in m_obj["vertices"]]
            house_out = {"kind": "mesh", "meshes": [*base_meshes, *support_meshes]}
            parapets = parapet_walls([(off_x + u, off_y + v) for u, v in poly_arr], eave_height_m=z_slab, parapet_height_m=parapet_h, thickness_m=parapet_t)
        else:
            slab = extrude_roof_prism("RoofSlab", poly_arr, eave_height_m=eave_h, roof_tilt_deg=0.0)
            parapets = parapet_walls(poly_arr, eave_height_m=eave_h, parapet_height_m=parapet_h, thickness_m=parapet_t)
            house_out = {"kind": "mesh", "meshes": [slab, *support_meshes]}
        if abs(rot_delta) > 1e-6 and user_obstacles:
            user_obstacles = rotate_obstacles_xy(user_obstacles, off_x + cx, off_y + cy, rot_delta)
        orient_specs = [{"id": 1, "tilt_deg": arr_tilt, "azimuth_deg": arr_azim}]
        string_tables, n_str = wire(placed_tables, subarray_id=1, modules_per_string=n_mod_serie)
        subarray_specs = [{"subarray_id": 1, "orientation_id": 1, "n_mod_serie": n_mod_serie, "n_string_ch": n_str}]

    else:  # roof_flat_dome: East (id=1, rot=0 in house frame) + West (id=2, rot=-180) paired along Y
        arr_tilt = _finite(auto_layout.get("tilt_deg", 10.0), "auto_layout.tilt_deg", positive=True, maximum=35.0)
        anchor_azim = _finite(auto_layout.get("azimuth_deg", 0.0), "auto_layout.azimuth_deg", minimum=-90.0, maximum=90.0)
        top_gap = _finite(auto_layout.get("top_spacing_m", 0.20), "auto_layout.top_spacing_m", positive=True, maximum=2.0)
        down_m = cell_along * math.cos(math.radians(arr_tilt))
        pair_depth = 2.0 * down_m + top_gap
        if auto_layout.get("pitch_m") is not None:
            pair_pitch = _finite(auto_layout["pitch_m"], "auto_layout.pitch_m", positive=True)
            if pair_pitch <= pair_depth + 0.1:
                raise ValueError(f"auto_layout.pitch_m ({pair_pitch:.2f} m) must exceed dome pair depth ({pair_depth:.2f} m)")
        else:
            gcr_val = _finite(auto_layout.get("gcr", 0.78), "auto_layout.gcr", positive=True, maximum=0.95)
            pair_pitch = max(pair_depth + 0.45, round((2.0 * cell_along) / gcr_val, 3))
        eff_pitch_m = pair_pitch

        if max_tables < 2:
            raise ValueError("roof_flat_dome requires max_tables >= 2 (one East-West pair = 2 tables)")
        half_tables = max_tables // 2
        if auto_opt_az:
            from pvsyst_auto.scene._roof_rust import optimize_roof_packing
            opt = optimize_roof_packing(
                poly_world, cutouts_world=all_cutouts, roof_azim=roof_azim, setback_m=pack_setback_m,
                cell_w=cell_w, cell_along=pair_depth, column_spacing_m=col_sp, row_pitch_m=pair_pitch,
                merge_rows=False, max_table_columns=max_table_cols, max_tables=half_tables,
                pack_fn_py=_pack_roof_grid, azimuth_offset_deg=-90.0, offset_steps=opt_steps, symmetric_180=True,
            )
            anchor_azim = float(opt["best_azimuth_deg"])
            pair_blocks = opt["blocks"]
            az_opt_summary = {k: opt[k] for k in ("best_azimuth_deg", "best_u_offset_m", "best_v_offset_m", "best_total_modules", "evaluated_candidates", "backend")}

        east_az = ((anchor_azim - 90.0 + 180.0) % 360.0) - 180.0
        west_az = ((anchor_azim + 90.0 + 180.0) % 360.0) - 180.0
        rot_delta = east_az - roof_azim
        def _to_dome_pt(pt: tuple[float, float]) -> tuple[float, float]:
            if abs(rot_delta) <= 1e-6:
                return pt
            rx, ry = rotate_xy(pt[0] - cx, pt[1] - cy, rot_delta)
            return (cx + rx, cy + ry)

        poly_house = ensure_ccw([_to_dome_pt(p) for p in poly_world])
        cutouts_dome = [[_to_dome_pt(p) for p in poly] for poly in all_cutouts]
        if not auto_opt_az:
            pair_blocks = _pack_roof_grid(
                poly_house, cutouts=cutouts_dome, setback_m=pack_setback_m, cell_w=cell_w, cell_along=pair_depth,
                column_spacing_m=col_sp, row_pitch_m=pair_pitch, merge_rows=False, max_table_columns=max_table_cols, max_tables=half_tables,
            )
        exact_e = exact_modules_by_orient.get(1) if exact_modules_by_orient else None
        exact_w = exact_modules_by_orient.get(2) if exact_modules_by_orient else None
        if exact_e is not None and exact_w is not None and exact_e != exact_w:
            raise ValueError("roof_flat_dome expects equal East and West module totals")
        trimmed_pairs = select(
            pair_blocks, n_mod_serie=n_mod_serie, exact_total=exact_e,
            target_dc_kw=(float(target_dc_kw) * 0.5 if target_dc_kw is not None else None),
            module_wp=mod_wp, col_step_u=col_step_u, max_tables=half_tables, orient_label="E-W roof dome face",
            string_aligned_tables=string_aligned, alignment_stats=alignment_stats,
        )
        if string_aligned:
            alignment_stats["modules_removed"] *= 2

        off_x, off_y = (mesh_ctx["origin_3d"][0], mesh_ctx["origin_3d"][1]) if mesh_ctx is not None else (0.0, 0.0)
        z_slab = mesh_ctx["z_floor"] if mesh_ctx is not None else eave_h
        z_support = z_slab + 0.05
        dz_gap = max(0.15, clearance_m) / max(0.5, math.cos(math.radians(arr_tilt)))
        z_table = z_support + dz_gap
        east_tables, west_tables = [], []
        for idx, b in enumerate(trimmed_pairs, start=1):
            x0, span, y_east_low = off_x + b["u0"], b["cols"] * cell_w + (b["cols"] - 1) * col_sp, off_y + b["v0"]
            y_ridge = y_east_low + down_m + top_gap * 0.5
            east_sup_orig = [round(x0, 6), round(y_east_low, 6), round(z_support, 6)]
            east_tbl_orig = [east_sup_orig[0], east_sup_orig[1], round(z_table, 6)]
            east_mesh = f"DomeEastPlane_{idx:02d}"
            support_meshes.append(make_support_plane_mesh(east_mesh, east_sup_orig, span, cell_along, arr_tilt, 0.0))
            east_tables.append({
                "name": f"DomeEast_T{idx:02d}", "orientation_id": 1, "source_subarray_id": 1,
                "module_rows": 1, "module_columns": b["cols"], "orientation": orient,
                "row_spacing_m": row_sp, "column_spacing_m": col_sp, "origin_m": east_tbl_orig, "roof_mesh": east_mesh,
            })
            west_sup_orig = [round(x0 + span, 6), round(y_ridge + top_gap * 0.5 + down_m, 6), round(z_support, 6)]
            west_tbl_orig = [west_sup_orig[0], west_sup_orig[1], round(z_table, 6)]
            west_mesh = f"DomeWestPlane_{idx:02d}"
            support_meshes.append(make_support_plane_mesh(west_mesh, west_sup_orig, span, cell_along, arr_tilt, -180.0))
            west_tables.append({
                "name": f"DomeWest_T{idx:02d}", "orientation_id": 2, "source_subarray_id": 2,
                "module_rows": 1, "module_columns": b["cols"], "orientation": orient,
                "row_spacing_m": row_sp, "column_spacing_m": col_sp, "origin_m": west_tbl_orig, "roof_mesh": west_mesh,
            })
        placed_tables = east_tables + west_tables
        if abs(rot_delta) > 1e-6 and user_obstacles:
            user_obstacles = rotate_obstacles_xy(user_obstacles, off_x + cx, off_y + cy, rot_delta)
        if mesh_ctx is not None:
            base_meshes = copy.deepcopy(existing_house["meshes"])
            if abs(rot_delta) > 1e-6:
                cx_w, cy_w = off_x + cx, off_y + cy
                for m_obj in base_meshes:
                    m_obj["vertices"] = [[round(cx_w + rotate_xy(v[0] - cx_w, v[1] - cy_w, rot_delta)[0], 6), round(cy_w + rotate_xy(v[0] - cx_w, v[1] - cy_w, rot_delta)[1], 6), v[2]] for v in m_obj["vertices"]]
            house_out = {"kind": "mesh", "meshes": [*base_meshes, *support_meshes]}
            parapets = parapet_walls([(off_x + u, off_y + v) for u, v in poly_house], eave_height_m=z_slab, parapet_height_m=parapet_h, thickness_m=parapet_t)
        else:
            slab = extrude_roof_prism("RoofSlab", poly_house, eave_height_m=eave_h, roof_tilt_deg=0.0)
            parapets = parapet_walls(poly_house, eave_height_m=eave_h, parapet_height_m=parapet_h, thickness_m=parapet_t)
            house_out = {"kind": "mesh", "meshes": [slab, *support_meshes]}
        orient_specs = [
            {"id": 1, "tilt_deg": arr_tilt, "azimuth_deg": east_az},
            {"id": 2, "tilt_deg": arr_tilt, "azimuth_deg": west_az},
        ]
        st_e, n_str_e = wire(east_tables, subarray_id=1, modules_per_string=n_mod_serie, start_string_id=1)
        st_w, n_str_w = wire(west_tables, subarray_id=2, modules_per_string=n_mod_serie, start_string_id=n_str_e + 1)
        string_tables = st_e + st_w
        subarray_specs = [
            {"subarray_id": 1, "orientation_id": 1, "n_mod_serie": n_mod_serie, "n_string_ch": n_str_e},
            {"subarray_id": 2, "orientation_id": 2, "n_mod_serie": n_mod_serie, "n_string_ch": n_str_w},
        ]

    combined_obstacles = [*parapets, *user_obstacles]
    if len(combined_obstacles) > MAX_ROOF_OBSTACLES:
        raise ValueError(f"Combined parapet and roof obstacles exceed {MAX_ROOF_OBSTACLES}")

    resolved_shading = shading_mode or ("module_layout" if len(placed_tables) <= MAX_ROOF_TABLES else "linear")
    total_modules = sum(t["module_rows"] * t["module_columns"] for t in placed_tables)
    dc_kw_total = round(total_modules * mod_wp / 1000.0, 4)
    gross_area = round(abs(signed_area_2d(poly_world)), 2)
    area_holes = all_cutouts[:len(excl_polys)] + (mesh_ctx.get("hole_polygons_uv", []) if mesh_ctx else [])
    roof_area = round(net_polygon_area_2d(poly_world, area_holes), 2)
    coll_area = round(total_modules * mod_w * mod_l, 2)
    # Capture the final (possibly optimized) orientation while the packing basis
    # is still available. Keep this evidence separate from the authored request.
    transform = layout_coordinate_transform(
        mode=mode, uv_center=(cx, cy), mesh_ctx=mesh_ctx, roof_azimuth_deg=roof_azim,
        applied_azimuth_deg=orient_specs[0]["azimuth_deg"], auto_optimized=az_opt_summary is not None,
        roof_tilt_deg=roof_tilt, eave_height_m=eave_h, min_y=min(p[1] for p in poly_world),
    )
    # A raw planned table has neither dimensions nor tilt until table_profiles.
    transform["module_geometry"] = {"width_m": mod_w, "length_m": mod_l}
    transform["tilt_deg"] = orient_specs[0]["tilt_deg"]
    if mode == "roof_flat_dome":
        transform["dome_axis_azimuth_deg"] = anchor_azim
    summary = {
        "coordinate_transform": copy.deepcopy(transform),
        "mode": mode, "roof_source": source_kind, "roof_gross_area_m2": gross_area, "roof_area_m2": roof_area, "setback_m": round(pack_setback_m, 3),
        "parapet_wall_count": len(parapets), "table_count": len(placed_tables),
        "total_modules": total_modules, "modules_per_string": n_mod_serie, "total_strings": total_modules // n_mod_serie,
        "installed_dc_kw": dc_kw_total, "collector_area_m2": coll_area,
        "pitch_m": round(float(eff_pitch_m), 3),
        "gcr": round(coll_area / roof_area, 4) if roof_area > 0 else 0.0, "shading_mode": resolved_shading,
    }
    if az_opt_summary is not None:
        summary["azimuth_optimization"] = az_opt_summary
    if string_aligned:
        rem_m = int(alignment_stats.get("modules_removed", 0))
        summary["string_aligned_tables"] = True
        summary["modules_removed_for_string_alignment"] = rem_m
        summary["dc_kw_removed_for_string_alignment"] = round(rem_m * mod_wp / 1000.0, 4)
    return {
        "coordinate_transform": transform,
        "house": house_out,
        "layout": {"tables": placed_tables},
        "obstacles": combined_obstacles or None,
        "string_layout": {"tables": string_tables} if resolved_shading == "module_layout" else None,
        "orientations": orient_specs,
        "subarrays": subarray_specs,
        "shading_mode": resolved_shading,
        "summary": summary,
    }
