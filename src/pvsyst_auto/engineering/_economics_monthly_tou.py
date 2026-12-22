"""Interval-based, pure-PV energy and revenue profiles for calendar TOU phases."""
from __future__ import annotations

import csv
import re
from bisect import bisect_right
from datetime import datetime, timedelta
from itertools import zip_longest
from math import isfinite

from pvsyst_auto.project.paths import is_reparse_point, workspace_file
from math import fsum
from pathlib import Path

from pvsyst_auto.engineering._settlement_fast import compile_tou_rate_table
from pvsyst_auto.results import RegularResultCsv, iter_aligned_result_rows, resolve_load_step
from pvsyst_auto.validation import finite_number

CSV_REQUIRED = "calendar TOU phases require full-year hourly CSVs"
_FIELDS = {"name", "hours", "months", "day_type", "import_rate", "export_rate"}


def _indices(value: object, field: str, lo: int, hi: int) -> list[int]:
    if (not isinstance(value, list) or not value
            or any(type(i) is not int or not lo <= i <= hi for i in value)):
        raise ValueError(f"{field} must be a non-empty list of integers in {lo}..{hi}")
    return sorted(set(value))


def validate_phase_tou_periods(raw_periods, *, import_tariff: float, feed_in_tariff: float,
                               name: str) -> list[dict]:
    """Validate a phase schedule; a timestamp may belong to at most one rule."""
    if not isinstance(raw_periods, list) or not 1 <= len(raw_periods) <= 24:
        raise ValueError(f"{name} requires 1..24 TOU periods")
    buy = finite_number(import_tariff, "import_tariff", minimum=0)
    sell = finite_number(feed_in_tariff, "feed_in_tariff", minimum=0)
    rates = {"default": (buy, sell)}
    occupied: set[tuple[int, int, int]] = set()
    result = []
    for i, item in enumerate(raw_periods):
        prefix = f"{name}[{i}]"
        if not isinstance(item, dict) or set(item) - _FIELDS:
            raise ValueError(f"{prefix} must be an object with only supported TOU fields")
        label = item.get("name", f"period_{i + 1}")
        if not isinstance(label, str) or not label.strip():
            raise ValueError(f"{prefix}.name must be a nonempty string")
        label = label.strip()
        hours = _indices(item.get("hours"), f"{prefix}.hours", 0, 23)
        months = item.get("months")
        if months is not None:
            months = _indices(months, f"{prefix}.months", 1, 12)
        day = item.get("day_type", "all")
        if day not in ("all", "weekday", "weekend"):
            raise ValueError(f"{prefix}.day_type must be all, weekday or weekend")
        imp, exp = (finite_number(default if item.get(key) is None else item[key],
                                  f"{prefix}.{key}", minimum=0)
                    for key, default in (("import_rate", buy), ("export_rate", sell)))
        if rates.setdefault(label, (imp, exp)) != (imp, exp):
            raise ValueError(f"{prefix}: {label!r} has different rates")
        days = (0, 1) if day == "all" else (int(day == "weekend"),)
        slots = {(m, d, h) for m in months or range(1, 13) for d in days for h in hours}
        if occupied & slots:
            raise ValueError(f"{prefix} overlaps an earlier TOU period")
        occupied.update(slots)
        result.append(dict(name=label, hours=hours, months=months, day_type=day,
                           import_rate=imp, export_rate=exp))
    return result


def _interval(reader, row, dt, ratio, imp, exp):
    """Apply annual settlement precedence per source, before portfolio weighting."""
    idx = reader.idx

    def cell(key):
        value = reader.cell_kwh_opt(row, key, dt)
        if value is None:
            raise ValueError(f"{reader.csv_path.name}: missing or non-finite {key}")
        return value

    export = max(0., cell("EToGrid" if "EToGrid" in idx else "E_Grid"))
    if "E_User" in idx:
        load = max(0., cell("E_User"))
        imported, consumed, verified = resolve_load_step(
            reader, row, dt, has_import="EFrGrid" in idx, has_solar="E_Solar" in idx,
            has_signed_net="E_Grid" in idx, e_user_k=load)
        return export + consumed, export * exp + ((load - imported) * imp if verified else 0.), not verified
    if "EFrGrid" in idx:
        auxiliary = max(0., cell("EFrGrid"))
    else:
        auxiliary = max(0., -cell("E_Grid")) if "E_Grid" in idx else 0.
    consumed = export * ratio
    return export, (export - consumed) * exp + (consumed - auxiliary) * imp, False


def settle_monthly_tou_profile(paths: list[Path], weights: list[float] | None, *,
                               tou_periods: list[dict], import_tariff: float, feed_in_tariff: float,
                               self_consumption_ratio: float | None) -> dict:
    """Settle aligned CSVs at their native cadence; preserve annual portfolio multipliers."""
    if not paths:
        raise ValueError(CSV_REQUIRED)
    if weights is None:
        weights = [1.] * len(paths)
    if len(weights) != len(paths):
        raise ValueError("CSV weights and paths must have identical length")
    weights = [finite_number(w, "csv_weights", positive=True) for w in weights]
    ratio = (0. if self_consumption_ratio is None else
             finite_number(self_consumption_ratio, "self_consumption_ratio", minimum=0, maximum=1))
    rules = validate_phase_tou_periods(tou_periods, import_tariff=import_tariff,
                                       feed_in_tariff=feed_in_tariff, name="tou_periods")
    lookup = compile_tou_rate_table(dict(mode="tou", tou_schedule=rules, import_tariff=import_tariff,
                                         feed_in_tariff=feed_in_tariff))
    readers = [RegularResultCsv(path, required_any_of=("EToGrid", "E_Grid")) for path in paths]
    months: list[dict] = [{} for _ in range(12)]
    start = stop = None
    step = 0.
    uninferable = False
    for stamp, step, items in iter_aligned_result_rows(readers):
        if step > 1:
            raise ValueError(CSV_REQUIRED)
        if start is None:
            start = stamp
        stop = stamp
        label, buy, sell = lookup[stamp.month * 48 + int(stamp.weekday() >= 5) * 24 + stamp.hour]
        bucket = months[stamp.month - 1].setdefault(label, [0., 0.])
        for reader, weight, (_, row, dt) in zip(readers, weights, items):
            energy, revenue, unknown = _interval(reader, row, dt, ratio, buy, sell)
            bucket[0] += weight * energy
            bucket[1] += weight * revenue
            uninferable |= unknown
    if start is None or stop is None:
        raise ValueError(CSV_REQUIRED)
    # A full regular year can start in any month. Its exclusive end must be its anniversary.
    try:
        anniversary = start.replace(year=start.year + 1)
    except ValueError:  # Feb 29 rolls into March in a non-leap year.
        anniversary = start.replace(year=start.year + 1, month=3, day=1)
    if stop + timedelta(hours=step) != anniversary:
        raise ValueError(CSV_REQUIRED)
    order = list(dict.fromkeys(rule["name"] for rule in rules))
    if "default" not in order and any("default" in month for month in months):
        order.append("default")
    warnings = []
    if uninferable:
        warnings.append("E_User without a valid import, solar or signed grid reading: avoided import excluded.")
    if self_consumption_ratio is None and not any("E_User" in reader.idx for reader in readers):
        warnings.append("CSV has no E_User and no phase self_consumption_ratio; PV generation valued at export rates.")
    return dict(monthly_energy=[fsum(v[0] for v in month.values()) for month in months],
                monthly_revenue=[fsum(v[1] for v in month.values()) for month in months],
                monthly_periods=[{k: tuple(v) for k, v in month.items()} for month in months],
                period_order=order, warnings=warnings)

_UNITS = {"wh": (.001, False), "kwh": (1., False), "mwh": (1000., False),
          "w": (.001, True), "kw": (1., True), "mw": (1000., True)}
_LOAD = re.compile(r"(?:e_user|e_load|load|power)(?:[_ ]?(wh|kwh|mwh|w|kw|mw))?$", re.I)


def _load_file(workspace, name):
    if workspace is None:
        raise ValueError("calendar.load_profile_csv requires workspace")
    for folder in ("UserData", "Results"):
        raw = Path(workspace) / folder / name
        if is_reparse_point(raw.parent) or is_reparse_point(raw):
            raise ValueError("calendar.load_profile_csv cannot be a symlink")
        path = workspace_file(Path(workspace), folder, name, ".csv")
        if path.is_file():
            return path
    raise FileNotFoundError(name)


def _load_rows(path):
    with path.open(encoding="utf-8-sig", newline="") as fh:
        for line in fh:
            delim = ";" if ";" in line else ","
            headers = [c.strip().lower() for c in next(csv.reader([line], delimiter=delim))]
            matches = [(i, _LOAD.fullmatch(c)) for i, c in enumerate(headers) if _LOAD.fullmatch(c)]
            if matches:
                break
        else:
            raise ValueError("No load column in load profile")
        if len(matches) != 1:
            raise ValueError("Ambiguous load profile columns")
        idx, match = matches[0]
        time_idx = next((i for i, c in enumerate(headers) if c in ("timestamp", "date", "datetime", "hour")), None)
        indexed = time_idx is not None and headers[time_idx] == "hour"
        unit = match.group(1) or ("kwh" if headers[idx].startswith("e_") else "kw")
        first = True
        for row in csv.reader(fh, delimiter=delim):
            if not any(c.strip() for c in row):
                continue
            if len(row) <= max(idx, time_idx or 0):
                raise ValueError("Incomplete load profile row")
            value = row[idx].strip()
            cell = value.strip("[]").lower()
            if first and cell in _UNITS:
                unit, first = cell, False
                continue
            first = False
            n = float(value.replace(",", ".") if delim == ";" else value)
            if not isfinite(n) or n < 0:
                raise ValueError("Load must be finite and non-negative")
            stamp = row[time_idx].strip() if time_idx is not None else None
            yield stamp, n, _UNITS[unit], indexed


def _check_stamp(raw, stamp):
    # Fast paths cover the common ISO and PVsyst encodings.
    try:
        parts = raw.split() if "T" not in raw else []
        if parts and ("/" in raw or "." in parts[0]):
            fields, time = parts
            d, m, y = map(int, re.split(r"[./]", fields))
            if y < 100:
                y += 2000
            h, minute, *sec = map(int, time.split(":"))
            parsed = datetime(y, m, d, h, minute, sec[0] if sec else 0)
        else:
            parsed = datetime.fromisoformat(raw)
        if parsed.tzinfo or parsed.replace(year=stamp.year) != stamp:
            raise ValueError()
    except (ValueError, OverflowError):
        raise ValueError("Load and PV timestamps are not aligned") from None


def external_profile(paths, weights, workspace, name, *, peak_samples=None):
    if not paths:
        raise ValueError("calendar.load_profile_csv requires full-year PV CSVs")
    readers = [RegularResultCsv(p, required_any_of=("EToGrid", "E_Grid")) for p in paths]
    weights = [1.] * len(paths) if weights is None else weights
    if len(weights) != len(paths):
        raise ValueError("CSV weights and paths must have identical length")
    rows, months = [], [0.] * 12
    indexed_offset = None
    no_stamp = False
    for pv, load in zip_longest(iter_aligned_result_rows(readers), _load_rows(_load_file(workspace, name))):
        if pv is None or load is None:
            raise ValueError("Load and PV row counts must match")
        stamp, dt, items = pv
        raw, n, (factor, power), indexed = load
        if raw is None or (indexed and raw.isdigit()):
            no_stamp = True
            if raw is not None:
                if indexed_offset is None:
                    indexed_offset = int(raw)
                if indexed_offset not in (0, 1) or int(raw) != len(rows) + indexed_offset:
                    raise ValueError("Load hour indices must be sequential")
        else:
            _check_stamp(raw, stamp)
        if dt > 1:
            raise ValueError(CSV_REQUIRED)
        energy = fsum(w * _interval(reader, row, step, 0., 0., 0.)[0]
                      for w, reader, (_, row, step) in zip(weights, readers, items))
        kwh = n * factor * (dt if power else 1.)
        if peak_samples is not None:
            # At a given PV power only the largest load can set a billed peak.
            month = peak_samples[stamp.month - 1]
            power = energy / dt
            month[power] = max(month.get(power, 0.), kwh / dt)
        rows.append((stamp, energy, kwh))
        months[stamp.month - 1] += energy
    if not rows or (no_stamp and (len(rows) not in (8760, 8784) or dt != 1)):
        raise ValueError("Load profile requires a full year of aligned steps")
    start = rows[0][0]
    try:
        end = start.replace(year=start.year + 1)
    except ValueError:
        end = start.replace(year=start.year + 1, month=3, day=1)
    if rows[-1][0] + timedelta(hours=dt) != end:
        raise ValueError(CSV_REQUIRED)
    return rows, months, fsum(r[2] for r in rows)


def load_curves(rows, phase):
    """Piecewise-linear sum of min(scale*pv, load), grouped by rate and month."""
    rules = phase["tou_periods"]
    buy, sell = phase["import_tariff"], phase["feed_in_tariff"]
    lookup = compile_tou_rate_table(dict(mode="tou", tou_schedule=rules, import_tariff=buy,
                                         feed_in_tariff=sell)) if rules else None
    months = [{} for _ in range(12)]
    for stamp, pv, load in rows:
        key = lookup[stamp.month * 48 + int(stamp.weekday() >= 5) * 24 + stamp.hour] if lookup else ("default", buy, sell)
        bucket = months[stamp.month - 1].setdefault(tuple(key), [])
        if pv > 0:
            bucket.append((load / pv, pv, load))
    curves = []
    for groups in months:
        month = []
        for key, samples in groups.items():
            knots, pvsum, loadsum = [], [0.], [0.]
            for knot, pv, load in sorted(samples):
                knots.append(knot)
                pvsum.append(pvsum[-1] + pv)
                loadsum.append(loadsum[-1] + load)
            month.append((*key, knots, pvsum, loadsum))
        curves.append(month)
    return curves


def load_settle(curves, scale, feed=False, periods=None, multiplier=1.):
    revenue = consumed = 0.
    for label, buy, sell, knots, pvsum, loadsum in curves:
        j = bisect_right(knots, scale)
        energy = scale * pvsum[-1]
        used = 0. if feed else loadsum[j] + scale * (pvsum[-1] - pvsum[j])
        gross = (used * buy + (energy - used) * sell) * multiplier
        revenue += gross
        consumed += used
        if periods is not None:
            row = periods.setdefault(label, [0., 0.])
            row[0] += energy
            row[1] += gross
    return revenue, consumed


def demand_peaks(samples):
    """Drop intervals dominated for every nonnegative PV yield multiplier."""
    retained = []
    highest = 0.
    for pv_kw, load_kw in sorted(samples.items()):
        if load_kw > highest:
            retained.append((pv_kw, load_kw))
            highest = load_kw
    return highest, retained


def peak_reduction(curve, scale):
    base, samples = curve
    actual = max((load - pv * scale for pv, load in samples), default=0.)
    return base - max(0., actual)


def load_yield_root(terms, cost, raw_yield, demand_terms=()):
    def revenue(scale):
        return fsum(load_settle(curves, scale * deg, feed, multiplier=weight)[0]
                    for curves, deg, feed, weight in terms) + fsum(
                          peak_reduction(curve, scale * deg) * weight
                          for curve, deg, weight in demand_terms)
    if cost <= 0 or raw_yield <= 0 or revenue(100.) < cost:
        return None
    lo, hi = 0., 100.
    for _ in range(50):
        mid = (lo + hi) / 2
        if revenue(mid) >= cost:
            hi = mid
        else:
            lo = mid
    return hi * raw_yield
