"""Explicit monthly GHI targets for local-standard-time weather imports."""
from __future__ import annotations

from copy import deepcopy
import math

from pvsyst_auto.contracts.weather import MonthlyGhiTarget


def _target(value):
    if isinstance(value, MonthlyGhiTarget):
        value = value.model_dump()
    if not isinstance(value, dict):
        raise ValueError("monthly_ghi_target requires a MonthlyGhiTarget or dictionary")
    spec = MonthlyGhiTarget.model_validate(value)
    if not spec.source.strip():
        raise ValueError("monthly_ghi_target.source cannot be blank")
    return spec


def calibration(report, target):
    """Inspection already integrates interval energy by local month (W/m2 or MJ/m2)."""
    spec = _target(target)
    limit = spec.max_factor_warning
    months, warnings = [], []
    for item, requested in zip(report["months"], spec.kwh_m2, strict=True):
        month, observed = item["month"], item["GHI"]["observed_kwh_m2"]
        if not observed or observed < 0 or not math.isfinite(observed):
            raise ValueError(f"Month {month}: observed GHI must be positive and finite")
        factor = requested / observed
        if not math.isfinite(factor) or factor <= 0:
            raise ValueError(f"Month {month}: GHI scale factor outside numeric range")
        flagged = factor > limit or factor < 1 / limit
        if flagged:
            warnings.append(f"Month {month}: GHI scale factor {factor:.6g} outside [{1/limit:.6g}, {limit:g}]")
        months.append(dict(month=month, observed_kwh_m2=observed, target_kwh_m2=requested,
                           calibrated_kwh_m2=observed * factor, scale_factor=factor, flagged=flagged))
    try:
        original = math.fsum(m["observed_kwh_m2"] for m in months)
    except OverflowError:
        raise ValueError("Annual GHI outside numeric range") from None
    annual = math.fsum(spec.kwh_m2)
    if not math.isfinite(annual / original):
        raise ValueError("Annual GHI factor outside numeric range")
    return dict(source=spec.source, annual_observed_kwh_m2=original, annual_target_kwh_m2=annual,
                annual_factor=annual / original, max_factor_warning=limit, warnings=warnings, months=months,
                scope="Only GHI and DHI are scaled; DNI and POA are not scaled or imported.")


def checked_calibration(report, record):
    """Recompute the recorded factors against the freshly inspected, fingerprinted source."""
    try:
        target = dict(source=record["source"], max_factor_warning=record["max_factor_warning"],
                      kwh_m2=[m["target_kwh_m2"] for m in record["months"]])
        expected = calibration(report, target)
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("Invalid monthly GHI calibration record") from exc
    if expected != record:
        raise ValueError("Monthly GHI calibration differs from recorded source/target")
    return expected


def site_report(report, summary):
    """Leave raw inspection and its measured totals intact for evidence and replay."""
    if summary is None:
        return report
    site = deepcopy(report)
    for item, entry in zip(site["months"], summary["months"], strict=True):
        item["GHI"]["observed_kwh_m2"] = entry["calibrated_kwh_m2"]
        item["DHI"]["observed_kwh_m2"] *= entry["scale_factor"]
    return site


def calibrated_rows(rows, summary):
    if summary is None:
        yield from rows
        return
    for stamp, ghi, dhi, temp in rows:
        factor = summary["months"][stamp.month - 1]["scale_factor"]
        if dhi > ghi or not math.isfinite(ghi * factor):
            raise ValueError(f"Invalid GHI/DHI calibration at {stamp}")
        yield stamp, ghi * factor, dhi * factor, temp
