"""Numerical BESS dispatch kernels powered by the mandatory Rust `_core_rs` engine."""
from __future__ import annotations

from array import array
from typing import Any

from pvsyst_auto._accel import require_rust_core
from pvsyst_auto.workflows._bess_series import load_baseline_series  # noqa: F401


def _buf_arg(seq: Any, expected_typecode: str) -> Any:
    """Pass raw native-endian bytes when `seq` is a matching stdlib `array` or `memoryview`, else pass through."""
    if isinstance(seq, array) and seq.typecode == expected_typecode:
        return seq.tobytes()
    if isinstance(seq, memoryview) and seq.format == expected_typecode:
        return seq.tobytes()
    return seq


def _day_keys_buf(day_keys: Any) -> Any:
    """Encode day keys as unsigned 32-bit integers (supporting both native `array('I')` and arbitrary keys)."""
    if isinstance(day_keys, (array, memoryview)):
        return _buf_arg(day_keys, "I")
    if not day_keys or isinstance(day_keys[0], int):
        return day_keys
    seen: dict[Any, int] = {}
    out = array("I")
    for k in day_keys:
        idx = seen.get(k)
        if idx is None:
            idx = len(seen)
            seen[k] = idx
        out.append(idx)
    return out.tobytes()


def dispatch_tou_peak_shaving_py(
    *,
    dt: float,
    day_keys,
    weekends,
    months,
    hours,
    pv_list,
    ld_list,
    imp_list,
    exp_list,
    has_load: bool,
    bess_kwh: float,
    pcs_kw: float,
    soc_min_f: float,
    soc_max_f: float,
    soc_init_f: float,
    reserve_f: float,
    rte: float,
    allow_grid_ch: bool,
    peak_limit_cfg: float | None,
    max_daily_cycles: float | None,
    margin: float,
    dc_cfg: dict[str, Any] | None,
    sc_ratio_no_load: float,
    win_flags: bytes | bytearray,
    base_month_peaks: list[float],
    max_load: float,
) -> tuple[float, float, float, float, float, float, float, float, float, float, float, float, float, list[float]]:
    """Rust hot loop for C&I two-charge-two-discharge TOU + demand peak-shaving."""
    rs = require_rust_core()
    scalars, peaks = rs.dispatch_tou_peak_shaving_rs(
        float(dt),
        _day_keys_buf(day_keys),
        _buf_arg(weekends, "B"),
        _buf_arg(months, "B"),
        _buf_arg(hours, "B"),
        _buf_arg(pv_list, "d"),
        _buf_arg(ld_list, "d"),
        _buf_arg(imp_list, "d"),
        _buf_arg(exp_list, "d"),
        bool(has_load),
        float(bess_kwh),
        float(pcs_kw),
        float(soc_min_f),
        float(soc_max_f),
        float(soc_init_f),
        float(reserve_f),
        float(rte),
        bool(allow_grid_ch),
        float(peak_limit_cfg) if peak_limit_cfg is not None else None,
        float(max_daily_cycles) if max_daily_cycles is not None else None,
        float(margin),
        dc_cfg is not None,
        float(sc_ratio_no_load),
        bytes(win_flags),
        [float(v) for v in base_month_peaks],
        float(max_load),
    )
    return (*scalars, peaks)


def dispatch_candidate_fast_py(
    *,
    dt: float,
    day_keys,
    months,
    hours,
    pv_list,
    ld_list,
    imp_list,
    exp_list,
    has_load: bool,
    bess_kwh: float,
    pcs_kw: float,
    strat_code: int,
    soc_min_f: float,
    soc_max_f: float,
    soc_init_f: float,
    rte: float,
    allow_grid_ch: bool,
    peak_limit_cfg: float | None,
    max_daily_cycles: float | None,
    has_dc: bool,
    sc_ratio_no_load: float,
    ch_mask: bytes | bytearray,
    dis_mask: bytes | bytearray,
    no_charge_hours: bool,
    base_month_peaks: list[float],
    max_load: float,
) -> tuple[float, float, float, float, float, float, float, float, float, float, float, list[float]]:
    """Rust hot loop for self_consumption / peak_shaving / tou_arbitrage dispatch."""
    rs = require_rust_core()
    scalars, peaks = rs.dispatch_candidate_fast_rs(
        float(dt),
        _day_keys_buf(day_keys),
        _buf_arg(months, "B"),
        _buf_arg(hours, "B"),
        _buf_arg(pv_list, "d"),
        _buf_arg(ld_list, "d"),
        _buf_arg(imp_list, "d"),
        _buf_arg(exp_list, "d"),
        bool(has_load),
        float(bess_kwh),
        float(pcs_kw),
        int(strat_code),
        float(soc_min_f),
        float(soc_max_f),
        float(soc_init_f),
        float(rte),
        bool(allow_grid_ch),
        float(peak_limit_cfg) if peak_limit_cfg is not None else None,
        float(max_daily_cycles) if max_daily_cycles is not None else None,
        bool(has_dc),
        float(sc_ratio_no_load),
        bytes(ch_mask),
        bytes(dis_mask),
        bool(no_charge_hours),
        [float(v) for v in base_month_peaks],
        float(max_load),
    )
    return (*scalars, peaks)


def encode_dispatch_windows(windows: dict) -> bytes:
    """Pack the 12 weekday/weekend schedules in the native 1-based month layout."""
    win_flags = bytearray(624)
    for m_idx in range(1, 13):
        base_m = m_idx * 48
        for is_w, dt_key in ((0, "weekday"), (1, "weekend")):
            ch_h, dis_h = windows[(m_idx, dt_key)]
            off = base_m + (24 if is_w else 0)
            for hr in ch_h:
                win_flags[off + hr] |= 1
            for hr in dis_h:
                win_flags[off + hr] |= 2
    return bytes(win_flags)


def sweep_bess_batch_opt(
    *,
    series: dict[str, Any],
    tariff: dict,
    bess_params: dict[str, Any],
    windows: dict[tuple[int, str], tuple[frozenset[int], frozenset[int]]],
    charge_hours: frozenset[int],
    discharge_hours: frozenset[int],
    jobs: list[tuple[float, float, str, bool]],
    compute_demand_charge_savings,
) -> list[dict[str, Any]] | None:
    """Evaluate a batch of BESS dispatch jobs in parallel via Rust rayon."""
    if not jobs:
        return None
    rs = require_rust_core()
    day_keys = series.get("day_keys")

    dt = float(series["dt_hours"])
    has_load = bool(series["has_load"])
    soc_min_f = float(bess_params["soc_min"])
    soc_max_f = float(bess_params["soc_max"])
    soc_init_f = float(bess_params["initial_soc"])
    reserve_raw = bess_params.get("demand_reserve_soc")
    reserve_f = soc_min_f if reserve_raw is None else float(reserve_raw)
    if not (soc_min_f <= reserve_f <= soc_max_f):
        raise ValueError(
            f"bess_params.demand_reserve_soc ({reserve_f}) must lie within [soc_min={soc_min_f}, soc_max={soc_max_f}]"
        )
    rte = float(bess_params["round_trip_efficiency"])
    peak_limit_cfg = bess_params.get("peak_shaving_limit_kw")
    max_daily_cycles = bess_params.get("max_daily_cycles")
    margin = float(bess_params.get("grid_charge_peak_margin", 0.98))
    dc_cfg = tariff.get("demand_charge")
    base_month_peaks = series["base_month_peaks"]
    max_load = float(series["max_load"])
    y1_energy_kwh = float(series["y1_energy_kwh"])

    win_flags = encode_dispatch_windows(windows)
    ch_mask = bytearray(24)
    for hr in charge_hours:
        ch_mask[hr] = 1
    dis_mask = bytearray(24)
    for hr in discharge_hours:
        dis_mask[hr] = 1

    sc_ratio_no_load = (
        float(tariff["self_consumption_ratio"])
        if (not has_load and tariff["mode"] != "feed_in" and tariff["self_consumption_ratio"] is not None)
        else 0.0
    )
    strat_map = {"self_consumption": 0, "peak_shaving": 1, "tou_arbitrage": 2, "tou_peak_shaving": 3}
    rs_cands = [(float(b), float(p), strat_map[s], bool(ag)) for b, p, s, ag in jobs]

    raw_results = rs.sweep_bess_batch_rs(
        dt,
        _day_keys_buf(day_keys),
        _buf_arg(series["weekends"], "B"),
        _buf_arg(series["months"], "B"),
        _buf_arg(series["hours"], "B"),
        _buf_arg(series["pv_kw"], "d"),
        _buf_arg(series["load_kw"], "d"),
        _buf_arg(series["imp_rates"], "d"),
        _buf_arg(series["exp_rates"], "d"),
        has_load,
        soc_min_f,
        soc_max_f,
        soc_init_f,
        reserve_f,
        rte,
        float(peak_limit_cfg) if peak_limit_cfg is not None else None,
        float(max_daily_cycles) if max_daily_cycles is not None else None,
        margin,
        dc_cfg is not None,
        sc_ratio_no_load,
        win_flags,
        bytes(ch_mask),
        bytes(dis_mask),
        not charge_hours,
        [float(v) for v in base_month_peaks],
        max_load,
        rs_cands,
    )

    night_aux_kwh = 0.0 if has_load else float(series.get("night_aux_kwh") or 0.0)
    night_aux_cost = 0.0 if has_load else float(series.get("night_aux_import_cost") or 0.0)
    out: list[dict[str, Any]] = []
    for (b_kwh, _pcs, strat, _ag), (scalars, act_month_peaks) in zip(jobs, raw_results):
        (
            pv_export_kwh,
            grid_import_kwh,
            self_cons_kwh,
            bat_ch_ac_kwh,
            bat_dis_ac_kwh,
            bat_dis_dc_kwh,
            pv_to_bat_kwh,
            grid_to_bat_kwh,
            grid_charge_cost,
            export_rev,
            baseline_bill,
            actual_bill,
            max_day_dis_kwh,
        ) = scalars
        usable_kwh = max(0.0, b_kwh * (soc_max_f - soc_min_f))
        y1_demand_savings, avg_peak_red = compute_demand_charge_savings(
            dc_cfg, has_load, base_month_peaks, act_month_peaks,
        )
        grid_import_kwh += night_aux_kwh
        y1_energy_benefit = export_rev + (baseline_bill - actual_bill) - night_aux_cost
        eq_cycles = (bat_dis_dc_kwh / usable_kwh) if usable_kwh > 0.0 else 0.0
        sc_rate_pct = (self_cons_kwh / y1_energy_kwh * 100.0) if y1_energy_kwh > 0.0 else 0.0
        if strat == "tou_peak_shaving":
            max_day_cycles_obs = (max_day_dis_kwh / usable_kwh) if usable_kwh > 0.0 else 0.0
            out.append({
                "year1_energy_kwh": y1_energy_kwh,
                "year1_energy_benefit": y1_energy_benefit,
                "year1_demand_savings": y1_demand_savings,
                "year1_gross_benefit": y1_energy_benefit + y1_demand_savings,
                "pv_export_kwh": round(pv_export_kwh, 2),
                "grid_import_kwh": round(grid_import_kwh, 2),
                "self_consumed_kwh": round(self_cons_kwh, 2),
                "self_consumption_pct": round(sc_rate_pct, 2),
                "battery_charge_kwh": round(bat_ch_ac_kwh, 2),
                "battery_discharge_kwh": round(bat_dis_ac_kwh, 2),
                "pv_to_bat_kwh": round(pv_to_bat_kwh, 2),
                "grid_to_bat_kwh": round(grid_to_bat_kwh, 2),
                "grid_charge_cost": round(grid_charge_cost, 2),
                "equivalent_full_cycles": round(eq_cycles, 1),
                "max_daily_cycles_observed": round(max_day_cycles_obs, 3),
                "avg_monthly_peak_reduction_kw": round(avg_peak_red, 2),
                "max_monthly_peak_increase_kw": round(
                    max((act_month_peaks[m] - base_month_peaks[m] for m in range(1, 13)), default=0.0), 4
                ),
            })
        else:
            out.append({
                "year1_energy_kwh": y1_energy_kwh,
                "year1_energy_benefit": y1_energy_benefit,
                "year1_demand_savings": y1_demand_savings,
                "year1_gross_benefit": y1_energy_benefit + y1_demand_savings,
                "pv_export_kwh": round(pv_export_kwh, 2),
                "grid_import_kwh": round(grid_import_kwh, 2),
                "self_consumed_kwh": round(self_cons_kwh, 2),
                "self_consumption_pct": round(sc_rate_pct, 2),
                "battery_charge_kwh": round(bat_ch_ac_kwh, 2),
                "battery_discharge_kwh": round(bat_dis_ac_kwh, 2),
                "grid_to_bat_kwh": round(grid_to_bat_kwh, 2),
                "grid_charge_cost": round(grid_charge_cost, 2),
                "equivalent_full_cycles": round(eq_cycles, 1),
                "avg_monthly_peak_reduction_kw": round(avg_peak_red, 2),
            })
    return out
