"""Weather validation and request construction for the single-design workflow."""
import re

from pvsyst_auto.validation import (is_finite_number as _is_number,
    is_printable_text as _is_text, is_strict_int as _is_int)
from pvsyst_auto.weather.shared import REMOTE_WEATHER_MODES, monthly_target_kwargs
from pvsyst_auto.weather._station_request import TIME_BASIS, station_format

TEMPERATURE_METHOD = "endpoint_mean"   # the only method verified inside pvsyst_weather_acquisition
LOCATION_FIELDS = ("latitude", "longitude", "site_label", "altitude", "timezone_name")
ISO_COUNTRY = re.compile(r"[A-Z]{2}")
WEATHER_KEYS = frozenset(("mode", "sit_name", "met_name", "csv_name", "country_code", "time_basis", "location_id",
    "latitude", "longitude", "site_label", "altitude", "timezone_name", "temperature_method", "weather_manifest_name",
    "strict_dhi", "fetch_horizon", "monthly_ghi_target", "source_format", "wind_column"))
WEATHER_MODES = ("existing", "synthetic_from_site", "csv", *REMOTE_WEATHER_MODES)
_PROVIDER_FOR_MODE = {"open_meteo": "open_meteo_era5", "pvgis_tmy": "pvgis_tmy", "nasa_power": "nasa_power"}


def _check_weather(weather, spec_issues):
    def _bad(field, message):
        spec_issues.append({"field": field, "message": str(message)})

    if not isinstance(weather, dict):
        _bad("weather", "Provide the weather request object")
        return
    for key in sorted(set(weather) - WEATHER_KEYS): _bad(f"weather.{key}", "Unknown weather input")
    mode = weather.get("mode")
    if mode not in WEATHER_MODES:
        _bad("weather.mode", "Choose existing, synthetic_from_site, csv, open_meteo, pvgis_tmy or nasa_power")
        return
    try:
        station_format(weather)
    except ValueError as exc:
        _bad("weather.source_format", exc)
    if weather.get('wind_column') is not None:
        from pvsyst_auto.weather._native_validation import validate_wind_column
        try:
            validate_wind_column(weather['wind_column'], 60)
            if mode != 'csv':
                raise ValueError('A documented wind column requires a local hourly CSV.')
        except ValueError as exc:
            _bad('weather.wind_column', exc)
    try:
        monthly_target_kwargs(weather)
    except ValueError as exc:
        _bad("weather.monthly_ghi_target", exc)
    if "strict_dhi" in weather and type(weather["strict_dhi"]) is not bool:
        _bad("weather.strict_dhi", "Use a strict boolean for strict_dhi")
    if "fetch_horizon" in weather and type(weather["fetch_horizon"]) is not bool:
        _bad("weather.fetch_horizon", "Use a strict boolean for fetch_horizon")
    country_code = weather.get("country_code")
    if country_code is not None and (not _is_text(country_code) or not ISO_COUNTRY.fullmatch(country_code)):
        _bad("weather.country_code", "Use an explicit uppercase ISO alpha-2 country code")
    if weather.get("time_basis") is not None and weather.get("time_basis") != TIME_BASIS:
        _bad("weather.time_basis", "Declare " + TIME_BASIS)
    for key in ("sit_name", "met_name", "csv_name"):
        if (value := weather.get(key)) is not None and not _is_text(value):
            _bad(f"weather.{key}", "Use one filename without directories")
    if mode == "existing":
        for key in ("sit_name", "met_name"):
            if not _is_text(weather.get(key)):
                _bad(f"weather.{key}", "Existing weather requires an explicit workspace SIT and MET filename")
        return
    if mode == "synthetic_from_site":
        if not _is_text(weather.get("sit_name")):
            _bad("weather.sit_name", "synthetic_from_site requires an explicit workspace SIT filename")
        if weather.get("met_name") is not None:
            _bad("weather.met_name", "synthetic_from_site generates hourly meteo from sit_name; omit met_name or use mode='existing'")
        return
    if mode == "csv":
        if not _is_text(weather.get("csv_name")):
            _bad("weather.csv_name", "Provide the staged workspace weather CSV filename")
        if not _is_text(weather.get("country_code")):
            _bad("weather.country_code", "A staged CSV requires the explicit uppercase ISO alpha-2 code")
        if weather.get("time_basis") != TIME_BASIS: _bad("weather.time_basis", "A staged CSV requires " + TIME_BASIS)
    if mode in REMOTE_WEATHER_MODES:
        location_id = weather.get("location_id")
        if location_id is not None and any(weather.get(name) is not None for name in ("latitude", "longitude")):
            _bad("weather.location_id", "Pass either location_id or explicit coordinates, not both")
        if location_id is None:
            missing = [name for name in LOCATION_FIELDS if weather.get(name) is None]
            if missing:
                _bad("weather.location_id", "Provide location_id from search_locations, or the complete explicit place; missing: " + ", ".join(missing))
        elif not _is_int(location_id) or location_id <= 0:
            _bad("weather.location_id", "Use a positive integer location_id from search_locations")
        for name in ("latitude", "longitude", "altitude"):
            if (value := weather.get(name)) is not None and not _is_number(value):
                _bad(f"weather.{name}", "Use a finite strict number")
        if _is_number(weather.get("latitude")) and not -90 <= weather["latitude"] <= 90:
            _bad("weather.latitude", "Latitude must lie in -90..90")
        if _is_number(weather.get("longitude")) and not -180 <= weather["longitude"] <= 180:
            _bad("weather.longitude", "Longitude must lie in -180..180")
        if (method := weather.get("temperature_method")) is not None and method != TEMPERATURE_METHOD:
            _bad("weather.temperature_method", "Only " + TEMPERATURE_METHOD + " is verified")


def _acquired_place(acquire):
    for key in ("location", "site"):
        if isinstance(value := acquire.get(key), dict): return value
    return {}


def request_weather(download, workspace, weather, *, csv_name, year, country_code, dry_run):
    kwargs = dict(csv_name=csv_name, year=year, location_id=weather.get("location_id"),
                  latitude=weather.get("latitude"), longitude=weather.get("longitude"),
                  site_name=weather.get("site_label") or "", altitude=weather.get("altitude"),
                  country_code=country_code, timezone_name=weather.get("timezone_name") or "",
                  temperature_method=weather.get("temperature_method") or TEMPERATURE_METHOD,
                  strict_dhi=bool(weather.get("strict_dhi", False)), dry_run=dry_run)
    if weather["mode"] != "open_meteo":
        kwargs["provider"] = _PROVIDER_FOR_MODE[weather["mode"]]
    return download(workspace, **kwargs)


def prepare_design_weather(prepare, cli, weather, **kwargs):
    mapping = station_format(weather)
    if weather.get('wind_column') is not None:
        kwargs['wind_column'] = weather['wind_column']
    if mapping is not None:
        kwargs.update(source_format=mapping, step_minutes=60)
    if weather.get("monthly_ghi_target") is not None:
        kwargs["monthly_ghi_target"] = weather["monthly_ghi_target"]  # normalized before dispatch
    return prepare(cli, time_basis=TIME_BASIS, **kwargs)
