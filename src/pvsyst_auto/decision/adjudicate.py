"""Sole comparison verdict, using exact scores before disclosure rounding."""

from dataclasses import replace
from decimal import Context, Decimal, localcontext
from fractions import Fraction
from math import isfinite

from ..domain import (
    Adjudication, NeedsVerification, ReceiptBinding, Recommended, Settlement, StudyPlan, Tie, Withheld,
    effective_permitted_uses, review_lineage_compatible,
)
from ..domain.values import distinct, finite_number, require
from .commercial import resolved
from .economics import financial_values
from .study import comparison_state


def _grid_values(receipts):
    values = {}
    for binding in receipts:
        grid = next((item for item in binding.receipt.readback.series if item.variable == "E_Grid"), None)
        if grid is not None:
            total = sum(Decimal(str(sample)) for sample in grid.samples)
            require(isfinite(total), "inconsistent_results: grid total overflow")
            values[binding.candidate_id] = Fraction(total)
    return values


def _declared_terms(policy):
    """Keep each candidate list intact so independent approvals must agree on its membership."""
    fields = ("objective", "reference_candidate", "absolute_tolerance", "relative_tolerance")
    named = set()
    for fact in resolved(policy.ledger, (*fields, "candidate")):
        if fact.field == "candidate":
            require(fact.model_column == "candidate=" + fact.normalized, "identify the signed candidate")
            named.add(fact.normalized)
            continue
        require(fact.model_column in ("project", policy.scope, fact.field), f"supply project-wide {fact.field}")
        yield fact.field, fact.normalized
    if named:
        yield "candidates", frozenset(named)
    for grant in policy.ledger.active_grants:
        if grant.disposition != "grant" or grant.project_id != policy.scope:
            continue
        for field in fields:
            value = getattr(grant, field)
            if value is not None:
                yield field, value
        if grant.candidates:
            yield "candidates", frozenset(grant.candidates)


def _owner_terms(plan, feasible):
    terms = {}
    for field, value in _declared_terms(plan.policy):
        require(terms.setdefault(field, value) == value, f"disputed {field}")
    named = terms.pop("candidates", None)
    require(not named or named == set(plan.policy.allowed_candidates), "reconcile authorized candidate set")
    required = plan.policy.required_evidence
    expected = "year1_revenue" if "settlement" in required else "E_Grid"
    if "incremental_npv" in required:
        expected = "incremental_npv"
    if named or terms or expected == "incremental_npv":
        require(terms.get("objective") == expected, "bind the approved objective to required_evidence")
    require("reference_candidate" not in terms or terms["reference_candidate"] in feasible,
            "supply an authorized feasible reference_candidate")
    return terms


def _scores(plan, feasible, receipts, settlement, terms, *, load=None):
    objective = terms.get("objective")
    if objective in ("incremental_npv", "year1_revenue"):
        return financial_values(plan, feasible, receipts, settlement, objective, terms.get("reference_candidate"),
                                load=load)
    if "settlement" in plan.policy.required_evidence:
        prices = {item.run_id: item.amount_minor for item in settlement}
        values = {binding.candidate_id: prices[run_id] for binding in receipts
                  if (run_id := binding.receipt.run_id) in prices}
        return values, settlement, 1, []
    return _grid_values(receipts), settlement, 1, []


def _uncertainty(terms, values, scale, requested):
    threshold = max(Fraction(str(requested)), Fraction(str(terms.get("absolute_tolerance", 0))) * scale)
    if not values or not terms.get("relative_tolerance"):
        return threshold
    reference = terms.get("reference_candidate")
    basis = values.get(reference) if reference else max(values.values())
    if basis is None:
        return threshold
    return max(threshold, abs(basis) * Fraction(str(terms["relative_tolerance"])))


def _outcome(plan, state, values, threshold, errors):
    reasons = list(state.blockers)
    reasons.extend(f"{hold.code}: {hold.remedy}" for hold in state.holds.holds
                   if "recommend" in hold.prohibited_uses)
    reasons.extend(errors)
    policy = plan.policy
    assurance = policy.ledger.assurance_level
    if assurance == "operator_interpreted" or (
            assurance == "independently_reviewed" and "recommend" not in policy.reviewed_uses):
        reasons.append("independent_review_required")
    if "recommend" not in policy.granted_uses:
        reasons.append("recommendation_authority_required")
    missing = tuple(item.candidate_id for item in state.feasible if item.candidate_id not in values)
    if missing and not state.remaining and not errors:
        reasons.append("budget_exhausted")
    if reasons:
        return Withheld(tuple(dict.fromkeys(reasons)))
    if missing:
        return NeedsVerification(missing, state.remaining)
    if len(values) < 2:
        return Withheld(("comparison_reference_required: no verified margin",))
    return _rank(plan.policy.scope, state.holds, values, threshold)


def _rank(scope, holds, values, threshold):
    ranked = sorted(values, key=lambda key: (-values[key], key))
    best = values[ranked[0]]
    gaps = {key: best - values[key] for key in ranked}
    close = tuple(key for key in ranked if gaps[key] <= threshold)
    if len(close) > 1:
        return Tie(close, float(threshold))
    gap = gaps[ranked[1]]
    margin = gap if type(gap) is int else float(gap)
    if margin <= float(threshold):
        return Withheld(("comparison_precision: margin indistinguishable from uncertainty",))
    return Recommended(ranked[0], scope, margin, holds=holds)


def _evaluate(plan, state, receipts, settlement, uncertainty, *, load=None):
    settlement = tuple(replace(item, incremental_npv_minor=None) if item.incremental_npv_minor is not None else item
                       for item in settlement)
    feasible = tuple(item.candidate_id for item in state.feasible)
    with localcontext(Context(prec=680)):
        try:
            terms = _owner_terms(plan, feasible)
        except ValueError:
            terms, values, scale, errors = {}, {}, 1, ["comparison_terms"]
        else:
            try:
                values, settlement, scale, errors = _scores(plan, feasible, receipts, settlement, terms, load=load)
            except (ValueError, OverflowError):
                if terms.get("objective") not in ("incremental_npv", "year1_revenue"):
                    raise
                values, scale, errors = {}, 1, ["commercial_terms"]
        threshold = _uncertainty(terms, values, scale, uncertainty)
        outcome = _outcome(plan, state, values, threshold, errors)
    return outcome, settlement, float(threshold)


def adjudicate(plan: StudyPlan, receipts: tuple[ReceiptBinding, ...], *, settlement: tuple[Settlement, ...],
               uncertainty: float, load=None) -> Adjudication:
    """Compare the entire authorized feasible set, never a screened subset."""
    uncertainty = finite_number(uncertainty)
    require(uncertainty >= 0, "negative uncertainty")
    state = comparison_state(plan, receipts)
    require(type(settlement) is tuple and all(type(item) is Settlement for item in settlement),
            "expected immutable settlements")
    distinct((item.run_id for item in settlement), "settlements", required=False)
    outcome, settlement, threshold = _evaluate(plan, state, receipts, settlement, uncertainty, load=load)
    policy = plan.policy
    permitted = effective_permitted_uses(outcome, policy.granted_uses, state.holds, policy.ledger.assurance_level,
                                         policy.reviewed_uses, policy.accountable_uses)
    return Adjudication(plan, receipts, settlement, outcome, threshold, permitted, state.holds)


def re_adjudicate_with_review(adjudication: Adjudication, reviewed_plan: StudyPlan, *, load=None) -> Adjudication:
    """Reassess the same verified runs and restrictions after a review-only change."""
    require(type(adjudication) is Adjudication and type(reviewed_plan) is StudyPlan, "expected decision and plan")
    require(review_lineage_compatible(adjudication.plan, reviewed_plan), "incompatible review lineage")
    state = comparison_state(reviewed_plan, adjudication.receipts, prior_holds=adjudication.holds)
    outcome, settlement, threshold = _evaluate(reviewed_plan, state, adjudication.receipts,
                                               adjudication.settlement, adjudication.uncertainty, load=load)
    require(settlement == adjudication.settlement and threshold == adjudication.uncertainty,
            "review changed settlement or uncertainty")
    return adjudication.with_review(reviewed_plan, outcome)
