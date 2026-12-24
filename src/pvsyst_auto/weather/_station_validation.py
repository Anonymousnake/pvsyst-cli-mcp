"""Validate declared station tables before projecting their mapped fields."""
from __future__ import annotations

import csv
import io
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pvsyst_auto.contracts.weather import WeatherSourceFormat


def station_records(data: bytes, spec: WeatherSourceFormat, filename: str):
    if b"\x00" in data:
        raise ValueError(f"{filename}: weather CSV must not contain NUL bytes")
    reader = csv.reader(io.StringIO(data.decode("utf-8-sig"), newline=""), delimiter=spec.delimiter, strict=True)
    headers = next(reader, [])
    distinct = {name.strip() for name in headers}
    if not headers or len(headers) > 256 or len(distinct) != len(headers) or "" in distinct:
        raise ValueError(f"{filename}: expected at most 256 distinct nonempty headers")

    mapped = {field.column for field in spec.measures.values()}
    if spec.calendar is None:
        mapped.add(spec.timestamp_column)
    else:
        mapped.update(spec.calendar.model_dump(exclude_none=True).values())
    if spec.quality:
        mapped.add(spec.quality.column)
        if spec.quality.reason_column is not None:
            mapped.add(spec.quality.reason_column)
    if missing := mapped.difference(headers):
        raise ValueError(f"{filename}: missing mapped columns: {', '.join(sorted(missing))}")
    positions = {name: index for index, name in enumerate(headers) if name in mapped}
    unmapped = [name for name in headers if name not in mapped]
    return _records(reader, filename, len(headers), positions), unmapped


def _records(reader, filename, width, positions):
    for values in reader:
        if len(values) != width:
            raise ValueError(f"{filename} line {reader.line_num}: CSV row length differs from the header "
                             f"(expected {width}, got {len(values)})")
        yield reader.line_num, {name: values[index].strip() for name, index in positions.items()}


def station_import_warnings(station):
    columns = station.get("unmapped_columns", [])
    roles = station.get("not_imported_roles", [])
    if not isinstance(columns, list) or not all(isinstance(name, str) for name in columns):
        raise ValueError("Station unmapped_columns must be a list of column names")
    if not isinstance(roles, list) or any(role not in ("DNI", "POA") for role in roles):
        raise ValueError("Invalid station not_imported_roles")
    warnings = []
    if columns:
        warnings.append("Unmapped station columns (not imported): " + ", ".join(map(repr, columns)))
    if roles:
        warnings.append("Mapped station roles retained in the source only (not imported): " + ", ".join(roles))
    return warnings
