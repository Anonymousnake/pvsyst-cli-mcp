"""Validate explicit hourly station inputs for single and shared design preparation."""
from pydantic import BaseModel, ValidationError

from pvsyst_auto.contracts.weather import WeatherSourceFormat
from pvsyst_auto.validation import is_finite_number, is_printable_text


TIME_BASIS = "local_standard_interval_start"


def _station_fields(model: BaseModel) -> dict:
    """Retain edits omitted by model_dump and reject fields lost to blank-string pruning."""
    fields = {}
    for name, value in model:
        if isinstance(value, str) and not value.strip():
            raise ValueError("weather.source_format cannot preserve whitespace-only fields or tab delimiters")
        fields[name] = _station_fields(value) if isinstance(value, BaseModel) else value
    return fields


def station_format(weather: dict) -> WeatherSourceFormat | None:
    value = weather.get("source_format")
    if value is None:
        return None
    if weather.get("mode") != "csv":
        raise ValueError("weather.source_format applies only to CSV weather")
    try:
        if not isinstance(value, WeatherSourceFormat):
            value = WeatherSourceFormat.model_validate(value)
        mapping = WeatherSourceFormat.model_validate(_station_fields(value))
    except ValidationError as exc:
        error = exc.errors(include_input=False, include_url=False)[0]
        location = error["loc"][:-1] if error["type"] == "extra_forbidden" else error["loc"]
        field = ".".join(map(str, location))
        raise ValueError(f"weather.source_format{'.' + field if field else ''}: {error['msg']}") from exc
    if weather.get("time_basis") != TIME_BASIS:
        raise ValueError("Station CSV weather requires explicit weather.time_basis=" + TIME_BASIS)
    if mapping.interval_label != "start" or mapping.source_utc_offset_minutes != mapping.site.utc_offset_minutes:
        raise ValueError("Station interval labels and UTC offset must agree with " + TIME_BASIS)
    site = mapping.site
    if not all(is_printable_text(text) for text in (site.name, site.country, site.data_source)):
        raise ValueError("Station name, country and data source must be nonblank printable text")
    for field, coordinate in (("latitude", site.latitude), ("longitude", site.longitude), ("altitude", site.altitude_m)):
        declared = weather.get(field)
        if declared is not None and (not is_finite_number(declared) or declared != coordinate):
            raise ValueError(f"weather.{field} conflicts with weather.source_format.site")
    return mapping
