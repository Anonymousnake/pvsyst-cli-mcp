"""Acquire hourly weather and far horizons as validated, reusable offline inputs."""

import csv
from dataclasses import dataclass
from datetime import timedelta
from http.client import HTTPException
from io import StringIO
import json
import math
import os
from pathlib import Path
import stat
from tempfile import NamedTemporaryFile
from urllib import parse, request
from urllib.error import HTTPError

from .. import domain
from ..domain import require
from ..domain.values import finite_number
from . import weather
from .bundle import Station, json_object
from .design import _object


PVGIS_TMY_URL = "https://re.jrc.ec.europa.eu/api/v5_3/tmy"
PVGIS_HORIZON_URL = "https://re.jrc.ec.europa.eu/api/v5_3/printhorizon"
NASA_POWER_URL = "https://power.larc.nasa.gov/api/temporal/hourly/point"
OPEN_METEO_ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
WEATHER_PROVIDERS = ("pvgis_tmy", "nasa_power", "open_meteo")
_HOSTS = {"re.jrc.ec.europa.eu", "power.larc.nasa.gov", "archive-api.open-meteo.com"}
_MAX_BYTES = 16 * 1024 * 1024
_HOUR = timedelta(hours=1)
_DHI_WARNING = "Clamped DHI to GHI for minor rounding or twilight excess."
_POWER = ("ALLSKY_SFC_SW_DWN", "ALLSKY_SFC_SW_DIFF", "T2M", "WS10M")
_ERA5 = ("shortwave_radiation", "diffuse_radiation", "temperature_2m", "wind_speed_10m")
_LABELS = {"pvgis_tmy": "PVGIS 5.3 TMY", "nasa_power": "NASA POWER", "open_meteo": "Open-Meteo ERA5"}


@dataclass(frozen=True, slots=True)
class OnlineWeatherResult:
    provider: str
    filename: str
    csv_bytes: bytes
    cache_hit: bool
    use_horizon: int | None
    source_label: str
    warnings: tuple[str, ...]
    horizon_profile: domain.HorizonProfile | None = None


@dataclass(frozen=True, slots=True)
class OnlineHorizonResult:
    profile: domain.HorizonProfile
    cache_hit: bool
    source_label: str
    warnings: tuple[str, ...]


def _is_allowed(url):
    parts = parse.urlsplit(url)
    return parts.scheme == "https" and parts.netloc in _HOSTS


def _allowed(url):
    require(_is_allowed(url), "expected an allowed HTTPS weather host")


class UpstreamWeatherError(ConnectionError, ValueError):
    """A temporary failure of the weather service or its connection."""


class _WeatherRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _is_allowed(newurl):
            host = parse.urlsplit(newurl).netloc or "(unknown)"
            raise UpstreamWeatherError(
                f"weather provider redirected to external host {host} (HTTP {code}; upstream service may be under maintenance)"
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _http_get_json(url, params, *, timeout=30.0, max_bytes=_MAX_BYTES, opener=None):
    _allowed(url)
    require(finite_number(timeout) > 0 and type(max_bytes) is int and max_bytes > 0, "invalid request limits")
    req = request.Request(url + "?" + parse.urlencode(params), headers={"User-Agent": "pvsyst-cli-mcp"})
    # Check the host before following each redirect without changing global urllib settings.
    try:
        get = opener if opener is not None else request.build_opener(_WeatherRedirect).open
        with get(req, timeout=timeout) as response:
            body = response.read(max_bytes + 1)
    except HTTPError as error:
        error.close()
        retryable = error.code in (408, 429) or error.code >= 500
        failure = UpstreamWeatherError if retryable else ValueError
        raise failure(f"weather provider returned HTTP {error.code}") from None
    except UpstreamWeatherError:
        raise
    except (OSError, HTTPException, OverflowError):
        raise UpstreamWeatherError("weather provider request failed or timed out") from None
    require(len(body) <= max_bytes, "weather response exceeds byte limit")
    try:
        return json_object(body)
    except (ValueError, RecursionError):
        raise ValueError("invalid weather provider JSON") from None


def _field(obj, key, kind):
    require(isinstance(obj, dict) and isinstance(obj.get(key), kind), f"missing or invalid provider field {key}")
    return obj[key]


def _coordinates(latitude, longitude):
    require(-90 <= finite_number(latitude) <= 90 and -180 <= finite_number(longitude) <= 180,
            "invalid weather coordinates")


def _start(latitude, longitude, year, offset):
    _coordinates(latitude, longitude)
    require(type(offset) is int and -720 <= offset <= 840, "invalid UTC offset")
    start = weather.hourly_year(year)
    require(1000 <= year <= 9998, "expected a four-digit year with adjacent years")
    return start


def _solar_elevation_deg(latitude, longitude, stamp):
    day = stamp.timetuple().tm_yday
    hour = stamp.hour + stamp.minute / 60.0
    gamma = 2.0 * math.pi / 365.0 * (day - 1 + (hour - 12.0) / 24.0)
    eqtime = 229.18 * (0.000075 + 0.001868 * math.cos(gamma) - 0.032077 * math.sin(gamma)
                       - 0.014615 * math.cos(2 * gamma) - 0.040849 * math.sin(2 * gamma))
    decl = (0.006918 - 0.399912 * math.cos(gamma) + 0.070257 * math.sin(gamma)
            - 0.006758 * math.cos(2 * gamma) + 0.000907 * math.sin(2 * gamma)
            - 0.002697 * math.cos(3 * gamma) + 0.00148 * math.sin(3 * gamma))
    tst = (hour * 60.0 + eqtime + 4.0 * longitude) % 1440.0
    angle = math.radians(tst / 4.0 - 180.0)
    lat = math.radians(latitude)
    sine = math.sin(lat) * math.sin(decl) + math.cos(lat) * math.cos(decl) * math.cos(angle)
    return math.degrees(math.asin(max(-1.0, min(1.0, sine))))


def _is_dark_hour(latitude, longitude, utc_start):
    return all(_solar_elevation_deg(latitude, longitude, utc_start + timedelta(minutes=step)) <= 0.0
               for step in (0, 30, 60))


def _interpolate_fractional_hours(samples, start, minutes, latitude, longitude):
    weight = minutes / 60
    count = len(samples) - 1
    ghi_out = [0.0] * count
    dhi_out = [0.0] * count
    dark = ([_is_dark_hour(latitude, longitude, start + i * _HOUR + timedelta(minutes=minutes)) for i in range(count)]
            if latitude is not None and longitude is not None else [False] * count)
    for k, (ghi, dhi, _, _) in enumerate(samples):
        prev_dark = k > 0 and dark[k - 1] and samples[k - 1][0] == 0
        next_dark = k < count and dark[k] and k + 1 < len(samples) and samples[k + 1][0] == 0
        left_w = 0.0 if prev_dark else (1.0 if next_dark else weight)
        right_w = 0.0 if next_dark else (1.0 if prev_dark else 1.0 - weight)
        if k > 0:
            ghi_out[k - 1] += ghi * left_w
            dhi_out[k - 1] += dhi * left_w
        if k < count:
            ghi_out[k] += ghi * right_w
            dhi_out[k] += dhi * right_w
    result = []
    for i in range(count):
        left, right = samples[i], samples[i + 1]
        ghi = round(ghi_out[i], 4)
        dhi = min(ghi, round(dhi_out[i], 4))
        temp = round(left[2] * (1 - weight) + right[2] * weight, 4)
        wind = round(left[3] * (1 - weight) + right[3] * weight, 2)
        result.append((ghi, dhi, temp, wind))
    return result


def _local_hours(start, offset, lookup, *, latitude=None, longitude=None):
    """Weight adjacent UTC hours by their overlap with each fixed local hour."""
    shift, minutes = divmod(-offset, 60)
    start += shift * _HOUR
    samples = []
    adjusted = False
    for index in range(8760 + bool(minutes)):
        stamp = start + index * _HOUR
        try:
            ghi, dhi, temp, wind = map(finite_number, lookup(stamp))
        except (KeyError, ValueError):
            raise ValueError(f"missing or invalid hourly weather at {stamp} UTC") from None
        require(-999 not in (ghi, dhi, temp, wind), f"missing -999 observation at {stamp} UTC")
        require(min(ghi, dhi, wind) >= 0 and temp > -273.15, f"invalid hourly weather at {stamp} UTC")
        adjusted |= dhi > ghi
        samples.append((ghi, weather.clamp_dhi(ghi, dhi), temp, wind))
    if minutes:
        samples = _interpolate_fractional_hours(samples, start, minutes, latitude, longitude)
    warnings = (_DHI_WARNING,) if adjusted else ()
    return samples, warnings


def fetch_pvgis_tmy(*, latitude, longitude, utc_offset_minutes, year=2021, disable_pvgis_horizon=False,
                    timeout=30.0, opener=None):
    start = _start(latitude, longitude, year, utc_offset_minutes)
    params = dict(lat=latitude, lon=longitude, outputformat="json", usehorizon=int(not disable_pvgis_horizon))
    data = _http_get_json(PVGIS_TMY_URL, params, timeout=timeout, opener=opener)
    rows = _field(data.get("outputs"), "tmy_hourly", list)
    require(len(rows) == 8760, "expected 8760 PVGIS TMY hours")
    for index, row in enumerate(rows):
        key = _field(row, "time(UTC)", str)
        expected = (start + index * _HOUR).strftime("%m%d:%H00")
        require(len(key) == 13 and key[:4].isdigit() and key[4:] == expected, "invalid PVGIS TMY hour sequence")

    def lookup(stamp):
        row = rows[((stamp - start) // _HOUR) % 8760]
        return row["G(h)"], row["Gd(h)"], row["T2m"], row["WS10m"]

    return _local_hours(start, utc_offset_minutes, lookup, latitude=latitude, longitude=longitude)


def fetch_nasa_power(*, latitude, longitude, utc_offset_minutes, year=2023, timeout=30.0, opener=None):
    start = _start(latitude, longitude, year, utc_offset_minutes)
    params = {"latitude": latitude, "longitude": longitude, "parameters": ",".join(_POWER),
              "start": f"{year - 1}1231", "end": f"{year + 1}0101", "time-standard": "UTC",
              "community": "RE", "format": "JSON"}
    data = _http_get_json(NASA_POWER_URL, params, timeout=timeout, opener=opener)
    values = _field(data.get("properties"), "parameter", dict)
    channels = [_field(values, name, dict) for name in _POWER]

    def lookup(stamp):
        key = stamp.strftime("%Y%m%d%H")
        return (channel[key] for channel in channels)

    return _local_hours(start, utc_offset_minutes, lookup, latitude=latitude, longitude=longitude)


def fetch_open_meteo(*, latitude, longitude, utc_offset_minutes, year=2023, timeout=30.0, opener=None):
    start = _start(latitude, longitude, year, utc_offset_minutes)
    params = dict(latitude=latitude, longitude=longitude, start_date=f"{year - 1}-12-31", end_date=f"{year + 1}-01-01",
                  hourly=",".join(_ERA5), models="era5", timezone="GMT", timeformat="iso8601",
                  temperature_unit="celsius", wind_speed_unit="ms")
    data = _http_get_json(OPEN_METEO_ARCHIVE_URL, params, timeout=timeout, opener=opener)
    require(data.get("timezone", "GMT") in ("GMT", "UTC") and data.get("utc_offset_seconds", 0) == 0
            and ("timezone" in data or "utc_offset_seconds" in data), "Open-Meteo must return GMT")
    hourly = _field(data, "hourly", dict)
    times = _field(hourly, "time", list)
    columns = [_field(hourly, name, list) for name in _ERA5]
    require(all(isinstance(key, str) for key in times) and len(set(times)) == len(times),
            "invalid or duplicate Open-Meteo timestamps")
    rows = dict(zip(times, zip(*columns, strict=True), strict=True))

    def lookup(stamp):
        # Open-Meteo ERA5 irradiance is preceding-hour [T-1h, T]; T2m & wind are instantaneous at T.
        left = rows[stamp.isoformat(timespec="minutes")]
        right = rows[(stamp + _HOUR).isoformat(timespec="minutes")]
        return right[0], right[1], round((left[2] + right[2]) / 2, 4), round((left[3] + right[3]) / 2, 2)

    return _local_hours(start, utc_offset_minutes, lookup, latitude=latitude, longitude=longitude)


def format_weather_csv(rows, *, site_name, latitude, longitude, elevation_m, utc_offset_minutes, year,
                       data_source) -> bytes:
    """Write ordered local (GHI, DHI, temperature, wind) samples with an explicit hourly calendar."""
    site = domain.SiteSpec(site_name, latitude, longitude, elevation_m, utc_offset_minutes)
    start = _start(latitude, longitude, year, utc_offset_minutes)
    stream = StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerows([("#Weather data hourly data",), ("#Site", site_name), ("#Data Source", data_source),
                      ("#Latitude", site.latitude), ("#Longitude", site.longitude), ("#Altitude", site.elevation_m),
                      ("#Time step", 60), ("#Year", year), ("#Time Zone", utc_offset_minutes / 60),
                      ("Year", "Month", "Day", "Hour", "GHI [W/m2]", "DHI [W/m2]", "T_Amb [degC]", "WindVel [m/s]")])
    for i, row in zip(range(8760), rows, strict=True):
        local = start + i * _HOUR
        writer.writerow((year, local.month, local.day, local.hour, *row))
    data = stream.getvalue().encode("utf-8")
    require(_validate_csv(data, site, year) == data_source, "invalid weather data source")
    return data


def _is_link(entry: Path) -> bool:
    try:
        info = entry.lstat()
    except OSError:
        return False
    return stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) in (
        stat.IO_REPARSE_TAG_SYMLINK, stat.IO_REPARSE_TAG_MOUNT_POINT,
    )


def _cache_path(cache_dir, filename):
    if cache_dir is None:
        return None
    path = Path(cache_dir) / filename
    for entry in (path, *path.parents):
        require(not _is_link(entry), "weather cache cannot follow links")
    return path


def _cached(path):
    if path is None or not path.is_file():
        return None
    try:
        with path.open("rb") as stream:
            data = stream.read(_MAX_BYTES + 1)
        return data if len(data) <= _MAX_BYTES else None
    except OSError:
        raise ValueError("cannot read weather cache") from None


def _publish(path, data):
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = NamedTemporaryFile(dir=path.parent, delete=False)
        try:
            with temp:
                temp.write(data)
            os.replace(temp.name, path)
        finally:
            Path(temp.name).unlink(missing_ok=True)
    except OSError:
        raise ValueError("cannot write weather cache") from None


def _horizon_points(rows, latitude):
    heights = {}
    for row in rows:
        require(isinstance(row, dict), "invalid PVGIS horizon row")
        az = finite_number(row.get("A", row.get("A_hor")))
        height = finite_number(row.get("H_hor"))
        require(-90 <= height <= 90, "invalid PVGIS horizon height")
        raw = az if latitude >= 0 else 180 - az
        angle = round((raw + 180) % 360 - 180, 1)
        if angle == 180:
            angle = -180.0
        heights[angle] = max(heights.get(angle, 0.0), round(height, 1))
    if -180 in heights:
        heights[180.0] = heights[-180]
    points = sorted(heights.items())
    require(len(points) >= 4, "expected at least four PVGIS horizon points")
    if len(points) <= 36:
        return tuple(points)
    # Keep both boundaries and the highest obstruction in each interior band.
    n = len(points) - 2
    peaks = [max(points[1 + i * n // 34:1 + (i + 1) * n // 34], key=lambda p: p[1]) for i in range(34)]
    return (points[0], *peaks, points[-1])


def acquire_pvgis_horizon(*, latitude, longitude, name=None, cache_dir=None, timeout=30.0,
                          opener=None) -> OnlineHorizonResult:
    _coordinates(latitude, longitude)
    name = name or f"PVGIS Horizon ({latitude:.4f}, {longitude:.4f})"
    label = "PVGIS 5.3 Horizon"
    path = _cache_path(cache_dir, f"pvgis_horizon_{latitude:.4f}_{longitude:.4f}.json")
    cached = _cached(path)
    if cached:
        try:
            data = json_object(cached)
            if (data.get("latitude"), data.get("longitude")) == (latitude, longitude):
                points = _horizon_points(_field(data, "horizon_profile", list), latitude)
                return OnlineHorizonResult(domain.HorizonProfile(name, points), True, label, ())
        except (ValueError, RecursionError):
            pass
    params = dict(lat=latitude, lon=longitude, outputformat="json")
    data = _http_get_json(PVGIS_HORIZON_URL, params, timeout=timeout, opener=opener)
    rows = _field(data.get("outputs"), "horizon_profile", list)
    profile = domain.HorizonProfile(name, _horizon_points(rows, latitude))
    record = dict(latitude=latitude, longitude=longitude, horizon_profile=rows)
    _publish(path, json.dumps(record, separators=(",", ":"), allow_nan=False).encode())
    return OnlineHorizonResult(profile, False, label, ())


def _online_site(site):
    if isinstance(site, Station):
        site = domain.SiteSpec(site.site, site.latitude, site.longitude, site.elevation_m, site.offset,
                               cadence_seconds=site.cadence_seconds)
    if isinstance(site, dict):
        try:
            site = domain.SiteSpec(**site)
        except TypeError:
            raise ValueError("expected site name, coordinates, elevation and UTC offset") from None
    require(isinstance(site, domain.SiteSpec) and site.cadence_seconds == 3600, "expected an hourly site")
    return site


def _validate_csv(data, site, year):
    offset = site.utc_offset_minutes
    tags = weather.station_metadata(data, offset, 3600, year)
    expected = {"#Site": site.name.strip(), "#Time step": "60", "#Year": str(year)}
    require(all(tags.get(k, (None,))[0] == v for k, v in expected.items()), "weather cache station mismatch")
    numeric = {"#Latitude": site.latitude, "#Longitude": site.longitude,
               "#Altitude": site.elevation_m, "#Time Zone": offset / 60}
    for key, value in numeric.items():
        require(key in tags and math.isclose(float(tags[key][0]), value, rel_tol=0, abs_tol=1e-9),
                f"weather cache station mismatch ({key})")
    require("#Data Source" in tags, "missing weather data source")
    series = weather.extract_weather(data, utc_offset_minutes=offset, cadence_seconds=3600)
    require(len(series.timestamps_utc) == 8760 and series.dhi_w_m2 is not None and series.wind_m_s is not None,
            "incomplete online weather year")
    return tags["#Data Source"][0]


def _weather_bytes(path, site, provider, year, use_horizon, label, timeout, opener):
    adjusted = label + " (DHI clamped)"
    data = _cached(path)
    if data:
        try:
            source = _validate_csv(data, site, year)
            if source in (label, adjusted):
                return data, True, source, (_DHI_WARNING,) if source == adjusted else ()
        except ValueError:
            pass
    settings = dict(latitude=site.latitude, longitude=site.longitude, utc_offset_minutes=site.utc_offset_minutes,
                    year=year)
    options = dict(settings, timeout=timeout, opener=opener)
    if provider == "pvgis_tmy":
        rows, warnings = fetch_pvgis_tmy(**options, disable_pvgis_horizon=use_horizon == 0)
    elif provider == "nasa_power":
        rows, warnings = fetch_nasa_power(**options)
    else:
        rows, warnings = fetch_open_meteo(**options)
    source = adjusted if warnings else label
    data = format_weather_csv(rows, **settings, site_name=site.name, elevation_m=site.elevation_m, data_source=source)
    _publish(path, data)
    return data, False, source, warnings


def acquire_online_weather(spec, *, site, external_horizon_active, cache_dir=None, timeout=30.0,
                           opener=None) -> OnlineWeatherResult:
    """Resolve one provider and keep external terrain out of PVGIS irradiance."""
    spec = _object(spec, "weather", {"provider", "year", "horizon"})
    require(spec.get("provider") in WEATHER_PROVIDERS, "unknown weather provider")
    require(spec.get("horizon") in (None, "pvgis"), "unknown weather horizon")
    site = _online_site(site)
    provider = spec["provider"]
    pvgis = provider == "pvgis_tmy"
    year = spec.get("year")
    if year is None:
        year = 2021 if pvgis else 2023
    _start(site.latitude, site.longitude, year, site.utc_offset_minutes)
    terrain = spec.get("horizon") == "pvgis"
    use_horizon = int(not (external_horizon_active or terrain)) if pvgis else None
    label = _LABELS[provider] + (f" (usehorizon={use_horizon})" if pvgis else "")
    suffix = f"_hz{use_horizon}" if pvgis else ""
    filename = (f"{provider}_{site.latitude:.4f}_{site.longitude:.4f}"
                f"_tz{site.utc_offset_minutes}_y{year}{suffix}.csv")
    path = _cache_path(cache_dir, filename)
    data, hit, source, warnings = _weather_bytes(path, site, provider, year, use_horizon, label, timeout, opener)
    profile = None
    if terrain:
        horizon = acquire_pvgis_horizon(latitude=site.latitude, longitude=site.longitude, cache_dir=cache_dir,
                                        timeout=timeout, opener=opener)
        profile = horizon.profile
        warnings += horizon.warnings
    return OnlineWeatherResult(provider, filename, data, hit, use_horizon, source, warnings, profile)
