"""Phased monthly-calendar BESS sizing evaluator (FiT -> TOU/self-consumption + demand charge)."""
from __future__ import annotations

from array import array
import math
from pathlib import Path
from typing import Any

from pvsyst_auto.engineering._bess_augmentation import build_bess_augmentation_plan
from pvsyst_auto.engineering._economics_helpers import resolve_irr, resolve_year_opex
from pvsyst_auto.engineering._economics_monthly import _month, prepare_calendar
from pvsyst_auto.engineering._economics_monthly_bankable import settle_bankable_monthly
from pvsyst_auto.engineering._economics_monthly_risk import _validate_financial, _validate_tariff
from pvsyst_auto.engineering._economics_monthly_tou import _check_stamp, _load_file, _load_rows
from pvsyst_auto.engineering.economics import (
    _battery_replacement_event,
    _resolve_result_csv,
    _resolve_system_capex,
    _settle_csv_year1,
)
from pvsyst_auto.results import RegularResultCsv
from pvsyst_auto.workflows._bess_calendar_settlement import dispatch_months, settle_pv, storage_blocker
from pvsyst_auto.workflows._bess_decision import rank_candidates, reconcile_bess
from pvsyst_auto.workflows._bess_kernels import sweep_bess_batch_opt
from pvsyst_auto.workflows._bess_opt_helpers import (
    _candidate_grid,
    _candidate_heatmap,
    _dispatch_jobs,
    _validate_sweep_inputs,
)
from pvsyst_auto.workflows.bess_dispatch import (
    build_accounting_breakdown,
    compute_demand_charge_savings,
    compute_pareto_frontier,
    resolve_monthly_tou_windows,
    validate_bess_params,
)


def _payback(flows: list[float]) -> float | None:
    if not flows:
        return None
    bal = flows[0]
    if bal >= 0.0:
        return 0.0
    for idx, val in enumerate(flows[1:], 1):
        if bal + val >= 0.0:
            return (idx - 1 - bal / val) / 12.0 if val != 0.0 else None
        bal += val
    return None


def _phase_tariff_dict(phase: dict[str, Any], demand_charge: dict[str, Any] | None) -> dict[str, Any]:
    mode = phase["mode"]
    if mode == "tou":
        tar: dict[str, Any] = {
            "mode": "tou",
            "import_tariff": float(phase["import_tariff"]),
            "feed_in_tariff": float(phase["feed_in_tariff"]),
            "tou_schedule": list(phase["tou_periods"] or ()),
            "self_consumption_ratio": phase.get("self_consumption_ratio"),
        }
        if demand_charge is not None:
            tar["demand_charge"] = dict(demand_charge)
        return tar
    if mode == "self_consumption_flat":
        tar = {
            "mode": "self_consumption_flat",
            "import_tariff": float(phase["import_tariff"]),
            "feed_in_tariff": float(phase["feed_in_tariff"]),
            "self_consumption_ratio": phase.get("self_consumption_ratio"),
        }
        if demand_charge is not None:
            tar["demand_charge"] = dict(demand_charge)
        return tar
    return {
        "mode": "feed_in",
        "feed_in_tariff": float(phase["feed_in_tariff"]),
        "import_tariff": 0.0,
    }


def _monthly_pv_energy(series: dict[str, Any]) -> list[float]:
    pv_kw = series["pv_kw"]
    months = series["months"]
    dt = float(series["dt_hours"])
    by_m = [0.0] * 12
    for kw, mo in zip(pv_kw, months):
        if 1 <= int(mo) <= 12:
            by_m[int(mo) - 1] += max(0.0, float(kw)) * dt
    return by_m


def _evaluate_candidate_calendar_cashflow(
    *,
    timeline: dict[str, Any],
    phase_sims: list[dict[str, Any]],
    monthly_pv_kwh: list[float],
    pv_shares: list[float] | None = None,
    include: bool = False,
    fin_cfg: dict[str, Any],
    dc_kw: float,
    bess_kwh: float,
    capex: float,
    base_opex: float,
    replacements: list[dict[str, Any]],
) -> dict[str, Any]:
    start, end = int(timeline["start"]), int(timeline["end"])
    count = end - start + 1
    rate = float(fin_cfg["discount_rate_pct"]) / 100.0
    upfront = float(fin_cfg["upfront_opex"])
    salvage_rate = float(fin_cfg["salvage_value_pct"]) / 100.0
    deg1 = float(fin_cfg["first_year_degradation_pct"]) / 100.0
    deg_ann = float(fin_cfg["annual_degradation_pct"]) / 100.0
    deduction_factor = 1.0 - float(timeline["deduction"]) / 100.0

    events: dict[int, float] = {}
    for ev in replacements:
        m_ev = min(count, 12 * int(ev["year"]))
        events[m_ev] = events.get(m_ev, 0.0) + float(ev["cost"])

    aug_summary: dict[str, Any] | None = None
    if fin_cfg.get("bess_augmentation") is not None and bess_kwh > 0.0:
        dis_list = [float(s.get("battery_discharge_kwh", 0.0)) for s in phase_sims if s.get("battery_discharge_kwh")]
        annual_dis = (sum(dis_list) / len(dis_list)) if dis_list else None
        aug_events, aug_summary = build_bess_augmentation_plan(
            aug_cfg=fin_cfg["bess_augmentation"],
            battery_kwh=bess_kwh,
            battery_capex_per_kwh=fin_cfg.get("battery_capex_per_kwh"),
            life=int(fin_cfg["project_life_years"]),
            discount_rate_pct=float(fin_cfg["discount_rate_pct"]),
            annual_discharge_kwh=annual_dis,
            has_measured_discharge=annual_dis is not None,
            full_replacement_events=[e for e in replacements if e.get("replaces_battery")],
            currency=str(fin_cfg["currency"]),
        )
        for ev in aug_events:
            m_ev = 12 * int(ev["year"])
            if 1 <= m_ev <= count:
                events[m_ev] = events.get(m_ev, 0.0) + float(ev["cost"])

    flows = [-capex - upfront]
    discounted = [-capex - upfront]
    energy_pv = 0.0
    cost_pv = capex + upfront
    base_months: list[dict[str, Any]] = []
    annual: list[dict[str, Any]] = []
    phase_breakdown: list[dict[str, Any]] = []

    for p_idx, phase in enumerate(timeline["plan"]):
        sim = phase_sims[p_idx]
        esc = phase["escalation"] if phase["escalation"] is not None else float(fin_cfg["tariff_escalation_pct"])
        sub = {
            "label": phase["label"],
            "mode": phase["mode"],
            "start_month": _month(phase["start"]),
            "end_month": _month(phase["stop"]),
            "months": phase["stop"] - phase["start"] + 1,
            "energy_kwh": 0.0,
            "gross_benefit": 0.0,
            "demand_savings": 0.0,
        }
        phase_breakdown.append(sub)
        for date in range(phase["start"], phase["stop"] + 1):
            m = date - start + 1
            year = (m - 1) // 12 + 1
            mo = date % 12
            if (m - 1) % 12 == 0:
                deg = (1.0 - deg1) * ((1.0 - deg_ann) ** (year - 1))
                opex_m = resolve_year_opex(
                    year,
                    base_annual_opex=base_opex,
                    opex_esc=float(fin_cfg["opex_escalation_pct"]) / 100.0,
                    opex_tiers=fin_cfg["opex_tiers"],
                    capex_total=capex,
                    dc_kw=dc_kw,
                ) / 12.0
                annual.append({"year": year, "degradation_factor": deg, "energy_kwh": 0.0,
                               "gross_benefit": 0.0, "demand_savings": 0.0, "opex": 0.0, "net_cashflow": 0.0})
            price_scale = ((1.0 + esc / 100.0) ** (year - 1)) * deduction_factor
            energy_m = monthly_pv_kwh[mo] * deg
            if phase["mode"] == "feed_in":
                gross_e = energy_m * float(phase["feed_in_tariff"]) * price_scale
                dem_m = 0.0
            elif "monthly_settlements" in sim:
                benefit, demand = sim["monthly_settlements"][date]
                gross_e = benefit * price_scale
                dem_m = demand * price_scale
            elif (pv_shares is not None and not bess_kwh and not include and not timeline.get("load_profile_csv")
                  and len(timeline["plan"]) == 1 and count == 12):
                demand = sim.get("year1_demand_savings", 0.)
                gross_e = (sim["year1_gross_benefit"] - demand) * pv_shares[mo] * deg * price_scale
                dem_m = demand * pv_shares[mo] * price_scale
            else:
                raise ValueError("Calendar storage requires monthly dispatch settlements")
            gross_m = gross_e + dem_m
            repl_m = events.get(m, 0.0)
            salv_m = capex * salvage_rate if m == count else 0.0
            net_m = gross_m - opex_m - repl_m + salv_m
            disc = (1.0 + rate) ** (-m / 12.0)
            flows.append(net_m)
            discounted.append(net_m * disc)
            energy_pv += energy_m * disc
            cost_pv += (opex_m + repl_m - salv_m) * disc
            sub["energy_kwh"] += energy_m
            sub["gross_benefit"] += gross_m
            sub["demand_savings"] += dem_m
            yr = annual[-1]
            yr["energy_kwh"] += energy_m
            yr["gross_benefit"] += gross_m
            yr["demand_savings"] += dem_m
            yr["opex"] += opex_m
            yr["net_cashflow"] += net_m
            base_months.append({
                "month_index": m,
                "calendar_month": _month(date),
                "phase": phase["label"],
                "year": year,
                "energy_kwh": energy_m,
                "gross_benefit": gross_m,
                "energy_benefit": gross_e,
                "demand_savings": dem_m,
                "opex": opex_m,
                "replacement_cost": repl_m,
                "salvage_value": salv_m,
                "net_cashflow": net_m,
                "discounted_cashflow": net_m * disc,
            })
        sub["energy_kwh"] = round(sub["energy_kwh"], 2)
        sub["gross_benefit"] = round(sub["gross_benefit"], 2)
        sub["demand_savings"] = round(sub["demand_savings"], 2)

    has_bankable = any(fin_cfg.get(k) is not None for k in ("vat", "cit", "financing"))
    bankable = settle_bankable_monthly(base_months, annual, fin_cfg, capex, include=include) if has_bankable else {}
    if bankable:
        npv_val = float(bankable["npv"])
        irr_pct = bankable.get("irr_pct")
        simple_pb = bankable.get("simple_payback_years")
        disc_pb = bankable.get("discounted_payback_years")
    else:
        npv_val = math.fsum(discounted)
        irr, _, _ = resolve_irr(flows)
        irr_pct = ((1.0 + irr) ** 12 - 1.0) * 100.0 if irr is not None else None
        simple_pb = _payback(flows)
        disc_pb = _payback(discounted)

    first = annual[0]
    out: dict[str, Any] = {
        "capex_total": round(capex, 2),
        "year1_gross_benefit": round(first["gross_benefit"], 2),
        "year1_demand_savings": round(first["demand_savings"], 2),
        "npv": npv_val,
        "irr_pct": round(irr_pct, 4) if irr_pct is not None else None,
        "lcoe": round(cost_pv / energy_pv, 6) if energy_pv > 0.0 else None,
        "simple_payback_years": round(simple_pb, 3) if simple_pb is not None else None,
        "discounted_payback_years": round(disc_pb, 3) if disc_pb is not None else None,
        "phase_breakdown": phase_breakdown,
    }
    if bankable.get("financing_summary") is not None:
        out["financing_summary"] = bankable["financing_summary"]
    if bankable.get("tax_summary") is not None:
        out["tax_summary"] = bankable["tax_summary"]
    if aug_summary is not None:
        out["bess_augmentation_summary"] = aug_summary
    if include:
        out["cashflow_schedule"] = bankable.get("annual", annual)
        out["monthly_cashflow_schedule"] = bankable.get("months", base_months)
    return out


def run_calendar_bess_sizing(
    *,
    workspace: Path | None,
    baseline_csv: str | Path,
    installed_dc_kw: float,
    bess_kwh_values: list[float],
    pcs_kw_values: list[float],
    financial: dict[str, Any],
    calendar: dict[str, Any],
    strategies: list[str] | None,
    load_profile: dict[str, Any] | None,
    bess_params: dict[str, Any] | None,
    pcs_capex_per_kw: float,
    rank_by: str,
    verify_top_k: int,
    dry_run: bool,
    verbose: bool,
    load_series_fn: Any,
) -> dict[str, Any]:
    """Screen PV+BESS candidates over a multi-phase monthly calendar timeline."""
    cal_load_csv = calendar.get("load_profile_csv")
    if load_profile is not None and cal_load_csv is not None:
        raise ValueError("Specify either load_profile or calendar.load_profile_csv, not both")
    dc_kw, pcs_capex_kw, bess_grid, pcs_grid = _validate_sweep_inputs(
        installed_dc_kw, pcs_capex_per_kw, rank_by, verify_top_k, dry_run, False, verbose,
        bess_kwh_values, pcs_kw_values,
    )
    probe_sc = [{"battery_kwh": max(bess_grid), "csv_name": Path(baseline_csv).name}] if max(bess_grid) > 0.0 else None
    timeline = prepare_calendar(calendar, financial, None, probe_sc)
    assert timeline is not None
    if verify_top_k > 0 and len(timeline["plan"]) > 1:
        raise ValueError(
            "Stage 2 native PVsystCLI storage verification cannot represent multi-phase calendar tariff switches "
            "in one static variant; set verify_top_k=0 for multi-phase calendar BESS sizing"
        )
    fin_cfg = _validate_financial(financial)
    bp = validate_bess_params(bess_params)
    csv_path = _resolve_result_csv(workspace, baseline_csv)

    cal_load_kw: array | None = None
    cal_peaks: list[float] = []

    def _load_phase_series(tar_cfg: dict[str, Any]) -> dict[str, Any]:
        nonlocal cal_load_kw, cal_peaks
        kwargs = dict(tariff=tar_cfg, load_profile=load_profile, workspace=workspace, load_clipping=False)
        if cal_load_csv is None:
            if load_profile is not None:
                kwargs["return_stamps"] = True
            return load_series_fn(csv_path, **kwargs)
        try:
            s = load_series_fn(csv_path, return_stamps=True, **kwargs)
        except TypeError as exc:
            if "unexpected keyword argument 'return_stamps'" not in str(exc):
                raise
            s = load_series_fn(csv_path, **kwargs)
        if cal_load_kw is None:
            rows = list(_load_rows(_load_file(workspace, cal_load_csv)))
            n_rows = len(s["pv_kw"])
            if len(rows) != n_rows:
                raise ValueError(f"calendar.load_profile_csv ({cal_load_csv}) row count {len(rows)} != PV CSV rows {n_rows}")
            stamps = s.get("pv_stamps")
            offset = None
            dt = float(s["dt_hours"])
            if not math.isfinite(dt) or dt <= 0.0:
                raise ValueError("Calendar load interval dt_hours must be finite and positive")
            cal_load_kw = array("d")
            cal_peaks = [0.0] * 13
            for i, (raw, value, (scale, is_power), indexed) in enumerate(rows):
                if raw is not None:
                    if indexed and raw.isdigit():
                        if offset is None:
                            offset = int(raw)
                        if offset not in (0, 1) or int(raw) != offset + i:
                            raise ValueError("Load hour indices must be sequential")
                    else:
                        if stamps is None:
                            # Older injected loaders omit stamps. Validate against the actual PV file.
                            reader = RegularResultCsv(csv_path)
                            table = reader.load_columnar()
                            stamps = (list(table[0].iter_timestamps()) if table is not None else
                                      [stamp for stamp, _, _ in reader.iter_rows()])
                        if len(stamps) != n_rows:
                            raise ValueError("Load and PV row counts must match")
                        _check_stamp(raw, stamps[i])
                kw = value * scale if is_power else value * scale / dt
                cal_load_kw.append(kw)
                month = s["months"][i]
                cal_peaks[month] = max(cal_peaks[month], kw)
        return dict(s, load_kw=cal_load_kw, has_load=True, base_month_peaks=cal_peaks,
                    max_load=max(cal_peaks), night_aux_kwh=0.0, night_aux_import_cost=0.0)

    has_tou = any(p["mode"] == "tou" for p in timeline["plan"])
    strat_list = list(strategies) if strategies else (["tou_arbitrage"] if has_tou else ["self_consumption"])
    grid_specs = _candidate_grid(strat_list, bess_grid, pcs_grid, None)
    allow_grid_default = bool(bp["allow_grid_charging"])
    legacy_jobs, spot_jobs, main_job_refs, pv_job_refs = _dispatch_jobs(grid_specs, allow_grid_default)
    if spot_jobs or set(strat_list) - {"self_consumption", "peak_shaving", "tou_arbitrage", "tou_peak_shaving"}:
        raise ValueError("Unsupported calendar BESS strategy")

    neutral_tar = _validate_tariff({"mode": "feed_in", "feed_in_tariff": 0.0, "import_tariff": 0.0})
    base_series = _load_phase_series(neutral_tar)
    settlement = _settle_csv_year1(csv_path, neutral_tar, workspace=workspace)
    if not settlement["is_full_year"] or not settlement["data_complete"]:
        raise ValueError("Calendar sizing requires a complete full-year PV CSV")
    blocker = storage_blocker(timeline, base_series) if max(bess_grid) > 0 else None
    monthly_pv_kwh = _monthly_pv_energy(base_series)
    total_pv_y1 = math.fsum(monthly_pv_kwh)

    dc_cfg_raw = calendar.get("demand_charge")
    phase_main_sims: list[list[dict[str, Any]]] = []
    phase_pv_sims: list[list[dict[str, Any]]] = []
    for phase in timeline["plan"]:
        if phase["mode"] == "feed_in":
            fit_rev = total_pv_y1 * float(phase["feed_in_tariff"])
            stub = {
                "year1_energy_kwh": total_pv_y1,
                "year1_gross_benefit": fit_rev,
                "year1_demand_savings": 0.0,
                "self_consumption_pct": 0.0,
                "battery_charge_kwh": 0.0,
                "battery_discharge_kwh": 0.0,
                "equivalent_full_cycles": 0.0,
                "avg_monthly_peak_reduction_kw": 0.0,
                "grid_to_bat_kwh": 0.0,
            }
            phase_main_sims.append([dict(stub) for _ in grid_specs])
            phase_pv_sims.append([dict(stub) for _ in grid_specs])
            continue
        p_tar_raw = _phase_tariff_dict(phase, dc_cfg_raw)
        p_tar_cfg = _validate_tariff(p_tar_raw)
        p_windows, _ = resolve_monthly_tou_windows(
            tariff=p_tar_raw, tar_cfg=p_tar_cfg, bess_params=bp, max_pcs=max(pcs_grid),
        )
        legacy_windows = "tou_arbitrage" in strat_list or ("peak_shaving" in strat_list and allow_grid_default)
        if not blocker and max(bess_grid) > 0 and legacy_windows and len(set(p_windows.values())) > 1:
            blocker = "storage_requires_monthly_dispatch_windows"
        p_series = _load_phase_series(p_tar_cfg)
        ch_h, dis_h = p_windows[(1, "weekday")]
        dispatch_args = dict(
            tariff=p_tar_cfg, bess_params=bp, windows=p_windows,
            charge_hours=ch_h, discharge_hours=dis_h, jobs=legacy_jobs,
        )
        batch = sweep_bess_batch_opt(series=p_series, compute_demand_charge_savings=compute_demand_charge_savings,
                                     **dispatch_args)
        if max(bess_grid) > 0 and not blocker:
            schedules = dispatch_months(sweep_bess_batch_opt, p_series, phase, timeline, fin_cfg, **dispatch_args)
            for sim, schedule in zip(batch, schedules, strict=True):
                sim["monthly_settlements"] = schedule
        mains: list[dict[str, Any]] = []
        pvs: list[dict[str, Any]] = []
        for idx_g in range(len(grid_specs)):
            m_ref = main_job_refs[idx_g]
            p_ref = pv_job_refs[idx_g]
            s_main = batch[m_ref[1]]
            s_pv = batch[p_ref[1]] if (p_ref is not None and allow_grid_default) else s_main
            mains.append(s_main)
            pvs.append(s_pv)
        phase_main_sims.append(mains)
        phase_pv_sims.append(pvs)

    # Pick representative storage-active phase index for telemetry metrics
    active_p = next((i for i, p in enumerate(timeline["plan"]) if p["mode"] != "feed_in"), 0)
    candidates: list[dict[str, Any]] = []
    for idx_g, (strat, b_kwh, eff_pcs, lbl, _unit_cnt) in enumerate(grid_specs):
        capex = _resolve_system_capex(
            fin_cfg, dc_kw=dc_kw, battery_kwh=b_kwh, pcs_kw=eff_pcs, pcs_capex_per_kw=pcs_capex_kw,
        )
        if b_kwh > 0 and blocker:
            candidates.append(dict(label=lbl, strategy=strat, bess_kwh=b_kwh, pcs_kw=eff_pcs,
                                   capex_total=round(capex, 2), npv=None, year1_gross_benefit=None,
                                   phase_breakdown=[], exclusion_reasons=[blocker]))
            continue
        base_opex = dc_kw * float(fin_cfg["opex_per_kw_year"]) + capex * (float(fin_cfg["opex_pct_capex"]) / 100.0)
        reps = list(fin_cfg["replacement_events"])
        bat_rep = _battery_replacement_event(fin_cfg, battery_kwh=b_kwh, is_pv_only=(b_kwh == 0.0))
        if bat_rep is not None:
            reps.append(bat_rep)

        sims_main = [phase_main_sims[p][idx_g] for p in range(len(timeline["plan"]))]
        sims_pv = [phase_pv_sims[p][idx_g] for p in range(len(timeline["plan"]))]
        cashflow_args = dict(
            timeline=timeline, monthly_pv_kwh=monthly_pv_kwh, include=verbose,
            fin_cfg=fin_cfg, dc_kw=dc_kw, bess_kwh=b_kwh, capex=capex, base_opex=base_opex, replacements=reps,
        )
        if b_kwh == 0:
            fin_m = settle_pv(timeline, fin_cfg, settlement, csv_path, workspace, dc_kw, capex, verbose,
                              load_series=base_series if load_profile is not None else None)
        else:
            fin_m = _evaluate_candidate_calendar_cashflow(phase_sims=sims_main, **cashflow_args)
        rep_sim = sims_main[active_p]
        row: dict[str, Any] = {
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
            "self_consumption_pct": fin_m.get("self_consumption_pct", rep_sim["self_consumption_pct"]),
            "battery_charge_kwh": rep_sim["battery_charge_kwh"],
            "battery_discharge_kwh": rep_sim["battery_discharge_kwh"],
            "equivalent_full_cycles": rep_sim["equivalent_full_cycles"],
            "avg_monthly_peak_reduction_kw": fin_m.get("avg_monthly_peak_reduction_kw", rep_sim["avg_monthly_peak_reduction_kw"]),
            "grid_to_bat_kwh": rep_sim.get("grid_to_bat_kwh", 0.0),
            "phase_breakdown": fin_m["phase_breakdown"],
        }
        if verbose:
            row.update(cashflow_schedule=fin_m["cashflow_schedule"],
                       monthly_cashflow_schedule=fin_m["monthly_cashflow_schedule"])
        if fin_m.get("financing_summary") is not None:
            row["financing_summary"] = fin_m["financing_summary"]
        if fin_m.get("tax_summary") is not None:
            row["tax_summary"] = fin_m["tax_summary"]
        if fin_m.get("bess_augmentation_summary") is not None:
            row["bess_augmentation_summary"] = fin_m["bess_augmentation_summary"]
        if b_kwh > 0.0:
            fin_pv = (
                fin_m
                if not allow_grid_default
                else _evaluate_candidate_calendar_cashflow(phase_sims=sims_pv, **cashflow_args)
            )
            row["accounting_breakdown"] = build_accounting_breakdown(rep_sim, fin_m, sims_pv[active_p], fin_pv)
        candidates.append(row)

    metric_key = "irr_pct" if rank_by == "irr" else rank_by
    ranked = candidates if blocker else rank_candidates(candidates, metric_key)
    for r_i, item in enumerate(ranked, start=1):
        item["rank"] = r_i if not blocker and item.get(metric_key) is not None else None
    best = ranked[0] if ranked[0]["rank"] is not None else None
    pareto = compute_pareto_frontier(ranked) if best else []
    heatmap = _candidate_heatmap(best, strat_list, bess_grid, pcs_grid, ranked, metric_key, rank_by) if best else None

    out_payload: dict[str, Any] = {
        "status": "completed",
        "dry_run": dry_run,
        "calendar_mode": True,
        "baseline_csv": csv_path.name,
        "installed_dc_kw": dc_kw,
        "currency": fin_cfg["currency"],
        "rank_by": rank_by,
        "evaluated_count": len(ranked),
        "best": best,
        "pareto_frontier": pareto,
        "heatmap": heatmap,
        "calendar_summary": {
            "commissioning_month": _month(timeline["start"]),
            "end_month": _month(timeline["end"]),
            "total_months": int(timeline["end"]) - int(timeline["start"]) + 1,
            "phase_count": len(timeline["plan"]),
            "phases": [
                {"label": p["label"], "mode": p["mode"], "start_month": _month(p["start"]), "end_month": _month(p["stop"])}
                for p in timeline["plan"]
            ],
        },
        "candidates": ranked,
        "stage2_verification": {
            "status": "skipped",
            "verify_top_k": verify_top_k,
            "planned_variants": [],
            "verified_comparisons": [],
        },
    }
    if best is None:
        out_payload["ranking_withheld_reason"] = blocker or "missing_rank_metric"
    reconcile_bess(out_payload, workspace=workspace, baseline=csv_path, tariff=neutral_tar, financial=financial)
    from pvsyst_auto._response_compact import compact_bess_response
    return compact_bess_response(out_payload, verbose=verbose)
