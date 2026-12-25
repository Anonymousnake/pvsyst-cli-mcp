"""Bind the hourly comparison to the original station observations and conversion artifacts."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from pvsyst_auto.contracts.weather import WeatherSourceFormat
from pvsyst_auto.weather._source_format import translate_source
from pvsyst_auto.weather.preparation import inspect_weather_csv, load_weather_manifest


def _replay_station(assets, data, year):
    station = data["station_source"]
    if station.get("wind_column") != data.get("wind_column"):
        raise ValueError("Station wind mapping differs from the prepared mapping")
    spec = WeatherSourceFormat.model_validate(station["format"])
    supplement = assets.get("weather_station_feb29")
    canonical, quality, evidence = translate_source(
        Path(assets["weather_station_original"]["path"]), Path(supplement["path"]) if supplement else None,
        spec, year, 60, wind_column=station["wind_column"],
    )
    for name, payload in (("source", canonical), ("station_quality", quality)):
        if hashlib.sha256(payload).hexdigest() != assets["weather_" + name]["sha256"]:
            raise ValueError("Station replay differs from prepared " + name)
    if any("excluded" in state for state in evidence["quality_counts"]):
        raise ValueError("Station quality flags exclude required hourly observations")


def wind_weather(weather_path, year):
    """A canonical CSV supports diagnostics; a bound preparation manifest supports proof."""
    path = Path(weather_path)
    if type(year) is not int or not 1969 <= year <= 2068:
        raise ValueError("Wind verification requires a fixed year in 1969..2068")
    if path.suffix.lower() == ".json":
        if path.parent.name.casefold() != "results" or path.stat().st_size > 256 * 1024:
            raise ValueError("Expected a bounded Results weather preparation manifest")
        data = json.loads(path.read_text(encoding="utf-8"))
        files = data["created_files"]
        assets, report, _ = load_weather_manifest(path.parent.parent, path.name, year,
                                                  files["sit"]["name"], files["met"]["name"])
        if "station_source" in data:
            _replay_station(assets, data, year)
        source = Path(assets["weather_source"]["path"])
    elif path.suffix.lower() == ".csv":
        source, assets = path, {}
        report = inspect_weather_csv(path, year, step_minutes=60)
    else:
        raise ValueError("Use the weather preparation manifest or a canonical hourly weather CSV")
    if report["valid"] is not True or report["step_minutes"] != 60 or not report["raw_hourly_coverage_complete"]:
        raise ValueError("Weather must cover one complete fixed hourly year: " + "; ".join(report["issues"][:2]))
    if report["units"].get("WindVel") != "m/s" or not {"GHI", "DHI", "Tamb"} <= report["units"].keys():
        raise ValueError("Require WindVel in m/s alongside GHI, DHI and Tamb")
    return source, report, assets
