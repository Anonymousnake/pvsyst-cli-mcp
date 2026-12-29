"""Comparable remaining costs for native decision runs only."""
from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from pvsyst_auto.contracts.decision import CostEvidence, Economics, Financial, Reason, Request, Row
from pvsyst_auto.engineering._economics_monthly_risk import _validate_financial, _validate_tariff
from pvsyst_auto.engineering.economics import _settle_csv_year1, evaluate_economics


def check_terms(*, request: Request) -> list[Reason]:
    """Check business evidence before the controller spends any native starts."""
    reasons: list[Reason] = []
    cost = request.get("cost_evidence")
    economic = request["objective"] == "incremental_npv"
    required = {"base", *(trial["candidate_id"] for trial in request["authorized_variables"])}
    quoted = set()
    if cost:
        quoted = {quote["candidate_id"] for quote in cost["quotes"]}
        tariff = cost["tariff"]
        conflict = bool(quoted - required) or len(quoted) != len(cost["quotes"])
        try:
            _validate_financial(cost["financial"])
            _validate_tariff(tariff)
        except ValueError:
            conflict = True
        if "tou_schedule" in tariff:
            hours = [hour for period in tariff["tou_schedule"] for hour in period["hours"]]
            if tariff["mode"] != "tou" or sorted(hours) != list(range(24)):
                conflict = True
        if conflict:
            reasons.append("cost_conflict")
    if economic and required - quoted:
        reasons.append("cost_required")
    missing_scale = economic and cost and (not cost["npv_scale_amount"] or not cost["scale_basis"])
    if request["uncertainty_pct"] is None or not request["uncertainty_basis"] or missing_scale:
        reasons.append("uncertainty_missing")
    return reasons


def _cashflows(case: dict, financial: Financial, gross_benefit: float) -> tuple[float, float]:
    """Project the evaluator's unrounded interval benefit under the frozen escalation terms."""
    rates = {key: Decimal(str(value)) / 100 for key, value in financial.items() if key.endswith("_pct")}
    revenue = Decimal(str(gross_benefit)) * (1 - rates["first_year_degradation_pct"])
    opex = Decimal(str(case["annual_opex"]))
    year_one = revenue - opex
    npv = -Decimal(str(case["capex_total"]))
    for year in range(1, financial["project_life_years"] + 1):
        npv += (revenue - opex) / (1 + rates["discount_rate_pct"]) ** year
        revenue *= (1 - rates["annual_degradation_pct"]) * (1 + rates["tariff_escalation_pct"])
        opex *= 1 + rates["opex_escalation_pct"]
    return float(year_one), float(npv)


def _settle(cases: list[dict], cost: CostEvidence, rows: dict[str, Row]) -> dict[str, Economics]:
    """Reconcile full precision against the evaluator, which publishes cents only."""
    financial = cost["financial"]
    result = evaluate_economics(
        scenarios=cases, financial=financial, tariff=cost["tariff"], rank_by="npv",
        include_cashflow_schedule=False,
    )
    tariff = _validate_tariff(cost["tariff"])
    prices = {}
    for case, item in zip(cases, result["scenarios"], strict=True):
        label = case["label"]
        if item["evaluation_scope"] != "annual_projection":
            continue
        native = rows[label]["native"]
        interval = _settle_csv_year1(case["csv_path"], tariff)
        year_one, npv = _cashflows(case, financial, interval["year1_gross_benefit"])
        amounts = item["financials"]
        if (
            item["label"] != label
            or item["settlement"]["rows"] != native["rows"]
            or item["settlement"]["step_minutes"] != native["step_minutes"]
            or abs(item["net_grid_energy_kwh"] - native["grid_kwh"]) > 0.005 + 1e-9
            or abs(year_one - amounts["year1_net_benefit"]) > 0.01 + 1e-9
            or abs(npv - amounts["npv"]) > 0.01 + 1e-9
        ):
            raise ValueError("Interval evidence does not reconcile with the annual projection")
        prices[label] = Economics(
            pricing="priced",
            currency=result["currency"],
            capex_total=case["capex_total"],
            annual_opex=case["annual_opex"],
            year1_net_benefit=year_one,
            npv=npv,
        )
    return prices


def price_verified(
    request: Request, rows: dict[str, Row], csv_paths: dict[str, Path], reasons: set[Reason],
) -> set[str]:
    """Attach only comparable prices; return IDs still missing interval proof."""
    cost = request.get("cost_evidence")
    quotes = {quote["candidate_id"]: quote for quote in cost["quotes"]} if cost else {}
    missing = set()
    prices = {}
    if not cost or any(label not in quotes for label in rows):
        if request["objective"] == "incremental_npv":
            reasons.add("cost_required")
    elif "cost_conflict" not in reasons:
        if "base" not in rows:
            return missing
        cases = []
        for label, row in rows.items():
            path = csv_paths.get(label)
            if not path or not path.is_file():
                missing.add(label)
                continue
            quote = quotes[label]
            case = dict(
                label=label,
                csv_path=path,
                installed_dc_kw=row["native"]["dc_kwp"],
                capex_total=quote["capex_total"],
                annual_opex=quote["annual_opex"],
            )
            if label != "base":
                case["compare_to"] = "base"
            cases.append(case)
        if not missing:
            try:
                prices = _settle(cases, cost, rows)
            except FileNotFoundError:
                reasons.add("evidence_changed")
                return missing
            except ValueError:
                reasons.add("inconsistent_results")
            else:
                missing = rows.keys() - prices.keys()
    if missing:
        reasons.add("required_channel_missing")
        return missing
    conflict = bool(reasons & {"cost_conflict", "inconsistent_results"})
    for label, row in rows.items():
        row["economics"] = prices.get(label) or Economics(
            pricing="conflict" if conflict else "unpriced_pending_cost_evidence",
            currency=None,
            capex_total=None,
            annual_opex=None,
            year1_net_benefit=None,
            npv=None,
        )
    return missing
