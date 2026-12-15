"""Two-stage hybrid PV + BESS sizing optimizer (fast pure-Python grid sweep + optional PVsystCLI verification).

Stage 1 loads a baseline hourly or sub-hourly PV CSV once into memory and evaluates up to 200
(bess_kwh x pcs_kw x strategy) candidates against TOU + two-part demand-charge tariffs and 25-year
degraded cashflows (including mid-life battery replacement) in milliseconds, producing full rankings,
a CAPEX-vs-NPV Pareto frontier, and a 2D heatmap ready for ``pvsyst_generate_report``.

Stage 2 (optional, ``verify_top_k`` in 1..5 with ``dry_run=False`` and ``confirm=True``) clones the
baseline variant for the top-K candidates, installs real AC-coupled storage hardware and schedules via
``create_grid_storage_system``, executes ``PVsystCLI``, and compares native energy results with modeled financials.
"""
from __future__ import annotations

from array import array
import math
from pathlib import Path
from typing import Any

from pvsyst_auto.energy.storage import plan_tou_storage_schedule
from pvsyst_auto.engineering.economics import (
    _battery_replacement_event,
    _compute_cashflow_metrics,
    _lookup_rate,
    _resolve_result_csv,
    _resolve_system_capex,
    _validate_financial,
    _validate_tariff,
    evaluate_economics,
)
from pvsyst_auto.native.cli import build_sfi
from pvsyst_auto.project.paths import variant_id
from pvsyst_auto.results import RegularResultCsv
from pvsyst_auto.validation import finite_number as _finite
from pvsyst_auto.workflows._bess_decision import audit_comparison, rank_candidates, reconcile_bess
from pvsyst_auto.workflows._bess_dc import simulate_dc_coupled_dispatch
from pvsyst_auto.workflows._bess_kernels import (
    load_baseline_series as _load_baseline_series_impl,
    sweep_bess_batch_opt,
)
from pvsyst_auto.workflows._bess_spot import (
    build_bess_candidate_stacking,
    check_spot_sweep_budget,
    simulate_spot_dp_dispatch,
    sweep_spot_bess_batch_opt,
    validate_spot_optimizer_guards,
)
from pvsyst_auto.workflows.bess_dispatch import (
    _simulate_candidate_fast,
    build_accounting_breakdown,
    compute_demand_charge_savings,
    compute_pareto_frontier,
    resolve_hourly_csv_load,
    resolve_monthly_tou_windows,
    simulate_tou_peak_shaving,
    validate_bess_params,
    windows_vary_across_year,
)

_VALID_STRATEGIES = ("self_consumption", "tou_arbitrage", "peak_shaving", "tou_peak_shaving", "spot_dp", "spot_rolling", "multi_constraint", "spot_demand_coupled")
_SPOT_STRATEGIES = frozenset(("spot_dp", "spot_rolling", "multi_constraint", "spot_demand_coupled"))
_VALID_RANK_BY = ("npv", "irr", "lcoe", "simple_payback_years", "discounted_payback_years")


def _load_baseline_series(
    csv_path: Path,
    *,
    tariff: dict,
    load_profile: dict | None,
    workspace: Path | None = None,
    load_clipping: bool = False,
) -> dict[str, Any]:
    """Load baseline PV (+ optional E_User load) CSV once into flat array buffers for fast BESS sweeps."""
    return _load_baseline_series_impl(
        csv_path,
        tariff=tariff,
        load_profile=load_profile,
        workspace=workspace,
        resolve_hourly_csv_load=resolve_hourly_csv_load,
        load_clipping=load_clipping,
    )


def _run_stage2_verify(
    *,
    cli,
    store,
    top_candidates: list[dict[str, Any]],
    planned_variants: list[dict[str, Any]],
    verify_config: dict[str, Any],
    tariff: dict,
    financial: dict,
    fin_cfg: dict,
    installed_dc_kw: float,
    pcs_capex_per_kw: float,
    bess_params: dict[str, Any],
    tou_plan: dict[str, Any] | None,
    baseline, series, tar_cfg,
    schedule_varies_by_month: bool = False,
) -> list[dict[str, Any]]:
    """Clone baseline variant for top-K candidates, install real AC storage, simulate via PVsystCLI, and reconcile."""
    from pvsyst_auto.energy.system import create_grid_storage_system

    project = str(verify_config["project"])
    source_variant = str(verify_config["source_variant"])
    bat_file = str(verify_config["battery_file_name"])
    bat_lib = str(verify_config.get("battery_library", "workspace"))
    bat_unit_kwh = _finite(verify_config["battery_unit_kwh"], "verify_config.battery_unit_kwh", minimum=0.01)
    series_count = int(verify_config.get("series_count", 1))
    monthly_temp = list(verify_config.get("monthly_temperature_c") or [20.0] * 12)
    cycle_sow = float(verify_config.get("cycle_sow", 0.8))
    static_sow = float(verify_config.get("static_sow", 0.8))
    load_manifest = verify_config.get("load_manifest_name")
    prefix = str(verify_config.get("variant_prefix") or "VC").strip()

    ws = cli.workspace
    sfi_path = ws / "Models" / f"{prefix}_bess_verify.SFI"
    if not sfi_path.is_file():
        build_sfi(sfi_path, "grid_storage", time_step="hour")

    comparisons: list[dict[str, Any]] = []
    for idx, cand in enumerate(top_candidates, start=1):
        new_var = planned_variants[idx - 1]["new_variant"]
        parallel = max(1, int(round(cand["bess_kwh"] / (bat_unit_kwh * series_count))))
        actual_kwh = round(parallel * series_count * bat_unit_kwh, 2)
        pcs_kw = max(0.1, float(cand["pcs_kw"]))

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

        battery_cfg = {
            "file_name": bat_file,
            "library": bat_lib,
            "series_count": series_count,
            "parallel_count": parallel,
            "monthly_temperature_c": monthly_temp,
            "cycle_sow": cycle_sow,
            "static_sow": static_sow,
        }
        creation = create_grid_storage_system(
            store,
            project=project,
            source_variant=source_variant,
            new_variant=new_var,
            battery=battery_cfg,
            storage=storage_cfg,
            load_manifest_name=None if storage_cfg["strategy"] == "peak_shaving" else load_manifest,
            dry_run=False,
        )
        if creation.get("status") != "created":
            raise ValueError(f"Storage variant {new_var} creation {creation.get('status')}: "
                             + "; ".join(str(issue) for issue in creation.get("issues", [])))

        out_csv = ws / "Results" / f"{new_var}_{int(round(actual_kwh))}kWh_{int(round(pcs_kw))}kW.csv"
        sim_res = cli.run_simulation(project, new_var, sfi=sfi_path, out_csv=out_csv, log_level=3)
        stage2_sc: dict[str, Any] = {
            "label": cand["label"],
            "csv_name": out_csv.name,
            "installed_dc_kw": installed_dc_kw,
            "battery_kwh": actual_kwh,
        }
        if pcs_capex_per_kw > 0:
            capex = _resolve_system_capex(
                fin_cfg,
                dc_kw=installed_dc_kw,
                battery_kwh=actual_kwh,
                pcs_kw=pcs_kw,
                pcs_capex_per_kw=pcs_capex_per_kw,
            )
            stage2_sc["capex_total"] = round(capex, 2)
        exact_econ = evaluate_economics(
            workspace=ws,
            scenarios=[stage2_sc],
            financial=financial,
            tariff=tariff,
            include_cashflow_schedule=False,
        )
        sc_exact = exact_econ["scenarios"][0]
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
        audit_comparison(comp_entry, cand, scenario=sc_exact, csv_path=out_csv, baseline=baseline,
                         series=series, project=project, source_variant=source_variant, store=store,
                         output_series=_load_baseline_series(out_csv, tariff=tar_cfg, load_profile=None, workspace=ws))
        comparisons.append(comp_entry)
    return comparisons


def optimize_bess_sizing(
    *,
    workspace: Path | None = None,
    cli=None,
    store=None,
    baseline_csv: str | Path,
    installed_dc_kw: float,
    bess_kwh_values: list[float],
    pcs_kw_values: list[float],
    tariff: dict,
    financial: dict,
    strategies: list[str] | None = None,
    load_profile: dict | None = None,
    bess_params: dict[str, Any] | None = None,
    pcs_capex_per_kw: float = 0.0,
    rank_by: str = "npv",
    verify_top_k: int = 0,
    verify_config: dict[str, Any] | None = None,
    catalog_bess: dict[str, Any] | None = None,
    dry_run: bool = True,
    confirm: bool = False,
    verbose: bool = False,
) -> dict[str, Any]:
    """Run Stage 1 fast PV+BESS grid optimization and optional Stage 2 PVsystCLI verification."""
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

    catalog_bess_meta: dict[str, Any] | None = None
    discrete_pairs: dict[tuple[float, float], int] | None = None
    rec_unit_specs: dict[str, Any] | None = None
    rec_bess_cid: str | None = None
    rec_bess_coupling: str = "ac_cabinet"
    if catalog_bess is not None:
        from pvsyst_auto.engineering.catalog_bess_selection import select_bess_from_catalog

        cb_cfg = dict(catalog_bess)
        allowed_cb_keys = {
            "target_net_ac_kwh", "target_ac_power_kw", "coupling_type",
            "grid_ac_voltage_v", "hybrid_battery_v_range", "guarantee_eol_capacity",
            "cycles_per_day", "max_units", "manufacturer", "verified_only", "top_k",
        }
        unknown_cb = sorted(set(cb_cfg) - allowed_cb_keys)
        if unknown_cb:
            raise ValueError(f"Unknown catalog_bess parameter(s): {', '.join(unknown_cb)}")
        bess_store = store if store is not None else workspace
        target_kwh = float(cb_cfg.pop("target_net_ac_kwh", max((v for v in bess_grid if v > 0), default=100.0)))
        target_kw = cb_cfg.pop("target_ac_power_kw", None)
        catalog_bess_meta = select_bess_from_catalog(
            bess_store,
            target_net_ac_kwh=target_kwh,
            target_ac_power_kw=float(target_kw) if target_kw is not None else None,
            **cb_cfg,
        )
        if catalog_bess_meta.get("status") == "blocked_no_match":
            return {
                "status": "blocked_no_match",
                "dry_run": dry_run,
                "installed_dc_kw": dc_kw,
                "evaluated_count": 0,
                "catalog_bess_selection": catalog_bess_meta,
                "candidates": [],
                "best": None,
            }
        rec_bess = catalog_bess_meta["recommended"]
        rec_bess_cid = rec_bess["component_id"]
        rec_bess_coupling = str(rec_bess.get("coupling_type") or "ac_cabinet")
        if verify_top_k > 0 and rec_bess_coupling == "dc_hybrid":
            raise ValueError(
                "Stage 2 PVsystCLI native storage verification models AC-coupled storage only; "
                f"catalog selection returned dc_hybrid ({rec_bess_cid}), which cannot be marked verified via AC Stage 2"
            )
        rec_unit_specs = rec_bess["unit_specs"]
        # Pass nameplate rated DC energy to dispatch (which applies DoD & RTE internally without double-counting)
        u_rated_kwh = float(rec_unit_specs["rated_energy_kwh"])
        u_net_kw = float(rec_unit_specs["year1_net_ac_power_kw"])
        rec_units = int(rec_bess["unit_count"])
        max_units_cap = int(catalog_bess.get("max_units", 50))
        # Only test discrete counts >= rec_units (and <= max_units) so constraints & EOL guarantees are never violated
        unit_counts = sorted({u for u in (rec_units, rec_units + 1, rec_units + 2) if 1 <= u <= max_units_cap})
        discrete_pairs = {(round(u * u_rated_kwh, 2), round(u * u_net_kw, 2)): u for u in unit_counts}
        bess_grid = sorted({0.0, *(k[0] for k in discrete_pairs)})
        pcs_grid = sorted({k[1] for k in discrete_pairs})
        dod_frac = max(0.10, min(0.98, float(rec_unit_specs["dod_max_pct"]) / 100.0))
        usable_frac = min(dod_frac, float(rec_unit_specs["usable_dc_kwh"]) / max(1e-6, u_rated_kwh))
        soc_margin = round((1.0 - usable_frac) * 0.5, 4)
        merged_bp = dict(bess_params or {})
        merged_bp.setdefault("soc_min", soc_margin)
        merged_bp.setdefault("soc_max", round(1.0 - soc_margin, 4))
        # Cap dispatch SOC span strictly to catalog usable_dc_kwh / DoD even when MCP defaults were serialized
        if float(merged_bp["soc_max"]) - float(merged_bp["soc_min"]) > usable_frac + 1e-6:
            merged_bp["soc_min"] = round(max(0.0, float(merged_bp["soc_max"]) - usable_frac), 4)
        merged_bp["initial_soc"] = max(float(merged_bp["soc_min"]), min(float(merged_bp["soc_max"]), float(merged_bp.get("initial_soc", 0.20))))
        merged_bp["round_trip_efficiency"] = round(float(rec_unit_specs["round_trip_efficiency_pct"]) / 100.0, 4)
        bess_params = merged_bp

    fin_cfg = _validate_financial(financial)
    tar_cfg = _validate_tariff(tariff)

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

    bp = validate_bess_params(bess_params)
    is_dc_coupled = bp["coupling"] == "analytical_dc_coupled"
    if is_dc_coupled and verify_top_k > 0:
        raise ValueError(
            "Stage 2 PVsystCLI native storage verification supports AC-coupled storage only; "
            "set verify_top_k=0 for coupling='analytical_dc_coupled' post-processing"
        )
    validate_spot_optimizer_guards(tar_cfg=tar_cfg, fin_cfg=fin_cfg, bp=bp, strat_list=strat_list, verify_top_k=verify_top_k)
    tou_windows, tou_plan = resolve_monthly_tou_windows(
        tariff=tariff, tar_cfg=tar_cfg, bess_params=bp, max_pcs=max(pcs_grid),
    )
    sched_varies = windows_vary_across_year(tou_windows)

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

    csv_path = _resolve_result_csv(workspace, baseline_csv)
    series = _load_baseline_series(
        csv_path,
        tariff=tar_cfg,
        load_profile=load_profile,
        workspace=workspace,
        load_clipping=is_dc_coupled,
    )
    charge_hours, discharge_hours = tou_windows[(1, "weekday")]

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

    # Execute Stage-1 grid candidates in parallel via Rust rayon (split between legacy TOU and spot DP).
    stack_cfg = fin_cfg.get("revenue_stacking")
    allow_grid_default = bool(bp["allow_grid_charging"])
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

    batch_sims = None if (is_dc_coupled or not legacy_jobs) else sweep_bess_batch_opt(
        series=series, tariff=tar_cfg, bess_params=bp, windows=tou_windows,
        charge_hours=charge_hours, discharge_hours=discharge_hours,
        jobs=legacy_jobs, compute_demand_charge_savings=compute_demand_charge_savings,
    )
    spot_batch_sims = None
    if spot_jobs:
        check_spot_sweep_budget(
            n_rows=len(series["pv_kw"]), dt_hours=float(series["dt_hours"]), bess_params=bp,
            jobs=spot_jobs, stack_cfg=stack_cfg, project_life_years=fin_cfg["project_life_years"], tariff=tar_cfg,
        )
        spot_batch_sims = sweep_spot_bess_batch_opt(
            series=series, tariff=tar_cfg, bess_params=bp, jobs=spot_jobs,
            compute_demand_charge_savings=compute_demand_charge_savings, stack_cfg=stack_cfg,
            project_life_years=fin_cfg["project_life_years"],
        )

    imp_rates = series.get("imp_rates") or []
    aux_rate = (sum(imp_rates) / len(imp_rates)) if imp_rates else float(tar_cfg.get("import_tariff") or 0.0)

    candidates: list[dict[str, Any]] = []
    for spec_idx, (strat, b_kwh, eff_pcs, lbl, unit_cnt) in enumerate(grid_specs):
        j_kind, j_idx = main_job_refs[spec_idx]
        pv_ref = pv_job_refs[spec_idx]
        is_spot = j_kind == "spot"
        if is_spot:
            sim = spot_batch_sims[j_idx] if spot_batch_sims is not None else simulate_spot_dp_dispatch(
                series=series, bess_kwh=b_kwh, pcs_kw=eff_pcs, strategy=strat,
                tariff=tar_cfg, bess_params=bp, compute_demand_charge_savings=compute_demand_charge_savings,
                stack_cfg=stack_cfg,
            )
        elif is_dc_coupled:
            sim = simulate_dc_coupled_dispatch(
                series=series, bess_kwh=b_kwh, pcs_kw=eff_pcs, strategy=strat,
                tariff=tar_cfg, bess_params=bp, windows=tou_windows,
                compute_demand_charge_savings=compute_demand_charge_savings,
            )
        elif batch_sims is not None:
            sim = batch_sims[j_idx]
        elif strat == "tou_peak_shaving":
            sim = simulate_tou_peak_shaving(
                series=series, bess_kwh=b_kwh, pcs_kw=eff_pcs,
                tariff=tar_cfg, bess_params=bp, windows=tou_windows,
            )
        else:
            sim = _simulate_candidate_fast(
                series=series, bess_kwh=b_kwh, pcs_kw=eff_pcs, strategy=strat,
                tariff=tar_cfg, bess_params=bp, charge_hours=charge_hours, discharge_hours=discharge_hours,
            )

        # Compute total CAPEX & OPEX & battery replacement (use nameplate rated kWh/kW for discrete catalog cabinets)
        capex_bess_kwh = (unit_cnt * float(rec_unit_specs["rated_energy_kwh"])) if (unit_cnt > 0 and rec_unit_specs) else b_kwh
        capex_pcs_kw = (unit_cnt * float(rec_unit_specs["rated_power_kw"])) if (unit_cnt > 0 and rec_unit_specs) else eff_pcs
        capex = _resolve_system_capex(
            fin_cfg,
            dc_kw=dc_kw,
            battery_kwh=capex_bess_kwh,
            pcs_kw=capex_pcs_kw,
            pcs_capex_per_kw=pcs_capex_kw,
        )
        aux_annual_kwh = (unit_cnt * float(rec_unit_specs["aux_power_kw"]) * 8760.0 * 0.35) if (unit_cnt > 0 and rec_unit_specs) else 0.0
        aux_annual_cost = aux_annual_kwh * max(0.0, aux_rate)
        opex = capex * (fin_cfg["opex_pct_capex"] / 100.0) + dc_kw * fin_cfg["opex_per_kw_year"] + aux_annual_cost

        reps = list(fin_cfg["replacement_events"])
        bat_rep_ev = _battery_replacement_event(
            fin_cfg,
            battery_kwh=capex_bess_kwh,
            is_pv_only=(b_kwh <= 0.0),
            label="battery_replacement",
        )
        if bat_rep_ev is not None:
            reps.append(bat_rep_ev)

        stack_plan = build_bess_candidate_stacking(
            stack_cfg=stack_cfg, fin_cfg=fin_cfg, tar_cfg=tar_cfg, series=series, bp=bp, sim=sim,
            strat=strat, bess_kwh=b_kwh, pcs_kw=eff_pcs, capex_bess_kwh=capex_bess_kwh, capex_pcs_kw=capex_pcs_kw,
            dc_kw=dc_kw, allow_grid_override=None, compute_demand_charge_savings=compute_demand_charge_savings,
        )
        extra_revs = stack_plan["extra_total_by_year"] if stack_plan is not None else None
        fin_m = _compute_cashflow_metrics(
            year1_energy_kwh=sim["year1_energy_kwh"],
            year1_gross_benefit=sim["year1_gross_benefit"],
            year1_demand_savings=sim["year1_demand_savings"],
            capex_total=capex,
            base_annual_opex=opex,
            replacement_events=reps,
            financial=fin_cfg,
            dc_kw=dc_kw,
            extra_annual_revenues=extra_revs,
        )
        cand_row: dict[str, Any] = {
            "label": lbl,
            "strategy": "pv_only" if b_kwh == 0.0 else strat,
            "bess_kwh": b_kwh,
            "pcs_kw": eff_pcs,
            "capex_total": fin_m["capex_total"],
            "year1_gross_benefit": fin_m["year1_gross_benefit"],
            "year1_demand_savings": fin_m["year1_demand_savings"],
            "npv": fin_m["npv"],
            "irr_pct": fin_m["irr_pct"],
            "lcoe": fin_m["lcoe"],
            "simple_payback_years": fin_m["simple_payback_years"],
            "discounted_payback_years": fin_m["discounted_payback_years"],
            "self_consumption_pct": sim["self_consumption_pct"],
            "battery_charge_kwh": sim["battery_charge_kwh"],
            "battery_discharge_kwh": sim["battery_discharge_kwh"],
            "equivalent_full_cycles": sim["equivalent_full_cycles"],
            "avg_monthly_peak_reduction_kw": sim["avg_monthly_peak_reduction_kw"],
            **({"grid_to_bat_kwh": sim["grid_to_bat_kwh"]} if "grid_to_bat_kwh" in sim else {}),
            **({
                "backend": sim["backend"],
                "coupling": sim["coupling"],
                "clipping_recovered_kwh": sim["clipping_recovered_kwh"],
                "baseline_clipped_kwh": sim["baseline_clipped_kwh"],
                "clipping_recovery_pct": sim["clipping_recovery_pct"],
            } if is_dc_coupled else {}),
            **({
                "backend": sim["backend"],
                "dispatch_mode": sim["dispatch_mode"],
                "cycling_shadow_cost": sim["cycling_shadow_cost"],
                "negative_price_curtailed_kwh": sim["negative_price_curtailed_kwh"],
                "negative_price_avoided_loss": sim["negative_price_avoided_loss"],
                "initial_soc_kwh": sim["initial_soc_kwh"],
                "terminal_soc_kwh": sim["terminal_soc_kwh"],
                **({"ppa_cfd_year1": sim["ppa_cfd_year1"]} if sim.get("ppa_cfd_year1") else {}),
                **({"multi_constraint_audit": sim["multi_constraint_audit"]} if sim.get("multi_constraint_audit") else {}),
            } if is_spot else {}),
            **({
                "revenue_stacking": {
                    k: stack_plan[k]
                    for k in ("year1_capacity_revenue", "year1_ancillary_revenue", "year1_ppa_cfd_delta", "year1_stacked_total", "lifetime_stacked_total", "ancillary_reserved_kw")
                }
            } if stack_plan is not None else {}),
        }
        if b_kwh > 0.0 and (
            strat == "tou_peak_shaving"
            or is_spot
            or sim.get("grid_to_bat_kwh", 0.0) > 1e-3
            or (unit_cnt > 0 and rec_unit_specs is not None)
        ):
            if not allow_grid_default:
                sim_pv, fin_pv = sim, fin_m
            else:
                if is_spot:
                    sim_pv = (
                        spot_batch_sims[pv_ref[1]]
                        if (spot_batch_sims is not None and pv_ref is not None)
                        else simulate_spot_dp_dispatch(
                            series=series, bess_kwh=b_kwh, pcs_kw=eff_pcs, strategy=strat,
                            tariff=tar_cfg, bess_params=bp, compute_demand_charge_savings=compute_demand_charge_savings,
                            stack_cfg=stack_cfg, allow_grid_override=False,
                        )
                    )
                elif is_dc_coupled:
                    sim_pv = simulate_dc_coupled_dispatch(
                        series=series, bess_kwh=b_kwh, pcs_kw=eff_pcs, strategy=strat,
                        tariff=tar_cfg, bess_params=bp, windows=tou_windows,
                        compute_demand_charge_savings=compute_demand_charge_savings, allow_grid_override=False,
                    )
                elif batch_sims is not None and pv_ref is not None:
                    sim_pv = batch_sims[pv_ref[1]]
                else:
                    sim_pv = (
                        simulate_tou_peak_shaving(
                            series=series, bess_kwh=b_kwh, pcs_kw=eff_pcs,
                            tariff=tar_cfg, bess_params=bp, windows=tou_windows, allow_grid_override=False,
                        )
                        if strat == "tou_peak_shaving"
                        else _simulate_candidate_fast(
                            series=series, bess_kwh=b_kwh, pcs_kw=eff_pcs, strategy=strat,
                            tariff=tar_cfg, bess_params=bp, charge_hours=charge_hours, discharge_hours=discharge_hours,
                            allow_grid_override=False,
                        )
                    )
                pv_stack = build_bess_candidate_stacking(
                    stack_cfg=stack_cfg, fin_cfg=fin_cfg, tar_cfg=tar_cfg, series=series, bp=bp, sim=sim_pv,
                    strat=strat, bess_kwh=b_kwh, pcs_kw=eff_pcs, capex_bess_kwh=capex_bess_kwh, capex_pcs_kw=capex_pcs_kw,
                    dc_kw=dc_kw, allow_grid_override=False, compute_demand_charge_savings=compute_demand_charge_savings,
                )
                fin_pv = _compute_cashflow_metrics(
                    year1_energy_kwh=sim_pv["year1_energy_kwh"],
                    year1_gross_benefit=sim_pv["year1_gross_benefit"],
                    year1_demand_savings=sim_pv["year1_demand_savings"],
                    capex_total=capex, base_annual_opex=opex, replacement_events=reps, financial=fin_cfg, dc_kw=dc_kw,
                    extra_annual_revenues=(pv_stack["extra_total_by_year"] if pv_stack is not None else None),
                )
            cand_row["accounting_breakdown"] = build_accounting_breakdown(sim, fin_m, sim_pv, fin_pv)
            if unit_cnt > 0 and rec_unit_specs is not None:
                from pvsyst_auto.engineering.catalog_bess_selection import build_dual_bess_accounting
                cand_row["accounting_breakdown"] = build_dual_bess_accounting(
                    pvsyst_native_pv_only=cand_row["accounting_breakdown"]["pvsyst_native_pv_only"],
                    extended_grid_charge_delta=cand_row["accounting_breakdown"]["extended_grid_charge_delta"],
                    pcs_efficiency_pct=float(rec_unit_specs["pcs_efficiency_pct"]),
                    aux_annual_kwh=aux_annual_kwh,
                    aux_tariff_rate=aux_rate,
                    coupling_type=rec_bess_coupling,
                )
        if unit_cnt > 0 and rec_unit_specs is not None:
            cand_row["catalog_component_id"] = rec_bess_cid
            cand_row["coupling_type"] = rec_bess_coupling
            cand_row["discrete_units"] = unit_cnt
            cand_row["rated_bess_kwh"] = round(capex_bess_kwh, 2)
            cand_row["year1_net_ac_deliverable_kwh"] = round(unit_cnt * float(rec_unit_specs["year1_net_ac_deliverable_kwh"]), 2)
            cand_row["year10_net_ac_deliverable_kwh"] = round(unit_cnt * float(rec_unit_specs["year10_net_ac_deliverable_kwh"]), 2)
            cand_row["eol_net_ac_deliverable_kwh"] = round(unit_cnt * float(rec_unit_specs["eol_net_ac_deliverable_kwh"]), 2)
            cand_row["aux_annual_kwh"] = round(aux_annual_kwh, 1)
        candidates.append(cand_row)

    metric_key = "irr_pct" if rank_by == "irr" else rank_by
    ranked = rank_candidates(candidates, metric_key)
    for r_i, item in enumerate(ranked, start=1):
        item["rank"] = r_i

    best = ranked[0]
    pareto = compute_pareto_frontier(ranked)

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

    # Stage 2: optional PVsystCLI verification
    stage2_status = "skipped"
    stage2_plan: list[dict[str, Any]] = []
    verified_comparisons: list[dict[str, Any]] = []
    top_nonzero = [c for c in ranked if c["bess_kwh"] > 0][:verify_top_k]

    if verify_top_k > 0:
        if not verify_config or not isinstance(verify_config, dict):
            raise ValueError("verify_config is required when verify_top_k > 0")
        for req_k in ("project", "source_variant", "battery_file_name", "battery_unit_kwh"):
            if not verify_config.get(req_k):
                raise ValueError(f"verify_config.{req_k} is required when verify_top_k > 0")
        prefix = verify_config.get("variant_prefix")
        reserved: list[str] = []
        existing_vars: set[str] = set()
        proj_path: Path | None = None
        if store is not None:
            try:
                cand_path = store._path(verify_config["project"])
                if isinstance(cand_path, Path):
                    proj_path = cand_path
            except (TypeError, AttributeError, ValueError, OSError):
                proj_path = None
        if proj_path is None:
            proj_path = Path(workspace) / "Projects" / str(verify_config["project"])
        if proj_path.parent.is_dir():
            stem = proj_path.stem.casefold()
            existing_vars = {
                p.suffix[1:].upper()
                for p in proj_path.parent.iterdir()
                if p.stem.casefold() == stem and len(p.suffix) >= 2
            }
        for idx, c in enumerate(top_nonzero, start=1):
            if prefix is None:
                if store is None:
                    raise ValueError("store is required to allocate Stage 2 variant identifiers")
                from pvsyst_auto.scene.native_records import _next_variant_id, _VARIANT_IDS
                new_variant = _next_variant_id(store, verify_config["project"],
                                               reserved=reserved, candidates=_VARIANT_IDS[1:36])
                reserved.append(new_variant)
            else:
                cand = f"{prefix.strip()}{idx}"
                if len(cand) != 3:
                    raise ValueError("Stage 2 variant identifiers must be three characters, e.g. VC1")
                new_variant = variant_id(cand)
                if new_variant in existing_vars or new_variant in reserved:
                    raise FileExistsError(
                        f"Stage 2 variant {new_variant} already exists for {verify_config['project']}"
                    )
                reserved.append(new_variant)
            stage2_plan.append({
                "rank": idx,
                "label": c["label"],
                "new_variant": new_variant,
                "bess_kwh": c["bess_kwh"],
                "pcs_kw": c["pcs_kw"],
                "strategy": c["strategy"],
            })
        if dry_run:
            stage2_status = "ready_for_cli_verification"
        else:
            if not confirm:
                raise ValueError("confirm=True is required when dry_run=False and verify_top_k > 0")
            if cli is None or store is None:
                raise ValueError("cli and store are required for Stage 2 PVsystCLI verification")
            verified_comparisons = _run_stage2_verify(
                cli=cli, store=store, top_candidates=top_nonzero,
                baseline=csv_path, series=series, tar_cfg=tar_cfg,
                planned_variants=stage2_plan,
                verify_config=verify_config,
                tariff=tariff,
                financial=financial,
                fin_cfg=fin_cfg,
                installed_dc_kw=dc_kw,
                pcs_capex_per_kw=pcs_capex_kw,
                bess_params=bp,
                tou_plan=tou_plan,
                schedule_varies_by_month=sched_varies,
            )
            stage2_status = "completed"

    stage2_hw_mode = None
    if catalog_bess_meta is not None and verify_top_k > 0 and isinstance(verify_config, dict):
        rec_btr = str((catalog_bess_meta.get("recommended") or {}).get("native_filename") or "")
        cfg_btr = str(verify_config.get("battery_file_name") or "")
        stage2_hw_mode = "catalog_hardware_matched" if (rec_btr and cfg_btr.casefold() == rec_btr.casefold()) else "proxy_battery_hardware"

    out_payload: dict[str, Any] = {
        "status": "ready" if dry_run and verify_top_k > 0 else "completed",
        "dry_run": dry_run,
        "baseline_csv": csv_path.name,
        "installed_dc_kw": dc_kw,
        "currency": fin_cfg["currency"],
        "rank_by": rank_by,
        "evaluated_count": len(ranked),
        "best": best,
        "pareto_frontier": pareto,
        "heatmap": heatmap,
        "tou_schedule_plan": tou_plan,
        "candidates": ranked,
        "stage2_verification": {
            "status": stage2_status,
            "verify_top_k": verify_top_k,
            **({"verification_mode": stage2_hw_mode} if stage2_hw_mode else {}),
            "planned_variants": stage2_plan,
            "verified_comparisons": verified_comparisons,
        },
    }
    reconcile_bess(out_payload, workspace=workspace, baseline=csv_path, tariff=tariff, financial=financial)
    if catalog_bess_meta is not None:
        out_payload["catalog_bess_selection"] = catalog_bess_meta
    if series.get("spot_price_summary") is not None:
        out_payload["spot_price_summary"] = series["spot_price_summary"]
    if best.get("strategy") in _SPOT_STRATEGIES and best["bess_kwh"] > 0.0:
        best_trace = simulate_spot_dp_dispatch(
            series=series, bess_kwh=best["bess_kwh"], pcs_kw=best["pcs_kw"], strategy=best["strategy"],
            tariff=tar_cfg, bess_params=bp, compute_demand_charge_savings=compute_demand_charge_savings,
            stack_cfg=stack_cfg, return_series=True,
        )
        sd = best_trace.get("spot_dispatch_series")
        if sd:
            out_payload["spot_dispatch_telemetry"] = {
                "label": best["label"], "strategy": best["strategy"], "dt_hours": series["dt_hours"],
                "imp_rates": [round(v, 5) for v in series["imp_rates"]],
                "exp_rates": [round(v, 5) for v in series["exp_rates"]],
                "bess_power_kw": [round(v, 3) for v in sd["bess_power_kw"]],
                "soc_pct": [round(v, 2) for v in sd["soc_pct"]],
                "curtailed_kw": [round(v, 3) for v in sd["curtailed_kw"]],
            }
    from pvsyst_auto._response_compact import compact_bess_response
    return compact_bess_response(out_payload, verbose=verbose)
