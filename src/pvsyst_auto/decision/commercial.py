"""Bind resolved project evidence to a single signed-grid calendar."""

from dataclasses import replace
from datetime import datetime, timedelta
from operator import attrgetter

from ..domain import EvidenceLedger, PricingSpec, TariffBand, require
from .settlement import RatePeriod, TariffSchedule


def resolved(ledger, fields, *, excluded=()):
    """Resolve only the terms used in this comparison, before checking for conflicts."""
    selected = set(ledger.resolved_ids)
    revisions = {}
    for fact in ledger.facts:
        if fact.fact_id in selected:
            revisions.setdefault(fact.source_id, set()).add(fact.revision)
    ignored = {"candidate=" + key for key in excluded}
    facts = tuple(fact for fact in ledger.facts if fact.field in fields and fact.applicability == ledger.scope
                  and fact.model_column not in ignored
                  and (fact.source_id not in revisions or fact.revision in revisions[fact.source_id]))
    active = tuple(fact for fact in facts if fact.fact_id in selected)
    contexts = {fact.context for fact in active}
    for fact in facts:
        require(fact.context in contexts, f"unresolved {fact.field}")
    return active


def site_offset(ledger):
    offsets = {fact.normalized for fact in resolved(ledger, ("utc_offset_minutes",))}
    require(len(offsets) <= 1, "conflicting station offsets")
    return next(iter(offsets), 0)


def pricing_schedule(pricing: PricingSpec, utc_offset_minutes: int) -> TariffSchedule:
    periods = tuple(RatePeriod(period.months or tuple(range(1, 13)),
                               tuple(range(period.start_hour, period.end_hour)), period.day_type,
                               period.import_rate, period.export_rate) for period in pricing.periods)
    return TariffSchedule(pricing.currency, utc_offset_minutes, pricing.import_rate, pricing.export_rate, periods,
                          pricing.demand_rate_per_kw, minor_digits=minor_digits(pricing.currency))


def minor_digits(currency):
    if currency in ("BIF", "CLP", "DJF", "GNF", "ISK", "JPY", "KMF", "KRW", "PYG", "RWF", "UGX", "UYI",
                    "VND", "VUV", "XAF", "XOF", "XPF"):
        return 0
    if currency in ("BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND"):
        return 3
    return 4 if currency in ("CLF", "UYW") else 2


def _hourly_rates(bands):
    """Require a full minute partition that the hourly settlement table can represent."""
    rates = [None] * 24
    end = 0
    for band in sorted(bands, key=attrgetter("start_minute")):
        require(band.start_minute == end, "gap or overlap in tariff bands")
        end = band.end_minute
        for hour in range(band.start_minute // 60, (end + 59) // 60):
            require(rates[hour] in (None, band.rate), "rate changes within a settlement hour")
            rates[hour] = band.rate
    require(end == 1440, "incomplete daily tariff coverage")
    return rates


def directional_rates(tariffs: tuple[TariffBand, ...], direction: str):
    """Validate the full settlement calendar independently for each direction."""
    tariffs = tuple(dict.fromkeys(band for band in tariffs if band.direction == direction))
    rates = {}
    for month in range(1, 13):
        monthly = [band for band in tariffs if not band.months or month in band.months]
        for day in ("weekday", "weekend"):
            rates[month, day] = _hourly_rates(band for band in monthly if band.day_type in ("all", day))
    return rates


def _rates(tariffs: tuple[TariffBand, ...], account: str):
    currencies = {band.currency for band in tariffs}
    require(len(currencies) == 1, "missing or mixed tariff currency")
    require(all(band.account.casefold() == account for band in tariffs), "tariff account mismatch")
    sell = directional_rates(tariffs, "export")
    buy = (directional_rates(tariffs, "import") if any(band.direction == "import" for band in tariffs)
           else {key: [None] * 24 for key in sell})
    return currencies.pop(), {key: tuple(zip(buy[key], sell[key], strict=True)) for key in buy}


def _periods(rates, base):
    groups = {}
    for month in range(1, 13):
        pairs = zip(rates[month, "weekday"], rates[month, "weekend"], strict=True)
        for hour, (weekday, weekend) in enumerate(pairs):
            days = (("all", weekday),) if weekday == weekend else (("weekday", weekday), ("weekend", weekend))
            for day, pair in days:
                if pair != base:
                    groups.setdefault((month, day, pair), []).append(hour)
    return tuple(RatePeriod((month,), tuple(hours), day, *pair) for (month, day, pair), hours in groups.items())


def bound_schedule(ledger: EvidenceLedger, *, utc_offset_minutes: int) -> TariffSchedule | None:
    """Bind one account and currency with complete export coverage."""
    require(type(ledger) is EvidenceLedger, "expected resolved evidence ledger")
    if not ledger.tariffs:
        return None
    try:
        resolved(ledger, ("tariff",))
        currency, rates = _rates(ledger.tariffs, ledger.tariffs[0].account.casefold())
        base = rates[1, "weekday"][0]
        return TariffSchedule(currency, utc_offset_minutes, *base, _periods(rates, base),
                              minor_digits=minor_digits(currency))
    except ValueError:
        return None


def verified_schedule(ledger, receipts, settlement, *, load=None):
    """Recover the fixed local year start; never accept a different tariff or load binding."""
    schedule = bound_schedule(ledger, utc_offset_minutes=site_offset(ledger))
    require(schedule is not None, "incomplete or conflicting tariff")
    if not settlement:
        return schedule
    terms = settlement[0].tariff_sha256
    require(receipts, "missing settlement receipts")
    output = receipts[0].receipt.execution.output
    if output.interval_count * output.cadence_seconds >= 365 * 86400 or schedule.terms_sha256(load) != terms:
        first = datetime(1970, 1, 1) + timedelta(seconds=output.start_utc)
        start = datetime(first.year + (first.month == 12), 1, 1)
        require((start - first) % timedelta(minutes=1) == timedelta(0), "unaligned annual tariff calendar")
        offset = (start - first) // timedelta(minutes=1)
        require(-720 <= offset <= 840, "align tariff with local January 1 midnight")
        schedule = replace(schedule, utc_offset_minutes=offset)
    require(schedule.terms_sha256(load) == terms, "settlement does not match the tariff calendar")
    require(all(item.currency == schedule.currency for item in settlement), "settlement currency mismatch")
    return schedule
