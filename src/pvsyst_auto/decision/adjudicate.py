"""Sole comparison verdict, in signed grid kWh or approved settlement minor units."""

from decimal import Context, Decimal, localcontext
from math import isfinite

from ..domain import (
    Adjudication, NeedsVerification, ReceiptBinding, Recommended, Settlement, StudyPlan, Tie, Withheld,
)
from ..domain.values import distinct, finite_number, require
from .study import comparison_state


def _verified_values(plan, receipts, settlement):
    require(type(settlement) is tuple and all(type(item) is Settlement for item in settlement),
            "expected immutable settlements")
    distinct((item.run_id for item in settlement), "settlements", required=False)
    prices = {item.run_id: item.amount_minor for item in settlement}
    if "settlement" in plan.policy.required_evidence:
        return {binding.candidate_id: prices[run_id] for binding in receipts
                if (run_id := binding.receipt.run_id) in prices}
    values = {}
    for binding in receipts:
        grid = next((item for item in binding.receipt.readback.series if item.variable == "E_Grid"), None)
        if grid is not None:
            total = sum(Decimal(str(sample)) for sample in grid.samples)
            require(isfinite(total), "inconsistent_results: grid total overflow")
            values[binding.candidate_id] = total
    return values


def _outcome(plan, state, values, uncertainty):
    reasons = list(state.blockers)
    reasons.extend(f"{hold.code}: {hold.remedy}" for hold in state.holds.holds
                   if "recommend" in hold.prohibited_uses)
    missing = tuple(item.candidate_id for item in state.feasible if item.candidate_id not in values)
    if missing and not state.remaining:
        reasons.append("budget_exhausted")
    if reasons:
        return Withheld(tuple(dict.fromkeys(reasons)))
    if missing:
        return NeedsVerification(missing, state.remaining)
    if len(values) < 2:
        return Withheld(("comparison_reference_required: no verified margin",))
    ranked = sorted(values, key=lambda key: (-values[key], key))
    best = values[ranked[0]]
    gaps = {key: best - values[key] for key in ranked}
    threshold = Decimal(str(uncertainty))
    close = tuple(key for key in ranked if gaps[key] <= threshold)
    if len(close) > 1:
        return Tie(close, uncertainty)
    gap = gaps[ranked[1]]
    margin = gap if type(gap) is int else float(gap)
    return Recommended(ranked[0], plan.policy.scope, margin, holds=state.holds)


def adjudicate(plan: StudyPlan, receipts: tuple[ReceiptBinding, ...], *, settlement: tuple[Settlement, ...],
               uncertainty: float) -> Adjudication:
    """Compare the entire authorized feasible set, never a screened subset."""
    uncertainty = finite_number(uncertainty)
    require(uncertainty >= 0, "negative uncertainty")
    state = comparison_state(plan, receipts)
    with localcontext(Context(prec=680)):
        values = _verified_values(plan, receipts, settlement)
        outcome = _outcome(plan, state, values, uncertainty)
    uses = ("compare", "recommend", "construct", "quote") if type(outcome) is Recommended else ("compare",)
    permitted = tuple(use for use in uses if not state.holds.prohibits(use))
    return Adjudication(plan, receipts, settlement, outcome, uncertainty, permitted, state.holds)
