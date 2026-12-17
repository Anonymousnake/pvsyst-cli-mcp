"""Calibrated analytical proxy ranking, Top-K CLI verification, and rank-inversion diagnostics."""
from __future__ import annotations

from functools import wraps
import inspect
import math
from pathlib import Path
from typing import Any, Callable, Mapping

from pvsyst_auto.contracts.outcomes import IssueRecord
from pvsyst_auto.engineering.economics import evaluate_economics

# Documented first-year energy proxy uncertainty margin (+/- 8%) for analytical pre-screening.
PROXY_ENERGY_UNCERTAINTY_FRAC = 0.08
_METRIC_ALIASES: dict[str, str] = {
    "irr": "irr_pct",
    "annual_yield_kwh": "year1_energy_kwh",
    "specific_yield": "specific_yield_kwh_per_kwp",
}
_LOWER_IS_BETTER = frozenset(("lcoe", "simple_payback_years"))


def verified_grid_energy_kwh(metrics: Mapping[str, Any]) -> float:
    """Strictly extract finite verified grid_energy_kwh (accepting 0.0; rejecting missing/non-finite)."""
    val = metrics.get("grid_energy_kwh") if isinstance(metrics, Mapping) else None
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
        raise ValueError("Verified simulation output lacks a finite numeric grid_energy_kwh")
    return float(val)


def _metric_key(rank_by: str) -> str:
    return _METRIC_ALIASES.get(rank_by, rank_by)


def _extract_metric(row: Mapping[str, Any], rank_by: str) -> float | None:
    val = row.get(_metric_key(rank_by))
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
        return None
    return float(val)


def _is_better(a: float, b: float, rank_by: str) -> bool:
    if abs(a - b) <= 1e-9:
        return False
    return (a < b) if rank_by in _LOWER_IS_BETTER else (a > b)


def _estimate_candidate_proxy_yield_kwh(cand: dict[str, Any], spec: dict[str, Any]) -> tuple[float, float]:
    """Compute a transparent physics-based analytical Year-1 energy estimate (kWh) and specific yield."""
    dc_kw = float(cand.get("installed_dc_kw") or 0.0)
    if dc_kw <= 0:
        return 0.0, 0.0
    site = spec.get("site") if isinstance(spec.get("site"), dict) else {}
    weather = spec.get("weather") if isinstance(spec.get("weather"), dict) else {}
    raw_lat = site.get("latitude_deg", weather.get("latitude"))
    lat = abs(float(raw_lat)) if isinstance(raw_lat, (int, float)) and not isinstance(raw_lat, bool) and math.isfinite(float(raw_lat)) else 35.0
    lat = min(65.0, max(0.0, lat))

    # Clear-sky latitude baseline specific yield (kWh/kWp/yr for optimal fixed tilt at PR ~0.81)
    base_sy = max(950.0, 1780.0 - 11.5 * max(0.0, lat - 15.0))
    arch = str(cand.get("architecture") or "ground_sheds")
    arch_factor = {
        "ground_tracker": 1.16,
        "ground_sheds": 1.00,
        "ground_dome": 0.93,
        "roof_flat_tilted": 0.99,
        "roof_flat_dome": 0.92,
        "roof_flush": 0.97,
    }.get(arch, 1.00)

    gcr = float(cand.get("gcr") or 0.40)
    shading_factor = max(0.84, 1.0 - 0.14 * max(0.0, gcr - 0.35))
    ratio = float(cand.get("dc_ac_ratio") or 1.15)
    clip_factor = max(0.88, 1.0 - 0.045 * (max(0.0, ratio - 1.20) ** 1.5))
    bifi_factor = 1.05 if spec.get("bifacial") is not None else 1.00

    est_sy = base_sy * arch_factor * shading_factor * clip_factor * bifi_factor
    est_kwh = round(dc_kw * est_sy, 2)
    return est_kwh, round(est_sy, 2)


def _proxy_metric_interval(
    cand: dict[str, Any],
    *,
    est_kwh: float,
    rank_by: str,
    workspace: Path,
    financial: dict[str, Any],
    tariff: dict[str, Any],
) -> tuple[float | None, float | None]:
    """Compute [low, high] metric interval for +/-8% proxy energy uncertainty."""
    low_kwh = est_kwh * (1.0 - PROXY_ENERGY_UNCERTAINTY_FRAC)
    high_kwh = est_kwh * (1.0 + PROXY_ENERGY_UNCERTAINTY_FRAC)
    dc_kw = float(cand.get("installed_dc_kw") or 0.0)
    if rank_by == "annual_yield_kwh":
        return round(low_kwh, 2), round(high_kwh, 2)
    if rank_by == "specific_yield":
        if dc_kw <= 0:
            return None, None
        return round(low_kwh / dc_kw, 2), round(high_kwh / dc_kw, 2)

    econ_rank = rank_by if rank_by in ("npv", "irr", "lcoe", "simple_payback_years") else "npv"
    bounds: list[float] = []
    for lbl, y_kwh in (("low", low_kwh), ("high", high_kwh)):
        econ = evaluate_economics(
            workspace=workspace,
            scenarios=[
                {
                    "label": lbl,
                    "installed_dc_kw": dc_kw,
                    "capex_total": cand["capex_total"],
                    "annual_opex": cand["annual_opex"],
                    "annual_yield_kwh": y_kwh,
                }
            ],
            financial=financial,
            tariff=tariff,
            rank_by=econ_rank,
        )
        fin = econ["scenarios"][0]["financials"]
        val = fin.get(_metric_key(rank_by))
        if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
            bounds.append(float(val))
    if len(bounds) != 2:
        return None, None
    return round(min(bounds), 4), round(max(bounds), 4)


def prepare_ranking(
    result: dict[str, Any],
    candidates: list[dict[str, Any]],
    spec: dict[str, Any],
    *,
    workspace: Path,
) -> list[dict[str, Any]]:
    """Score surviving candidates with analytical proxies, build selection band, and apply verify_top_k."""
    if not candidates:
        return candidates
    rank_by = str(spec.get("rank_by", "npv"))
    econ_rank = rank_by if rank_by in ("npv", "irr", "lcoe", "simple_payback_years") else "npv"
    verify_top_k = spec.get("verify_top_k")

    est_by_label: dict[str, tuple[float, float]] = {}
    econ_scenarios: list[dict[str, Any]] = []
    for c in candidates:
        est_kwh, est_sy = _estimate_candidate_proxy_yield_kwh(c, spec)
        est_by_label[c["label"]] = (est_kwh, est_sy)
        econ_scenarios.append(
            {
                "label": c["label"],
                "installed_dc_kw": c["installed_dc_kw"],
                "capex_total": c["capex_total"],
                "annual_opex": c["annual_opex"],
                "annual_yield_kwh": est_kwh,
            }
        )

    econ = evaluate_economics(
        workspace=workspace,
        scenarios=econ_scenarios,
        financial=spec["financial"],
        tariff=spec["tariff"],
        rank_by=econ_rank,
    )
    econ_by_lbl = {row["label"]: row["financials"] for row in econ["scenarios"]}

    proxy_rows: list[dict[str, Any]] = []
    orig_order = {c["label"]: idx for idx, c in enumerate(candidates)}
    cand_by_label = {c["label"]: c for c in candidates}
    for c in candidates:
        lbl = c["label"]
        est_kwh, est_sy = est_by_label[lbl]
        fin = econ_by_lbl[lbl]
        proxy_rows.append(
            {
                "label": lbl,
                "architecture": c["architecture"],
                "metric_source": "estimated_proxy",
                "installed_dc_kw": c["installed_dc_kw"],
                "installed_ac_kw": c["installed_ac_kw"],
                "dc_ac_ratio": c["dc_ac_ratio"],
                "year1_energy_kwh": est_kwh,
                "specific_yield_kwh_per_kwp": est_sy,
                "capex_total": c["capex_total"],
                "annual_opex": c["annual_opex"],
                "lcoe": fin["lcoe"],
                "npv": fin["npv"],
                "irr_pct": fin["irr_pct"],
                "simple_payback_years": fin["simple_payback_years"],
            }
        )

    def _sort_key(row: dict[str, Any]) -> tuple[int, float, int]:
        val = _extract_metric(row, rank_by)
        pos = orig_order[row["label"]]
        if val is None:
            return (1, 0.0, pos)
        return (0, val, pos) if rank_by in _LOWER_IS_BETTER else (0, -val, pos)

    proxy_rows.sort(key=_sort_key)
    for rank_idx, row in enumerate(proxy_rows, start=1):
        row["proxy_rank"] = rank_idx if _extract_metric(row, rank_by) is not None else None

    result["proxy_comparison_table"] = proxy_rows

    # Selection band comparing Top-2 proxy candidates in units of rank_by (+/-8% energy margin).
    defined_rows = [r for r in proxy_rows if _extract_metric(r, rank_by) is not None]
    if len(defined_rows) >= 2:
        top1, top2 = defined_rows[0], defined_rows[1]
        i1 = _proxy_metric_interval(
            cand_by_label[top1["label"]],
            est_kwh=top1["year1_energy_kwh"],
            rank_by=rank_by,
            workspace=workspace,
            financial=spec["financial"],
            tariff=spec["tariff"],
        )
        i2 = _proxy_metric_interval(
            cand_by_label[top2["label"]],
            est_kwh=top2["year1_energy_kwh"],
            rank_by=rank_by,
            workspace=workspace,
            financial=spec["financial"],
            tariff=spec["tariff"],
        )
        if None not in i1 and None not in i2:
            overlaps = not (i1[1] < i2[0] or i2[1] < i1[0])
            result["selection_band"] = {
                "rank_by": rank_by,
                "energy_uncertainty_pct": round(PROXY_ENERGY_UNCERTAINTY_FRAC * 100.0, 1),
                "top_labels": [top1["label"], top2["label"]],
                "intervals": {top1["label"]: [i1[0], i1[1]], top2["label"]: [i2[0], i2[1]]},
                "verify_both": overlaps,
            }
        else:
            result["selection_band"] = {
                "rank_by": rank_by,
                "top_labels": [top1["label"], top2["label"]],
                "verify_both": None,
                "reason": f"Metric {rank_by!r} is undefined at one or more uncertainty bounds.",
            }
    else:
        result["selection_band"] = {
            "rank_by": rank_by,
            "verify_both": None,
            "reason": "Fewer than two candidates have a defined proxy ranking metric.",
        }

    if verify_top_k is None:
        result["verification_labels"] = [c["label"] for c in candidates]
        return candidates

    if type(verify_top_k) is not int or verify_top_k < 1:
        raise ValueError("verify_top_k must be a positive strict integer")
    selected_labels = [r["label"] for r in proxy_rows[:verify_top_k]]
    selected_set = set(selected_labels)
    result["verification_labels"] = selected_labels
    unverified = [c["label"] for c in candidates if c["label"] not in selected_set]
    if unverified:
        result["unverified_labels"] = unverified
    return [cand_by_label[lbl] for lbl in selected_labels]


def _selector_issue(issue: Any) -> str | IssueRecord:
    """Preserve field diagnostics and metadata without changing legacy text errors."""
    if isinstance(issue, Mapping) and "message" in issue:
        return {**dict(issue), "field": str(issue.get("field") or "design"), "message": str(issue["message"])}
    return str(issue)


def _finalize_ranking(result: dict[str, Any]) -> dict[str, Any]:
    """Tag verified rows with metric_source='verified_pvsyst' and compute proxy calibration & rank inversions."""
    if not isinstance(result, dict):
        return result
    if "issues" in result:
        result["issues"] = [_selector_issue(issue) for issue in result["issues"] or ()]
    verified_rows = result.get("comparison_table")
    proxy_rows = result.get("proxy_comparison_table")
    rank_by = str(result.get("rank_by", "npv"))

    if isinstance(verified_rows, list):
        for row in verified_rows:
            if isinstance(row, dict):
                row["metric_source"] = "verified_pvsyst"  # Historical energy-source label.
                row["metric_sources"] = {"year1_energy_kwh": "native_simulation", "specific_yield_kwh_per_kwp": "calculated",
                                         "npv": "calculated", "irr_pct": "calculated", "lcoe": "calculated",
                                         "simple_payback_years": "calculated", "discounted_payback_years": "calculated"}
        if isinstance(result.get("recommended_design"), dict):
            recommendation = result["recommended_design"] = dict(result["recommended_design"])
            labels = [row["label"] for row in verified_rows if row.get("label")]
            skipped = list(dict.fromkeys([*result.get("unverified_labels", []),
                                         *(label for label in result.get("verification_labels", []) if label not in labels)]))
            incomplete_band = bool((result.get("selection_band") or {}).get("verify_both") and
                                   set(result["selection_band"]["top_labels"]) - set(labels))
            recommendation.update(metric_source="verified_pvsyst", recommendation_scope="verified_subset" if skipped else "full",
                                  verified_labels=labels, unverified_labels=skipped, unresolved_overlap=incomplete_band)
            if incomplete_band:
                if result.get("status") == "completed":
                    result["status"] = "needs_review"
                result.setdefault("warnings", []).append("Overlapping candidates remain unverified within the requested verification budget.")

    if not isinstance(verified_rows, list) or not isinstance(proxy_rows, list) or not verified_rows:
        return result

    proxy_by_lbl = {r["label"]: r for r in proxy_rows if isinstance(r, dict) and "label" in r}
    ver_by_lbl = {r["label"]: r for r in verified_rows if isinstance(r, dict) and "label" in r}
    paired: list[dict[str, Any]] = []
    abs_errs: list[float] = []
    comparable: list[tuple[str, float, float]] = []

    for row in verified_rows:
        lbl = row.get("label")
        prow = proxy_by_lbl.get(lbl)
        if prow is None:
            continue
        est_kwh = float(prow.get("year1_energy_kwh") or 0.0)
        ver_kwh = float(row.get("year1_energy_kwh") or 0.0)
        err_pct = round(100.0 * (est_kwh - ver_kwh) / abs(ver_kwh), 2) if abs(ver_kwh) > 1e-9 else None
        if err_pct is not None:
            abs_errs.append(abs(err_pct))
        paired.append(
            {
                "label": lbl,
                "estimated_year1_kwh": est_kwh,
                "verified_year1_kwh": ver_kwh,
                "proxy_vs_verified_pct": err_pct,
                "proxy_rank": prow.get("proxy_rank"),
                "verified_rank": row.get("rank"),
            }
        )
        p_val = _extract_metric(prow, rank_by)
        v_val = _extract_metric(row, rank_by)
        if p_val is not None and v_val is not None:
            comparable.append((lbl, p_val, v_val))

    reversed_pairs: list[list[str]] = []
    if len(comparable) >= 2:
        for i in range(len(comparable)):
            for j in range(i + 1, len(comparable)):
                l1, p1, v1 = comparable[i]
                l2, p2, v2 = comparable[j]
                if _is_better(p1, p2, rank_by) and _is_better(v2, v1, rank_by):
                    reversed_pairs.append([l2, l1])
                elif _is_better(p2, p1, rank_by) and _is_better(v1, v2, rank_by):
                    reversed_pairs.append([l1, l2])
        rank_inversion: bool | None = bool(reversed_pairs)
    else:
        rank_inversion = None

    selected_count = len(result.get("verification_labels") or verified_rows)
    result["calibration_summary"] = {
        "rank_by": rank_by,
        "verified_count": len(ver_by_lbl),
        "selected_count": selected_count,
        "mean_abs_energy_error_pct": round(sum(abs_errs) / len(abs_errs), 2) if abs_errs else None,
        "rank_inversion": rank_inversion,
        "reversed_pairs": reversed_pairs,
        "paired_candidates": paired,
    }
    return result


def complete_ranking(fn: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """Decorator finalizing verified metric provenance, proxy calibration, and ranged intent gating."""

    @wraps(fn)
    def _wrapped(*args: Any, **kwargs: Any) -> dict[str, Any]:
        sig = inspect.signature(fn)
        try:
            bound = sig.bind(*args, **kwargs)
            bound.apply_defaults()
            spec = bound.arguments.get("spec")
            dry_run = bound.arguments.get("dry_run", True)
            confirm = bound.arguments.get("confirm", False)
            store = bound.arguments.get("store")
        except TypeError:
            return _finalize_ranking(fn(*args, **kwargs))

        raw_intent = spec.get("intent_assumptions") if isinstance(spec, dict) else None
        if raw_intent is None:
            return _finalize_ranking(fn(*args, **kwargs))

        clean_spec = {k: v for k, v in spec.items() if k != "intent_assumptions"}
        if type(dry_run) is not bool or type(confirm) is not bool:
            return {
                "operation": "compare_design_options",
                "status": "blocked",
                "stage": "intent_gate",
                "dry_run": dry_run if type(dry_run) is bool else True,
                "issues": ["dry_run and confirm must be strict booleans."],
                "warnings": [],
                "candidates": [],
                "rejected_candidates": [],
                "comparison_table": [],
                "recommended_design": None,
            }
        if not dry_run and not confirm:
            return {
                "operation": "compare_design_options",
                "status": "blocked",
                "stage": "intent_gate",
                "dry_run": False,
                "issues": ["Formal simulation requires confirm=true when dry_run=false."],
                "warnings": [],
                "candidates": [],
                "rejected_candidates": [],
                "comparison_table": [],
                "recommended_design": None,
            }

        from pvsyst_auto.modeling.intent import evaluate_ranged_intent, validate_intent_assumptions
        assumptions, diags = validate_intent_assumptions(raw_intent, spec=clean_spec)
        if diags:
            return {
                "operation": "compare_design_options",
                "status": "blocked",
                "stage": "intent_gate",
                "dry_run": dry_run,
                "issues": [_selector_issue(d.to_issue()) for d in diags],
                "modeling_diagnostics": [d.to_dict() for d in diags],
                "warnings": [],
                "candidates": [],
                "rejected_candidates": [],
                "comparison_table": [],
                "recommended_design": None,
            }

        ws = getattr(store, "workspace", Path("."))

        # On dry_run=False, evaluate zero-CLI planning & proxy sensitivity FIRST so unconfirmed
        # high-impact / winner-flipping assumptions block with ZERO PVsystCLI.exe launches.
        if dry_run is False:
            from pvsyst_auto.workflows._design_plan import plan_design_options
            planned = plan_design_options(store, spec=clean_spec, dry_run=True)
            pre_res = planned["result"]
            pre_rows = pre_res.get("proxy_comparison_table") or []
            if planned["status"] != "ready":
                return {**pre_res, "dry_run": False}
            if not pre_rows:
                return {
                    **pre_res,
                    "status": "blocked",
                    "stage": "intent_gate",
                    "dry_run": False,
                    "issues": [
                        *(pre_res.get("issues") or []),
                        "No proxy candidates were available to evaluate intent_assumptions before formal simulation.",
                    ],
                }
            intent_eval = evaluate_ranged_intent(
                pre_rows,
                assumptions,
                spec=clean_spec,
                workspace=ws,
                rejected_candidates=pre_res.get("rejected_candidates"),
                store=store,
            )
            if not intent_eval["intent_status"]["ready_for_formal_simulation"]:
                unconf = intent_eval["intent_status"]["unconfirmed_blocking_fields"]
                return {
                    **pre_res,
                    "status": "blocked",
                    "stage": "intent_gate",
                    "dry_run": False,
                    "issues": [
                        f"Unconfirmed high-impact or decision-flipping assumptions block formal simulation: {unconf}. "
                        "Confirm these assumptions (confirmed=true) before running dry_run=false."
                    ],
                    "ranged_options": intent_eval["ranged_options"],
                    "decision_flipping_questions": intent_eval["decision_flipping_questions"],
                    "intent_status": intent_eval["intent_status"],
                    "unconfirmed_assumptions": intent_eval["unconfirmed_assumptions"],
                }

        run_bound = sig.bind(*args, **kwargs)
        run_bound.apply_defaults()
        run_bound.arguments["spec"] = clean_spec
        res = _finalize_ranking(fn(*run_bound.args, **run_bound.kwargs))
        if isinstance(res, dict) and res.get("status") not in ("failed",):
            target_rows = res.get("comparison_table") or res.get("proxy_comparison_table") or []
            has_constraint_assump = any(a.field in ("grid_ac_limit_kw", "site_area_m2", "max_budget") for a in assumptions)
            if target_rows or (has_constraint_assump and store is not None):
                intent_eval = evaluate_ranged_intent(
                    target_rows,
                    assumptions,
                    spec=clean_spec,
                    workspace=ws,
                    rejected_candidates=res.get("rejected_candidates"),
                    store=store,
                )
                res["ranged_options"] = intent_eval["ranged_options"]
                res["decision_flipping_questions"] = intent_eval["decision_flipping_questions"]
                res["intent_status"] = intent_eval["intent_status"]
                if intent_eval["unconfirmed_assumptions"]:
                    res["unconfirmed_assumptions"] = intent_eval["unconfirmed_assumptions"]
        return res

    return _wrapped
