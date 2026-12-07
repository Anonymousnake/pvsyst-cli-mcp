"""Multi-constraint coupled 8760h BESS optimizer (native Rust kernel)."""
from __future__ import annotations

from typing import Any

from pvsyst_auto._accel import require_rust_core

MULTI_CONSTRAINT_STRATEGIES = frozenset(("multi_constraint", "spot_demand_coupled"))


def _attach_multi_meta(res: dict[str, Any], raw: dict[str, Any], xfmr_cap: float) -> dict[str, Any]:
    res["dispatch_mode"] = "multi_constraint_coupled"
    res["multi_constraint_audit"] = {
        "transformer_limit_kw": xfmr_cap if xfmr_cap > 0.0 else None,
        "max_grid_import_kw": round(float(raw.get("max_grid_import_kw", 0.0)), 3),
        "max_grid_export_kw": round(float(raw.get("max_grid_export_kw", 0.0)), 3),
        "transformer_curtailed_kwh": round(float(raw.get("transformer_curtailed_kwh", 0.0)), 2),
        "transformer_violations": int(raw.get("transformer_violations", 0)),
        "bess_induced_transformer_violations": int(raw.get("bess_induced_transformer_violations", 0)),
        "soc_violations": int(raw.get("soc_violations", 0)),
        "optimal_month_peak_caps_kw": [round(float(x), 2) for x in raw.get("optimal_month_peak_caps", [])],
    }
    return res


def simulate_multi_constraint_dispatch(
    *, series: dict[str, Any], bess_kwh: float, pcs_kw: float, strategy: str,
    tariff: dict[str, Any], bess_params: dict[str, Any], compute_demand_charge_savings,
    cfg: dict[str, Any], format_fn, resolve_reserve_fn, buf_arg_fn,
    stack_cfg: dict[str, Any] | None = None, allow_grid_override: bool | None = None,
    return_series: bool = False,
) -> dict[str, Any]:
    """Run coupled multi-constraint BESS optimization for a single candidate via Rust."""
    allow_grid = bool(bess_params["allow_grid_charging"]) if allow_grid_override is None else bool(allow_grid_override)
    res_kw, res_soc = resolve_reserve_fn(
        stack_cfg, pcs_kw=pcs_kw, bess_kwh=bess_kwh,
        soc_min=float(bess_params["soc_min"]), soc_max=float(bess_params["soc_max"]),
    )
    xfmr_cap = float(bess_params.get("transformer_limit_kw") or 0.0)
    dc_cfg = tariff.get("demand_charge") or {}
    dem_rate = float(dc_cfg.get("demand_rate_per_kw_month") or 0.0)
    dem_mode = str(dc_cfg.get("billing_mode") or "demand")
    eff_dem_rate = dem_rate if dem_mode in ("demand", "compare") else 0.0
    cap_cost_lim = (
        float(dc_cfg.get("contract_capacity_kva") or 0.0) * float(dc_cfg.get("capacity_rate_per_kva_month") or 0.0)
        if dem_mode == "compare" else 0.0
    )

    rs = require_rust_core()
    raw = rs.dispatch_multi_constraint_bess_rs(
        cfg["dt"], buf_arg_fn(series["months"]), buf_arg_fn(series["pv_kw"]),
        buf_arg_fn(series["load_kw"]), buf_arg_fn(series["imp_rates"]),
        buf_arg_fn(series["exp_rates"]), buf_arg_fn(cfg["disp_exp_rates"]),
        float(bess_kwh), float(pcs_kw), float(bess_params["soc_min"]), float(bess_params["soc_max"]),
        float(bess_params["initial_soc"]), float(bess_params["round_trip_efficiency"]),
        allow_grid, bool(series["has_load"]), cfg["sc_ratio_no_load"], cfg["curtail_neg"],
        cfg["deg_cost_per_kwh"], eff_dem_rate, cfg["active_demand_months_mask"], xfmr_cap,
        res_kw, res_soc, cfg["dp_soc_steps"], return_series, cap_cost_lim,
    )
    res = format_fn(
        raw, series=series, tariff=tariff, bess_kwh=bess_kwh, pcs_kw=pcs_kw, strategy=strategy,
        is_dc_coupled=False, backend="rust_multi", compute_demand_charge_savings=compute_demand_charge_savings,
        ppa_cfd=cfg["ppa_cfd"],
    )
    if not return_series:
        res.pop("spot_dispatch_series", None)
    return _attach_multi_meta(res, raw, xfmr_cap)


def sweep_multi_constraint_batch(
    *, series: dict[str, Any], tariff: dict[str, Any], bess_params: dict[str, Any],
    jobs: list[tuple[float, float, str, bool]], compute_demand_charge_savings,
    cfg: dict[str, Any], format_fn, resolve_reserve_fn, buf_arg_fn,
    stack_cfg: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Rayon-parallel batch sweep of multi-constraint coupled BESS candidates."""
    xfmr_cap = float(bess_params.get("transformer_limit_kw") or 0.0)
    dc_cfg = tariff.get("demand_charge") or {}
    dem_rate = float(dc_cfg.get("demand_rate_per_kw_month") or 0.0)
    dem_mode = str(dc_cfg.get("billing_mode") or "demand")
    eff_dem_rate = dem_rate if dem_mode in ("demand", "compare") else 0.0
    cap_cost_lim = (
        float(dc_cfg.get("contract_capacity_kva") or 0.0) * float(dc_cfg.get("capacity_rate_per_kva_month") or 0.0)
        if dem_mode == "compare" else 0.0
    )

    rs = require_rust_core()
    rs_jobs = []
    for b_kwh, p_kw, _strat, allow_g in jobs:
        rk, rsoc = resolve_reserve_fn(
            stack_cfg, pcs_kw=p_kw, bess_kwh=b_kwh,
            soc_min=float(bess_params["soc_min"]), soc_max=float(bess_params["soc_max"]),
        )
        rs_jobs.append((float(b_kwh), float(p_kw), bool(allow_g), float(rk), float(rsoc)))
    raw_list = rs.sweep_multi_constraint_bess_batch_rs(
        cfg["dt"], buf_arg_fn(series["months"]), buf_arg_fn(series["pv_kw"]),
        buf_arg_fn(series["load_kw"]), buf_arg_fn(series["imp_rates"]),
        buf_arg_fn(series["exp_rates"]), buf_arg_fn(cfg["disp_exp_rates"]),
        float(bess_params["soc_min"]), float(bess_params["soc_max"]), float(bess_params["initial_soc"]),
        float(bess_params["round_trip_efficiency"]), bool(series["has_load"]), cfg["sc_ratio_no_load"],
        cfg["curtail_neg"], cfg["deg_cost_per_kwh"], eff_dem_rate, cfg["active_demand_months_mask"],
        xfmr_cap, cfg["dp_soc_steps"], rs_jobs, cap_cost_lim,
    )
    out = []
    for (b_kwh, p_kw, strat, _), raw in zip(jobs, raw_list):
        res = format_fn(
            raw, series=series, tariff=tariff, bess_kwh=b_kwh, pcs_kw=p_kw, strategy=strat,
            is_dc_coupled=False, backend="rust_multi",
            compute_demand_charge_savings=compute_demand_charge_savings, ppa_cfd=cfg["ppa_cfd"],
        )
        out.append(_attach_multi_meta(res, raw, xfmr_cap))
    return out
