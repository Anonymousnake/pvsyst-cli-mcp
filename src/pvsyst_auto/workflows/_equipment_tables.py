"""Structural checks for explicitly headed equipment tables, before model selection."""
from __future__ import annotations

import re

from ._equipment_ratings import compatible_basis, duty_field, front_stc, rating_field


_LONG_HEADERS = {"item", "manufacturer", "model", "field", "value", "unit"}
_RESERVED = _LONG_HEADERS | {
    "condition", "quantity", "section", "duty", "basis", "group", "equipment", "units", "parameter",
    "note", "notes", "remarks", "source", "source_type", "source_ref", "description", "reference",
    "role", "series", "variant", "version", "region", "option", "grid",
}
_CONDITION = re.compile(r"\b(?:stc|nmot|noct|ptc|rear|bifacial)\b")
_MAKER = re.compile(r"[^\W\d_]+(?:[&.][^\W\d_]+)*\.?", re.UNICODE)
_MODEL_TOKEN = re.compile(r"(?=.*[a-z])(?=.*[0-9])[a-z0-9][a-z0-9./_+-]*")


class ModelColumnError(ValueError):
    def __init__(self, role: str, line: int):
        self.role = role
        super().__init__(f"Supply distinct, nonblank, exact {role} model columns at line {line}")


def table_style(heads: list[str]) -> str | None:
    if heads[:3] == ["condition", "quantity", "unit"]:
        return "module"
    if heads[:3] == ["section", "duty", "unit"]:
        return "inverter"
    labels = set(heads)
    if _LONG_HEADERS <= labels:
        return "long"
    if {"item", "field", "value"} <= labels and labels & {"manufacturer", "model"}:
        raise ValueError("Equipment item tables need manufacturer, model, field, value and unit headers")
    return None


def model_columns(role: str, heads: list[str], selector: str, line: int) -> list[tuple[int, bool]]:
    """Keep all candidates; only strip a single maker word for an exact selected model token."""
    if role == "inverter" and heads[-1] != "basis":
        raise ValueError(f"Expected a final Basis column at line {line}")
    end = len(heads) - int(role == "inverter")
    columns = []
    seen = set()
    for index in range(3, end):
        heading = heads[index]
        stem = re.split(r"[\[(]", heading, maxsplit=1)[0].strip()
        if stem in _RESERVED or _CONDITION.search(heading) or not any(char.isalnum() for char in heading):
            raise ModelColumnError(role, line)
        maker, _, suffix = heading.partition(" ")
        prefixed = bool(suffix == selector and maker not in _RESERVED and _MODEL_TOKEN.fullmatch(selector)
                        and _MAKER.fullmatch(maker))
        model = selector if prefixed else heading
        if model in seen:
            raise ModelColumnError(role, line)
        seen.add(model)
        columns.append((index, prefixed))
    if not columns:
        raise ModelColumnError(role, line)
    return columns


def matrix_field(role: str, cells: list[str], line: int) -> str | None:
    if role == "inverter":
        return duty_field(cells[0], cells[1], cells[-1])
    if not front_stc(cells[0]):
        return None
    field = rating_field(cells[1], cells[2], line)
    if field and not field.startswith("module."):
        raise ValueError(f"Wrong equipment role for front STC quantity at line {line}")
    return field


def long_field(data: dict[str, str], declared: str | None, line: int) -> str | None:
    role = data["item"]
    if role not in {"module", "inverter"}:
        return None
    if any(expected and expected != role for expected in (declared, data.get("equipment"), data.get("role"))):
        raise ValueError(f"Equipment item disagrees with the declared role at line {line}")
    field = rating_field(data["field"], data["unit"], line)
    if field and not field.startswith(role + "."):
        raise ValueError(f"Equipment rating disagrees with the item role at line {line}")
    return field if field and compatible_basis(field, data) else None
