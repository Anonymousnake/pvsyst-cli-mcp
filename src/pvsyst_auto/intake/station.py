"""Bind original station records and channel legends to a complete local calendar."""

from calendar import isleap
from dataclasses import dataclass
from datetime import datetime, timedelta
import json
import re

from .. import domain
from ..domain.values import Value
from .sheets import PROJECT, degrees, labels, metres, number, one, reject_unknown, validate_scope
from .text import records
from .tokens import cited
from .weather import WeatherLegend, extract_weather, extract_weather_legend, legend_channels


TITLES = {"station", "station metadata", "weather station", "station information", "site metadata", "site data"}
SITE = {"site", "site name"}
IDENTITY = {"station id", "weather station", "station code"}
OFFSET = {"utc offset", "utc offset minutes", "timezone offset", "fixed utc offset"}
YEAR = {"year", "calendar year"}
CADENCE = {"cadence", "interval", "interval length", "time step"}
CONVENTION = {"interval convention", "timestamp convention"}
LEGEND = {"channel legend", "weather channels"}
FIELDS = (SITE | IDENTITY | OFFSET | YEAR | CADENCE | CONVENTION | LEGEND |
          {"latitude", "longitude", "country", "nation", "elevation", "altitude", "weather file"})


@dataclass(frozen=True, slots=True)
class Station(Value):
    site: str
    latitude: float
    longitude: float
    altitude: float
    country: str
    offset: int


def _offset(token):
    match = re.fullmatch(r"(?:UTC\s*)?([+-]?)(\d{1,2}):(\d{2})", token.value, re.I)
    if match:
        domain.require(int(match[3]) < 60 and token.value != "-00:00", "invalid UTC offset")
        value = (-1 if match[1] == "-" else 1) * (int(match[2]) * 60 + int(match[3]))
    else:
        value = number(token, {"min": "1", "mins": "1", "minute": "1", "minutes": "1", "h": "60", "hours": "60"})
    domain.require(-720 <= value <= 840 and int(value) == value, "invalid UTC offset")
    return int(value)


def _cadence(token):
    value = number(token, {"s": "1", "sec": "1", "seconds": "1", "min": "60", "mins": "60", "minute": "60",
                           "minutes": "60", "h": "3600", "hr": "3600", "hour": "3600", "hours": "3600"})
    domain.require(value in (300, 600, 900, 1800, 3600), "invalid cadence")
    return int(value)


def metadata(book, entries):
    reject_unknown(book, entries, FIELDS, TITLES)
    site = one(entries, SITE, required=True)
    latitude = degrees(one(entries, {"latitude"}, required=True))
    longitude = degrees(one(entries, {"longitude"}, required=True))
    domain.require(abs(latitude) <= 90 and abs(longitude) <= 180, "invalid station coordinates")
    altitude = metres(one(entries, {"altitude", "elevation"}, required=True))
    country = one(entries, {"country", "nation"}, required=True)
    offset = _offset(one(entries, OFFSET, required=True))
    for name, token in entries:
        if name in SITE | {"weather file"}:
            field = "site" if name in SITE else "weather_file"
            book.add(cited(token, one(entries, PROJECT)), field, token.value, "declared", "project", book.project, "project")
    return Station(site.value, latitude, longitude, altitude, country.value, offset)


def typed(item):
    return item.data.lstrip().startswith(b"{")


def site(item, scope):
    if typed(item):
        station = domain.decode_value(Station, json.loads(item.data))
        domain.require(domain.canonical_bytes(station) == item.data, "ambiguous station metadata")
        return station
    from .tokens import Evidence

    entries = tuple(labels(item.data.decode("utf-8-sig")))
    validate_scope(entries, scope)
    book = Evidence(item.source(scope), scope)
    station = metadata(book, entries)
    domain.require(not book.diagnostics, "; ".join(book.diagnostics))
    return station


def legend(item, scope):
    text = item.data.decode("utf-8-sig")
    fields = []
    for line in text.splitlines():
        if re.search(r"=\s*interval start\b", line, re.I):
            continue
        if re.fullmatch(r"\s*station ID\s+[\w.-]+[;, .]+UTC offset\s+[+-]?\d+ minutes\.?\s*", line, re.I):
            continue
        if line.strip().casefold() not in {"weather legend", "channel legend", "weather instructions"}:
            fields.append(line)
    entries = tuple(labels("\n".join(fields)))
    validate_scope(entries, scope)
    domain.require(all(name in PROJECT for name, token in entries), "unknown weather legend clause")
    return extract_weather_legend(item.data)


def _clock(entries, binding):
    identity = one(entries, IDENTITY, required=not binding)
    station_id = identity.value if identity else binding.station_id
    year = one(entries, YEAR, required=True)
    domain.require(re.fullmatch(r"[0-9]{4}", year.value) and int(year.value) > 0, "invalid station year")
    cadence = _cadence(one(entries, CADENCE, required=True))
    convention = one(entries, CONVENTION, required=True)
    domain.require(convention.key in {"start", "interval start", "start of interval"}, "unsupported interval convention")
    return station_id, int(year.value), cadence


def _check_location(data, station):
    text = data.decode("utf-8-sig")
    if not text.startswith("#"):
        return
    expected = {"#Site": station.site, "#Country": station.country, "#Latitude": station.latitude,
                "#Longitude": station.longitude, "#Altitude": station.altitude}
    for row in records(text):
        name = row[0].value
        if not name.startswith("#"):
            break
        if name in expected:
            value = row[1].value if isinstance(expected[name], str) else float(row[1].value)
            domain.require(value == expected[name], "weather metadata mismatch at " + row[0].locator)


def observations(item, location, scope, legends):
    station = site(location, scope)
    if typed(location):
        return extract_weather(item.data, utc_offset_minutes=station.offset, cadence_seconds=3600)
    entries = tuple(labels(location.data.decode("utf-8-sig")))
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
