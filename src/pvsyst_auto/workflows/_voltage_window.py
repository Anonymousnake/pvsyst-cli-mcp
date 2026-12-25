"""Exact inclusive series-length limits for a direct, single-string DC circuit."""
from __future__ import annotations

import re
from decimal import Decimal, Inexact, localcontext
from fractions import Fraction
from math import ceil, floor

from ._constraint_text import DECIMAL, number


_CELSIUS = r"(?:°\s*C|deg(?:rees?)?\s+C|℃)"
_UNITS = {
    "V": r"V(?:\s*DC)?",
    "A": r"A",
    "C": _CELSIUS,
    "W/m2": r"W\s*/\s*m[²2]",
    "per_K": rf"(?:%|percent)\s*(?:/|per\s+)(?:K|{_CELSIUS})",
    "ohm": r"(?:mΩ|mOhm|mohm|milliohms?|Ω|ohms?|Ohms?)",
}


def quantity(raw: str, unit: str) -> Fraction:
    """Read a whole quantity. In particular, never case-fold SI prefixes."""
    value = raw.strip().replace("−", "-")
    value = re.sub(r"(?i)^minus\s+(?=\d)", "-", value)
    value = re.sub(r"(?i)^plus\s+(?=\d)", "+", value)
    match = re.fullmatch(rf"({DECIMAL})\s*({_UNITS[unit]})", value)
    if not match:
        raise ValueError(f"Expected a quantity in {unit}")
    amount = number(match[1])
    if unit == "per_K":
        return amount / 100
    if unit == "ohm" and match[2].startswith("m"):
        return amount / 1000
    return amount


def adjusted_voltage(reference, coefficient, cell_c, reference_c):
    return reference * (1 + coefficient * (cell_c - reference_c))


def exact_text(amount):
    """Keep terminating decimals exact when displaying the proof at a limit."""
    with localcontext() as context:
        context.prec = len(str(abs(amount.numerator))) + amount.denominator.bit_length()
        context.clear_flags()
        decimal = Decimal(amount.numerator) / Decimal(amount.denominator)
        return str(amount) if context.flags[Inexact] else format(decimal, "f")


def _measurements(**amounts):
    fields = {}
    for name, amount in amounts.items():
        fields[name] = float(amount)
        if Fraction(str(fields[name])) != amount:
            fields[name + "_exact"] = exact_text(amount)
    return fields


def voltage_window(*, physical, cold_voc, hot_vmp, withstand, band, hot_current, loop_ohm):
    """Intersect physical bounds, all cold limits and both hot terminal limits."""
    first, last = physical
    lower, upper = band
    if (not all(type(length) is int for length in physical) or not 1 <= first <= last
            or not withstand or min(withstand.values()) <= 0 or not 0 < lower <= upper
            or min(cold_voc, hot_vmp, hot_current) <= 0 or loop_ohm < 0):
        raise ValueError("Invalid string, voltage, current or loop resistance bounds")

    drop = hot_current * loop_ohm
    ceiling = min(withstand.values())
    cold_max = floor(Fraction(ceiling, cold_voc))
    hot_min = ceil(Fraction(lower + drop, hot_vmp))
    hot_max = floor(Fraction(upper + drop, hot_vmp))
    minimum = max(first, hot_min)
    maximum = min(last, cold_max, hot_max)
    feasible = minimum <= maximum

    def boundary(length):
        cold = length * cold_voc
        terminal = length * hot_vmp - drop
        return {"modules": length, **_measurements(
            cold_voc_v=cold, cold_margin_v=ceiling - cold,
            hot_string_vmp_v=length * hot_vmp, hot_terminal_v=terminal,
            hot_lower_margin_v=terminal - lower, hot_upper_margin_v=upper - terminal,
        )}

    result = {
        "status": "compliant" if feasible else "blocked",
        "physical_modules": [first, last],
        "governing_limits": [name for name, limit in withstand.items() if limit == ceiling],
        "cold_max_by_limit": {name: floor(Fraction(limit, cold_voc)) for name, limit in withstand.items()},
        "cold_max_modules": cold_max, "hot_band_v": [float(lower), float(upper)],
        "cold_drop_v": 0, **_measurements(cold_limit_v=ceiling, loop_ohm=loop_ohm, hot_drop_v=drop,
                                           hot_loop_loss_w_per_string=drop * hot_current),
        "hot_min_modules": hot_min, "hot_max_modules": hot_max,
        "modules_per_string": [minimum, maximum] if feasible else [],
        "boundaries": [boundary(length) for length in sorted({minimum, maximum}) if length > 0],
    }
    if minimum > maximum and maximum > 0 and maximum * hot_vmp - drop < lower:
        result.update(_measurements(hot_shortfall_v=lower - (maximum * hot_vmp - drop)))
    if minimum > cold_max:
        result.update(_measurements(cold_excess_v=minimum * cold_voc - ceiling))
    longest = min(cold_max, last)
    if longest >= first:
        available = longest * hot_vmp
        result["cold_safe_max_modules"] = longest
        result["loop_ohm_at_cold_safe_max"] = (
            [float(max(0, available - upper) / hot_current), float((available - lower) / hot_current)]
            if available >= lower else []
        )
    return result
