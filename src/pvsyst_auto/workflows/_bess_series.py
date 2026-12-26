"""Columnar baseline PV + load series loader for Stage-1 BESS optimization."""
from __future__ import annotations

from array import array
import calendar
import math
from pathlib import Path
from typing import Any

from pvsyst_auto.engineering._revenue_stacking import load_spot_price_series
from pvsyst_auto.engineering._settlement_fast import build_regular_calendar, compile_tou_rate_table
from pvsyst_auto.results import RegularResultCsv
from pvsyst_auto.validation import finite_number as _finite


def load_baseline_series(
    csv_path: Path,
    *,
    tariff: dict,
    load_profile: dict | None,
    workspace: Path | None = None,
    resolve_hourly_csv_load=None,
    load_clipping: bool = False,
    return_stamps: bool = False,
) -> dict[str, Any]:
    """Load baseline PV (+ optional E_User load) CSV into flat array('d') / array('B') buffers."""
    ext_mode = None
    ext_const_kw = 0.0
    ext_daily_kw: list[float] = []
    if load_profile is not None:
        if not isinstance(load_profile, dict):
            raise ValueError("load_profile must be an object")
        ext_mode = load_profile.get("mode")
        if ext_mode == "constant":
            ext_const_kw = _finite(load_profile.get("power_kw"), "load_profile.power_kw", minimum=0.0)
        elif ext_mode == "daily":
            arr = load_profile.get("daily_power_kw")
            if not isinstance(arr, list) or len(arr) != 24:
                raise ValueError("load_profile.daily_power_kw must contain exactly 24 numbers")
            ext_daily_kw = [_finite(v, f"load_profile.daily_power_kw[{i}]", minimum=0.0) for i, v in enumerate(arr)]
        elif ext_mode == "hourly_csv":
            if workspace is None:
                workspace = csv_path.parents[1] if csv_path.parent.name in ("Results", "UserHourly") else None
        else:
            raise ValueError("load_profile.mode must be 'constant', 'daily', or 'hourly_csv'")

    reader = RegularResultCsv(
        csv_path,
        empty_message="Baseline CSV contains no rows",
        irregular_message=(
            "Baseline CSV timestamps do not have a regular cadence (missing, duplicate, or out-of-order rows); "
            "cannot simulate BESS dispatch reliably"
        ),
        required_any_of=("E_Grid", "EToGrid"),
        missing_required_message="Baseline CSV must contain E_Grid or EToGrid",
    )

    rate_table = compile_tou_rate_table(tariff)
    col_loaded = reader.load_columnar()
    if col_loaded is not None:
        table, dt_hours = col_loaded
        idx = reader.idx
        pv_col = "E_Grid" if "E_Grid" in idx else "EToGrid"
        has_load_col = "E_User" in idx
        has_load = has_load_col or ext_mode is not None
        has_etogrid = "EToGrid" in idx
        has_esolar = "E_Solar" in idx
        has_efrgrid = "EFrGrid" in idx
        has_signed_net = "E_Grid" in idx
        has_clipping_col = bool(load_clipping and "IL_Pmax" in idx)
        n_rows = table.n_rows
        step_sec = table.regular_step_sec if table.regular_step_sec is not None else 3600
        start_sec_meta = table.start_sec
        step_sec_meta = step_sec
        months, hours, weekends, day_keys = build_regular_calendar(table.start_sec, step_sec, n_rows)

        _isfinite = math.isfinite
        pv_kw = array("d", [0.0]) * n_rows
        clipped_kw = array("d", [0.0]) * n_rows
        load_kw = array("d", [0.0]) * n_rows
        night_aux_kw = array("d", [0.0]) * n_rows
        imp_rates = array("d", [0.0]) * n_rows
        exp_rates = array("d", [0.0]) * n_rows
        if has_clipping_col:
            clip_arr = table.column("IL_Pmax")
            clip_scale = reader.col_kw_scale("IL_Pmax", dt_hours)
            for i in range(n_rows):
                cv = clip_arr[i]
                if _isfinite(cv) and cv > 0.0:
                    clipped_kw[i] = cv * clip_scale

        user_arr = table.column("E_User") if has_load_col else None
        user_scale = reader.col_kw_scale("E_User", dt_hours) if has_load_col else 0.0
        explicit_export = has_etogrid and (has_esolar or has_load_col)
        grid_col = "EToGrid" if explicit_export else pv_col
        grid_arr = table.column(grid_col)
        grid_scale = reader.col_kw_scale(grid_col, dt_hours)
        solar_arr = table.column("E_Solar") if has_esolar else None
        solar_scale = reader.col_kw_scale("E_Solar", dt_hours) if has_esolar else 0.0
        import_arr = table.column("EFrGrid") if has_load_col and not has_esolar and has_efrgrid else None
        import_scale = reader.col_kw_scale("EFrGrid", dt_hours) if import_arr is not None else 0.0
        for index in range(n_rows):
            user_kw = 0.0
            if has_load_col:
                user = user_arr[index]
                if _isfinite(user) and user > 0.0:
                    user_kw = user * user_scale
            grid = grid_arr[index]
            grid_kw = grid * grid_scale if _isfinite(grid) else 0.0
            production = max(0.0, grid_kw)
            if has_esolar:
                solar = solar_arr[index]
                if _isfinite(solar) and solar > 0.0:
                    production += solar * solar_scale
            elif has_load_col and (import_arr is not None or not explicit_export):
                if import_arr is not None:
                    imported = import_arr[index]
                    import_kw = imported * import_scale if _isfinite(imported) and imported > 0.0 else 0.0
                else:
                    import_kw = max(0.0, -grid_kw)
                production += max(0.0, user_kw - import_kw)
            pv_kw[index] = production
            if ext_mode == "constant":
                load_kw[index] = ext_const_kw
            elif ext_mode == "daily":
                load_kw[index] = ext_daily_kw[hours[index]]
            else:
                load_kw[index] = user_kw
            rate_index = months[index] * 48 + (24 if weekends[index] else 0) + hours[index]
            _, imp_rates[index], exp_rates[index] = rate_table[rate_index]

        if not has_load and (has_efrgrid or has_signed_net):
            aux_col = "EFrGrid" if has_efrgrid else "E_Grid"
            aux_arr = table.column(aux_col)
            aux_scale = reader.col_kw_scale(aux_col, dt_hours)
            for index in range(n_rows):
                demand = aux_arr[index] if has_efrgrid else -aux_arr[index]
                if _isfinite(demand) and demand > 0.0:
                    night_aux_kw[index] = demand * aux_scale

        if return_stamps or ext_mode == "hourly_csv":
            pv_stamps = list(table.iter_timestamps())
    else:
        idx = {}
        start_sec_meta = None
        step_sec_meta = None
        pv_col = None
        has_load = ext_mode is not None
        has_load_col = has_etogrid = has_esolar = has_efrgrid = has_signed_net = has_clipping_col = False
        months = array("B")
        hours = array("B")
        day_keys = array("I")
        weekends = array("B")
        pv_stamps = []
        pv_kw = array("d")
        clipped_kw = array("d")
        load_kw = array("d")
        night_aux_kw = array("d")
        imp_rates = array("d")
        exp_rates = array("d")

        for stamp, row, dt_hours in reader.iter_rows():
            pv_stamps.append(stamp)
            if not idx:
                idx = reader.idx
                pv_col = "E_Grid" if "E_Grid" in idx else "EToGrid"
                has_load_col = "E_User" in idx
                has_load = has_load_col or ext_mode is not None
                has_etogrid = "EToGrid" in idx
                has_esolar = "E_Solar" in idx
                has_efrgrid = "EFrGrid" in idx
                has_signed_net = "E_Grid" in idx
                has_clipping_col = bool(load_clipping and "IL_Pmax" in idx)

            csv_l_kw = max(0.0, reader.cell_kw(row, "E_User", dt_hours)) if has_load_col else 0.0
            if has_etogrid and (has_esolar or has_load_col):
                exp_kw = max(0.0, reader.cell_kw(row, "EToGrid", dt_hours))
                if has_esolar:
                    sc_kw = max(0.0, reader.cell_kw(row, "E_Solar", dt_hours))
                elif has_efrgrid:
                    sc_kw = max(0.0, csv_l_kw - max(0.0, reader.cell_kw(row, "EFrGrid", dt_hours)))
                else:
                    sc_kw = 0.0
                p_kw = exp_kw + sc_kw
            elif has_esolar:
                p_kw = max(0.0, reader.cell_kw(row, pv_col, dt_hours)) + max(0.0, reader.cell_kw(row, "E_Solar", dt_hours))
            else:
                grid_kw = reader.cell_kw(row, pv_col, dt_hours)
                p_kw = max(0.0, grid_kw)
                if has_load_col:
                    imp_kw = max(0.0, reader.cell_kw(row, "EFrGrid", dt_hours)) if has_efrgrid else max(0.0, -grid_kw)
                    p_kw += max(0.0, csv_l_kw - imp_kw)

            if ext_mode == "constant":
                l_kw = max(0.0, ext_const_kw)
            elif ext_mode == "daily":
                l_kw = max(0.0, ext_daily_kw[stamp.hour])
            elif has_load_col:
                l_kw = csv_l_kw
            else:
                l_kw = 0.0
            is_wknd = 1 if stamp.weekday() >= 5 else 0
            _, imp_r, exp_r = rate_table[stamp.month * 48 + (24 if is_wknd else 0) + stamp.hour]
            months.append(stamp.month)
            hours.append(stamp.hour)
            day_keys.append(stamp.toordinal())
            weekends.append(is_wknd)
            if not has_load:
                if has_efrgrid:
                    aux_kw = max(0.0, reader.cell_kw(row, "EFrGrid", dt_hours))
                elif has_signed_net:
                    aux_kw = max(0.0, -reader.cell_kw(row, "E_Grid", dt_hours))
                else:
                    aux_kw = 0.0
            else:
                aux_kw = 0.0
            pv_kw.append(p_kw)
            clipped_kw.append(max(0.0, reader.cell_kw(row, "IL_Pmax", dt_hours)) if has_clipping_col else 0.0)
            load_kw.append(l_kw)
            night_aux_kw.append(aux_kw)
            imp_rates.append(imp_r)
            exp_rates.append(exp_r)

        if len(pv_stamps) >= 2:
            start_sec_meta = calendar.timegm(pv_stamps[0].timetuple())
            step_sec_meta = int(round((pv_stamps[1] - pv_stamps[0]).total_seconds()))

    if ext_mode == "hourly_csv":
        if reader.step_minutes is not None and abs(reader.step_minutes - 60.0) > 1e-6:
            raise ValueError(
                f"load_profile.mode='hourly_csv' requires an hourly (60-minute) baseline PV CSV, "
                f"got {reader.step_minutes}-minute cadence"
            )
        load_kw = array("d", resolve_hourly_csv_load(workspace, load_profile, len(pv_kw), pv_stamps=pv_stamps))

    spot_stats: dict[str, Any] | None = None
    if tariff.get("spot_price") is not None:
        imp_rates, exp_rates, spot_stats = load_spot_price_series(
            tariff["spot_price"],
            n_rows=len(pv_kw),
            workspace=workspace,
            expected_start_sec=start_sec_meta,
            expected_step_sec=step_sec_meta,
        )

    dt_h = (reader.step_minutes if reader.step_minutes is not None else 60.0) / 60.0
    base_month_peaks = [0.0] * 13
    max_load = 0.0
    for m, l_kw in zip(months, load_kw):
        if l_kw > base_month_peaks[m]:
            base_month_peaks[m] = l_kw
        if l_kw > max_load:
            max_load = l_kw
    y1_energy_kwh = sum(pv_kw) * dt_h
    peak_pv_ac_kw = max(pv_kw) if pv_kw else 0.0
    if not has_load and len(night_aux_kw) == len(pv_kw):
        night_aux_kwh = math.fsum(night_aux_kw) * dt_h
        night_aux_import_cost = math.fsum(a * r for a, r in zip(night_aux_kw, imp_rates)) * dt_h
    else:
        night_aux_kwh = 0.0
        night_aux_import_cost = 0.0

    return {
        "rows": reader.rows_count,
        "dt_hours": dt_h,
        "has_load": has_load,
        "has_clipping_col": has_clipping_col,
        "peak_pv_ac_kw": peak_pv_ac_kw,
        "months": months,
        "hours": hours,
        "day_keys": day_keys,
        "weekends": weekends,
        "pv_kw": pv_kw,
        "clipped_kw": clipped_kw,
        "load_kw": load_kw,
        "imp_rates": imp_rates,
        "exp_rates": exp_rates,
        "base_month_peaks": base_month_peaks,
        "max_load": max_load,
        "y1_energy_kwh": y1_energy_kwh,
        "night_aux_kwh": night_aux_kwh,
        "night_aux_import_cost": night_aux_import_cost,
        **({"pv_stamps": pv_stamps} if return_stamps else {}),
        **({"spot_price_summary": spot_stats} if spot_stats is not None else {}),
    }
