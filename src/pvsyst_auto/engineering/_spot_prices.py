"""Hourly/sub-hourly spot-price CSV loader, strict timestamp alignment, and Year-1 spot settlement."""
from __future__ import annotations

from array import array
import csv
from datetime import datetime, timedelta
import math
from pathlib import Path
from typing import Any

from pvsyst_auto.project.paths import safe_filename, workspace_file
from pvsyst_auto.validation import finite_number as _finite

_PRICE_COL_CANDIDATES = (
    "spot_price", "price", "lmp", "nodal_price", "mcp", "clearing_price",
    "dam_price", "day_ahead_price", "wholesale_price", "tariff",
)
_IMPORT_COL_CANDIDATES = ("import_price", "buy_price", "import_rate", "retail_price")
_EXPORT_COL_CANDIDATES = ("export_price", "sell_price", "export_rate", "feed_in_price")
_TIME_COL_CANDIDATES = ("datetime", "timestamp", "date", "time")
_SKIP_COLS = frozenset({"date", "time", "datetime", "timestamp", "hour", "month", "day", "index", "step"})
_MAX_SPOT_CSV_BYTES = 32 * 1024 * 1024
_TS_FORMATS = (
    "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M",
    "%d/%m/%y %H:%M:%S", "%d/%m/%y %H:%M", "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M",
    "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M",
)


def _strict_bool(val: Any, label: str) -> bool:
    if type(val) is not bool:
        raise ValueError(f"{label} must be a strict boolean")
    return val


def validate_spot_price_config(raw: Any, *, allow_csv_path: bool = True) -> dict[str, Any] | None:
    """Validate optional ``tariff.spot_price`` configuration."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("tariff.spot_price must be an object")
    csv_name = raw.get("csv_name")
    csv_path = raw.get("csv_path")
    prices = raw.get("prices")
    imp_prices = raw.get("import_prices")
    exp_prices = raw.get("export_prices")

    if csv_name and csv_path:
        raise ValueError("tariff.spot_price must specify either csv_name or csv_path, not both")
    if csv_path and not allow_csv_path:
        raise ValueError("tariff.spot_price.csv_path is not permitted on MCP wire requests; use workspace-confined csv_name")

    has_csv = bool(csv_name or csv_path)
    has_single = prices is not None
    has_dual = imp_prices is not None or exp_prices is not None
    if int(has_csv) + int(has_single) + int(has_dual) != 1:
        raise ValueError(
            "tariff.spot_price must specify exactly one source: csv_name/csv_path, prices, or import_prices+export_prices"
        )
    if has_dual and (imp_prices is None or exp_prices is None):
        raise ValueError("tariff.spot_price requires both import_prices and export_prices when using dual inline arrays")

    price_unit = raw.get("price_unit", "per_kwh")
    if price_unit not in ("per_kwh", "per_mwh"):
        raise ValueError("tariff.spot_price.price_unit must be 'per_kwh' or 'per_mwh'")

    grid_fee = _finite(raw.get("grid_fee_per_kwh", 0.0), "tariff.spot_price.grid_fee_per_kwh", minimum=0.0)
    export_fee = _finite(raw.get("export_fee_per_kwh", 0.0), "tariff.spot_price.export_fee_per_kwh", minimum=0.0)
    curtail_neg = _strict_bool(raw.get("curtail_on_negative_export", True), "tariff.spot_price.curtail_on_negative_export")
    allow_neg_imp = _strict_bool(raw.get("allow_negative_import", False), "tariff.spot_price.allow_negative_import")

    clean_prices = None
    if has_single:
        if not isinstance(prices, list) or not prices:
            raise ValueError("tariff.spot_price.prices must be a non-empty list of numbers")
        clean_prices = [_finite(v, f"tariff.spot_price.prices[{i}]") for i, v in enumerate(prices)]

    clean_imp = clean_exp = None
    if has_dual:
        if not isinstance(imp_prices, list) or not isinstance(exp_prices, list) or not imp_prices or len(imp_prices) != len(exp_prices):
            raise ValueError("tariff.spot_price.import_prices and export_prices must be non-empty lists of equal length")
        clean_imp = [_finite(v, f"tariff.spot_price.import_prices[{i}]") for i, v in enumerate(imp_prices)]
        clean_exp = [_finite(v, f"tariff.spot_price.export_prices[{i}]") for i, v in enumerate(exp_prices)]

    return {
        "csv_name": str(csv_name).strip() if csv_name else None,
        "csv_path": str(csv_path).strip() if csv_path else None,
        "prices": clean_prices,
        "import_prices": clean_imp,
        "export_prices": clean_exp,
        "price_column": str(raw["price_column"]).strip() if raw.get("price_column") else None,
        "import_column": str(raw["import_column"]).strip() if raw.get("import_column") else None,
        "export_column": str(raw["export_column"]).strip() if raw.get("export_column") else None,
        "price_unit": price_unit,
        "grid_fee_per_kwh": grid_fee,
        "export_fee_per_kwh": export_fee,
        "curtail_on_negative_export": curtail_neg,
        "allow_negative_import": allow_neg_imp,
    }


def _resolve_spot_csv_path(spot_cfg: dict[str, Any], workspace: Path | None) -> Path:
    if spot_cfg.get("csv_name") and spot_cfg.get("csv_path"):
        raise ValueError("tariff.spot_price must specify either csv_name or csv_path, not both")
    if workspace is not None:
        if spot_cfg.get("csv_path"):
            raise ValueError(
                "tariff.spot_price.csv_path is not permitted when a workspace is active; "
                "place the file under UserHourly/ or Results/ and pass csv_name"
            )
        safe = safe_filename(str(spot_cfg["csv_name"]), ".csv")
        for folder in ("UserHourly", "Results"):
            cand = workspace_file(workspace, folder, safe, ".csv")
            if cand.is_file():
                return cand
        raise FileNotFoundError(f"Spot price CSV not found in workspace UserHourly/ or Results/: {safe}")
    ref = spot_cfg.get("csv_path") or spot_cfg.get("csv_name")
    if not ref:
        raise ValueError("tariff.spot_price requires csv_name or csv_path")
    p = Path(str(ref))
    if not p.is_file():
        raise FileNotFoundError(f"Spot price CSV not found: {p}")
    return p


def _parse_timestamp_cell(text: str) -> datetime | None:
    s = text.strip()
    if not s:
        return None
    for fmt in _TS_FORMATS:
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def _parse_strict_float_cell(row: list[str], col_idx: int, col_label: str, row_num: int) -> float:
    if col_idx >= len(row):
        raise ValueError(f"Spot price CSV row {row_num} has only {len(row)} columns, missing column {col_label!r} (index {col_idx})")
    raw = row[col_idx].strip()
    try:
        val = float(raw)
    except ValueError:
        raise ValueError(f"Spot price CSV row {row_num} column {col_label!r} is not numeric: {raw!r}") from None
    return _finite(val, f"spot_csv[{col_label}] row {row_num}")


def _validate_spot_timestamps(
    data_rows: list[list[str]],
    ts_idx: int,
    *,
    csv_name: str,
    expected_start_sec: int | None,
    expected_step_sec: int | None,
) -> None:
    if ts_idx >= len(data_rows[0]):
        raise ValueError(f"Spot price CSV {csv_name} row 2 missing timestamp column")
    first_dt = _parse_timestamp_cell(data_rows[0][ts_idx])
    if first_dt is None:
        raise ValueError(
            f"Spot price CSV {csv_name} row 2 has unparseable timestamp {data_rows[0][ts_idx]!r} in timestamp column"
        )
    prev_dt = first_dt
    step_sec: int | None = None
    for row_i in range(1, len(data_rows)):
        if ts_idx >= len(data_rows[row_i]):
            raise ValueError(f"Spot price CSV {csv_name} row {row_i + 2} missing timestamp column")
        cur_dt = _parse_timestamp_cell(data_rows[row_i][ts_idx])
        if cur_dt is None:
            raise ValueError(f"Spot price CSV {csv_name} row {row_i + 2} has unparseable timestamp {data_rows[row_i][ts_idx]!r}")
        delta = int(round((cur_dt - prev_dt).total_seconds()))
        if delta <= 0:
            raise ValueError(
                f"Spot price CSV {csv_name} timestamps are not strictly increasing at row {row_i + 2}: "
                f"{prev_dt.isoformat()} -> {cur_dt.isoformat()}"
            )
        if step_sec is None:
            step_sec = delta
        elif delta != step_sec:
            raise ValueError(
                f"Spot price CSV {csv_name} has irregular cadence at row {row_i + 2}: expected {step_sec}s, got {delta}s"
            )
        prev_dt = cur_dt

    if expected_step_sec is not None and step_sec is not None and step_sec != expected_step_sec:
        raise ValueError(
            f"Spot price CSV {csv_name} cadence ({step_sec}s) does not match baseline PV CSV cadence ({expected_step_sec}s)"
        )
    if expected_start_sec is not None:
        exp_dt = datetime(1970, 1, 1) + timedelta(seconds=expected_start_sec)
        if (first_dt.month, first_dt.day, first_dt.hour, first_dt.minute, first_dt.second) != (
            exp_dt.month, exp_dt.day, exp_dt.hour, exp_dt.minute, exp_dt.second,
        ):
            raise ValueError(
                f"Spot price CSV {csv_name} starts at {first_dt.strftime('%m-%d %H:%M:%S')}, "
                f"expected {exp_dt.strftime('%m-%d %H:%M:%S')} matching baseline PV CSV"
            )
        if step_sec is not None:
            for row_i in range(1, len(data_rows)):
                cur_dt = _parse_timestamp_cell(data_rows[row_i][ts_idx])
                exp_cur = exp_dt + timedelta(seconds=row_i * step_sec)
                if cur_dt is not None and (
                    cur_dt.month, cur_dt.day, cur_dt.hour, cur_dt.minute, cur_dt.second,
                ) != (
                    exp_cur.month, exp_cur.day, exp_cur.hour, exp_cur.minute, exp_cur.second,
                ):
                    raise ValueError(
                        f"Spot price CSV {csv_name} row {row_i + 2} calendar timestamp "
                        f"{cur_dt.strftime('%m-%d %H:%M:%S')} diverges from baseline "
                        f"{exp_cur.strftime('%m-%d %H:%M:%S')} (e.g. leap-day Feb 29 mismatch)"
                    )


def _parse_spot_csv_file(
    csv_path: Path,
    *,
    price_column: str | None,
    import_column: str | None,
    export_column: str | None,
    expected_start_sec: int | None = None,
    expected_step_sec: int | None = None,
) -> tuple[list[float] | None, list[float] | None, list[float] | None, str]:
    size = csv_path.stat().st_size
    if size > _MAX_SPOT_CSV_BYTES:
        raise ValueError(f"Spot price CSV {csv_path.name} exceeds {_MAX_SPOT_CSV_BYTES} bytes limit")
    raw_text = csv_path.read_text(encoding="utf-8-sig")
    lines = [ln for ln in raw_text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    if not lines:
        raise ValueError(f"Spot price CSV {csv_path.name} is empty")

    delim = ";" if lines[0].count(";") > lines[0].count(",") else ","
    rows = list(csv.reader(lines, delimiter=delim))
    header = [c.strip() for c in rows[0]]

    def _looks_numeric_token(s: str) -> bool:
        try:
            float(s)
            return True
        except ValueError:
            return False

    non_empty_hdr = [c for c in header if c != ""]
    has_header = not (non_empty_hdr and all(_looks_numeric_token(c) for c in non_empty_hdr))
    data_rows = rows[1:] if has_header else rows
    if not data_rows:
        raise ValueError(f"Spot price CSV {csv_path.name} has no data rows")

    if not has_header:
        if len(header) == 1:
            vals = [_parse_strict_float_cell(r, 0, "col0", i + 1) for i, r in enumerate(data_rows)]
            return vals, None, None, "single_column_no_header"
        raise ValueError(
            f"Spot price CSV {csv_path.name} has {len(header)} numeric columns without a header; "
            "add explicit column headers (e.g. 'price' or 'import_price,export_price')"
        )

    lower_map: dict[str, int] = {}
    for idx, h in enumerate(header):
        key = h.lower()
        if not key:
            continue
        if key in lower_map:
            raise ValueError(f"Spot price CSV {csv_path.name} has duplicate header column {h!r}")
        lower_map[key] = idx

    ts_idx = next((lower_map[c] for c in _TIME_COL_CANDIDATES if c in lower_map), None)
    if ts_idx is not None:
        _validate_spot_timestamps(
            data_rows, ts_idx, csv_name=csv_path.name,
            expected_start_sec=expected_start_sec, expected_step_sec=expected_step_sec,
        )

    if import_column or export_column:
        if not (import_column and export_column):
            raise ValueError("Specify both import_column and export_column, or only price_column")
        i_idx, e_idx = lower_map.get(import_column.lower()), lower_map.get(export_column.lower())
        if i_idx is None or e_idx is None:
            raise ValueError(f"Requested columns ({import_column!r}, {export_column!r}) not found in {header}")
        imp_v = [_parse_strict_float_cell(r, i_idx, import_column, k + 2) for k, r in enumerate(data_rows)]
        exp_v = [_parse_strict_float_cell(r, e_idx, export_column, k + 2) for k, r in enumerate(data_rows)]
        return None, imp_v, exp_v, f"{import_column}/{export_column}"

    if price_column:
        p_idx = lower_map.get(price_column.lower())
        if p_idx is None:
            raise ValueError(f"Requested price_column {price_column!r} not found in {header}")
        vals = [_parse_strict_float_cell(r, p_idx, price_column, k + 2) for k, r in enumerate(data_rows)]
        return vals, None, None, price_column

    imp_idx = next((lower_map[c] for c in _IMPORT_COL_CANDIDATES if c in lower_map), None)
    exp_idx = next((lower_map[c] for c in _EXPORT_COL_CANDIDATES if c in lower_map), None)
    if imp_idx is not None and exp_idx is not None:
        imp_v = [_parse_strict_float_cell(r, imp_idx, header[imp_idx], k + 2) for k, r in enumerate(data_rows)]
        exp_v = [_parse_strict_float_cell(r, exp_idx, header[exp_idx], k + 2) for k, r in enumerate(data_rows)]
        return None, imp_v, exp_v, f"{header[imp_idx]}/{header[exp_idx]}"

    p_idx = next((lower_map[c] for c in _PRICE_COL_CANDIDATES if c in lower_map), None)
    if p_idx is None:
        numeric_cols = [
            idx for idx, h in enumerate(header)
            if h.lower() not in _SKIP_COLS and len(data_rows[0]) > idx and _looks_numeric_token(data_rows[0][idx])
        ]
        if len(numeric_cols) == 1:
            p_idx = numeric_cols[0]
        else:
            raise ValueError(
                f"Cannot auto-detect price column in {csv_path.name} (headers={header}); "
                "specify tariff.spot_price.price_column or import_column+export_column"
            )
    vals = [_parse_strict_float_cell(r, p_idx, header[p_idx], k + 2) for k, r in enumerate(data_rows)]
    return vals, None, None, header[p_idx]


def load_spot_price_series(
    spot_cfg: dict[str, Any],
    *,
    n_rows: int,
    workspace: Path | None = None,
    expected_start_sec: int | None = None,
    expected_step_sec: int | None = None,
) -> tuple[array, array, dict[str, Any]]:
    """Load and validate aligned ``(imp_rates, exp_rates, spot_stats)`` arrays for ``n_rows`` timesteps."""
    scale = 0.001 if spot_cfg["price_unit"] == "per_mwh" else 1.0
    grid_fee = float(spot_cfg["grid_fee_per_kwh"])
    export_fee = float(spot_cfg["export_fee_per_kwh"])
    allow_neg_imp = bool(spot_cfg["allow_negative_import"])

    if spot_cfg["prices"] is not None:
        single, dual_imp, dual_exp, src_label = spot_cfg["prices"], None, None, "inline_prices"
    elif spot_cfg["import_prices"] is not None:
        single, dual_imp, dual_exp, src_label = None, spot_cfg["import_prices"], spot_cfg["export_prices"], "inline_dual_prices"
    else:
        csv_path = _resolve_spot_csv_path(spot_cfg, workspace)
        single, dual_imp, dual_exp, col_label = _parse_spot_csv_file(
            csv_path, price_column=spot_cfg["price_column"], import_column=spot_cfg["import_column"],
            export_column=spot_cfg["export_column"], expected_start_sec=expected_start_sec, expected_step_sec=expected_step_sec,
        )
        src_label = f"{csv_path.name}:{col_label}"

    raw_len = len(single) if single is not None else len(dual_imp or ())
    if raw_len != n_rows:
        raise ValueError(f"Spot price series ({src_label}) has {raw_len} rows, expected {n_rows} rows matching baseline PV CSV")

    imp_arr = array("d", [0.0]) * n_rows
    exp_arr = array("d", [0.0]) * n_rows
    neg_exp_hours = 0
    min_exp, max_exp = math.inf, -math.inf
    sum_imp = sum_exp = 0.0

    for i in range(n_rows):
        if single is not None:
            p = single[i] * scale
            ir_raw, er = p + grid_fee, p - export_fee
        else:
            assert dual_imp is not None and dual_exp is not None
            ir_raw, er = dual_imp[i] * scale + grid_fee, dual_exp[i] * scale - export_fee
        if not (math.isfinite(ir_raw) and math.isfinite(er)):
            raise ValueError(f"Adjusted spot rate overflowed to non-finite value at row {i + 1}")
        ir = ir_raw if allow_neg_imp else max(0.0, ir_raw)
        imp_arr[i], exp_arr[i] = ir, er
        if er < 0.0:
            neg_exp_hours += 1
        if er < min_exp:
            min_exp = er
        if er > max_exp:
            max_exp = er
        sum_imp += ir
        sum_exp += er

    stats = {
        "source": src_label, "rows": n_rows, "price_unit": spot_cfg["price_unit"],
        "mean_import_rate": round(sum_imp / n_rows, 5) if n_rows else 0.0,
        "mean_export_rate": round(sum_exp / n_rows, 5) if n_rows else 0.0,
        "min_export_rate": round(min_exp, 5) if n_rows else 0.0,
        "max_export_rate": round(max_exp, 5) if n_rows else 0.0,
        "negative_export_steps": neg_exp_hours,
        "curtail_on_negative_export": bool(spot_cfg["curtail_on_negative_export"]),
    }
    return imp_arr, exp_arr, stats


def settle_spot_multi_csv_year1(
    *,
    readers: list[Any],
    tables: list[Any],
    weights: list[float],
    dt_hours: float,
    tariff: dict[str, Any],
    workspace: Path | None = None,
) -> dict[str, Any]:
    """Direct Year-1 settlement of one or more timestamp-aligned PVsyst CSVs against an 8760h/sub-hourly spot series."""
    from pvsyst_auto.engineering._settlement_fast import build_regular_calendar

    spot_cfg = tariff.get("spot_price")
    if not spot_cfg:
        raise ValueError("tariff.spot_price is required when tariff.mode='spot'")
    n_rows = tables[0].n_rows
    start_sec0 = tables[0].start_sec
    step_sec0 = tables[0].regular_step_sec if tables[0].regular_step_sec is not None else 3600

    for k in range(1, len(tables)):
        tk = tables[k]
        if tk.n_rows != n_rows:
            raise ValueError("Merged result CSVs have different row counts; all portfolio CSVs must span identical timestamps")
        step_k = tk.regular_step_sec if tk.regular_step_sec is not None else 3600
        if tk.start_sec != start_sec0 or (n_rows > 1 and step_k != step_sec0):
            dt0 = datetime(1970, 1, 1) + timedelta(seconds=start_sec0)
            dtk = datetime(1970, 1, 1) + timedelta(seconds=tk.start_sec)
            raise ValueError(
                f"Merged result CSV {readers[k].csv_path.name} timestamp/cadence mismatch: "
                f"expected {dt0.isoformat()} (step={step_sec0}s), got {dtk.isoformat()} (step={step_k}s)"
            )

    imp_rates, exp_rates, spot_stats = load_spot_price_series(
        spot_cfg, n_rows=n_rows, workspace=workspace, expected_start_sec=start_sec0, expected_step_sec=step_sec0,
    )
    curtail_neg = bool(spot_cfg["curtail_on_negative_export"])
    months, hours, _wknds, _days = build_regular_calendar(start_sec0, step_sec0, n_rows)

    _m_fields = ("e_grid", "e_user", "e_from_grid", "e_bat_ch", "e_bat_dis", "export_rev", "baseline_bill", "import_cost", "self_cons", "baseline_peak_kw", "actual_peak_kw")
    monthly = {m: dict.fromkeys(_m_fields, 0.0) for m in range(1, 13)}
    _h_fields = ("e_grid", "e_user", "e_from_grid", "e_bat_ch", "e_bat_dis", "import_rate_sum", "export_rate_sum")
    hourly_prof = {h: {"count": 0, **dict.fromkeys(_h_fields, 0.0)} for h in range(24)}
    totals = dict.fromkeys((
        "pv_export_kwh", "gross_export_kwh", "net_grid_energy_kwh", "night_auxiliary_import_kwh",
        "grid_import_kwh", "load_kwh", "self_consumed_kwh", "battery_charge_kwh", "battery_discharge_kwh",
        "export_revenue", "baseline_grid_bill", "actual_grid_bill", "avoided_import_savings",
        "negative_price_curtailed_kwh", "negative_price_avoided_loss",
    ), 0.0)
    export_series = array("d", [0.0]) * n_rows
    has_load = has_storage = has_bdis = any_uninferable_load = False
    inv_dt = (1.0 / dt_hours) if dt_hours > 0.0 else 0.0
    missing_cells: dict[str, int] = {}

    cols_info = []
    for r, t, w in zip(readers, tables, weights):
        idx = r.idx
        exp_col = "EToGrid" if "EToGrid" in idx else "E_Grid"
        egrid_col = "E_Grid" if "E_Grid" in idx else None
        u_col = "E_User" if "E_User" in idx else None
        imp_col = "EFrGrid" if "EFrGrid" in idx else None
        sol_col = "E_Solar" if "E_Solar" in idx else None
        bch_col = "EBatCh" if "EBatCh" in idx else None
        bdis_col = "EBatDis" if "EBatDis" in idx else None
        if u_col:
            has_load = True
            if imp_col is None and sol_col is None and egrid_col is None:
                any_uninferable_load = True
        if bch_col or bdis_col:
            has_storage = True
        if bdis_col:
            has_bdis = True
        cols_info.append((
            w, exp_col, egrid_col, u_col, imp_col, sol_col, bch_col, bdis_col,
            t.column(exp_col), r.col_kwh_scale(exp_col, dt_hours),
            t.column(egrid_col) if (egrid_col and egrid_col != exp_col) else None,
            r.col_kwh_scale(egrid_col, dt_hours) if (egrid_col and egrid_col != exp_col) else 0.0,
            t.column(u_col) if u_col else None, r.col_kwh_scale(u_col, dt_hours) if u_col else 0.0,
            t.column(imp_col) if imp_col else None, r.col_kwh_scale(imp_col, dt_hours) if imp_col else 0.0,
            t.column(sol_col) if sol_col else None, r.col_kwh_scale(sol_col, dt_hours) if sol_col else 0.0,
            t.column(bch_col) if bch_col else None, r.col_kwh_scale(bch_col, dt_hours) if bch_col else 0.0,
            t.column(bdis_col) if bdis_col else None, r.col_kwh_scale(bdis_col, dt_hours) if bdis_col else 0.0,
        ))

    sc_ratio_cfg = tariff.get("self_consumption_ratio")
    _isfinite = math.isfinite
    for i in range(n_rows):
        m, h, ir, er = months[i], hours[i], imp_rates[i], exp_rates[i]
        gross_exp = e_user = billable_load = e_imp = self_cons = e_bch = e_bdis = night_aux = 0.0
        for (w, exp_col, egrid_col, u_col, imp_col, sol_col, bch_col, bdis_col,
             exp_a, exp_s, eg_a, eg_s, u_a, u_s, imp_a, imp_s, sol_a, sol_s, bch_a, bch_s, bdis_a, bdis_s) in cols_info:
            ev = exp_a[i]
            if _isfinite(ev):
                raw_eg = ev * exp_s
            else:
                missing_cells[exp_col] = missing_cells.get(exp_col, 0) + 1
                raw_eg = 0.0
            if eg_a is not None:
                gv = eg_a[i]
                if _isfinite(gv):
                    signed_eg = gv * eg_s
                else:
                    missing_cells[egrid_col] = missing_cells.get(egrid_col, 0) + 1
                    signed_eg = raw_eg
            else:
                signed_eg = raw_eg
            pos_exp_k = w * max(0.0, raw_eg)
            imp_k = 0.0
            if imp_a is not None:
                iv = imp_a[i]
                if _isfinite(iv):
                    imp_k = w * max(0.0, iv * imp_s)
                else:
                    missing_cells[imp_col] = missing_cells.get(imp_col, 0) + 1
            sol_k = None
            if sol_a is not None:
                sv = sol_a[i]
                if _isfinite(sv):
                    sol_k = w * max(0.0, sv * sol_s)
                else:
                    missing_cells[sol_col] = missing_cells.get(sol_col, 0) + 1
            if bch_a is not None:
                cv = bch_a[i]
                if _isfinite(cv):
                    e_bch += w * max(0.0, cv * bch_s)
                else:
                    missing_cells[bch_col] = missing_cells.get(bch_col, 0) + 1
            if bdis_a is not None:
                dv = bdis_a[i]
                if _isfinite(dv):
                    e_bdis += w * max(0.0, dv * bdis_s)
                else:
                    missing_cells[bdis_col] = missing_cells.get(bdis_col, 0) + 1
            if u_a is not None:
                uv = u_a[i]
                if _isfinite(uv):
                    uk = w * max(0.0, uv * u_s)
                else:
                    missing_cells[u_col] = missing_cells.get(u_col, 0) + 1
                    uk = 0.0
                e_user += uk
                if imp_a is not None and _isfinite(imp_a[i]):
                    billable_load += uk
                    e_imp += imp_k
                    self_cons += sol_k if sol_k is not None else max(0.0, uk - imp_k)
                elif sol_k is not None:
                    billable_load += uk
                    self_cons += sol_k
                    e_imp += max(0.0, uk - sol_k)
                elif egrid_col and _isfinite(eg_a[i] if eg_a is not None else ev):
                    billable_load += uk
                    inf_imp = w * max(0.0, -signed_eg)
                    e_imp += inf_imp
                    self_cons += max(0.0, uk - inf_imp)
                else:
                    # Gross export is not a signed grid meter. Price it without crediting unverified load.
                    any_uninferable_load = True
                gross_exp += pos_exp_k
            else:
                aux_k = imp_k if imp_a is not None else (w * max(0.0, -signed_eg))
                night_aux += aux_k
                e_imp += aux_k
                sc_r = float(sc_ratio_cfg) if sc_ratio_cfg is not None else 0.0
                self_cons += pos_exp_k * sc_r
                gross_exp += pos_exp_k * (1.0 - sc_r)

        if curtail_neg and er < 0.0:
            curt, act_exp, neg_avoid = gross_exp, 0.0, gross_exp * (-er)
        else:
            curt, act_exp, neg_avoid = 0.0, gross_exp, 0.0
        export_series[i] = act_exp
        exp_rev = act_exp * er
        base_bill = billable_load * ir
        act_bill = e_imp * ir
        avoided_imp = (base_bill - act_bill) if has_load else (self_cons * ir - act_bill)

        totals["gross_export_kwh"] += gross_exp
        totals["pv_export_kwh"] += act_exp
        totals["net_grid_energy_kwh"] += act_exp - e_imp
        totals["night_auxiliary_import_kwh"] += night_aux
        totals["grid_import_kwh"] += e_imp
        totals["load_kwh"] += e_user
        totals["self_consumed_kwh"] += self_cons
        totals["battery_charge_kwh"] += e_bch
        totals["battery_discharge_kwh"] += e_bdis
        totals["export_revenue"] += exp_rev
        totals["baseline_grid_bill"] += base_bill
        totals["actual_grid_bill"] += act_bill
        totals["avoided_import_savings"] += avoided_imp
        totals["negative_price_curtailed_kwh"] += curt
        totals["negative_price_avoided_loss"] += neg_avoid

        mm = monthly[m]
        mm["e_grid"] += act_exp + self_cons
        mm["e_user"] += e_user
        mm["e_from_grid"] += e_imp
        mm["e_bat_ch"] += e_bch
        mm["e_bat_dis"] += e_bdis
        mm["export_rev"] += exp_rev
        mm["baseline_bill"] += base_bill
        mm["import_cost"] += act_bill
        mm["self_cons"] += self_cons
        if has_load:
            bpk, apk = e_user * inv_dt, e_imp * inv_dt
            if bpk > mm["baseline_peak_kw"]:
                mm["baseline_peak_kw"] = bpk
            if apk > mm["actual_peak_kw"]:
                mm["actual_peak_kw"] = apk

        hp = hourly_prof[h]
        hp["count"] += 1
        hp["e_grid"] += act_exp + self_cons
        hp["e_user"] += e_user
        hp["e_from_grid"] += e_imp
        hp["e_bat_ch"] += e_bch
        hp["e_bat_dis"] += e_bdis
        hp["import_rate_sum"] += ir
        hp["export_rate_sum"] += er

    coverage_hours = n_rows * dt_hours
    dc_warnings: list[str] = []
    if any_uninferable_load:
        dc_warnings.append("One or more CSVs include E_User without valid EFrGrid, E_Solar, or E_Grid readings; "
                           "uninferable self-consumption, avoided import, and demand savings were excluded.")
    demand_summary: dict[str, Any] | None = None
    y1_demand_savings = 0.0
    dc_cfg = tariff.get("demand_charge")
    if dc_cfg is not None:
        if not has_load:
            dc_warnings.append("tariff.demand_charge was configured, but the CSV has no E_User load column; monthly demand charges and peak shaving savings were skipped.")
        elif any_uninferable_load:
            dc_warnings.append("tariff.demand_charge was configured, but one or more CSVs lack valid EFrGrid/E_Solar/E_Grid readings alongside E_User; demand savings were skipped.")
        else:
            rate, active_months = float(dc_cfg["demand_rate_per_kw_month"]), dc_cfg["months"]
            monthly_demand = []
            base_dc_total = act_dc_total = 0.0
            for m in range(1, 13):
                b_kw, a_kw = monthly[m]["baseline_peak_kw"], monthly[m]["actual_peak_kw"]
                b_cost, a_cost = (b_kw * rate, a_kw * rate) if m in active_months else (0.0, 0.0)
                base_dc_total += b_cost
                act_dc_total += a_cost
                monthly_demand.append({
                    "month": m, "active": m in active_months,
                    "baseline_peak_kw": round(b_kw, 3), "actual_peak_kw": round(a_kw, 3),
                    "peak_reduction_kw": round(b_kw - a_kw, 3), "baseline_demand_charge": round(b_cost, 2),
                    "actual_demand_charge": round(a_cost, 2), "demand_savings": round(b_cost - a_cost, 2),
                })
            cap_charge = None
            rec_mode = dc_cfg["billing_mode"]
            if dc_cfg.get("capacity_rate_per_kva_month") is not None and dc_cfg.get("contract_capacity_kva") is not None:
                cap_charge = len(active_months) * float(dc_cfg["contract_capacity_kva"]) * float(dc_cfg["capacity_rate_per_kva_month"])
                rec_mode = "demand" if act_dc_total <= cap_charge else "capacity"
            if dc_cfg["billing_mode"] == "demand":
                y1_demand_savings = base_dc_total - act_dc_total
            elif dc_cfg["billing_mode"] == "capacity":
                y1_demand_savings = 0.0
            elif cap_charge is not None:
                y1_demand_savings = min(base_dc_total, cap_charge) - min(act_dc_total, cap_charge)
            demand_summary = {
                "billing_mode": dc_cfg["billing_mode"], "recommended_billing_mode": rec_mode,
                "demand_rate_per_kw_month": rate,
                "annual_baseline_peak_max_kw": round(max(r["baseline_peak_kw"] for r in monthly_demand), 3),
                "annual_actual_peak_max_kw": round(max(r["actual_peak_kw"] for r in monthly_demand), 3),
                "avg_monthly_peak_reduction_kw": round(sum(r["peak_reduction_kw"] for r in monthly_demand if r["active"]) / max(1, len(active_months)), 3),
                "baseline_annual_demand_charge": round(base_dc_total, 2), "actual_annual_demand_charge": round(act_dc_total, 2),
                "annual_capacity_charge": round(cap_charge, 2) if cap_charge is not None else None,
                "annual_demand_savings": round(y1_demand_savings, 2), "monthly_peaks": monthly_demand,
            }

    y1_energy = totals["pv_export_kwh"] + totals["self_consumed_kwh"]
    y1_energy_ben = totals["export_revenue"] + totals["avoided_import_savings"]
    monthly_summary = [
        {
            "month": m, "pv_energy_kwh": round(monthly[m]["e_grid"], 2), "self_consumed_kwh": round(monthly[m]["self_cons"], 2),
            "load_kwh": round(monthly[m]["e_user"], 2), "grid_import_kwh": round(monthly[m]["e_from_grid"], 2),
            "battery_charge_kwh": round(monthly[m]["e_bat_ch"], 2), "battery_discharge_kwh": round(monthly[m]["e_bat_dis"], 2),
            "export_revenue": round(monthly[m]["export_rev"], 2),
            "avoided_import_savings": round(monthly[m]["baseline_bill"] - monthly[m]["import_cost"], 2),
            "gross_benefit": round(monthly[m]["export_rev"] + (monthly[m]["baseline_bill"] - monthly[m]["import_cost"]), 2),
            "baseline_peak_kw": round(monthly[m]["baseline_peak_kw"], 3), "actual_peak_kw": round(monthly[m]["actual_peak_kw"], 3),
        }
        for m in range(1, 13)
    ]
    typical_day = [
        {
            "hour": h,
            "avg_pv_kw": round(hourly_prof[h]["e_grid"] / (hourly_prof[h]["count"] * dt_hours), 3) if (hourly_prof[h]["count"] and dt_hours > 0) else 0.0,
            "avg_load_kw": round(hourly_prof[h]["e_user"] / (hourly_prof[h]["count"] * dt_hours), 3) if (hourly_prof[h]["count"] and dt_hours > 0) else 0.0,
            "avg_grid_import_kw": round(hourly_prof[h]["e_from_grid"] / (hourly_prof[h]["count"] * dt_hours), 3) if (hourly_prof[h]["count"] and dt_hours > 0) else 0.0,
            "avg_battery_charge_kw": round(hourly_prof[h]["e_bat_ch"] / (hourly_prof[h]["count"] * dt_hours), 3) if (hourly_prof[h]["count"] and dt_hours > 0) else 0.0,
            "avg_battery_discharge_kw": round(hourly_prof[h]["e_bat_dis"] / (hourly_prof[h]["count"] * dt_hours), 3) if (hourly_prof[h]["count"] and dt_hours > 0) else 0.0,
            "avg_import_rate": round(hourly_prof[h]["import_rate_sum"] / hourly_prof[h]["count"], 4) if hourly_prof[h]["count"] else 0.0,
            "avg_export_rate": round(hourly_prof[h]["export_rate_sum"] / hourly_prof[h]["count"], 4) if hourly_prof[h]["count"] else 0.0,
        }
        for h in range(24)
    ]
    return {
        "rows": n_rows, "step_minutes": round(dt_hours * 60.0, 4), "coverage_hours": round(coverage_hours, 2),
        "is_full_year": coverage_hours >= 8736.0, "data_complete": not missing_cells,
        "missing_data_cells": missing_cells, "has_load": has_load, "has_storage": has_storage,
        "has_battery_discharge": has_bdis, "year1_energy_kwh": y1_energy, "year1_energy_benefit": y1_energy_ben,
        "year1_demand_savings": y1_demand_savings, "year1_gross_benefit": y1_energy_ben + y1_demand_savings,
        "energy_summary": {k: round(v, 2) for k, v in totals.items()}, "demand_charge_summary": demand_summary,
        "tou_breakdown": {}, "monthly_summary": monthly_summary, "typical_day_profile": typical_day,
        "spot_price_summary": spot_stats, "_export_kwh_series": export_series, "_exp_rates": exp_rates,
        "warnings": list(dc_warnings),
    }
