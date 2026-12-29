"""Translate measured plane-local survey dimensions to canonical field evidence."""

from collections import defaultdict
from dataclasses import replace
from decimal import Decimal
import json
import re

from ..domain import fingerprint, require
from .sheets import OPTION, column, degrees, fraction, identifier, metres, one, reject_unknown, validate_scope
from .tokens import NUMBER, Token, cited, measurement


TITLES = {"field survey", "survey", "roof survey", "site survey", "layout survey", "as built survey",
          "plane survey", "survey sheet", "array survey", "ground survey", "geometry survey", "plane geometry",
          "measured survey", "as built geometry", "roof geometry", "survey geometry", "field geometry"}
PLANES = {"plane", "plane id", "roof plane", "array plane", "plane name", "array plane id", "roof plane id"}
FAMILY = {"family", "plant type", "array type", "installation type"}
SECTIONS = {"roof section", "section id", "roof section id", "documented roof section"}
ORIGINS = {"origin", "plane origin", "array origin", "lower left", "southwest corner"}
DATUM = {"site origin", "shared origin", "common origin", "global origin", "coordinate origin", "survey origin",
         "datum", "common datum", "local datum", "site datum", "shared datum", "parcel origin", "roof origin"}
OFFSETS = {"offset", "plane offset", "offset from origin", "offset from common origin", "relative origin"}
AXES = {"axes", "coordinate axes", "survey axes", "axis convention", "coordinate system", "common axes"}
UNITS = {"coordinate units", "coordinate unit", "survey units", "length units"}
BOUNDS = {"bounds", "parcel bounds", "site bounds", "roof bounds", "usable bounds", "usable roof bounds",
          "parcel limits", "usable rectangle", "parcel dimensions", "roof dimensions", "usable roof dimensions"}
EXTENTS = {axis: {prefix + " " + axis for prefix in ("parcel", "site", "roof", "usable roof")}
           for axis in ("width", "depth")}
OBSTACLES = {"obstruction", "obstructions", "obstacle", "obstacles", "exclusion", "exclusions", "exclusion zone"}
CLEARANCE = {"obstacle clearance", "obstruction clearance", "exclusion clearance"}
SPATIAL = DATUM | OFFSETS | AXES | UNITS | BOUNDS | OBSTACLES | CLEARANCE | set().union(*EXTENTS.values())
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
KNOWN = FAMILY | PLANES | SECTIONS | ORIGINS | SPATIAL | OPTION | {"status", "condition"} | STUDY_ONLY | MEASUREMENTS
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


def _coordinate_unit(entries):
    units = one(entries, UNITS)
    unit = units.value if units else ""
    if axes := one(entries, AXES):
        match = re.fullmatch(r"\+?x\s*(?:=|:|to(?:wards)?|is|positive)?\s*(?:east|easting|e)\s*(?:,|;|/|and)?\s*"
                             r"\+?y\s*(?:=|:|to(?:wards)?|is|positive)?\s*(?:north|northing|n)(?:\s*\((\w+)\))?",
                             axes.value, re.I)
        require(match, "specify east-positive X and north-positive Y axes at " + axes.locator)
        if match[1]:
            require(not unit or match[1] == unit, "conflicting coordinate units")
            unit = match[1]
    if unit:
        metres(Token("1 " + unit, "coordinate unit"))
    return unit


def _length(token, unit):
    match = NUMBER.fullmatch(token.value)
    return metres(token.part(token.value + " " + unit) if match and not match[2] else token)


def _span(token, first, second, unit):
    end = NUMBER.fullmatch(second.strip())
    shared = end[2] if end and end[2] else unit
    return _length(token.part(first), shared), _length(token.part(second), unit)


def _pair(token, unit):
    match = re.fullmatch(r"(?:\(([^()]*)\)|\[([^\[\]]*)\])\s*(\w*)", token.value)
    text = (match[1] or match[2] or "") if match else token.value
    parts = re.split(r"\s*[,;]\s*", text)
    require(len(parts) == 2, "expected X,Y coordinates at " + token.locator)
    parts = [re.sub(rf"^{axis}\s*[:=]\s*", "", part.strip(), flags=re.I) for axis, part in zip("xy", parts)]
    if match and match[3]:
        require(all(NUMBER.fullmatch(part) and not NUMBER.fullmatch(part)[2] for part in parts), "ambiguous origin units")
        unit = match[3]
    return _span(token, *parts, unit)


def _sum(left, right):
    return float(Decimal(str(left)) + Decimal(str(right)))


def _origin(common, local, unit):
    datum = one(common, DATUM | ORIGINS)
    origin = one(local, ORIGINS)
    offset = one(local, OFFSETS)
    require(not (origin and offset), "ambiguous plane origin and relative offset")
    base = _pair(datum, unit) if datum else None
    if offset:
        require(base, "relative plane offset requires a common origin")
        point = tuple(map(_sum, base, _pair(offset, unit)))
    else:
        point = _pair(origin, unit) if origin else base
    return point, base, offset or origin or datum


def _rectangle(token, unit, base=None):
    text = token.value
    size = re.fullmatch(r"([+\-.\d].*?)\s*[x×]\s*(.+)", text, re.I)
    if size:
        width, depth = _span(token, *size.groups(), unit)
        require(width > 0 and depth > 0, "invalid bound dimensions")
        if base is None:
            return None, None, width, depth
        return *base, _sum(base[0], width), _sum(base[1], depth)
    ranges = re.fullmatch(r"x\s*[:=]?\s*(.+?)\s*(?:\.\.|to)\s*(.+?)\s*[,;]\s*"
                          r"y\s*[:=]?\s*(.+?)\s*(?:\.\.|to)\s*(.+)", text, re.I)
    if ranges:
        west, east = _span(token, ranges[1], ranges[2], unit)
        south, north = _span(token, ranges[3], ranges[4], unit)
    else:
        corners = re.fullmatch(r"(.+?)\s*(?:to|through|\.\.|→|–| - )\s*(.+)", text, re.I)
        require(corners, "specify rectangular bounds as southwest to northeast at " + token.locator)
        trailing = re.fullmatch(r"[\[(][^()\[\]]+[\])]\s*(\w+)", corners[2])
        west, south = _pair(token.part(corners[1]), trailing[1] if trailing else unit)
        east, north = _pair(token.part(corners[2]), unit)
    require(west < east and south < north, "reversed or empty bounds at " + token.locator)
    return west, south, east, north


def _site_bounds(entries, unit, base):
    bounds = [token for name, token in entries if name in BOUNDS]
    span, rise = (one(entries, EXTENTS[axis]) for axis in ("width", "depth"))
    require(bool(span) == bool(rise), "incomplete parcel or roof dimensions")
    if span:
        bounds.append(cited(span.part(span.value + " x " + rise.value), rise))
    for token in bounds:
        yield token, _rectangle(token, unit, base)


def _check_space(entries, point, base, unit, field):
    width, depth = field["width_m"], field["depth_m"]
    if point:
        left, bottom = point
        right, top = _sum(left, width), _sum(bottom, depth)
    for token, (west, south, east, north) in _site_bounds(entries, unit, base):
        if west is None:
            require(not point, "locate parcel or roof bounds relative to the plane")
            inside = width <= east and depth <= north
        else:
            require(point, "plane origin required for coordinate bounds")
            inside = west <= left and south <= bottom and right <= east and top <= north
        require(inside, "plane outside parcel or usable roof bounds at " + token.locator)
    clearance = one(entries, CLEARANCE)
    margin = _length(clearance, unit) if clearance else 0.0
    require(margin >= 0, "negative obstruction clearance")
    obstacles = [token for name, token in entries if name in OBSTACLES]
    require(not clearance or obstacles, "locate obstructions for stated clearance")
    for token in obstacles:
        if token.key in ("none", "none present", "no obstructions"):
            require(len(obstacles) == 1, "contradictory obstruction declarations")
            continue
        west, south, east, north = _rectangle(token, unit)
        require(point and west is not None, "locate plane and obstruction corners")
        require(_sum(right, margin) <= west or _sum(top, margin) <= south or left >= _sum(east, margin)
                or bottom >= _sum(north, margin), "plane intersects obstruction or clearance at " + token.locator)


def _plane_condition(entries):
    status = one(entries, {"status", "condition"})
    require(not status or status.key in ("installed", "as built", "proposed", "declared"), "unknown survey status")
    as_built = any(not name and token.key in {"as built survey", "as built geometry"} for name, token in entries)
    installed = status and status.key in ("installed", "as built")
    require(not as_built or not status or installed, "contradictory survey status")
    return "installed" if installed or as_built else "declared"


def _plane(book, common, local):
    entries = common + local
    plane = one(entries, PLANES, required=True)
    subject = identifier(plane.value)
    axis = column(one(entries, OPTION))
    condition = _plane_condition(entries)
    require(not any(name in DATUM | AXES | UNITS for name, token in local), "place the common datum before plane sections")
    unit = _coordinate_unit(entries)
    point, base, origin = _origin(common, local, unit)
    if origin:
        coordinates = [token for name, token in entries if name in DATUM | ORIGINS | OFFSETS | UNITS | AXES]
        book.add(cited(origin, plane, *coordinates), "plane_origin", json.dumps(point, separators=(",", ":"), allow_nan=False),
                 condition, "plane", subject, axis)
    for name, token in entries:
        if name in SECTIONS:
            book.add(cited(token, plane), "roof_section", token.value, condition, "plane", subject, axis)
        if name in STUDY_ONLY:
            require(not re.search(r"\b(?:none|no|not|denied|revoked|pending|unsigned|draft)\b", token.value, re.I),
                    "missing affirmative study-only authority")
            book.add(cited(token, plane), "study_only_authority", token.value, "study_only", "plane", subject, axis)
    if not any(name in MEASUREMENTS for name, token in entries):
        require(not any(name in BOUNDS | OBSTACLES | CLEARANCE | set().union(*EXTENTS.values()) for name, token in entries),
                "survey dimensions required to check bounds")
        require(origin or any(name in SECTIONS for name, token in entries), "missing survey dimensions")
        return
    tokens = [token for name, token in entries if name in KNOWN]
    raw = Token("; ".join(token.text for token in tokens), plane.locator)
    normalized = _dimensions(entries)
    _check_space(entries, point, base, unit, json.loads(normalized))
    book.add(cited(raw, *tokens), "geometry", normalized, condition, "plane", subject, axis)


def survey(book, entries):
    entries = tuple(clause(name, token) for name, token in entries)
    validate_scope(entries, book.project)
    reject_unknown(book, entries, KNOWN, TITLES)
    starts = [index for index, (name, token) in enumerate(entries) if name in PLANES]
    require(starts, "missing plane identifier")
    common = entries[:starts[0]]
    require(not any(name in OFFSETS for name, token in common), "plane offset requires a named plane")
    for index, start in enumerate(starts):
        stop = starts[index + 1] if index + 1 < len(starts) else len(entries)
        try:
            _plane(book, common, entries[start:stop])
        except ValueError as error:
            book.issue(entries[start][1], "survey: " + str(error))


CHANGE_FIELDS = {"tilt": "tilt_deg", "tilt angle": "tilt_deg", "pitch": "pitch_m", "row pitch": "pitch_m",
                 "azimuth": "azimuth_deg", "elevation": "elevation_m", "mounting height": "elevation_m",
                 "wiring loss": "wiring_loss", "mismatch": "mismatch"}
CHANGE_PREFIX = re.compile(r"^(?:(?:authori[sz]ed|permitted|approved|allowed) changes?|geometry override)\s*[:=]\s*", re.I)
CHANGE_VERBS = r"set|change|adjust|increase|decrease|reduce|raise|lower|use|replace"
PLANE_PREFIX = r"(?:the )?(?:(?:roof |array )?plane\s+)?"
LOCK = re.compile(r"\b(?:locks?|locked|immutable|retain|keep|unchanged|preserve|prohibit\w*|no changes?|"
                  r"do not|does not|must not|shall not|may not|never|not (?:permitted|authori[sz]ed|allowed))\b", re.I)
DIRECTIVES = re.compile(r"[;\n]|\.(?=\s|$)|,\s*(?=(?:keep|retain|preserve|lock|do not|never|must not)\b)", re.I)
CHANGE = re.compile(
    r"(?:for\s+)?(?:(?:option|candidate|alternative)\s+)?(?P<option>[\w.-]+?)(?:\s+only)?(?:\s*[:,]\s*|\s+)"
    rf"(?:(?:may|shall|must|will|is authori[sz]ed to)\s+)?(?:(?P<verb>{CHANGE_VERBS})s?\s+)?"
    rf"(?:(?:on |for )?{PLANE_PREFIX}(?P<before>[\w.-]+)\s*[:,]?\s+)??"
    rf"(?:the )?(?P<field>{'|'.join(CHANGE_FIELDS)})"
    rf"(?:\s+(?:on|of|for)\s+{PLANE_PREFIX}(?P<after>[\w.-]+))?"
    r"(?:\s+from\s+(?P<prior>.+?))?\s*(?P<mode>to\b|by\b|=|:)\s*(?P<value>.+?)"
    rf"(?:\s+(?:on|for)\s+{PLANE_PREFIX}(?P<last>[\w.-]+))?(?:\s+only)?", re.I)


def _instruction(line, proof):
    text = CHANGE_PREFIX.sub("", line.strip())
    lock = LOCK.search(text)
    if not text:
        return None
    if lock and not re.search(rf"\b(?:{CHANGE_VERBS})s?\b.*\b(?:tilt|pitch)\b|"
                              r"\b(?:tilt|pitch)\b.*(?:\bto\b|\bby\b|[:=])", text[:lock.start()], re.I):
        return None
    match = CHANGE.fullmatch(text)
    if not match:
        material = re.search(r"\b(?:tilt|pitch)\b", text, re.I) and (
            CHANGE_PREFIX.match(line.strip()) or re.search(rf"\b(?:{CHANGE_VERBS})s?\b|\d", text, re.I))
        require(not material, f"unsupported tilt or pitch instruction '{text}' at {proof.source_id}:{proof.locator}; "
                "specify candidate, surveyed plane, to or by, value and unit")
        return None
    subjects = [match[name] for name in ("before", "after", "last") if match[name]]
    require(len(subjects) == 1, f"name one surveyed plane for '{text}' at {proof.source_id}:{proof.locator}")
    return match, identifier(subjects[0])


def _project_revision(line, proof, facts):
    target = re.fullmatch(r"revise project ([\w.-]+) (tilt|pitch) to (.+)", line.strip(), re.I)
    if not target:
        return False
    require(target[1] == proof.applicability, "revision project differs from signed scope")
    field = CHANGE_FIELDS[target[2].casefold()]
    value = DIMENSIONS[field][1](Token(target[3], proof.locator))
    planes = [fact for fact in facts if fact.field == "geometry" and fact.model_column == "project"]
    require(len({fact.applicability for fact in planes}) == 1 and
            all(json.loads(fact.normalized)[field] == value for fact in planes),
            "project revision requires one surveyed plane matching the signed target")
    return True


def _changes(facts):
    candidates = {(fact.source_id, fact.revision, fact.applicability, fact.normalized)
                  for fact in facts if fact.field == "candidate"}
    for proof in facts:
        if proof.field != "authorization":
            continue
        for line in DIRECTIVES.split(proof.normalized):
            if not candidates and _project_revision(line, proof, facts):
                continue
            instruction = _instruction(line, proof)
            if not instruction:
                continue
            match, plane = instruction
            option = identifier(match["option"])
            require((proof.source_id, proof.revision, proof.applicability, option) in candidates,
                    f"geometry change requires an exact signed candidate '{option}' at {proof.source_id}:{proof.locator}")
            yield ("candidate=" + option, plane), (proof, match)


def _lock_applies(line, axis, plane, planes):
    options = re.findall(r"\b(?:option|candidate|alternative)\s+([\w.-]+)", line, re.I)
    if options and axis.removeprefix("candidate=") not in options:
        return False
    subjects = set(re.findall(r"\bplane\s+(?!geometry\b|layout\b)([\w.-]+)", line, re.I))
    subjects.update(planes.intersection(re.findall(r"[\w.-]+", line)))
    return not subjects or plane in subjects


def _locked(proofs, axis, plane, field, planes):
    names = "|".join(name for name, attribute in CHANGE_FIELDS.items() if attribute == field)
    for proof in proofs:
        for line in DIRECTIVES.split(proof.normalized):
            if not LOCK.search(line) or not _lock_applies(line, axis, plane, planes):
                continue
            if re.search(r"\b(?:other|remaining|unmodified) (?:planes|fields|geometry)\b", line, re.I) and not re.search(rf"\b(?:{names})\b", line, re.I):
                continue
            if re.search(rf"\b(?:{names}|geometry|survey|everything|all fields|all planes)\b", line, re.I):
                return True
            if re.fullmatch(rf"(?:lock|keep|preserve|retain) (?:plane )?{re.escape(plane)}(?: unchanged)?", line.strip(), re.I):
                return True
    return False


def _changed_value(match, field, base, proof):
    parser = azimuth if field == "azimuth_deg" else DIMENSIONS[field][1]
    verb = (match["verb"] or "").casefold()
    relative = match["mode"].casefold() == "by"
    if match["prior"]:
        prior = match["prior"]
        start, end = NUMBER.fullmatch(prior), NUMBER.fullmatch(match["value"])
        if start and not start[2] and end:
            prior = prior + " " + end[2]
        require(parser(Token(prior, proof.locator)) == base, "geometry change contradicts surveyed starting value")
    value = parser(Token(match["value"], proof.locator))
    decreasing = verb in {"reduce", "decrease", "lower"}
    increasing = verb in {"increase", "raise"}
    if relative:
        require(verb in {"adjust", "change"} or increasing or decreasing, "ambiguous relative geometry change")
        require(not (increasing or decreasing) or value >= 0, "contradictory relative change sign")
        value = _sum(base, -value if decreasing else value)
    require(not decreasing or value < base, "expected a geometry decrease")
    require(not increasing or value > base, "expected a geometry increase")
    return value


def _derived(facts, axis, plane, instructions):
    bases = sorted((fact for fact in facts if fact.field == "geometry" and fact.model_column == "project"
                    and fact.applicability == plane), key=lambda fact: fact.fact_id)
    source = instructions[0][0]
    require(len({fact.normalized for fact in bases}) == 1,
            f"require one surveyed geometry for plane {plane} at {source.source_id}:{source.locator}")
    original = json.loads(bases[0].normalized)
    require(type(original) is dict and geometry(original) == bases[0].normalized, "expected canonical survey geometry")
    proofs = sorted({proof for proof, match in instructions}, key=lambda fact: fact.fact_id)
    restrictions = [fact for fact in facts if fact.field == "authorization" and fact.applicability == proofs[0].applicability]
    planes = {fact.applicability for fact in facts if fact.field == "geometry" and fact.model_column == "project"}
    changes = {}
    for proof, match in instructions:
        field = CHANGE_FIELDS[match["field"].casefold()]
        require(not _locked(restrictions, axis, plane, field, planes),
                f"locked geometry change for {axis}/{plane} at {proof.source_id}:{proof.locator}")
        try:
            value = _changed_value(match, field, original[field], proof)
        except ValueError as error:
            raise ValueError(f"{error} at {proof.source_id}:{proof.locator}") from error
        require(changes.setdefault(field, value) == value, "conflicting changes for " + plane + " at " + proof.locator)
    normalized = geometry({**original, **changes})
    references = [Token(fact.fact_id, f"{fact.source_id}:{fact.revision}:{fact.locator}") for fact in bases + proofs]
    raw = "\n".join(proof.raw for proof in proofs)
    token = cited(Token(raw, proofs[0].locator), *references)
    identity = fingerprint("intake.geometry.override", axis, plane, normalized, tuple(item.value for item in references))
    return replace(bases[0], fact_id=identity, source_id=proofs[0].source_id, revision=proofs[0].revision,
                   locator=token.locator, raw=raw, normalized=normalized, condition="declared", model_column=axis)


def overrides(facts):
    facts = tuple(facts)
    groups = defaultdict(list)
    for scope, instruction in _changes(facts):
        groups[scope].append(instruction)
    if not groups:
        return
    require(len({fact.applicability for fact in facts if fact.field == "authorization"}) == 1,
            "ambiguous project for signed geometry change")
    for (axis, plane), instructions in sorted(groups.items()):
        derived = _derived(facts, axis, plane, instructions)
        existing = [fact for fact in facts if fact.field == "geometry" and fact.model_column == axis
                    and fact.applicability == plane]
        require(all(fact.normalized == derived.normalized for fact in existing),
                "option geometry differs from signed change for " + axis + "/" + plane)
        yield derived
