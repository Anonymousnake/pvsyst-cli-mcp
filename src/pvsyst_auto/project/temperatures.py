"""Keep the electrical design envelope and the native project's sizing limits identical."""
from __future__ import annotations

from pvsyst_auto.pvobject import objects, replace_value
from pvsyst_auto.validation import is_finite_number


_LIMITS = {
    "DesignTempMin": "design_min_temperature_c",
    "TempOperMin": "design_min_operating_temperature_c",
    "TempOperMax": "design_max_operating_temperature_c",
}


def design_limits(design: dict) -> dict[str, int]:
    """The supported PRJ writer uses whole degrees. Never round an already sized array."""
    if not isinstance(design, dict):
        raise ValueError("A checked design temperature envelope is required")
    values = {}
    for name, key in _LIMITS.items():
        val = design.get(key)
        if not is_finite_number(val) or not float(val).is_integer():
            raise ValueError(f"{key}={val!r}: {name} requires whole degrees C for native projects. "
                             "Recalculate the design envelope at explicit integer limits, without relaxing voltage limits.")
        values[name] = int(val)
    if not -100 <= values["DesignTempMin"] <= values["TempOperMin"] <= values["TempOperMax"] <= 150:
        raise ValueError("Require -100 <= DesignTempMin <= TempOperMin <= TempOperMax <= 150 degC")
    return values


def _project(text: str):
    roots = [b for b in objects(text.removeprefix("\ufeff")) if not b.path]
    if len(roots) != 1 or roots[0].object_type != "pvProject" or not roots[0].end_line or roots[0].problems:
        raise ValueError("Cannot verify temperature limits in an ambiguous or malformed pvProject")
    root = roots[0]
    for name in root.fields:
        if name not in _LIMITS and name.casefold() in {k.casefold() for k in _LIMITS}:
            raise ValueError(f"Ambiguous project temperature field {name!r}")
    return root


def verify_limits(text: str, limits: dict[str, int]) -> dict[str, int]:
    root = _project(text)
    actual = {}
    for name in _LIMITS:
        raw = root.one(name)[1]
        if raw.strip() != str(limits[name]):
            raise ValueError(f"PRJ {name}={raw!r} disagrees with checked {limits[name]} degC")
        actual[name] = int(raw)
    return actual


def with_limits(text: str, limits: dict[str, int]) -> str:
    """Patch only root sizing fields on a derived copy. Keep the independent TempOper reference."""
    root = _project(text)
    lines = text.splitlines(keepends=True)
    eol = "\r\n" if lines[0].endswith("\r\n") else "\n"
    missing = []
    for name in _LIMITS:
        if name in root.fields:
            idx, _ = root.one(name)
            lines[idx] = replace_value(lines[idx], str(limits[name]))
        else:
            missing.append(f"{name}={limits[name]}{eol}")
    lines[root.end_line - 1:root.end_line - 1] = missing
    updated = "".join(lines)
    verify_limits(updated, limits)
    return updated


def read_project_limits(store, project: str, limits: dict[str, int]) -> dict[str, int]:
    return verify_limits(store._read(store._path(project)).decode("utf-8-sig"), limits)
