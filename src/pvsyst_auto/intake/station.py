"""Bind original station records and channel legends to a complete local calendar."""

from calendar import isleap
from dataclasses import dataclass
from datetime import datetime, timedelta
import json
from pathlib import PureWindowsPath
import re

from .. import domain
from ..domain.values import Value
from .sheets import PROJECT, degrees, labels, metres, number, one, reject_unknown, validate_scope
from .survey import design_temperatures
from .tokens import Evidence, cited
from .weather import (CHANNEL_NAMES, CHANNEL_UNITS, OFFSETS, OPTIONAL_CHANNELS, STATION_IDS, WeatherLegend,
                      channel_declarations, channel_statement, check_channel_units, declared_channels,
                      extract_weather, extract_weather_legend, fixed_offset, station_metadata)


TITLES = {"station", "station record", "station metadata", "weather station", "station information", "site metadata", "site data",
          "weather station metadata", "weather metadata", "site and station metadata", "site and weather station"}
SITE = {"site", "site name", "project site"}
IDENTITY = STATION_IDS
LATITUDE = {"latitude", "lat", "site latitude", "station latitude"}
LONGITUDE = {"longitude", "lon", "lng", "site longitude", "station longitude"}
ALTITUDE = {"altitude", "elevation", "site elevation", "site altitude", "station elevation", "station altitude"}
OFFSET = OFFSETS
YEAR = {"year", "calendar year", "weather year", "observation year", "data year"}
CADENCE = {"cadence", "interval", "interval length", "time step", "timestep", "sampling interval", "weather cadence"}
CONVENTION = {"interval convention", "timestamp convention", "timestamps", "timestamp", "time convention"}
LEGEND = {"channel legend", "weather channels", "weather legend"}
WEATHER_FILE = {"weather file", "weather filename", "weather csv", "weather data file", "observations file"}
FIELDS = (SITE | IDENTITY | OFFSET | YEAR | CADENCE | CONVENTION | LEGEND | LATITUDE | LONGITUDE | ALTITUDE |
          WEATHER_FILE | OPTIONAL_CHANNELS.keys() | CHANNEL_UNITS.keys() | {"country", "nation", "calendar",
          "time basis", "station zone", "coordinate convention", "interval count"})
_DECIMAL = r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)"
_DEGREES = r"(?:(?:signed )?(?:decimal )?deg(?:rees?)?|°)"
_DIRECTION = r"(?:north|south|east|west|[NSEW])"
_ANGLE = rf"{_DECIMAL}\s*(?:{_DEGREES})?\s*(?:{_DIRECTION})?"
_AXES = r"\(?lat(?:itude)?\s*(?:/|,|and)\s*lon(?:gitude)?\)?"
_COORDINATES = rf"(?:(?:site |station )?coordinates?(?:\s+{_AXES})?|{_AXES})"
_PAIR = re.compile(rf"{_COORDINATES}\s*(?:(?:are |is )?(?:in )?({_DEGREES}))?\s*(?:are|is|:|=)?\s*"
                   rf"\(?\s*({_ANGLE})\s*[,;/]\s*({_ANGLE})\s*\)?\s*({_DEGREES})?", re.I)
_UNITS = re.compile(rf"{_COORDINATES}(?: units?| convention)?\s+(?:(?:are|is|given|expressed)\s+)*"
                    rf"(?:in\s+)?{_DEGREES}", re.I)
_TIME = re.compile(r"(?:(?:the )?(?:clock|time basis|time zone|time|timestamps?|observations?)\s*(?:is |are |use[sd]? )?)?"
                   r"(?:fixed )?(?:(?:local )?(?:standard )?time\s*)?(?:at |of |is )?\(?"
                   r"(UTC\s*[+-]\d{1,2}(?::\d{2})?|UTC|[+-]\d{1,2}:\d{2})\)?"
                   r"(?:\s*(?:,\s*)?\(?((?:with no|without|no) (?:DST|daylight savings?(?: time)?))\)?)?", re.I)
_LEAD = re.compile(r"(?:the )?(?:(?:weather|site|station) )?(?:observations?|series|file|data|readings?|records?) "
                   r"(?:uses?|covers?|spans?|follows?|(?:(?:is|are|was|were) )?(?:recorded|reported|logged) "
                   r"(?:at|in|for|using))\s+", re.I)
_INTERVALS = re.compile(r"(?:(?:the )?(?:file|series|data|weather file|CSV) (?:contains?|has|includes?|provides?) )?"
                        r"(?:(\d{1,3}(?:,\d{3})+|\d+) )?(hourly|\d+[ -](?:min(?:ute)?s?|seconds?|hours?))"
                        r"(?: (?:local )?(interval[ -]starts?|intervals?|observations?|samples?|readings?))?", re.I)
_PROSE = re.compile(r"\s*(?:,(?!\d{3}\b)\s*(?:(?:and|with) )?|\s+(?:and|with|at|in|for|(?:is |was )?recorded in)\s+|\.\s+)"
                    r"(?=(?:latitude|longitude|lat|lon|altitude|elevation|country|station id|calendar year|"
                    r"fixed|local standard time|UTC|timestamps?|cadence|wind(?:vel)?|DHI|diffuse|no DST|no daylight|hourly|"
                    r"\d[\d,]*[ -](?:hourly|minutes?|min)\b)\b)", re.I)


@dataclass(frozen=True, slots=True)
class Station(Value):
    site: str
    latitude: float
    longitude: float
    altitude: float
    country: str
    offset: int


def _coordinate(token, directions, corroborated):
    match = re.fullmatch(rf"({_DECIMAL})\s*({_DEGREES})?\s*({_DIRECTION})?", token.value, re.I)
    if not match:
        return degrees(token)
    direction = (match[3] or "")[:1].upper()
    domain.require(match[2] or direction or corroborated, "missing_unit")
    domain.require(not direction or direction in directions, "invalid coordinate hemisphere")
    value = degrees(token.part(match[1] + " deg"))
    if not direction:
        return value
    domain.require(value >= 0 or direction in "SW", "conflicting coordinate sign")
    domain.require(not match[1].startswith("+") or direction in "NE", "conflicting coordinate sign")
    return -abs(value) if direction in "SW" else value


def _location_entries(text, token):
    if mast := re.fullmatch(r"(?:the )?(?:mast|station) at (.+?) stands at an altitude of (.+)", text, re.I):
        return [("site", cited(token.part(mast[1]), token)), ("altitude", cited(token.part(mast[2]), token))]
    text = re.sub(r"^(?:its |the )?(?:surveyed )?position is ", "", text, flags=re.I)
    if _UNITS.fullmatch(text):
        return [("coordinate convention", cited(token.part("degrees"), token))]
    if pair := _PAIR.fullmatch(text):
        entries = [("latitude", cited(token.part(pair[2].strip()), token)),
                   ("longitude", cited(token.part(pair[3].strip()), token))]
        if pair[1] or pair[4]:
            entries.append(("coordinate convention", cited(token.part("degrees"), token)))
        return entries
    if match := re.fullmatch(r"(?:the )?(latitude|longitude|lat|lon|altitude|elevation|country|station id) "
                             r"(?:is |of )?(.+)", text, re.I):
        return [(match[1].casefold(), cited(token.part(match[2]), token))]
    return ()


def _time_entries(text, token):
    if match := re.fullmatch(r"(?:the |our )?weather file is (\S+)", text, re.I):
        return [("weather file", cited(token.part(match[1]), token))]
    if match := re.fullmatch(r"(?:the )?logger uses (?:a )?fixed (UTC[+-]\d\d?:\d\d) offset", text, re.I):
        return [("utc offset", cited(token.part(match[1]), token))]
    if re.fullmatch(r"read (?:each |the )?hourly timestamps? as (?:the )?interval start", text, re.I):
        return [("cadence", cited(token.part("hourly"), token)),
                ("interval convention", cited(token.part("interval start"), token))]
    if match := _TIME.fullmatch(text):
        entries = [("utc offset", cited(token.part(match[1]), token))]
        if match[2]:
            entries.append(("time basis", cited(token.part("no daylight saving"), token)))
        return entries
    if re.fullmatch(r"(?:no|without) (?:DST|daylight savings?(?: time)?)", text, re.I):
        return [("time basis", cited(token.part("no daylight saving"), token))]
    if re.fullmatch(r"(?:fixed )?(?:local )?standard time", text, re.I):
        return [("time basis", cited(token.part("local standard time"), token))]
    if match := re.fullmatch(r"(?:(?:the )?(?:weather )?(?:file|series|data|observations?) "
                             r"(?:cover[s]?|for|span[s]?|are for) )?(?:the )?(?:calendar |weather |observation )?"
                             r"year (?:is |of )?(\d{4})", text, re.I):
        return [("calendar year", cited(token.part(match[1]), token))]
    cadence = re.sub(r"^(?:cadence|time step|sampling interval|interval length) (?:is |of )?", "", text, flags=re.I)
    if match := _INTERVALS.fullmatch(cadence):
        entries = [("cadence", cited(token.part(match[2].lower().replace("-", " ")), token))]
        if match[1]:
            entries.append(("interval count", cited(token.part(match[1].replace(",", "")), token)))
        if match[3] and "start" in match[3].casefold():
            entries.append(("interval convention", cited(token.part("interval start"), token)))
        return entries
    if re.fullmatch(r"(?:(?:the )?(?:timestamps?|time stamps?|times?|records?) (?:are |mark |denote |represent |use )?)?"
                    r"(?:the )?(?:local )?(?:interval[ -]starts?|start of (?:the |each )?interval)", text, re.I):
        return [("interval convention", cited(token.part("interval start"), token))]
    return ()


def _prose_entries(text, token):
    lead = _LEAD.match(text)
    if lead:
        text = text[lead.end():]
    result = []
    for part in _PROSE.split(text):
        items = channel_statement(part, token) or _time_entries(part, token) or _location_entries(part, token)
        if not items:
            domain.require(not lead, "unknown_material_clause: clarify station observations at " + token.locator)
            return ()
        result.extend(items)
    return result


def _expand(name, token):
    if name in LEGEND | OPTIONAL_CHANNELS.keys() | CHANNEL_UNITS.keys() or not name and token.key in TITLES:
        return [(name, token)]
    text = (name + " " + token.value).strip()
    if name == "utc offset minutes" or name in OFFSET and not re.search(r"UTC|daylight|DST", token.value, re.I):
        return [(name, token)]
    if name in OFFSET | CADENCE | CONVENTION | {"clock", "time basis"}:
        text = token.value
    if _UNITS.fullmatch(text) or _PAIR.fullmatch(text):
        return _location_entries(text, token)
    if name in {"coordinate units", "coordinate convention"} or re.fullmatch(rf"{_AXES} (?:are )?in \w+", text, re.I):
        raise ValueError("incompatible_units for coordinates at " + token.locator)
    if name and name not in FIELDS | CHANNEL_NAMES | {"clock", "coordinates", "station coordinates", "coordinate units"}:
        return [(name, token)]
    result = _prose_entries(text, token)
    if not result:
        return [(name, token)]
    if name in OFFSET and result[0][0] not in OFFSET:
        return [(name, token)]
    if name in CADENCE and result[0][0] not in CADENCE:
        return [(name, token)]
    return result


def station_entries(entries):
    """Expand recognized station correspondence without dropping residual material clauses."""
    entries = tuple(entries)
    result = []
    index = 0
    while index < len(entries):
        name, token = entries[index]
        index += 1
        if index < len(entries) and _split_count(name, token, *entries[index]):
            tail = entries[index][1]
            token = cited(token.part(token.value + "," + tail.value), token, tail)
            index += 1
        result.extend(_expand(name, token))
    return tuple(result)


def _split_count(name, token, following, tail):
    """An identity-like subject can split a thousands group into two same-line tokens."""
    return (not following and name in SITE | WEATHER_FILE and _LEAD.match(name + " " + token.value)
            and token.locator.partition(":char:")[0] == tail.locator.partition(":char:")[0]
            and re.search(r"\b(?:in|with|at|of) \d{1,3}$", token.value, re.I)
            and re.match(r"\d{3} (?:hourly|\d+[ -](?:min(?:ute)?s?|seconds?))\b", tail.value, re.I))


def _cadence(token):
    if token.key == "hourly":
        return 3600
    value = number(token, {"s": "1", "sec": "1", "seconds": "1", "min": "60", "mins": "60", "minute": "60",
                           "minutes": "60", "h": "3600", "hr": "3600", "hour": "3600", "hours": "3600"})
    domain.require(value in (300, 600, 900, 1800, 3600), "invalid cadence")
    return int(value)


def _reading(entries, names, parse, *, required=True):
    values = set()
    hits = [token for name, token in entries if name in names]
    for token in hits:
        try:
            values.add(parse(token))
        except ValueError as error:
            raise ValueError(f"{error} at {token.locator}") from error
    label = sorted(names)[0]
    domain.require(not required or values, "missing " + label)
    domain.require(len(values) <= 1, "conflicting " + label + " at " + ", ".join(token.locator for token in hits))
    return next(iter(values), None)


def _file(entries):
    names = set()
    paths = set()
    for name, token in entries:
        if name not in WEATHER_FILE:
            continue
        path = PureWindowsPath(token.value)
        domain.require(not path.anchor and ":" not in token.value and not {"..", "~"}.intersection(path.parts)
                       and path.name and not token.value.endswith(("/", "\\")),
                       "unsafe weather file at " + token.locator)
        names.add(path.name.casefold())
        if len(path.parts) > 1:
            paths.add(path)
    locations = ", ".join(token.locator for name, token in entries if name in WEATHER_FILE)
    domain.require(len(names) <= 1 and len(paths) <= 1, "conflicting weather file at " + locations)
    return next(iter(names), None)


def metadata(book, entries, *, weather_data: bytes | None = None):
    entries = station_entries(design_temperatures(book, entries))
    return _metadata(book, entries, weather_data)


def _metadata(book, entries, weather_data):
    reject_unknown(book, entries, FIELDS, TITLES)
    site = one(entries, SITE, required=True)
    offset = fixed_offset(entries)
    identity, year, cadence = _clock(entries, None, required=False)
    tags = station_metadata(weather_data, offset, cadence, year) if weather_data is not None else {}
    units = one(entries, {"coordinate convention"})
    domain.require(not units or re.fullmatch(_DEGREES, units.value, re.I), "incompatible_units for coordinates")
    latitude = _reading(entries, LATITUDE, lambda token: _coordinate(token, "NS", units or "#Latitude" in tags))
    longitude = _reading(entries, LONGITUDE, lambda token: _coordinate(token, "EW", units or "#Longitude" in tags))
    domain.require(abs(latitude) <= 90 and abs(longitude) <= 180, "invalid station coordinates")
    altitude = _reading(entries, ALTITUDE, metres)
    country = one(entries, {"country", "nation"}, required=True)
    location = Station(site.value, latitude, longitude, altitude, country.value, offset)
    _check_location(tags, location)
    _file(entries)
    declared_channels(entries)
    for name, token in entries:
        if name in SITE | WEATHER_FILE:
            field = "site" if name in SITE else "weather_file"
            book.add(cited(token, one(entries, PROJECT)), field, token.value, "declared", "project", book.project, "project")
    return location


def typed(item):
    return item.data.lstrip().startswith(b"{")


def site(item, scope, *, entries=None, weather_data: bytes | None = None):
    if typed(item):
        station = domain.decode_value(Station, json.loads(item.data))
        domain.require(domain.canonical_bytes(station) == item.data, "ambiguous station metadata")
        if weather_data is not None:
            _check_location(station_metadata(weather_data, station.offset, 3600), station)
        return station
    if entries is None:
        entries = tuple(labels(item.data.decode("utf-8-sig")))
    validate_scope(entries, scope)
    book = Evidence(item.source(scope), scope)
    station = metadata(book, entries, weather_data=weather_data)
    domain.require(not book.diagnostics, "; ".join(book.diagnostics))
    return station


def legend(item, scope):
    entries = tuple(labels(item.data.decode("utf-8-sig")))
    validate_scope(entries, scope)
    return extract_weather_legend(item.data)


def _calendar(entries, required):
    calendar = one(entries, {"calendar"})
    numeric = calendar and re.fullmatch(r"[0-9]{4}", calendar.value)
    year = one(entries, YEAR | ({"calendar"} if numeric else set()), required=required)
    if year:
        domain.require(re.fullmatch(r"[0-9]{4}", year.value) and int(year.value) > 0, "invalid station year")
    if calendar and not numeric and calendar.key not in {"gregorian", "local gregorian"}:
        leap = {"leap", "leap year", "366 days"}
        ordinary = {"non leap", "non leap year", "common year", "365 days"}
        domain.require(year and calendar.key in leap | ordinary and (calendar.key in leap) == isleap(int(year.value)),
                       "inconsistent station calendar")
    return int(year.value) if year else None


def _clock(entries, binding, *, required=True, site_bound=False):
    identity = one(entries, IDENTITY, required=required and not binding and not site_bound)
    station_id = identity.value if identity else getattr(binding, "station_id", None)
    year = _calendar(entries, required)
    cadence = _reading(entries, CADENCE, _cadence, required=required)
    count = one(entries, {"interval count"})
    if count:
        domain.require(count.value.isdecimal() and year and cadence and
                       int(count.value) * cadence == (365 + isleap(year)) * 86400,
                       "inconsistent station interval count at " + count.locator)
    conventions = [token for name, token in entries if name in CONVENTION]
    domain.require(not required or conventions, "missing interval convention")
    for convention in conventions:
        domain.require(re.fullmatch(r"(?:the )?(?:interval starts?|start(?: of (?:the |each )?interval)?)", convention.key),
                       "unsupported interval convention at " + convention.locator)
    return station_id, year, cadence


def _check_location(data, station):
    tags = station_metadata(data, station.offset, None) if isinstance(data, bytes) else data
    expected = {"#Site": station.site, "#Country": station.country, "#Latitude": station.latitude,
                "#Longitude": station.longitude, "#Altitude": station.altitude}
    for name, (value, line) in tags.items():
        if name in expected:
            observed = value if isinstance(expected[name], str) else float(value)
            domain.require(observed == expected[name], f"weather metadata mismatch for {name} at line:{line}")


def observations(item, location, scope, legends, *, entries=None):
    if typed(location):
        station = site(location, scope, weather_data=item.data)
        return extract_weather(item.data, utc_offset_minutes=station.offset, cadence_seconds=3600)
    if entries is None:
        entries = tuple(labels(location.data.decode("utf-8-sig")))
    validate_scope(entries, scope)
    book = Evidence(location.source(scope), scope)
    entries = station_entries(design_temperatures(book, entries))
    station = _metadata(book, entries, item.data)
    domain.require(not book.diagnostics, "; ".join(book.diagnostics))
    filename = _file(entries)
    domain.require(not filename or filename == item.name.casefold(), "weather file differs from station metadata")
    bindings = [legend(source, scope) for source in legends]
    domain.require(len(bindings) <= 1, "ambiguous weather legends")
    binding = next(iter(bindings), None)
    tags = station_metadata(item.data, station.offset, None)
    site_bound = filename and {"#Site", "#Country", "#Latitude", "#Longitude", "#Altitude"} <= tags.keys()
    station_id, year, cadence = _clock(entries, binding, site_bound=site_bound)
    if channels := declared_channels(entries):
        domain.require(not binding, "ambiguous weather legends")
        binding = WeatherLegend(location.source(scope).sha256, station_id, station.offset, channels)
    series = extract_weather(item.data, utc_offset_minutes=station.offset, cadence_seconds=cadence,
                             station_id=station_id, channel_legend=binding)
    check_channel_units(entries, item.data, station.offset, cadence, binding)
    measurements = {"wind": series.wind_m_s, "dhi": series.dhi_w_m2}
    for role, token in channel_declarations(entries):
        if token.key == "present":
            domain.require(measurements[role] is not None, f"{role} declared present but missing from weather at {token.locator}")
        else:
            domain.require(measurements[role] is None, f"{role} observed but declared absent at {token.locator}")
    start = datetime(1970, 1, 1) + timedelta(seconds=series.timestamps_utc[0], minutes=station.offset)
    domain.require(start.year == year, "weather year differs from station metadata")
    domain.require(start == datetime(year, 1, 1) and len(series.timestamps_utc) * cadence == (365 + isleap(year)) * 86400,
                   "missing_coverage: supply a complete local weather year")
    return series
