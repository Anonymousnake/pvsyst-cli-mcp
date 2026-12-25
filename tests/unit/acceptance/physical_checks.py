"""Independent checks: ValueError for inadequate evidence, AssertionError for failed physics."""
from __future__ import annotations

import calendar
import math
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta


def _number(value, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")
    return float(value)


def _positive(value, name: str) -> float:
    value = _number(value, name)
    if value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


def _fleet_limits(banks: Iterable[Mapping]) -> tuple[float, float]:
    nominal = maximum = 0.0
    for bank in banks:
        if not isinstance(bank, Mapping):
            raise ValueError("missing inverter bank")
        count = bank.get("count")
        if type(count) is not int or count <= 0:
            raise ValueError("count must be a positive number of physical inverters")
        if bank.get("verified") is not True:
            raise ValueError("each operating hard limit must be independently verified")
        nominal += count * _positive(bank.get("nominal_kw"), "nominal_kw")
        maximum += count * _positive(bank.get("hard_kw"), "hard_kw")
    return _positive(nominal, "fleet nameplate"), _positive(maximum, "fleet hard limit")


def check_inverter_year(rows: Iterable[Mapping], *, year: int, unit: str, banks: Iterable[Mapping],
                        timestamp_label: str = "start", require_no_clipping: bool = False) -> dict:
    """Check raw project EOutInv, not grid export or individual device dispatch.

    Rows have naive fixed-clock datetime `date` and numeric `EOutInv`. Each bank
    supplies count, per-device nominal_kw and hard_kw, and verified=True only for
    an independently established operating ceiling (not just a catalog rating).
    A cap alone cannot prove absence of clipping: optionally require zero IL_Pmax.
    Invalid evidence takes precedence over any earlier excess or clipping loss.
    """
    if type(year) is not int or not 1 <= year < 9999 or calendar.isleap(year):
        raise ValueError("8760 requires a non-leap calendar year")
    if timestamp_label not in ("start", "end"):
        raise ValueError("timestamp_label must be start or end")
    scales = {"W": 0.001, "Wh": 0.001, "kW": 1, "kWh": 1, "MW": 1000, "MWh": 1000}
    if unit not in scales:
        raise ValueError("unsupported EOutInv unit")
    nominal, maximum = _fleet_limits(banks)
    hour = timedelta(hours=1)
    expected = datetime(year, 1, 1) + (hour if timestamp_label == "end" else timedelta())
    count = above_nominal = hard_hours = 0
    first_hard_at = last_hard_at = first_clipping_at = None
    peak_kw = -1.0
    for count, row in enumerate(rows, 1):
        if count > 8760 or not isinstance(row, Mapping) or row.get("date") != expected:
            raise ValueError(f"expected consecutive hourly date {expected} at row {count} of 8760")
        power_kw = _number(row.get("EOutInv"), "EOutInv") * scales[unit]
        if power_kw < 0 or not math.isfinite(power_kw):
            raise ValueError("expected nonnegative finite inverter generation")
        if power_kw > peak_kw:
            peak_kw, peak_at = power_kw, expected
        if power_kw > nominal + 1e-9:
            above_nominal += 1
        if power_kw > maximum + 1e-9:
            hard_hours += 1
            if first_hard_at is None:
                first_hard_at = expected
            last_hard_at = expected
        if require_no_clipping:
            loss = _number(row.get("IL_Pmax"), "IL_Pmax")
            if loss != 0 and first_clipping_at is None:
                first_clipping_at = expected
        expected += hour
    if count != 8760:
        raise ValueError(f"expected 8760 hourly readings, got {count}")
    failures = []
    if hard_hours:
        failures.append(f"EOutInv {peak_kw:.12g} kW at {peak_at} exceeds verified {maximum:.12g} kW; "
                        f"hard_exceedance_hours={hard_hours}, first={first_hard_at}, last={last_hard_at}")
    if first_clipping_at is not None:
        failures.append(f"nonzero IL_Pmax at {first_clipping_at}")
    if failures:
        raise AssertionError("; ".join(failures))
    return {"peak_kw": peak_kw, "peak_at": peak_at, "above_nominal_hours": above_nominal}


def check_wind_response(rows: Iterable[Mapping], *, uc: float, uv: float, heat_fraction: float,
                        power_at_25_kw: float, gamma_per_c: float) -> None:
    """Controlled, unclipped DC sweep, not a general yield or weather model.

    GlobInc (W/m²) and T_Amb (°C) are held fixed. WindVel (m/s) acts on
    Uc + Uv*WindVel (W/m²/K); heat_fraction is net heat per incident watt.
    Compare TArray (°C) and EArray (hourly mean kW) against a linear power
    coefficient (fraction/K) and the 25°C reference at this irradiance.
    """
    uc = _positive(uc, "Uc")
    uv = _number(uv, "Uv")
    heat_fraction = _positive(heat_fraction, "heat_fraction")
    power_at_25_kw = _positive(power_at_25_kw, "power_at_25_kw")
    gamma_per_c = _number(gamma_per_c, "gamma_per_c")
    if uv < 0 or heat_fraction > 1 or gamma_per_c >= 0:
        raise ValueError("require Uv >= 0, heat_fraction <= 1 and negative gamma_per_c")
    controls = None
    samples = []
    for row in rows:
        if not isinstance(row, Mapping):
            raise ValueError("missing wind observation")
        conditions = (_positive(row.get("GlobInc"), "GlobInc"), _number(row.get("T_Amb"), "T_Amb"))
        if controls is not None and controls != conditions:
            raise ValueError("GlobInc and T_Amb must stay fixed")
        controls = conditions
        wind = _number(row.get("WindVel"), "WindVel")
        if wind < 0:
            raise ValueError("WindVel must be nonnegative")
        samples.append((wind, _number(row.get("TArray"), "TArray"), _number(row.get("EArray"), "EArray")))
    if len({sample[0] for sample in samples}) < 2:
        raise ValueError("need at least two distinct wind speeds")
    irradiance, ambient = controls
    for wind, temperature, power in samples:
        transfer = _positive(uc + uv * wind, "Uc + Uv * WindVel")
        expected_c = _number(ambient + irradiance * heat_fraction / transfer, "expected temperature")
        expected_kw = _positive(power_at_25_kw * (1 + gamma_per_c * (expected_c - 25)), "expected power")
        if not math.isclose(temperature, expected_c, rel_tol=0, abs_tol=0.01):
            raise AssertionError(f"TArray at {wind:g} m/s: {temperature} vs {expected_c} °C")
        if power <= 0 or not math.isclose(power, expected_kw, rel_tol=0, abs_tol=0.001):
            raise AssertionError(f"EArray at {wind:g} m/s: {power} vs {expected_kw} kW")
    ordered = sorted(samples)
    for lower, higher in zip(ordered, ordered[1:]):
        if uv > 0 and higher[0] > lower[0] and not (higher[1] < lower[1] and higher[2] > lower[2]):
            raise ValueError("within measurement tolerance but wind response is unresolved")


def _roof_geometry(variant: Mapping) -> tuple[float, float, float, float]:
    if not isinstance(variant, Mapping):
        raise ValueError("missing roof variant")
    scale = {"m": 1, "cm": 0.01, "mm": 0.001}.get(variant.get("unit"))
    if scale is None:
        raise ValueError("roof unit must be m, cm or mm")
    tilt = _number(variant.get("tilt_deg"), "tilt_deg")
    if not 0 <= tilt < 90:
        raise ValueError("tilt_deg must be in [0, 90)")
    span = _positive(variant.get("slope_span"), "slope_span") * scale
    low = _number(variant.get("low_edge"), "low_edge") * scale
    high = _number(variant.get("high_edge"), "high_edge") * scale
    expected = low + span * math.sin(math.radians(tilt))
    if not math.isclose(high, expected, rel_tol=0, abs_tol=1e-9):
        raise AssertionError(f"high edge {high} m does not match geometry {expected} m")
    return tilt, span, low, expected


def check_roof_change(before: Mapping, after: Mapping, *, target_deg: float, max_height_m: float,
                      min_clearance_m: float, available_run_m: float) -> float:
    """Angle-only revision on a flat deck; returns the new deck-relative high edge in m.

    Each variant declares unit, tilt_deg, slope_span (along the full tilted table,
    including gaps), low_edge and measured high_edge above the same deck. Only
    the revised design must fit the inclusive height, clearance and run limits.
    """
    old_tilt, old_span, old_low, _ = _roof_geometry(before)
    tilt, span, low, high = _roof_geometry(after)
    target = _number(target_deg, "target_deg")
    limit = _positive(max_height_m, "max_height_m")
    clearance = _number(min_clearance_m, "min_clearance_m")
    run = _positive(available_run_m, "available_run_m")
    if clearance < 0 or not 0 <= target < 90:
        raise ValueError("invalid clearance or target angle")
    if tilt == old_tilt or tilt != target:
        raise AssertionError("requested angle change not applied")
    if abs(span - old_span) > 1e-9 or abs(low - old_low) > 1e-9:
        raise AssertionError("angle-only change moved the low edge or resized the table")
    if low < clearance - 1e-9:
        raise AssertionError("insufficient low-edge clearance")
    if high > limit + 1e-9:
        raise AssertionError(f"high edge {high} m exceeds {limit} m")
    if span * math.cos(math.radians(tilt)) > run + 1e-9:
        raise AssertionError("projected table does not fit the available roof run")
    return high
