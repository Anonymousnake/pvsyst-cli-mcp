"""One evidence-gated verdict for execution and independent receiver replay."""
from __future__ import annotations

from copy import deepcopy
from decimal import Decimal
from pathlib import Path

from pvsyst_auto.contracts.decision import Deltas, Ledger, Reason, Request, Row, Study, Verdict
from pvsyst_auto.engineering._decision_economics import price_verified


_WITHHELD = {
    "authorization_missing": "Provide explicit authority for each change and its dependencies.",
    "locked_field_changed": "Restore the locked values and verify the saved design.",
    "grid_unproven": "Supply point-specific active kW approval and native control readback.",
    "grid_conflict": "Reconcile the approved point and active kW limit with the saved control.",
    "history_unbound": "Provide the original verified baseline receipt and its bound inputs.",
    "inconsistent_results": "Reconcile native intervals, annual totals and price calculations.",
    "cost_conflict": "Resolve conflicting quotes, financial terms or hourly tariff coverage.",
    "cost_required": "Supply comparable remaining CAPEX and annual OPEX for base and each trial.",
    "uncertainty_missing": "Document a tolerance and a positive reference in the objective unit.",
    "no_feasible_option": "Obtain a feasible authorized option meeting all hard constraints.",
    "plan_mismatch": "Review and approve the current plan digest before execution.",
    "unsupported_scope": "Restrict the study to supported grid-connected changes.",
    "ac_excess": "Resolve all intervals above the approved active power limit.",
    "unreconciled_launch": "Reconcile the launch journal with process and run records.",
    "evidence_changed": "Restore the approved evidence or approve a new plan.",
}
_PENDING = {
    "baseline_pending": "Verify the exact native baseline before comparing alternatives.",
    "budget_exhausted": "Obtain a new approved budget for outstanding native runs.",
    "challenger_pending": "Verify every outstanding feasible alternative natively.",
    "run_failed": "Resolve failed native runs and provide completed receipts.",
    "required_channel_missing": "Provide complete aligned native intervals and required channels.",
    "preview_only": "Approve the preview digest and execute the frozen plan.",
}


def _difference(value: float, reference: float) -> float:
    return float(Decimal(str(value)) - Decimal(str(reference)))


def _deltas(rows: dict[str, Row], reasons: set[Reason]) -> None:
    base = rows["base"]
    reference = base["native"]
    costs = base["economics"]
    common = ("rows", "step_minutes", "timebase_sha256", "weather_sha256", "point", "register", "limit_kw")
    for row in rows.values():
        native = row["native"]
        if any(native[key] != reference[key] for key in common):
            reasons.add("inconsistent_results")
            continue
        grid = _difference(native["grid_kwh"], reference["grid_kwh"])
        row["deltas"] = Deltas(
            grid_kwh=grid,
            grid_pct=100 * grid / abs(reference["grid_kwh"]) if reference["grid_kwh"] else None,
            capex=None,
            year1_net_benefit=None,
            npv=None,
        )
        price = row["economics"]
        if price and costs and price["pricing"] == costs["pricing"] == "priced":
            row["deltas"].update(
                capex=_difference(price["capex_total"], costs["capex_total"]),
                year1_net_benefit=_difference(price["year1_net_benefit"], costs["year1_net_benefit"]),
                npv=_difference(price["npv"], costs["npv"]),
            )


def _threshold(request: Request, base: Row | None, reasons: set[Reason]) -> Decimal | None:
    pct = request["uncertainty_pct"]
    if request["objective"] == "net_grid_kwh":
        if not base:
            return None
        scale = base["native"]["grid_kwh"]
    else:
        cost = request.get("cost_evidence")
        if not cost:
            return None
        scale = cost["npv_scale_amount"] if cost["scale_basis"] else None
    if not scale or scale <= 0 or pct is None or not request["uncertainty_basis"]:
        reasons.add("uncertainty_missing")
        return None
    return Decimal(str(scale)) * Decimal(str(pct)) / 100


def _resolve(
    verdict: Verdict, reasons: set[Reason], scores: dict[str, Decimal], threshold: Decimal | None,
) -> None:
    ordered = sorted(scores.values(), reverse=True)
    if len(ordered) >= 2:
        verdict["margin"] = float(ordered[0] - ordered[1])
    for code, instruction in {**_WITHHELD, **_PENDING}.items():
        if code in reasons:
            verdict["reason_codes"].append(code)
            verdict["required_evidence"].append(instruction)
    if verdict["reason_codes"]:
        verdict["status"] = "withheld" if reasons.intersection(_WITHHELD) else "needs_verification"
        return
    close = [label for label, value in scores.items() if ordered[0] - value <= threshold]
    if len(close) > 1:
        verdict.update(status="tie", tied_ids=close, reason_codes=["within_uncertainty"])
        verdict["required_evidence"] = ["Obtain narrower independent evidence or approve a new objective."]
        return
    verdict.update(status="recommended", selected_id=close[0])
    verdict["reason_codes"] = ["verified_separation" if len(scores) > 1 else "only_feasible"]
    verdict["scope"] = "physical_only" if verdict["unit"] == "kWh" else "economic"


def adjudicate(*, study: Study, csv_paths: dict[str, Path]) -> Ledger:
    """Recompute the ledger from a controller study, ignoring any prior prices and deltas."""
    study = deepcopy(study)
    plan = study["plan"]
    request = plan["request"]
    reasons = set(study["blockers"])
    verified = {}
    excluded = set()
    for row in study["candidates"]:
        label = row["candidate_id"]
        row.update(economics=None, deltas=None)
        reasons.update(row["reason_codes"])
        if row["state"] in ("verified_eligible", "verified_ineligible"):
            native = row["native"]
            if not native or native["rows"] not in (8760, 8784) or native["step_minutes"] != 60:
                reasons.add("required_channel_missing")
            else:
                verified[label] = row
        elif row["state"] == "infeasible":
            excluded.add(label)
        elif row["state"] == "failed":
            reasons.add("run_failed")
    if study["phase"] == "preview":
        reasons.add("preview_only")
    order = plan["order"]
    pending = set(order) - verified.keys() - excluded
    eligible = {label for label, row in verified.items() if row["state"] == "verified_eligible"}
    if not eligible and not pending:
        reasons.add("no_feasible_option")
    if "base" not in verified:
        pending.add("base")
        reasons.add("baseline_pending")
    if pending - {"base"}:
        reasons.add("challenger_pending")
    reasons.discard("budget_exhausted")
    if pending and study["usage"]["remaining"] == 0:
        reasons.add("budget_exhausted")
    pending.update(price_verified(request, verified, csv_paths, reasons))
    if "base" in verified:
        _deltas(verified, reasons)
    economic = request["objective"] == "incremental_npv"
    threshold = _threshold(request, verified.get("base"), reasons)
    scores = {}
    for label in order:
        if label in eligible:
            row = verified[label]
            value = (row["deltas"] or {}).get("npv") if economic else row["native"]["grid_kwh"]
            if value is not None:
                scores[label] = Decimal(str(value))
    verdict = Verdict(
        status="withheld",
        selected_id=None,
        tied_ids=[],
        pending_ids=[key for key in order if key in pending],
        reason_codes=[],
        required_evidence=[],
        scope="diagnostic",
        margin=None,
        threshold=float(threshold) if threshold is not None else None,
        unit="currency" if economic else "kWh",
    )
    _resolve(verdict, reasons, scores, threshold)
    detail = verdict["selected_id"] or ", ".join(verdict["tied_ids"]) or verdict["reason_codes"][0]
    summary = f"{request['objective']} ({verdict['scope']}): {verdict['status']} — {detail}."
    return Ledger(schema="decision.v1", study=study, verdict=verdict, summary=summary)
