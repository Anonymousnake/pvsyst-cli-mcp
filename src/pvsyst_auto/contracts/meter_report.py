"""Shared contracts for measured-vs-modeled meter comparison and billing settlement in reports and handovers."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class MeterComparisonPanel:
    """Measured-vs-modeled accuracy summary bound to an explicit physical meter boundary."""

    status: str  # "assessed" | "not_assessed" | "blocked"
    meter_boundary: str  # e.g. "ac_meter", "project", etc.; never silently substitute inverter for grid meter
    meter_id: str | None = None
    matched_intervals: int = 0
    expected_intervals: int = 0
    coverage_pct: float | None = None
    signed_bias_pct: float | None = None
    nrmse_pct: float | None = None
    excluded_intervals: int = 0
    seasonal_bias: tuple[dict[str, Any], ...] = ()
    field_validation: dict[str, Any] | None = None
    warnings: tuple[str, ...] = ()
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["seasonal_bias"] = list(self.seasonal_bias)
        data["warnings"] = list(self.warnings)
        return data


@dataclass(frozen=True)
class MeterSettlementSummary:
    """Billing-cycle meter settlement and peak-demand shaving summary for reports and handovers."""

    status: str  # "assessed" | "not_assessed" | "blocked"
    meter_id: str | None = None
    tariff_version: str | None = None
    currency: str | None = None
    cycles: int = 0
    baseline_bill_total: float | None = None
    solar_bill_total: float | None = None
    storage_bill_total: float | None = None
    annual_savings: float | None = None
    peak_demand_before_kw: float | None = None
    peak_demand_after_kw: float | None = None
    monthly_rows: tuple[dict[str, Any], ...] = ()
    warnings: tuple[str, ...] = ()
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["monthly_rows"] = list(self.monthly_rows)
        data["warnings"] = list(self.warnings)
        return data


@dataclass(frozen=True)
class MeterReportBundle:
    """Unified field-validation bundle consumed by HTML report, Excel workbook, and handover ZIP."""

    comparison: MeterComparisonPanel | None = None
    settlement: MeterSettlementSummary | None = None
    overall_status: str = "not_assessed"  # "assessed" | "not_assessed" | "blocked"
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "overall_status": self.overall_status,
            "comparison": self.comparison.to_dict() if self.comparison is not None else None,
            "settlement": self.settlement.to_dict() if self.settlement is not None else None,
            "warnings": list(self.warnings),
        }
