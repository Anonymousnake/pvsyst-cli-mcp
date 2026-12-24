"""Evidence and normalization rules for interval meter comparisons."""
from __future__ import annotations

import math


_UNVERIFIED_SCOPE = "Statistical comparison only: physical meter scope not declared; field accuracy not assessed"
_MISSING_SCOPE_WARNING = "No physical coverage was declared for this energy comparison"
_QUALITY_FILTERS = {"invalid_quality_value", "quality_below_min", "quality_above_max"}
_EXPORT_BOUNDARIES = {
    "ac_meter": "inverter_ac", "inverter": "inverter_ac", "subarray": "array_dc", "string": "array_dc",
}


def physical_coverage(options, checked_coverage: dict | None) -> dict:
    """Accept a matching project declaration or a whole export checked by the manifest verifier."""
    native = getattr(options, "simulation_scope", None)
    meter = getattr(options, "meter_scope", None)
    if checked_coverage is not None:
        kind = checked_coverage.get("kind")
        identifier = checked_coverage.get("id")
        if (checked_coverage.get("status") != "verified_export_coverage"
                or _EXPORT_BOUNDARIES.get(kind) != options.boundary or checked_coverage.get("boundary") != options.boundary
                or not isinstance(identifier, str) or not identifier.strip() or native != meter
                or (native is not None and (native.kind, native.id) != (kind, identifier))):
            raise ValueError("Checked export coverage does not match the meter scope and boundary")
        return dict(checked_coverage)
    if any(scope is not None and scope.kind != "project" for scope in (native, meter)):
        raise ValueError("Native EArray, EOutInv and E_Grid are project totals. Branch comparison requires a separate "
                         "verified export. Never divide by string or inverter count")
    if native != meter:
        return {"status": "unverified", "warning": "Physical coverage mismatch: supply matching project scopes and IDs"}
    if native is not None:
        return {"status": "declared_match", **native.model_dump()}
    return {"status": "unverified", "warning": _MISSING_SCOPE_WARNING}


def relative_errors(metrics: dict, count: int) -> tuple[float | None, float | None]:
    """Normalize paired interval errors by measured mean energy, preserving the bias sign convention."""
    reference = metrics["meter_kwh"] / count if count else None
    if not reference:
        return None, None
    bias = metrics["bias_kwh"] / reference * 100
    nrmse = metrics["rmse_kwh"] / abs(reference) * 100
    return bias if math.isfinite(bias) else None, nrmse if math.isfinite(nrmse) else None


def field_validation(comparison: dict, evidence, year: int, monthly: list[dict]) -> dict:
    """Assess only a coincident calendar year with documented scope and usable interval pairs."""
    paired = comparison["paired_intervals"]
    expected = comparison["expected_intervals"]
    meter = comparison["meter"]
    coverage = comparison["physical_coverage"]
    annual = comparison["simulation"]["annual_complete"]
    reasons = []
    if not paired:
        reasons.append("No usable paired intervals; field accuracy not assessed")
        if not meter["observed_samples"]:
            reasons.append("No meter samples in the simulation window; check calendar years and timezones")
    if coverage["status"] == "unverified":
        reasons.append(_UNVERIFIED_SCOPE if coverage["warning"] == _MISSING_SCOPE_WARNING else coverage["warning"])
    if not annual:
        reasons.append("A complete simulation calendar year is required")
    if getattr(evidence, "meter_boundary", None) != comparison["boundary"]:
        reasons.append("The actual meter boundary must match the simulation energy boundary")
    if getattr(evidence, "weather_source", None) != "measured":
        reasons.append("Coincident measured weather is required")
    if getattr(evidence, "weather_year", None) != year:
        reasons.append(f"The weather year must match the simulation calendar year ({year})")

    excluded = meter["excluded_samples_by_reason"]
    screened = sum(count for reason, count in excluded.items() if reason in _QUALITY_FILTERS)
    missing = meter["missing_samples"]
    other = sum(excluded.values()) - screened
    if screened or missing or other:
        note = (
            f"In-window meter samples: {screened} quality-screened, {missing} missing timestamps, "
            f"{other} other exclusions. Quality flags do not identify outages or curtailment."
        )
        warnings = comparison.setdefault("warnings", [])
        if note not in warnings:
            warnings.append(note)
    declared_exclusion = False
    for event in ("outages", "curtailment"):
        treatment = getattr(evidence, event, None)
        if treatment == "excluded":
            declared_exclusion = True
            if not screened:
                reasons.append(f"Declared {event} exclusions require actual in-window meter quality filtering")
        elif treatment not in ("included", "none"):
            reasons.append(f"Disclose the treatment of {event}")

    usable_year = annual and len(monthly) == 12 and all(row["paired_intervals"] for row in monthly)
    if annual and not usable_year:
        reasons.append("Usable paired intervals are required in every calendar month")
    if annual and paired < expected:
        if missing or other or not screened:
            reasons.append("Meter coverage has gaps beyond configured quality exclusions")
            usable_year = False
        elif not declared_exclusion:
            reasons.append("All meter gaps are quality-screened; no outage or curtailment exclusion was declared")
    bias, _ = relative_errors(comparison["metrics"], paired)
    if paired and bias is None:
        reasons.append("Paired meter energy must provide a usable nonzero reference")
    return {
        "status": "not_assessed" if not paired else "descriptive_only" if reasons else "assessed",
        "reasons": reasons,
        "valid_coverage_pct": 100.0 * paired / expected,
        "annual_signed_bias_pct": bias if usable_year else None,
        "monthly": monthly,
    }
