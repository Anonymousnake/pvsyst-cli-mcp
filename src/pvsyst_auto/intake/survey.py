"""Translate measured plane-local survey dimensions to canonical field evidence."""

import json
import re

from ..domain import require
from .sheets import OPTION, column, degrees, fraction, identifier, metres, one, reject_unknown, validate_scope
from .tokens import Token, cited, measurement


TITLES = {"field survey", "survey", "roof survey", "site survey", "layout survey", "as built survey",
          "plane survey", "survey sheet", "array survey", "ground survey", "geometry survey", "plane geometry",
          "measured survey", "as built geometry", "roof geometry", "survey geometry", "field geometry"}
PLANES = {"plane", "plane id", "roof plane", "array plane", "plane name", "array plane id", "roof plane id"}
FAMILY = {"family", "plant type", "array type", "installation type"}
SECTIONS = {"roof section", "section id", "roof section id", "documented roof section"}
ORIGINS = {"origin", "plane origin", "site origin"}
SOUTH = {"azimuth", "pvsyst azimuth", "azimuth from south", "azimuth south zero", "azimuth east negative",
         "azimuth from south east negative", "azimuth pvsyst"}
NORTH = {"bearing clockwise from north", "azimuth clockwise from north", "bearing from north"}
DIMENSIONS = {
    "width_m": ({"width", "plane width", "usable width", "field width", "array width"}, metres),
    "depth_m": ({"depth", "plane depth", "usable depth", "field depth", "array depth"}, metres),
    "elevation_m": ({"elevation", "table elevation", "mounting height", "height", "clearance", "lower edge height"}, metres),
    "pitch_m": ({"pitch", "row pitch", "row spacing"}, metres),
    "module_width_m": ({"module width", "panel width"}, metres),
    "module_length_m": ({"module length", "panel length"}, metres),
    "tilt_deg": ({"tilt", "tilt angle", "slope"}, degrees),
    "wiring_loss": ({"wiring loss", "dc wiring loss", "cable loss", "wiring losses", "ohmic wiring loss"}, fraction),
    "mismatch": ({"mismatch", "mismatch loss", "module mismatch"}, fraction),
}
COUNTS = {"columns": {"columns", "table columns", "modules across"}, "rows": {"rows", "table rows", "modules high"}}
SETBACK = {"setback", "edge setback", "perimeter setback", "uniform setback"}
STUDY_ONLY = {"study only authority", "sensitivity authority", "study permit"}
MEASUREMENTS = SOUTH | NORTH | SETBACK | set().union(*COUNTS.values(), *(names for names, parser in DIMENSIONS.values()))
KNOWN = FAMILY | PLANES | SECTIONS | ORIGINS | OPTION | {"status", "condition"} | STUDY_ONLY | MEASUREMENTS
EQUIPMENT_TITLES = {prefix + title for prefix in ("", "installed ", "as built ", "proposed ")
                    for title in ("equipment", "equipment list", "equipment declaration", "equipment schedule",
                                  "equipment models", "equipment specification", "equipment inventory", "equipment summary")}
EQUIPMENT_TITLES.update({"installed summary", "proposed summary"})
MODELS = {prefix + label: role for prefix in ("", "installed ", "proposed ", "as built ")
          for role in ("module", "inverter") for label in (role, role + " model", "pv " + role, "pv " + role + " model")}
MODELS.update({"panel model": "module", "installed panel model": "module", "proposed panel model": "module"})
EQUIPMENT = set(MODELS) | OPTION | {"status", "condition", "equipment status"}


def equipment_title(token):
    return token.key in EQUIPMENT_TITLES


def clause(name, token):
    if name or token.key in TITLES or equipment_title(token):
        return name, token
    text = token.value
    for label in sorted(KNOWN | MODELS.keys(), key=len, reverse=True):
        match = re.fullmatch(label.replace(" ", r"[ -]") + r"\s+(?:is\s+)?(.+)", text, re.I)
        if match:
            return label, cited(token.part(match[1]), token)
    return name, token


def _condition(status, labels):
    conditions = set()
    if status:
        require(status.key in {"installed", "as built", "proposed", "declared"}, "unknown equipment status")
        conditions.add("installed" if status.key in {"installed", "as built"} else "declared")
    for label in labels:
        if label.startswith(("installed ", "as built ")):
            conditions.add("installed")
        if label.startswith("proposed "):
            conditions.add("declared")
    require(len(conditions) <= 1, "contradictory equipment status")
    return next(iter(conditions), "declared")


def _models(book, entries):
    option = one(entries, OPTION)
    status = one(entries, {"status", "condition", "equipment status"})
    heads = [token for name, token in entries if not name and equipment_title(token)]
    seen = {}
    for name, token in entries:
        if name not in MODELS:
            continue
        role = MODELS[name]
        condition = _condition(status, [name, *(head.key for head in heads)])
        require(token.key not in {"none", "unknown", "tbd", "n/a"}, "missing equipment model")
        require(seen.setdefault(role, (token.value, condition)) == (token.value, condition), "conflicting equipment declaration")
        book.add(cited(token, option, status, *heads), "equipment", token.value, condition, role, book.project, column(option))
    require(seen, "missing equipment model")


def equipment(book, entries):
    entries = tuple(clause(name, token) for name, token in entries)
    validate_scope(entries, book.project)
    reject_unknown(book, entries, EQUIPMENT, EQUIPMENT_TITLES)
    starts = [index for index, (name, token) in enumerate(entries) if name in OPTION]
    if not starts:
        _models(book, entries)
        return
    common = entries[:starts[0]]
    require(not any(name in MODELS for name, token in common) or len(starts) == 1, "ambiguous equipment option")
    for index, start in enumerate(starts):
        stop = starts[index + 1] if index + 1 < len(starts) else len(entries)
        _models(book, common + entries[start:stop])


def azimuth(token, *, north=False):
    angle = degrees(token)
    if north:
        require(0 <= angle <= 360, "ambiguous survey bearing")
        angle -= 180
    require(-180 <= angle <= 180, "azimuth out of range")
    return 180.0 if angle == -180 else angle


def _azimuth(entries):
    angle = one(entries, SOUTH | NORTH, required=True)
    north = one(entries, NORTH)
    require(not north or not one(entries, SOUTH), "ambiguous survey bearing")
    return azimuth(angle, north=bool(north))


def _dimensions(entries):
    family = one(entries, FAMILY, required=True)
    types = {"fixed ground": "fixed_ground", "fixed tilt ground": "fixed_ground", "ground": "fixed_ground",
             "ground mounted fixed tilt": "fixed_ground", "fixed tilt ground mount": "fixed_ground",
             "ci roof": "ci_roof", "c&i roof": "ci_roof", "commercial roof": "ci_roof", "rooftop": "ci_roof"}
    require(family.key in types, "unsupported survey family")
    field = {"type": "Field", "family": types[family.key], "azimuth_deg": _azimuth(entries)}
    for attribute, (names, parser) in DIMENSIONS.items():
        field[attribute] = parser(one(entries, names, required=True))
    for attribute, names in COUNTS.items():
        field[attribute] = measurement("local_quantity", one(entries, names, required=True).value, ())
    if setback := one(entries, SETBACK):
        distance = metres(setback)
        require(distance >= 0 and not one(entries, {"usable width", "usable depth"}), "ambiguous setback basis")
        field["width_m"] -= 2 * distance
        field["depth_m"] -= 2 * distance
    return geometry(field)


def geometry(field):
    require(set(field) == {"type", "family", "azimuth_deg", *DIMENSIONS, *COUNTS} and field["type"] == "Field",
            "expected complete survey geometry")
    require(all(type(field[name]) is float for name in (*DIMENSIONS, "azimuth_deg")) and
            all(type(field[name]) is int for name in COUNTS), "invalid survey measurement types")
    require(field["family"] in ("fixed_ground", "ci_roof") and -180 < field["azimuth_deg"] <= 180,
            "invalid survey family or azimuth")
    require(all(field[name] > 0 for name in ("width_m", "depth_m", "module_width_m", "module_length_m",
                                           "columns", "rows", "pitch_m")), "invalid survey extent")
    require(0 <= field["tilt_deg"] < 90 and field["elevation_m"] >= 0, "invalid tilt or elevation")
    require(0 <= field["wiring_loss"] < 1 and 0 <= field["mismatch"] < 1, "invalid loss fraction")
    return json.dumps(field, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _origin(token):
    parts = re.split(r"\s*[,;]\s*", token.value.strip("()[]"))
    require(len(parts) == 2, "expected two plane origin coordinates")
    values = [metres(token.part(part)) for part in parts]
    return json.dumps(values, separators=(",", ":"))


def _plane_condition(entries):
    status = one(entries, {"status", "condition"})
    require(not status or status.key in ("installed", "as built", "proposed", "declared"), "unknown survey status")
    as_built = any(not name and token.key in {"as built survey", "as built geometry"} for name, token in entries)
    installed = status and status.key in ("installed", "as built")
    require(not as_built or not status or installed, "contradictory survey status")
    return "installed" if installed or as_built else "declared"


def _plane(book, entries):
    plane = one(entries, PLANES, required=True)
    subject = identifier(plane.value)
    axis = column(one(entries, OPTION))
    condition = _plane_condition(entries)
    for name, token in entries:
        if name in SECTIONS:
            book.add(cited(token, plane), "roof_section", token.value, condition, "plane", subject, axis)
        if name in ORIGINS:
            book.add(cited(token, plane), "plane_origin", _origin(token), condition, "plane", subject, axis)
        if name in STUDY_ONLY:
            require(not re.search(r"\b(?:none|no|not|denied|revoked|pending|unsigned|draft)\b", token.value, re.I),
                    "missing affirmative study-only authority")
            book.add(cited(token, plane), "study_only_authority", token.value, "study_only", "plane", subject, axis)
    if not any(name in MEASUREMENTS for name, token in entries):
        require(any(name in SECTIONS | ORIGINS for name, token in entries), "missing survey dimensions")
        return
    tokens = [token for name, token in entries if name in KNOWN]
    raw = Token("; ".join(token.text for token in tokens), plane.locator)
    book.add(cited(raw, *tokens), "geometry", _dimensions(entries), condition, "plane", subject, axis)


def survey(book, entries):
    entries = tuple(clause(name, token) for name, token in entries)
    validate_scope(entries, book.project)
    reject_unknown(book, entries, KNOWN, TITLES)
    starts = [index for index, (name, token) in enumerate(entries) if name in PLANES]
    require(starts, "missing plane identifier")
    common = entries[:starts[0]]
    for index, start in enumerate(starts):
        stop = starts[index + 1] if index + 1 < len(starts) else len(entries)
        try:
            _plane(book, common + entries[start:stop])
        except ValueError as error:
            book.issue(entries[start][1], "survey: " + str(error))
