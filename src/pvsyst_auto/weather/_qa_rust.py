"""Zero-copy Rust dispatch bridge for 105k-row weather CSV QA (`weather/preparation.py:_inspect_weather`)."""
from __future__ import annotations

from typing import Any

from pvsyst_auto._accel import get_rust_core


def try_inspect_weather_rows_rust(
    *,
    text: str,
    skip_lines: int,
    separator: str,
    headers: list[str],
    unit_map: dict[str, str],
    scales: dict[str, float],
    numeric_columns: set[str],
    irradiance_cols: set[str],
    other_units: dict[str, set[str]],
    max_rows: int,
    resolved_step: int,
    meta_year: int | None,
    expected_year: int | None,
    issues: list[str],
    issue_count: int,
) -> dict[str, Any] | None:
    """Run Rust single-pass CSV QA kernel when available; return None to fall back to Python csv.reader."""
    rs = get_rust_core()
    if rs is None or not hasattr(rs, "inspect_weather_csv_rows_rs"):
        return None
    if len(separator) != 1:
        return None

    col_idx = {name: i for i, name in enumerate(headers)}
    year_col = col_idx.get("Year")
    month_col = col_idx["Month"]
    day_col = col_idx["Day"]
    hour_col = col_idx["Hour"]
    minute_col = col_idx.get("Minute")

    non_neg_cols = irradiance_cols | {"WindVel", "RH", "Pw", "Linke", "Aod"}
    num_specs: list[tuple[int, str, int, float | None, int]] = []
    for name in sorted(numeric_columns):
        flags = 0
        if name in non_neg_cols:
            flags |= 1
        if name == "RH":
            flags |= 2
        if name == "Tamb":
            flags |= 4
        mslot = 1 if name == "GHI" else (2 if name == "DHI" else (3 if name == "Tamb" else 0))
        if name == "Tamb":
            sc_opt = 1.0 if unit_map.get("Tamb") in other_units.get("Tamb", set()) else None
        else:
            sc_opt = scales.get(name)
        num_specs.append((col_idx[name], name, flags, sc_opt, mslot))

    res = rs.inspect_weather_csv_rows_rs(
        text,
        int(skip_lines),
        separator,
        len(headers),
        int(max_rows),
        int(resolved_step),
        meta_year,
        expected_year,
        year_col,
        month_col,
        day_col,
        hour_col,
        minute_col,
        num_specs,
        scales.get("GHI"),
        scales.get("DHI"),
        int(issue_count),
        len(issues),
    )
    if res is None:
        return None

    (
        (rows, duplicates, out_of_order, off_grid, invalid_dates, first_str, last_str, resolved_year),
        (expected_rows, missing_count, unexpected_count, missing_examples, tamb_extreme),
        (month_rows, month_ghi, month_dhi, month_tamb, new_issues, new_issue_count),
    ) = res

    issues.extend(new_issues)
    months = []
    for m_idx in range(12):
        g_cnt, g_val = month_ghi[m_idx]
        d_cnt, d_val = month_dhi[m_idx]
        t_cnt, t_val = month_tamb[m_idx]
        months.append({
            "month": m_idx + 1,
            "rows": int(month_rows[m_idx]),
            "GHI": {"finite_samples": int(g_cnt), "observed_kwh_m2": g_val},
            "DHI": {"finite_samples": int(d_cnt), "observed_kwh_m2": d_val},
            "Tamb": {"finite_samples": int(t_cnt), "observed_mean_degC": t_val},
        })

    return {
        "rows": int(rows),
        "duplicates": int(duplicates),
        "out_of_order": int(out_of_order),
        "off_grid": int(off_grid),
        "invalid_dates": int(invalid_dates),
        "first_str": first_str,
        "last_str": last_str,
        "year": resolved_year,
        "expected_rows": int(expected_rows),
        "missing_count": int(missing_count),
        "unexpected_count": int(unexpected_count),
        "missing_examples": list(missing_examples),
        "months": months,
        "tamb_extreme": bool(tamb_extreme),
        "issue_count": int(new_issue_count),
        "backend": "rust_weather_qa",
    }
