"""Read-only comparison of interval meter CSVs against native SFI energy boundaries."""
from __future__ import annotations

import csv
import math
import re
from bisect import bisect_left
from collections import Counter
from collections.abc import Iterable, Iterator
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, tzinfo
from itertools import chain, groupby
from operator import itemgetter
from pathlib import Path
from typing import Literal, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pvsyst_auto.engineering._meter_field_validation import field_validation, physical_coverage, relative_errors
from pvsyst_auto.native.cli import iter_result_csv, result_units
from pvsyst_auto.results import (
    ENERGY_BOUNDARY_COLUMNS, interval_energy_factor, is_full_result_year, native_result_interval, on_interval_grid,
)


class MeterComparisonOptions(Protocol):
    """Validated source and interval settings consumed by the comparison."""

    boundary: Literal["grid_ac", "inverter_ac", "array_dc"]
    timestamp_column: str
    value_column: str
    unit: Literal["W", "kW", "Wh", "kWh", "MWh", "GWh"]
    step_minutes: int
    timestamp_label: Literal["start", "end"]
    timezone: str
    simulation_timezone: str
    timestamp_format: str | None
    simulation_step_minutes: int
    interval_minutes: int
    missing_values: list[str | int | float]
    quality_column: str | None
    invalid_quality_values: list[str | int | float]
    quality_min: int | float | None
    quality_max: int | float | None


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_FIXED_ZONE = re.compile(r"(?:UTC)?([+-])([01]\d|2[0-3]):([0-5]\d)")
_ISO_TIMESTAMP = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?P<fraction>\.\d{1,6})?)?"
    r"(?P<offset>Z|[+-]\d{2}:?\d{2})?"
)
_MAX_GAP_EXAMPLES = 20

_Sample = tuple[float | None, str | None]
_Row = tuple[int, tuple, _Sample]


def _time_zone(name: str, field_name: str) -> tzinfo:
    if name == "UTC":
        return timezone.utc
    if offset := _FIXED_ZONE.fullmatch(name):
        minutes = 60 * int(offset[2]) + int(offset[3])
        return timezone(timedelta(minutes=minutes if offset[1] == "+" else -minutes))
    if "/" in name and "\\" not in name:
        try:
            return ZoneInfo(name)
        except (ValueError, ZoneInfoNotFoundError):
            pass
    raise ValueError(f"Invalid {field_name} {name!r}; use UTC, a fixed offset like UTC-05:00, or an IANA zone")


def _utc_minute(stamp: datetime, zone: tzinfo, source: str) -> int:
    if stamp.second or stamp.microsecond:
        raise ValueError(f"{source} timestamp {stamp.isoformat()} must be on a whole minute")
    if stamp.tzinfo is not None:
        local = stamp.astimezone(zone)
        if local.replace(tzinfo=None) != stamp.replace(tzinfo=None) or local.utcoffset() != stamp.utcoffset():
            raise ValueError(f"{source} timestamp offset disagrees with the declared timezone at {stamp.isoformat()}")
        utc = stamp.astimezone(timezone.utc)
    elif isinstance(zone, timezone):
        utc = stamp.replace(tzinfo=zone).astimezone(timezone.utc)
    else:
        utc = stamp.replace(tzinfo=zone, fold=0).astimezone(timezone.utc)
        alternative = stamp.replace(tzinfo=zone, fold=1).astimezone(timezone.utc)
        if utc != alternative:
            matches = [item for item in (utc, alternative) if item.astimezone(zone).replace(tzinfo=None) == stamp]
            problem = "an ambiguous" if matches else "a nonexistent"
            raise ValueError(f"{source} has {problem} local timestamp at {stamp.isoformat()}; use explicit valid offsets or a fixed standard-time zone")
    delta = utc - _EPOCH
    if delta.seconds % 60:
        raise ValueError(f"{source} timezone offset is not on a whole minute at {stamp.isoformat()}")
    return delta.days * 1440 + delta.seconds // 60


def _energy_scale(unit: str, step: int) -> float:
    factor = interval_energy_factor(unit, step)
    if factor is None:
        raise ValueError(f"Unsupported simulation boundary unit {unit!r}; expected interval power or energy")
    return factor


def _cell(raw: str) -> str | float:
    value = raw.strip()
    try:
        number = float(value)
    except ValueError:
        return value
    return number if math.isfinite(number) else value


def _meter_sample(value: str | float, quality: str | float | None, options: MeterComparisonOptions,
                  missing: set, invalid_quality: set, scale: float) -> _Sample:
    blank = value == "" or value in missing
    if not blank and not isinstance(value, float):
        try:
            float(value)
        except ValueError:
            return None, "non_numeric_value"
        return None, "non_finite_value"
    if quality not in (None, ""):
        if quality in invalid_quality:
            return None, "invalid_quality_value"
        if isinstance(quality, float):
            if options.quality_min is not None and quality < options.quality_min:
                return None, "quality_below_min"
            if options.quality_max is not None and quality > options.quality_max:
                return None, "quality_above_max"
        elif not blank and (options.quality_min is not None or options.quality_max is not None):
            return None, "non_numeric_quality"
    if blank:
        return None, "missing_value"
    if quality == "":
        return None, "missing_quality"
    energy = value * scale
    if not math.isfinite(energy):
        return None, "non_finite_energy"
    return energy, None


def _meter_timestamp(raw: str, fmt: str | None) -> datetime:
    if fmt is not None:
        return datetime.strptime(raw, fmt)
    match = _ISO_TIMESTAMP.fullmatch(raw)
    if match is None:
        raise ValueError
    # Normalize ISO forms that Python 3.10's fromisoformat does not accept.
    offset = match["offset"]
    if offset == "Z":
        raw = raw[:-1] + "+00:00"
    elif offset and len(offset) == 5:
        raw = raw[:-2] + ":" + raw[-2:]
    if fraction := match["fraction"]:
        end = match.end("fraction")
        raw = raw[:end] + "0" * (7 - len(fraction)) + raw[end:]
    return datetime.fromisoformat(raw)


def _read_meter(path: Path, zone: tzinfo, options: MeterComparisonOptions) -> Iterator[_Row]:
    columns = [options.timestamp_column, options.value_column]
    if options.quality_column is not None:
        columns.append(options.quality_column)
    fmt = options.timestamp_format
    if fmt is not None:
        directives = set(re.findall(r"%([A-Za-z%])", fmt))
        if (not directives.intersection({"Y", "y"}) or not {"m", "d", "M"} <= directives
                or not ("H" in directives or {"I", "p"} <= directives) or "Z" in directives):
            raise ValueError("timestamp_format must explicitly specify year, month, day, hour and minute; use %z for an offset")
    missing = {_cell(str(code)) for code in options.missing_values}
    invalid_quality = {_cell(str(code)) for code in options.invalid_quality_values}
    scale = _energy_scale(options.unit, options.step_minutes)
    end_shift = options.step_minutes if options.timestamp_label == "end" else 0
    with path.open(encoding="utf-8-sig", newline="") as stream:
        candidates = []
        for delim in (",", ";"):
            stream.seek(0)
            reader = csv.reader(stream, delimiter=delim)
            header = next(([cell.strip() for cell in row] for row in reader if any(cell.strip() for cell in row)), [])
            if all(name in header for name in columns):
                candidates.append(delim)
        if len(candidates) != 1:
            raise ValueError(f"Meter CSV needs an unambiguous comma/semicolon header containing {columns!r}")
        stream.seek(0)
        reader = csv.reader(stream, delimiter=candidates[0], strict=True)
        try:
            header = next([cell.strip() for cell in row] for row in reader if any(cell.strip() for cell in row))
            if len(set(header)) != len(header):
                raise ValueError("Duplicate column names in meter CSV header")
            indices = [header.index(name) for name in columns]
            for row in reader:
                if not any(cell.strip() for cell in row):
                    continue
                source = f"Meter CSV row {reader.line_num}"
                if len(row) != len(header):
                    raise ValueError(f"{source} has {len(row)} fields; expected {len(header)}")
                raw_time = row[indices[0]].strip()
                try:
                    stamp = _meter_timestamp(raw_time, fmt)
                except ValueError:
                    raise ValueError(f"{source} has invalid timestamp {raw_time!r}; use ISO 8601 or timestamp_format") from None
                start = _utc_minute(stamp, zone, source) - end_shift
                value = _cell(row[indices[1]])
                quality = _cell(row[indices[2]]) if len(indices) == 3 else None
                yield start, (value, quality), _meter_sample(value, quality, options, missing, invalid_quality, scale)
        except csv.Error as exc:
            raise ValueError(f"Malformed meter CSV at row {reader.line_num}: {exc}") from None


def _read_simulation(rows: Iterable, column_idx: int, first_minute: int, zone: tzinfo, scale: float) -> Iterator[_Row]:
    for index, (_, row) in enumerate(rows):
        stamp, raw = row[0], row[column_idx]
        minute = _utc_minute(stamp, zone, "Simulation") if index else first_minute
        value = raw * scale
        if math.isfinite(value):
            yield minute, (raw,), (value, None)
        else:
            yield minute, (None,), (None, "invalid_simulation_value")


def _iso(minute: int, zone: tzinfo = timezone.utc) -> str:
    return (_EPOCH + timedelta(minutes=minute)).astimezone(zone).isoformat(timespec="minutes")


@dataclass
class _Series:
    complete: dict[int, float] = field(default_factory=dict)
    excluded: Counter[str] = field(default_factory=Counter)
    first: int | None = None
    last: int | None = None
    rows: int = 0
    observed: int = 0
    valid: int = 0
    duplicates: int = 0
    outside: int = 0


def _slots(rows: Iterable[_Row], step: int, anchor: int, source: str, series: _Series,
           window: tuple[int, int] | None) -> Iterator[tuple[int, _Sample]]:
    previous = None
    for minute, repeated in groupby(rows, key=itemgetter(0)):
        if not on_interval_grid(minute - anchor, step):
            raise ValueError(f"{source} timestamp {_iso(minute)} is off the declared {step}-minute grid (check timestamp label, zone and mixed cadence)")
        if previous is not None and minute < previous:
            raise ValueError(f"{source} timestamps must be ordered by UTC; unexpected timestamp {_iso(minute)}")
        if series.first is None:
            series.first = minute
        previous = series.last = minute
        _, key, sample = next(repeated)
        duplicate_rows, conflict = 0, False
        for _, other_key, _ in repeated:
            duplicate_rows += 1
            conflict = conflict or other_key != key
        series.rows += 1 + duplicate_rows
        if window is not None and not window[0] <= minute < window[1]:
            series.outside += 1
            continue
        series.duplicates += duplicate_rows
        yield minute, (None, "duplicate_conflict") if conflict else sample


def _aggregate(rows: Iterable[_Row], step: int, interval: int, anchor: int, source: str,
               window: tuple[int, int] | None = None) -> _Series:
    series = _Series()
    slots = _slots(rows, step, anchor, source, series, window)
    for bucket, samples in groupby(slots, key=lambda entry: entry[0] - (entry[0] - anchor) % interval):
        values = []
        for _, (value, reason) in samples:
            series.observed += 1
            if reason is not None:
                series.excluded[reason] += 1
            else:
                values.append(value)
        series.valid += len(values)
        if len(values) == interval // step:
            series.complete[bucket] = _sum(values)
    return series


def _sum(values: Iterable[float]) -> float:
    try:
        return math.fsum(values)
    except OverflowError:
        raise ValueError("Energy magnitude exceeds the comparison's numeric range") from None


def _gaps(complete: Iterable[int], window: tuple[int, int], interval: int) -> dict:
    cursor, end = window
    ranges, missing, longest = [], 0, 0
    count = 0
    for following in chain(complete, (end,)):
        if following > cursor:
            length = (following - cursor) // interval
            count += 1
            missing += length
            longest = max(longest, length)
            if len(ranges) < _MAX_GAP_EXAMPLES:
                ranges.append({"start_utc": _iso(cursor), "end_utc_exclusive": _iso(following), "intervals": length})
        cursor = following + interval
    return {"missing_intervals": missing, "range_count": count, "longest_gap_intervals": longest,
            "ranges_truncated": count > len(ranges), "ranges": ranges}


def _audit(series: _Series, zone: tzinfo, step: int, window: tuple[int, int], interval: int) -> dict:
    expected = (window[1] - window[0]) // step
    last_end = series.last + step if series.last is not None else None
    return {
        "first_sample_start": _iso(series.first, zone) if series.first is not None else None,
        "last_sample_end_exclusive": _iso(last_end, zone) if last_end is not None else None,
        "first_sample_start_utc": _iso(series.first) if series.first is not None else None,
        "last_sample_end_utc_exclusive": _iso(last_end) if last_end is not None else None,
        "rows_read": series.rows,
        "outside_window_samples": series.outside,
        "expected_samples": expected,
        "observed_samples": series.observed,
        "valid_samples": series.valid,
        "missing_samples": expected - series.observed,
        "duplicate_rows": series.duplicates,
        "excluded_samples_by_reason": dict(sorted(series.excluded.items())),
        "complete_intervals": len(series.complete),
        "gaps": _gaps(series.complete, window, interval),
    }


def _metrics(pairs: list[int], simulation: _Series, meter: _Series) -> dict:
    keys = ("simulation_kwh", "meter_kwh", "mae_kwh", "rmse_kwh", "bias_kwh")
    if not pairs:
        return dict.fromkeys(keys)
    predicted = [simulation.complete[key] for key in pairs]
    measured = [meter.complete[key] for key in pairs]
    errors = [a - b for a, b in zip(predicted, measured)]
    peak = max(map(abs, errors))
    if not math.isfinite(peak):
        raise ValueError("Energy error exceeds the comparison's numeric range")
    n = len(errors)
    rmse = peak * math.sqrt(_sum((error / peak) ** 2 for error in errors) / n) if peak else 0.0
    return dict(zip(keys, (_sum(predicted), _sum(measured), _sum(abs(error) / n for error in errors),
                           rmse, _sum(error / n for error in errors))))


def _monthly(pairs: list[int], simulation: _Series, meter: _Series, window: tuple[int, int],
             interval: int, zone: tzinfo) -> list[dict]:
    """Group interval starts by simulation-local month, including months without pairs."""
    start, end = window
    offset = 0
    monthly = []
    while start < end:
        local = (_EPOCH + timedelta(minutes=start)).astimezone(zone)
        following = datetime(local.year + (local.month == 12), local.month % 12 + 1, 1, tzinfo=zone)
        boundary = (following.astimezone(timezone.utc) - _EPOCH) // timedelta(minutes=1)
        stop = min(end, boundary)
        expected = (stop - start + interval - 1) // interval
        limit = bisect_left(pairs, stop, lo=offset)
        keys = pairs[offset:limit]
        bias, nrmse = relative_errors(_metrics(keys, simulation, meter), len(keys))
        monthly.append({"month": local.strftime("%Y-%m"), "paired_intervals": len(keys),
                        "expected_intervals": expected, "signed_bias_pct": bias, "nrmse_pct": nrmse})
        offset = limit
        start += expected * interval
    return monthly


def compare_meter(sim_path: Path, meter_path: Path, sim_folder: str, options: MeterComparisonOptions,
                  *, checked_coverage: dict | None = None) -> dict:
    """Compare signed interval energy using only complete, aligned samples from both files."""
    coverage = physical_coverage(options, checked_coverage)
    sim_zone = _time_zone(options.simulation_timezone, "simulation_timezone")
    meter_zone = _time_zone(options.timezone, "timezone")
    sim_step, meter_step, interval = options.simulation_step_minutes, options.step_minutes, options.interval_minutes
    column = ENERGY_BOUNDARY_COLUMNS[options.boundary]
    units = result_units(sim_path, strict=True)
    period, declared = native_result_interval(sim_path)
    if period == "hourly values" and sim_step != 60:
        raise ValueError("Native SFI declares hourly values; simulation_step_minutes must be 60")
    if period in ("daily values", "weekly values", "monthly values", "yearly values"):
        raise ValueError("Native SFI must contain hourly or sub-hourly interval values")
    if column not in units:
        raise ValueError(f"Boundary {options.boundary!r} requires native SFI column {column!r}")
    unit = units[column]
    scale = _energy_scale(unit, sim_step)
    with closing(iter_result_csv(sim_path, strict=True, strict_numeric=False)) as rows:
        headers, first_row = next(rows)
        if len(set(headers)) != len(headers):
            raise ValueError("Duplicate column names in SFI result header")
        first_minute = _utc_minute(first_row[0], sim_zone, "Simulation")
        anchor = first_minute - first_row[0].minute
        sim_rows = _read_simulation(chain(((headers, first_row),), rows), headers.index(column), first_minute, sim_zone, scale)
        simulation = _aggregate(sim_rows, sim_step, interval, anchor, "Simulation")
    first_local = (_EPOCH + timedelta(minutes=simulation.first)).astimezone(sim_zone)
    last_local = (_EPOCH + timedelta(minutes=simulation.last)).astimezone(sim_zone)
    first_expected, last_expected = simulation.first, simulation.last + sim_step
    if declared is not None:
        first_expected, last_expected = (_utc_minute(stamp, sim_zone, "Simulation") for stamp in declared)
    file_expected = (last_expected - first_expected) // sim_step
    file_complete = (simulation.duplicates == 0 and file_expected == simulation.valid and first_expected == simulation.first
                     and last_expected == simulation.last + sim_step)
    start = simulation.first - (simulation.first - anchor) % interval
    end = simulation.last - (simulation.last - anchor) % interval + interval
    window = (start, end)
    with closing(_read_meter(meter_path, meter_zone, options)) as meter_rows:
        meter = _aggregate(meter_rows, meter_step, interval, anchor, "Meter CSV", window)
    pairs = sorted(simulation.complete.keys() & meter.complete.keys())
    expected = (end - start) // interval
    comparison = {
        "status": "ok" if pairs else "no_complete_pairs",
        "boundary": options.boundary,
        "physical_coverage": coverage,
        "evidence_tier": ("statistical_only_unverified_scope" if coverage["status"] == "unverified"
                          else "declared_scope_comparison"),
        "unit": "kWh",
        "interval_minutes": interval,
        "error_direction": "simulation_minus_meter",
        "window": {"start_utc": _iso(start), "end_utc_exclusive": _iso(end),
                   "start_simulation_local": _iso(start, sim_zone), "end_simulation_local_exclusive": _iso(end, sim_zone)},
        "expected_intervals": expected,
        "paired_intervals": len(pairs),
        "excluded_intervals": expected - len(pairs),
        "coverage_fraction": len(pairs) / expected,
        "first_paired_start_utc": _iso(pairs[0]) if pairs else None,
        "last_paired_end_utc_exclusive": _iso(pairs[-1] + interval) if pairs else None,
        "paired_gaps": _gaps(pairs, window, interval),
        "metrics": _metrics(pairs, simulation, meter),
        "simulation": {"csv_name": sim_path.name, "folder": sim_folder, "column": column, "unit": unit,
                       "timezone": options.simulation_timezone, "timestamp_label": "start", "step_minutes": sim_step,
                       "file_expected_samples": file_expected, "file_complete": file_complete,
                       "annual_complete": file_complete and is_full_result_year(first_local, last_local, sim_step),
                       **_audit(simulation, sim_zone, sim_step, window, interval)},
        "meter": _audit(meter, meter_zone, meter_step, window, interval),
    }
    monthly = _monthly(pairs, simulation, meter, window, interval, sim_zone)
    validation = field_validation(comparison, getattr(options, "field_evidence", None), first_local.year, monthly)
    comparison["field_validation"] = validation
    comparison["field_validation_eligible"] = validation["status"] == "assessed"
    return comparison
