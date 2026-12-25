"""Resolve PAN table columns from exact model, family, maker and power context."""
from __future__ import annotations

from dataclasses import dataclass
import re


_POWER = re.compile(r"(?<![\w.])(\d{2,4}(?:[.,]\d+)?)\s*(Wp?|W)(?!\s*/)", re.I)
_MODEL = re.compile(
    r"\b(?:[A-Z][A-Z0-9]*(?:[-./+][A-Z0-9]+)+|[A-Z]{2,}[A-Z0-9]{2,})\b",
    re.I,
)
_SPACE = re.compile(r"\s+")
_ROLE_TOKEN = re.compile(r"^(?:core|mppt|ond|inverter|ac|dc)\d*$", re.I)
_UNIT_TOKEN = re.compile(r"^(?:w|kw|kwh)/m(?:2|²)k?$", re.I)


@dataclass(frozen=True)
class PanHeading:
    raw: str
    model: str | None
    power_w: float | None
    family: str


@dataclass(frozen=True)
class PanColumnResolution:
    index: int | None
    heading: str | None
    target_power_w: float | None
    candidates: tuple[int, ...]
    issues: tuple[str, ...]


def normalize_heading(value: str) -> str:
    return _SPACE.sub(" ", str(value).replace("–", "-").strip()).casefold()


def heading_power(value: str) -> float | None:
    matches = {float(match[1].replace(",", ".")) for match in _POWER.finditer(value)}
    return next(iter(matches)) if len(matches) == 1 else None


def heading_model(value: str) -> str | None:
    candidates = [candidate for candidate in _MODEL.findall(value)
                  if not _ROLE_TOKEN.fullmatch(candidate) and not _UNIT_TOKEN.fullmatch(candidate)]
    if not candidates:
        return None
    return max(candidates, key=lambda item: ("-" in item or "." in item, len(item)))


def _family_text(value: str, model: str | None, power: float | None, maker: str | None) -> str:
    family = value
    if model:
        family = re.sub(re.escape(model), " ", family, flags=re.I)
    if power is not None:
        family = _POWER.sub(" ", family)
    if maker:
        family = re.sub(re.escape(maker), " ", family, flags=re.I)
    family = re.sub(r"[|,:;()\[\]{}]", " ", family)
    return normalize_heading(family).strip(" +-_")


def parse_heading(value: str, maker: str | None = None) -> PanHeading:
    model = heading_model(value)
    power = heading_power(value)
    return PanHeading(str(value).strip(), model, power, _family_text(value, model, power, maker))


def requested_identity(model: str | None, maker: str | None = None) -> PanHeading:
    value = str(model or "").strip()
    parsed = parse_heading(value, maker)
    return parsed


def heading_candidate(value: str) -> bool:
    if _UNIT_TOKEN.fullmatch(value) or _ROLE_TOKEN.fullmatch(value):
        return False
    return bool(heading_model(value) or heading_power(value) or re.fullmatch(r"[A-Z][\w./-]*", value, re.I))


def heading_matches(value: str, requested: str | None, maker: str | None = None) -> bool:
    if not requested:
        return False
    target = requested_identity(requested, maker)
    candidate = parse_heading(value, maker)
    target_model = target.model
    if target_model and candidate.model:
        if normalize_heading(target_model) != normalize_heading(candidate.model):
            return False
        return target.power_w is None or candidate.power_w == target.power_w
    return normalize_heading(requested) == normalize_heading(value)


def resolve_pan_heading(
    headings: list[str] | tuple[str, ...],
    requested_model: str | None,
    *,
    maker: str | None = None,
    nominal_power_w: float | None = None,
    nominal_powers: list[float | None] | tuple[float | None, ...] = (),
    context_text: str = "",
) -> PanColumnResolution:
    target = requested_identity(requested_model, maker)
    target_power = nominal_power_w if nominal_power_w is not None else target.power_w
    if target_power is not None:
        target_power = float(target_power)
    parsed = [parse_heading(heading, maker) for heading in headings]
    candidates: list[int] = []
    conflicts: list[str] = []
    for index, heading in enumerate(parsed):
        if target.model and heading.model and normalize_heading(target.model) != normalize_heading(heading.model):
            continue
        if target.model and not heading.model and normalize_heading(target.model) not in normalize_heading(heading.raw):
            continue
        if target.family:
            family_tokens = [token for token in target.family.split() if len(token) > 1]
            candidate_text = normalize_heading(heading.raw + " " + context_text)
            if any(token not in candidate_text for token in family_tokens):
                continue
        row_power = nominal_powers[index] if index < len(nominal_powers) else None
        if heading.power_w is not None and row_power is not None and heading.power_w != row_power:
            conflicts.append(f"Column {index + 1} has conflicting heading and nominal power values")
            continue
        resolved_power = heading.power_w if heading.power_w is not None else row_power
        if target_power is not None and resolved_power != target_power:
            continue
        candidates.append(index)
    if conflicts:
        return PanColumnResolution(None, None, target_power, tuple(candidates), tuple(conflicts))
    if not candidates:
        if target_power is None and len(headings) > 1:
            issue = "Nominal power is absent; sibling PAN columns cannot be distinguished"
        elif target_power is None:
            issue = "Nominal power is absent from the selected PAN column"
        else:
            issue = f"No PAN column matches nominal power {target_power:g} W"
        return PanColumnResolution(None, None, target_power, (), (issue,))
    if target_power is None and len(candidates) > 1:
        return PanColumnResolution(
            None,
            None,
            target_power,
            tuple(candidates),
            ("Nominal power is absent; sibling PAN columns cannot be distinguished",),
        )
    if len(candidates) != 1:
        issue = "Duplicate or conflicting PAN columns match the requested model and nominal power"
        return PanColumnResolution(None, None, target_power, tuple(candidates), (issue,))
    index = candidates[0]
    return PanColumnResolution(index, parsed[index].raw, target_power, tuple(candidates), ())
