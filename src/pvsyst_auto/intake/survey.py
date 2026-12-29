"""Translate measured plane-local survey dimensions to canonical field evidence."""

import json
import re

from ..domain import require
from .sheets import OPTION, column, degrees, fraction, identifier, metres, one, reject_unknown
from .tokens import Token, cited, measurement


TITLES = {"field survey", "survey", "roof survey", "site survey", "layout survey", "as built survey",
          "plane survey", "survey sheet", "array survey", "ground survey"}
PLANES = {"plane", "plane id", "roof plane", "array plane"}
FAMILY = {"family", "plant type", "array type", "installation type"}
SECTIONS = {"roof section", "section id", "roof section id", "documented roof section"}
ORIGINS = {"origin", "plane origin", "site origin"}
SOUTH = {"azimuth from south", "azimuth south zero", "azimuth east negative", "azimuth from south east negative"}
NORTH = {"bearing clockwise from north", "azimuth clockwise from north", "bearing from north"}
DIMENSIONS = {
    "width_m": ({"width", "plane width", "usable width", "field width"}, metres),
    "depth_m": ({"depth", "plane depth", "usable depth", "field depth"}, metres),
    "elevation_m": ({"elevation", "table elevation", "mounting height", "height", "clearance", "lower edge height"}, metres),
    "pitch_m": ({"pitch", "row pitch", "row spacing"}, metres),
    "module_width_m": ({"module width", "panel width"}, metres),
    "module_length_m": ({"module length", "panel length"}, metres),
    "tilt_deg": ({"tilt", "tilt angle", "slope"}, degrees),
    "wiring_loss": ({"wiring loss", "dc wiring loss", "cable loss"}, fraction),
    "mismatch": ({"mismatch", "mismatch loss", "module mismatch"}, fraction),
}
COUNTS = {"columns": {"columns", "table columns", "modules across"}, "rows": {"rows", "table rows", "modules high"}}
SETBACK = {"setback", "edge setback", "perimeter setback", "uniform setback"}
STUDY_ONLY = {"study only authority", "sensitivity authority", "study permit"}
KNOWN = (FAMILY | PLANES | SECTIONS | ORIGINS | SOUTH | NORTH | OPTION | SETBACK | {"status", "condition"}
         | STUDY_ONLY | set().union(*COUNTS.values(), *(names for names, parser in DIMENSIONS.values())))


def _azimuth(entries):
    angle = degrees(one(entries, SOUTH | NORTH, required=True))
    if one(entries, NORTH):
        require(not one(entries, SOUTH) and 0 <= angle <= 360, "ambiguous survey bearing")
        angle -= 180
    require(-180 <= angle <= 180, "azimuth out of range")
    return 180.0 if angle == -180 else angle


def _dimensions(entries):
    family = one(entries, FAMILY, required=True)
    types = {"fixed ground": "fixed_ground", "fixed tilt ground": "fixed_ground", "ground": "fixed_ground",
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
    require(all(field[name] > 0 for name in ("width_m", "depth_m", "module_width_m", "module_length_m",
                                           "columns", "rows", "pitch_m")), "invalid survey extent")
    require(0 <= field["tilt_deg"] <= 90 and field["elevation_m"] >= 0, "invalid tilt or elevation")
    require(0 <= field["wiring_loss"] < 1 and 0 <= field["mismatch"] < 1, "invalid loss fraction")
    return json.dumps(field, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _origin(token):
    parts = re.split(r"\s*[,;]\s*", token.value.strip("()[]"))
    require(len(parts) == 2, "expected two plane origin coordinates")
    values = [metres(token.part(part)) for part in parts]
    return json.dumps(values, separators=(",", ":"))


def _plane(book, entries):
    plane = one(entries, PLANES, required=True)
    subject = identifier(plane.value)
    axis = column(one(entries, OPTION))
    status = one(entries, {"status", "condition"})
    require(not status or status.key in ("installed", "as built", "proposed", "declared"), "unknown survey status")
    as_built = any(not name and token.key == "as built survey" for name, token in entries)
    installed = status and status.key in ("installed", "as built")
    require(not as_built or not status or installed, "contradictory survey status")
    condition = "installed" if installed or as_built else "declared"
    for name, token in entries:
        if name in SECTIONS:
            book.add(cited(token, plane), "roof_section", token.value, condition, "plane", subject, axis)
        if name in ORIGINS:
            book.add(cited(token, plane), "plane_origin", _origin(token), condition, "plane", subject, axis)
        if name in STUDY_ONLY:
            book.add(cited(token, plane), "study_only_authority", token.value, "study_only", "plane", subject, axis)
    if not any(name in SOUTH | NORTH | SETBACK or name in DIMENSIONS["width_m"][0] for name, token in entries):
        require(any(name in SECTIONS | ORIGINS for name, token in entries), "missing survey dimensions")
        return
    tokens = [token for name, token in entries if name in KNOWN]
    raw = Token("; ".join(token.text for token in tokens), plane.locator)
    book.add(cited(raw, *tokens), "geometry", _dimensions(entries), condition, "plane", subject, axis)


def survey(book, entries):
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
