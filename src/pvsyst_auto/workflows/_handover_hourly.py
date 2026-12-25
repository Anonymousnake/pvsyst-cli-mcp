"""Signed hourly boundaries from complete, equally spaced native intervals."""
from __future__ import annotations

from decimal import Decimal
import re

from pvsyst_auto.results import energy_unit_scale


AC_CHANNELS = ("EOutInv", "E_Grid")
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?")


def _decimal(cell):
    text = cell.strip()
    if len(text) > 64 or not _NUMBER.fullmatch(text):
        return None
    value = Decimal(text)
    if not -64 <= value.as_tuple().exponent <= 64 or value.adjusted() > 24:
        return None
    return value


class HourlyAC:
    """Accumulate printed values before applying the interval conversion once."""

    def __init__(self, units):
        self.units = units
        self.indices = [list(units).index(name) for name in AC_CHANNELS]
        self.hours = []
        self.inverter_peak = None
        self.temperature = None
        if "TArray" not in units:
            self.temperature_reason = "Request TArray in the native output definition to include array temperature."
        elif units["TArray"] not in ("°C", "degC", "℃"):
            self.temperature_reason = "Supply an explicit Celsius unit for TArray."
        else:
            self.temperature = list(units).index("TArray")

    def add(self, stamp, cells):
        if stamp.minute == 0:
            self.hours.append((stamp, [Decimal(0), Decimal(0), Decimal(0)]))
        values = self.hours[-1][1]
        for position, index in enumerate(self.indices):
            value = _decimal(cells[index])
            if value is None:
                raise ValueError("Invalid AC boundary value")
            if position == 0 and (self.inverter_peak is None or value > self.inverter_peak):
                self.inverter_peak = value
            values[position] += value
        if self.temperature is not None:
            value = _decimal(cells[self.temperature])
            if value is None:
                self.temperature = None
                self.temperature_reason = "Provide finite TArray readings at every native interval."
            else:
                values[2] += value

    def render(self, step, channels):
        intervals = 60 // step
        conversions = []
        for name in AC_CHANNELS:
            scale, power = energy_unit_scale(self.units[name])
            conversions.append((Decimal(str(scale)).normalize(), intervals if power else 1))
        scale, divisor = conversions[0]
        peak_kw = self.inverter_peak * scale * intervals / divisor
        totals = {name: [Decimal(0)] * 12 for name in AC_CHANNELS}
        details = {"rows": len(self.hours), "step_minutes": 60, "source_step_minutes": step,
                   "source_inverter_peak_kw": float(peak_kw),
                   "source_rows": len(self.hours) * intervals, "channels": dict(channels),
                   "precision": ("Integrate printed decimals without rounding each hour to six places. "
                                 "Sum signed hourly kWh before rounding each monthly boundary to six decimals.")}
        header = "timestamp,EOutInv_kWh,E_Grid_kWh,inverter_minus_grid_kWh"
        if self.temperature is not None:
            header += ",TArray_degC"
            details["channels"]["TArray"] = {"unit": self.units["TArray"], "output_unit": "degC",
                                            "integration": "native_value" if intervals == 1 else "hourly_mean"}
        else:
            details["temperature_unavailable"] = self.temperature_reason
        output = [header]
        for stamp, values in self.hours:
            inverter, grid = (value * scale / divisor for value, (scale, divisor) in zip(values, conversions))
            totals["EOutInv"][stamp.month - 1] += inverter
            totals["E_Grid"][stamp.month - 1] += grid
            row = f"{stamp},{inverter:f},{grid:f},{inverter - grid:f}"
            if self.temperature is not None:
                row += f",{values[2] / intervals:f}"
            output.append(row)
        return ("\n".join(output) + "\n").encode("ascii"), details, totals
