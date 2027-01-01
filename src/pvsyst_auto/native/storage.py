"""PVsyst 8.1.7 grid storage, battery system fields and embedded hourly demand."""

from calendar import isleap
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from fractions import Fraction
import math

from .. import domain
from ..domain import require


_DIGITS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_RATINGS = (
    ("SOCDischDecl", "soc_min"), ("SOCChDecl", "soc_max"), ("BattSoCInit", "soc_init"),
    ("SOCDischSelf", "reserve_soc"), ("PMaxCharge", "max_charge_kw"), ("PMaxDisch", "max_discharge_kw"),
    ("BattRectMaxEffic", "charger_max_efficiency_pct"), ("BattRectEuroEffic", "charger_euro_efficiency_pct"),
    ("BattInvMaxEffic", "inverter_max_efficiency_pct"), ("BattInvEuroEffic", "inverter_euro_efficiency_pct"),
)


def _token(raw):
    require(0 <= raw < 62**3, "energy outside native base62 token range")
    digits = ""
    while raw:
        raw, index = divmod(raw, 62)
        digits = _DIGITS[index] + digits
    return "+" + (digits or "0")


def _days():
    # The date keys are independent of the two-digit simulation year.
    for index in range(365):
        yield (date(2001, 1, 1) + timedelta(days=index)).strftime("Day_%d%m")


def render_load_block(load: domain.LoadSeries, station, weather) -> list[str]:
    require(load.cadence_seconds == weather.cadence_seconds == 3600 and len(load.load_kw) == 8760
            and load.timestamps_utc == weather.timestamps_utc, "expected 8760h load aligned with weather")
    first = datetime.fromtimestamp(weather.timestamps_utc[0] + station.offset * 60, timezone.utc)
    require(first == datetime(first.year, 1, 1, tzinfo=timezone.utc) and not isleap(first.year),
            "embedded load requires a full 365-day local year")
    year = first.strftime("%y")
    maximum = max(load.load_kw)
    factor = min(1000.0, (62**3 - 2) / (3.6 * maximum)) if maximum else 1000.0
    require(factor > 0 and math.isfinite(factor), "invalid native load scale")
    try:
        original = math.fsum(load.load_kw) * 3.6
    except OverflowError:
        raise ValueError("load exceeds native MJ range") from None
    require(math.isfinite(original), "load exceeds native MJ range")
    rows = [
        "  PVObject_UserNeeds=pvLoad",
        "    Comment=MCP hourly load: explicit embedded snapshot, no renormalization",
        "    Flags=$4000", "    LoadType=HourlyFile", "    UsesModul=Yearly", "    Energy Units=kW",
        "    HourlyLoad=THourlyParams", "      ParIdentH=ELoadIN", "      VarIdentH=ELoadIN",
        "      VarAccFile=Hour", "      ParUnits=kW", "      PathName=UserHourlyParams",
        "      FileName=Load.csv", "      ParSimulH=TVarSimul", "        Varident=ELoadIN",
        "        VarAcc=Hour", "        VarType=Energy", "        VarStore=Simul", "        VarModeSS=Accum",
        f"        DateBeg=01/01/{year} 00:00", f"        DateEnd=31/12/{year} 23:00",
        f"        WRFactor={factor!r}",
    ]
    for day, key in enumerate(_days()):
        hours = load.load_kw[24 * day:24 * (day + 1)]
        rows.append(f"          {key}=" + "".join(_token(round(kw * 3.6 * factor)) for kw in hours))
    rows.extend([
        "        End of Data", "      End of VarSimul=viELoadIN", "      NColDate=0",
        "      DateTitle=Date", "      DateFormat=0", "      DSTShiftReq=False",
        "      WinterDST=01/01/80 00:00", "      SummerDST=01/01/80 00:00",
        "      IsRenormalized=False", "      RenormMonth=Year", "      RenormVal=0",
        f"      OriginalScale={original!r}", "      StoredUnit=MJ", "    End of THourlyParams",
        "  End of PVObject pvLoad",
    ])
    return rows


def _decimal(value):
    return format(Decimal(str(value)), "f")


def system_storage_fields(storage: domain.ResolvedStorage, battery_filename: str) -> list[str]:
    temp = _decimal(storage.temperature_c)
    return [f"    BatteryFile={battery_filename}", f"    NBattSerie={storage.series_count}",
            f"    NBattParall={storage.parallel_count}", "    CycleSOWBeg=1", "    StaticSOWBeg=1",
            "    TypeTempBatt=1", f"    TempBattRef={temp}", "    TempBattMois=" + (temp + ",") * 12]


def _schedule(value):
    """Repeat a scalar for all 48 slots using the native six-decimal scale selection."""
    if value == 0:
        return "48+1" + "+0" * 48
    peak = round(value, 6)
    require(peak > 0, "storage schedule rounds to zero")
    default = min(1000000, max(1, round(90000 / peak)))
    exact = Fraction(str(peak))
    for scale in (default, exact.denominator, min(1000000, (62**3 - 1) // exact)):
        if 0 < scale <= 1000000 and peak * scale < 62**3 and round(round(peak * scale) / scale, 6) == peak:
            break
    else:
        scale = default
    return f"48+{scale}" + _token(round(peak * scale)) * 48


def _series(key, ident, kind, value):
    return [
        f"    {key}ParSim=TParSimulSeries", "      fVarSimul=TVarSimul", f"        Varident={ident}",
        "        VarAcc=SubHour", f"        VarType={kind}", "        VarStore=Simul", "        VarModeSS=Aver",
        "        DateBeg=01/01/90 00:00", "        DateEnd=01/01/90 23:30", "        StepDuration=1800",
        f"        ValSubHour={_schedule(value)}", "        WRFactor=0.000000", f"      End of VarSimul=vi{ident}",
        "    End of TParSimulSeries",
    ]


def _grid_storage_rows(storage):
    rows = ["  PVObject_GridStorage=pvGridStorage", "    Flags=$00", f"    Strategy={storage.strategy}",
            f"    ChargingStrategy={storage.charging_strategy}", f"    DischStrategy={storage.discharging_strategy}"]
    if storage.strategy == "PowerShift":
        if storage.charging_strategy == "PVProdFraction":
            rows.append("    ChargingPVFrac=" + _decimal(storage.charging_pv_fraction))
            rows.extend(_series("ChargingPVFrac", "FPVChMx", "Factor", storage.charging_pv_fraction))
        else:
            rows.append("    ChargingPower=" + _decimal(storage.charging_power_kw))
            rows.extend(_series("ChargingPower", "EChgMax", "Power", storage.charging_power_kw))
        rows.append("    DischargingPower=" + _decimal(storage.discharging_power_kw))
        if storage.discharging_strategy == "SpecifiedHours":
            rows.extend(_series("DischargingPower", "EDisMax", "Power", storage.discharging_power_kw))
    if storage.discharging_strategy == "MinMaxHour":
        rows.extend([f"    HourBegDisch={storage.discharge_start_hour}", f"    HourEndDisch={storage.discharge_end_hour}"])
    rows.extend(f"    {key}={_decimal(getattr(storage, attr))}" for key, attr in _RATINGS)
    return rows


def _weather_year(station, weather):
    require(station is not None and weather is not None and weather.cadence_seconds == 3600
            and len(weather.timestamps_utc) == 8760, "weak_grid storage requires an 8760h weather profile")
    first = datetime.fromtimestamp(weather.timestamps_utc[0] + station.offset * 60, timezone.utc)
    require(first == datetime(first.year, 1, 1, tzinfo=timezone.utc) and not isleap(first.year),
            "weak_grid storage requires a full 365-day local year")
    return first.strftime("%y")


def _availability(storage):
    available = [True] * 8760
    for period in storage.unavailability_periods:
        for hour in range(period.start_hour, period.start_hour + period.duration_hours):
            available[hour] = False
    outages = available.count(False)
    require(18 <= outages < 8760, "weak_grid storage requires between 18 and 8759 outage hours per year")
    return available


def _unavailability_rows(storage, year):
    available = _availability(storage)
    rows = [
        "    PVObject_GridUnavail=pvUnavail", "      Comment=MCP explicit grid availability snapshot",
        "      Flags=$00", "      DefMode=Periods", "      HourlyVal=GrdUnav",
        "        Varident=GrdUnav", "        VarAcc=Hour", "        VarType=Factor",
        "        VarStore=Simul", "        VarModeSS=Aver", "        DateBeg=01/01/" + year + " 00:00",
        "        DateEnd=31/12/" + year + " 23:00", "        WRFactor=1000.0",
    ]
    for day, key in enumerate(_days()):
        rows.append(f"          {key}=" + "".join(_token(1000 if value else 0)
                                                   for value in available[24 * day:24 * (day + 1)]))
    rows.extend(["        End of Data", "      End of VarSimul=viGrdUnav", "    End of PVObject pvUnavail"])
    return rows


def render_grid_storage_block(storage: domain.ResolvedStorage, *, station=None, weather=None) -> list[str]:
    rows = _grid_storage_rows(storage)
    if storage.strategy == "WeakGrid":
        require(storage.unavailability_periods, "weak_grid storage requires unavailability_periods")
        rows.extend(_unavailability_rows(storage, _weather_year(station, weather)))
    return [*rows, "  End of PVObject pvGridStorage"]


def _section(rows, path, kind):
    start, end = f"PVObject_{path}={kind}", f"End of PVObject {kind}"
    require(rows.count(start) == rows.count(end) == 1 and sum(row.endswith("=" + kind) for row in rows) == 1,
            f"missing or ambiguous {kind}")
    first, last = rows.index(start), rows.index(end)
    require(first < last, f"malformed {kind}")
    return rows[first + 1:last]


def _field(rows, key):
    values = [row.partition("=")[2].strip() for row in rows if row.partition("=")[0].strip() == key]
    require(len(values) == 1, f"missing or ambiguous storage field {key}")
    return values[0]


def _same(raw, target):
    if raw == target:
        return True
    if not raw.isascii() or "_" in raw:
        return False
    try:
        return Decimal(raw) == Decimal(target)
    except InvalidOperation:
        return False


def _match(rows, expected):
    for row in expected:
        key, _, target = row.strip().partition("=")
        raw = _field(rows, key)
        if key == "TempBattMois":
            months = raw.split(",")
            require(len(months) == 13 and not months[-1] and all(_same(x, target.partition(",")[0]) for x in months[:-1]),
                    "storage readback mismatch: TempBattMois")
        else:
            require(_same(raw, target), f"storage readback mismatch: {key}")


def _hourly_sum(raw):
    first, *tokens = raw.split("+")
    require(not first and len(tokens) == 24, "invalid hourly load count")
    total = 0
    for token in tokens:
        require(1 <= len(token) <= 3, "invalid hourly load token")
        value = 0
        for digit in token:
            value = value * 62 + _DIGITS.index(digit)
        total += value
    return total


def _check_load(rows):
    load = _section(rows, "UserNeeds", "pvLoad")
    _match(load, ("Flags=$4000", "LoadType=HourlyFile", "HourlyLoad=THourlyParams", "VarAccFile=Hour",
                  "ParSimulH=TVarSimul", "Varident=ELoadIN", "VarType=Energy", "VarModeSS=Accum",
                  "IsRenormalized=False", "StoredUnit=MJ"))
    require("End of THourlyParams" in load and "End of Data" in load, "incomplete hourly load")
    days = [row.partition("=") for row in load if row.startswith("Day_")]
    require([row[0] for row in days] == list(_days()), "invalid load calendar")
    factor = float(_field(load, "WRFactor"))
    original = float(_field(load, "OriginalScale"))
    require(0 < factor <= 1000 and 0 <= original < math.inf, "invalid native load scale")
    # Each hourly token contributes at most half a unit of rounding error.
    encoded = sum(_hourly_sum(raw) for _, _, raw in days)
    require(abs(encoded - original * factor) <= 8760 * 0.5 + 1e-6, "embedded load energy mismatch")


def _check_dispatch(storage, block, load_dates=None):
    block = [row.strip() for row in block]
    if storage.strategy == "WeakGrid":
        nested = _section(block, "GridUnavail", "pvUnavail")
        start = block.index("PVObject_GridUnavail=pvUnavail")
        end = block.index("End of PVObject pvUnavail")
        block = block[:start] + block[end + 1:]
        require(load_dates is not None and _field(nested, "DateBeg") == load_dates[0]
                and _field(nested, "DateEnd") == load_dates[1],
                "grid unavailability dates do not match pvLoad")
        available = _availability(storage)
        expected_days = [f"{key}=" + "".join(_token(1000 if value else 0)
                                               for value in available[24 * day:24 * (day + 1)])
                         for day, key in enumerate(_days())]
        expected_nested = ["Comment=MCP explicit grid availability snapshot", "Flags=$00", "DefMode=Periods",
                           "HourlyVal=GrdUnav", "Varident=GrdUnav", "VarAcc=Hour", "VarType=Factor",
                           "VarStore=Simul", "VarModeSS=Aver", f"DateBeg={load_dates[0]}",
                           f"DateEnd={load_dates[1]}", "WRFactor=1000.0", *expected_days,
                           "End of Data", "End of VarSimul=viGrdUnav"]
        require([row.strip() for row in nested] == expected_nested, "grid unavailability profile mismatch")
    else:
        require(not any(row == "PVObject_GridUnavail=pvUnavail" for row in block),
                "unexpected grid unavailability profile")
    expected = [row.strip() for row in _grid_storage_rows(storage)[1:]]
    if storage.strategy == "PowerShift":
        require(len(block) == len(expected), "PowerShift schedule size mismatch")
        for actual, wanted in zip(block, expected, strict=True):
            key, _, raw = actual.partition("=")
            name, _, target = wanted.partition("=")
            require(key == name and _same(raw, target), f"PowerShift readback mismatch: {name}")
    else:
        _match(block, expected)
        optional = {"ChargingPVFrac", "ChargingPower", "DischargingPower", "HourBegDisch", "HourEndDisch"}
        extra = optional - {row.partition("=")[0] for row in expected}
        require(not any(row.partition("=")[0] in extra for row in block), "unexpected storage controls")


def verify_storage_readback(storage: domain.ResolvedStorage, body: list[str], system: list[str], root_flags: int) -> None:
    flags = _field(system, "Flags")
    require(flags.startswith("$") and int(flags[1:], 16) & 0x10000040 == 0x10000040, "storage flags missing")
    _match(system, system_storage_fields(storage, storage.battery_file))
    rows = [line.strip() for line in body]
    require(bool(root_flags & 0x00080000) == storage.has_load, "storage load flag mismatch")
    if storage.has_load:
        load = _section(rows, "UserNeeds", "pvLoad")
        _check_dispatch(storage, _section(rows, "GridStorage", "pvGridStorage"),
                        (_field(load, "DateBeg"), _field(load, "DateEnd")))
        _check_load(rows)
    else:
        _check_dispatch(storage, _section(rows, "GridStorage", "pvGridStorage"))
        require(not any(row.endswith("=pvLoad") for row in rows), "unexpected pvLoad")
