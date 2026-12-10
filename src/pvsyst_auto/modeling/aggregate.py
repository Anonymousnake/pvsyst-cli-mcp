"""Time-aligned hourly aggregation and plant-level PR recomputation for sharded PVsyst runs."""
from __future__ import annotations

import math
from pathlib import Path
import tempfile
from typing import Any

from pvsyst_auto.results import (
    IRRAD_UNIT_KIND,
    POWER_UNIT_KIND,
    RegularResultCsv,
    annual_summary,
    iter_aligned_result_rows,
)


def _to_kwh(val: float, unit: str, dt_hours: float) -> float:
    kind = POWER_UNIT_KIND.get(unit)
    if kind is None:
        raise ValueError(f"Unsupported power/energy unit {unit!r} in shard CSV")
    scale, is_power = kind
    return val * scale * (dt_hours if is_power else 1.0)


def _to_kwh_m2(val: float, unit: str, dt_hours: float) -> float:
    kind = IRRAD_UNIT_KIND.get(unit)
    if kind is None:
        raise ValueError(f"Unsupported irradiance unit {unit!r} in shard CSV")
    scale, is_power = kind
    return val * scale * (dt_hours if is_power else 1.0)


def aggregate_shard_csvs(
    shard_records: list[dict[str, Any]],
    *,
    merged_csv_path: Path,
    year: int,
    project_label: str = "ShardedPlant",
) -> dict[str, Any]:
    """Align shard hourly CSVs by timestamp, sum extensive energy flows, and recompute plant PR.

    Each entry in ``shard_records`` must contain:
      - ``csv``: Path or str to the shard's PVsyst result CSV
      - ``dc_kw``: positive float nominal DC capacity (kWp) of the shard
      - ``ac_kw``: optional float AC capacity (kW)
      - ``collector_area_m2``: optional positive float collector area for area-weighted irradiance reporting
    """
    if not shard_records:
        raise ValueError("aggregate_shard_csvs requires at least one shard record")

    dc_weights: list[float] = []
    for idx, r in enumerate(shard_records):
        val = r.get("dc_kw")
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)) or float(val) <= 0.0:
            raise ValueError(f"Shard #{idx + 1} requires a finite positive installed dc_kw (got {val!r})")
        dc_weights.append(float(val))
    total_dc_kw = sum(dc_weights)
    if not math.isfinite(total_dc_kw) or total_dc_kw <= 0.0:
        raise ValueError("Total sharded DC capacity must be finite and positive")

    areas = [
        float(r["collector_area_m2"])
        for r in shard_records
        if isinstance(r.get("collector_area_m2"), (int, float))
        and not isinstance(r.get("collector_area_m2"), bool)
        and float(r["collector_area_m2"]) > 0
    ]
    has_all_areas = len(areas) == len(shard_records)
    total_area_m2 = sum(areas) if has_all_areas else 0.0

    readers = [
        RegularResultCsv(Path(r["csv"]), required_any_of=("E_Grid", "EArray"))
        for r in shard_records
    ]

    # Inspect declared units upfront (RegularResultCsv.units is {col_name: unit_str}).
    has_all_globhor = True
    has_all_globeff = True
    has_all_il_pmax = True
    for rdr in readers:
        for req in ("E_Grid", "EArray", "GlobInc"):
            if req not in rdr.units:
                raise ValueError(f"Shard CSV {rdr.csv_path.name!r} lacks required column {req!r}")
        if "GlobHor" not in rdr.units:
            has_all_globhor = False
        if "GlobEff" not in rdr.units:
            has_all_globeff = False
        if "IL_Pmax" not in rdr.units:
            has_all_il_pmax = False

    out_cols = ["date"]
    out_units = [""]
    if has_all_globhor:
        out_cols.append("GlobHor")
        out_units.append("kWh/m2")
    out_cols.append("GlobInc")
    out_units.append("kWh/m2")
    if has_all_globeff:
        out_cols.append("GlobEff")
        out_units.append("kWh/m2")
    out_cols.extend(["EArray", "E_Grid", "IL_Pmax", "PR"])
    out_units.extend(["kWh", "kWh", "kWh", "ratio"])

    merged_csv_path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = [
        f"PVsyst sharded plant aggregation;{project_label};",
        f"Shards;{len(shard_records)};",
        "",
        ";".join(out_cols),
        ";".join(out_units),
    ]

    row_count = 0
    first_year: int | None = None
    sum_e_grid = 0.0
    sum_e_array = 0.0
    sum_il_pmax = 0.0
    sum_cap_globhor = 0.0
    sum_cap_globinc = 0.0
    sum_area_globinc = 0.0
    sum_cap_globeff = 0.0

    for dt_stamp, dt_hours, items in iter_aligned_result_rows(readers, detailed_timestamp_error=True):
        if first_year is None:
            first_year = dt_stamp.year
        e_array_t = 0.0
        e_grid_t = 0.0
        il_pmax_t = 0.0
        globhor_cap_num = 0.0
        globinc_cap_num = 0.0
        globinc_area_num = 0.0
        globeff_cap_num = 0.0

        for idx, ((_, row, _), rdr) in enumerate(zip(items, readers)):
            p_dc = dc_weights[idx]
            ea = _to_kwh(float(row[rdr.idx["EArray"]]), rdr.units["EArray"], dt_hours)
            eg = _to_kwh(float(row[rdr.idx["E_Grid"]]), rdr.units["E_Grid"], dt_hours)
            gi = _to_kwh_m2(float(row[rdr.idx["GlobInc"]]), rdr.units["GlobInc"], dt_hours)
            il = (
                _to_kwh(float(row[rdr.idx["IL_Pmax"]]), rdr.units["IL_Pmax"], dt_hours)
                if "IL_Pmax" in rdr.idx
                else 0.0
            )
            e_array_t += ea
            e_grid_t += eg
            il_pmax_t += il
            if has_all_globhor:
                gh = _to_kwh_m2(float(row[rdr.idx["GlobHor"]]), rdr.units["GlobHor"], dt_hours)
                globhor_cap_num += p_dc * gh
            globinc_cap_num += p_dc * gi
            if has_all_areas:
                globinc_area_num += areas[idx] * gi
            if has_all_globeff:
                ge = _to_kwh_m2(float(row[rdr.idx["GlobEff"]]), rdr.units["GlobEff"], dt_hours)
                globeff_cap_num += p_dc * ge

        globhor_t = (globhor_cap_num / total_dc_kw) if has_all_globhor else 0.0
        globinc_t = globinc_cap_num / total_dc_kw
        globeff_t = (globeff_cap_num / total_dc_kw) if has_all_globeff else 0.0
        globinc_out = round(globinc_t, 6)
        e_grid_out = round(e_grid_t, 6)
        ref_energy_t = total_dc_kw * globinc_out
        pr_t = (e_grid_out / ref_energy_t) if (globinc_out > 0.0 and ref_energy_t > 1e-9) else 0.0

        sum_e_array += e_array_t
        sum_e_grid += e_grid_t
        sum_il_pmax += il_pmax_t
        if has_all_globhor:
            sum_cap_globhor += globhor_t
        sum_cap_globinc += globinc_t
        if has_all_areas:
            sum_area_globinc += globinc_area_num / total_area_m2
        if has_all_globeff:
            sum_cap_globeff += globeff_t

        ts_str = dt_stamp.strftime("%d/%m/%y %H:%M")
        rec_vals = [ts_str]
        if has_all_globhor:
            rec_vals.append(f"{globhor_t:.6f}")
        rec_vals.append(f"{globinc_out:.6f}")
        if has_all_globeff:
            rec_vals.append(f"{globeff_t:.6f}")
        rec_vals.extend([f"{e_array_t:.6f}", f"{e_grid_out:.6f}", f"{il_pmax_t:.6f}", f"{pr_t:.6f}"])
        lines.append(";".join(rec_vals))
        row_count += 1

    if row_count == 0 or first_year is None:
        raise ValueError("Shard CSV alignment produced zero hourly rows")

    tmp_csv_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", prefix=f".{merged_csv_path.stem}_", suffix=".tmp.csv",
            dir=merged_csv_path.parent, delete=False,
        ) as tmp_fh:
            tmp_csv_path = Path(tmp_fh.name)
            tmp_fh.write("\n".join(lines) + "\n")
        # Validate merged CSV BEFORE publishing to final path (e.g., 1990 for TMY/generic reference).
        effective_year = first_year if first_year != year else year
        metrics = annual_summary(tmp_csv_path, effective_year, total_dc_kw)
        if merged_csv_path.exists():
            raise FileExistsError(f"Merged sharded CSV already exists: {merged_csv_path.name}")
        tmp_csv_path.replace(merged_csv_path)
    except Exception:
        if tmp_csv_path is not None and tmp_csv_path.exists():
            tmp_csv_path.unlink(missing_ok=True)
        raise
    plant_pr_pct = round(
        (sum_e_grid / (total_dc_kw * sum_cap_globinc) * 100.0) if (total_dc_kw * sum_cap_globinc) > 1e-9 else 0.0,
        3,
    )

    return {
        "merged_csv": str(merged_csv_path),
        "hourly_rows": row_count,
        "effective_year": effective_year,
        "partial_clipping_loss": not has_all_il_pmax,
        "total_dc_kw": round(total_dc_kw, 4),
        "metrics": metrics,
        **({"capacity_weighted_globhor_kwh_m2": round(sum_cap_globhor, 3)} if has_all_globhor else {}),
        "capacity_weighted_globinc_kwh_m2": round(sum_cap_globinc, 3),
        **({"area_weighted_globinc_kwh_m2": round(sum_area_globinc, 3)} if has_all_areas else {}),
        **({"capacity_weighted_globeff_kwh_m2": round(sum_cap_globeff, 3)} if has_all_globeff else {}),
        "plant_pr_percent": plant_pr_pct,
        "sum_array_energy_kwh": round(sum_e_array, 3),
        "sum_grid_energy_kwh": round(sum_e_grid, 3),
        "sum_clipping_loss_kwh": round(sum_il_pmax, 3),
    }
