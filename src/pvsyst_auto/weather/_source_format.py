"""Map a declared weather dictionary onto the existing PVsyst CSV preparation profile."""
from __future__ import annotations

import csv
from datetime import datetime, timedelta
import hashlib
import io
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr, model_validator


Number = StrictFloat | StrictInt
Offset = Annotated[StrictInt, Field(ge=-720, le=720)]
Column = Annotated[StrictStr, Field(min_length=1, max_length=200)]
QUALITY_LEDGER_COLUMNS = ("local_interval_start", "source_file", "source_line", "source_label",
                          "quality_state", "source_quality", "source_reason")


class _Spec(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class CalendarColumns(_Spec):
    year: Column | None = None
    month: Column
    day: Column
    hour: Column
    minute: Column | None = None


class IrradianceColumn(_Spec):
    column: Column
    unit: Literal["W/m2", "MJ/m2"]


class TemperatureColumn(_Spec):
    column: Column
    unit: Literal["deg.C", "degC"]


class WeatherColumns(_Spec):
    ghi: IrradianceColumn
    dhi: IrradianceColumn
    temperature: TemperatureColumn
    dni: IrradianceColumn | None = None
    poa: IrradianceColumn | None = None


class QualityColumns(_Spec):
    column: Column
    valid_values: Annotated[list[StrictStr], Field(min_length=1, max_length=32)]
    reason_column: Column | None = None


class WeatherSite(_Spec):
    name: Column
    country: Column
    data_source: Column
    latitude: Annotated[Number, Field(ge=-90, le=90)]
    longitude: Annotated[Number, Field(ge=-180, le=180)]
    altitude_m: Number
    utc_offset_minutes: Offset


class WeatherSourceFormat(_Spec):
    """Explicit dictionary for a UTF-8 station CSV with a header and one record per interval."""

    site: WeatherSite
    columns: WeatherColumns
    source_utc_offset_minutes: Offset
    interval_label: Literal["start", "end"]
    dst: StrictBool = False
    delimiter: Literal[",", ";", "\t"] = ","
    timestamp_column: Column | None = None
    timestamp_format: Column | None = None
    calendar: CalendarColumns | None = None
    quality: QualityColumns | None = None
    feb29_csv_name: Column | None = None

    @model_validator(mode="after")
    def validate_mapping(self):
        if self.dst:
            raise ValueError("Apply a fixed standard UTC offset to the source; DST is unsupported")
        if (self.timestamp_column is None) == (self.calendar is None):
            raise ValueError("Supply exactly one of timestamp_column or calendar")
        if self.timestamp_format is not None and self.timestamp_column is None:
            raise ValueError("timestamp_format requires timestamp_column")
        if self.quality and len(set(self.quality.valid_values)) != len(self.quality.valid_values):
            raise ValueError("quality.valid_values must be distinct")
        names = [field.column for field in self.measures.values()]
        names.extend((self.timestamp_column,) if self.calendar is None else self.calendar.model_dump(exclude_none=True).values())
        if self.quality:
            names.extend(name for name in (self.quality.column, self.quality.reason_column) if name is not None)
        if len(names) != len(set(names)):
            raise ValueError("Each weather role, date field and quality field must use a distinct column")
        return self

    @property
    def measures(self):
        return {role: field for role, field in (("GHI", self.columns.ghi), ("DHI", self.columns.dhi),
                ("Tamb", self.columns.temperature), ("DNI", self.columns.dni), ("POA", self.columns.poa)) if field is not None}


def _encode(rows, delimiter):
    stream = io.StringIO(newline="")
    csv.writer(stream, delimiter=delimiter, lineterminator="\n").writerows(rows)
    return stream.getvalue().encode("utf-8")


def _label(row, spec, year):
    if spec.timestamp_column is not None:
        raw = row[spec.timestamp_column]
        stamp = datetime.strptime(raw, spec.timestamp_format) if spec.timestamp_format else datetime.fromisoformat(raw)
        raw_label = raw
    else:
        fields = spec.calendar
        keys = fields.model_dump(exclude_none=True)
        raw_label = " ".join(row[column] for column in keys.values())
        date = datetime(int(row[fields.year]) if fields.year else year, int(row[fields.month]), int(row[fields.day]))
        hour, minute = int(row[fields.hour]), int(row[fields.minute]) if fields.minute else 0
        if not 0 <= minute <= 59 or not 0 <= hour <= 24 or (hour == 24 and (minute or spec.interval_label != "end")):
            raise ValueError("Hour 24 is allowed only at 24:00 for interval-end calendar labels")
        stamp = date + timedelta(hours=hour, minutes=minute)
    offset = stamp.utcoffset()
    if offset is not None and offset != timedelta(minutes=spec.source_utc_offset_minutes):
        raise ValueError("Timestamp UTC offset differs from the declared fixed offset")
    if stamp.second or stamp.microsecond:
        raise ValueError("Weather timestamps must be minute-aligned")
    return stamp.replace(tzinfo=None), raw_label


def _station_rows(data, spec, year, step, filename, *, supplement=False):
    from .preparation import MAX_ROWS, number

    reader = csv.DictReader(io.StringIO(data.decode("utf-8-sig")), delimiter=spec.delimiter, strict=True)
    headers = reader.fieldnames or []
    if not headers or len(headers) > 256 or len(headers) != len(set(headers)) or "" in headers:
        raise ValueError(f"{filename}: expected at most 256 distinct nonempty headers")
    keys = [field.column for field in spec.measures.values()]
    keys.extend((spec.timestamp_column,) if spec.calendar is None else spec.calendar.model_dump(exclude_none=True).values())
    quality = spec.quality
    if quality:
        keys.extend(name for name in (quality.column, quality.reason_column) if name is not None)
    if missing := set(keys) - set(headers):
        raise ValueError(f"{filename}: missing mapped columns: {', '.join(sorted(missing))}")
    label_shift = spec.site.utc_offset_minutes - spec.source_utc_offset_minutes
    if spec.interval_label == "end":
        label_shift -= step
    previous = None
    for index, values in enumerate(reader, 1):
        if index > MAX_ROWS:
            raise ValueError(f"{filename}: too many weather rows")
        try:
            if None in values or any(values[key] is None for key in keys):
                raise ValueError("CSV row length differs from the header")
            row = {key: values[key].strip() for key in keys}
            label, raw = _label(row, spec, year)
            stamp = label + timedelta(minutes=label_shift)
            if previous is not None and stamp <= previous:
                raise ValueError("timestamps are duplicated or out of sequence")
            previous = stamp
            if stamp.year != year or (stamp.hour * 60 + stamp.minute) % step:
                raise ValueError("normalized timestamp is outside the requested year or cadence")
            if supplement and (stamp.month, stamp.day) != (2, 29):
                raise ValueError("supplement must contain only intervals on normalized February 29")
            flag = row[quality.column] if quality else ""
            reason = row[quality.reason_column] if quality and quality.reason_column else ""
            state = "unassessed" if quality is None else "valid" if flag in quality.valid_values else "excluded_by_source"
            if supplement:
                state = "supplement_" + state
            weather = []
            for role, field in spec.measures.items():
                cell = row[field.column]
                if role in ("GHI", "DHI", "Tamb"):
                    try:
                        number(cell)
                    except ValueError:
                        raise ValueError(f"{role} is missing or nonnumeric at {stamp.isoformat(timespec='minutes')}") from None
                    weather.append(cell)
            if len(raw) > 200 or len(flag) > 200 or len(reason) > 200 or any(not c.isprintable() for c in raw + flag + reason):
                raise ValueError("timestamp and quality values must be printable and at most 200 characters each")
            yield stamp, weather, (filename, reader.line_num, raw, state, flag, reason)
        except (ValueError, OverflowError) as exc:
            raise ValueError(f"{filename} line {reader.line_num}: {exc}") from None


def translate_source(source, supplement, spec, year, step):
    """Return canonical CSV and the aligned quality ledger without writing anything."""
    from .preparation import MAX_BYTES, read_bytes

    data = read_bytes(source)
    if b"\x00" in data:
        raise ValueError(f"{source.name}: weather CSV must not contain NUL bytes")
    original = {"name": source.name, "sha256": hashlib.sha256(data).hexdigest()}
    ordered = {stamp: (weather, quality) for stamp, weather, quality in _station_rows(data, spec, year, step, source.name)}
    if supplement is not None:
        data = read_bytes(supplement)
        if b"\x00" in data:
            raise ValueError(f"{supplement.name}: weather CSV must not contain NUL bytes")
        supplied = 0
        for stamp, weather, quality in _station_rows(data, spec, year, step, supplement.name, supplement=True):
            if stamp in ordered:
                raise ValueError("February 29 supplement would overwrite an existing source interval")
            ordered[stamp] = weather, quality
            supplied += 1
        if not supplied:
            raise ValueError("February 29 supplement contains no intervals")
        original["feb29"] = {"name": supplement.name, "sha256": hashlib.sha256(data).hexdigest(), "rows": supplied}
    start, end = datetime(year, 1, 1), datetime(year + 1, 1, 1)
    count = (end - start) // timedelta(minutes=step)
    if len(ordered) != count:
        missing = [stamp for index in range(count) if (stamp := start + timedelta(minutes=index * step)) not in ordered]
        feb29 = sum((stamp.month, stamp.day) == (2, 29) for stamp in missing)
        first = ", ".join(stamp.isoformat(timespec="minutes") for stamp in missing[:3])
        raise ValueError(f"Incomplete fixed local year: missing={len(missing)}, February 29 missing={feb29}; first: {first}")
    site = spec.site
    headers = [
        ["#Weather data hourly data" if step == 60 else "#Weather data sub-hourly data"],
        ["#Site", site.name], ["#Country", site.country], ["#Data Source", site.data_source],
        ["#Time step", "Hour" if step == 60 else f"{step} min"], ["#Year", year], ["#Latitude", site.latitude],
        ["#Longitude", site.longitude], ["#Altitude", site.altitude_m], ["#Time Zone", site.utc_offset_minutes / 60],
        ["Year", "Month", "Day", "Hour", "Minute", "GHI", "DHI", "Tamb"],
        ["", "", "", "", "", spec.columns.ghi.unit, spec.columns.dhi.unit, spec.columns.temperature.unit],
    ]
    ledger = [QUALITY_LEDGER_COLUMNS]
    counts = {}
    for stamp, (weather, quality) in sorted(ordered.items()):
        headers.append([stamp.year, stamp.month, stamp.day, stamp.hour, stamp.minute, *weather])
        ledger.append([stamp.isoformat(timespec="minutes"), *quality])
        counts[quality[3]] = counts.get(quality[3], 0) + 1
    evidence = {"original": original, "format": spec.model_dump(mode="json", exclude_none=True),
                "quality_counts": counts, "native_import_roles": ["GHI", "DHI", "Tamb"],
                "not_imported_roles": [role for role in spec.measures if role in ("DNI", "POA")]}
    canonical, quality = _encode(headers, ";"), _encode(ledger, ",")
    if max(len(canonical), len(quality)) > MAX_BYTES:
        raise ValueError("Station canonical CSV or quality ledger exceeds the 32 MiB reader limit")
    return canonical, quality, evidence
