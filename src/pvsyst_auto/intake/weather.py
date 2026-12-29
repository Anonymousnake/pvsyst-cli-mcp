"""Decode explicit interval-start CSVs without selecting or filling observations.

Use ISO local timestamps (or explicitly named UTC timestamps), or PVsyst's
calendar columns, within a single local year. Units must be in the headings
or in a separate units row. Interval energy is converted to mean power over
the declared cadence; PVsyst's P Load is already power.
"""

import csv
from datetime import datetime, timedelta
from decimal import Context, Decimal, DecimalException, localcontext
from hashlib import sha256
from io import StringIO
import math
import re

from pvsyst_auto.domain import LoadSeries, WeatherSeries


_EPOCH = datetime(1970, 1, 1)
_SECOND = timedelta(seconds=1)
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_ISO = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}(?::00)?(?:Z|[+-][0-9]{2}:[0-5][0-9])?")
_DATE_FIELDS = {"year", "month", "day", "hour", "minute"}
_STAMPS = {"timestamp", "timestamp_utc"}
_ROLES = {
    "ghi": "ghi", "dhi": "dhi", "tamb": "temperature", "t_amb": "temperature",
    "temperature": "temperature", "temp": "temperature", "windvel": "wind", "wind": "wind",
    "load": "load", "p load": "power", "demand": "load",
}
_SUFFIXES = {
    "w_m2": "W/m2", "wh_m2": "Wh/m2", "kwh_m2": "kWh/m2", "mj_m2": "MJ/m2",
    "c": "degC", "degc": "degC", "m_s": "m/s", "w": "W", "kw": "kW", "wh": "Wh", "kwh": "kWh",
}
_TAGS = {"#Site", "#Country", "#Data Source", "#Latitude", "#Longitude", "#Altitude",
         "#Time step", "#Year", "#Time Zone", "#Hour Shift", "#Time Shift"}


def _number(cell: str, ratio=(1, 1)) -> float:
    if not _NUMBER.fullmatch(cell):
        raise ValueError("expected a finite decimal observation")
    numerator, denominator = ratio
    try:
        raw = Decimal(cell)
        value = float(raw if numerator == denominator else raw * numerator / denominator)
    except DecimalException:
        raise ValueError("observation outside numeric range") from None
    if not math.isfinite(value) or (not value and raw):
        raise ValueError("observation outside finite non-underflowing range")
    return value


def _reader(data, offset, cadence):
    if type(offset) is not int or not -720 <= offset <= 840:
        raise ValueError("fixed UTC offset must be integer minutes in -720..840")
    if type(cadence) is not int or cadence not in (300, 600, 900, 1800, 3600):
        raise ValueError("cadence_seconds must specify 5, 10, 15, 30 or 60 minutes")
    if type(data) is not bytes or len(data) > 32 * 1024 * 1024 or b"\0" in data:
        raise ValueError("expected CSV bytes without NUL, at most 32 MiB")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeError:
        raise ValueError("expected UTF-8 CSV") from None
    header = next((line for line in StringIO(text) if not line.lstrip().startswith("#")), "")
    if (";" in header) == ("," in header):
        raise ValueError("expected one comma or semicolon CSV delimiter")
    return csv.reader(StringIO(text, newline=""), delimiter=";" if ";" in header else ",", strict=True)


def _metadata(reader, offset, cadence):
    tags = {}
    for row in reader:
        cells = [cell.strip() for cell in row]
        if not cells or not cells[0].startswith("#"):
            break
        key = cells[0]
        if reader.line_num == 1 and key in ("#Weather data hourly data", "#Meteo hourly data",
                                            "#TMY hourly data", "#Weather data sub-hourly data",
                                            "#Meteo sub-hourly data", "#Weather data subhourly data",
                                            "#Meteo subhourly data"):
            if ("sub" in key) != (cadence < 3600) or any(cells[1:]):
                raise ValueError("station identifier conflicts with cadence")
            continue
        if key not in _TAGS or key in tags or len(cells) != 2 or not cells[1]:
            raise ValueError("unsupported, duplicate or incomplete CSV metadata")
        tags[key] = cells[1]
    else:
        raise ValueError("missing CSV header")
    _check_clock(tags, offset, cadence)
    _check_site(tags)
    return cells, int(tags["#Year"]) if "#Year" in tags else None


def _check_site(tags):
    for key, limit in (("#Latitude", 90), ("#Longitude", 180)):
        if key in tags and abs(_number(tags[key])) > limit:
            raise ValueError(f"{key} outside ±{limit} degrees")
    if "#Altitude" in tags:
        _number(tags["#Altitude"])
    for key in ("#Site", "#Country", "#Data Source"):
        if key in tags and (not tags[key].isprintable() or len(tags[key].encode()) > 200):
            raise ValueError(f"{key} must be printable text of at most 200 UTF-8 bytes")


def _check_clock(tags, offset, cadence):
    if "#Time Zone" in tags and not math.isclose(_number(tags["#Time Zone"]) * 60, offset, rel_tol=0, abs_tol=1e-9):
        raise ValueError("#Time Zone must match the fixed UTC offset")
    if any(_number(tags[key]) != 0 for key in ("#Hour Shift", "#Time Shift") if key in tags):
        raise ValueError("time shifts are not supported; supply local interval starts")
    if "#Time step" in tags:
        minutes = str(cadence // 60)
        allowed = {minutes, minutes + "min", minutes + " min"}
        if cadence == 3600:
            allowed.update(("hour", "hourly", "1h", "1 h"))
        if " ".join(tags["#Time step"].lower().split()) not in allowed:
            raise ValueError("#Time step must match cadence_seconds")
    if "#Year" in tags and not re.fullmatch(r"[0-9]{4}", tags["#Year"]):
        raise ValueError("expected a four-digit #Year")


def _heading(name):
    key = name.lower()
    if key in _DATE_FIELDS | _STAMPS:
        return key, None
    if key == "date":
        return "timestamp", None
    unit = None
    if match := re.fullmatch(r"(.+?)\s*(?:\[([^\]]+)\]|\(([^)]+)\))", name):
        key = match[1].lower()
        unit = match[2] or match[3]
    elif key not in _ROLES:
        for suffix, symbol in _SUFFIXES.items():
            if key.endswith("_" + suffix):
                key = key.removesuffix("_" + suffix)
                unit = symbol
                break
    if key not in _ROLES:
        raise ValueError("unknown CSV column; declare distinct timestamp and measurement columns")
    return _ROLES[key], unit


def _scale(role, unit, cadence):
    """Return an exact ratio so conversion precedes rounding to binary floats."""
    if role == "wind":
        if unit != "m/s":
            raise ValueError("WindVel requires an explicit m/s speed column")
        return (1, 1)
    if unit.startswith("[") and unit.endswith("]"):
        unit = unit[1:-1]
    if role == "temperature" and unit in ("deg.C", "degC", "°C", "C"):
        return (1, 1)
    if role in ("ghi", "dhi"):
        scales = {"W/m2": (1, 1), "Wh/m2": (3600, cadence),
                  "kWh/m2": (3_600_000, cadence), "MJ/m2": (1_000_000, cadence)}
        unit = unit.replace("²", "2")
    elif role in ("load", "power"):
        if role == "power" and unit not in ("W", "kW"):
            raise ValueError("P Load requires W or kW; use an explicit interval energy column for Wh or kWh")
        scales = {"W": (1, 1000), "kW": (1, 1), "Wh": (3600, 1000 * cadence), "kWh": (3600, cadence)}
    else:
        raise ValueError("temperature requires explicit Celsius units")
    if unit not in scales:
        raise ValueError(f"missing or incompatible units for {role}")
    return scales[unit]


def _schema(header, reader, year, cadence, weather):
    headings = [_heading(name) for name in header]
    names = [role for role, unit in headings]
    roles = set(names)
    if len(roles) != len(names):
        raise ValueError("duplicate or ambiguous CSV columns")
    measures = roles - _DATE_FIELDS - _STAMPS
    if weather:
        if not {"ghi", "temperature"} <= measures <= {"ghi", "dhi", "temperature", "wind"}:
            raise ValueError("expected GHI, ambient temperature and optional DHI and WindVel")
    elif measures not in ({"load"}, {"power"}):
        raise ValueError("expected one demand column")
    _check_axis(roles - measures, year, cadence)
    units = _units(headings, reader, measures)
    scales = {role: _scale(role, unit, cadence)
              for role, unit in zip(names, units) if role in measures}
    return names, scales


def _units(headings, reader, measures):
    declared = [unit for role, unit in headings if role in measures]
    if all(declared):
        return [unit for role, unit in headings]
    units = [cell.strip() for cell in next(reader, ())]
    if len(units) != len(headings) or any(declared):
        raise ValueError("use explicit units in all headings or a separate units row")
    if any(unit for (role, symbol), unit in zip(headings, units) if role not in measures):
        raise ValueError("expected empty time units and explicit measurement units")
    return units


def _check_axis(axis, year, cadence):
    if axis == {"timestamp"} or axis == {"timestamp_utc"}:
        return
    if axis & _STAMPS or not {"month", "day", "hour"} <= axis:
        raise ValueError("supply one timestamp or an unambiguous local calendar")
    if "year" not in axis and year is None:
        raise ValueError("supply Year or #Year for calendar columns")
    if cadence < 3600 and "minute" not in axis:
        raise ValueError("subhourly calendar requires Minute")


def _local_time(row, year, offset):
    if "timestamp" in row or "timestamp_utc" in row:
        utc = "timestamp_utc" in row
        raw = row["timestamp_utc" if utc else "timestamp"]
        if utc and re.fullmatch(r"-?[0-9]{1,12}", raw):
            return _EPOCH + timedelta(seconds=int(raw)) + offset
        if not _ISO.fullmatch(raw) or raw.endswith("-00:00"):
            raise ValueError("expected ISO interval start with minute precision and no unknown offset")
        stamp = datetime.fromisoformat(raw)
        if stamp.utcoffset() not in (None, timedelta(0) if utc else offset):
            raise ValueError("timestamp conflicts with fixed UTC offset")
        local = stamp.replace(tzinfo=None)
        return local + offset if utc else local
    if "year" in row and len(row["year"]) != 4:
        raise ValueError("expected a four-digit Year")
    if not all(re.fullmatch(r"[0-9]{1,4}", row[key]) for key in _DATE_FIELDS & row.keys()):
        raise ValueError("expected integer calendar fields")
    return datetime(int(row.get("year", year)), int(row["month"]), int(row["day"]),
                    int(row["hour"]), int(row.get("minute", 0)))


def _columns(reader, year, names, scales, delta, cadence):
    stamps = []
    columns = {role: [] for role in scales}
    for cells in reader:
        if len(cells) != len(names):
            raise ValueError("CSV row width differs from header")
        row = dict(zip(names, (cell.strip() for cell in cells)))
        local = _local_time(row, year, delta)
        if year is None:
            year = local.year
        if local.year != year:
            raise ValueError("supply a single local year consistent with #Year")
        if ((local.hour * 60 + local.minute) * 60 + local.second) % cadence:
            raise ValueError("interval starts must align to local cadence")
        stamp = (local - _EPOCH - delta) // _SECOND
        if stamps and stamp != stamps[-1] + cadence:
            raise ValueError("unaligned timestamps: duplicate, reversed or missing interval")
        stamps.append(stamp)
        for role, scale in scales.items():
            columns[role].append(_number(row[role], scale))
    if not stamps:
        raise ValueError("missing_coverage: supply interval observations")
    return tuple(stamps), {role: tuple(values) for role, values in columns.items()}


def _observations(data, offset, cadence, *, weather):
    reader = _reader(data, offset, cadence)
    try:
        with localcontext(Context(prec=34)):
            header, year = _metadata(reader, offset, cadence)
            names, scales = _schema(header, reader, year, cadence, weather)
            return _columns(reader, year, names, scales, timedelta(minutes=offset), cadence)
    except (csv.Error, OverflowError, ValueError) as error:
        raise ValueError(f"CSV line {reader.line_num}: {error}") from None


def extract_weather(data: bytes, *, utc_offset_minutes: int, cadence_seconds: int) -> WeatherSeries:
    """Preserve source identity and mapped measurements, including observed calm wind."""
    stamps, columns = _observations(data, utc_offset_minutes, cadence_seconds, weather=True)
    if min(columns["temperature"]) <= -273.15:
        raise ValueError("ambient temperature must exceed absolute zero")
    diffuse = columns.get("dhi")
    if diffuse is not None and any(part > total for part, total in zip(diffuse, columns["ghi"])):
        raise ValueError("DHI exceeds GHI after unit conversion")
    return WeatherSeries(sha256(data).hexdigest(), stamps, cadence_seconds, columns["ghi"],
                         columns["temperature"], diffuse, columns.get("wind"))


def extract_load(data: bytes, *, utc_offset_minutes: int, cadence_seconds: int) -> LoadSeries:
    """Read nonnegative demand as mean kW, not a net import/export meter."""
    stamps, columns = _observations(data, utc_offset_minutes, cadence_seconds, weather=False)
    demand, = columns.values()
    return LoadSeries(sha256(data).hexdigest(), stamps, cadence_seconds, demand)
