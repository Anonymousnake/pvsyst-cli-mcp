"""Streaming comparisons of aligned native SFI results, without rerunning PVsyst."""
from __future__ import annotations

import calendar
import csv
import hashlib
import math
import re
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta
from itertools import zip_longest
from pathlib import Path

from pvsyst_auto.native.csv_reader import (
    ColumnarResultTable,
    _iter_result_cells,
    _result_number,
    _result_timestamp,
    _validate_result_columns,
    get_cached_result_table,
    iter_result_csv,
    result_units,
)

_DEFAULT_ITER_RESULT_CSV = iter_result_csv


def fingerprint(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def verify_native_csv_context(
    csv_path: Path,
    expected: dict[str, str],
    *,
    mismatch_message: str | None = None,
) -> dict[str, str]:
    """Verify that the native result CSV lead-in rows match the expected project/variant/site/weather."""
    context: dict[str, str] = {}
    with Path(csv_path).open(encoding="utf-8-sig", errors="replace", newline="") as stream:
        for row in csv.reader(stream, delimiter=";"):
            if row and row[0].strip().lower() == "date":
                break
            if len(row) >= 2 and row[0].strip() in expected:
                key = row[0].strip()
                if key in context:
                    raise ValueError("Duplicate native result context: " + key)
                context[key] = row[1].strip()
    if any(context.get(key, "").casefold() != value.casefold() for key, value in expected.items()):
        if mismatch_message is not None:
            raise ValueError(mismatch_message)
        raise ValueError("Native CSV did not consume the requested project/variant/site/weather: " + str(context))
    return context


def read_native_csv_weather_data(csv_path: Path) -> str | None:
    """Read the unique `Weather data` filename from a native PVsyst result CSV lead-in."""
    found: str | None = None
    with Path(csv_path).open(encoding="utf-8-sig", errors="replace", newline="") as stream:
        for row in csv.reader(stream, delimiter=";"):
            if row and row[0].strip().lower() == "date":
                break
            if len(row) >= 2 and row[0].strip() == "Weather data":
                if found is not None:
                    raise ValueError("Duplicate native result context: Weather data")
                found = row[1].strip() or ""
    return found or None


def resolve_csv_calendar_year(csv_path: Path, requested_year: int) -> int:
    """Return the first data row's calendar year from a native result CSV, falling back to requested_year."""
    first_entry = next(iter_result_csv(csv_path, strict=True), None)
    if first_entry is not None:
        first_stamp = first_entry[1][0]
        if hasattr(first_stamp, "year"):
            return first_stamp.year
        if isinstance(first_stamp, str):
            return _result_timestamp(first_stamp).year
    return requested_year


def verify_pdf_header(pdf_path: Path, *, message: str = "Native report is not a PDF") -> None:
    """Ensure a generated native PDF report begins with the %PDF- magic header."""
    with Path(pdf_path).open("rb") as stream:
        if stream.read(5) != b"%PDF-":
            raise ValueError(message)


SUPPORTED_ANNUAL_STEPS = (5, 10, 15, 30, 60)

ENERGY_BOUNDARY_COLUMNS = {"grid_ac": "E_Grid", "inverter_ac": "EOutInv", "array_dc": "EArray"}

_NON_INTEGRABLE_POWER_COLUMNS = frozenset({"PGridLim"})  # A setpoint, not a flow.
POWER_TO_KW = {"W": 0.001, "kW": 1.0}
ENERGY_TO_KWH = {"Wh": 0.001, "kWh": 1.0}
BATCH_ENERGY_TO_KWH = {**ENERGY_TO_KWH, "MWh": 1000.0, "GWh": 1_000_000.0}
POWER_UNIT_KIND = {
    "W": (0.001, True), "kW": (1.0, True),
    "Wh": (0.001, False), "kWh": (1.0, False),
}
IRRAD_UNIT_KIND = {
    "W/m2": (0.001, True), "W/m\u00b2": (0.001, True),
    "kW/m2": (1.0, True), "kW/m\u00b2": (1.0, True),
    "Wh/m2": (0.001, False), "Wh/m\u00b2": (0.001, False),
    "kWh/m2": (1.0, False), "kWh/m\u00b2": (1.0, False),
}


def energy_unit_scale(unit: str) -> tuple[float, bool]:
    """Return (factor_to_kw_or_kwh, needs_step_hours) for a PVsyst CSV power/energy column unit."""
    if unit in POWER_TO_KW:
        return POWER_TO_KW[unit], True
    return BATCH_ENERGY_TO_KWH.get(unit, 0.0), False


def interval_energy_factor(unit: str, step: float | None) -> float | None:
    """Scale a finite sample to kWh when its unit and any required cadence are known."""
    factor, power = energy_unit_scale(unit)
    if not factor or (power and step is None):
        return None
    return factor * (step / 60 if power else 1.0)


_NATIVE_RESULT_RANGES = {
    "hourly values": 60,
    "daily values": 24 * 60,
    "weekly values": 7 * 24 * 60,
    "monthly values": None,
    "yearly values": None,
}


def native_result_interval(path) -> tuple[str, tuple[datetime, datetime] | None]:
    """Read the native interval declaration and optional inclusive dates from the preamble."""
    with open(path, "rb") as stream:
        for line in stream:
            fields = re.split(rb"[;,]", line.removeprefix(b"\xef\xbb\xbf"), maxsplit=4)
            token = fields[0].strip().lower()
            if token == b"date":
                break
            if token != b"simulation:" or len(fields) < 2:
                continue
            period = fields[1].strip().decode("ascii", errors="replace").lower()
            if len(fields) >= 4 and fields[2].strip().startswith(b"from ") and fields[3].strip().startswith(b"to "):
                try:
                    first = _result_timestamp(fields[2].strip()[5:].decode("ascii") + " 00:00")
                    last = _result_timestamp(fields[3].strip()[3:].decode("ascii") + " 00:00")
                    if last >= first:
                        return period, (first, last + timedelta(days=1))
                except (ValueError, OverflowError):
                    pass
            return period, None
    return "", None


def on_interval_grid(minutes: float, step: float) -> bool:
    return minutes % step == 0


def is_full_result_year(first: datetime, last: datetime, step: float) -> bool:
    midnight = datetime(first.year, 1, 1, tzinfo=first.tzinfo)
    year_minutes = (365 + calendar.isleap(first.year)) * 1440
    return first == midnight and (last - first).total_seconds() / 60 + step == year_minutes


def _summary_step(deltas: Counter, first: datetime, period: str, declared: bool) -> float | None:
    if period in _NATIVE_RESULT_RANGES:
        step = _NATIVE_RESULT_RANGES[period]
        # Some files retain an hourly label after re-export. A regular, finer grid
        # establishes the interval if the preamble gives no simulation dates.
        if period == "hourly values" and not declared and len(deltas) == 1 and sum(deltas.values()) >= 2:
            observed_step = next(iter(deltas))
            if 0 < observed_step < step:
                step = observed_step
    elif deltas:
        step = min(deltas)
        # An undeclared gap can be measured only when adjacent samples establish the grid.
        if len(deltas) > 1 and (deltas[step] < 2 or step > 60):
            return None
    else:
        return None
    if step is None or step <= 0 or any(delta <= 0 or not on_interval_grid(delta, step) for delta in deltas):
        return None
    if step <= 60 and not on_interval_grid(first.minute + first.second / 60, step):
        return None
    return step


def _summary_bounds(first, last, step, declared):
    if step is None:
        return None
    if declared is not None and step <= 60:
        start, end = declared
        duration = (end - start).total_seconds() / 60
        if not start <= first <= last < end or not on_interval_grid(duration, step):
            return None
        return int(duration / step)
    return int((last - first).total_seconds() / 60 / step) + 1


def _stream_summary(path, columns, stats):
    """Project only requested cells when the file exceeds the columnar cache budget."""
    indices, first, previous, count = None, None, None, 0
    deltas: Counter = Counter()
    for headers, stamp, values in _iter_result_cells(path):
        if indices is None:
            _validate_result_columns(headers, columns)
            indices = {name: headers.index(name, 1) - 1 for name in columns}
            first = stamp
        if previous is not None:
            deltas[(stamp - previous).total_seconds() / 60] += 1
        previous, count = stamp, count + 1
        for name, index in indices.items():
            value = _result_number(values[index])
            if math.isfinite(value):
                state = stats[name]
                state["samples"] += 1
                state["sum"] += value
                if not math.isfinite(state["sum"]):
                    raise ValueError(f"{name}: summary arithmetic exceeds finite numeric range")
                state["max"] = max(state["max"], value)
    return headers, first, previous, count, deltas


def summarize_native_results(path, columns: tuple[str, ...]) -> dict:
    """Summarize native values and integrate power and energy channels with known units."""
    units = result_units(path)
    period, declared = native_result_interval(path)
    stats = {name: {"samples": 0, "sum": 0.0, "max": -math.inf} for name in columns}
    table = get_cached_result_table(path, strict=False)
    if table is None:
        headers, first, previous, count, deltas = _stream_summary(path, columns, stats)
    else:
        headers = list(table.headers)
        _validate_result_columns(headers, columns)
        count = table.n_rows
        first, previous = table.timestamp_at(0), table.timestamp_at(count - 1)
        deltas = Counter()
        if table.regular_step_sec is not None:
            deltas[table.regular_step_sec / 60] = count - 1
        elif count > 1:
            stamps = table.timestamps_sec
            deltas.update((b - a) / 60 for a, b in zip(stamps, stamps[1:]))
        for name in stats:
            samples, total, peak = 0, 0.0, -math.inf
            for value in table.column(name):
                if math.isfinite(value):
                    samples += 1
                    total += value
                    if value > peak:
                        peak = value
            if not math.isfinite(total):
                raise ValueError(f"{name}: summary arithmetic exceeds finite numeric range")
            stats[name] = {"samples": samples, "sum": total, "max": peak}
    step = _summary_step(deltas, first, period, declared is not None)
    expected = _summary_bounds(first, previous, step, declared)
    file_complete = count == expected if expected is not None else None
    annual = file_complete is True and is_full_result_year(first, previous, step)
    summary = {}
    ordered = all(delta > 0 for delta in deltas)
    span_samples = expected if expected is not None else count
    for name, state in stats.items():
        samples, unit, observed = state["samples"], units.get(name, ""), None
        factor = interval_energy_factor(unit, step)
        if ordered and samples and name not in _NON_INTEGRABLE_POWER_COLUMNS and factor is not None:
            observed = state["sum"] * factor
            if not math.isfinite(observed):
                raise ValueError(f"{name}: summary arithmetic exceeds finite numeric range")
        complete = samples == span_samples
        summary[name] = {**state, "max": state["max"] if samples else None, "mean": state["sum"] / samples if samples else None,
                         "unit": unit, "missing_samples": span_samples - samples, "coverage": samples / span_samples,
                         "complete": complete, "file_complete": file_complete and complete,
                         "annual_complete": annual and complete, "observed_energy_kwh": observed,
                         "energy_kwh": observed if file_complete and complete else None,
                         **({"mean_note": "Unweighted arithmetic mean across all rows (including nighttime zeros); use pvsyst_diagnose_results weighted_pr for irradiation-weighted annual PR."} if (name == "PR" and samples) else {})}
    return {"columns": headers, "rows": count, "first": str(first), "last": str(previous), "step_minutes": step,
            "expected_samples": expected, "missing_timestamp_samples": expected - count if expected is not None else None,
            "file_complete": file_complete, "annual_complete": annual, "summary": summary}


class RegularResultCsv:
    """Single-pass streaming reader for regular-cadence hourly/sub-hourly PVsyst SFI CSVs."""

    def __init__(
        self,
        csv_path: Path,
        *,
        empty_message: str = "Result CSV has no data rows",
        irregular_message: str = (
            "Result CSV timestamps do not have a regular cadence (missing, duplicate, or out-of-order rows)"
        ),
        required_any_of: tuple[str, ...] = (),
        missing_required_message: str = "",
    ) -> None:
        self.csv_path = csv_path
        self.units: dict[str, str] = result_units(csv_path, strict=True)
        self.headers: list[str] = []
        self.idx: dict[str, int] = {}
        self.col_scale: dict[str, tuple[float, bool]] = {}
        self.rows_count: int = 0
        self.step_minutes: float | None = None
        self._empty_message = empty_message
        self._irregular_message = irregular_message
        self._required_any_of = required_any_of
        self._missing_required_message = missing_required_message

    def cell_kwh_opt(self, row: list, col: str, dt_hours: float) -> float | None:
        """Convert one finite CSV cell to kWh, returning None when column or cell value is blank."""
        col_i = self.idx.get(col)
        if col_i is None:
            return None
        factor, needs_dt = self.col_scale[col]
        if factor == 0.0:
            raise ValueError(f"{col} requires a power or energy unit, got {self.units.get(col, '')!r}")
        raw = row[col_i]
        if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw):
            return None
        return float(raw) * factor * (dt_hours if needs_dt else 1.0)

    def cell_kwh(self, row: list, col: str, dt_hours: float) -> float:
        """Convert one CSV cell to kWh, integrating power units over ``dt_hours``."""
        value = self.cell_kwh_opt(row, col, dt_hours)
        return value if value is not None else 0.0

    def cell_kw(self, row: list, col: str, dt_hours: float) -> float:
        """Convert one CSV cell to kW, dividing energy units by ``dt_hours``."""
        col_i = self.idx.get(col)
        if col_i is None:
            return 0.0
        scale = self.col_kw_scale(col, dt_hours)
        raw = row[col_i]
        if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw):
            return 0.0
        return float(raw) * scale

    def load_columnar(self) -> tuple[ColumnarResultTable, float] | None:
        """Return ``(table, dt_hours)`` from the columnar cache when available and unpatched."""
        if iter_result_csv is not _DEFAULT_ITER_RESULT_CSV:
            return None
        table = get_cached_result_table(self.csv_path, strict=True)
        if table is None:
            return None
        if table.n_rows == 0:
            raise ValueError(self._empty_message)
        self.headers = list(table.headers)
        self.idx = {name: i for i, name in enumerate(table.headers) if i > 0}
        self.col_scale = {col: energy_unit_scale(self.units.get(col, "")) for col in self.idx}
        if self._required_any_of and not any(c in self.idx for c in self._required_any_of):
            raise ValueError(
                self._missing_required_message
                or f"Result CSV must include one of: {', '.join(self._required_any_of)}"
            )
        self.rows_count = table.n_rows
        if table.n_rows == 1:
            self.step_minutes = 60.0
            return table, 1.0
        if table.regular_step_sec is None or table.regular_step_sec <= 0:
            raise ValueError(self._irregular_message)
        self.step_minutes = table.regular_step_sec / 60.0
        return table, self.step_minutes / 60.0

    def col_kwh_scale(self, col: str, dt_hours: float) -> float:
        """Return multiplicative scale converting raw column values to kWh (raises on invalid unit)."""
        factor, needs_dt = self.col_scale[col]
        if factor == 0.0:
            raise ValueError(f"{col} requires a power or energy unit, got {self.units.get(col, '')!r}")
        return factor * (dt_hours if needs_dt else 1.0)

    def col_kw_scale(self, col: str, dt_hours: float) -> float:
        """Return multiplicative scale converting raw column values to kW (raises on invalid unit)."""
        factor, is_power = self.col_scale[col]
        if factor == 0.0:
            raise ValueError(f"{col} requires a power or energy unit, got {self.units.get(col, '')!r}")
        if not is_power and (not math.isfinite(dt_hours) or dt_hours <= 0):
            raise ValueError("dt_hours must be finite and positive for energy to power conversion")
        return factor if is_power else (factor / dt_hours)

    def iter_rows(self, *, validate_all_rows: bool = False):
        """Optionally validate and count remaining CSV rows before raising for cadence."""
        first_row = None
        prev_stamp = None
        step_min: float | None = None
        source = iter_result_csv(self.csv_path, strict=True)
        for headers, row in source:
            if self.rows_count == 0:
                self.headers = list(headers)
                self.idx = {name: i for i, name in enumerate(headers) if i > 0}
                self.col_scale = {col: energy_unit_scale(self.units.get(col, "")) for col in self.idx}
                if self._required_any_of and not any(c in self.idx for c in self._required_any_of):
                    raise ValueError(
                        self._missing_required_message
                        or f"Result CSV must include one of: {', '.join(self._required_any_of)}"
                    )
                first_row = list(row)
                prev_stamp = row[0]
                self.rows_count = 1
                continue
            stamp = row[0]
            delta = (stamp - prev_stamp).total_seconds() / 60.0
            if delta <= 0 or (step_min is not None and abs(delta - step_min) > 1e-6):
                if validate_all_rows:
                    self.rows_count += 1 + sum(1 for _ in source)
                raise ValueError(self._irregular_message)
            if step_min is None:
                step_min = delta
                self.step_minutes = step_min
                dt_hours = step_min / 60.0
                yield first_row[0], first_row, dt_hours
                first_row = None
            dt_hours = step_min / 60.0
            prev_stamp = stamp
            self.rows_count += 1
            yield stamp, row, dt_hours
        if self.rows_count == 0:
            raise ValueError(self._empty_message)
        if first_row is not None:
            self.step_minutes = 60.0
            yield first_row[0], first_row, 1.0


def iter_aligned_result_rows(
    readers: list[RegularResultCsv],
    *,
    count_mismatch_message: str = "Merged result CSVs have different row counts; all portfolio CSVs must align",
    detailed_timestamp_error: bool = False,
):
    """Yield ``(timestamp, dt_hours, per_reader_items)`` across aligned ``RegularResultCsv`` readers."""
    sentinel = object()
    for row_idx, items in enumerate(zip_longest(*(r.iter_rows() for r in readers), fillvalue=sentinel)):
        if any(item is sentinel for item in items):
            raise ValueError(count_mismatch_message)
        stamp, _, dt_hours = items[0]
        for k, (st_k, _, dt_k) in enumerate(items[1:], start=1):
            if st_k != stamp or abs(dt_k - dt_hours) > 1e-6:
                msg = f"Merged result CSV {readers[k].csv_path.name} timestamp mismatch at row {row_idx + 1}"
                if detailed_timestamp_error:
                    msg += f": expected {stamp.isoformat()} (dt={dt_hours:g}h), got {st_k.isoformat()} (dt={dt_k:g}h)"
                raise ValueError(msg)
        yield stamp, dt_hours, items


def annual_summary(path, year, nominal_dc_power_kw):
    """Accept one complete hourly or sub-hourly (5/10/15/30/60 min) calendar year and compute standard grid PR."""
    if type(year) is not int or not 1969 <= year <= 2068:
        raise ValueError("Annual SFI validation requires a year in 1969..2068 (two-digit CSV dates)")
    if (isinstance(nominal_dc_power_kw, bool) or not isinstance(nominal_dc_power_kw, (int, float))
            or not math.isfinite(nominal_dc_power_kw) or nominal_dc_power_kw <= 0):
        raise ValueError("Nominal DC power must be a positive finite kWp value")
    before = fingerprint(path)
    units = result_units(path, strict=True)
    power_info = {name: POWER_UNIT_KIND.get(units.get(name)) for name in ("E_Grid", "EArray", "IL_Pmax")}
    for name in ("EOutInv", "EMVTrfL", "EHVTrfL", "EACOhmL", "EMVOhmL", "EHVOhmL"):
        if name in units:
            power_info[name] = POWER_UNIT_KIND.get(units[name])
    irrad_info = IRRAD_UNIT_KIND.get(units.get("GlobInc"))
    pr_scale = {"ratio": 1, "%": 0.01}.get(units.get("PR"))
    if any(info is None for info in power_info.values()) or irrad_info is None or pr_scale is None:
        raise ValueError("Annual output requires explicit power, irradiance and PR units")

    columns = (*power_info, "GlobInc", "PR")
    first = datetime(year, 1, 1)
    end = datetime(year + 1, 1, 1)

    # Accumulate raw column sums first, inferring step_minutes from rows 1 and 2 on the fly.
    raw_totals = dict.fromkeys(power_info, 0.0)
    raw_irradiation = raw_weighted_pr = raw_dark_tare = 0.0
    indices = None
    step_minutes: int | None = None
    step_delta: timedelta | None = None
    expected = first
    count = 0
    for headers, row in iter_result_csv(path, strict=True):
        if indices is None:
            if len(set(headers)) != len(headers) or any(name not in headers for name in columns):
                raise ValueError("Annual output requires unique E_Grid, EArray, IL_Pmax, GlobInc and PR columns")
            indices = {name: headers.index(name) for name in columns}
            power_indices = [(name, indices[name]) for name in power_info]
            grid, clip, glob, pr = (indices[name] for name in ("E_Grid", "IL_Pmax", "GlobInc", "PR"))
        if count == 0:
            if row[0] != first:
                raise ValueError(f"Annual coverage mismatch at row 1: expected {first}, got {row[0]}")
        elif count == 1:
            delta_sec = (row[0] - first).total_seconds()
            delta_min = delta_sec / 60.0
            if delta_sec <= 0 or delta_min != int(delta_min) or int(delta_min) not in SUPPORTED_ANNUAL_STEPS:
                raise ValueError(
                    f"Annual coverage mismatch at row 2: expected step in {SUPPORTED_ANNUAL_STEPS} min from {first}, got {row[0]}"
                )
            step_minutes = int(delta_min)
            step_delta = timedelta(minutes=step_minutes)
            expected = first + step_delta
        if count >= 1:
            if row[0] != expected or expected >= end:
                raise ValueError(f"Annual coverage mismatch at row {count + 1}: expected {expected}, got {row[0]}")
        g = row[glob]
        for name, index in power_indices:
            value = row[index]
            if not math.isfinite(value):
                raise ValueError(f"Annual output has missing or nonfinite energy/irradiance at {row[0]}")
            raw_totals[name] += value
        if not math.isfinite(g):
            raise ValueError(f"Annual output has missing or nonfinite energy/irradiance at {row[0]}")
        if g < 0 or row[clip] < 0:
            raise ValueError("Annual output contains negative irradiation or clipping loss")
        raw_irradiation += g
        if g:
            if not math.isfinite(row[pr]):
                raise ValueError(f"Annual output has missing PR during irradiation at {row[0]}")
            raw_weighted_pr += g * row[pr] * pr_scale
        elif row[grid] < 0:
            raw_dark_tare += row[grid]
        if step_delta is not None:
            expected += step_delta
        count += 1
    if step_minutes is None or step_delta is None or expected != end:
        raise ValueError(f"Annual output is incomplete: {count} rows; ended at {expected}")

    step_hours = step_minutes / 60.0
    totals = {
        name: raw_totals[name] * base * (step_hours if is_power else 1.0)
        for name, (base, is_power) in power_info.items()
    }
    irrad_base, irrad_is_power = irrad_info
    irrad_factor = irrad_base * (step_hours if irrad_is_power else 1.0)
    irradiation = raw_irradiation * irrad_factor
    weighted_pr = raw_weighted_pr * irrad_factor
    egrid_base, egrid_is_power = power_info["E_Grid"]
    dark_tare_kwh = raw_dark_tare * egrid_base * (step_hours if egrid_is_power else 1.0)

    if irradiation <= 0 or any(not math.isfinite(v) for v in (*totals.values(), irradiation, weighted_pr, dark_tare_kwh)):
        raise ValueError("Annual arithmetic requires positive irradiation and finite totals")
    reference_energy = irradiation * nominal_dc_power_kw
    if not math.isfinite(reference_energy) or reference_energy <= 0:
        raise ValueError("Annual STC reference energy exceeds finite numeric range")
    ratio = totals["E_Grid"] / reference_energy
    native_ratio = weighted_pr / irradiation
    expected_ratio = native_ratio + dark_tare_kwh / reference_energy
    if (not math.isfinite(ratio) or not math.isfinite(expected_ratio)
            or not math.isclose(ratio, expected_ratio, abs_tol=0.002, rel_tol=0)):
        raise ValueError("Native PR disagrees with standard grid-only PR; check capacity, self-consumption or PR correction")
    if before != fingerprint(path):
        raise ValueError("Annual output changed during validation")
    diagnostics = []
    if totals["IL_Pmax"] > 3 * reference_energy:
        diagnostics.append("IL_Pmax exceeds three times STC reference energy; review PV model and sizing.")
    return {"year": year, "rows": count, "first": str(first), "last": str(end - step_delta),
            "diagnostic_flags": diagnostics,
            "step_minutes": step_minutes, "complete_year": True, "sha256": before,
            **{key: totals[col] for col, key in (("EOutInv", "inverter_energy_kwh"), ("EMVTrfL", "mv_transformer_loss_kwh"),
                                                ("EHVTrfL", "hv_transformer_loss_kwh"), ("EACOhmL", "ac_cable_loss_kwh"),
                                                ("EMVOhmL", "mv_cable_loss_kwh"), ("EHVOhmL", "hv_cable_loss_kwh")) if col in totals},
            **({"inverter_minus_grid_kwh": totals["EOutInv"] - totals["E_Grid"]} if "EOutInv" in totals else {}),
            "grid_energy_kwh": totals["E_Grid"], "array_energy_kwh": totals["EArray"],
            "clipping_loss_kwh": totals["IL_Pmax"], "incident_irradiation_kwh_m2": irradiation,
            "nominal_dc_power_kw": nominal_dc_power_kw, "pr_ratio": ratio, "pr_percent": ratio * 100,
            "native_pr_irradiance_weighted_ratio": native_ratio}


def compare_results(baseline, target, columns, *, include_key_periods=False):
    """Compare target minus baseline on identical, strictly increasing timestamps."""
    # A bare string would otherwise be compared character by character as column names.
    if (isinstance(columns, str) or not columns or len(columns) > 64
            or len(set(columns)) != len(columns)):
        raise ValueError("Select 1..64 distinct numeric columns")
    paths = (Path(baseline), Path(target))
    hashes = [fingerprint(path) for path in paths]
    units = [result_units(path, strict=True) for path in paths]
    for name in columns:
        if not units[0].get(name) or units[0].get(name) != units[1].get(name):
            raise ValueError(f"{name}: comparison requires identical explicit units in both files")
    stats = {name: {"baseline_samples": 0, "target_samples": 0, "paired_samples": 0,
                   "paired_baseline_sum": 0.0, "paired_target_sum": 0.0,
                   "paired_delta_sum": 0.0, "min_delta": None, "max_delta": None,
                   "max_abs_delta": None, "max_abs_delta_at": None} for name in columns}
    key_periods = {}
    indices = None
    first = previous = step = None
    regular = True
    count = 0
    with closing(iter_result_csv(paths[0], strict=True, strict_numeric=False)) as left, closing(iter_result_csv(paths[1], strict=True, strict_numeric=False)) as right:
        for pair in zip_longest(left, right):
            if any(item is None for item in pair):
                raise ValueError("Results have different row counts")
            (ha, a), (hb, b) = pair
            if indices is None:
                for headers in (ha, hb):
                    if len(set(headers)) != len(headers) or any(name not in headers[1:] for name in columns):
                        raise ValueError("Comparison requires unambiguous numeric columns in both files")
                indices = [(ha.index(name), hb.index(name)) for name in columns]
                first = str(a[0])
            if a[0] != b[0]:
                raise ValueError(f"Results have different timestamps at row {count + 1}")
            if previous is not None:
                delta = (a[0] - previous).total_seconds() / 60
                if delta <= 0:
                    raise ValueError("Comparison timestamps must be strictly increasing and unique")
                if step is None:
                    step = delta
                elif delta != step:
                    regular = False
            previous = a[0]
            count += 1
            for name, (ia, ib) in zip(columns, indices):
                state = stats[name]
                va, vb = a[ia], b[ib]
                good_a, good_b = math.isfinite(va), math.isfinite(vb)
                state["baseline_samples"] += good_a
                state["target_samples"] += good_b
                if not (good_a and good_b):
                    continue
                difference = vb - va
                state["paired_samples"] += 1
                state["paired_baseline_sum"] += va
                state["paired_target_sum"] += vb
                state["paired_delta_sum"] += difference
                if not (math.isfinite(state["paired_baseline_sum"]) and math.isfinite(state["paired_target_sum"])
                        and math.isfinite(state["paired_delta_sum"])):
                    raise ValueError(f"{name}: comparison arithmetic exceeds finite numeric range")
                if state["min_delta"] is None or difference < state["min_delta"]:
                    state["min_delta"] = difference
                if state["max_delta"] is None or difference > state["max_delta"]:
                    state["max_delta"] = difference
                if state["max_abs_delta"] is None or abs(difference) > state["max_abs_delta"]:
                    timestamp = str(previous)
                    state["max_abs_delta"], state["max_abs_delta_at"] = abs(difference), timestamp
                    if include_key_periods:
                        key_periods[name] = {"column": name, "timestamp": timestamp, "unit": units[0][name],
                                             "baseline": va, "target": vb, "delta": difference}
    if count == 0:
        raise ValueError("Result CSV contains no simulation rows")
    step = step if regular else None
    for name, state in stats.items():
        samples = state["paired_samples"]
        complete = samples == count
        unit = units[0][name]
        power_scale = POWER_TO_KW.get(unit)
        energy_scale = ENERGY_TO_KWH.get(unit)
        if samples and step is not None and power_scale is not None:
            observed = state["paired_delta_sum"] * step / 60 * power_scale
        elif samples and step is not None and energy_scale is not None:
            observed = state["paired_delta_sum"] * energy_scale
        else:
            observed = None
        relative = (state["paired_delta_sum"] / state["paired_baseline_sum"] * 100
                    if samples and state["paired_baseline_sum"] else None)
        if any(value is not None and not math.isfinite(value) for value in (observed, relative)):
            raise ValueError(f"{name}: comparison arithmetic exceeds finite numeric range")
        state.update(unit=units[0][name], missing_pairs=count - samples,
                     paired_coverage=samples / count, complete=complete,
                     mean_delta=state["paired_delta_sum"] / samples if samples else None,
                     paired_relative_change_pct=relative,
                     observed_delta_energy_kwh=observed,
                     delta_energy_kwh=observed if complete else None)
        if not samples:
            for key in ("paired_baseline_sum", "paired_target_sum", "paired_delta_sum"):
                state[key] = None
    if hashes != [fingerprint(path) for path in paths]:
        raise ValueError("Result file changed during comparison; retry with stable files")
    result = {"mode": "comparison", "direction": "target minus baseline",
            "baseline": {"filename": paths[0].name, "sha256": hashes[0]},
            "target": {"filename": paths[1].name, "sha256": hashes[1]},
            "columns": list(columns), "rows": count, "first": first, "last": str(previous),
            "step_minutes": step, "summary": stats}
    if include_key_periods:
        result["key_periods"] = [key_periods[name] for name in columns if name in key_periods]
    return result


def resolve_load_step(
    reader: RegularResultCsv, row: list, dt_k: float, *,
    has_import: bool, has_solar: bool, has_signed_net: bool, e_user_k: float,
) -> tuple[float, float, bool]:
    """Return (grid_import_kwh, self_consumed_kwh, inferable) for one load CSV row."""
    if has_import and (v := reader.cell_kwh_opt(row, "EFrGrid", dt_k)) is not None:
        imp = max(0.0, v)
        return imp, max(0.0, e_user_k - imp), True
    if has_solar and (v := reader.cell_kwh_opt(row, "E_Solar", dt_k)) is not None:
        imp = max(0.0, e_user_k - max(0.0, v))
        return imp, max(0.0, e_user_k - imp), True
    if has_signed_net and (v := reader.cell_kwh_opt(row, "E_Grid", dt_k)) is not None:
        imp = max(0.0, -v)
        return imp, max(0.0, e_user_k - imp), True
    return 0.0, 0.0, False
