"""Fixed-standard-time annual weather and offline inputs for PVsyst conversion.

The source digest identifies the original observations. Only the caller with
the converted MET bytes can bind a physical digest to an OutputContract.
"""

from calendar import isleap, monthrange
import csv
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from io import StringIO
import math

from pvsyst_auto.domain import IntervalReadback, WeatherSeries


_EPOCH = datetime(1970, 1, 1)
_MINUTE = timedelta(minutes=1)
_STEPS = (300, 600, 900, 1800, 3600)


def _coordinate(value, limit, name):
    if type(value) not in (int, float) or not -limit <= value <= limit:
        raise ValueError(f"{name} must be finite and within ±{limit} degrees")


def _annual_axis(series, calendar):
    """The only possible local year start is the Jan 1 within -12..+14 h of UTC."""
    if type(series) is not WeatherSeries or series.cadence_seconds not in _STEPS:
        raise ValueError("expected weather at 5, 10, 15, 30 or 60 minute cadence")
    if calendar not in ("gregorian", "no_leap"):
        raise ValueError("calendar must be gregorian or no_leap")
    try:
        first = _EPOCH + timedelta(seconds=series.timestamps_utc[0])
        start = datetime(first.year + (first.month == 12), 1, 1)
    except (OverflowError, ValueError):
        raise ValueError("weather timestamp outside supported calendar") from None
    shift = start - first
    if shift % _MINUTE or not -720 <= shift // _MINUTE <= 840:
        raise ValueError("weather must start at local January 1 midnight with a fixed UTC offset")
    leap = isleap(start.year)
    if leap and calendar == "no_leap":
        raise ValueError("no_leap requires a non-leap year; February 29 cannot be removed or shifted")
    hours = 8784 if leap else 8760
    if len(series.timestamps_utc) * series.cadence_seconds != hours * 3600:
        raise ValueError(f"missing_coverage: supply exactly {hours} hours at the declared cadence")
    return start, shift // _MINUTE


def _check_measurements(series):
    if min(series.temperature_c) <= -273.15:
        raise ValueError("ambient temperature must exceed absolute zero")
    if series.dhi_w_m2 is not None:
        if any(part > total for part, total in zip(series.dhi_w_m2, series.ghi_w_m2, strict=True)):
            raise ValueError("DHI must not exceed GHI")


def _erbs(ghi, latitude_deg, step_minutes):
    try:
        from .kernel import erbs_decompose_weather_rs
    except ImportError:
        raise ValueError("native_kernel_required: supply measured DHI or the verified Erbs kernel") from None
    diffuse = erbs_decompose_weather_rs(ghi, latitude_deg, step_minutes)[0]
    return tuple(diffuse)


def normalize_weather(series: WeatherSeries, *, latitude_deg: float, calendar: str) -> WeatherSeries:
    """Validate a complete year; decompose only when there is no mapped DHI."""
    _coordinate(latitude_deg, 90, "latitude")
    _annual_axis(series, calendar)
    _check_measurements(series)
    if series.dhi_w_m2 is None:
        diffuse = _erbs(series.ghi_w_m2, latitude_deg, series.cadence_seconds // 60)
        series = replace(series, dhi_w_m2=diffuse)
        _check_measurements(series)
    return series


def _station_start(series, offset):
    start, required = _annual_axis(series, "gregorian")
    if type(offset) is not int or offset != required:
        raise ValueError("fixed UTC offset does not place the first interval at local January 1 midnight")
    _check_measurements(series)
    if series.wind_m_s is not None and series.cadence_seconds != 3600:
        raise ValueError("verified WindVel import requires hourly fixed standard time")
    return start


def _measurements(series):
    fields = [("GHI", "W/m2", series.ghi_w_m2)]
    if series.dhi_w_m2 is not None:
        fields.append(("DHI", "W/m2", series.dhi_w_m2))
    fields.append(("Tamb", "degC", series.temperature_c))
    if series.wind_m_s is not None:
        fields.append(("WindVel", "m/s", series.wind_m_s))
    return tuple(zip(*fields))


def _intervals(series, start, columns):
    step = timedelta(seconds=series.cadence_seconds)
    for index, values in enumerate(zip(*columns, strict=True)):
        yield start + index * step, values


def station_csv(series: WeatherSeries, *, utc_offset_minutes: int) -> bytes:
    """Render the station table and clock tags, without inventing site metadata."""
    start = _station_start(series, utc_offset_minutes)
    minutes = series.cadence_seconds // 60
    names, units, columns = _measurements(series)
    stream = StringIO(newline="")
    writer = csv.writer(stream, delimiter=";", lineterminator="\n")
    writer.writerow(["#Weather data hourly data" if minutes == 60 else "#Weather data sub-hourly data"])
    writer.writerow(["#Time step", "Hour" if minutes == 60 else f"{minutes} min"])
    year = f"{start.year:04d}"
    writer.writerow(["#Year", year])
    writer.writerow(["#Time Zone", utc_offset_minutes / 60])
    writer.writerow(["Year", "Month", "Day", "Hour", "Minute", *names])
    writer.writerow(["", "", "", "", "", *units])
    for stamp, values in _intervals(series, start, columns):
        writer.writerow([year, stamp.month, stamp.day, stamp.hour, stamp.minute, *values])
    return stream.getvalue().encode("utf-8")


@dataclass(frozen=True, slots=True)
class ConversionInputs:
    """Unconverted CSV/MEF inputs, never native dependencies or proof of a run."""

    import_csv: bytes
    monthly_csv: bytes
    mef: bytes


def _import_csv(series, start):
    names, _, columns = _measurements(series)
    stream = StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(["Date", *names])
    for stamp, values in _intervals(series, start, columns):
        writer.writerow([stamp.isoformat(sep=" ", timespec="minutes"), *values])
    return stream.getvalue().encode("utf-8")


def _monthly_csv(series, year):
    """Match create-site's three monthly fields; wind belongs to the interval import."""
    stream = StringIO(newline="")
    writer = csv.writer(stream, delimiter=";", lineterminator="\n")
    writer.writerow(["GlobH", "Temp", "DiffH"])
    writer.writerow(["kWh/m2/mth", "degC", "kWh/m2/mth"])
    first = 0
    factor = series.cadence_seconds / 3_600_000
    for month in range(1, 13):
        count = monthrange(year, month)[1] * (86400 // series.cadence_seconds)
        span = slice(first, first + count)
        try:
            values = [math.fsum(series.ghi_w_m2[span]) * factor,
                      math.fsum(series.temperature_c[span]) / count,
                      math.fsum(series.dhi_w_m2[span]) * factor]
        except OverflowError:
            raise ValueError("monthly weather totals exceed finite numeric range") from None
        writer.writerow(values)
        first += count
    return stream.getvalue().encode("utf-8")


def _mef(minutes, wind):
    variables = [("GlobHor", "Irrad", "W_m2"), ("DiffHor", "Irrad", "W_m2"), ("T_Amb", "Temper", "DegC")]
    if wind:
        variables.append(("WindVel", "WindVel", "m_s"))
    label = "hourly" if minutes == 60 else f"{minutes}-minute sub-hourly"
    lines = [
        "PVObject_=pvMeteoFormat", f"  Comment=Standard {label} import, fixed local standard time",
        "  Version=8.0.0", "  Flags=$0043", "  DateMode=ReadOnFile", "  DateFmtType=YYxMMxDDxhhxmm",
        "  FileType=SingleFile", "  Separ=$002C", "  NLigDeb=1", f"  MeasureStep={minutes}",
        "  TypeInterv=1", "  UsesDST=False", "  DateHEte=01/01/24", "  DateHHiver=01/01/24",
        "  RefTimeS=LegalTime", "  TypeRE=1", "  InclSolMF=0.0", "  AzimSolMF=0.0", "  AlbedoSolMF=0.2",
        "  AlbedoMonMF=" + "0.20," * 12, "  IsAlbedoMon=False", "  TypeJourFich=1", "  TypeMoisFich=1",
        "  NCarFMask=8", "  NoFieldDate=1,0,0,0,0,", f"  VarASCIIList, list of={len(variables)} tVarASCII",
    ]
    for index, (name, kind, unit) in enumerate(variables, 1):
        lines.extend((f"    VarASCII={index}", f"      VarIdent={name}", f"      VarType={kind}",
                      f"      NoField={index + 1}", "      FieldMult=1.00000", f"      UnitId={unit}",
                      "    End of TVarASCII"))
    lines.extend(("  End of List VarASCIIList", "  NChampsAff=6", "  LargChamps=17,19,19,17,17,12,",
                  "End of PVObject pvMeteoFormat", ""))
    return "\n".join(lines).encode("utf-8-sig")


def _conversion_start(series, offset):
    start = _station_start(series, offset)
    if offset % 6 or not -720 <= offset <= 720:
        raise ValueError("SIT TimeZone requires tenths of an hour within the verified ±12 hour range")
    if series.dhi_w_m2 is None:
        raise ValueError("supply measured DHI or normalize_weather before conversion")
    return start


def conversion_inputs(series: WeatherSeries, *, utc_offset_minutes: int) -> ConversionInputs:
    """Prepare the measured columns, monthly site input and matching format offline."""
    start = _conversion_start(series, utc_offset_minutes)
    return ConversionInputs(_import_csv(series, start), _monthly_csv(series, start.year),
                            _mef(series.cadence_seconds // 60, series.wind_m_s is not None))


def build_met_sit(series: WeatherSeries, *, site: str, latitude_deg: float, longitude_deg: float,
                  utc_offset_minutes: int) -> tuple[bytes, bytes]:
    """Preflight the native boundary; no licensed converter exists in this byte-only lane."""
    if type(site) is not str or not site.strip() or not site.isprintable() or len(site.encode()) > 200:
        raise ValueError("supply a printable site name of at most 200 UTF-8 bytes")
    _coordinate(latitude_deg, 90, "latitude")
    _coordinate(longitude_deg, 180, "longitude")
    _conversion_start(series, utc_offset_minutes)
    raise ValueError("licensed_conversion_required: use conversion_inputs with explicit country and altitude, "
                     "then PVsyst create-site and convert-meteo; bind the actual MET bytes, not the import CSV")


def verify_wind(series: WeatherSeries, readback: IntervalReadback) -> None:
    """Check measured wind, in addition to the physical OutputContract's MET binding."""
    if type(series) is not WeatherSeries or type(readback) is not IntervalReadback:
        raise ValueError("mandatory_readback: supply source weather and interval readback")
    if readback.source_sha256 == series.source_sha256:
        raise ValueError("source binding mismatch: bind the converted MET digest, not the raw import digest")
    requested = tuple(name for name in readback.sfi_variables if "windvel" in name.casefold())
    observed = tuple(item for item in readback.series if item.variable == "WindVel")
    if series.wind_m_s is None:
        if requested or observed:
            raise ValueError("WindVel has no source mapping; remove automatic wind")
        return
    if series.cadence_seconds != 3600:
        raise ValueError("verified WindVel import requires hourly fixed standard time")
    if len(series.timestamps_utc) >= 8760:
        _annual_axis(series, readback.calendar)
    if requested != ("viWindVel",) or len(observed) != 1:
        raise ValueError("required_channel_missing: require exactly one viWindVel and WindVel channel")
    _compare_wind(series, observed[0])


def _compare_wind(series, wind):
    if wind.unit != "m/s":
        raise ValueError("incompatible_units: WindVel requires m/s")
    if wind.timestamps_utc != series.timestamps_utc:
        raise ValueError("unaligned timestamps: WindVel must cover the source intervals exactly")
    if not all(math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-9) for a, b in zip(wind.samples, series.wind_m_s, strict=True)):
        raise ValueError("inconsistent_results: WindVel differs from the mapped source in m/s")
