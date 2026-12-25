"""Extract OND tracker topology without turning derived counts into citations."""
from __future__ import annotations

import csv
import re
from typing import Any


_COUNT_WORDS = {
    "zero": 0,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
}
_COUNT = r"(?:\d+|" + "|".join(_COUNT_WORDS) + r")"
_MPPT_LABEL = re.compile(
    r"\bindependent\s+mppts?\s+per\s+(?:complete\s+)?(?:unit|inverter|cabinet)\b", re.I
)
_MPPT_VALUE = re.compile(r"^\s*(?P<value>\d+)(?:\s+(?P<unit>mppts?))?(?=\s*(?:[,;:]|each\b|$))", re.I)
_SOCKET_VALUE = re.compile(
    rf"\beach\s+(?:with\s+)?(?P<value>{_COUNT})\s+(?:dc\s+)?sockets?\b", re.I
)
_SOCKET_VALUE_AFTER = re.compile(rf"(?P<value>{_COUNT})\s+(?:dc\s+)?sockets?\s+each\b", re.I)
_EXPLICIT_PAIR = re.compile(
    r"(?<![\w.+-])(?P<mppt>\d+)\s*(?P<mppt_unit>mppts?)\s*(?:/|,|;|\|)\s*"
    r"(?P<inputs>\d+)\s*(?P<input_unit>inputs?)\b", re.I
)
_TOTAL_INPUT = re.compile(
    r"^(?:total\s+)?(?:dc\s+)?inputs?\s*[:=]\s*(?P<inputs>\d+)"
    r"(?:\s+(?P<input_unit>inputs?))?\s*$", re.I
)
_MODEL_HEADER = re.compile(r"^(?:model|models|order\s+code|product|inverter|型号)\b", re.I)


def _count_value(token: str) -> int:
    normalized = token.casefold()
    return int(normalized) if normalized.isdigit() else _COUNT_WORDS[normalized]


def _hit(value: int, excerpt: str, value_token: str, unit_token: str) -> tuple[float, str, str, str, str]:
    return float(value), "count", excerpt, value_token, unit_token


def _cells(line: str) -> list[str]:
    stripped = line.strip().strip("|")
    delimiter = "|" if "|" in stripped else ";" if ";" in stripped else None
    if delimiter is None:
        return [stripped]
    try:
        return [cell.strip() for cell in next(csv.reader([stripped], delimiter=delimiter, strict=True))]
    except csv.Error:
        return []


def _model_column(lines: list[str], model: str | None) -> int | None:
    if not model:
        return None
    requested = " ".join(model.split()).casefold()
    for line in lines:
        cells = _cells(line)
        if len(cells) < 2 or not _MODEL_HEADER.match(cells[0].strip()):
            continue
        for index, cell in enumerate(cells[1:], 1):
            if " ".join(cell.split()).casefold() == requested:
                return index
    return None


def _selected_data(cells: list[str], selected_column: int | None) -> tuple[str, int | None]:
    if len(cells) == 1:
        return cells[0], None
    if selected_column is not None and 0 <= selected_column < len(cells):
        return cells[selected_column], selected_column
    if len(cells) == 2:
        return cells[1], 1
    return "", None


def _semantic_candidate(line: str, selected_column: int | None) -> dict[str, Any] | None:
    excerpt = line.strip()
    cells = _cells(line)
    label_index = next((index for index, cell in enumerate(cells) if _MPPT_LABEL.search(cell)), None)
    if label_index is None:
        return None
    label_match = _MPPT_LABEL.search(cells[label_index])
    if label_match is None:
        return None
    if len(cells) == 1:
        data = cells[label_index][label_match.end():].lstrip(" :=：|;")
        column = None
    else:
        data, column = _selected_data(cells, selected_column)
        if not data:
            return None
    mppt_match = _MPPT_VALUE.match(data)
    if mppt_match is None:
        return None
    mppt_token = mppt_match["value"]
    mppt_value = _count_value(mppt_token)
    mppt_hit = _hit(mppt_value, excerpt, mppt_token, mppt_match["unit"] or "")
    socket_match = _SOCKET_VALUE.search(data) or _SOCKET_VALUE_AFTER.search(data)
    socket_value = _count_value(socket_match["value"]) if socket_match else None
    return {
        "mppt_hit": mppt_hit,
        "socket_count": socket_value,
        "line_excerpt": excerpt,
        "column": column,
    }


def _explicit_candidate(line: str, selected_column: int | None) -> dict[str, Any] | None:
    cells = _cells(line)
    data, column = _selected_data(cells, selected_column)
    match = _EXPLICIT_PAIR.search(data)
    excerpt = line.strip()
    if match is None:
        match = _TOTAL_INPUT.search(data)
        if match is None:
            return None
        return {
            "mppt_hit": None,
            "inputs_hit": _hit(_count_value(match["inputs"]), excerpt, match["inputs"], match["input_unit"] or ""),
            "line_excerpt": excerpt,
            "column": column,
        }
    return {
        "mppt_hit": _hit(int(match["mppt"]), excerpt, match["mppt"], match["mppt_unit"]),
        "inputs_hit": _hit(int(match["inputs"]), excerpt, match["inputs"], match["input_unit"]),
        "line_excerpt": excerpt,
        "column": column,
    }


def _same_value(candidates: list[dict[str, Any]], key: str) -> tuple[int | None, bool]:
    values = {candidate[key] for candidate in candidates if candidate.get(key) is not None}
    return (next(iter(values)) if len(values) == 1 else None, len(values) > 1)


def extract_ond_topology(text: str, model: str | None = None) -> dict[str, Any] | None:
    """Return literal topology hits and a separately disclosed input derivation."""
    lines = [line.strip() for line in text.splitlines()]
    selected_column = _model_column(lines, model)
    semantic = [candidate for line in lines if (candidate := _semantic_candidate(line, selected_column))]
    explicit = [candidate for line in lines if (candidate := _explicit_candidate(line, selected_column))]
    if not semantic and not explicit:
        return None

    issues: list[str] = []
    mppt_candidates = [*semantic, *(candidate for candidate in explicit if candidate.get("mppt_hit"))]
    if not mppt_candidates:
        return None
    mppt_values = {int(candidate["mppt_hit"][0]) for candidate in mppt_candidates}
    if len(mppt_values) != 1:
        issues.append("Conflicting MPPT counts in the selected OND source")
    mppt_value = next(iter(mppt_values)) if len(mppt_values) == 1 else None
    socket_count, socket_conflict = _same_value(semantic, "socket_count")
    if socket_conflict:
        issues.append("Conflicting sockets-per-MPPT counts in the selected OND source")
    input_values = {int(candidate["inputs_hit"][0]) for candidate in explicit if candidate.get("inputs_hit")}
    if len(input_values) > 1:
        issues.append("Conflicting total input counts in the selected OND source")
    explicit_inputs = next(iter(input_values)) if len(input_values) == 1 else None
    derived_inputs = mppt_value * socket_count if mppt_value is not None and socket_count is not None else None
    if explicit_inputs is not None and derived_inputs is not None and explicit_inputs != derived_inputs:
        issues.append("Total inputs disagree with MPPTs multiplied by sockets per MPPT")

    preferred = mppt_candidates[0]
    inputs_hit = next((candidate["inputs_hit"] for candidate in explicit if candidate.get("inputs_hit")), None)
    derived_hit = None
    if derived_inputs is not None and inputs_hit is None:
        derived_hit = _hit(derived_inputs, preferred["line_excerpt"], preferred["mppt_hit"][3], "")
    return {
        "status": "ambiguous" if issues else "ok",
        "issues": issues,
        "mppt_hit": preferred["mppt_hit"],
        "inputs_hit": inputs_hit,
        "derived_hit": derived_hit,
        "socket_count": socket_count,
        "derived_inputs": derived_inputs if inputs_hit is None else explicit_inputs,
        "excerpt": preferred["line_excerpt"],
        "source_position": {"line": lines.index(preferred["line_excerpt"]) + 1, "column": preferred.get("column")},
    }


def derive_bound_topology(*, sources: dict[str, dict[str, Any]], declarations: list[dict[str, Any]],
                          binding: dict[str, Any], component_model: str) -> dict[str, Any] | None:
    """Derive total inputs only from an accepted, non-assumption MPPT citation."""
    bound_mppt = binding.get("values", {}).get("NbMPPT") or []
    if not bound_mppt:
        return None
    for entry in bound_mppt:
        source_id = entry.get("source_id")
        source = sources.get(source_id, {})
        if source.get("kind") not in {"manufacturer", "site"}:
            continue
        declaration = next(
            (item for item in declarations
             if item.get("field") == "NbMPPT" and item.get("source_id") == source_id
             and item.get("excerpt")),
            None,
        )
        if declaration is None:
            continue
        topology = extract_ond_topology(source.get("text", ""), component_model)
        if topology is None:
            topology = extract_ond_topology(declaration["excerpt"], component_model)
        if topology is None or topology.get("mppt_hit") is None:
            continue
        if topology["status"] != "ok":
            return topology
        if topology["derived_inputs"] is None:
            continue
        cited_mppt = int(entry["value"])
        if cited_mppt != int(topology["mppt_hit"][0]):
            topology["status"] = "ambiguous"
            topology["issues"] = ["Bound MPPT declaration disagrees with its cited topology row"]
            return topology
        topology["source_id"] = source_id
        topology["source_kind"] = source["kind"]
        topology["value"] = topology["derived_inputs"]
        bound_inputs = binding.get("values", {}).get("NbInputs") or []
        if bound_inputs and int(bound_inputs[0]["value"]) != int(topology["value"]):
            topology["status"] = "ambiguous"
            topology["issues"] = ["Bound total input declaration disagrees with the selected OND topology row"]
            return topology
        topology["derivation"] = (
            f"NbInputs = NbMPPT ({cited_mppt}) x sockets per MPPT ({topology['socket_count']})"
            if topology.get("socket_count") is not None and topology.get("inputs_hit") is None
            else "NbInputs is an explicit total input count in the selected topology row"
        )
        return topology
    return None
