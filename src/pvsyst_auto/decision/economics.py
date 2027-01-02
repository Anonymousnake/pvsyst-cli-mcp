"""Year-end discounted cash flows for single plants and comparable alternatives."""

from dataclasses import asdict, dataclass, field, replace
from decimal import ROUND_HALF_UP
from fractions import Fraction
from math import fsum, isfinite

from .. import domain
from ..domain import require
from ..domain.values import finite_number
from .commercial import minor_digits, pricing_schedule, resolved, site_offset, verified_schedule
from .diagnostics import _useful_energy_kwh
from .settlement import MissingRate, has_native_self_consumption, year_one_minor


def _exact(number):
    return Fraction(str(number))


def _round_minor(amount):
    whole, remainder = divmod(abs(amount.numerator), amount.denominator)
    rounded = whole + (2 * remainder >= amount.denominator)
    return -rounded if amount < 0 else rounded


def _flows(capital, annual, revenue, terms):
    """Keep investment at t=0. Apply degradation and escalation from year two."""
    yield 0, 0, 0, -capital, -capital
    discount = 1 + _exact(terms.discount_rate)
    revenue_factor = (1 - _exact(terms.degradation)) * (1 + _exact(terms.tariff_escalation))
    opex_factor = 1 + _exact(terms.opex_escalation)
    for year in range(1, terms.study_years + 1):
        net = revenue - annual
        yield year, revenue, annual, net, net / discount ** year
        revenue *= revenue_factor
        annual *= opex_factor


@dataclass(slots=True)
class _Estimate:
    currency: str
    assumptions: dict
    status: str = "incomplete"
    capex: float | None = None
    annual_opex: float | None = None
    year1_revenue: float | None = None
    year1_net_cashflow: float | None = None
    simple_payback_years: float | None = None
    npv: float | None = None
    irr_pct: float | None = None
    lcoe: float | None = None
    cashflows: list[dict] = field(default_factory=list)
    defaults: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _project_irr(flows, warnings):
    signs = [amount > 0 for amount in flows if amount]
    changes = sum(a != b for a, b in zip(signs, signs[1:]))
    if changes != 1:
        warnings.append("现金流多次变号，IRR 可能有多个根" if changes else "现金流未变号，IRR 无唯一有效解")
        return None
    if sum(flows) == 0:
        return 0.0
    amounts = [float(value) for value in flows]

    def npv(rate):
        factor = 1 + rate
        value = 0.0
        for year, amount in enumerate(amounts):
            value += amount / factor ** year
        return value

    low = -1 + 1e-12
    high = 1.0
    low_value = npv(low)
    high_value = npv(high)
    while low_value * high_value > 0 and isfinite(high):
        high *= 2
        high_value = npv(high)
    if not isfinite(high) or low_value * high_value > 0:
        warnings.append("IRR 超出可计算范围")
        return None
    for _ in range(100):
        middle = (low + high) / 2
        value = npv(middle)
        if value == 0:
            return round(middle * 100, 12)
        if low_value * value <= 0:
            high, high_value = middle, value
        else:
            low, low_value = middle, value
    return round(((low + high) / 2) * 100, 12)


def _lcoe(receipt, capital, annual, pricing, scale):
    channels = ("E_Grid", "EDirUse", "EBatDis", "CL_InvB", "E_User", "EFrGrid", "E_Miss")
    totals = {s.variable: fsum(s.samples) for s in receipt.readback.series if s.variable in channels}
    energy = _useful_energy_kwh(totals)
    if energy is None or energy <= 0:
        return None
    discount = 1 + _exact(pricing.discount_rate)
    decline = 1 - _exact(pricing.degradation)
    discounted_kwh = sum(_exact(energy) * decline ** (year - 1) / discount ** year
                         for year in range(1, pricing.study_years + 1))
    costs = _exact(capital)
    operating = _exact(annual)
    escalation = 1 + _exact(pricing.opex_escalation)
    costs += sum(operating * escalation ** (year - 1) / discount ** year
                 for year in range(1, pricing.study_years + 1))
    return float(costs / scale / discounted_kwh)


def _cashflows(result: _Estimate, capital, annual, revenue, pricing, scale):
    def money(value):
        return _round_minor(value) / scale

    present = 0
    flows = []
    for year, income, cost, net, discounted in _flows(capital, annual, revenue, pricing):
        flows.append(net)
        present += discounted
        result.cashflows.append(dict(year=year, revenue=money(income), opex=money(cost),
                                     net_cashflow=money(net), discounted_cashflow=money(discounted)))
    result.npv = money(present)
    result.irr_pct = _project_irr(flows, result.warnings)
    if revenue > annual:
        result.simple_payback_years = float(capital / (revenue - annual))


def _investment(result: _Estimate, pricing, dc_kwp, scale):
    capital = annual = None
    if pricing.capex is not None:
        capital = _exact(pricing.capex) * scale
        if pricing.cost_per_w is not None:
            result.warnings.append("已采用 capex，忽略重复提供的 cost_per_w")
    elif pricing.cost_per_w is not None:
        require(finite_number(dc_kwp) > 0, "cost_per_w requires positive dc_kwp")
        capital = _exact(dc_kwp) * 1000 * _exact(pricing.cost_per_w) * scale
    else:
        result.warnings.append("缺少投资额 capex 或单位造价 cost_per_w")
    if pricing.annual_opex is not None:
        annual = _exact(pricing.annual_opex) * scale
    elif capital is not None:
        annual = capital / 100
        result.defaults.append("annual_opex = capex × 1%")
    if capital is not None:
        result.capex = _round_minor(capital) / scale
    if annual is not None:
        result.annual_opex = _round_minor(annual) / scale
    return capital, annual


def _settlement_mode(receipt, pricing, load, warnings):
    wants_self_use = (pricing.mode in ("self_use", "self_consumption") or pricing.import_rate is not None
                      or pricing.demand_rate_per_kw is not None
                      or any(p.import_rate is not None for p in pricing.periods))
    if has_native_self_consumption(receipt):
        if wants_self_use:
            return True, None, False
        warnings.append("原生光储/自用仿真已计入厂内自发自用，当前 mode=export 且未提供 import_rate，仅按余电上网 E_Grid 计费；"
                        "如需计入自用节省电费，请提供 import_rate 或设置 mode=self_use。")
        return False, None, True
    if load is None and (pricing.demand_rate_per_kw is not None or pricing.mode in ("self_use", "self_consumption")):
        warnings.append("缺少自用或需量计费所需的负荷曲线 load")
        return None
    if load is not None and not wants_self_use:
        warnings.append("全额上网按售电价计算，未使用负荷曲线")
        return False, None, False
    return False, load, False


def calculate_economics(
    receipt: domain.NativeReceipt,
    pricing: domain.PricingSpec,
    *,
    dc_kwp: float,
    load: domain.LoadSeries | None = None,
) -> dict[str, object]:
    """Return available metrics in major currency units even with partial inputs."""
    result = _Estimate(pricing.currency, asdict(pricing))
    scale = 10 ** minor_digits(pricing.currency)
    try:
        capital, annual = _investment(result, pricing, dc_kwp, scale)
        if capital is not None:
            result.lcoe = _lcoe(receipt, capital, annual, pricing, scale)
            if result.lcoe is None:
                local = any(s.variable in ("EDirUse", "EBatDis", "E_User") for s in receipt.readback.series)
                basis = "有效发电量" if local else "净并网电量"
                result.warnings.append(f"缺少正的{basis}，无法计算 LCOE")
        mode = _settlement_mode(receipt, pricing, load, result.warnings)
        if mode is None:
            return asdict(result)
        use_native, effective_load, export_only_native = mode
        offset = site_offset(receipt.execution.model.spec.ledger)
        result.assumptions.update(utc_offset_minutes=offset, self_consumption=use_native or effective_load is not None)
        if use_native:
            result.assumptions["native_self_consumption"] = True
        if export_only_native:
            result.assumptions["export_only_on_native_self_use"] = True
        schedule = pricing_schedule(pricing, offset)
        revenue = Fraction(year_one_minor(receipt, schedule, effective_load, native_self_use=use_native))
        result.year1_revenue = _round_minor(revenue) / scale
        if annual is not None:
            result.year1_net_cashflow = _round_minor(revenue - annual) / scale
        if capital is not None:
            _cashflows(result, capital, annual, revenue, pricing, scale)
            result.status = "estimated" if result.defaults else "calculated"
    except MissingRate as error:
        result.warnings.append(f"缺少电价 {error}")
    except (ValueError, ArithmeticError) as error:
        result.status = "error"
        result.warnings.append(str(error))
    return asdict(result)


_SHARED = ("discount_rate", "study_years")
_COSTS = ("capital_cost", "incremental_cost", "annual_opex", "incremental_opex", "currency",
          "degradation", "tariff_escalation", "opex_escalation")


def investment_column(fact, scope, candidates):
    column = fact.model_column
    if column.startswith("candidate="):
        candidate = column.removeprefix("candidate=")
        require(candidate in candidates and fact.field in _COSTS, f"unsupported {fact.field} scope")
        return candidate
    require(column in ("project", scope, fact.field), f"unsupported {fact.field} scope")
    require(fact.field not in ("incremental_cost", "incremental_opex"), f"identify the option for {fact.field}")
    return None


def _terms(policy, feasible):
    shared = {}
    specific = {key: {} for key in feasible}
    excluded = set(policy.candidate_ids) - set(feasible)
    for fact in resolved(policy.ledger, _SHARED + _COSTS, excluded=excluded):
        candidate = investment_column(fact, policy.scope, specific)
        target = shared if candidate is None else specific[candidate]
        require(target.setdefault(fact.field, fact.normalized) == fact.normalized, f"disputed {fact.field}")
    return {key: shared | terms for key, terms in specific.items()}


@dataclass(frozen=True, slots=True)
class _Cost:
    amount: Fraction
    whole: bool


def _cost(terms, name, delta_name, scale, reference, *, absolute):
    total = _exact(terms[name]) * scale if name in terms else None
    delta = _exact(terms[delta_name]) * scale if delta_name in terms else None
    if absolute:
        require(total is not None, f"absolute NPV requires {name}")
        return _Cost(total, True)
    if reference is None:
        require(delta in (None, 0), f"nonzero reference {delta_name}")
        require(total is not None or delta == 0, f"supply reference {name} or {delta_name}")
        return _Cost(total if total is not None else delta, total is not None)
    require(total is None or reference.whole, f"cannot compare full {name} with reference delta")
    if delta is not None:
        implied = reference.amount + delta
        require(total is None or total == implied, f"reconcile {name} and {delta_name}")
        total = implied
    require(total is not None and (not reference.whole or total >= 0), f"invalid or missing {name}")
    return _Cost(total, reference.whole)


def _present_values(policy, feasible, revenues, currency, scale):
    terms = _terms(policy, feasible)
    absolute = policy.objective == "npv"
    reference = policy.reference_candidate
    if not absolute:
        require(reference in feasible, "incremental_npv requires a feasible reference_candidate")
    base_capital = base_annual = None
    present = {}
    for key in sorted(feasible, key=lambda name: name != reference):
        row = terms[key]
        require(row.get("currency", currency) == currency, "investment currency mismatch")
        capital = _cost(row, "capital_cost", "incremental_cost", scale, base_capital, absolute=absolute)
        annual = _cost(row, "annual_opex", "incremental_opex", scale, base_annual, absolute=absolute)
        if key == reference:
            base_capital, base_annual = capital, annual
        pricing = domain.PricingSpec(**{field: row[field] for field in
                                      (*_SHARED, "degradation", "tariff_escalation", "opex_escalation") if field in row})
        flows = _flows(capital.amount, annual.amount, revenues[key], pricing)
        present[key] = sum(discounted for *_, discounted in flows)
    return present


def financial_values(policy, feasible, receipts, settlement, *, load=None):
    """Keep unshifted minor-unit present values for both ranking and relative tolerance."""
    prices = {item.run_id: item.amount_minor for item in settlement}
    currency = settlement[0].currency
    scale = 10 ** minor_digits(currency)
    revenues = {}
    schedule = verified_schedule(policy.ledger, receipts, settlement, load=load) if policy.ledger.tariffs else None
    for binding in receipts:
        amount = prices[binding.receipt.run_id]
        if schedule is not None:
            exact = year_one_minor(binding.receipt, schedule, load)
            require(amount == exact.to_integral_value(rounding=ROUND_HALF_UP), "year-one settlement mismatch")
            amount = Fraction(exact)
        revenues[binding.candidate_id] = amount
    if policy.objective == "year1_revenue":
        return revenues, settlement
    present = _present_values(policy, feasible, revenues, currency, scale)
    if "incremental_npv" in policy.required_evidence:
        require(policy.reference_candidate in present, "missing incremental NPV reference")
        reference = present[policy.reference_candidate]
        deltas = {item.receipt.run_id: _round_minor(present[item.candidate_id] - reference) for item in receipts}
        settlement = tuple(replace(item, incremental_npv_minor=deltas[item.run_id]) for item in settlement)
    return present, settlement
