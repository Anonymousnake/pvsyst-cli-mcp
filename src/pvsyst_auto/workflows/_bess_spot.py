"""Spot-price DP dispatch bridge (Rust kernel + Python fallback), sweep budget, and multi-regime stacking."""
from __future__ import annotations

from array import array
from typing import Any

from pvsyst_auto._accel import get_rust_core
from pvsyst_auto.engineering._revenue_stacking import (
    build_revenue_stacking_schedule,
    compute_dispatch_export_rates,
    resolve_ancillary_reserve,
)
from pvsyst_auto.workflows._bess_spot_py import dispatch_spot_dp_py

__all__ = [
    "dispatch_spot_dp_py",
    "check_spot_sweep_budget",
    "simulate_spot_dp_dispatch",
    "sweep_spot_bess_batch_opt",
    "validate_spot_optimizer_guards",
    "build_bess_candidate_stacking",
]

_EPS = 1.0e-9
_MAX_RUST_DP_TRANSITIONS = 3_000_000_000
_MAX_PYTHON_DP_TRANSITIONS = 300_000_000


def _buf_arg(seq: Any) -> Any:
    return seq.tobytes() if isinstance(seq, array) else seq


def _months_mask(dc_cfg: dict[str, Any] | None) -> int:
    if not dc_cfg or not dc_cfg.get("months"):
        return 0x0FFF
    mask = 0
    for m in dc_cfg["months"]:
        if 1 <= int(m) <= 12:
            mask |= 1 << (int(m) - 1)
    return mask


def _count_extra_expiry_regimes(stack_cfg: dict[str, Any] | None, *, life: int) -> int:
    """Count distinct post-Year-1 (ancillary, ppa_cfd) dispatch regimes triggered by contract expiries."""
    if stack_cfg is None or life <= 1:
        return 0
    ppa_cfg = stack_cfg.get("ppa_cfd")
    has_ppa = ppa_cfg is not None and ppa_cfg.get("mode") not in (None, "none")
    ppa_term = int(ppa_cfg["term_years"]) if has_ppa else 0
    has_anc = (
        float(stack_cfg.get("ancillary_reserve_kw") or 0.0) > 0.0
        or float(stack_cfg.get("ancillary_soc_reserve_pct") or 0.0) > 0.0
    )
    anc_term = int(stack_cfg["ancillary_term_years"]) if has_anc else 0
    if not has_anc and not has_ppa:
        return 0
    y1 = (has_anc, has_ppa)
    extra = {
        (bool(has_anc and yr <= anc_term), bool(has_ppa and yr <= ppa_term))
        for yr in range(2, life + 1)
    }
    extra.discard(y1)
    return len(extra)


def check_spot_sweep_budget(
    *,
    n_rows: int,
    dt_hours: float,
    bess_params: dict[str, Any],
    jobs: list[tuple[float, float, str, bool]],
    extra_solves: int = 1,
    stack_cfg: dict[str, Any] | None = None,
    project_life_years: int = 25,
    tariff: dict[str, Any] | None = None,
) -> None:
    """Enforce a hard compute budget on synchronous spot DP sweeps (including expiry regime & telemetry replays)."""
    m_states = int(bess_params.get("dp_soc_steps") or 51)
    steps_per_h = max(1, int(round(1.0 / dt_hours))) if dt_hours > 0 else 1
    h_steps = max(1, int(bess_params.get("rolling_horizon_hours") or 24) * steps_per_h)
    s_steps = max(1, min(h_steps, int(bess_params.get("rolling_step_hours") or 6) * steps_per_h))
    rolling_mult = max(1.0, h_steps / s_steps)
    rust_mod = get_rust_core()
    has_mc_jobs = any(s in ("multi_constraint", "spot_demand_coupled") for _, _, s, _ in jobs)
    use_rust = rust_mod is not None and (
        hasattr(rust_mod, "sweep_multi_constraint_bess_batch_rs") if has_mc_jobs else hasattr(rust_mod, "sweep_spot_bess_batch_rs")
    )
    limit = _MAX_RUST_DP_TRANSITIONS if use_rust else _MAX_PYTHON_DP_TRANSITIONS
    n_extra_regimes = _count_extra_expiry_regimes(stack_cfg, life=project_life_years)

    # Exact multi-constraint pass estimate: 1 pass for non-demand months, up to 16 passes for active demand months
    dc_cfg = (tariff or {}).get("demand_charge")
    if dc_cfg and float(dc_cfg.get("demand_rate_per_kw_month") or 0.0) > 1e-6 and str(dc_cfg.get("billing_mode") or "demand") in ("demand", "compare"):
        active_m = bin(_months_mask(dc_cfg)).count("1")
        mc_mult = 1.0 + (active_m / 12.0) * 15.0
    elif tariff is None:
        mc_mult = 16.0
    else:
        mc_mult = 1.0

    total_est = 0.0
    max_single = 0.0
    for b_kwh, p_kw, strat, _ag in jobs:
        if b_kwh <= _EPS or p_kw <= _EPS:
            continue
        if strat in ("multi_constraint", "spot_demand_coupled"):
            mult = mc_mult
        elif strat == "spot_rolling":
            mult = rolling_mult
        else:
            mult = 1.0
        cost = n_rows * m_states * m_states * mult
        total_est += cost * (1 + n_extra_regimes)
        if cost > max_single:
            max_single = cost
    total_est += max(0, int(extra_solves)) * max_single
    if total_est > limit:
        raise ValueError(
            f"Spot DP sweep estimated work ({total_est:.2e} transitions across {len(jobs)} jobs, "
            f"{n_extra_regimes} expiry regimes/job + {extra_solves} trace replay) "
            f"exceeds synchronous budget ({limit:.2e}); reduce bess_params.dp_soc_steps, increase rolling_step_hours, or narrow the grid"
        )


def _extract_spot_dispatch_settings(
    *,
    series: dict[str, Any],
    tariff: dict[str, Any],
    bess_params: dict[str, Any],
    stack_cfg: dict[str, Any] | None,
) -> dict[str, Any]:
    dt = float(series["dt_hours"])
    spot_cfg = tariff.get("spot_price")
    curtail_neg = bool(spot_cfg["curtail_on_negative_export"]) if spot_cfg else False
    ppa_cfd = stack_cfg.get("ppa_cfd") if stack_cfg else None
    disp_exp_rates = compute_dispatch_export_rates(
        series["exp_rates"], curtail_on_negative_export=curtail_neg, ppa_cfd=ppa_cfd,
    )
    dc_cfg = tariff.get("demand_charge")
    active_mask = _months_mask(dc_cfg)
    peak_limit = float(bess_params["peak_shaving_limit_kw"] or 0.0)
    # Cadence-normalized soft peak-shaving surrogate derived strictly from active billing months
    demand_pen = 0.0
    if dc_cfg and dc_cfg.get("billing_mode") in ("demand", "compare") and dc_cfg.get("demand_rate_per_kw_month", 0.0) > 0.0:
        if peak_limit <= 0.0 and series.get("has_load"):
            base_peaks = series.get("base_month_peaks") or []
            active_peaks = [
                float(base_peaks[m])
                for m in range(1, min(13, len(base_peaks)))
                if active_mask & (1 << (m - 1))
            ]
            max_pk = max(active_peaks, default=0.0)
            if max_pk > 0.0:
                peak_limit = max_pk * 0.85
        demand_pen = (float(dc_cfg["demand_rate_per_kw_month"]) / 10.0) * dt

    steps_per_hour = max(1, int(round(1.0 / dt))) if dt > 0 else 1
    h_hours = int(bess_params.get("rolling_horizon_hours") or 24)
    s_hours = int(bess_params.get("rolling_step_hours") or 6)
    return {
        "dt": dt, "curtail_neg": curtail_neg, "ppa_cfd": ppa_cfd, "disp_exp_rates": disp_exp_rates,
        "is_dc_coupled": bess_params.get("coupling") == "analytical_dc_coupled",
        "eta_dcdc": float(bess_params.get("dc_dc_efficiency", 0.98)),
        "eta_inv": float(bess_params.get("inverter_efficiency", 0.98)),
        "ac_limit_kw": float(bess_params["inverter_ac_limit_kw"]) if bess_params.get("inverter_ac_limit_kw") is not None else 0.0,
        "sc_ratio_no_load": (
            float(tariff["self_consumption_ratio"])
            if (tariff["mode"] != "feed_in" and tariff.get("self_consumption_ratio") is not None) else 0.0
        ),
        "deg_cost_per_kwh": float(bess_params.get("degradation_cost_per_kwh") or 0.0),
        "peak_limit_kw": peak_limit, "demand_penalty_per_kw": demand_pen,
        "active_demand_months_mask": active_mask,
        "dp_soc_steps": int(bess_params.get("dp_soc_steps") or 51),
        "rolling_horizon_steps": max(1, h_hours * steps_per_hour),
        "rolling_step_steps": max(1, s_hours * steps_per_hour),
    }


def _format_spot_sim_result(
    raw: dict[str, Any],
    *,
    series: dict[str, Any],
    tariff: dict[str, Any],
    bess_kwh: float,
    pcs_kw: float,
    strategy: str,
    is_dc_coupled: bool,
    backend: str,
    compute_demand_charge_savings,
    ppa_cfd: dict[str, Any] | None,
) -> dict[str, Any]:
    act_month_peaks = [0.0] + [float(v) for v in raw["month_peaks"]]
    dc_sav, avg_pk_red = compute_demand_charge_savings(
        tariff.get("demand_charge"), bool(series.get("has_load")), series["base_month_peaks"], act_month_peaks,
    )
    usable = raw["usable_eff_kwh"]
    efc = (raw["battery_discharge_kwh"] / usable) if usable > 1e-6 else 0.0
    tot_pv = raw["total_pv_kwh"]
    sc_pct = (raw["self_consumed_kwh"] / tot_pv * 100.0) if tot_pv > 1e-6 else 0.0
    base_clip, clip_rec = raw["baseline_clipped_kwh"], raw["clipping_recovered_kwh"]
    clip_pct = (clip_rec / base_clip * 100.0) if base_clip > 1e-6 else 0.0

    y1_post_cfd_benefit = float(raw["year1_energy_benefit"])
    cfd_delta = float(raw.get("ppa_cfd_settlement_delta") or 0.0) if ppa_cfd is not None else 0.0
    y1_merchant_benefit = y1_post_cfd_benefit - cfd_delta
    cfd_info = None
    if ppa_cfd is not None:
        cov = float(ppa_cfd.get("covered_share") or 0.0)
        settle_neg = bool(ppa_cfd.get("settle_negative_hours"))
        elig_merch = float(raw["merchant_export_revenue"]) if settle_neg else float(raw.get("non_neg_merchant_export_revenue", raw["merchant_export_revenue"]))
        cov_merch = cov * elig_merch
        cov_strike = cov_merch + cfd_delta
        cfd_info = {
            "merchant_export_revenue": round(float(raw.get("merchant_export_revenue") or 0.0), 2),
            "covered_merchant_revenue": round(cov_merch, 2),
            "covered_strike_revenue": round(cov_strike, 2),
            "ppa_cfd_settlement_delta": round(cfd_delta, 2),
            "post_cfd_export_revenue": round(float(raw.get("post_cfd_export_revenue") or 0.0), 2),
        }

    out: dict[str, Any] = {
        "backend": backend,
        "coupling": "analytical_dc_coupled" if is_dc_coupled else "ac_coupled",
        "dispatch_mode": "rolling_horizon" if strategy == "spot_rolling" else "perfect_foresight",
        "year1_energy_kwh": raw["year1_energy_kwh"],
        "year1_energy_benefit": y1_merchant_benefit,
        "year1_post_cfd_energy_benefit": y1_post_cfd_benefit,
        "year1_demand_savings": dc_sav,
        "year1_gross_benefit": y1_merchant_benefit + dc_sav,
        "cycling_shadow_cost": round(raw["cycling_shadow_cost"], 2),
        "self_consumption_pct": round(sc_pct, 2),
        "battery_charge_kwh": round(raw["battery_charge_kwh"], 2),
        "battery_discharge_kwh": round(raw["battery_discharge_kwh"], 2),
        "grid_to_bat_kwh": round(raw["grid_to_bat_kwh"], 2),
        "equivalent_full_cycles": round(efc, 2),
        "avg_monthly_peak_reduction_kw": round(avg_pk_red, 2),
        "negative_price_curtailed_kwh": round(raw["negative_price_curtailed_kwh"], 2),
        "negative_price_avoided_loss": round(raw["negative_price_avoided_loss"], 2),
        "actual_export_kwh": round(raw["actual_export_kwh"], 2),
        "initial_soc_kwh": round(raw["initial_soc_kwh"], 2),
        "terminal_soc_kwh": round(raw["terminal_soc_kwh"], 2),
        "clipping_recovered_kwh": round(clip_rec, 2),
        "baseline_clipped_kwh": round(base_clip, 2),
        "clipping_recovery_pct": round(clip_pct, 2),
        "bess_kwh": bess_kwh, "pcs_kw": pcs_kw,
    }
    if cfd_info is not None:
        out["ppa_cfd_year1"] = cfd_info
    if "bess_power_kw" in raw:
        out["spot_dispatch_series"] = {
            "bess_power_kw": raw["bess_power_kw"], "soc_pct": raw["soc_pct"],
            "curtailed_kw": raw["curtailed_kw"], "export_kwh": raw["export_kwh"],
        }
    return out


def simulate_spot_dp_dispatch(
    *,
    series: dict[str, Any],
    bess_kwh: float,
    pcs_kw: float,
    strategy: str,
    tariff: dict[str, Any],
    bess_params: dict[str, Any],
    compute_demand_charge_savings,
    stack_cfg: dict[str, Any] | None = None,
    allow_grid_override: bool | None = None,
    return_series: bool = False,
) -> dict[str, Any]:
    """Run deterministic DP spot-price or multi-constraint coupled dispatch for one candidate."""
    cfg = _extract_spot_dispatch_settings(series=series, tariff=tariff, bess_params=bess_params, stack_cfg=stack_cfg)
    from pvsyst_auto.workflows._bess_multi import MULTI_CONSTRAINT_STRATEGIES, simulate_multi_constraint_dispatch
    if strategy in MULTI_CONSTRAINT_STRATEGIES:
        return simulate_multi_constraint_dispatch(
            series=series, bess_kwh=bess_kwh, pcs_kw=pcs_kw, strategy=strategy, tariff=tariff,
            bess_params=bess_params, compute_demand_charge_savings=compute_demand_charge_savings,
            cfg=cfg, format_fn=_format_spot_sim_result, resolve_reserve_fn=resolve_ancillary_reserve,
            buf_arg_fn=_buf_arg, stack_cfg=stack_cfg, allow_grid_override=allow_grid_override,
            return_series=return_series,
        )
    allow_grid = bool(bess_params["allow_grid_charging"]) if allow_grid_override is None else bool(allow_grid_override)
    res_kw, res_soc = resolve_ancillary_reserve(
        stack_cfg, pcs_kw=pcs_kw, bess_kwh=bess_kwh, soc_min=float(bess_params["soc_min"]), soc_max=float(bess_params["soc_max"]),
    )
    mode_rolling = strategy == "spot_rolling"
    clipped_arr = series.get("clipped_kw") if cfg["is_dc_coupled"] else array("d")
    if clipped_arr is None:
        clipped_arr = array("d")

    rust_mod = get_rust_core()
    if rust_mod is not None and hasattr(rust_mod, "dispatch_spot_dp_rs"):
        raw = rust_mod.dispatch_spot_dp_rs(
            cfg["dt"], _buf_arg(series["months"]), _buf_arg(series["pv_kw"]), _buf_arg(clipped_arr),
            _buf_arg(series["load_kw"]), _buf_arg(series["imp_rates"]), _buf_arg(series["exp_rates"]),
            _buf_arg(cfg["disp_exp_rates"]), float(bess_kwh), float(pcs_kw),
            float(bess_params["soc_min"]), float(bess_params["soc_max"]), float(bess_params["initial_soc"]),
            float(bess_params["round_trip_efficiency"]), cfg["is_dc_coupled"], cfg["eta_dcdc"], cfg["eta_inv"],
            cfg["ac_limit_kw"], allow_grid, bool(series["has_load"]), cfg["sc_ratio_no_load"], cfg["curtail_neg"],
            cfg["deg_cost_per_kwh"], cfg["peak_limit_kw"], cfg["demand_penalty_per_kw"], cfg["active_demand_months_mask"],
            res_kw, res_soc, mode_rolling, cfg["dp_soc_steps"], cfg["rolling_horizon_steps"], cfg["rolling_step_steps"], return_series,
        )
        backend = "rust"
    else:
        raw = dispatch_spot_dp_py(
            dt=cfg["dt"], months=series["months"], pv_kw=series["pv_kw"], clipped_kw=clipped_arr,
            load_kw=series["load_kw"], imp_rates=series["imp_rates"], exp_rates=series["exp_rates"],
            disp_exp_rates=cfg["disp_exp_rates"], bess_kwh=float(bess_kwh), pcs_kw=float(pcs_kw),
            soc_min_f=float(bess_params["soc_min"]), soc_max_f=float(bess_params["soc_max"]),
            soc_init_f=float(bess_params["initial_soc"]), rte=float(bess_params["round_trip_efficiency"]),
            is_dc_coupled=cfg["is_dc_coupled"], eta_dcdc=cfg["eta_dcdc"], eta_inv=cfg["eta_inv"],
            ac_limit_kw=cfg["ac_limit_kw"], allow_grid_ch=allow_grid, has_load=bool(series["has_load"]),
            sc_ratio_no_load=cfg["sc_ratio_no_load"], curtail_neg=cfg["curtail_neg"],
            deg_cost_per_kwh=cfg["deg_cost_per_kwh"], peak_limit_kw=cfg["peak_limit_kw"],
            demand_penalty_per_kw=cfg["demand_penalty_per_kw"], active_demand_months_mask=cfg["active_demand_months_mask"],
            reserve_power_kw=res_kw, reserve_soc_frac=res_soc, mode_rolling=mode_rolling,
            dp_soc_steps=cfg["dp_soc_steps"], rolling_horizon_steps=cfg["rolling_horizon_steps"],
            rolling_step_steps=cfg["rolling_step_steps"], return_series=return_series,
        )
        backend = "python"

    res = _format_spot_sim_result(
        raw, series=series, tariff=tariff, bess_kwh=bess_kwh, pcs_kw=pcs_kw, strategy=strategy,
        is_dc_coupled=cfg["is_dc_coupled"], backend=backend, compute_demand_charge_savings=compute_demand_charge_savings,
        ppa_cfd=cfg["ppa_cfd"],
    )
    if not return_series:
        res.pop("spot_dispatch_series", None)
    return res


def sweep_spot_bess_batch_opt(
    *,
    series: dict[str, Any],
    tariff: dict[str, Any],
    bess_params: dict[str, Any],
    jobs: list[tuple[float, float, str, bool]],
    compute_demand_charge_savings,
    stack_cfg: dict[str, Any] | None = None,
    project_life_years: int = 25,
) -> list[dict[str, Any]] | None:
    """Execute a batch of spot DP or multi-constraint candidates in parallel via Rust rayon when active."""
    if not jobs:
        return []
    from pvsyst_auto.workflows._bess_multi import MULTI_CONSTRAINT_STRATEGIES, sweep_multi_constraint_batch
    if any(strat in MULTI_CONSTRAINT_STRATEGIES for _, _, strat, _ in jobs):
        cfg = _extract_spot_dispatch_settings(series=series, tariff=tariff, bess_params=bess_params, stack_cfg=stack_cfg)
        if all(strat in MULTI_CONSTRAINT_STRATEGIES for _, _, strat, _ in jobs):
            return sweep_multi_constraint_batch(
                series=series, tariff=tariff, bess_params=bess_params, jobs=jobs,
                compute_demand_charge_savings=compute_demand_charge_savings, cfg=cfg,
                format_fn=_format_spot_sim_result, resolve_reserve_fn=resolve_ancillary_reserve,
                buf_arg_fn=_buf_arg, stack_cfg=stack_cfg,
            )
        # Mixed batch of spot_dp/spot_rolling + multi_constraint: split cleanly and preserve order
        out: list[dict[str, Any] | None] = [None] * len(jobs)
        mc_idx = [i for i, j in enumerate(jobs) if j[2] in MULTI_CONSTRAINT_STRATEGIES]
        sp_idx = [i for i, j in enumerate(jobs) if j[2] not in MULTI_CONSTRAINT_STRATEGIES]
        mc_res = sweep_multi_constraint_batch(
            series=series, tariff=tariff, bess_params=bess_params, jobs=[jobs[i] for i in mc_idx],
            compute_demand_charge_savings=compute_demand_charge_savings, cfg=cfg,
            format_fn=_format_spot_sim_result, resolve_reserve_fn=resolve_ancillary_reserve,
            buf_arg_fn=_buf_arg, stack_cfg=stack_cfg,
        )
        for i, r in zip(mc_idx, mc_res):
            out[i] = r
        sp_jobs = [jobs[i] for i in sp_idx]
        sp_res = sweep_spot_bess_batch_opt(
            series=series, tariff=tariff, bess_params=bess_params, jobs=sp_jobs,
            compute_demand_charge_savings=compute_demand_charge_savings, stack_cfg=stack_cfg,
            project_life_years=project_life_years,
        )
        if sp_res is None:
            sp_res = [
                simulate_spot_dp_dispatch(
                    series=series, bess_kwh=bk, pcs_kw=pk, strategy=st, tariff=tariff,
                    bess_params=bess_params, compute_demand_charge_savings=compute_demand_charge_savings,
                    stack_cfg=stack_cfg, allow_grid_override=ag,
                )
                for bk, pk, st, ag in sp_jobs
            ]
        for i, r in zip(sp_idx, sp_res):
            out[i] = r
        return out  # type: ignore[return-value]
    check_spot_sweep_budget(
        n_rows=len(series["pv_kw"]), dt_hours=float(series["dt_hours"]), bess_params=bess_params,
        jobs=jobs, stack_cfg=stack_cfg, project_life_years=project_life_years,
    )
    rust_mod = get_rust_core()
    if rust_mod is None or not hasattr(rust_mod, "sweep_spot_bess_batch_rs"):
        return None
    cfg = _extract_spot_dispatch_settings(series=series, tariff=tariff, bess_params=bess_params, stack_cfg=stack_cfg)
    clipped_arr = series.get("clipped_kw") if cfg["is_dc_coupled"] else array("d")
    if clipped_arr is None:
        clipped_arr = array("d")
    rs_jobs: list[tuple[float, float, bool, bool, float, float]] = []
    for b_kwh, p_kw, strat, allow_g in jobs:
        res_kw, res_soc = resolve_ancillary_reserve(
            stack_cfg, pcs_kw=p_kw, bess_kwh=b_kwh, soc_min=float(bess_params["soc_min"]), soc_max=float(bess_params["soc_max"]),
        )
        rs_jobs.append((float(b_kwh), float(p_kw), strat == "spot_rolling", bool(allow_g), res_kw, res_soc))

    raw_list = rust_mod.sweep_spot_bess_batch_rs(
        cfg["dt"], _buf_arg(series["months"]), _buf_arg(series["pv_kw"]), _buf_arg(clipped_arr),
        _buf_arg(series["load_kw"]), _buf_arg(series["imp_rates"]), _buf_arg(series["exp_rates"]),
        _buf_arg(cfg["disp_exp_rates"]), float(bess_params["soc_min"]), float(bess_params["soc_max"]),
        float(bess_params["initial_soc"]), float(bess_params["round_trip_efficiency"]), cfg["is_dc_coupled"],
        cfg["eta_dcdc"], cfg["eta_inv"], cfg["ac_limit_kw"], bool(series["has_load"]), cfg["sc_ratio_no_load"],
        cfg["curtail_neg"], cfg["deg_cost_per_kwh"], cfg["peak_limit_kw"], cfg["demand_penalty_per_kw"],
        cfg["active_demand_months_mask"], cfg["dp_soc_steps"], cfg["rolling_horizon_steps"], cfg["rolling_step_steps"], rs_jobs,
    )
    return [
        _format_spot_sim_result(
            raw, series=series, tariff=tariff, bess_kwh=b_kwh, pcs_kw=p_kw, strategy=strat,
            is_dc_coupled=cfg["is_dc_coupled"], backend="rust_rayon", compute_demand_charge_savings=compute_demand_charge_savings,
            ppa_cfd=cfg["ppa_cfd"],
        )
        for raw, (b_kwh, p_kw, strat, _ag) in zip(raw_list, jobs)
    ]


def validate_spot_optimizer_guards(
    *,
    tar_cfg: dict[str, Any],
    fin_cfg: dict[str, Any],
    bp: dict[str, Any],
    strat_list: list[str],
    verify_top_k: int,
) -> None:
    """Validate tariff, strategy, ancillary reserve, and BESS parameter compatibility for spot optimization."""
    spot_strats = frozenset(("spot_dp", "spot_rolling", "multi_constraint", "spot_demand_coupled"))
    has_spot = any(s in spot_strats for s in strat_list)
    has_legacy = any(s not in spot_strats for s in strat_list)
    if any(s in ("multi_constraint", "spot_demand_coupled") for s in strat_list) and bp.get("coupling") == "analytical_dc_coupled":
        raise ValueError(
            "multi_constraint / spot_demand_coupled strategies currently support coupling='ac_coupled' only"
        )
    stack_cfg_check = fin_cfg.get("revenue_stacking")
    if any(s in ("multi_constraint", "spot_demand_coupled") for s in strat_list) and stack_cfg_check is not None:
        res_pct = float(stack_cfg_check.get("ancillary_soc_reserve_pct") or 0.0) / 100.0
        if res_pct > 0.0 and (float(bp["soc_min"]) + res_pct >= float(bp["soc_max"]) - res_pct - 1e-9):
            raise ValueError(
                f"revenue_stacking.ancillary_soc_reserve_pct ({res_pct * 100.0:.1f}% each side) exceeds usable "
                f"SOC window [{bp['soc_min']}, {bp['soc_max']}]"
            )
    if has_spot and verify_top_k > 0:
        raise ValueError(
            "Stage 2 PVsystCLI native storage verification supports static TOU schedules only; "
            "set verify_top_k=0 for dynamic spot_dp / spot_rolling strategies"
        )
    if tar_cfg["mode"] == "spot" and has_legacy:
        raise ValueError(
            "tariff.mode='spot' requires strategy='spot_dp' or 'spot_rolling' so negative-price export "
            "curtailment and hourly spot dispatch are applied consistently"
        )
    if has_spot and (bp.get("max_daily_cycles") is not None or bp.get("demand_reserve_soc") is not None):
        raise ValueError(
            "Dynamic spot_dp / spot_rolling strategies do not support max_daily_cycles or demand_reserve_soc; "
            "use bess_params.degradation_cost_per_kwh and revenue_stacking.ancillary_soc_reserve_pct instead"
        )
    stack_cfg = fin_cfg.get("revenue_stacking")
    if stack_cfg is not None and has_legacy and (
        float(stack_cfg.get("ancillary_reserve_kw") or 0.0) > 0.0
        or float(stack_cfg.get("ancillary_soc_reserve_pct") or 0.0) > 0.0
    ):
        raise ValueError(
            "revenue_stacking ancillary reserve requires strategy='spot_dp' or 'spot_rolling' so reserved "
            "PCS power and SOC headroom are strictly deducted from arbitrage dispatch"
        )
    ppa_cfg = stack_cfg.get("ppa_cfd") if stack_cfg is not None else None
    if ppa_cfg is not None and ppa_cfg.get("mode") not in (None, "none") and has_legacy:
        raise ValueError(
            "revenue_stacking.ppa_cfd requires strategy='spot_dp' or 'spot_rolling' in optimize_bess_sizing "
            "so hourly export settlement is aligned with dispatch"
        )


def build_bess_candidate_stacking(
    *,
    stack_cfg: dict[str, Any] | None,
    fin_cfg: dict[str, Any],
    tar_cfg: dict[str, Any],
    series: dict[str, Any],
    bp: dict[str, Any],
    sim: dict[str, Any],
    strat: str,
    bess_kwh: float,
    pcs_kw: float,
    capex_bess_kwh: float,
    capex_pcs_kw: float,
    dc_kw: float,
    allow_grid_override: bool | None,
    compute_demand_charge_savings,
) -> dict[str, Any] | None:
    """Build multi-regime candidate stacking schedule (handles independent ancillary & CfD expiry years)."""
    if stack_cfg is None:
        return None
    life = fin_cfg["project_life_years"]
    cfd = sim.get("ppa_cfd_year1") or {}
    ppa_cfg = stack_cfg.get("ppa_cfd")
    has_ppa = ppa_cfg is not None and ppa_cfg.get("mode") not in (None, "none")
    ppa_term = int(ppa_cfg["term_years"]) if has_ppa else 0
    anc_active_y1 = bess_kwh > 0.0 and pcs_kw > 0.0 and (
        float(stack_cfg.get("ancillary_reserve_kw") or 0.0) > 0.0
        or float(stack_cfg.get("ancillary_soc_reserve_pct") or 0.0) > 0.0
    )
    anc_term = int(stack_cfg["ancillary_term_years"]) if anc_active_y1 else 0

    annual_disp_delta: list[float] | None = None
    annual_dem_delta: list[float] | None = None
    annual_cfd_override: dict[int, tuple[float, float, float]] | None = None
    if strat in ("spot_dp", "spot_rolling", "multi_constraint", "spot_demand_coupled") and bess_kwh > 0.0 and (anc_active_y1 or has_ppa):
        y1_regime = (anc_active_y1, has_ppa)
        regime_cache: dict[tuple[bool, bool], dict[str, Any]] = {y1_regime: sim}
        disp_deltas = [0.0] * (life + 1)
        dem_deltas = [0.0] * (life + 1)
        cfd_ov: dict[int, tuple[float, float, float]] = {}
        any_regime_change = False
        for yr in range(1, life + 1):
            reg = (bool(anc_active_y1 and yr <= anc_term), bool(has_ppa and yr <= ppa_term))
            if reg == y1_regime:
                continue
            any_regime_change = True
            if reg not in regime_cache:
                if not reg[0] and not reg[1]:
                    sub_stack = None
                else:
                    sub_stack = dict(stack_cfg)
                    if not reg[0]:
                        sub_stack["ancillary_reserve_kw"] = 0.0
                        sub_stack["ancillary_soc_reserve_pct"] = 0.0
                    if not reg[1]:
                        sub_stack["ppa_cfd"] = None
                regime_cache[reg] = simulate_spot_dp_dispatch(
                    series=series, bess_kwh=bess_kwh, pcs_kw=pcs_kw, strategy=strat,
                    tariff=tar_cfg, bess_params=bp, compute_demand_charge_savings=compute_demand_charge_savings,
                    stack_cfg=sub_stack, allow_grid_override=allow_grid_override,
                )
            sim_r = regime_cache[reg]
            disp_deltas[yr] = float(sim_r["year1_energy_benefit"]) - float(sim["year1_energy_benefit"])
            dem_deltas[yr] = float(sim_r["year1_demand_savings"]) - float(sim["year1_demand_savings"])
            if reg[1] and sim_r.get("ppa_cfd_year1"):
                cr = sim_r["ppa_cfd_year1"]
                cfd_ov[yr] = (
                    float(cr["ppa_cfd_settlement_delta"]),
                    float(cr["covered_merchant_revenue"]),
                    float(cr["covered_strike_revenue"]),
                )
        if any_regime_change:
            annual_disp_delta = disp_deltas
            annual_dem_delta = dem_deltas
            if cfd_ov:
                annual_cfd_override = cfd_ov

    eff_stack_cfg = stack_cfg
    xfmr_cap = float(bp.get("transformer_limit_kw") or 0.0)
    if anc_active_y1 and xfmr_cap > 0.0 and isinstance(sim.get("multi_constraint_audit"), dict):
        audit = sim["multi_constraint_audit"]
        max_sched = max(float(audit.get("max_grid_import_kw") or 0.0), float(audit.get("max_grid_export_kw") or 0.0))
        avail_headroom = max(0.0, xfmr_cap - max_sched)
        orig_anc = float(stack_cfg.get("ancillary_reserve_kw") or 0.0)
        if avail_headroom < orig_anc - 1e-3:
            eff_stack_cfg = dict(stack_cfg)
            eff_stack_cfg["ancillary_reserve_kw"] = round(avail_headroom, 6)

    return build_revenue_stacking_schedule(
        stack_cfg=eff_stack_cfg, life=life, pcs_kw=capex_pcs_kw, bess_kwh=capex_bess_kwh, installed_dc_kw=dc_kw,
        year1_cfd_delta=float(cfd.get("ppa_cfd_settlement_delta") or 0.0),
        year1_covered_merchant_rev=cfd.get("covered_merchant_revenue") if has_ppa else None,
        year1_covered_strike_rev=cfd.get("covered_strike_revenue") if has_ppa else None,
        annual_dispatch_delta_by_year=annual_disp_delta,
        annual_demand_delta_by_year=annual_dem_delta,
        annual_cfd_override_by_year=annual_cfd_override,
        tariff_escalation_pct=fin_cfg["tariff_escalation_pct"],
        deg1_pct=fin_cfg["first_year_degradation_pct"], deg_ann_pct=fin_cfg["annual_degradation_pct"],
    )
