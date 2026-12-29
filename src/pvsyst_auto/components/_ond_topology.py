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
_COUNT = r"(?:\d{1,3}|" + "|".join(_COUNT_WORDS) + r")"
_MPPT_LABEL = re.compile(
    r"\bindependent\s+(?:mppts?|(?:mppt\s+)?trackers?)\s+per\s+(?:complete\s+)?(?:unit|inverter|cabinet)\b"
    r"|^number\s+of\s+(?:independent\s+)?mppt\s+trackers?(?=\s*(?:[:=]|$))", re.I,
)
_MPPT_VALUE = re.compile(
    r"\s*(?P<value>\d{1,3})(?:\s+(?P<unit>(?:mppt\s+)?trackers?|mppts?))?"
    r"(?:(?:\s*[,;:]\s*|\s+)(?P<clause>.+))?", re.I,
)
_TRACKER_COUNT = re.compile(r"^\d{1,3}\s+(?:mppt\s+)?trackers?(?=\s*(?:[,;:]|$))", re.I)
_PER_TRACKER = r"per\s+(?:tracker|mppt)"
_TRACKER_ACTION = r"(?:tracker|mppt)\s+(?:accepts|has)"
_TRACKER_HEADING = re.compile(rf"each\s+{_TRACKER_ACTION}\s*:?", re.I)
_TRACKER_INPUTS = re.compile(
    rf"(?P<each>each\s+(?:(?:{_TRACKER_ACTION}|with)\s+)?)?"
    rf"(?P<value>{_COUNT})\s+(?:parallel\s+)?(?:dc\s+)?(?:inputs?|sockets?)"
    rf"(?P<per>\s+(?:each|{_PER_TRACKER}))?"
    r"(?:\s*\(\s*(?P<amps>\d+(?:\.\d+)?)\s*(?P<unit>A)\s+per\s+terminal\s*\)"
    r"|,?\s+and\s+each\s+terminal\s+carries\s+.+)?", re.I,
)
_INPUT_CLAUSE = re.compile(
    rf"^(?:each\s+{_TRACKER_ACTION}\b.*\binputs?\b|{_COUNT}\b.*\binputs?\s+{_PER_TRACKER}\b)", re.I,
)
_EXPLICIT_PAIR = re.compile(
    r"(?<![\w.+-])(?P<mppt>\d+)\s*(?P<mppt_unit>mppts?)\s*(?:/|,|;|\|)\s*"
    r"(?P<inputs>\d+)\s*(?P<input_unit>inputs?)\b", re.I
)
_TOTAL = r"(?:total\s+)?(?:dc\s+)?inputs?\s*"
_TOTAL_INPUT = re.compile(
    rf"^{_TOTAL}[:=]\s*(?P<inputs>\d+)"
    r"(?:\s+(?P<input_unit>inputs?))?\s*$", re.I
)
_TOTAL_LABEL = re.compile(rf"{_TOTAL}:?", re.I)
_RANGE = re.compile(r"(?:or\b|to\b|[-–—/])", re.I)
_TOTAL_RANGE = re.compile(rf"^{_TOTAL}[:=]\s*\d+\s*{_RANGE.pattern}", re.I)
_MODEL_HEADER = re.compile(r"^(?:model|models|order\s+code|product|inverter|型号)\b", re.I)
MODEL_SECTION = re.compile(r"(?:inverter\s+)?model\s*[:=]\s*([^|;\t]+)", re.I)


def prose_sentences(line: str) -> list[str]:
    if "|" in line or "\t" in line:
        return [line]
    return re.split(r"(?<!\bMax)(?<!\bNo)(?<!\bEff)\.(?=\s+[A-Za-z]|\s*$)", line, flags=re.I)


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


def _selected_data(cells: list[str], selected_column: int | None) -> tuple[str, int | None]:
    if len(cells) == 1:
        return cells[0], None
    if selected_column is not None:
        return (cells[selected_column], selected_column) if selected_column < len(cells) else ("", None)
    if len(cells) == 2:
        return cells[1], 1
    return "", None


def _semantic_candidate(line: str, cells: list[str], data: str, column: int | None) -> dict[str, Any] | None:
    label_match = _MPPT_LABEL.search(cells[0]) if cells else None
    if not label_match and not _TRACKER_COUNT.match(data):
        return None
    if label_match and len(cells) == 1:
        data = data[label_match.end():].lstrip(" :=：|;")
    mppt_match = _MPPT_VALUE.fullmatch(data)
    if mppt_match is None or _RANGE.match(mppt_match["clause"] or ""):
        return None
    mppt_token = mppt_match["value"]
    mppt_hit = _hit(int(mppt_token), line, mppt_token, mppt_match["unit"] or "")
    return {
        "mppt_hit": mppt_hit,
        "clause": mppt_match["clause"],
        "line_excerpt": line,
        "column": column,
    }


def _explicit_candidate(line: str, data: str, column: int | None) -> dict[str, Any] | None:
    match = _EXPLICIT_PAIR.search(data)
    mppt_hit = None
    if match:
        mppt_hit = _hit(int(match["mppt"]), line, match["mppt"], match["mppt_unit"])
    else:
        match = _TOTAL_INPUT.search(data)
        if match is None:
            return None
    return {
        "mppt_hit": mppt_hit,
        "inputs_hit": _hit(int(match["inputs"]), line, match["inputs"], match["input_unit"] or ""),
        "line_excerpt": line,
        "column": column,
    }


def extract_ond_topology(text: str, model: str | None = None) -> dict[str, Any] | None:
    """Return literal topology hits and a separately disclosed input derivation."""
    requested = " ".join(model.split()).casefold() if model else None
    selected_column = None
    issues: list[str] = []
    semantic, explicit = [], []
    sockets, ratings = {}, {}
    selected = True
    for number, line in enumerate(text.splitlines(), 1):
        for row in prose_sentences(line):
            row = row.strip()
            cells = _cells(row)
            if header := MODEL_SECTION.fullmatch(row):
                selected = not requested or " ".join(header[1].split()).casefold() == requested
                selected_column = None
                continue
            if len(cells) > 1 and _MODEL_HEADER.fullmatch(cells[0]):
                selected_column = next((index for index, cell in enumerate(cells[1:], 1)
                                        if " ".join(cell.split()).casefold() == requested), None)
                selected = not requested or selected_column is not None
                continue
            if not selected or not row:
                continue
            data, column = _selected_data(cells, selected_column)
            clause = data
            if candidate := _semantic_candidate(row, cells, data, column):
                semantic.append(dict(candidate, line=number))
                clause = candidate["clause"]
            elif cells and _MPPT_LABEL.search(cells[0]) and data:
                issues.append("Conflicting MPPT counts or invalid units in the selected OND source")
            total = data
            if column is not None and _TOTAL_LABEL.fullmatch(cells[0]):
                total = f"{cells[0].rstrip(':')}: {data}"
            if candidate := _explicit_candidate(row, total, column):
                explicit.append(dict(candidate, line=number))
            elif _TOTAL_RANGE.match(total):
                issues.append("Ambiguous total input count in the selected OND source")
            if not clause:
                continue
            heading = column is not None and _TRACKER_HEADING.fullmatch(cells[0])
            scoped = heading or _INPUT_CLAUSE.match(clause)
            match = _TRACKER_INPUTS.fullmatch(clause)
            if match and (scoped or (clause != data and (match["each"] or match["per"] or match["amps"]))):
                token = match["value"]
                excerpt = clause if column is None else row
                sockets[_count_value(token)] = {
                    "socket_excerpt": excerpt, "socket_value_text": token,
                    "socket_position": {"line": number, "column": column},
                }
                if raw := match["amps"]:
                    ratings[float(raw)] = (float(raw), "A", excerpt, raw, match["unit"])
            elif scoped or (clause != data and re.search(r"inputs?|sockets?", clause, re.I)):
                issues.append("Ambiguous inputs per MPPT in the selected OND source")
            elif clause != data:
                issues.append("Conflicting MPPT counts or invalid units in the selected OND source")
    mppt_candidates = [*semantic, *(candidate for candidate in explicit if candidate["mppt_hit"])]
    if sockets and not mppt_candidates:
        issues.append("No independent MPPT count for the stated tracker inputs")
    if not mppt_candidates and not issues:
        return None
    mppt_values = {int(candidate["mppt_hit"][0]) for candidate in mppt_candidates}
    mppt_value = next(iter(mppt_values)) if len(mppt_values) == 1 else None
    if mppt_values and (mppt_value is None or not 1 <= mppt_value <= 64):
        issues.append("Conflicting MPPT counts in the selected OND source")
    socket_count = next(iter(sockets)) if len(sockets) == 1 else None
    if len(sockets) > 1 or (socket_count is not None and not 1 <= socket_count <= 64):
        issues.append("Conflicting sockets-per-MPPT counts in the selected OND source")
    input_values = {int(candidate["inputs_hit"][0]) for candidate in explicit}
    if len(input_values) > 1:
        issues.append("Conflicting total input counts in the selected OND source")
    explicit_inputs = next(iter(input_values)) if len(input_values) == 1 else None
    derived_inputs = mppt_value * socket_count if mppt_value is not None and socket_count is not None else None
    if explicit_inputs is not None and derived_inputs is not None and explicit_inputs != derived_inputs:
        issues.append("Total inputs disagree with MPPTs multiplied by sockets per MPPT")
    total = explicit_inputs if explicit_inputs is not None else derived_inputs

    preferred = mppt_candidates[0] if mppt_candidates else None
    inputs_hit = explicit[0]["inputs_hit"] if explicit else None
    return {
        "status": "ambiguous" if issues else "ok",
        "issues": issues,
        "mppt_hit": preferred["mppt_hit"] if preferred else None,
        "inputs_hit": inputs_hit,
        "socket_count": socket_count,
        "terminal_ratings": list(ratings.values()),
        **sockets.get(socket_count, {}),
        "derived_inputs": None if issues else total,
        "excerpt": preferred["line_excerpt"] if preferred else None,
        "source_position": {"line": preferred["line"], "column": preferred["column"]} if preferred else None,
    }


def derive_bound_topology(*, sources: dict[str, dict[str, Any]], declarations: list[dict[str, Any]],
                          binding: dict[str, Any], component_model: str) -> dict[str, Any] | None:
    """Derive total inputs only from an accepted, non-assumption MPPT citation."""
    bound_mppt = binding.get("values", {}).get("NbMPPT") or []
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
        if topology is None:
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
