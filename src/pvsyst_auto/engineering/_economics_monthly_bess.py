"""Calendar BESS augmentation helpers.

This module keeps the monthly calendar engine deliberately small: native hourly
settlement remains the source of truth for battery discharge, while the
augmentation planner contributes only year-end investment events and a summary.
"""
from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from pvsyst_auto.engineering._bess_augmentation import build_bess_augmentation_plan
from pvsyst_auto.results import RegularResultCsv


def inspect_native_hourly_csv(path: Path) -> dict[str, Any]:
    """Inspect native PVsyst CSV columns without fabricating battery energy."""
    reader = RegularResultCsv(path)
    columns = tuple(reader.idx)
    return {
        "path": str(path),
        "columns": columns,
        "has_battery_charge": "EBatCh" in reader.idx,
        "has_battery_discharge": "EBatDis" in reader.idx,
    }


def measured_annual_discharge(settlement: dict | None) -> tuple[float | None, bool]:
    """Return the measured annual EBatDis total and whether it is authoritative."""
    if not settlement:
        return None, False
    summary = settlement.get("energy_summary") or {}
    value = summary.get("battery_discharge_kwh")
    measured = (
        bool(settlement.get("has_battery_discharge"))
        and isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )
    return (float(value), True) if measured else (None, False)


def merge_year_end_events(
    replacements: list[dict[str, Any]],
    generated: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Merge augmentation events once, preserving existing full replacements."""
    merged = [dict(event) for event in replacements]
    seen = {
        (int(event.get("year", 0)), str(event.get("label", "")))
        for event in merged
    }
    for event in generated:
        key = (int(event.get("year", 0)), str(event.get("label", "")))
        if key in seen:
            continue
        # A caller-provided event with the same year and explicit augmentation
        # label is authoritative; never book it twice.
        merged.append(dict(event))
        seen.add(key)
    return merged


def resolve_calendar_bess(
    *,
    scenario: dict,
    financial: dict,
    settlement: dict | None,
    replacements: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Plan calendar BESS augmentation from native discharge and merge events."""
    battery_kwh = float(scenario.get("battery_kwh") or 0.0)
    aug_cfg = financial.get("bess_augmentation")
    if battery_kwh <= 0.0 or not aug_cfg:
        return list(replacements), None
    annual_discharge, measured = measured_annual_discharge(settlement)
    events, summary = build_bess_augmentation_plan(
        aug_cfg=aug_cfg,
        battery_kwh=battery_kwh,
        battery_capex_per_kwh=financial.get("battery_capex_per_kwh"),
        life=int(financial["project_life_years"]),
        discount_rate_pct=float(financial["discount_rate_pct"]),
        currency=str(financial.get("currency", "CNY")),
        annual_discharge_kwh=annual_discharge,
        has_measured_discharge=measured,
        full_replacement_events=[
            event for event in replacements
            if event.get("replaces_battery") is True
            or str(event.get("label", "")).startswith("battery_replacement_year_")
        ],
    )
    return merge_year_end_events(replacements, events), summary
