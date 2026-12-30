"""Translate measured plane-local survey dimensions to canonical field evidence."""

from collections import defaultdict
from dataclasses import replace
from decimal import Decimal
import json
import re

from ..domain import fingerprint, require
from .sheets import (
    OPTION, PROJECT, PROVENANCE, USE_LIST, column, degrees, fraction, identifier, metres, one, reject_unknown,
    validate_scope,
)
from .tokens import NUMBER, Token, cited, measurement, scaled


TITLES = {"field survey", "survey", "roof survey", "site survey", "layout survey", "as built survey",
          "plane survey", "survey sheet", "array survey", "ground survey", "geometry survey", "plane geometry",
          "measured survey", "as built geometry", "roof geometry", "survey geometry", "field geometry",
          "section survey", "roof section survey", "roof layout", "ground layout", "layout", "site design conditions"}
PLANES = {"plane", "plane id", "roof plane", "array plane", "plane name", "array plane id", "roof plane id",
          "face", "roof face", "section"}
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
LAYOUT = {"field rows", "active planes", "shading model", "layout prose", "section variation", "table assignment"}
KNOWN = FAMILY | PLANES | SECTIONS | ORIGINS | SPATIAL | OPTION | {"status", "condition"} | STUDY_ONLY | MEASUREMENTS | LAYOUT
EQUIPMENT_TITLES = {prefix + title for prefix in ("", "installed ", "as built ", "proposed ")
                    for title in ("equipment", "equipment list", "equipment declaration", "equipment schedule",
                                  "equipment models", "equipment specification", "equipment inventory", "equipment summary")}
EQUIPMENT_TITLES.update({"installed summary", "proposed summary"})
MODELS = {prefix + label: role for prefix in ("", "installed ", "proposed ", "as built ")
          for role in ("module", "inverter") for label in (role, role + " model", "pv " + role, "pv " + role + " model")}
MODELS.update({"panel model": "module", "installed panel model": "module", "proposed panel model": "module"})
EQUIPMENT = set(MODELS) | OPTION | {"status", "condition", "equipment status"}

_NUM = r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)"
_CELSIUS = r"(?:°\s*C|degC|degrees? (?:C|Celsius)|C)"
_RANGE = re.compile(rf"(?:design )?cell temperature (?:range|envelope|ranges?)\s*(?:is |of |from )?"
                    rf"({_NUM})\s*({_CELSIUS})?\s*(?:to|through|–|—|\.\.)\s*({_NUM})\s*({_CELSIUS})?", re.I)
_LIMIT_NAME = (r"(?:the )?(?:(?:design |cell )?(cold|hot|min(?:imum)?|max(?:imum)?) (?:design )?(?:cell )?"
               r"(?:temperature|condition)|cell temperature (minimum|maximum))")
_LIMIT = re.compile(rf"{_LIMIT_NAME}\s*(?:is |of |at |: )?({_NUM})\s*{_CELSIUS}", re.I)
_THERMAL = re.compile(rf"\b(?:cell temperature|cold design|hot design|design (?:cold|hot)|{_LIMIT_NAME})\b", re.I)


def _temperatures(text):
    text = text.replace("−", "-")
    text = re.sub(r"^use (?:a )?((?:cold|hot) condition .+) for (?:the )?design cell temperature$", r"\1", text, flags=re.I)
    if pair := _RANGE.fullmatch(text):
        require(pair[2] or pair[4], "missing_unit for design cell temperature")
        return [("cell_min_temperature", scaled(pair[1], "1")), ("cell_max_temperature", scaled(pair[3], "1"))]
    values = []
    for part in re.split(r",\s*(?:and )?|\s+and\s+", text, flags=re.I):
        match = _LIMIT.fullmatch(part)
        if not match:
            return ()
        cold = (match[1] or match[2]).casefold().startswith(("cold", "min"))
        values.append(("cell_min_temperature" if cold else "cell_max_temperature", scaled(match[3], "1")))
    return values


def design_temperatures(book, entries):
    """Keep the module field scope, with the project as the design limit's subject."""
    remaining = []
    limits = {}
    for name, token in entries:
        text = ((name if name != "layout prose" else "") + " " + token.value).strip()
        if name in PROVENANCE or not _THERMAL.search(text):
            remaining.append((name, token))
            continue
        for part in re.split(r"\.\s+", text):
            values = _temperatures(part)
            require(values, "specify design cell temperatures in degC at " + token.locator)
            for field, value in values:
                require(limits.setdefault(field, value) == value, "conflicting " + field + " at " + token.locator)
                require(value > -273.15, "invalid design cell temperature at " + token.locator)
                book.add(token, field, value, "declared", "module", book.project, "project")
    if len(limits) == 2:
        require(limits["cell_min_temperature"] < limits["cell_max_temperature"], "reversed design cell temperature range")
    return tuple(remaining)


_WORDS = "one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen twenty"
_COUNTS = {word: str(index) for index, word in enumerate(_WORDS.split(), 1)}
_COUNT = r"(?:\d+|" + "|".join(_COUNTS) + ")"
_DISTANCE = r"(?:mm|cm|km|ft|m|metres?|meters?)"
_VALUE = rf"{_NUM}\s*(?:{_DISTANCE}|°|degrees?|deg|percent|%|fraction)"
_MEASURE = "|".join(sorted(MEASUREMENTS - set().union(*COUNTS.values()), key=len, reverse=True))
_MEASURED = re.compile(rf"(?:the )?({_MEASURE})\s*(?:(?:is|of|at|equals|=|:)\s*)?({_VALUE})(?!\w)", re.I)
_LEADING = re.compile(rf"({_VALUE})\s+({_MEASURE})\b", re.I)
_SIZES = re.compile(rf"(?:(modules?|panels?|plane|field|array|usable area|footprint)(?: dimensions?| size)? "
                    rf"(?:(?:are|is|measure[s]?|of) )?)?({_NUM})\s*({_DISTANCE})?(?: (wide|long))?\s*"
                    rf"(?:x|×|by)\s*({_NUM})\s*({_DISTANCE})(?: (deep|long|wide))?\b", re.I)
_FAMILY = re.compile(r"(?:the )?(?:(?:proposed|installed|as[ -]built) )?"
                     r"(fixed(?:[ -]tilt)? ground(?:[ -]mount(?:ed)?)?|ground[ -]mounted fixed[ -]tilt|"
                     r"(?:C&I|commercial) roof(?:top)?|rooftop)(?: (?:layout|survey|array|plant|system|design))?\b", re.I)
_ROWS = re.compile(rf"({_COUNT})[ -](?:(?:physical|array|table|ground|module) )?"
                   r"(rows?|up|across|columns?|modules? (?:high|across))\b(?: of tables)?", re.I)
_FACES = re.compile(rf"(?:(?:the )?(?:roof|array|layout) (?:has|includes|comprises) )?({_COUNT}) "
                    r"(?:active )?(?:roof )?(?:faces|planes|sections)\b", re.I)
_FACE_ID = r"(?:roof )?(?:face|plane|section) ([\w.-]+)"
_VARIATION = re.compile(rf"only {_FACE_ID} (?:varies|changes|may vary) (?:between|across) "
                        rf"(?:the )?(?:options|alternatives|candidates),? (?:while|and|but) {_FACE_ID} "
                        r"(?:remains|stays|is) (?:fixed|unchanged|locked)", re.I)
_MODEL = re.compile(r"(?:(?:(?:the )?shading model is |(?:use|using|model(?:led|ed)? (?:as|with)) (?:the |an )?))?"
                    r"unlimited[ -]rows?(?: (?:shading|shade))?(?: model| assumption)?\b", re.I)
_PLANE = re.compile(r"(?:the )?(?:roof |array )?(?:plane|face|section)\s+([\w][\w.-]*)\b", re.I)
_JOIN = re.compile(r"(?:\s*[,;:]\s*|\s+)(?:and |with |has |is |uses? |consists of |at |each |are |of |for |the |by |x |× |on |a |an |this |from |enough for )*", re.I)
_LENGTH = rf"{_NUM}\s*{_DISTANCE}"
_ORIGIN = rf"({_LENGTH}\s*,\s*{_LENGTH})"
_MODULE_SIZE = re.compile(rf"(?:each )?(?:module|panel) (?:is|measures) ({_LENGTH}) (?:wide|in width) and "
                          rf"({_LENGTH}) (?:long|in length)", re.I)
_PAD = re.compile(rf"(?:the )?(?:field|pad|area|array) is ({_LENGTH}) wide and ({_LENGTH}) deep", re.I)
_ORIENTATION = re.compile(rf"(?:roof section ([\w.-]+) on )?plane ([\w.-]+) faces (east|west) at "
                          rf"an azimuth of ({_VALUE})", re.I)


def _distance(value):
    return re.sub(r"met(?:er|re)s?\b", "m", value, flags=re.I)


def _measured_part(text):
    if match := _MODULE_SIZE.match(text):
        return match, [("module width", _distance(match[1])), ("module length", _distance(match[2]))]
    if match := _PAD.match(text):
        return match, [("width", _distance(match[1])), ("depth", _distance(match[2]))]
    if match := _ORIENTATION.match(text):
        angle = float(NUMBER.fullmatch(match[4])[1])
        if not (angle < 0 if match[3].casefold() == "east" else angle > 0):
            return None, ()
        entries = [("plane", match[2]), ("azimuth", match[4])]
        if match[1]:
            entries.append(("roof section", match[1]))
        return match, entries
    if match := re.match(rf"(?:its |(?:the )?(?:site |plane )?)origin (?:is |at ){_ORIGIN}(?: at the (?:south|north|east|west) fence)?", text, re.I):
        return match, [("origin", match[1])]
    if match := re.fullmatch(rf"use {_ORIGIN} for (?:the )?site origin", text, re.I):
        return match, [("site origin", match[1])]
    if match := re.match(rf"({_COUNT}) rows? of ({_COUNT}) columns?\b", text, re.I):
        return match, [("rows", match[1]), ("columns", match[2])]
    if match := re.match(rf"({_COUNT}) tables?\b", text, re.I):
        return match, [("field rows", match[1])]
    return None, ()


def _layout_part(text):
    match, items = _measured_part(text)
    if match:
        return match, items
    if match := _FAMILY.match(text):
        family = "commercial roof" if "roof" in match[1].casefold() else "fixed ground"
        return match, [("family", family)]
    if match := _FACES.match(text):
        return match, [("active planes", match[1])]
    if match := _VARIATION.fullmatch(text):
        return match, [("section variation", match[0])]
    if match := _SIZES.match(text):
        module = (match[1] or "").casefold().startswith(("module", "panel"))
        names = ("module width", "module length") if module else ("width", "depth")
        if match[4] == "long" or match[7] == "wide":
            names = names[::-1]
        return match, [(names[0], _distance(match[2] + " " + (match[3] or match[6]))),
                       (names[1], _distance(match[5] + " " + match[6]))]
    if match := _ROWS.match(text):
        kind = match[2].casefold()
        name = "field rows" if kind in {"row", "rows"} else "rows" if kind.endswith(("up", "high")) else "columns"
        return match, [(name, match[1])]
    if match := _MEASURED.match(text):
        return match, [(match[1].casefold(), _distance(match[2]))]
    if match := _LEADING.match(text):
        return match, [(match[2].casefold(), _distance(match[1]))]
    if match := _MODEL.match(text):
        return match, [("shading model", "unlimited rows")]
    if match := _PLANE.match(text):
        return match, [("plane", match[1])]
    return None, ()


def _layout(text, token):
    text = re.sub(r"^(?:we (?:have|set|recorded|measured)|there (?:is|are)|it has|our(?: standard)?|both (?:faces|planes) have) (?:an? )?", "", text, flags=re.I)
    text = re.sub(r"^(?:use|model|allow) (?:an? )?(?=(?:dc |wiring |mismatch|[\d.]+\s*(?:m\b|%)(?!\s*,)))", "", text, flags=re.I)
    text = re.sub(r"\b(?:lower edge elevation|clear width)\b", lambda match: "width" if "width" in match[0].lower() else "elevation", text, flags=re.I)
    text = re.sub(rf"^({_LENGTH}) of elevation$", r"\1 elevation", text, flags=re.I)
    text = re.sub(r" on both (?:planes|faces)$", "", text, flags=re.I)
    result = []
    while text:
        match, items = _layout_part(text)
        if not match:
            return ()
        for name, value in items:
            if name in {"active planes", "field rows", "rows", "columns"}:
                value = _COUNTS.get(value.casefold(), value)
            result.append((name, cited(token.part(value), token)))
        text = text[match.end():]
        if text:
            join = _JOIN.match(text)
            if not join or join.end() == len(text):
                return ()
            text = text[join.end():]
    return result


_SUBJECT = r"(?:(?:the )?(?:roof )?(?:section|plane|face)\s+[\w.-]+|(?:the )?(?:entire|whole) (?:study|comparison))"
_ACTIVITY = (r"(?:sensitivity(?:[ -](?:study|studies|analysis|simulation|comparison|runs?))?|"
             r"analysis|simulation|modelling|modeling|study|comparison)(?:[ -]only)?")
_GRANT = r"(?:authori[sz]ed|permitted|approved|allowed|granted|cleared)"
_PERMISSION = re.compile(
    rf"(?:(?:for |on )?{_SUBJECT}\s*[:,]?\s+)?(?:the |a )?(?:"
    rf"(?:is |are )?{_GRANT} (?:for |to )?(?:a |the )?{_ACTIVITY}|"
    rf"{_ACTIVITY}(?: (?:permission|authority))?(?: (?:on|for|of) {_SUBJECT})? (?:is |are )?{_GRANT}"
    rf"(?: for (?:a |the )?{_ACTIVITY})?|"
    rf"(?:(?:we|i|the owner) )?(?:hereby )?(?:permit|allow|authori[sz]e|approve) (?:a |the )?{_ACTIVITY}|"
    rf"may be (?:modelled|modeled|simulated|studied|used|included) (?:for |in )?(?:a |the )?{_ACTIVITY})"
    rf"(?: (?:on|for|of|in) {_SUBJECT})?(?: only)?", re.I)
_WAIT = r"(?:(?:pending|until|before|without) (?:a |the )?(?:full |signed |final )?structural (?:survey|review|approval|clearance|sign.off)(?: is (?:complete|received))?)"
_RESTRICTION = re.compile(
    rf"(?:{_WAIT},? )?(?:(?:no|do not|never) {USE_LIST}(?: (?:is |are )?(?:permitted|allowed|authori[sz]ed))?|"
    rf"{USE_LIST} (?:is |are |remain[s]? )?(?:prohibited|forbidden|withheld|restricted|on hold|blocked|"
    rf"not (?:permitted|allowed|authori[sz]ed|approved)))(?: {_WAIT})?", re.I)
_SIGNATURE = {"signed by", "signature", "approved by", "issued by"}
_DENIED = re.compile(r"\b(?:draft|unsigned|denied|revoked|refused|withdrawn|rejected|unapproved|superseded|"
                     r"not signed|not approved|not granted|not issued|not permitted|not authori[sz]ed|not allowed|"
                     r"(?:simulation|analysis|study|launch) (?:is )?(?:prohibited|forbidden|blocked))\b", re.I)


def _permission_parts(text):
    if re.fullmatch(r"(?:we |i )?authori[sz]e sensitivity studies and simulation on section [\w.-]+(?: for this design)?", text, re.I):
        return [("permission", text)]
    if re.fullmatch(r"(?:the )?(?:proposed )?loads are suitable for analysis only|" + _WAIT + r"|"
                    r"this permission includes comparison with (?:the )?unchanged section [\w.-]+|"
                    r"do not recommend (?:either|any) option, authori[sz]e construction or issue a quotation|"
                    r"(?:the )?restrictions apply to (?:the )?entire study(?:, including the reference layout)?", text, re.I):
        return [("restriction", text)]
    if _RESTRICTION.fullmatch(text):
        return [("restriction", text)]
    parts = re.split(r"\s*(?:,? (?:but|while) |, (?=no |do not ))", text, maxsplit=1, flags=re.I)
    if not _PERMISSION.fullmatch(parts[0]) or not re.search(r"\b(?:only|sensitivity)\b", parts[0], re.I):
        return ()
    if len(parts) == 2 and not _RESTRICTION.fullmatch(parts[1]):
        return ()
    return list(zip(("permission", "restriction"), parts))


def _survey_entries(entries):
    for name, token in entries:
        if name in PROVENANCE | _SIGNATURE | STUDY_ONLY or not name and token.key in TITLES:
            yield name, token
            continue
        text = token.value if name in {"layout prose", "layout", "geometry", "restrictions", "permission"} else (
            name + " " + token.value).strip()
        if re.fullmatch(r"(?:the )?(?:last|first) table carries strings [\w.-]+ through [\w.-]+", text, re.I):
            yield "table assignment", token
        elif parts := _permission_parts(text):
            for kind, part in parts:
                yield kind, cited(token.part(part), token)
        elif name in {"permission", "restriction"}:
            raise ValueError("unrecognized survey permission or restriction at " + token.locator)
        elif name in set().union(*COUNTS.values()) | {"field rows", "row count"}:
            yield ("field rows" if name == "row count" else name), cited(token.part(_COUNTS.get(token.key, token.value)), token)
        elif name in SECTIONS | OPTION | SPATIAL | ORIGINS | FAMILY:
            yield name, token
        elif parsed := _layout(text, token):
            shared = re.search(r"^(?:both (?:faces|planes) have|each module )| on both (?:planes|faces)$", text, re.I)
            for field, value in parsed:
                yield ("shared " + field if shared else field), value
        elif name == "layout prose":
            yield "unrecognized layout", token
        else:
            yield clause(name, token)


def _study_scope(token, current, sections, project):
    subjects = re.findall(r"\b(?:section|plane|face)\s+([\w.-]+)", token.value, re.I)
    whole = re.search(r"\b(?:whole|entire) (?:study|comparison)\b", token.value, re.I)
    require(len(subjects) + bool(whole) <= 1, "ambiguous study-only permission at " + token.locator)
    if whole:
        return project
    if subjects:
        return sections.get(subjects[0], identifier(subjects[0]))
    require(current, "specify a plane or the whole study at " + token.locator)
    return identifier(current.value)


def _permissions(book, entries):
    grants = [token for name, token in entries if name in STUDY_ONLY | {"permission"}]
    holds = [token for name, token in entries if name == "restriction"]
    if not grants:
        return entries
    signer = one(entries, _SIGNATURE)
    require(signer and signer.key not in {"none", "no", "unknown", "pending", "tbd", "tbc", "n/a"},
            "unsigned study-only permission at " + grants[0].locator)
    sections = {}
    current = None
    for name, token in entries:
        require(name == "restriction" or not _DENIED.search(token.value),
                "unissued or denied study-only permission at " + token.locator)
        if name in PLANES:
            current = token
        if name in SECTIONS and current:
            require(sections.setdefault(token.value, current.value) == current.value, "ambiguous roof section")
    current = None
    for name, token in entries:
        if name in PLANES or name in SECTIONS and token.value not in sections:
            current = token
        if name not in STUDY_ONLY | {"permission"}:
            continue
        if name in STUDY_ONLY:
            require(_PERMISSION.fullmatch(token.value) or re.fullmatch(_GRANT, token.value, re.I),
                    "missing affirmative study-only authority at " + token.locator)
        subject = _study_scope(token, current, sections, book.project)
        proof = cited(token, signer, one(entries, PROJECT), current if subject != book.project else None, *holds)
        book.add(proof, "study_only_authority", "; ".join(item.value for item in (token, *holds)),
                 "study_only", "plane", subject, column(one(entries, OPTION)))
    return tuple((name, token) for name, token in entries if name not in STUDY_ONLY | _SIGNATURE | {"permission", "restriction"})


def equipment_title(token):
    return token.key in EQUIPMENT_TITLES


def clause(name, token):
    if name or token.key in TITLES or equipment_title(token):
        return name, token
    text = token.value
    if _THERMAL.search(text) or _permission_parts(text) or _layout(text, token):
        return "layout prose", token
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
             "ci roof": "ci_roof", "c&i roof": "ci_roof", "commercial roof": "ci_roof", "rooftop": "ci_roof",
             "c&i rooftop": "ci_roof", "commercial rooftop": "ci_roof"}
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
    if not any(name in MEASUREMENTS for name, token in entries):
        require(not any(name in BOUNDS | OBSTACLES | CLEARANCE | set().union(*EXTENTS.values()) for name, token in entries),
                "survey dimensions required to check bounds")
        permission = any(fact.field == "study_only_authority" and fact.applicability in {subject, book.project}
                         for fact in book.facts)
        require(origin or permission or any(name in SECTIONS for name, token in entries), "missing survey dimensions")
        return
    tokens = [token for name, token in entries if name in KNOWN]
    raw = Token("; ".join(token.text for token in tokens), plane.locator)
    normalized = _dimensions(entries)
    field = json.loads(normalized)
    _check_space(entries, point, base, unit, field)
    if rows := one(entries, {"field rows"}):
        count = measurement("local_quantity", rows.value, ())
        require(count > 0, "invalid field row count")
        quantity = count * field["rows"] * field["columns"]
        book.add(cited(rows, plane, *tokens), "local_quantity", quantity, condition, "plane", subject, axis)
    book.add(cited(raw, *tokens), "geometry", normalized, condition, "plane", subject, axis)


def _variable_plane(note, aliases):
    changing, fixed = (aliases.get(name, set()) for name in note.groups())
    require(len(changing) == len(fixed) == 1 and changing != fixed,
            "identify distinct surveyed sections for the variable and fixed planes")
    return next(iter(changing))


def _check_variation(entries):
    note = one(entries, {"section variation"})
    if not note:
        return
    match = _VARIATION.fullmatch(note.value)
    require(match, "unknown section variation at " + note.locator)
    aliases = defaultdict(set)
    current = None
    for name, token in entries:
        if name in PLANES:
            current = token.value
            aliases[current].add(current)
        if name in SECTIONS and current:
            aliases[token.value].add(current)
    _variable_plane(match, aliases)


def survey(book, entries):
    entries = tuple(entries)
    validate_scope(entries, book.project)
    entries = tuple(_survey_entries(design_temperatures(book, entries)))
    shared = {"shared " + name: name for name in MEASUREMENTS}
    common = [(shared[name], token) for name, token in entries if name in shared]
    entries = tuple(common + [entry for entry in entries if entry[0] not in shared])
    entries = _permissions(book, entries)
    reject_unknown(book, entries, KNOWN, TITLES)
    _check_variation(entries)
    if model := one(entries, {"shading model"}):
        require(_MODEL.fullmatch(model.value), "unsupported shading model at " + model.locator)
    starts = [index for index, (name, token) in enumerate(entries) if name in PLANES]
    if count := one(entries, {"active planes"}):
        require(count.value.isdecimal() and int(count.value) == len({entries[index][1].value for index in starts}),
                "active plane count differs from survey at " + count.locator)
    if not starts and not any(name in MEASUREMENTS | SPATIAL | FAMILY for name, token in entries) and any(
            fact.field in {"study_only_authority", "cell_min_temperature", "cell_max_temperature"} for fact in book.facts):
        return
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
                 "wiring loss": "wiring_loss", "dc wiring loss": "wiring_loss", "mismatch": "mismatch",
                 "mismatch loss": "mismatch", "row spacing": "pitch_m", "slope": "tilt_deg"}
_CHANGE_FIELD = "|".join(sorted(CHANGE_FIELDS, key=len, reverse=True))
CHANGE_PREFIX = re.compile(r"^(?:(?:authori[sz]ed|permitted|approved|allowed) changes?|geometry override)\s*[:=]\s*", re.I)
CHANGE_VERBS = r"set|change|adjust|increase|decrease|reduce|raise|lower|use|replace"
PLANE_PREFIX = r"(?:the )?(?:(?:roof |array )?(?:plane|section|face)\s+)?"
LOCK = re.compile(r"\b(?:locks?|locked|immutable|retains?|retained|keeps?|unchanged|preserves?|preserved|"
                  r"(?:remain[s]?|is|are|stay[s]?) fixed|prohibit\w*|no changes?|"
                  r"do not|does not|must not|shall not|may not|never|not (?:permitted|authori[sz]ed|allowed))\b", re.I)
DIRECTIVES = re.compile(r"[;\n]|\.(?=\s|$)|(?:,\s*(?:and )?|\s+(?:and|but|while)\s+)"
                        r"(?=(?:keep|retain|preserve|lock|do not|never|must not|leav(?:e|ing))\b)", re.I)
_NEXT_CHANGE = re.compile(rf"(?:,\s*(?:and )?|\s+and\s+)(?=(?:(?:{CHANGE_VERBS})s? )?(?:the )?"
                          rf"(?:{_CHANGE_FIELD})\s*(?:to\b|by\b|from\b|on\b|of\b|[:=]|[+-]?\d))", re.I)
_CANDIDATE = re.compile(r"(?:for\s+)?(?:(?:option|candidate|alternative)\s+)?([\w.-]+?)(?:\s+only)?(?:\s*[:,]\s*|\s+|$)", re.I)
_FOOTPRINT = re.compile(r"(?:the )?active footprint for (?P<option>[\w.-]+) (?:then )?covers "
                        rf"(?P<count>{_COUNT}) rows? over a depth of (?P<value>{_NUM}\s*{_DISTANCE})", re.I)
CHANGE = re.compile(
    r"(?:for\s+)?(?:(?:option|candidate|alternative)\s+)?(?P<option>[\w.-]+?)(?:\s+only)?(?:\s*[:,]\s*|\s+)"
    rf"(?:(?:may|shall|must|will|is authori[sz]ed to)\s+)?(?:(?P<verb>{CHANGE_VERBS})s?\s+)?(?:only )?"
    rf"(?:(?:on |for )?{PLANE_PREFIX}(?P<before>[\w.-]+)(?: only)?\s*[:,]?\s+)??"
    rf"(?:the )?(?P<field>{_CHANGE_FIELD})"
    rf"(?:\s+(?:on|of|for)\s+{PLANE_PREFIX}(?P<after>[\w.-]+))?"
    r"(?:\s+from\s+(?P<prior>.+?)(?=\s+to\b))?\s*(?P<mode>to\b|by\b|at\b|is\b|=|:|(?=[+-]?\d))\s*(?P<value>.+?)"
    rf"(?:\s+(?:on|for)\s+{PLANE_PREFIX}(?P<last>[\w.-]+))?(?:\s+only)?", re.I)


def _instruction(line, proof, implicit=None):
    text = CHANGE_PREFIX.sub("", line.strip())
    if footprint := _FOOTPRINT.fullmatch(text):
        require(implicit, "identify one surveyed plane for the active footprint at " + proof.locator)
        return footprint, implicit
    lock = LOCK.search(text)
    if not text:
        return None
    if _FAMILY.match(text) and _layout(text, Token(text, proof.locator)):
        return None
    if lock and not re.search(rf"\b(?:{CHANGE_VERBS})s?\b.*\b(?:tilt|pitch)\b|"
                              r"\b(?:tilt|pitch)\b.*(?:\bto\b|\bby\b|[:=])", text[:lock.start()], re.I):
        return None
    match = CHANGE.fullmatch(text)
    if not match:
        material = re.search(rf"\b(?:{_CHANGE_FIELD})\b", text, re.I) and (
            CHANGE_PREFIX.match(line.strip()) or re.search(rf"\b(?:{CHANGE_VERBS})s?\b|\d", text, re.I))
        require(not material, f"unsupported tilt or pitch instruction '{text}' at {proof.source_id}:{proof.locator}; "
                "specify candidate, surveyed plane, to or by, value and unit")
        return None
    subjects = [match[name] for name in ("before", "after", "last") if match[name]]
    require(len(subjects) == 1 or not subjects and implicit,
            f"name one surveyed plane for '{text}' at {proof.source_id}:{proof.locator}")
    return match, identifier(subjects[0]) if subjects else implicit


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


def _plane_names(facts):
    aliases = defaultdict(set)
    for fact in facts:
        if fact.model_column != "project":
            continue
        if fact.field == "geometry":
            aliases[fact.applicability].add(fact.applicability)
        if fact.field == "roof_section":
            aliases[fact.normalized].add(fact.applicability)
    return aliases


def _directives(proof, candidates):
    option = None
    for line in DIRECTIVES.split(proof.normalized):
        text = CHANGE_PREFIX.sub("", line.strip())
        if not text:
            continue
        prefix = _CANDIDATE.match(text)
        explicit = prefix and prefix[1] in candidates
        if explicit:
            option = prefix[1]
            text = text[prefix.end():].strip()
            if text.startswith("(") and text.endswith(")"):
                text = text[1:-1].strip()
        elif re.match(r"(?:for )?(?:option|candidate|alternative)\b", text, re.I):
            option = None
        if not option or LOCK.search(text):
            yield line, None, False
            continue
        text = re.sub(r"^(?:also |then )", "", text, flags=re.I)
        text = re.sub(rf"^(?:on |for )?((?:roof )?(?:plane|section|face) [\w.-]+)(?: only)?,? ((?:{CHANGE_VERBS})s?) ",
                      r"\2 \1 ", text, flags=re.I)
        if not explicit and not re.match(rf"(?:{CHANGE_VERBS}|{_CHANGE_FIELD}|on |for |section |plane |face )\b", text, re.I):
            option = None
            yield line, None, False
            continue
        for index, part in enumerate(_NEXT_CHANGE.split(text)):
            if part:
                yield option + ": " + part, option, bool(explicit and not index)


def _changes(facts):
    candidates = defaultdict(set)
    for fact in facts:
        if fact.field == "candidate":
            candidates[fact.source_id, fact.revision, fact.applicability].add(fact.normalized)
    aliases = _plane_names(facts)
    planes = {fact.applicability for fact in facts if fact.field == "geometry" and fact.model_column == "project"}
    single = next(iter(planes)) if len(planes) == 1 else None
    for proof in facts:
        if proof.field != "authorization":
            continue
        signed = candidates.get((proof.source_id, proof.revision, proof.applicability), set())
        current = None
        for line, context, reset in _directives(proof, signed):
            if not candidates and _project_revision(line, proof, facts):
                continue
            if reset or not context:
                current = None
            instruction = _instruction(line, proof, current or single)
            if not instruction:
                continue
            match, plane = instruction
            option = identifier(match["option"])
            require(option in signed,
                    f"geometry change requires an exact signed candidate '{option}' at {proof.source_id}:{proof.locator}")
            require(len(aliases[plane]) == 1, f"name one surveyed plane '{plane}' at {proof.source_id}:{proof.locator}")
            current = next(iter(aliases[plane]))
            yield ("candidate=" + option, current), (proof, match)


def _lock_applies(line, axis, plane, aliases, candidates):
    options = re.findall(r"\b(?:option|candidate|alternative)\s+([\w.-]+)", line, re.I)
    prefix = _CANDIDATE.match(line.strip())
    if prefix and prefix[1] in candidates:
        options.append(prefix[1])
    if options and axis.removeprefix("candidate=") not in options:
        return False
    subjects = set(re.findall(r"\b(?:plane|section|face)\s+(?!geometry\b|layout\b)([\w.-]+)", line, re.I))
    subjects.update(name for name in re.findall(r"[\w.-]+", line) if name in aliases and not name.isdecimal())
    return not subjects or any(plane in aliases.get(name, ()) for name in subjects)


def _restrictions(facts, project):
    candidates = {fact.normalized for fact in facts if fact.field == "candidate"}
    for fact in facts:
        if fact.field == "authorization" and fact.applicability == project:
            for sentence in re.split(r"[;\n]|\.(?=\s|$)", fact.normalized):
                prefix = _CANDIDATE.match(sentence.strip())
                for index, part in enumerate(DIRECTIVES.split(sentence)):
                    if index and prefix and prefix[1] in candidates and re.match(r"leav(?:e|ing)\b", part, re.I):
                        part = prefix[1] + ": " + part
                    yield part
        elif fact.field == "geometry" and fact.model_column == "project":
            yield from (part for part in fact.raw.split("; ") if _VARIATION.fullmatch(part))


def _locked(lines, axis, plane, field, aliases, candidates):
    names = "|".join(name for name, attribute in CHANGE_FIELDS.items() if attribute == field)
    if field == "depth_m":
        names = "depth|footprint|rows"
    for line in lines:
        if note := _VARIATION.fullmatch(line.strip()):
            if _variable_plane(note, aliases) != plane:
                return True
            continue
        if not LOCK.search(line) or not _lock_applies(line, axis, plane, aliases, candidates):
            continue
        if re.search(r"\b(?:other|remaining|unmodified) (?:planes|fields|geometry)\b", line, re.I) and not re.search(rf"\b(?:{names})\b", line, re.I):
            continue
        if re.search(rf"\b(?:{names}|geometry|survey|everything|all fields|all planes)\b", line, re.I):
            return True
        if re.search(r"\b(?:plane|face|section)\s+[\w.-]+\b", line, re.I) and not re.search(rf"\b(?:{_CHANGE_FIELD})\b", line, re.I):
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


def _footprint_depth(facts, axis, original, match, proof):
    rows = _COUNTS.get(match["count"].casefold(), match["count"])
    count = measurement("local_quantity", rows, ()) * original["columns"] * original["rows"]
    totals = {fact.normalized for fact in facts if fact.field == "total_quantity" and fact.model_column == axis
              and fact.applicability == proof.applicability and fact.condition == "declared"}
    require(original["family"] == "fixed_ground" and totals == {count},
            "active ground rows must match the signed candidate register")
    depth = metres(Token(match["value"], proof.locator))
    require(depth <= original["depth_m"], "active footprint extends beyond the survey")
    return depth


def _derived(facts, axis, plane, instructions):
    bases = sorted((fact for fact in facts if fact.field == "geometry" and fact.model_column == "project"
                    and fact.applicability == plane), key=lambda fact: fact.fact_id)
    source = instructions[0][0]
    require(len({fact.normalized for fact in bases}) == 1,
            f"require one surveyed geometry for plane {plane} at {source.source_id}:{source.locator}")
    original = json.loads(bases[0].normalized)
    require(type(original) is dict and geometry(original) == bases[0].normalized, "expected canonical survey geometry")
    proofs = sorted({proof for proof, match in instructions}, key=lambda fact: fact.fact_id)
    restrictions = tuple(_restrictions(facts, proofs[0].applicability))
    aliases = _plane_names(facts)
    candidates = {fact.normalized for fact in facts if fact.field == "candidate"}
    changes = {}
    for proof, match in instructions:
        field = "depth_m" if match.re is _FOOTPRINT else CHANGE_FIELDS[match["field"].casefold()]
        require(not _locked(restrictions, axis, plane, field, aliases, candidates),
                f"locked geometry change for {axis}/{plane} at {proof.source_id}:{proof.locator}")
        try:
            value = (_footprint_depth(facts, axis, original, match, proof) if field == "depth_m"
                     else _changed_value(match, field, original[field], proof))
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
