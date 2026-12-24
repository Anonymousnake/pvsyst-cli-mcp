"""Candidate-level evidence and recommendation scope for storage studies."""
from __future__ import annotations

import math
from pathlib import Path

from pvsyst_auto.engineering.diagnostics import diagnose_simulation_csv
from pvsyst_auto.engineering.economics import evaluate_economics
from pvsyst_auto.engineering.verification_gate import evaluate_verification_gate, merge_verification_gates
from pvsyst_auto.results import read_native_csv_weather_data, verify_native_csv_context


def audit_comparison(row, candidate, *, scenario, csv_path, baseline, series, output_series, project, source_variant, store):
    """Check a native candidate independently of whether an HTML report was requested."""
    reasons = []
    settlement = scenario["settlement"]
    if not row["annual_schedule_equivalence_verified"]:
        reasons.append("different_dispatch")
    if not math.isclose(candidate["bess_kwh"], row["actual_battery_kwh"], abs_tol=0.005):
        reasons.append("different_capacity")
    if not math.isclose(candidate["capex_total"], row["capex_total"], abs_tol=0.01):
        reasons.append("different_capex")
    if not settlement["is_full_year"] or not settlement["data_complete"]:
        reasons.append("incomplete_energy_series")
    if any(series[k] != output_series[k] for k in ("dt_hours", "months", "hours", "day_keys")):
        reasons.append("different_calendar")
    if (series["has_load"] != output_series["has_load"] or len(series["load_kw"]) != len(output_series["load_kw"])
            or any(not math.isclose(x, y, abs_tol=0.001, rel_tol=1e-4)
                   for x, y in zip(series["load_kw"], output_series["load_kw"]))):
        reasons.append("different_load")
    try:
        weather = read_native_csv_weather_data(baseline)
        if not weather:
            reasons.append("unconfirmed_weather")
        verify_native_csv_context(baseline, {"Project": project, "Simulation variant": f"{Path(project).stem}.{source_variant}"})
        verify_native_csv_context(csv_path, {"Project": project,
            "Simulation variant": f"{Path(project).stem}.{row['variant']}", "Weather data": weather or ""})
    except ValueError:
        reasons.append("different_native_context")
    context = {}
    if (csv_path.parent.parent / "Projects" / f"{Path(project).stem}.{row['variant']}").is_file():
        context = {"store": store, "project": project, "variant": row["variant"]}
    diag = diagnose_simulation_csv(csv_path, **context)
    if not {"EBatCh", "EBatDis"}.issubset(diag.get("analyzed_columns", [])):
        reasons.append("missing_storage_measurements")
    gate = evaluate_verification_gate(diag, bess_metrics=settlement["energy_summary"] if settlement["has_storage"] else None,
                                      usable_bess_kwh=row["actual_battery_kwh"])
    if gate["suppress_headline_economics"]:
        reasons.append("diagnostic_blocker")
    row.update(exclusion_reasons=reasons, verification_gate=gate,
               metric_sources={"energy": "native_csv", "financials": "calculated_from_native_csv"})


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def rank_candidates(rows, metric):
    lower = metric in ("lcoe", "simple_payback_years", "discounted_payback_years")

    def sort_key(item):
        value = item.get(metric)
        if not _finite(value):
            return (1, 0.0)
        return (0, value if lower else -value)

    return sorted(rows, key=sort_key)


def _summary(candidate, financials):
    item = {k: candidate[k] for k in ("label", "strategy", "bess_kwh", "pcs_kw")}
    item.update({k: financials.get(k) for k in ("npv", "irr_pct", "lcoe", "simple_payback_years", "discounted_payback_years")})
    return item


def reconcile_bess(result, *, workspace, baseline, tariff, financial):
    """Keep the original screening grid intact. Only comparable runs enter the final ranking."""
    stage = result["stage2_verification"]
    ranked = result["candidates"]
    index = {r["label"]: r for r in ranked}
    metric = "irr_pct" if result["rank_by"] == "irr" else result["rank_by"]
    result["best_source"] = "screening"
    decision = result["recommendation"] = {
        "rank_by": result["rank_by"], "scope": "screening", "selected": None,
        "metric_source": "screening_model", "unverified_labels": [r["label"] for r in ranked if r["bess_kwh"] > 0],
    }
    if result.get("ranking_withheld_reason"):
        result.update(status="needs_review", best_source=None)
        decision.update(scope="withheld", reason=result["ranking_withheld_reason"])
        return
    if not stage["verify_top_k"] or result["dry_run"]:
        if _finite(result["best"].get(metric)):
            decision["selected"] = _summary(result["best"], result["best"])
        return
    rows = stage["verified_comparisons"]
    eligible = []
    decision.update(scope="withheld", metric_source="calculated_from_native_csv")
    for row in rows:
        reasons = row["exclusion_reasons"]
        if stage.get("verification_mode") == "proxy_battery_hardware":
            reasons.append("proxy_hardware")
        if not _finite(row["pvsyst_exact"].get(metric)):
            reasons.append("missing_rank_metric")
        row["comparable"] = not reasons
        if not reasons:
            eligible.append(_summary(index[row["label"]], row["pvsyst_exact"]))
            decision["unverified_labels"].remove(row["label"])
    stage.update(executed_count=len(rows), comparable_count=len(eligible))
    stage["status"] = "verified" if rows and len(eligible) == len(rows) else ("needs_review" if rows else "skipped_no_storage")
    result["status"] = "verified" if stage["status"] == "verified" else "needs_review"
    if not eligible:
        decision["reason"] = "no_comparable_storage" if rows else "no_storage_candidate"
        return
    baseline_gate = evaluate_verification_gate(diagnose_simulation_csv(baseline))
    if baseline_gate["suppress_headline_economics"]:
        result["status"] = "needs_review"
        decision["reason"] = "baseline_diagnostic_blocker"
        return
    base = next((c for c in ranked if c["bess_kwh"] == 0), None)
    if base:
        base_sc = {"csv_name": baseline.name, "label": base["label"], "installed_dc_kw": result["installed_dc_kw"]}
        base_fin = evaluate_economics(workspace=workspace, scenarios=[base_sc], tariff=tariff, financial=financial,
                                      include_cashflow_schedule=False)["scenarios"][0]["financials"]
        if not _finite(base_fin.get(metric)):
            result["status"] = "needs_review"
            decision["reason"] = "missing_baseline_metric"
            return
        eligible.append(_summary(base, base_fin))
    eligible = rank_candidates(eligible, metric)
    decision.update(scope="verified_subset" if decision["unverified_labels"] else "full", selected=eligible[0],
                    ranked_labels=[r["label"] for r in eligible])


def study_bess_gate(result, gate):
    """When no comparable run remains, do not turn an initial estimate into an investment decision."""
    decision = result.get("recommendation") or {}
    if decision.get("scope") != "withheld":
        # The baseline's provenance does not automatically extend to newly created storage hardware.
        for row in result.get("stage2_verification", {}).get("verified_comparisons", []):
            if row["comparable"]:
                gate = merge_verification_gates(gate, row["verification_gate"])
        return gate
    for row in result["stage2_verification"]["verified_comparisons"]:
        gate = merge_verification_gates(gate, row["verification_gate"])
    return merge_verification_gates(gate, {"red_flags": [{"code": "BESS_VERIFICATION_INCOMPLETE",
        "message": "No comparable storage recommendation. See candidate exclusion_reasons.", "source": "storage"}]})


def apply_study_ranking(result, econ, gate, baseline_label):
    """Use the study's final economics, including any ageing curve, for every headline."""
    decision = result.get("recommendation") or {}
    if result.get("ranking_withheld_reason"):
        if gate is not None:
            gate.update(study_bess_gate(result, gate))
        econ["best_scenario"] = None
        for row in econ.get("ranking", []):
            row["rank"] = None
        decision.update(scope="withheld", selected=None, ranked_labels=[])
        return
    if gate and gate["suppress_headline_economics"]:
        econ["best_scenario"] = None
        decision.update(scope="withheld", selected=None)
        if result.get("status") == "verified":
            result["status"] = "needs_review"
    elif decision.get("scope") in ("full", "verified_subset"):
        best = econ.get("best_scenario")
        decision["ranked_labels"] = [r["label"] for r in econ["ranking"] if r.get("rank") is not None]
        if best is None:
            decision.update(scope="withheld", selected=None, reason="missing_study_metric")
        else:
            candidate = ({"label": best, "strategy": "pv_only", "bess_kwh": 0, "pcs_kw": 0} if best == baseline_label
                         else next(r for r in result["candidates"] if r["label"] == best))
            fin = next(sc["financials"] for sc in econ["scenarios"] if sc["label"] == best)
            decision["selected"] = _summary(candidate, fin)
