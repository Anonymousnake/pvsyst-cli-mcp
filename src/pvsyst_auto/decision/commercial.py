"""Bind resolved project evidence to a single signed-grid calendar."""

from dataclasses import replace
from datetime import datetime, timedelta
import re

from ..domain import EvidenceLedger, require
from .settlement import RatePeriod, TariffSchedule


_TARIFF = re.compile(r"tariff:(import|export)(?::m([0-9]{1,2}))?(?::h([0-9]{1,2})-([0-9]{1,2}))?:([A-Z]{3})")
_TERMS = ("tariff", "settlement_boundary", "settlement_deduction")


def resolved(ledger, fields):
    """Do not turn an unresolved band or optional commercial clause into a default."""
    selected = set(ledger.resolved_ids)
    revisions = {}
    for fact in ledger.facts:
        if fact.fact_id in selected:
            revisions.setdefault(fact.source_id, set()).add(fact.revision)
    facts = tuple(fact for fact in ledger.facts if fact.field in fields and fact.applicability == ledger.scope
                  and (fact.source_id not in revisions or fact.revision in revisions[fact.source_id]))
    active = tuple(fact for fact in facts if fact.fact_id in selected)
    contexts = {fact.context for fact in active}
    for fact in facts:
        require(fact.context in contexts, f"unresolved {fact.field} at {fact.fact_id}")
    for gap in ledger.gaps:
        require(gap not in fields, f"missing {gap}")
    return active


def _minor_digits(currency):
    if currency in ("BIF", "CLP", "DJF", "GNF", "ISK", "JPY", "KMF", "KRW", "PYG", "RWF", "UGX", "UYI",
                    "VND", "VUV", "XAF", "XOF", "XPF"):
        return 0
    if currency in ("BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND"):
        return 3
    return 4 if currency in ("CLF", "UYW") else 2


def _rate_bands(facts):
    currencies = set()
    flat = {}
    bands = {}
    for fact in facts:
        if fact.field != "tariff":
            continue
        match = _TARIFF.fullmatch(fact.model_column)
        require(match and fact.normalized >= 0, "unsupported tariff")
        direction, month, start, end, currency = match.groups()
        currencies.add(currency)
        if month is None and start is None:
            require(flat.setdefault(direction, fact.normalized) == fact.normalized, "conflicting flat rates")
            continue
        months = (int(month),) if month else range(1, 13)
        hours = range(int(start), int(end)) if start else range(24)
        require(1 <= months[0] <= 12 and 0 <= hours.start < hours.stop <= 24, "invalid time window")
        for period in months:
            for hour in hours:
                key = direction, period, hour
                require(bands.setdefault(key, fact).context == fact.context, "overlapping tariff bands")
    require(len(currencies) == 1, "missing or mixed tariff currency")
    return currencies.pop(), flat, bands


def _rates(facts):
    currency, flat, bands = _rate_bands(facts)
    rates = {}
    for month in range(1, 13):
        for hour in range(24):
            pair = []
            for direction in ("import", "export"):
                band = bands.get((direction, month, hour))
                rate = band.normalized if band else flat.get(direction)
                require(rate is not None, f"missing {direction} rate")
                pair.append(rate)
            rates[month, hour] = tuple(pair)
    base = tuple(flat.get(direction, rates[1, 0][index]) for index, direction in enumerate(("import", "export")))
    return currency, base, rates


def bound_schedule(ledger: EvidenceLedger, *, utc_offset_minutes: int) -> TariffSchedule | None:
    """Only already-net E_Grid at one account and period is representable here."""
    require(type(ledger) is EvidenceLedger, "expected resolved evidence ledger")
    try:
        facts = resolved(ledger, _TERMS)
        axes = {fact.context[-1] for fact in facts if fact.field != "tariff"}
        clauses = {(fact.field, fact.normalized) for fact in facts if fact.field != "tariff"}
        if len(axes) != 1 or clauses != {("settlement_boundary", "E_Grid"), ("settlement_deduction", "included")}:
            return None
        currency, base, rates = _rates(facts)
        groups = {}
        for (month, hour), pair in rates.items():
            if pair != base:
                groups.setdefault((month, pair), []).append(hour)
        periods = tuple(RatePeriod((month,), tuple(hours), "all", *pair) for (month, pair), hours in groups.items())
        return TariffSchedule(currency, utc_offset_minutes, *base, periods, minor_digits=_minor_digits(currency))
    except ValueError:
        return None


def verified_schedule(ledger, receipts, settlement):
    """Recover the fixed local year start; never accept a different tariff or load binding."""
    schedule = bound_schedule(ledger, utc_offset_minutes=0)
    require(schedule is not None, "supply complete import/export rates and net E_Grid settlement clauses")
    if not settlement:
        return schedule
    terms = settlement[0].tariff_sha256
    require(receipts, "missing settlement receipts")
    output = receipts[0].receipt.execution.output
    if output.interval_count * output.cadence_seconds >= 365 * 86400 or schedule.terms_sha256(None) != terms:
        first = datetime(1970, 1, 1) + timedelta(seconds=output.start_utc)
        start = datetime(first.year + (first.month == 12), 1, 1)
        require((start - first) % timedelta(minutes=1) == timedelta(0), "unaligned annual tariff calendar")
        offset = (start - first) // timedelta(minutes=1)
        require(-720 <= offset <= 840, "align tariff with local January 1 midnight")
        schedule = replace(schedule, utc_offset_minutes=offset)
    require(schedule.terms_sha256(None) == terms, "settlement does not match the approved tariff calendar")
    require(all(item.currency == schedule.currency for item in settlement), "settlement currency mismatch")
    return schedule
