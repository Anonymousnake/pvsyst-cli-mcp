"""Immutable financial presentation model shared by HTML and Excel report renderers."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class ReportFinancialScenario:
    """Normalized per-scenario financial view derived directly from evaluate_economics."""

    label: str
    rank: int | None
    eligible_for_headline: bool
    gate_status: str = "green"
    gate_reasons: tuple[str, ...] = ()
    annual_yield_kwh: float | None = None
    installed_dc_kw: float | None = None
    capex_total: float | None = None
    upfront_opex: float = 0.0
    year0_cumulative_cashflow: float | None = None
    npv: float | None = None
    irr_pct: float | None = None
    equity_irr_pct: float | None = None
    lcoe: float | None = None
    simple_payback_years: float | None = None
    discounted_payback_years: float | None = None
    year1_net_benefit: float | None = None
    compare_to: str | None = None
    delta_npv: float | None = None
    delta_capex: float | None = None
    delta_yield_kwh: float | None = None
    delta_lcoe: float | None = None
    break_even: dict[str, Any] = field(default_factory=dict)
    annual_cashflows: tuple[dict[str, Any], ...] = ()
    monthly_cashflows: tuple[dict[str, Any], ...] = ()
    phase_subtotals: tuple[dict[str, Any], ...] = ()
    sensitivity: dict[str, Any] | None = None
    p50_p90: dict[str, Any] | None = None
    load_profile_summary: dict[str, Any] | None = None
    demand_charge_summary: dict[str, Any] | None = None
    financing_summary: dict[str, Any] | None = None
    tax_summary: dict[str, Any] | None = None
    raw_scenario: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["gate_reasons"] = list(self.gate_reasons)
        d["annual_cashflows"] = list(self.annual_cashflows)
        d["monthly_cashflows"] = list(self.monthly_cashflows)
        d["phase_subtotals"] = list(self.phase_subtotals)
        return d


@dataclass(frozen=True)
class ReportBessSummary:
    """Verified BESS recommendation identity aligned with _bess_decision.reconcile_bess()."""

    selected_label: str | None = None
    screening_best_label: str | None = None
    selection_source: str = "none"
    differs_from_screening: bool = False
    withheld: bool = False
    withheld_reason: str | None = None
    accounting_breakdown: dict[str, Any] = field(default_factory=dict)
    selected_candidate: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ReportFinancialModel:
    """Single source of truth consumed by both workflows/report.py and workflows/excel_report.py."""

    currency: str = "USD"
    rank_by: str = "npv"
    is_monthly_calendar: bool = False
    calendar_meta: dict[str, Any] = field(default_factory=dict)
    primary_label: str | None = None
    default_baseline_label: str | None = None
    scenarios: tuple[ReportFinancialScenario, ...] = ()
    bess: ReportBessSummary | None = None
    warnings: tuple[str, ...] = ()

    def by_label(self, label: str) -> ReportFinancialScenario | None:
        for sc in self.scenarios:
            if sc.label == label:
                return sc
        return None
