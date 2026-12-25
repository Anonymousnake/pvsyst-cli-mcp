"""Bind structured catalogue cells to an exact role and model, never a row ordinal."""
from __future__ import annotations

import re
from dataclasses import dataclass

from ._equipment_columns import Column, column, efficiency
from ._equipment_ratings import front_stc


ROW_KEYS = {"grade", "model", "type"}
PROPERTY_KEYS = {"property", "rating", "parameter", "quantity", "field", "model"}
SHARED = {"both", "both models", "all models", "common", "shared", "common to both"}
_STC_FIELDS = {"module.pnom_wp", "module.voc_v", "module.isc_a", "module.vmp_v", "module.imp_a"}
_MODEL = re.compile(r"(?=.*[a-zA-Z])(?=.*[0-9])[\w./+–-]{1,160}")


@dataclass(frozen=True)
class Cell:
    role: str
    model: str
    field: str
    value: str
    unit: str
    line: int
    heading: str
    label: str
    context: tuple


def model_code(text):
    return bool(_MODEL.fullmatch(text)) and not re.match(r"(?:stc|nmot|noct|rear)\b|\d+[xX]\d+", text, re.I)


def _role(columns, declared, line):
    roles = {item.fields[0].split(".")[0] for item in columns if item}
    if not roles:
        return None
    if len(roles) != 1 or declared and declared not in roles:
        raise ValueError(f"Ambiguous equipment role at line {line}")
    return roles.pop()


def _ratings(role, model, item, value, line, heading, label, context):
    if item.load:
        context += (("load_pct", item.load),)
    for field, part in zip(item.fields, item.values(value, line)):
        yield Cell(role, model, field, part, item.unit, line, heading, label, context + (("raw_cell", value),))


def _validate(number, header, body):
    unique = {cell.casefold().replace("–", "-") for cell in header}
    if not 2 <= len(header) <= 128 or not all(header) or len(unique) != len(header):
        raise ValueError(f"Invalid or duplicate equipment columns at line {number}")
    for line, cells in body:
        if len(cells) != len(header):
            raise ValueError(f"Equipment table row width differs from header at line {line}")


def _dc_ceiling(label, role, unit=""):
    if re.sub(r"[_ ]+", " ", label.casefold()) not in {"dc max v", "dc max"}:
        return None
    field = "inverter.max_dc_voltage_v" if role == "inverter" else "module.max_system_voltage_v"
    return Column((field,), unit or (label[-1] if label[-1].casefold() == "v" else ""))


def transposed(number, header, body, declared, offset):
    context = ""
    entries = []
    status = None
    conditions = []
    revision = None
    for line, cells in body:
        label = cells[0]
        if len(cells) == 1 and "efficiency" in label.casefold():
            context = label
            continue
        if label.casefold() == "status":
            if status:
                raise ValueError(f"Competing equipment status rows at line {line}")
            status = line, cells
        if label.casefold() in {"condition", "basis", "test condition"}:
            conditions.append((line, cells))
        if label.casefold() in {"revision", "version"}:
            if revision:
                raise ValueError(f"Competing equipment revision rows at line {line}")
            revision = line, cells
        unit = cells[1] if offset == 2 and len(cells) > 1 else ""
        item = column(label, unit, line, context)
        if item and item.load and "rated ac load" in label.casefold():
            context += " " + label
        entries.append((line, cells, item, context))
    role = _role([row[2] for row in entries], declared, number)
    if not role:
        return
    _validate(number, header, [(line, cells) for line, cells, _, _ in entries])
    common = [index for index in range(offset, len(header)) if header[index].casefold() in SHARED]
    indices = [index for index in range(offset, len(header)) if index not in common]
    if not indices or not all(model_code(header[index]) for index in indices):
        raise ValueError(f"Expected exact model columns at line {number}")
    if len(common) > 1 or common and "both" in header[common[0]].casefold() and len(indices) != 2:
        raise ValueError(f"Ambiguous shared model column at line {number}")
    for index in indices:
        model = header[index]
        evidence = (("header_line", number), ("column_index", index + 1))
        if status:
            evidence += (("status", status[1][index]), ("status_line", status[0]), ("status_column", model))
        if revision:
            evidence += (("table_revision", revision[1][index]), ("revision_line", revision[0]), ("revision_column", model))
        yield Cell(role, model, "model", model, "", number, model, model, evidence)
        for line, cells, item, basis in entries:
            item = item or _dc_ceiling(cells[0], role, cells[1] if offset == 2 else "")
            if not item:
                continue
            extra = (("basis", basis),) if item.load and basis else ()
            if conditions and item.fields[0] in _STC_FIELDS:
                if any(not front_stc(row[index].casefold()) for _, row in conditions):
                    continue
                extra += (("condition", conditions[0][1][index]), ("condition_line", conditions[0][0]))
            if common and cells[common[0]]:
                shared = common[0]
                scope = tuple((key, value) for key, value in evidence if key != "column_index")
                scope += (("column_index", shared + 1), ("model_column", model))
                yield from _ratings(role, model, item, cells[shared], line, header[shared], cells[0], scope + extra)
                if not cells[index]:
                    continue
            yield from _ratings(role, model, item, cells[index], line, model, cells[0], evidence + extra)


def horizontal(number, header, body, declared, context):
    heads = [cell.casefold() for cell in header]
    if {"condition", "basis", "value", "item", "equipment"}.intersection(heads):
        return
    columns = [column(label, "", number, context) for label in header]
    point = "dc_load_pct" in heads and "net_efficiency_pct" in heads
    if point:
        columns[heads.index("net_efficiency_pct")] = Column(("inverter.efficiency",), "%")
    role = _role(columns, declared, number)
    if not role:
        return
    _validate(number, header, body)
    columns = [item or _dc_ceiling(label, role) for item, label in zip(columns, header)]
    versions = [index for index, head in enumerate(heads) if head in {"revision", "version"}]
    if len(versions) > 1:
        raise ValueError(f"Competing equipment revision columns at line {number}")
    for line, cells in body:
        model = cells[0]
        if not model_code(model):
            raise ValueError(f"Expected an exact equipment model at line {line}")
        evidence = (("header_line", number), ("model_column", header[0]), ("model_line", line))
        if "group" in heads:
            group = cells[heads.index("group")]
            if not group:
                raise ValueError(f"Missing equipment group at line {line}")
            evidence += (("table_group", group),)
        if versions:
            index = versions[0]
            evidence += (("table_revision", cells[index]), ("revision_line", line), ("revision_column", header[index]))
        for qualifier in ("manufacturer", "variant", "suffix", "region", "grid"):
            if qualifier in heads:
                evidence += ((qualifier, cells[heads.index(qualifier)]),)
        if "status" in heads:
            status_index = heads.index("status")
            evidence += (("status", cells[status_index]), ("status_line", line), ("status_column", header[status_index]))
        if context:
            evidence += (("basis", context),)
        yield Cell(role, model, "model", model, "", line, header[0], header[0], evidence)
        if "manufacturer" in heads:
            index = heads.index("manufacturer")
            yield Cell(role, model, "manufacturer", cells[index], "", line, header[index], header[index], evidence)
        for index, item in enumerate(columns):
            if not item:
                continue
            extra = (("column_index", index + 1),)
            if item.fields == ("inverter.efficiency",):
                load_index = heads.index("dc_load_pct")
                item = efficiency(cells[load_index], header[index].split("_")[-1], line)
                extra += (("load_column", header[load_index]),)
            elif item.load and not item.unit:
                extra += (("unscaled_eta", 1),)
            yield from _ratings(role, model, item, cells[index], line, header[index], header[index], evidence + extra)
