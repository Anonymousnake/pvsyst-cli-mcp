"""Exact, end-of-year discounted cash flows relative to the cited option."""

from dataclasses import dataclass, replace
from datetime import date
from decimal import ROUND_HALF_UP
from fractions import Fraction

from ..domain import require
from .commercial import resolved, verified_schedule
from .settlement import year_one_minor


_SHARED = ("valuation_date", "discount_rate", "study_years")
_REQUIRED_QUOTE = ("offer_status", "issue_date", "valid_until")
_QUOTE_VALIDITY = (*_REQUIRED_QUOTE, "effective_date")
_OFFER = ("capital_cost", "incremental_cost", "annual_opex", "incremental_opex", "currency", "quote_id",
          *_QUOTE_VALIDITY, "degradation", "tariff_escalation", "opex_escalation")


def _date(value, field):
    try:
        parsed = date.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValueError(f"supply {field} as YYYY-MM-DD") from None
    require(parsed.isoformat() == value, f"supply {field} as YYYY-MM-DD")
    return parsed


def investment_column(fact, scope, candidates):
    """Resolve a shared or option-specific investment term before merging offers."""
    column = fact.model_column
    if column.startswith("candidate="):
        candidate = column.removeprefix("candidate=")
        require(candidate in candidates and fact.field in _OFFER, f"unsupported {fact.field} scope: {column}")
        return candidate
    require(column in ("project", scope, fact.field), f"unsupported {fact.field} scope: {column}")
    require(fact.field not in ("incremental_cost", "incremental_opex"), f"identify the option for {fact.field}")
    return None


def _terms(ledger, candidates):
    shared = {}
    offers = {key: {} for key in candidates}
    for fact in resolved(ledger, _SHARED + _OFFER):
        candidate = investment_column(fact, ledger.scope, offers)
        target = shared if candidate is None else offers[candidate]
        require(target.setdefault(fact.field, fact.normalized) == fact.normalized, f"disputed {fact.field}")
    for field in _SHARED:
        require(field in shared, f"supply {field}")
    return shared, offers


@dataclass(frozen=True, slots=True)
class Offer:
    capital: Fraction
    annual_opex: Fraction
    revenue_factor: Fraction
    opex_factor: Fraction
    capital_is_whole: bool = True
    opex_is_whole: bool = True

    def present_value(self, revenue, discount, years):
        value = -self.capital
        running_cost = self.annual_opex
        for year in range(1, years + 1):
            value += (revenue - running_cost) / discount ** year
            revenue *= self.revenue_factor
            running_cost *= self.opex_factor
        return value


def _whole_amount(terms, whole, incremental, scale, baseline, *, baseline_is_whole=True):
    amount = Fraction(str(terms[whole])) * scale if whole in terms else None
    if incremental in terms:
        delta = Fraction(str(terms[incremental])) * scale
        if baseline is None:
            require(delta == 0, f"reference {incremental} must be zero")
            if amount is None:
                amount = delta
        else:
            implied = baseline + delta
            require(amount is None or amount == implied, f"reconcile {whole} and {incremental}")
            amount = implied
    whole_basis = whole in terms or baseline_is_whole
    require(amount is not None and (not whole_basis or amount >= 0), f"supply nonnegative {whole} or a supported delta")
    return amount


def _validate_quote(terms, valuation):
    for field in _REQUIRED_QUOTE:
        require(field in terms, f"supply {field}")
    require(terms["offer_status"] == "firm", f"supply firm offer instead of {terms['offer_status']}")
    issued = _date(terms["issue_date"], "issue_date")
    expires = _date(terms["valid_until"], "valid_until")
    require(issued <= valuation <= expires, "offer expired or not yet issued at valuation_date")
    if "effective_date" in terms:
        effective = _date(terms["effective_date"], "effective_date")
        require(effective <= valuation, "offer not effective at valuation_date")


def _offer(shared, specific, valuation, schedule, reference):
    for field in shared.keys() & specific.keys():
        require(shared[field] == specific[field], f"disputed {field}")
    terms = shared | specific
    scale = 10 ** schedule.minor_digits
    whole_capital = reference is not None and reference.capital_is_whole
    whole_opex = reference is not None and reference.opex_is_whole
    capital = _whole_amount(terms, "capital_cost", "incremental_cost", scale,
                            reference.capital if reference else None, baseline_is_whole=whole_capital)
    annual = _whole_amount(terms, "annual_opex", "incremental_opex", scale,
                           reference.annual_opex if reference else None, baseline_is_whole=whole_opex)
    retained = reference is None and capital == 0
    if retained and annual == 0:
        terms.setdefault("currency", schedule.currency)
    require("currency" in terms, "supply currency")
    require(terms["currency"] == schedule.currency, "match offer and tariff currency")
    require("degradation" in terms, "supply degradation")
    if not retained or any(field in terms for field in _QUOTE_VALIDITY):
        _validate_quote(terms, valuation)
    retention = 1 - Fraction(str(terms["degradation"]))
    revenue_factor = retention * (1 + Fraction(str(terms.get("tariff_escalation", 0))))
    return Offer(capital, annual, revenue_factor, 1 + Fraction(str(terms.get("opex_escalation", 0))),
                 capital_is_whole=whole_capital or "capital_cost" in terms,
                 opex_is_whole=whole_opex or "annual_opex" in terms)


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


def financial_values(plan, feasible, receipts, settlement, objective, reference, *, load=None):
    """Rebuild fractional scores, retaining verified year-one amounts even on a hold."""
    schedule = verified_schedule(plan.policy.ledger, receipts, settlement, load=load)
    scale = 10 ** schedule.minor_digits
    prices = {item.run_id: item for item in settlement}
    revenue = {}
    errors = []
    for binding in receipts:
        price = prices.get(binding.receipt.run_id)
        if price is None:
            errors.append(f"commercial_terms: supply verified year-one settlement for {binding.candidate_id}")
            continue
        amount = year_one_minor(binding.receipt, schedule, load)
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
