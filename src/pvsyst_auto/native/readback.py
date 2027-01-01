"""Read observed native interval starts in local standard time and reconcile losses."""

import csv
from datetime import datetime, timedelta, timezone
import math
from pathlib import Path
import re

from ..domain import (
    IntervalReadback, IntervalSeries, LossObservation, NativeExecutionPlan, OutputContract, SavedModel, require,
)
from .materialize import RESULT, digest, inventory, native_text, one, read_regular
from .outputs import validate_readback
from .variant import lines, saved_model, site_offset, value


_ENERGY_VARIABLES = frozenset((
    "E_Grid", "EOutInv", "EArray", "IL_Imax", "IL_Pmax", "EGrdLim", "ShdElec",
    "EACOhmL", "EMVTrfL", "EHVTrfL", "EMVOhmL", "EHVOhmL",
    "E_User", "EFrGrid", "EDirUse", "E_Miss", "EBatCh", "EBatDis", "CL_Chrg", "CL_InvB",
))


def _stamp(token: str, offset: timezone, calendar: str) -> int:
    if re.fullmatch(r"\d{2}/\d{2}/\d{2} \d{2}:\d{2}", token):
        stamp = datetime.strptime(token, "%d/%m/%y %H:%M")
    elif re.fullmatch(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d(:\d\d)?(Z|[+-]\d\d:\d\d)?", token):
        stamp = datetime.fromisoformat(token)
    else:
        raise ValueError("invalid native timestamp")
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=offset)
    require(stamp.utcoffset() == offset.utcoffset(None), "native time zone mismatch")
    require(calendar != "no_leap" or (stamp.month, stamp.day) != (2, 29), "calendar mismatch")
    return int(stamp.timestamp())


def _rows(data: bytes):
    text = native_text(data).splitlines()
    headers = [index for index, row in enumerate(text) if re.match(r"^\s*(?:date|timestamp)\s*;", row, re.I)]
    require(len(headers) == 1, "required_channel_missing: expected a single SFI header")
    try:
        reader = csv.reader(text[headers[0]:], delimiter=";", strict=True)
        for row in reader:
            if row:
                yield tuple(cell.strip() for cell in row)
    except csv.Error:
        raise ValueError("invalid native CSV") from None


def _sample(token: str) -> float:
    require(re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", token),
            "invalid interval sample")
    result = float(token)
    require(math.isfinite(result), "nonfinite interval sample")
    return result


def _energy_units(names, units, columns, cadence):
    canonical = {"°C": "degC", "W/m²": "W/m2", "°": "deg"}
    for name, unit in zip(names, units, strict=True):
        if name == "SOC_End":
            if unit == "%":
                columns[name] = [sample / 100.0 for sample in columns[name]]
                unit = "frac"
            elif unit in ("", "frac", "ratio", "-"):
                unit = "frac"
        elif unit == "kW" and name in _ENERGY_VARIABLES:
            columns[name] = [sample * (cadence / 3600) for sample in columns[name]]
            unit = "kWh"
        yield name, canonical.get(unit, unit)


def intervals(data: bytes, *, contract: OutputContract, source_sha256: str, sfi: bytes,
              utc_offset_minutes: int) -> IntervalReadback:
    selected = value(lines(sfi), "VarIdentWr")
    require(selected.endswith(","), "invalid SFI selection")
    variables = tuple(selected[:-1].split(","))
    require(variables == contract.sfi_variables, "required_channel_missing: SFI mismatch")
    offset = timezone(timedelta(minutes=utc_offset_minutes))
    rows = _rows(data)
    names, units = next(rows, ()), next(rows, ())
    require(names and len(names) == len(units) and len(set(names)) == len(names)
            and set(names[1:]) == set(contract.required_variables), "required_channel_missing")
    stamps = []
    columns = {name: [] for name in names[1:]}
    for row in rows:
        require(len(row) == len(names) and len(stamps) < contract.interval_count, "missing_coverage")
        stamps.append(_stamp(row[0], offset, contract.calendar))
        for name, token in zip(names[1:], row[1:], strict=True):
            columns[name].append(_sample(token))
    timestamps = tuple(stamps)
    converted = _energy_units(names[1:], units[1:], columns, contract.cadence_seconds)
    series = tuple(IntervalSeries(name, unit, timestamps, tuple(columns[name])) for name, unit in converted)
    try:
        losses = tuple(LossObservation(name, math.fsum(columns[name]), math.fsum(columns["EArray"]))
                       for name in contract.loss_channels)
    except OverflowError:
        raise ValueError("inconsistent_results") from None
    result = IntervalReadback(source_sha256, variables, contract.calendar, series, losses)
    validate_readback(contract, result)
    return result


def observe(root: Path, plan: NativeExecutionPlan, *, expect_pdf: bool = False) -> tuple[SavedModel, IntervalReadback, str]:
    inputs = inventory(root, plan, completed=True, expect_pdf=expect_pdf)
    saved = saved_model(plan, inputs)
    raw = read_regular(root / RESULT, within=root)
    readback = intervals(raw, contract=plan.output, source_sha256=digest(inputs[one(plan, "MET").name]),
                         sfi=inputs[one(plan, "SFI").name], utc_offset_minutes=site_offset(plan, inputs))
    return saved, readback, digest(raw)
