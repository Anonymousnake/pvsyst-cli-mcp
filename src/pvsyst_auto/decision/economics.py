"""Exact, end-of-year discounted cash flows relative to the cited option."""

from dataclasses import dataclass, replace
from datetime import date
from decimal import ROUND_HALF_UP
from fractions import Fraction

from ..domain import require
from .commercial import resolved, verified_schedule
from .settlement import year_one_minor


_SHARED = ("valuation_date", "discount_rate", "study_years")
_OFFER = ("capital_cost", "incremental_cost", "annual_opex", "currency", "issue_date", "valid_until",
          "offer_status", "degradation")


def _date(value, field):
    try:
        parsed = date.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValueError(f"supply {field} as YYYY-MM-DD") from None
    require(parsed.isoformat() == value, f"supply {field} as YYYY-MM-DD")
    return parsed


def _terms(ledger, candidates):
    shared = {}
    offers = {key: {} for key in candidates}
    for fact in resolved(ledger, _SHARED + _OFFER):
        column = fact.model_column
        target = shared
        if column.startswith("candidate="):
            candidate = column.removeprefix("candidate=")
            require(candidate in offers and fact.field in _OFFER, f"unsupported {fact.field} scope: {column}")
            target = offers[candidate]
        else:
            require(column in ("project", fact.field), f"unsupported {fact.field} scope: {column}")
            require(fact.field != "incremental_cost", "identify the option for incremental_cost")
        require(target.setdefault(fact.field, fact.normalized) == fact.normalized, f"disputed {fact.field}")
    for field in _SHARED:
        require(field in shared, f"supply {field}")
    return shared, offers


@dataclass(frozen=True, slots=True)
class Offer:
    capital: Fraction
    annual_opex: Fraction
    retention: Fraction

    def present_value(self, revenue, discount, years):
        value = -self.capital
        for year in range(1, years + 1):
            value += (revenue - self.annual_opex) / discount ** year
            revenue *= self.retention
        return value


def _offer(shared, specific, valuation, schedule, reference):
    for field in shared.keys() & specific.keys():
        require(shared[field] == specific[field], f"disputed {field}")
    terms = shared | specific
    for field in ("currency", "annual_opex", "degradation", "offer_status", "issue_date", "valid_until"):
        require(field in terms, f"supply {field}")
    require(terms["currency"] == schedule.currency, "match offer and tariff currency")
    require(terms["offer_status"] == "firm", f"supply firm offer instead of {terms['offer_status']}")
    issued = _date(terms["issue_date"], "issue_date")
    expires = _date(terms["valid_until"], "valid_until")
    require(issued <= valuation <= expires, "offer expired or not yet issued at valuation_date")
    scale = 10 ** schedule.minor_digits
    capital = Fraction(str(terms["capital_cost"])) * scale if "capital_cost" in terms else None
    if "incremental_cost" in terms:
        delta = Fraction(str(terms["incremental_cost"])) * scale
        if reference is None:
            require(delta == 0, "reference incremental_cost must be zero")
        else:
            implied = reference.capital + delta
            require(capital is None or capital == implied, "reconcile capital_cost and incremental_cost")
            capital = implied
    require(capital is not None and capital >= 0, "supply nonnegative capital_cost or a supported delta")
    return Offer(capital, Fraction(str(terms["annual_opex"])) * scale, 1 - Fraction(str(terms["degradation"])))


def _incremental(plan, feasible, revenue, schedule, reference):
    require(reference in feasible, "supply a feasible reference_candidate for incremental_npv")
    shared, offers = _terms(plan.policy.ledger, plan.policy.allowed_candidates)
    valuation = _date(shared["valuation_date"], "valuation_date")
    discount = 1 + Fraction(str(shared["discount_rate"]))
    base = _offer(shared, offers[reference], valuation, schedule, None)
    present = {}
    errors = []
    for key in feasible:
        try:
            offer = base if key == reference else _offer(shared, offers[key], valuation, schedule, base)
        except ValueError as error:
            errors.append(f"commercial_terms: {key}: {error}")
            continue
        if key in revenue:
            present[key] = offer.present_value(revenue[key], discount, shared["study_years"])
    if reference not in present:
        return {}, errors
    return {key: value - present[reference] for key, value in present.items()}, errors


def _round_minor(amount):
    whole, remainder = divmod(abs(amount.numerator), amount.denominator)
    rounded = whole + (2 * remainder >= amount.denominator)
    return -rounded if amount < 0 else rounded


def financial_values(plan, feasible, receipts, settlement, objective, reference):
    """Rebuild fractional scores, retaining verified year-one amounts even on a hold."""
    schedule = verified_schedule(plan.policy.ledger, receipts, settlement)
    scale = 10 ** schedule.minor_digits
    prices = {item.run_id: item for item in settlement}
    revenue = {}
    errors = []
    for binding in receipts:
        price = prices.get(binding.receipt.run_id)
        if price is None:
            errors.append(f"commercial_terms: supply verified year-one settlement for {binding.candidate_id}")
            continue
        amount = year_one_minor(binding.receipt, schedule, None)
        require(price.amount_minor == amount.to_integral_value(rounding=ROUND_HALF_UP),
                f"reconcile year-one settlement for {binding.candidate_id}")
        revenue[binding.candidate_id] = Fraction(amount)
    if objective == "year1_revenue":
        return revenue, settlement, scale, errors
    try:
        values, gaps = _incremental(plan, feasible, revenue, schedule, reference)
    except ValueError as error:
        return {}, settlement, scale, errors + [f"commercial_terms: {error}"]
    disclosed = {binding.receipt.run_id: _round_minor(values[binding.candidate_id])
                 for binding in receipts if binding.candidate_id in values}
    enriched = tuple(replace(item, incremental_npv_minor=disclosed.get(item.run_id)) for item in settlement)
    return values, enriched, scale, errors + gaps
