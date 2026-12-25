"""Audit printed plant inverter output, not nameplate capacity or point-of-export power."""
from __future__ import annotations

import csv
from decimal import Context, Decimal, localcontext
import math
import sys

from pvsyst_auto.results import energy_unit_scale

from ._inverter_limits import native_inverter_limit
from ._output_clock import MAX_CELL_CHARS, OutputIssue, output_cells


__all__ = ["audit_inverter_output", "native_inverter_limit"]


def _bound(limit):
    if not isinstance(limit, dict) or set(limit) != {"max_active_kw", "source"}:
        return None
    value, source = limit["max_active_kw"], limit["source"]
    if (type(value) not in (int, float) or not 0 < value <= sys.float_info.max
            or not isinstance(source, str) or not 1 <= len(source.strip()) <= 500):
        return None
    return Decimal(str(value))


def _conversion(provenance):
    unit = provenance["unit"]
    scale, power = energy_unit_scale(unit)
    if not scale:
        raise OutputIssue("EOutInv needs a supported active power or interval energy unit.")
    provenance["conversion"] = "power_to_kw" if power else "interval_kwh_divided_by_step_hours"
    intervals_per_hour = 60 // provenance["step_minutes"]
    return Decimal(str(scale)).normalize() * (1 if power else intervals_per_hour)


def _reading(raw, factor):
    if raw is None:
        return None
    value = Decimal(raw.strip())
    power = value * factor
    resolution = Decimal((0, (1,), value.as_tuple().exponent)) * factor
    if not math.isfinite(float(power)) or not 0 < float(resolution) < math.inf:
        return None
    return power, resolution


def audit_inverter_output(csv_path, *, limit=None, year):
    """Compare every printed EOutInv interval with a documented total active kW maximum.

    ``limit`` is a dumped InverterLimit. The last printed digit describes the
    cell, not an allowance for overload. No claim is made about instantaneous
    peaks, device sharing, startup or the unrounded output of the simulator.

    Accept native comma/semicolon date exports with one aligned units row,
    DD/MM/YY or DD/MM/YYYY HH:MM interval starts (YY = 1969..2068), and
    5/10/15/30/60 minute steps. W and kW are power; Wh, kWh, MWh and GWh
    are energy per interval. A damaged numeric row makes the result unverified;
    peak and violations then describe only the trustworthy readings observed.
    """
    bound = _bound(limit)
    issues = []
    if bound is None:
        issues.append("Provide a documented plant hard active-power maximum in kW at EOutInv and its source.")
    provenance = {"year": year if type(year) is int and 1 <= year < 9999 else None,
                  "column": "EOutInv", "source_sha256": None, "rows": 0, "invalid_rows": 0,
                  "clock_complete": False, "complete_year": False,
                  "startup_and_low_load": "unverified",
                  "scope": "Plant intervals only; no instantaneous, per-device, MPPT or thermal compliance verdict.",
                  "time_basis": "Native fixed-clock interval starts; no time-zone adjustment.",
                  "comparison": "Printed interval kW > documented plant maximum, without rounding or tolerance.",
                  "resolution": "Last printed digit in kW; not an error bound or overload allowance."}
    exceedances = []
    peak = peak_kw = factor = None
    try:
        with localcontext(Context(prec=MAX_CELL_CHARS + 20)):
            for number, timestamp, raw in output_cells(csv_path, year, provenance):
                if factor is None:
                    factor = _conversion(provenance)
                provenance["rows"] += 1
                try:
                    reading = _reading(raw, factor)
                except ArithmeticError:
                    reading = None
                if reading is None:
                    if not provenance["invalid_rows"]:
                        issues.append(f"Invalid or misaligned numeric row on line {number}; cannot verify EOutInv.")
                    provenance["invalid_rows"] += 1
                    continue
                power, resolution = reading
                higher = peak_kw is None or power > peak_kw
                exceeded = bound is not None and power > bound
                if higher or exceeded:
                    evidence = {"timestamp": timestamp, "line": number, "raw_value": raw,
                                "power_kw": float(power), "power_kw_exact": format(power, "f"),
                                "print_resolution_kw": float(resolution)}
                    if higher:
                        peak, peak_kw = evidence, power
                    if exceeded:
                        exceedances.append(evidence)
    except OutputIssue as exc:
        issues.append(str(exc))
    except (OSError, ValueError, TypeError, ArithmeticError, csv.Error):
        issues.append("Cannot verify the native CSV, its structure, clock or finite numeric readings.")
    provenance["complete_year"] = provenance["clock_complete"] and not provenance["invalid_rows"]
    status = "unverified" if issues else "exceeded" if exceedances else "within_limit"
    if exceedances:
        issues.append(f"Printed EOutInv exceeds the documented active-power limit in {len(exceedances)} observed intervals.")
    return {"status": status, "max_active_kw": limit["max_active_kw"] if bound is not None else None,
            "source": limit["source"].strip() if bound is not None else None,
            "peak_kw": peak["power_kw"] if peak else None, "peak": peak,
            "exceedance_count": len(exceedances), "exceedances": exceedances,
            "issues": issues, "provenance": provenance}
