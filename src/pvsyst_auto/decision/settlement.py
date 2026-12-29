"""Year-one benefit relative to the same site without PV, in tariff currency."""

from dataclasses import dataclass
from datetime import date
from decimal import Context, Decimal, ROUND_HALF_UP, localcontext
from functools import lru_cache
from typing import Literal

from ..domain import LoadSeries, NativeReceipt, Settlement, fingerprint
from ..domain.values import Value, distinct, require


@dataclass(frozen=True, slots=True)
class RatePeriod(Value):
    """An explicit local standard-time override of both per-kWh rates."""

    months: tuple[int, ...]
    hours: tuple[int, ...]
    day_type: Literal["all", "weekday", "weekend"]
    import_rate: float
    export_rate: float

    def _check(self):
        distinct(self.months, "TOU months")
        distinct(self.hours, "TOU hours")
        require(set(self.months) <= set(range(1, 13)), "invalid TOU month")
        require(set(self.hours) <= set(range(24)), "invalid TOU hour")
        require(self.import_rate >= 0 and self.export_rate >= 0, "negative TOU rate")


@dataclass(frozen=True, slots=True)
class TariffSchedule(Value):
    """Major currency units per kWh and per monthly peak kW; no inferred load.

    With no load, value signed exports and auxiliary imports only. Peak billing
    uses all aligned intervals unless specific coincident events are supplied.
    The export cap applies to surplus only, not to native losses a second time.
    """

    currency: str
    utc_offset_minutes: int
    import_rate: float
    export_rate: float
    periods: tuple[RatePeriod, ...] = ()
    demand_rate_per_kw: float | None = None
    coincident_peak_utc: tuple[int, ...] = ()
    export_limit_kw: float | None = None
    minor_digits: int = 2

    def _check(self):
        require(len(self.currency) == 3 and self.currency.isascii() and self.currency.isalpha()
                and self.currency.isupper(), "expected three-letter currency")
        require(0 <= self.minor_digits <= 4, "invalid currency precision")
        require(-840 <= self.utc_offset_minutes <= 840, "invalid standard UTC offset")
        require(self.import_rate >= 0 and self.export_rate >= 0, "negative flat rate")
        require(self.export_limit_kw is None or self.export_limit_kw >= 0, "negative export limit")
        require(self.demand_rate_per_kw is None or self.demand_rate_per_kw >= 0, "negative demand rate")
        require(not self.coincident_peak_utc or self.demand_rate_per_kw is not None,
                "coincident events require a demand rate")
        distinct(self.coincident_peak_utc, "peak events", required=False)
        _rate_table(self.import_rate, self.export_rate, self.periods)

    def terms_sha256(self, load: LoadSeries | None) -> str:
        """Bind the load too: W1 settlements have a single comparable terms ID."""
        require(load is None or type(load) is LoadSeries, "expected load observations")
        return fingerprint("year-one-tariff", self, load)


@lru_cache(maxsize=64)
def _rate_table(buy, sell, periods):
    table = [(buy, sell)] * (12 * 48)
    claimed = set()
    for period in periods:
        for month in period.months:
            for day_index, day_type in enumerate(("weekday", "weekend")):
                if period.day_type not in ("all", day_type):
                    continue
                for hour in period.hours:
                    slot = (month - 1) * 48 + day_index * 24 + hour
                    require(slot not in claimed, "overlapping TOU periods")
                    claimed.add(slot)
                    table[slot] = period.import_rate, period.export_rate
    return tuple(table)


def _calendar(schedule, stamps, cadence, calendar):
    epoch = date(1970, 1, 1).toordinal()
    offset = schedule.utc_offset_minutes * 60
    require(cadence > 0 and stamps, "missing_coverage")
    require(calendar in ("gregorian", "no_leap"), "unknown calendar")
    require(len(stamps) * cadence <= 366 * 86400, "expected year-one coverage")
    if schedule.periods or schedule.demand_rate_per_kw is not None:
        require(3600 % cadence == 0 and (stamps[0] + offset) % cadence == 0,
                "align tariff intervals with local hours")
    previous_day = None
    for index, stamp in enumerate(stamps):
        require(stamp == stamps[0] + index * cadence, "unaligned timestamps")
        day, seconds = divmod(stamp + offset, 86400)
        if day != previous_day:
            require(1 <= epoch + day <= date.max.toordinal(), "timestamp outside calendar")
            local = date.fromordinal(epoch + day)
            require(calendar != "no_leap" or (local.month, local.day) != (2, 29), "calendar mismatch")
            month = local.year * 12 + local.month - 1
            base = (local.month - 1) * 48 + 24 * (local.weekday() >= 5)
            previous_day = day
        yield month, base + seconds // 3600


def _decimal(number):
    return Decimal(str(number))


@dataclass(frozen=True, slots=True)
class PricingColumns:
    """Shared lookup columns. Energy is carried in kW-seconds until division."""

    cadence: int
    intervals: tuple
    baseline_peaks: tuple
    demand_rate: float | Decimal | None
    export_cap: float | Decimal | None

    def value(self, grid_kwh):
        require(len(grid_kwh) == len(self.intervals), "missing_coverage: grid")
        actual = [0] * len(self.baseline_peaks)
        total = 0
        cap = self.export_cap
        for energy, (buy, sell, self_use_cap, bucket) in zip(grid_kwh, self.intervals):
            generated = energy * 3600
            if generated <= self_use_cap:
                total += generated * buy
                if bucket is not None:
                    net = self_use_cap - generated
                    if net > actual[bucket]:
                        actual[bucket] = net
            else:
                surplus = generated - self_use_cap
                if cap is not None and surplus > cap:
                    surplus = cap
                total += self_use_cap * buy + surplus * sell
        if self.demand_rate is not None:
            reduction = sum(self.baseline_peaks) - sum(actual)
            return (total * self.cadence + reduction * self.demand_rate * 3600) / (3600 * self.cadence)
        return total / 3600


def _peak_columns(schedule, stamps, slots, demand):
    if schedule.demand_rate_per_kw is None:
        return (), ()
    require(demand is not None, "missing_load: demand pricing requires aligned load")
    events = set(schedule.coincident_peak_utc)
    require(events.issubset(stamps), "unaligned coincident peak event")
    buckets = {}
    maxima = []
    months = []
    for stamp, (month, slot), energy in zip(stamps, slots, demand):
        if events and stamp not in events:
            months.append(None)
            continue
        if month not in buckets:
            buckets[month] = len(maxima)
            maxima.append(energy)
        bucket = buckets[month]
        maxima[bucket] = max(maxima[bucket], energy)
        months.append(bucket)
    return tuple(months), tuple(maxima)


def compile_pricing(schedule, load, stamps, cadence, calendar, *, exact: bool) -> PricingColumns:
    require(type(schedule) is TariffSchedule, "expected tariff schedule")
    number = _decimal if exact else float
    demand = None
    if load is not None:
        require(type(load) is LoadSeries, "expected load observations")
        require(load.cadence_seconds == cadence and load.timestamps_utc == stamps, "unaligned load")
        demand = tuple(number(power) * cadence for power in load.load_kw)
    table = _rate_table(schedule.import_rate, schedule.export_rate, schedule.periods)
    slots = tuple(_calendar(schedule, stamps, cadence, calendar))
    if exact:
        table = tuple((_decimal(buy), _decimal(sell)) for buy, sell in table)
    months, peaks = _peak_columns(schedule, stamps, slots, demand)
    intervals = tuple((*table[slot], demand[index] if demand is not None else 0,
                       months[index] if months else None) for index, (month, slot) in enumerate(slots))
    rate = None if schedule.demand_rate_per_kw is None else number(schedule.demand_rate_per_kw)
    cap = None if schedule.export_limit_kw is None else number(schedule.export_limit_kw) * cadence
    return PricingColumns(cadence, intervals, peaks, rate, cap)


def year_one_minor(receipt: NativeReceipt, schedule: TariffSchedule, load: LoadSeries | None) -> Decimal:
    """Keep sub-minor precision for comparisons and discounted cash flows."""
    require(type(receipt) is NativeReceipt, "mandatory_readback: expected native receipt")
    output = receipt.execution.output
    grid = next((item for item in receipt.readback.series if item.variable == "E_Grid"), None)
    require(grid is not None, "required_channel_missing: E_Grid")
    with localcontext(Context(prec=1350)):
        columns = compile_pricing(schedule, load, grid.timestamps_utc, output.cadence_seconds,
                                  output.calendar, exact=True)
        benefit = columns.value(tuple(map(_decimal, grid.samples)))
        return benefit * 10 ** schedule.minor_digits


def settle_columnar_year1(receipt: NativeReceipt, *, schedule: TariffSchedule,
                          load: LoadSeries | None) -> Settlement:
    """Price only W1-validated signed E_Grid intervals; round once, half up."""
    minor = year_one_minor(receipt, schedule, load).to_integral_value(rounding=ROUND_HALF_UP)
    return Settlement(receipt.run_id, schedule.terms_sha256(load), int(minor), schedule.currency)
