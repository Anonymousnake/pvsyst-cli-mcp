"""Pure candidate construction, dispatch configuration, and comparison helpers."""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto.validation import finite_number as _finite

_VALID_STRATEGIES = ("self_consumption", "tou_arbitrage", "peak_shaving", "tou_peak_shaving", "spot_dp", "spot_rolling", "multi_constraint", "spot_demand_coupled")
_SPOT_STRATEGIES = frozenset(("spot_dp", "spot_rolling", "multi_constraint", "spot_demand_coupled"))
_VALID_RANK_BY = ("npv", "irr", "lcoe", "simple_payback_years", "discounted_payback_years")


def _native_storage_config(cand, tou_plan, pcs_kw, bess_params, installed_dc_kw, load_manifest):
    # Map optimizer strategy -> PVsyst native storage strategy
    strat = cand["strategy"]
    native_grid_unsupported = strat == "tou_peak_shaving" or float(cand.get("grid_to_bat_kwh") or 0.0) > 1e-3
    has_48_sched = bool(
        tou_plan
        and (
            tou_plan.get("planned_cycles_count", 0) > 0
            or any(v > 0.0 for v in (tou_plan.get("charging_schedule_48") or ()))
            or any(v > 0.0 for v in (tou_plan.get("discharging_schedule_48") or ()))
        )
    )
    if strat in ("tou_arbitrage", "tou_peak_shaving") and has_48_sched:
        storage_cfg = {
            "coupling": "ac_coupled",
            "strategy": "power_shift",
            "charging_strategy": "pv_prod_fraction" if native_grid_unsupported else "spec_charg_power",
            "discharging_strategy": "specified_hours",
            "discharging_schedule_48": [min(v, pcs_kw) for v in tou_plan["discharging_schedule_48"]],
            **({"charging_pv_fraction": 1.0} if native_grid_unsupported else {"charging_schedule_48": [min(v, pcs_kw) for v in tou_plan["charging_schedule_48"]]}),
        }
    elif strat == "peak_shaving" or (strat in ("tou_arbitrage", "tou_peak_shaving") and not has_48_sched and not load_manifest):
        raw_pk_lim = bess_params.get("peak_shaving_limit_kw")
        storage_cfg = {
            "coupling": "ac_coupled",
            "strategy": "peak_shaving",
            "charging_strategy": "pv_to_grid_min",
            "discharging_strategy": "after_sunset",
            "grid_limit_kw": float(raw_pk_lim) if (raw_pk_lim is not None and float(raw_pk_lim) > 0.0) else max(1.0, installed_dc_kw * 0.5),
        }
    else:
        storage_cfg = {
            "coupling": "ac_coupled",
            "strategy": "self_consumption",
        }

    eta_one_pct = round(math.sqrt(bess_params["round_trip_efficiency"]) * 100.0, 2)
    storage_cfg.update({
        "soc_min": bess_params["soc_min"],
        "soc_max": bess_params["soc_max"],
        "initial_soc": bess_params["initial_soc"],
        "reserve_soc": (
            bess_params["demand_reserve_soc"]
            if bess_params.get("demand_reserve_soc") is not None
            else bess_params["soc_min"]
        ),
        "max_charge_ac_kw": pcs_kw,
        "max_discharge_ac_kw": pcs_kw,
        "charger_max_efficiency_pct": min(99.5, eta_one_pct + 1.0),
        "charger_euro_efficiency_pct": eta_one_pct,
        "battery_inverter_max_efficiency_pct": min(99.5, eta_one_pct + 1.0),
        "battery_inverter_euro_efficiency_pct": eta_one_pct,
    })
    return storage_cfg, strat, native_grid_unsupported, has_48_sched


def _verified_metrics(
    idx, cand, new_var, out_csv, actual_kwh, parallel, pcs_kw, sim_res, sc_exact,
    native_grid_unsupported,
):
    ef = sc_exact["financials"]
    fast_ref = ((cand.get("accounting_breakdown") or {}).get("pvsyst_native_pv_only") if native_grid_unsupported else None) or cand
    comp_entry: dict[str, Any] = {
        "rank": idx,
        "label": cand["label"],
        "variant": new_var,
        "csv_name": out_csv.name,
        "actual_battery_kwh": actual_kwh,
        "parallel_count": parallel,
        "pcs_kw": pcs_kw,
        "capex_total": ef["capex_total"],
        "warnings": sim_res.get("warnings") or [],
        "fast_model": {
            "npv": fast_ref["npv"],
            "irr_pct": fast_ref["irr_pct"],
            "year1_gross_benefit": fast_ref["year1_gross_benefit"],
        },
        "pvsyst_exact": {
            "npv": ef["npv"],
            "irr_pct": ef["irr_pct"],
            "lcoe": ef["lcoe"],
            "simple_payback_years": ef["simple_payback_years"],
            "discounted_payback_years": ef.get("discounted_payback_years"),
            "year1_gross_benefit": ef["year1_gross_benefit"],
            "year1_energy_kwh": sc_exact["year1_energy_kwh"],
        },
        "deltas": {
            "npv_diff": (
                round(ef["npv"] - fast_ref["npv"], 2)
                if (ef["npv"] is not None and fast_ref["npv"] is not None) else None
            ),
            "irr_diff_pct": (
                round(ef["irr_pct"] - fast_ref["irr_pct"], 3)
                if (ef["irr_pct"] is not None and fast_ref["irr_pct"] is not None) else None
            ),
        },
    }
    return comp_entry


def _annotate_equivalence(
    comp_entry, strat, has_48_sched, native_grid_unsupported, bess_params, storage_cfg,
    schedule_varies_by_month, cand,
):
    cleared_tou_fallback = strat in ("tou_arbitrage", "tou_peak_shaving") and not has_48_sched
    dispatch_rules_non_equiv = (
        native_grid_unsupported
        or strat == "peak_shaving"
        or bess_params.get("max_daily_cycles") is not None
    )
    sched_non_equiv = (
        cleared_tou_fallback
        or ((storage_cfg.get("strategy") == "power_shift") and schedule_varies_by_month)
        or dispatch_rules_non_equiv
    )
    comp_entry["annual_schedule_equivalence_verified"] = not sched_non_equiv
    if native_grid_unsupported or sched_non_equiv:
        if native_grid_unsupported:
            comp_entry["pvsyst_native_grid_charge_unsupported"] = True
        comp_entry["reconciliation_scope"] = (
            "pvsyst_native_pv_only_baseline" if native_grid_unsupported else "representative_daily_schedule_only"
        )
        if sched_non_equiv:
            if cleared_tou_fallback:
                msg = f"Stage 1 cleared charge/discharge windows so PVsyst ran native {storage_cfg['strategy']} fallback rather than Stage 1 TOU/peak-shaving schedule."
            elif strat == "peak_shaving":
                msg = "Stage 2 omits load_manifest_name and maps legacy peak_shaving to PVsyst native after_sunset PV-export peak_shaving with positive grid_limit_kw rather than Stage 1 load-side peak shaving."
            elif schedule_varies_by_month and storage_cfg.get("strategy") == "power_shift":
                msg = "PVsyst native PowerShift uses a single fixed 48-slot daily schedule year-round and cannot reproduce monthly/day-type schedule overrides or dynamic peak-shaving/cycle-cap dispatch."
            else:
                msg = f"PVsyst native {storage_cfg['strategy']} only supports PV-charged storage / fixed schedules and cannot reproduce Stage 1 grid-charging, dynamic peak-shaving, reserve-SOC, or max_daily_cycles rules."
            comp_entry["warnings"] = [*comp_entry["warnings"], msg]
        if (acct := cand.get("accounting_breakdown")) and acct.get("extended_grid_charge_delta"):
            comp_entry["extended_grid_charge_delta"] = acct["extended_grid_charge_delta"]


def _validate_sweep_inputs(
    installed_dc_kw, pcs_capex_per_kw, rank_by, verify_top_k, dry_run, confirm, verbose,
    bess_kwh_values, pcs_kw_values,
):
    dc_kw = _finite(installed_dc_kw, "installed_dc_kw", minimum=0.01)
    pcs_capex_kw = _finite(pcs_capex_per_kw, "pcs_capex_per_kw", minimum=0.0)
    if rank_by not in _VALID_RANK_BY:
        raise ValueError(f"rank_by must be one of {_VALID_RANK_BY}")
    if type(verify_top_k) is not int or not 0 <= verify_top_k <= 5:
        raise ValueError("verify_top_k must be an integer in 0..5")
    if type(dry_run) is not bool or type(confirm) is not bool or type(verbose) is not bool:
        raise ValueError("dry_run, confirm, and verbose must be strict booleans")

    if not isinstance(bess_kwh_values, list) or not 1 <= len(bess_kwh_values) <= 20:
        raise ValueError("bess_kwh_values must contain 1..20 numbers")
    if not isinstance(pcs_kw_values, list) or not 1 <= len(pcs_kw_values) <= 15:
        raise ValueError("pcs_kw_values must contain 1..15 numbers")
    bess_grid = sorted({_finite(v, "bess_kwh_values[]", minimum=0.0) for v in bess_kwh_values})
    pcs_grid = sorted({_finite(v, "pcs_kw_values[]", minimum=0.01) for v in pcs_kw_values})
    return dc_kw, pcs_capex_kw, bess_grid, pcs_grid


def _resolve_strategies(strategies, tar_cfg, bess_grid, pcs_grid):
    if strategies is None:
        if tar_cfg["mode"] == "spot":
            strat_list = ["spot_dp", "spot_rolling"]
        elif tar_cfg["mode"] == "tou":
            strat_list = ["tou_arbitrage"]
        else:
            strat_list = ["self_consumption"]
    else:
        if not isinstance(strategies, list) or not strategies:
            raise ValueError("strategies must be a non-empty list")
        strat_list = []
        for s in strategies:
            if s not in _VALID_STRATEGIES:
                raise ValueError(f"strategies entries must be in {_VALID_STRATEGIES}")
            if s not in strat_list:
                strat_list.append(s)

    total_combos = len(bess_grid) * len(pcs_grid) * len(strat_list)
    if total_combos > 200:
        raise ValueError(f"Grid size {total_combos} exceeds maximum 200 combinations")
    return strat_list


def _check_legacy_windows(strat_list, bp, sched_varies, tar_cfg):
    uses_legacy_annual_tou = "tou_arbitrage" in strat_list or (
        "peak_shaving" in strat_list and bp["allow_grid_charging"]
    )
    all_months = frozenset(range(1, 13))
    if uses_legacy_annual_tou and (
        sched_varies
        or bp.get("monthly_charge_hours") is not None
        or bp.get("monthly_discharge_hours") is not None
        or (
            tar_cfg["mode"] == "tou"
            and any(
                period["months"] not in (None, all_months) or period["day_type"] != "all"
                for period in tar_cfg["tou_schedule"]
            )
        )
    ):
        raise ValueError(
            "Legacy BESS strategies (tou_arbitrage / peak_shaving with grid charging) do not support "
            "month- or day-specific TOU windows or monthly hour overrides; use strategy='tou_peak_shaving'"
        )


def _candidate_grid(strat_list, bess_grid, pcs_grid, discrete_pairs):
    grid_specs: list[tuple[str, float, float, str, int]] = []
    seen_zero = False
    for strat in strat_list:
        for b_kwh in bess_grid:
            for p_kw in pcs_grid:
                if b_kwh == 0.0:
                    if seen_zero:
                        continue
                    seen_zero = True
                    eff_pcs = 0.0
                    lbl = "PV_Only_0kWh"
                    unit_cnt = 0
                else:
                    if discrete_pairs is not None and (b_kwh, p_kw) not in discrete_pairs:
                        continue
                    unit_cnt = discrete_pairs[(b_kwh, p_kw)] if discrete_pairs is not None else 0
                    eff_pcs = p_kw
                    lbl = (
                        f"{strat}_{unit_cnt}x_{int(round(b_kwh))}kWhNet_{int(round(eff_pcs))}kW"
                        if unit_cnt > 0 else f"{strat}_{int(round(b_kwh))}kWh_{int(round(eff_pcs))}kW"
                    )
                grid_specs.append((strat, b_kwh, eff_pcs, lbl, unit_cnt))
    return grid_specs


def _dispatch_jobs(grid_specs, allow_grid_default):
    legacy_jobs: list[tuple[float, float, str, bool]] = []
    spot_jobs: list[tuple[float, float, str, bool]] = []
    main_job_refs: list[tuple[str, int]] = []
    pv_job_refs: list[tuple[str, int] | None] = []
    for strat, b_kwh, eff_pcs, _lbl, unit_cnt in grid_specs:
        is_spot = strat in _SPOT_STRATEGIES
        if is_spot:
            main_job_refs.append(("spot", len(spot_jobs)))
            spot_jobs.append((b_kwh, eff_pcs, strat, allow_grid_default))
        else:
            main_job_refs.append(("legacy", len(legacy_jobs)))
            legacy_jobs.append((b_kwh, eff_pcs, strat, allow_grid_default))
        # Self-consumption never charges from the grid. Both views share one dispatch.
        if strat == "self_consumption" and b_kwh > 0.0 and allow_grid_default:
            pv_job_refs.append(main_job_refs[-1])
            continue
        need_pv_baseline = b_kwh > 0.0 and allow_grid_default
        if need_pv_baseline:
            if is_spot:
                pv_job_refs.append(("spot", len(spot_jobs)))
                spot_jobs.append((b_kwh, eff_pcs, strat, False))
            else:
                pv_job_refs.append(("legacy", len(legacy_jobs)))
                legacy_jobs.append((b_kwh, eff_pcs, strat, False))
        else:
            pv_job_refs.append(None)
    return legacy_jobs, spot_jobs, main_job_refs, pv_job_refs


def _candidate_heatmap(best, strat_list, bess_grid, pcs_grid, ranked, metric_key, rank_by):
    # Build 2D heatmap for the winning non-zero strategy (or first requested strategy)
    hm_strategy = best["strategy"] if best["strategy"] in _VALID_STRATEGIES else strat_list[0]
    nonzero_bess = [b for b in bess_grid if b > 0]
    lookup = {(c["strategy"], c["bess_kwh"], c["pcs_kw"]): c.get(metric_key) for c in ranked}
    z_matrix: list[list[float | None]] = []
    for p_kw in pcs_grid:
        row_z: list[float | None] = []
        for b_kwh in nonzero_bess:
            val = lookup.get((hm_strategy, b_kwh, p_kw))
            row_z.append(val)
        z_matrix.append(row_z)

    heatmap = {
        "metric": rank_by,
        "strategy": hm_strategy,
        "bess_kwh": nonzero_bess,
        "pcs_kw": pcs_grid,
        "z": z_matrix,
    }
    return heatmap
