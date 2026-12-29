"""Bind original station records and channel legends to a complete local calendar."""

from calendar import isleap
import csv
from dataclasses import dataclass
from datetime import datetime, timedelta
from io import StringIO
import json
from pathlib import PureWindowsPath
import re

from .. import domain
from ..domain.values import Value
from .sheets import CAPTION, PROJECT, degrees, labels, metres, number, one, reject_unknown, unit_value, validate_scope
from .tokens import Evidence, cited
from .weather import WeatherLegend, extract_weather, extract_weather_legend, legend_channels


TITLES = {"station", "station metadata", "weather station", "station information", "site metadata", "site data",
          "weather station metadata", "weather metadata", "site and station metadata", "site and weather station"}
SITE = {"site", "site name", "project site"}
IDENTITY = {"station", "station id", "weather station", "weather station id", "station code", "station identifier"}
LATITUDE = {"latitude", "lat", "site latitude", "station latitude"}
LONGITUDE = {"longitude", "lon", "lng", "site longitude", "station longitude"}
ALTITUDE = {"altitude", "elevation", "site elevation", "site altitude", "station elevation", "station altitude"}
OFFSET = {"utc offset", "utc offset minutes", "timezone offset", "time zone offset", "fixed utc offset",
          "fixed offset", "time zone", "timezone"}
YEAR = {"year", "calendar year", "weather year", "observation year", "data year"}
CADENCE = {"cadence", "interval", "interval length", "time step", "timestep", "sampling interval", "weather cadence"}
CONVENTION = {"interval convention", "timestamp convention", "timestamps", "timestamp", "time convention"}
LEGEND = {"channel legend", "weather channels", "weather legend"}
WEATHER_FILE = {"weather file", "weather filename", "weather csv", "weather data file", "observations file"}
FIELDS = (SITE | IDENTITY | OFFSET | YEAR | CADENCE | CONVENTION | LEGEND | LATITUDE | LONGITUDE | ALTITUDE |
          WEATHER_FILE | {"country", "nation", "calendar"})


@dataclass(frozen=True, slots=True)
class Station(Value):
    site: str
    latitude: float
    longitude: float
    altitude: float
    country: str
    offset: int


def _offset(token):
    match = re.fullmatch(r"(UTC\s*)?([+-]?)([0-9]{1,2})(?::([0-9]{2}))?", token.value, re.I)
    if match:
        domain.require(match[4] or match[1] and match[2], "missing_unit for UTC offset")
        minutes = int(match[4] or 0)
        domain.require(minutes < 60, "invalid UTC offset")
        value = (-1 if match[2] == "-" else 1) * (int(match[3]) * 60 + minutes)
    elif token.key == "utc":
        value = 0
    else:
        value = number(token, {"min": "1", "mins": "1", "minute": "1", "minutes": "1", "h": "60", "hr": "60",
                               "hour": "60", "hours": "60"})
    domain.require(value or "-" not in token.value, "invalid UTC offset")
    domain.require(-720 <= value <= 840 and int(value) == value, "invalid UTC offset")
    return int(value)


def _cadence(token):
    if token.key == "hourly":
        return 3600
    value = number(token, {"s": "1", "sec": "1", "seconds": "1", "min": "60", "mins": "60", "minute": "60",
                           "minutes": "60", "h": "3600", "hr": "3600", "hour": "3600", "hours": "3600"})
    domain.require(value in (300, 600, 900, 1800, 3600), "invalid cadence")
    return int(value)


def _reading(entries, names, parse, *, required=True):
    values = {parse(token) for name, token in entries if name in names}
    label = sorted(names)[0]
    domain.require(not required or values, "missing " + label)
    domain.require(len(values) <= 1, "conflicting " + label)
    return next(iter(values), None)


def _fixed_offset(entries):
    offsets = ((name, unit_value(token, "min") if name == "utc offset minutes" else token) for name, token in entries)
    return _reading(offsets, OFFSET, _offset)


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
    domain.require(len(names) <= 1 and len(paths) <= 1, "conflicting weather file")
    return next(iter(names), None)


def metadata(book, entries):
    reject_unknown(book, entries, FIELDS, TITLES)
    site = one(entries, SITE, required=True)
    latitude = _reading(entries, LATITUDE, degrees)
    longitude = _reading(entries, LONGITUDE, degrees)
    domain.require(abs(latitude) <= 90 and abs(longitude) <= 180, "invalid station coordinates")
    altitude = _reading(entries, ALTITUDE, metres)
    country = one(entries, {"country", "nation"}, required=True)
    offset = _fixed_offset(entries)
    _clock(entries, None, required=False)
    _file(entries)
    if channels := one(entries, LEGEND):
        legend_channels(channels.value)
    for name, token in entries:
        if name in SITE | WEATHER_FILE:
            field = "site" if name in SITE else "weather_file"
            book.add(cited(token, one(entries, PROJECT)), field, token.value, "declared", "project", book.project, "project")
    return Station(site.value, latitude, longitude, altitude, country.value, offset)


def typed(item):
    return item.data.lstrip().startswith(b"{")


def site(item, scope, *, entries=None):
    if typed(item):
        station = domain.decode_value(Station, json.loads(item.data))
        domain.require(domain.canonical_bytes(station) == item.data, "ambiguous station metadata")
        return station
    if entries is None:
        entries = tuple(labels(item.data.decode("utf-8-sig")))
    validate_scope(entries, scope)
    book = Evidence(item.source(scope), scope)
    station = metadata(book, entries)
    domain.require(not book.diagnostics, "; ".join(book.diagnostics))
    return station


def legend(item, scope):
    text = item.data.decode("utf-8-sig")
    fields = []
    mappings = []
    declarations = []
    for line in text.splitlines():
        if re.match(r"\s*[^;|:=]+\s*=\s*" + CAPTION, line, re.I):
            mappings.append(line)
            continue
        if re.fullmatch(r"\s*station ID\s+[\w.-]+[;, .]+UTC offset\s+[+-]?\d+ minutes\.?\s*", line, re.I):
            declarations.append(line)
            continue
        if line.strip().casefold() not in {"weather legend", "channel legend", "weather instructions"}:
            fields.append(line)
    entries = tuple(labels("\n".join(fields)))
    validate_scope(entries, scope)
    if declarations:
        domain.require(all(name in PROJECT for name, token in entries), "unknown weather legend clause")
        domain.require(len(declarations) == len(mappings) == 1, "missing or ambiguous weather legend")
        return extract_weather_legend(item.data)
    domain.require(all(name in PROJECT | IDENTITY | OFFSET | LEGEND for name, token in entries),
                   "unknown weather legend clause")
    identity = one(entries, IDENTITY, required=True)
    mappings.extend(token.value for name, token in entries if name in LEGEND)
    domain.require(len(mappings) == 1, "missing or ambiguous channel legend")
    return WeatherLegend(item.source(scope).sha256, identity.value, _fixed_offset(entries), legend_channels(mappings[0]))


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


def _clock(entries, binding, *, required=True):
    identity = one(entries, IDENTITY, required=required and not binding)
    station_id = identity.value if identity else getattr(binding, "station_id", None)
    year = _calendar(entries, required)
    cadence = _reading(entries, CADENCE, _cadence, required=required)
    convention = one(entries, CONVENTION, required=required)
    if convention:
        domain.require(convention.key in {"start", "interval start", "start of interval", "interval starts"},
                       "unsupported interval convention")
    return station_id, year, cadence


def _check_location(data, station):
    text = data.decode("utf-8-sig")
    header = next((line for line in StringIO(text) if not line.lstrip().startswith("#")), "")
    domain.require(header.strip(), "missing weather header")
    separators = [mark for mark in ",;\t|" if mark in header]
    domain.require(len(separators) == 1, "expected one CSV delimiter")
    if not text.lstrip().startswith("#"):
        return
    expected = {"#Site": station.site, "#Country": station.country, "#Latitude": station.latitude,
                "#Longitude": station.longitude, "#Altitude": station.altitude}
    reader = csv.reader(StringIO(text, newline=""), delimiter=separators[0], strict=True)
    try:
        for row in reader:
            domain.require(row and row[0].strip(), f"empty weather row at line:{reader.line_num}")
            name = row[0].strip()
            if not name.startswith("#"):
                break
            if name in expected:
                domain.require(len(row) == 2 and row[1].strip(), f"incomplete weather metadata at line:{reader.line_num}")
                value = row[1].strip() if isinstance(expected[name], str) else float(row[1])
                domain.require(value == expected[name], f"weather metadata mismatch at line:{reader.line_num}")
    except csv.Error as error:
        raise ValueError(f"invalid weather metadata at line:{reader.line_num}") from error


def observations(item, location, scope, legends, *, entries=None):
    if entries is None and not typed(location):
        entries = tuple(labels(location.data.decode("utf-8-sig")))
    station = site(location, scope, entries=entries)
    if typed(location):
        return extract_weather(item.data, utc_offset_minutes=station.offset, cadence_seconds=3600)
    filename = _file(entries)
    domain.require(not filename or filename == item.name.casefold(), "weather file differs from station metadata")
    bindings = [legend(source, scope) for source in legends]
    domain.require(len(bindings) <= 1, "ambiguous weather legends")
    binding = next(iter(bindings), None)
    station_id, year, cadence = _clock(entries, binding)
    if channels := one(entries, LEGEND):
        domain.require(not binding, "ambiguous weather legends")
        binding = WeatherLegend(location.source(scope).sha256, station_id, station.offset, legend_channels(channels.value))
    series = extract_weather(item.data, utc_offset_minutes=station.offset, cadence_seconds=cadence,
                             station_id=station_id, channel_legend=binding)
    _check_location(item.data, station)
    start = datetime(1970, 1, 1) + timedelta(seconds=series.timestamps_utc[0], minutes=station.offset)
    domain.require(start.year == year, "weather year differs from station metadata")
    domain.require(start == datetime(year, 1, 1) and len(series.timestamps_utc) * cadence == (365 + isleap(year)) * 86400,
                   "missing_coverage: supply a complete local weather year")
    return series
