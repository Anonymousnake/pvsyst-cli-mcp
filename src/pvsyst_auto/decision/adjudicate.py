"""One physical completion or a comparison of the verified feasible alternatives."""

from dataclasses import replace
from decimal import Context, Decimal, localcontext
from fractions import Fraction
from math import isfinite

from ..domain import (
    Adjudication, Completed, NeedsVerification, ReceiptBinding, Recommended, Settlement, StudyPlan, Tie, Withheld,
)
from ..domain.values import distinct, finite_number, require
from .commercial import minor_digits
from .economics import financial_values
from .study import comparison_state


def _grid_values(receipts):
    values = {}
    with localcontext(Context(prec=680)):
        for binding in receipts:
            grid = next(item for item in binding.receipt.readback.series if item.variable == "E_Grid")
            total = sum(Decimal(str(sample)) for sample in grid.samples)
            require(isfinite(total), "inconsistent_results: grid total overflow")
            values[binding.candidate_id] = Fraction(total)
    return values


def _rank(policy, holds, values, threshold):
    ranked = sorted(values, key=lambda key: (-values[key], key))
    best = values[ranked[0]]
    basis = values.get(policy.reference_candidate, best)
    threshold = max(threshold, abs(basis) * Fraction(str(policy.relative_tolerance)))
    gaps = {key: best - values[key] for key in ranked}
    close = tuple(key for key in ranked if gaps[key] <= threshold)
    if len(close) > 1:
        return Tie(close, float(threshold)), threshold
    gap = gaps[ranked[1]]
    margin = finite_number(gap) if type(gap) is int else float(gap)
    if margin <= float(threshold):
        return Withheld(("inconsistent_results: indistinguishable comparison precision",)), threshold
    return Recommended(ranked[0], policy.scope, margin, holds=holds), threshold


def _missing(plan, feasible, receipts, settlement):
    paid = {item.run_id for item in settlement if "incremental_npv" not in plan.policy.required_evidence
            or item.incremental_npv_minor is not None}
    verified = {item.candidate_id for item in receipts
                if "settlement" not in plan.policy.required_evidence or item.receipt.run_id in paid}
    return tuple(key for key in feasible if key not in verified)


def _scores(policy, receipts, settlement, load):
    if policy.objective == "E_Grid":
        return _grid_values(receipts), settlement
    paid = {item.run_id for item in settlement}
    priced = tuple(item for item in receipts if item.receipt.run_id in paid)
    if not priced:
        return {}, settlement
    keys = tuple(item.candidate_id for item in priced)
    return financial_values(policy, keys, priced, settlement, load=load)


def _evaluate(plan, state, receipts, settlement, uncertainty, load):
    policy = plan.policy
    feasible = tuple(item.candidate_id for item in state.feasible)
    financial = policy.objective != "E_Grid"
    scale = 10 ** minor_digits(settlement[0].currency) if financial and settlement else 1
    threshold = max(Fraction(str(uncertainty)), Fraction(str(policy.absolute_tolerance)) * scale)
    if len(plan.candidates) == 1:
        require(feasible, "no_feasible_option")
        missing = _missing(plan, feasible, receipts, settlement)
        outcome = NeedsVerification(missing) if missing else Completed(feasible[0])
        return outcome, settlement, threshold
    settlement = tuple(replace(item, incremental_npv_minor=None) for item in settlement)
    if state.blockers:
        return Withheld(state.blockers), settlement, threshold
    error = None
    try:
        values, settlement = _scores(policy, receipts, settlement, load)
    except (ArithmeticError, ValueError) as exc:
        values, error = {}, str(exc)
    missing = _missing(plan, feasible, receipts, settlement)
    if missing:
        return NeedsVerification(missing), settlement, threshold
    if error or len(values) != len(feasible):
        return Withheld((error or "missing settlement for comparison",)), settlement, threshold
    outcome, threshold = _comparison(policy, state.holds, values, threshold)
    return outcome, settlement, threshold


def _comparison(policy, holds, values, threshold):
    conflicts = tuple(hold.code for hold in holds.holds
                      if set(hold.prohibited_uses).intersection(("compare", "recommend")))
    if conflicts or len(values) < 2:
        reasons = tuple(dict.fromkeys(conflicts)) or ("missing comparable second receipt",)
        return Withheld(reasons), threshold
    return _rank(policy, holds, values, threshold)


def adjudicate(plan: StudyPlan, receipts: tuple[ReceiptBinding, ...], *, settlement: tuple[Settlement, ...] = (),
               uncertainty: float = 0.0, load=None) -> Adjudication:
    uncertainty = finite_number(uncertainty)
    require(uncertainty >= 0, "negative uncertainty")
    state = comparison_state(plan, receipts)
    require(type(settlement) is tuple and all(type(item) is Settlement for item in settlement),
            "expected immutable settlements")
    distinct((item.run_id for item in settlement), "settlements", required=False)
    require({item.run_id for item in settlement} <= {item.receipt.run_id for item in receipts}, "unknown settlement run")
    outcome, settlement, threshold = _evaluate(plan, state, receipts, settlement, uncertainty, load)
    return Adjudication(plan, receipts, settlement, outcome, float(threshold), state.holds)
