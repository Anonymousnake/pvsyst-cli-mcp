"""Decode interval-start CSVs and hourly interval-ending EPW and TMY3 data.

Use ISO local timestamps (or explicitly named UTC timestamps), or PVsyst's
calendar columns, within a single local year. Units must be in the headings
or in a separate units row. Interval energy is converted to mean power over
the declared cadence; PVsyst's P Load is already power.
"""

from calendar import isleap
from collections.abc import Mapping
import csv
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Context, Decimal, DecimalException, localcontext
from hashlib import sha256
from io import BytesIO, StringIO
import math
import re

from pvsyst_auto.domain import LoadSeries, SiteSpec, WeatherSeries, require


_EPOCH = datetime(1970, 1, 1)
_SECOND = timedelta(seconds=1)
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_ISO = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}(?::00)?(?:Z|[+-][0-9]{2}:[0-5][0-9])?")
_DATE_FIELDS = {"year", "month", "day", "hour", "minute"}
_STAMPS = {"timestamp", "timestamp_utc"}
_AUXILIARY = {"dni", "poa", "direct_normal_irradiance", "plane_of_array_irradiance",
              "rh", "rh_%", "rh%", "rh_pct", "relative_humidity", "relative_humidity_%", "relative_humidity_pct"}
_ROLES = {
    "ghi": "ghi", "dhi": "dhi", "tamb": "temperature", "t_amb": "temperature",
    "temperature": "temperature", "temp": "temperature", "windvel": "wind", "wind": "wind",
    "global_horizontal_irradiance": "ghi", "diffuse_horizontal_irradiance": "dhi",
    "ambient_temperature": "temperature", "ambient_temp": "temperature", "air_temperature": "temperature",
    "air_temp": "temperature", "t_air": "temperature", "wind_speed": "wind", "wind_vel": "wind",
    "load": "load", "p load": "power", "p_load": "power", "demand": "load",
}
_SUFFIXES = {
    "w_m2": "W/m2", "wm2": "W/m2", "wh_m2": "Wh/m2", "whm2": "Wh/m2",
    "kwh_m2": "kWh/m2", "kwhm2": "kWh/m2", "mj_m2": "MJ/m2", "mjm2": "MJ/m2",
    "w/m2": "W/m2", "wh/m2": "Wh/m2", "kwh/m2": "kWh/m2", "mj/m2": "MJ/m2",
    "deg_c": "degC", "c": "degC", "degc": "degC", "°c": "degC", "m_s": "m/s", "ms": "m/s", "m/s": "m/s",
    "w": "W", "kw": "kW", "wh": "Wh", "kwh": "kWh",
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


def _header_format(text):
    line = next((line for line in StringIO(text, newline="")
                 if line.strip() and not line.lstrip().startswith("#")), "")
    separators = [mark for mark in (",", ";", "\t", "|") if mark in line]
    if len(separators) != 1:
        raise ValueError("expected one CSV delimiter")
    return line, separators[0]


def interval_header(text):
    """Probe just the header with the same delimiter rules as the interval reader."""
    try:
        line, delimiter = _header_format(text)
        row, = csv.reader([line], delimiter=delimiter, strict=True)
    except (ValueError, csv.Error):
        return ()
    return tuple(cell.strip() for cell in row)


def _nonempty_rows(reader):
    for row in reader:
        if (len(row) > 1 and reader.dialect.delimiter != "\t") or any(cell.strip() for cell in row):
            yield row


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
    _, delimiter = _header_format(text)
    return csv.reader(StringIO(text, newline=""), delimiter=delimiter, strict=True)


def _metadata_rows(reader, cadence):
    tags = {}
    lines = {}
    for index, row in enumerate(_nonempty_rows(reader)):
        cells = [cell.strip() for cell in row]
        if not cells[0].startswith("#"):
            break
        key = cells[0]
        hourly = {"#Weather data hourly data", "#Meteo hourly data", "#TMY hourly data"}
        subhourly = {"#Weather data sub-hourly data", "#Meteo sub-hourly data",
                     "#Weather data subhourly data", "#Meteo subhourly data"}
        if index == 0 and key in hourly | subhourly:
            if (cadence and (key in subhourly) != (cadence < 3600)) or any(cells[1:]):
                raise ValueError("station identifier conflicts with cadence")
            continue
        if key not in _TAGS or key in tags or len(cells) != 2 or not cells[1]:
            raise ValueError("unsupported, duplicate or incomplete CSV metadata")
        tags[key] = cells[1]
        lines[key] = reader.line_num
    else:
        raise ValueError("missing CSV header")
    _check_site(tags)
    return cells, tags, lines


def _metadata(reader, offset, cadence):
    cells, tags, _ = _metadata_rows(reader, cadence)
    _check_clock(tags, offset, cadence)
    return cells, int(tags["#Year"]) if "#Year" in tags else None


def station_metadata(data, offset, cadence, year=None):
    """Read only the validated CSV preamble, never infer location from observations."""
    reader = _reader(data, offset, 3600 if cadence is None else cadence)
    try:
        _, tags, lines = _metadata_rows(reader, cadence)
        _check_clock(tags, offset, cadence)
        if year is not None and "#Year" in tags and int(tags["#Year"]) != year:
            raise ValueError("weather year differs from station metadata")
        return {key: (value, lines[key]) for key, value in tags.items()}
    except (csv.Error, ValueError) as error:
        raise ValueError(f"CSV line {reader.line_num}: {error}") from None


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
    if cadence and "#Time step" in tags:
        minutes = str(cadence // 60)
        allowed = {minutes, minutes + "min", minutes + " min"}
        if cadence == 3600:
            allowed.update(("hour", "hourly", "1h", "1 h"))
        if " ".join(tags["#Time step"].lower().split()) not in allowed:
            raise ValueError("#Time step must match cadence_seconds")
    if "#Year" in tags and (not re.fullmatch(r"[0-9]{4}", tags["#Year"]) or tags["#Year"] == "0000"):
        raise ValueError("expected a four-digit #Year")


_CAPTIONS = {
    'interval start yyyy-mm-dd hh:mm': ('timestamp', None), 'station id': ('station', None),
    'horizontal global w/m2': ('ghi', 'W/m2'), 'horizontal diffuse w/m2': ('dhi', 'W/m2'),
    'ambient degc': ('temperature', 'degC'), 'wind m/s': ('wind', 'm/s'),
}


@dataclass(frozen=True, slots=True)
class WeatherLegend:
    source_sha256: str
    station_id: str
    utc_offset_minutes: int
    channels: tuple[tuple[str, str, str | None], ...]


def _legend_row(row):
    if len(row) != 5:
        raise ValueError("incomplete weather legend row")
    station, offset, name, role, unit = row
    if not station.strip() or not name.strip() or not re.fullmatch(r"[+-]?[0-9]{1,3}", offset):
        raise ValueError("invalid station, offset or column")
    if not -720 <= int(offset) <= 840 or offset.startswith("-") and int(offset) == 0:
        raise ValueError("invalid UTC offset")
    role, unit = _legend_entry((role, unit or None))
    if role not in _STAMPS | {"station"}:
        _scale(role, unit or "", 3600)
    return (station, int(offset)), (name.strip().casefold(), role, unit)


def extract_weather_legend(data: bytes) -> WeatherLegend:
    """Read an explicit station_id,utc_offset_minutes,column,role,unit mapping table."""
    reader = _reader(data, 0, 3600)
    try:
        if next(reader, None) != ["station_id", "utc_offset_minutes", "column", "role", "unit"]:
            raise ValueError("expected structured weather legend header")
        channels = []
        identities = set()
        for row in reader:
            identity, channel = _legend_row(row)
            identities.add(identity)
            channels.append(channel)
    except (csv.Error, ValueError) as error:
        raise ValueError(f"CSV line {reader.line_num}: {error}") from None
    if len(identities) != 1 or len({name for name, _, _ in channels}) != len(channels):
        raise ValueError("missing or ambiguous station, offset or column")
    roles = {role for _, role, _ in channels}
    if (len(roles) != len(channels) or len(roles & _STAMPS) != 1
            or not {"station", "ghi", "temperature"} <= roles):
        raise ValueError("incomplete or ambiguous weather legend")
    station, offset = identities.pop()
    return WeatherLegend(sha256(data).hexdigest(), station, offset, tuple(channels))


def _heading(name):
    key = name.strip().casefold().replace("²", "2")
    if key in _CAPTIONS:
        return _CAPTIONS[key]
    key = key.replace(" ", "_")
    if key in ("interval_start", "record_time", "timestamp_local", "local_timestamp", "interval_start_local"):
        return "timestamp", None
    if key == "interval_start_utc":
        return "timestamp_utc", None
    if key == "station_id":
        return "station", None
    if key in _DATE_FIELDS | _STAMPS:
        return key, None
    if key == "date":
        return "timestamp", None
    unit = None
    if match := re.fullmatch(r"(.+?)\s*(?:\[([^\]]+)\]|\(([^)]+)\))", name):
        key = match[1].strip().casefold().replace(" ", "_")
        unit = match[2] or match[3]
    elif key not in _ROLES:
        for suffix, symbol in _SUFFIXES.items():
            if key.endswith("_" + suffix):
                key = key.removesuffix("_" + suffix)
                unit = symbol
                break
    if key in _AUXILIARY:
        return key, unit
    return _ROLES.get(key), unit


def weather_header(names):
    """Recognize a complete weather schema, allowing a subsequent units row and metadata year."""
    try:
        headings = _headings(names, None)
        roles, measures = _schema_roles(headings, weather=True)
        _check_axis(roles - measures - {"station"}, has_year=True, cadence=3600)
        declared = [unit for role, unit in headings if role in measures]
        if any(declared) and not all(declared):
            return False
        for role, unit in headings:
            if role in measures and unit:
                _scale(role, unit, 3600)
    except ValueError:
        return False
    return True


def _legend_entry(entry):
    if isinstance(entry, str):
        binding = _CAPTIONS.get(entry.casefold()) or _heading(entry)
        if binding[0]:
            return binding
    if isinstance(entry, Mapping) and 'role' in entry and set(entry) <= {'role', 'unit'}:
        entry = entry['role'], entry.get('unit')
    if isinstance(entry, (tuple, list)) and len(entry) == 2:
        role, unit = entry
        if isinstance(role, str) and (unit is None or isinstance(unit, str)):
            role = _ROLES.get(role.casefold(), role.casefold())
            if role in ('ghi', 'dhi', 'temperature', 'wind') or (role in _STAMPS | {'station'} and unit is None):
                return role, unit
    raise ValueError('unsupported weather legend role or unit')


def _channel_bindings(header, legend):
    if isinstance(legend, WeatherLegend):
        channels = legend.channels
        legend = {name: (role, unit) for name, role, unit in channels}
        if len(channels) != len(legend) or set(legend) != {name.casefold() for name in header}:
            raise ValueError('weather header does not match instruction legend: unknown or missing column')
    if legend is not None and not isinstance(legend, Mapping):
        raise ValueError('expected a weather channel mapping or WeatherLegend')
    bindings = {}
    for name, entry in (legend or {}).items():
        if not isinstance(name, str) or not name.strip() or name.strip().casefold() in bindings:
            raise ValueError('blank or duplicate weather channel name')
        bindings[name.strip().casefold()] = _legend_entry(entry)
    return bindings


def _headings(header, legend):
    bindings = _channel_bindings(header, legend)
    result = []
    for name in header:
        if not isinstance(name, str) or not name.strip():
            raise ValueError('blank or invalid CSV column')
        role, unit = _heading(name)
        declared = bindings.pop(name.casefold(), None)
        if declared:
            if (role and role != declared[0]) or (unit and declared[0] in _STAMPS | {"station"}):
                raise ValueError('channel legend conflicts with CSV heading')
            if unit and declared[1] and _canonical_unit(unit) != _canonical_unit(declared[1]):
                raise ValueError('channel legend conflicts with CSV heading')
            role, unit = declared[0], unit or declared[1]
        if not role:
            raise ValueError('unknown CSV column; declare distinct timestamp and measurement columns')
        result.append((role, unit))
    if bindings:
        raise ValueError('weather legend names missing from header')
    return result


def _canonical_unit(unit):
    unit = unit.strip().replace("²", "2")
    key = unit.casefold()
    if key in ("deg.c", "degc", "°c", "c"):
        return "degC"
    if key in ("w/m2", "wh/m2", "kwh/m2", "m/s"):
        return _SUFFIXES[key]
    return unit


def _scale(role, unit, cadence):
    """Return an exact ratio so conversion precedes rounding to binary floats."""
    if role == "wind":
        if _canonical_unit(unit) != "m/s":
            raise ValueError("WindVel requires an explicit m/s speed column")
        return (1, 1)
    if unit.startswith("[") and unit.endswith("]"):
        unit = unit[1:-1]
    if role == "temperature" and _canonical_unit(unit) == "degC":
        return (1, 1)
    if role in ("ghi", "dhi"):
        scales = {"W/m2": (1, 1), "Wh/m2": (3600, cadence),
                  "kWh/m2": (3_600_000, cadence), "MJ/m2": (1_000_000, cadence)}
        unit = _canonical_unit(unit)
    elif role in ("load", "power"):
        if role == "power" and unit not in ("W", "kW"):
            raise ValueError("P Load requires W or kW; use an explicit interval energy column for Wh or kWh")
        scales = {"W": (1, 1000), "kW": (1, 1), "Wh": (3600, 1000 * cadence), "kWh": (3600, cadence)}
    else:
        raise ValueError("temperature requires explicit Celsius units")
    if unit not in scales:
        raise ValueError(f"missing or incompatible units for {role}")
    return scales[unit]


def _schema_roles(headings, weather):
    names = [role for role, unit in headings]
    roles = set(names)
    if len(roles) != len(names):
        raise ValueError("duplicate or ambiguous CSV columns")
    if weather:
        roles -= _AUXILIARY
    measures = roles - _DATE_FIELDS - _STAMPS - {"station"}
    if weather:
        if not {"ghi", "temperature"} <= measures <= {"ghi", "dhi", "temperature", "wind"}:
            raise ValueError("expected GHI, ambient temperature and optional DHI and WindVel")
    elif 'station' in roles or measures not in ({"load"}, {"power"}):
        raise ValueError("expected one demand column")
    return roles, measures


def _schema(header, reader, year, cadence, weather, channel_legend):
    headings = _headings(header, channel_legend)
    names = [role for role, unit in headings]
    roles, measures = _schema_roles(headings, weather)
    _check_axis(roles - measures - {"station"}, year is not None, cadence)
    units = _units(headings, reader, measures)
    scales = {role: _scale(role, unit, cadence)
              for role, unit in zip(names, units) if role in measures}
    return names, scales


def _units(headings, reader, measures):
    declared = [unit for role, unit in headings if role in measures]
    if all(declared):
        return [unit for role, unit in headings]
    units = [cell.strip() for cell in next(_nonempty_rows(reader), ())]
    if len(units) != len(headings) or any(declared):
        raise ValueError("use explicit units in all headings or a separate units row")
    if any(unit for (role, symbol), unit in zip(headings, units) if role not in measures and role not in _AUXILIARY):
        raise ValueError("expected empty time units and explicit measurement units")
    return units


def _check_axis(axis, has_year, cadence):
    if axis == {"timestamp"} or axis == {"timestamp_utc"}:
        return
    if axis & _STAMPS or not {"month", "day", "hour"} <= axis:
        raise ValueError("supply one timestamp or an unambiguous local calendar")
    if "year" not in axis and not has_year:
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
        stamp = datetime.fromisoformat(raw[:-1] + "+00:00" if raw.endswith("Z") else raw)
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


def _sample(row, scales):
    result = {role: _number(row[role], scale) for role, scale in scales.items()}
    if "temperature" in result and result["temperature"] <= -273.15:
        raise ValueError("ambient temperature must exceed absolute zero")
    for role in ("ghi", "dhi", "wind"):
        if role in result and result[role] < 0:
            raise ValueError(f"{role} must be nonnegative")
    if "dhi" in result and result["dhi"] > result["ghi"]:
        raise ValueError("DHI exceeds GHI after unit conversion")
    return result


def _station(row, expected):
    if "station" not in row:
        return expected
    if not row["station"]:
        raise ValueError("station_id must not be blank")
    if expected is not None and row["station"] != expected:
        raise ValueError("station_id changes within a weather file")
    return row["station"]


def _columns(reader, year, names, scales, delta, cadence, station_id):
    stamps = []
    columns = {role: [] for role in scales}
    for cells in _nonempty_rows(reader):
        if len(cells) != len(names):
            raise ValueError("CSV row width differs from header")
        row = dict(zip(names, (cell.strip() for cell in cells)))
        station_id = _station(row, station_id)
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
        for role, value in _sample(row, scales).items():
            columns[role].append(value)
    if not stamps:
        raise ValueError("missing_coverage: supply interval observations")
    return tuple(stamps), {role: tuple(values) for role, values in columns.items()}


def _observations(data, offset, cadence, *, weather, channel_legend=None, station_id=None):
    reader = _reader(data, offset, cadence)
    try:
        with localcontext(Context(prec=34)):
            header, year = _metadata(reader, offset, cadence)
            names, scales = _schema(header, reader, year, cadence, weather, channel_legend)
            if station_id is not None and 'station' not in names:
                raise ValueError('missing station_id column')
            return _columns(reader, year, names, scales, timedelta(minutes=offset), cadence, station_id)
    except (csv.Error, OverflowError, ValueError) as error:
        raise ValueError(f"CSV line {reader.line_num}: {error}") from None


def extract_weather(data: bytes, *, utc_offset_minutes: int, cadence_seconds: int,
                    channel_legend: Mapping | WeatherLegend | None = None, station_id: str | None = None) -> WeatherSeries:
    """Preserve source identity and mapped measurements, including observed calm wind."""
    if isinstance(channel_legend, WeatherLegend):
        if channel_legend.utc_offset_minutes != utc_offset_minutes:
            raise ValueError('weather legend conflicts with UTC offset')
        if station_id is not None and station_id != channel_legend.station_id:
            raise ValueError('weather legend conflicts with station_id')
        station_id = channel_legend.station_id
    if station_id is not None and (not isinstance(station_id, str) or not station_id.strip()):
        raise ValueError('expected a nonempty station_id')
    stamps, columns = _observations(data, utc_offset_minutes, cadence_seconds, weather=True,
                                    channel_legend=channel_legend, station_id=station_id)
    return WeatherSeries(sha256(data).hexdigest(), stamps, cadence_seconds, columns["ghi"],
                         columns["temperature"], columns.get("dhi"), columns.get("wind"))


def extract_load(data: bytes, *, utc_offset_minutes: int, cadence_seconds: int) -> LoadSeries:
    """Read nonnegative demand as mean kW, not a net import/export meter."""
    stamps, columns = _observations(data, utc_offset_minutes, cadence_seconds, weather=False)
    demand, = columns.values()
    return LoadSeries(sha256(data).hexdigest(), stamps, cadence_seconds, demand)


_TMY3_COLUMNS = ("Date (MM/DD/YYYY)", "Time (HH:MM)", "GHI (W/m^2)", "DHI (W/m^2)", "Dry-bulb (C)", "Wspd (m/s)")


def _header_row(stream):
    try:
        row, = csv.reader([stream.readline().decode("utf-8-sig")], strict=True)
        return [cell.strip() for cell in row]
    except (ValueError, csv.Error):
        raise ValueError("invalid weather file header") from None


def is_epw(data: bytes) -> bool:
    stream = BytesIO(data)
    return stream.readline().removeprefix(b"\xef\xbb\xbf").startswith(b"LOCATION,") and all(
        stream.readline() for _ in range(7))


def _typical_site(name, latitude, longitude, elevation, zone):
    hours = _number(zone)
    require(-12 <= hours <= 14, "invalid UTC offset")
    minutes = round(hours * 60)
    require(abs(minutes - hours * 60) <= 1e-9, "UTC offset must be integer minutes")
    values = dict(name=name, latitude=_number(latitude), longitude=_number(longitude),
                  elevation_m=_number(elevation), utc_offset_minutes=minutes)
    SiteSpec(**values)
    return values


def extract_epw_site(data: bytes) -> dict[str, object]:
    row = _header_row(BytesIO(data))
    require(len(row) >= 10 and row[0] == "LOCATION", "missing EPW LOCATION fields")
    return _typical_site(row[1], row[6], row[7], row[9], row[8])


def is_tmy3(data: bytes) -> bool:
    stream = BytesIO(data)
    try:
        row = _header_row(stream)
        if len(row) != 7:
            return False
        for cell in row[3:]:
            _number(cell)
        return set(_TMY3_COLUMNS[:3]) <= set(_header_row(stream))
    except ValueError:
        return False


def extract_tmy3_site(data: bytes) -> dict[str, object]:
    row = _header_row(BytesIO(data))
    require(len(row) == 7, "expected seven TMY3 station fields")
    return _typical_site(row[1], row[4], row[5], row[6], row[3])


def _ending_hour(year, month, day, hour):
    fields = [v.strip() for v in (year, month, day, hour)]
    require(len(fields[0]) == 4 and all(v.isdecimal() and len(v) <= 4 for v in fields),
            "expected integer calendar fields and a four-digit observation year")
    year, month, day, hour = map(int, fields)
    require(year > 0 and 1 <= hour <= 24, "expected a valid year and hour ending 1..24")
    return year, month, day, hour


def _epw_rows(stream):
    for _ in range(8):
        require(stream.readline(), "incomplete EPW header")
    for row in csv.reader(stream, strict=True):
        require(len(row) >= 22, "incomplete EPW row")
        yield *_ending_hour(*row[:4]), row[13], row[15], row[6], row[21]


def _tmy3_rows(stream):
    reader = csv.reader(stream, strict=True)
    next(reader, None)
    header = [cell.strip() for cell in next(reader, ())]
    require(all(header.count(key) == 1 for key in _TMY3_COLUMNS), "missing or duplicate TMY3 column")
    indices = [header.index(key) for key in _TMY3_COLUMNS]
    for row in reader:
        require(len(row) == len(header), "incomplete TMY3 row")
        date, time, ghi, dhi, temp, wind = (row[i].strip() for i in indices)
        month, day, year = date.split("/")
        require(len(time) == 5 and time[:2].isdigit() and time[2:] == ":00", "expected TMY3 hour ending HH:00")
        yield *_ending_hour(year, month, day, time[:2]), ghi, dhi, temp, wind


def hourly_year(year):
    require(type(year) is int and 1 <= year <= 9999 and not isleap(year), "expected a non-leap year")
    return datetime(year, 1, 1)


def clamp_dhi(ghi, dhi):
    """Allow only rounding and low-light discrepancies in imported hourly data."""
    limit = 15.0 if ghi < 30 else (max(5.0, 0.08 * ghi) if ghi < 100 else max(2.0, 0.02 * ghi))
    require(dhi - ghi <= limit, "DHI exceeds GHI beyond twilight or rounding tolerance")
    return min(ghi, dhi)


def _typical_sample(ghi, dhi, temp, wind):
    ghi, dhi, temp, wind = (_number(cell.strip()) for cell in (ghi, dhi, temp, wind))
    require(0 <= ghi < 9999, "missing or invalid GHI")
    require(-273.15 < temp < 99.9, "missing or invalid dry-bulb temperature")
    require(0 <= wind <= 999, "invalid wind speed")
    require(dhi >= 0, "invalid DHI")
    return ghi, temp, None if dhi == 9999 else clamp_dhi(ghi, dhi), None if wind == 999 else wind


def _typical_weather(data, site, offset, label_year, rows):
    require(type(offset) is int and -720 <= offset <= 840, "invalid UTC offset")
    require(abs(site["utc_offset_minutes"] - offset) <= 1, "station UTC offset mismatch")
    require(len(data) <= 32 * 1024 * 1024 and b"\0" not in data, "invalid weather file or larger than 32 MiB")
    start = hourly_year(label_year)
    years = set()
    samples = []
    try:
        stream = StringIO(data.decode("utf-8-sig"), newline="")
        for index, (year, month, day, hour, *cells) in enumerate(rows(stream)):
            years.add(year)
            local = datetime(label_year, month, day, hour - 1)
            require(local - start == timedelta(hours=index), "expected consecutive hourly intervals from January 1")
            samples.append(_typical_sample(*cells))
    except (ValueError, csv.Error) as error:
        raise ValueError(f"weather hour {len(samples) + 1}: {error}") from None
    require(len(samples) == 8760, "expected 8760 hourly weather rows")
    if len(years) == 1:
        observed = years.pop()
        if not isleap(observed):
            start = start.replace(year=observed)
    first = (start - _EPOCH) // _SECOND - offset * 60
    stamps = tuple(range(first, first + 8760 * 3600, 3600))
    ghi, temp, dhi, wind = zip(*samples)
    require(None not in dhi or all(v is None for v in dhi), "incomplete DHI observations")
    return WeatherSeries(sha256(data).hexdigest(), stamps, 3600, ghi, temp,
                         None if dhi[0] is None else dhi, None if None in wind else wind)


def extract_epw_weather(data: bytes, *, utc_offset_minutes: int, label_year: int = 2021) -> WeatherSeries:
    """Convert EPW ending hours 1..24 to local starts without shifting the date."""
    return _typical_weather(data, extract_epw_site(data), utc_offset_minutes, label_year, _epw_rows)


def extract_tmy3_weather(data: bytes, *, utc_offset_minutes: int, label_year: int = 2021) -> WeatherSeries:
    """Normalize representative months onto a continuous local non-leap calendar."""
    return _typical_weather(data, extract_tmy3_site(data), utc_offset_minutes, label_year, _tmy3_rows)
