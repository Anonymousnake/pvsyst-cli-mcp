"""Dimension multi-orientation arrays consistently across design and scene generation."""
from __future__ import annotations
from collections import defaultdict
import math
from typing import Any

MAX_MULTI_ORIENT_TABLES = 2000


def orientation_dimensions(item, default_rows):
    """Use identical row rounding and column limits for the scene and its electrical summary."""
    total_mods = int(item["module_count"])
    n_rows = int(item.get("module_rows") or default_rows)
    if total_mods < n_rows or total_mods % n_rows != 0:
        n_rows = next((r for r in range(min(n_rows, total_mods), 0, -1) if total_mods % r == 0), 1)
    total_cols = total_mods // n_rows
    req_sheds = int(item.get("shed_count") or 0)
    pref_cols = int(item.get("module_columns") or 0)
    if pref_cols >= 1:
        n_sheds = max(1, math.ceil(total_cols / pref_cols))
    elif req_sheds >= 1:
        n_sheds = min(req_sheds, total_cols)
    else:
        n_sheds = max(1, min(total_cols, round(math.sqrt(total_cols / 3.0)) or 1))
    return n_rows, total_cols, n_sheds


def build_multi_orient_3d_tables(
    orient_entries: list[dict[str, Any]],
    *,
    module_width_m: float,
    module_length_m: float,
    module_orient: str = "moPortrait",
    spacing_x_m: float = 0.02,
    spacing_y_m: float = 0.02,
    default_rows: int = 2,
    default_clearance_m: float = 0.5,
) -> list[dict[str, Any]]:
    """Build non-overlapping 3D pvShdArrayTable rows per sub-orientation matching each orientation's exact module count."""
    cell_w, cell_h = (module_width_m, module_length_m) if module_orient == "moPortrait" else (module_length_m, module_width_m)
    planned_groups: list[dict[str, Any]] = []
    total_tables = 0
    for item in orient_entries:
        n_rows, total_cols, n_sheds = orientation_dimensions(item,default_rows)
        total_tables += n_sheds
        planned_groups.append({"item": item, "n_rows": n_rows, "total_cols": total_cols, "n_sheds": n_sheds})
    if total_tables > MAX_MULTI_ORIENT_TABLES:
        raise ValueError(
            f"3D multi-orientation scene would generate {total_tables} tables, exceeding the ceiling of {MAX_MULTI_ORIENT_TABLES}; "
            "increase module_columns or reduce shed_count"
        )

    tables: list[dict[str, Any]] = []
    x_cursor = 0.0
    for grp in planned_groups:
        item, n_rows, total_cols, n_sheds = grp["item"], grp["n_rows"], grp["total_cols"], grp["n_sheds"]
        oid = int(item["orientation_id"])
        tilt = float(item["tilt_deg"])
        azim = float(item["azimuth_deg"])
        slope = float(item.get("base_slope_deg", 0.0))
        pitch = float(item["pitch_m"])
        base_c, rem_c = divmod(total_cols, n_sheds)
        col_counts = [base_c + (1 if i < rem_c else 0) for i in range(n_sheds)]
        larg_s = round(n_rows * cell_h + max(0, n_rows - 1) * spacing_y_m, 6)
        az_rad = math.radians(azim)
        # In PVsyst native 3D (+X=West, +Y=South), successive sheds behind row 0 step along (-sin(az), -cos(az)).
        step_x, step_y = -math.sin(az_rad), -math.cos(az_rad)
        ux = math.cos(az_rad)
        vx = -math.sin(az_rad) * (larg_s * math.cos(math.radians(tilt)))
        local_rows: list[tuple[int, float, float, float]] = []
        min_x, max_x = math.inf, -math.inf
        for r_idx, n_cols in enumerate(col_counts):
            long_s = round(n_cols * cell_w + max(0, n_cols - 1) * spacing_x_m, 6)
            ox_l = r_idx * pitch * step_x
            oy_l = r_idx * pitch * step_y
            hl = 0.5 * long_s
            for cx in (ox_l - hl * ux, ox_l + hl * ux, ox_l - hl * ux + vx, ox_l + hl * ux + vx):
                if cx < min_x:
                    min_x = cx
                if cx > max_x:
                    max_x = cx
            local_rows.append((n_cols, long_s, ox_l, oy_l))
        dx = x_cursor - min_x
        tbl_series = item.get("series_modules")
        for r_idx, (n_cols, long_s, ox_l, oy_l) in enumerate(local_rows):
            tbl_rec: dict[str, Any] = {
                "name": f"Orient{oid}_Row{r_idx + 1:02d}",
                "row_index": r_idx + 1,
                "orientation_id": oid,
                "module_rows": n_rows,
                "module_columns": n_cols,
                "module_count": n_rows * n_cols,
                "long_shed_m": long_s,
                "larg_shed_m": larg_s,
                "origin_m": [round(ox_l + dx, 6), round(oy_l, 6), round(default_clearance_m, 6)],
                "tilt_deg": tilt,
                "azimuth_deg": azim,
                "base_slope_deg": slope,
            }
            if tbl_series is not None:
                tbl_rec["series_modules"] = int(tbl_series)
            tables.append(tbl_rec)
        x_cursor += (max_x - min_x) + max(20.0, pitch * 2.0)
    return tables


def sync_multi_orient_summaries(
    orientations_list: list[dict[str, Any]],
    sub_orient_summaries: list[dict[str, Any]],
    tables_3d: list[dict[str, Any]],
    *,
    chord_mod: float,
    spacing_y_m: float,
) -> None:
    """Sync native orientation records and summary geometry to the finalized 3D table plan."""
    by_oid: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for tbl in tables_3d:
        by_oid[int(tbl["orientation_id"])].append(tbl)
    for orient_obj, summ_obj in zip(orientations_list, sub_orient_summaries):
        grp_t = by_oid.get(int(orient_obj["id"])) or []
        if not grp_t:
            continue
        eff_sheds = len(grp_t)
        eff_rows = int(grp_t[0]["module_rows"])
        eff_cw = round(eff_rows * chord_mod + max(0, eff_rows - 1) * spacing_y_m, 3)
        orient_obj["shed_count"] = eff_sheds
        orient_obj["module_columns"] = eff_rows
        orient_obj["collector_width_m"] = eff_cw
        summ_obj["shed_count"] = eff_sheds
        summ_obj["module_rows"] = eff_rows
        summ_obj["collector_width_m"] = eff_cw
        summ_obj["gcr"] = round(eff_cw / float(orient_obj["pitch_m"]), 4)
