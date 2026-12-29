"""Synthetic local-standard-time weather; no downloads or clock inputs."""

from datetime import datetime, timedelta, timezone

from pvsyst_auto.domain import WeatherSeries


def annual(year: int, offset: int, step: int, *, wind: bool = False) -> WeatherSeries:
    first = int(datetime(year, 1, 1, tzinfo=timezone.utc).timestamp()) - offset * 60
    end = int(datetime(year + 1, 1, 1, tzinfo=timezone.utc).timestamp()) - offset * 60
    starts = tuple(range(first, end, step))
    count = len(starts)
    speeds = (0.0, 1.25) * (count // 2) if wind else None
    return WeatherSeries("a" * 64, starts, step, (250,) * count, (-2,) * count, (100,) * count, speeds)


def weather_csv(*, hours: int = 24, wind: bool = False, fault: str | None = None) -> str:
    """Return a semicolon CSV with a units row, optionally corrupting its second sample."""
    if hours < 2 or hours > 8760:
        raise ValueError("Expected 2 to 8760 hourly samples")
    if fault not in (None, "gap", "duplicate", "nonfinite", "wind_unit"):
        raise ValueError(f"Unknown weather fault: {fault}")
    if fault == "wind_unit" and not wind:
        raise ValueError("A wind unit fault requires mapped wind")
    start = datetime(2025, 1, 1)
    header = "timestamp;GlobHor;T_Amb"
    units = "ISO8601;W/m2;degC"
    if wind:
        header += ";WindVel"
        units += ";km/h" if fault == "wind_unit" else ";m/s"
    lines = [header, units]
    for index in range(hours):
        hour = index
        if fault == "gap" and index >= 1:
            hour += 1
        if fault == "duplicate" and index == 1:
            hour = 0
        stamp = start + timedelta(hours=hour)
        irradiance = max(0, 720 - 120 * abs(stamp.hour - 12))
        temperature = "NaN" if fault == "nonfinite" and index == 1 else "20.0"
        row = f"{stamp.isoformat()};{irradiance};{temperature}"
        if wind:
            row += ";2.5"
        lines.append(row)
    return "\n".join(lines) + "\n"
