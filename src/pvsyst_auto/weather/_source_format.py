"""Map a declared weather dictionary onto the existing PVsyst CSV preparation profile."""
from __future__ import annotations

import csv
from datetime import datetime, timedelta
import hashlib
import io
from types import SimpleNamespace
from pvsyst_auto.contracts.weather import QUALITY_LEDGER_COLUMNS
from ._station_validation import station_records

_NATIVE_ROLES = ("GHI", "DHI", "Tamb")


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


def _station_rows(records, spec, year, step, filename, *, supplement=False, wind_column=None):
    from .preparation import MAX_ROWS, number

    quality = spec.quality
    measures = spec.measures
    label_shift = spec.site.utc_offset_minutes - spec.source_utc_offset_minutes
    if spec.interval_label == "end":
        label_shift -= step
    previous = None
    for index, (line_number, row) in enumerate(records, 1):
        if index > MAX_ROWS:
            raise ValueError(f"{filename}: too many weather rows")
        try:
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
            for role, field in measures.items():
                cell = row[field.column]
                try:
                    number(cell)
                except ValueError:
                    raise ValueError(f"{role} is missing or nonnumeric at {stamp.isoformat(timespec='minutes')}") from None
                if role in _NATIVE_ROLES:
                    weather.append(cell)
            if wind_column is not None:
                cell = row[wind_column["column"]]
                if number(cell) < 0:
                    raise ValueError("WindVel cannot be negative")
                weather.append(cell)
            if len(raw) > 200 or len(flag) > 200 or len(reason) > 200 or any(not c.isprintable() for c in raw + flag + reason):
                raise ValueError("timestamp and quality values must be printable and at most 200 characters each")
            yield stamp, weather, (filename, line_number, raw, state, flag, reason)
        except (ValueError, OverflowError) as exc:
            raise ValueError(f"{filename} line {line_number}: {exc}") from None


def translate_source(source, supplement, spec, year, step, *, wind_column=None):
    """Return canonical CSV and the aligned quality ledger without writing anything."""
    from .preparation import MAX_BYTES, read_bytes

    site = spec.site
    if site.utc_offset_minutes % 6:
        raise ValueError("Site UTC offset cannot be represented exactly by SIT TimeZone (one decimal hour, 6 minutes)")
    data = read_bytes(source)
    mapping = spec
    if wind_column is not None:
        from ._native_validation import validate_wind_column

        column = validate_wind_column(wind_column, step)
        used = [field.column for field in spec.measures.values()]
        used.extend([spec.timestamp_column] if not spec.calendar else spec.calendar.model_dump(exclude_none=True).values())
        if spec.quality:
            used.extend([spec.quality.column, spec.quality.reason_column])
        if column in used:
            raise ValueError("Wind speed requires a distinct station column")
        mapping = SimpleNamespace(delimiter=spec.delimiter, calendar=spec.calendar, quality=spec.quality,
                                  timestamp_column=spec.timestamp_column,
                                  measures={**spec.measures, "WindVel": SimpleNamespace(column=column)})
    records, unmapped = station_records(data, mapping, source.name)
    original = {"name": source.name, "sha256": hashlib.sha256(data).hexdigest()}
    ordered = {stamp: (weather, quality) for stamp, weather, quality in _station_rows(
        records, spec, year, step, source.name, wind_column=wind_column)}
    if supplement is not None:
        data = read_bytes(supplement)
        records, additional = station_records(data, mapping, supplement.name)
        unmapped.extend(name for name in additional if name not in unmapped)
        supplied = 0
        for stamp, weather, quality in _station_rows(records, spec, year, step, supplement.name, supplement=True,
                                                    wind_column=wind_column):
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
    headers = [
        ["#Weather data hourly data" if step == 60 else "#Weather data sub-hourly data"],
        ["#Site", site.name], ["#Country", site.country], ["#Data Source", site.data_source],
        ["#Time step", "Hour" if step == 60 else f"{step} min"], ["#Year", year], ["#Latitude", site.latitude],
        ["#Longitude", site.longitude], ["#Altitude", site.altitude_m], ["#Time Zone", site.utc_offset_minutes / 60],
        ["Year", "Month", "Day", "Hour", "Minute", *_NATIVE_ROLES],
        ["", "", "", "", "", spec.columns.ghi.unit, spec.columns.dhi.unit, spec.columns.temperature.unit],
    ]
    if wind_column is not None:
        headers[-2].append("WindVel")
        headers[-1].append("m/s")
    ledger = [QUALITY_LEDGER_COLUMNS]
    counts = {}
    for stamp, (weather, quality) in sorted(ordered.items()):
        headers.append([stamp.year, stamp.month, stamp.day, stamp.hour, stamp.minute, *weather])
        ledger.append([stamp.isoformat(timespec="minutes"), *quality])
        counts[quality[3]] = counts.get(quality[3], 0) + 1
    evidence = {"original": original, "format": spec.model_dump(mode="json", exclude_none=True),
                "quality_counts": counts, "native_import_roles": list(_NATIVE_ROLES),
                "unmapped_columns": unmapped,
                "not_imported_roles": [role for role in spec.measures if role not in _NATIVE_ROLES]}
    if wind_column is not None:
        evidence["wind_column"] = dict(wind_column)
        evidence["native_import_roles"].append("WindVel")
    canonical, quality = _encode(headers, ";"), _encode(ledger, ",")
    if max(len(canonical), len(quality)) > MAX_BYTES:
        raise ValueError("Station canonical CSV or quality ledger exceeds the 32 MiB reader limit")
    return canonical, quality, evidence
