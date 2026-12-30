"""Decode explicit interval-start CSVs without selecting or filling observations.

Use ISO local timestamps (or explicitly named UTC timestamps), or PVsyst's
calendar columns, within a single local year. Units must be in the headings
or in a separate units row. Interval energy is converted to mean power over
the declared cadence; PVsyst's P Load is already power.
"""

from collections.abc import Mapping
import csv
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Context, Decimal, DecimalException, localcontext
from hashlib import sha256
from io import StringIO
import math
import re

from pvsyst_auto.domain import LoadSeries, WeatherSeries
from .sheets import PROVENANCE, labels, material, number, one, unit_value
from .tokens import cited


_EPOCH = datetime(1970, 1, 1)
_SECOND = timedelta(seconds=1)
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_ISO = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}(?::00)?(?:Z|[+-][0-9]{2}:[0-5][0-9])?")
_DATE_FIELDS = {"year", "month", "day", "hour", "minute"}
_STAMPS = {"timestamp", "timestamp_utc"}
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
    separators = [mark for mark in (",", ";", "\t", "|") if mark in header]
    if len(separators) != 1:
        raise ValueError("expected one CSV delimiter")
    return csv.reader(StringIO(text, newline=""), delimiter=separators[0], strict=True)


def _metadata_rows(reader, cadence):
    tags = {}
    lines = {}
    for row in reader:
        cells = [cell.strip() for cell in row]
        if not cells or not cells[0].startswith("#"):
            break
        key = cells[0]
        if reader.line_num == 1 and key in ("#Weather data hourly data", "#Meteo hourly data",
                                            "#TMY hourly data", "#Weather data sub-hourly data",
                                            "#Meteo sub-hourly data", "#Weather data subhourly data",
                                            "#Meteo subhourly data"):
            if (cadence and ("sub" in key) != (cadence < 3600)) or any(cells[1:]):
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
    cells, tags, lines = _metadata_rows(reader, cadence)
    _check_clock(tags, offset, cadence)
    return cells, int(tags["#Year"]) if "#Year" in tags else None


def station_metadata(data, offset, cadence, year=None):
    """Read only the validated CSV preamble, never infer location from observations."""
    reader = _reader(data, offset, cadence or 3600)
    try:
        header, tags, lines = _metadata_rows(reader, cadence)
        _check_clock(tags, offset, cadence)
        if year and "#Year" in tags and int(tags["#Year"]) != year:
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
    if "#Year" in tags and not re.fullmatch(r"[0-9]{4}", tags["#Year"]):
        raise ValueError("expected a four-digit #Year")


_CAPTIONS = {
    'interval start yyyy-mm-dd hh:mm': ('timestamp', None), 'station id': ('station', None),
    'horizontal global w/m2': ('ghi', 'W/m2'), 'horizontal diffuse w/m2': ('dhi', 'W/m2'),
    'ambient degc': ('temperature', 'degC'), 'wind m/s': ('wind', 'm/s'),
}
STATION_IDS = {"station", "station id", "weather station", "weather station id", "station code", "station identifier"}
OFFSETS = {"utc offset", "utc offset minutes", "timezone offset", "time zone offset", "fixed utc offset",
           "fixed offset", "time zone", "timezone"}
OPTIONAL_CHANNELS = {"wind channel": "wind", "diffuse channel": "dhi"}
CHANNEL_NAMES = {"wind", "wind speed", "windvel", "wind velocity", "dhi", "diffuse", "diffuse irradiance",
                 "diffuse horizontal irradiance"}
CHANNEL_UNITS = {"wind unit": "wind", "diffuse unit": "dhi"}
_CHANNEL = r"(?:wind(?:vel| speed| velocity)?|dhi|diffuse(?: horizontal)?(?: irradiance)?)"
_DECLARATION = re.compile(
    rf"(?:the )?({_CHANNEL})(?: (?:data|channel|column|measurements?))?\s*"
    r"(?:\(([^)]+)\)|\[([^]]+)\])?\s*(?:(?:is|was|are|were) )?"
    r"(not (?:provided|measured|supplied|recorded|available|mapped|included)|omitted|absent|unavailable|none|"
    r"present|mapped|included|available|measured|recorded|provided|supplied)(?: (?:in|from) (?:the )?(?:weather )?CSV)?", re.I)


def channel_statement(text, token):
    measured = re.fullmatch(r"(windvel|dhi) is measured (wind speed|diffuse irradiance) in (\S+)", text, re.I)
    if measured:
        wind = measured[1].casefold() == "windvel"
        if wind != (measured[2].casefold() == "wind speed"):
            raise ValueError("contradictory channel declaration at " + token.locator)
        text = f"{measured[1]} [{measured[3]}] measured"
    match = _DECLARATION.fullmatch(text)
    if not match:
        return ()
    role = "wind" if match[1].casefold().startswith("wind") else "diffuse"
    state = match[4].casefold()
    absent = state.startswith("not ") or state in {"omitted", "absent", "unavailable", "none"}
    entries = [(role + " channel", cited(token.part("absent" if absent else "present"), token))]
    if unit := match[2] or match[3]:
        try:
            _scale(OPTIONAL_CHANNELS[role + " channel"], unit, 3600)
        except ValueError as error:
            raise ValueError(f"{error} at {token.locator}") from error
        if not absent:
            entries.append((role + " unit", cited(token.part(_canonical_unit(unit)), token)))
    return tuple(entries)


def check_channel_units(entries, data, offset, cadence, legend):
    declarations = [(CHANNEL_UNITS[name], token) for name, token in entries if name in CHANNEL_UNITS]
    if not declarations:
        return
    reader = _reader(data, offset, cadence)
    header, year = _metadata(reader, offset, cadence)
    headings = _headings(header, legend)
    units = _units(headings, reader, {"ghi", "temperature", "wind", "dhi"})
    actual = {role: _canonical_unit(unit) for (role, caption), unit in zip(headings, units) if unit}
    for role, token in declarations:
        if role in actual and token.value != actual[role]:
            raise ValueError(f"{role} declaration conflicts with CSV units at {token.locator}")


@dataclass(frozen=True, slots=True)
class WeatherLegend:
    source_sha256: str
    station_id: str
    utc_offset_minutes: int
    channels: tuple[tuple[str, str, str | None], ...]


def fixed_offset(entries):
    offsets = set()
    for name, token in entries:
        if name == "time basis" and token.key not in {"local standard time", "fixed local time", "local standard", "no daylight saving"}:
            raise ValueError(f"unsupported station time basis {token.value}: require fixed time without DST at {token.locator}")
        if name not in OFFSETS:
            continue
        try:
            offsets.add(_offset(unit_value(token, "min") if name == "utc offset minutes" else token))
        except ValueError as error:
            raise ValueError(f"{error} at {token.locator}") from error
    if not offsets:
        raise ValueError("missing fixed UTC offset")
    if len(offsets) > 1:
        locations = ", ".join(token.locator for name, token in entries if name in OFFSETS)
        raise ValueError("conflicting fixed UTC offset at " + locations)
    return offsets.pop()


def _offset(token):
    text = re.sub(r"^(?:fixed )?(?:(?:local )?standard time )?", "", token.value, flags=re.I)
    if text.startswith("(") and text.endswith(")"):
        text = text[1:-1].strip()
    if text.casefold() == "utc":
        return 0
    match = re.fullmatch(r"(UTC\s*)?([+-]?)([0-9]{1,2})(?::([0-9]{2}))?", text, re.I)
    if match:
        if not (match[4] or match[1] and match[2]):
            raise ValueError("missing_unit for UTC offset")
        if int(match[4] or 0) >= 60:
            raise ValueError("invalid UTC offset")
        minutes = (-1 if match[2] == "-" else 1) * (int(match[3]) * 60 + int(match[4] or 0))
    else:
        minutes = number(token.part(text), {"min": "1", "mins": "1", "minute": "1", "minutes": "1",
                                            "h": "60", "hr": "60", "hour": "60", "hours": "60"})
    if not -720 <= minutes <= 840 or int(minutes) != minutes or not minutes and "-" in text:
        raise ValueError("invalid UTC offset")
    return int(minutes)


def extract_weather_legend(data: bytes) -> WeatherLegend:
    """Read explicit station, standard-time offset and channel captions from an instruction sheet."""
    if type(data) is not bytes or b'\0' in data:
        raise ValueError('expected weather instruction bytes')
    entries = []
    for name, token in labels(data.decode('utf-8-sig')):
        text = (name + " " + token.value).strip()
        entries.extend(channel_statement(text, token) or [(name, token)])
    allowed = PROVENANCE | STATION_IDS | OFFSETS | OPTIONAL_CHANNELS.keys() | CHANNEL_UNITS.keys() | {
        "channel legend", "weather channels", "weather legend", "station zone", "time basis"}
    for name, token in entries:
        if not name and token.key in {"weather legend", "channel legend", "weather instructions"}:
            continue
        if name not in allowed and material(name, token):
            raise ValueError("unknown weather legend clause at " + token.locator)
    identity = one(entries, STATION_IDS, required=True)
    channels = declared_channels(entries)
    if not identity.value or not channels:
        raise ValueError("missing station or channel legend")
    return WeatherLegend(sha256(data).hexdigest(), identity.value, fixed_offset(entries), channels)


def channel_declarations(entries):
    for name, role in OPTIONAL_CHANNELS.items():
        token = one(entries, {name})
        if token is None:
            continue
        if token.key not in {"present", "absent"}:
            raise ValueError("unsupported channel declaration at " + token.locator)
        yield role, token


def declared_channels(entries):
    legends = [token for name, token in entries if name in {"channel legend", "weather channels", "weather legend"}]
    try:
        channels = legend_channels(";".join(token.value for token in legends)) if legends else ()
    except ValueError as error:
        raise ValueError(f"{error} at " + ", ".join(token.locator for token in legends)) from error
    declared = {role for name, role, unit in channels}
    for name, role in CHANNEL_UNITS.items():
        unit = one(entries, {name})
        if unit and any(mapped == role and _canonical_unit(symbol) != unit.value for heading, mapped, symbol in channels):
            raise ValueError(f"{role} declared units differ from channel legend at {unit.locator}")
    for role, token in channel_declarations(entries):
        if token.key == "absent" and role in declared:
            raise ValueError(f"{role} declared both mapped and absent at {token.locator}")
        if token.key == "present" and channels and role not in declared:
            raise ValueError(f"{role} declared present but missing from channel legend at {token.locator}")
    return channels


def _caption(text):
    caption = " ".join(text.split()).replace("²", "2")
    if caption.casefold() in _CAPTIONS:
        return _CAPTIONS[caption.casefold()]
    if caption.casefold() in {"station identifier", "station code", "station_id"}:
        return "station", None
    if re.fullmatch(r"(?:local )?(?:interval start|timestamp)(?: local)?(?: yyyy-mm-dd[ t]hh:mm)?", caption, re.I):
        return "timestamp", None
    if re.fullmatch(r"(?:utc (?:interval start|timestamp)|(?:interval start|timestamp) utc)(?: yyyy-mm-dd[ t]hh:mm)?", caption, re.I):
        return "timestamp_utc", None
    match = re.fullmatch(r"(.+?)(?:\s+in)?\s*(?:\[([^]]+)\]|\(([^)]+)\)|\s+(\S+))", caption)
    if not match:
        return None
    unit = match[2] or match[3] or match[4]
    subject = match[1].casefold().replace(" ", "_")
    aliases = {"horizontal_global": "ghi", "global_horizontal": "ghi", "horizontal_diffuse": "dhi",
               "diffuse_horizontal": "dhi", "ambient": "temperature"}
    role = aliases.get(subject) or _ROLES.get(subject)
    if role in {"ghi", "dhi", "wind", "temperature"}:
        _scale(role, unit, 3600)
        return role, unit
    return None


def legend_channels(line):
    channels = []
    for entry in re.split(r"[;,|]", line.strip().removesuffix('.')):
        parts = re.split(r"\s*[:=]\s*", entry.strip(), maxsplit=1)
        if len(parts) != 2:
            raise ValueError('unknown weather channel or unit in legend')
        name, caption = parts
        binding = _caption(caption)
        if not binding:
            binding, name = _caption(name), caption
        if not binding or not re.fullmatch(r'"[^";|]+"|[\w.-]+(?: [\w.-]+)*', name):
            raise ValueError('unknown weather channel or unit in legend')
        channels.append((name.strip('"').casefold(), *binding))
    if len({name for name, role, unit in channels}) != len(channels):
        raise ValueError('ambiguous duplicate channel in weather legend')
    roles = {role for name, role, unit in channels}
    if (len(roles) != len(channels) or len(roles & _STAMPS) != 1
            or not {'station', 'ghi', 'temperature'} <= roles):
        raise ValueError('incomplete or ambiguous weather legend')
    return tuple(channels)


def _heading(name):
    key = name.strip().casefold()
    if key in _CAPTIONS:
        return _CAPTIONS[key]
    key = key.replace(" ", "_").replace("²", "2")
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
    return _ROLES.get(key), unit


def weather_header(names):
    roles = {_heading(name)[0] for name in names}
    clock = roles & _STAMPS or {"day", "month", "hour"} <= roles
    return bool(clock and roles & {"station", "ghi", "temperature", "dhi", "wind"})


def _legend_entry(entry):
    if isinstance(entry, str):
        binding = _CAPTIONS.get(entry.casefold()) or _heading(entry)
        if binding[0]:
            return binding
    if isinstance(entry, Mapping) and 'role' in entry:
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
    return "degC" if unit in ("deg.C", "degC", "°C", "C") else unit.replace("²", "2")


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


def _schema(header, reader, year, cadence, weather, channel_legend):
    headings = _headings(header, channel_legend)
    names = [role for role, unit in headings]
    roles = set(names)
    if len(roles) != len(names):
        raise ValueError("duplicate or ambiguous CSV columns")
    measures = roles - _DATE_FIELDS - _STAMPS - {"station"}
    if weather:
        if not {"ghi", "temperature"} <= measures <= {"ghi", "dhi", "temperature", "wind"}:
            raise ValueError("expected GHI, ambient temperature and optional DHI and WindVel")
    elif 'station' in roles or measures not in ({"load"}, {"power"}):
        raise ValueError("expected one demand column")
    _check_axis(roles - measures - {"station"}, year, cadence)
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


def _columns(reader, year, names, scales, delta, cadence, station_id):
    stamps = []
    columns = {role: [] for role in scales}
    for cells in reader:
        if len(cells) != len(names):
            raise ValueError("CSV row width differs from header")
        row = dict(zip(names, (cell.strip() for cell in cells)))
        station = row.get("station", "")
        if "station" in row and not station:
            raise ValueError("station_id must not be blank")
        if "station" in row and station_id is None:
            station_id = station
        if station_id is not None and station != station_id:
            raise ValueError("station_id changes within a weather file")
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
