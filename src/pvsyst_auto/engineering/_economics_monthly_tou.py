"""Interval-based, pure-PV energy and revenue profiles for calendar TOU phases."""
from __future__ import annotations

from datetime import timedelta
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
