"""Source-located labelled sheets and delimited tables shared by loose document readers."""

import csv
from io import StringIO
import re

from ..domain import require
from .tokens import NUMBER, Token, cited, key, scaled


PROJECT = {"project", "project id", "project scope", "scope"}
REVISION = {"revision", "rev", "document revision"}
OPTION = {"option", "option id", "candidate", "candidate id", "alternative"}
PROVENANCE = PROJECT | REVISION | {"document id", "date", "prepared by", "survey date", "source",
                                    "issuer", "issue date", "signed by", "signed on"}
IDENTITY = {
    "project code": "project", "project ref": "project", "project reference": "project",
    "project number": "project", "project no": "project", "project identifier": "project",
    "issuing authority": "issuer", "issuing organization": "issuer",
    "signed by": "signed by", "rev.": "revision", "doc id": "document id", "document number": "document id",
    "issued on": "issue date", "date of issue": "issue date", "revision id": "revision",
    "revision number": "revision", "site reference": "site", "site id": "site",
}
SUFFIXES = {
    "deg": "deg", "degrees": "deg", "m": "m", "mm": "mm", "cm": "cm", "km": "km", "ft": "ft",
    "mm2": "mm2", "mm²": "mm²", "pct": "%", "percent": "%", "fraction": "fraction",
    "w": "W", "kw": "kW", "mw": "MW", "wh": "Wh", "kwh": "kWh", "mwh": "MWh",
    "s": "s", "sec": "s", "seconds": "s", "min": "min", "minutes": "min", "h": "h", "hours": "h",
}
UNIT_SPELLINGS = {
    "degrees": "deg", "degree": "deg", "°": "deg", "mm²": "mm2", "percent": "%",
    "minutes": "min", "minute": "min", "mins": "min", "seconds": "s", "sec": "s",
    "hr": "h", "hour": "h", "hours": "h",
}
MONEY = re.compile(r"(.+?)_([A-Za-z]{3})(?:_(?:per_)?(yr|year|a|kwh|mwh|wh))?", re.I)
PRICE_NAMES = ("cost", "capex", "opex", "rate", "tariff", "tolerance", "price", "import", "export")
LISTS = {"options", "candidates", "authorized options", "approved options", "alternatives", "study only planes",
         "sensitivity only planes", "locked fields", "immutable items"}
ORIGINS = {"origin", "plane origin", "site origin", "coordinates"}
LEGENDS = {"channel legend", "weather channels", "weather legend", "weather columns", "channel mapping"}
CONVENTION_NAMES = {"interval convention", "timestamp convention", "timestamps", "timestamp", "time convention"}
CAPTION = (r"(?:(?:local |utc )?interval start|timestamp|station (?:id|identifier|code)|"
           r"horizontal (?:global|diffuse)|(?:global|diffuse) horizontal|ghi|dhi|ambient|air temperature|wind)\b")
DATE_TEXT = (r"\b(?:(?:[a-z]+day|mon|tue|wed|thu|fri|sat|sun)\.?,\s+)?"
             r"(?:[a-z]{3,}\.?\s+\d{1,2}|\d{1,2}\s+[a-z]{3,}\.?)(?:,\s*|\s+)\d{4}\b")
LABEL = re.compile(r"([^:=;,|]+?)\s*[:=]\s*(.*)")
DST_NAMES = {"dst", "daylight saving", "daylight savings", "daylight saving time", "daylight savings time"}
STATION_NAMES = DST_NAMES | {
    "station", "station id", "weather station", "weather station id", "station identifier", "station code",
    "country", "nation", "site", "site name", "project site", "latitude", "longitude", "lat", "lon", "lng",
    "altitude", "elevation", "site altitude", "site elevation", "coordinates", "station coordinates",
    "weather file", "weather csv", "weather data file", "observations file", "weather series", "series file",
    "weather series file", "weather series reference", "series reference",
    "calendar", "year", "calendar year", "observation year", "weather year", "utc offset", "fixed utc offset",
    "time zone", "timezone", "time basis", "cadence", "time step", "sampling interval", "interval length",
    "timestamp convention", "interval convention", "timestamp", "timestamps", "intervals", "wind speed", "wind", "dhi",
    "diffuse horizontal irradiance", "diffuse irradiance",
}
BANNER_NAMES = IDENTITY.keys() | PROVENANCE | STATION_NAMES | LEGENDS | {"issued by", "status"}
PHRASES = "|".join(re.escape(name) for name in sorted(BANNER_NAMES, key=lambda item: (-len(item), item)))
PHRASE = re.compile(rf"(?:the\s+)?({PHRASES})(?:\s*[–—]\s*|\s+)(.+)", re.I)
SEPARATORS = re.compile(r'"(?:[^"]|"")*"|\([^()]*\)|\[[^\[\]]*\]|(?P<date>' + DATE_TEXT + r')|'
                        rf'\s+/\s+|/(?=(?:{PHRASES}|issued|for project)(?:\s|[:=]))|'
                        r'[;|\t·•–—]|,(?:\s+and\s+)?|\.(?=\s|$)|'
                        r'\s+(?:and|with|at)\s+|\s+(?=(?:rev(?:ision)?\.?|issued|signed by)\s)', re.I)
DATE = rf"(?:\d{{4}}-\d{{2}}-\d{{2}}|{DATE_TEXT})"
ANGLE_UNIT = r"(?:°|deg|degrees?|decimal\s+degrees?)"
DIRECTION = r"(?:north|south|east|west|[NSEW])"
COORDINATE_UNIT = re.compile(rf"({ANGLE_UNIT})?\s*({DIRECTION})?", re.I)
COORDINATES = {"lat", "latitude", "longitude", "lon", "lng", "site latitude", "site longitude",
               "station latitude", "station longitude"}
HEIGHTS = {"altitude", "elevation", "site altitude", "site elevation"}
CODE = r"\w+(?:[.-]\w+)*"
BRACKET_CODE = rf"(?:\({CODE}\)|\[{CODE}\])"
PROJECT_REF = re.compile(rf"\bproject(?:\s+(?:code|ref(?:erence)?|id(?:entifier)?|number|no\.?|scope))?"
                         rf"(?:\s*[:=#]\s*|\s+(?:is\s+)?)({BRACKET_CODE}|{CODE})(?![\w-])", re.I)
TITLE = re.compile(r"(?:[\w'&-]+\s+){0,7}(?:mandate|instructions?|letter|decision|directive|direction|brief|notice|"
                   r"approval|authori[sz]ation|order|permit|agreement|memorandum|memo|report|record|certificate|"
                   r"statement|survey|drawing|plan|schedule|register|proposal|quotation|review|summary|metadata|note)", re.I)
BANNER_MARKS = "–—·•|"
TITLE_CODE = re.compile(rf"({TITLE.pattern})\s*[{BANNER_MARKS}]\s*({CODE})(?:\s*[{BANNER_MARKS}]\s*(.+))?", re.I)
ISSUED = re.compile(rf"issued(?: on)?\s+({DATE})(?:\s+by\s+(.+))?", re.I)
DATED_PARTY = re.compile(rf"(signed by|issued by|issuer)\s*(?:[:=]\s*|\s+)(.+?)\s+on\s+({DATE})", re.I)
CHANNEL_MAP = re.compile(r'(wind(?: speed)?|dhi)(?: channel)? (?:is )?mapped to (?:column )?("[^"]+"|[\w.-]+)(?: (.+))?', re.I)
SAFETY = re.compile(
    r"\b(?:safety|unsafe|hazard\w*|danger\w*|inter[ -]?lock\w*|lock[ -]?out\w*|trip(?:s|ped|ping)?|faults?|emergency|"
    r"suspend\w*|suspensions?|derat\w*|shutdown\w*|shut down|halt\w*|stop(?:s|ped|ping)?|inhibit\w*|"
    r"prohibit\w*|forbid\w*|ban(?:s|ned)?|barred|disallow\w*|not (?:permitted|allowed|authorized)|"
    r"must not|shall not|do not|never|cannot|may not|no (?:work|energization|construction|operation))\b", re.I)
DIRECTIVE = re.compile(r"(?:and\s+)?(?:must|shall|do not|never|no|unless|subject to|except|not|"
                       r"retain|preserve|keep|compare|authori[sz]e|prohibit|limit|suspend|stop|disconnect|"
                       r"change|replace|commission|construct|export|import|adjust|restrict)\b", re.I)
CONTROL = re.compile(
    r"\b(?:no|not|never|must|may|shall|cannot|can't|without|unless|except|subject to|provided that|"
    r"pending|provisional|draft|unsigned|unapproved|unsafe|hazard\w*|conditional\w*|withhold\w*|"
    r"suspend\w*|shut ?down|stop|halt\w*|danger\w*|decommission\w*|derogation|defer\w*|rescind\w*|"
    r"withheld|prohibit\w*|forbid\w*|ban(?:ned)?|exclud\w*|restrict\w*|reject\w*|deny|denied|refus\w*|"
    r"withdraw\w*|revok\w*|cancel\w*|supersed\w*|replac\w*|invalid\w*|expir\w*|void|required?|requires|"
    r"retain\w*|unchanged|locked|limit\w*|maximum|minimum|threshold\w*|cap(?:ped)?|curtail\w*|"
    r"setpoint|override\w*|disconnect\w*|isolat\w*|energi[sz]\w*|disabled?|"
    r"substitut\w*|authori[sz]e[ds]?|approve[ds]?|permit(?:s|ted)?|consent\w*|obligation\w*|mandatory|"
    r"allow\w*|instruct(?:s|ed)?|waiv\w*|increase\w*|decrease\w*|reduce\w*|amend\w*|"
    r"construct|recommend(?:s|ed)?|quote[ds]?|budget\w*|penalt\w*|simulate\w*|launch\w*|"
    r"capacity|rating\w*|rated|exceed\w*|constraints?|ceiling|at most|at least|up to|only|zero|"
    r"dhi|ghi|timestamp\w*|dst|daylight|utc|modeled|modelled|estimated)\b", re.I)
REFERENCE = re.compile(rf"{DATE}|\b(?:in|since|during|from|until)\s+\d{{4}}\b|"
                       r"\b(?:page|section|figure|appendix|table|drawing|reference|ref\.?|revision|project)\s+"
                       r"(?=[\w.-]*\d)[\w.-]+", re.I)
UNITS = re.compile(r"[%°²$€£¥±]|\b(?:[kM]?W(?:h|p)?|[mk]?V|mA|k?VA|Hz|mm|cm|km|m/s|ft|degC|"
                   r"USD|EUR|GBP|kWh|watts?|volts?|amps?|metres?|meters?|degrees?|percent|hours?|minutes?)\b")


def material(name, token):
    """Classify residual clauses only; recognition of a facet belongs to its reader."""
    if name and name not in {"note", "notes", "subject", "attention", "to", "cc", "enclosures", "remarks"}:
        return True
    text = token.value
    residual = REFERENCE.sub("", text)
    return bool(text in {"A", "m", "s", "h", "min"} or SAFETY.search(text) or DIRECTIVE.match(text) or CONTROL.search(residual)
                or UNITS.search(text) or re.search(r"[<>≤≥]|^if\b|\d", residual, re.I))


def _delimiter(line):
    unquoted = re.sub(r'"(?:[^"]|"")*"', '', line)
    return max(",;\t|", key=unquoted.count) if re.search(r"[,;\t|]", unquoted) else ""


def records(text):
    first = next((line for line in text.splitlines() if line.strip()), "")
    delimiter = _delimiter(first)
    if not delimiter:
        for number, line in enumerate(text.splitlines(), 1):
            cells = re.split(r"\s{2,}", line.strip()) if not re.search("[:=]", line) else [line]
            yield tuple(Token(cell, f"line:{number}:column:{index}", index)
                        for index, cell in enumerate(cells, 1))
        return
    reader = csv.reader(StringIO(text, newline=""), delimiter=delimiter, strict=True)
    try:
        start = 1
        for fields in reader:
            end = reader.line_num
            span = str(start) if start == end else f"{start}-{end}"
            yield tuple(Token(cell, f"line:{span}:column:{index}", index)
                        for index, cell in enumerate(fields or [""], 1))
            start = end + 1
    except csv.Error as error:
        raise ValueError(f"invalid_csv at line:{reader.line_num}") from error


def identifier(value):
    require(re.fullmatch(r"[\w][\w.-]{0,89}", value), "expected a single identifier")
    return value


def column(option):
    return "candidate=" + identifier(option.value) if option else "project"


def heading(token):
    match = re.fullmatch(r"(.+?)\s*(?:\[([^]]+)\]|\(([^)]+)\))", token.value)
    if match:
        return key(match[1]), match[2] or match[3]
    base, _, suffix = token.value.rpartition("_")
    match = MONEY.fullmatch(token.value)
    if match and (match[3] or suffix.casefold() not in SUFFIXES) and key(match[1]).endswith(PRICE_NAMES):
        period = (match[3] or "").casefold()
        denominator = SUFFIXES.get(period, "year")
        return key(match[1]), match[2].upper() + ("/" + denominator if period else "")
    if base and suffix.casefold() in SUFFIXES:
        return key(base), SUFFIXES[suffix.casefold()]
    return token.key, ""


def unit_value(token, unit):
    if not unit:
        return token
    match = NUMBER.fullmatch(token.value)
    require(match, "incompatible_units")
    supplied = match[2]
    require(not supplied or UNIT_SPELLINGS.get(supplied, supplied) == UNIT_SPELLINGS.get(unit, unit), "incompatible_units")
    return token.part(f"{match[1]} {unit}")


def number(token, factors):
    match = NUMBER.fullmatch(token.value)
    require(match, "invalid_number")
    unit = match[2].strip()
    require(unit, "missing_unit")
    require(unit in factors, "incompatible_units")
    return scaled(match[1], factors[unit])


def fraction(token):
    return number(token, {"%": "0.01", "percent": "0.01", "fraction": "1", "p.u.": "1"})


def metres(token):
    return number(token, {"m": "1", "mm": ".001", "cm": ".01", "km": "1000", "ft": ".3048"})


def degrees(token):
    return number(token, {"deg": "1", "degrees": "1", "degree": "1", "°": "1"})


def _coordinate_parts(token):
    prefix = re.fullmatch(rf"({DIRECTION})\s*([+\-.\d].*)", token.value, re.I)
    match = NUMBER.fullmatch(prefix[2] if prefix else token.value)
    require(match, "invalid_number")
    suffix = COORDINATE_UNIT.fullmatch(match[2])
    require(suffix, "incompatible_units")
    require(not (prefix and suffix[2]), "invalid coordinate hemisphere")
    return match[1], suffix[1], prefix[1] if prefix else suffix[2]


def _field_value(name, token, unit):
    if name not in COORDINATES or not unit or not (declared := COORDINATE_UNIT.fullmatch(unit)):
        return unit_value(token, unit)
    magnitude, angle, direction = _coordinate_parts(token)
    if declared[2] and direction:
        require(declared[2][0].casefold() == direction[0].casefold(), "incompatible_units")
    return token.part(" ".join(part for part in (magnitude, declared[1] or angle, declared[2] or direction) if part))


def coordinate_degrees(token: Token, *, allow_unitless: bool = False) -> float:
    """Read a geographic angle; only the caller can corroborate a bare coordinate."""
    magnitude, angle, hemisphere = _coordinate_parts(token)
    require(allow_unitless is True or angle or hemisphere, "missing_unit")
    value = scaled(magnitude, "1")
    direction = (hemisphere or "").casefold()
    require(abs(value) <= (90 if direction.startswith(("n", "s")) else 180), "invalid station coordinates")
    if not direction:
        return value
    negative = direction.startswith(("s", "w"))
    require(not magnitude.startswith("+" if negative else "-"), "invalid coordinate hemisphere")
    return -abs(value) if negative else value


def one(entries, names, *, required=False):
    hits = [value for name, value in entries if name in names]
    label = sorted(names)[0]
    require(not required or hits, "missing " + label)
    require(len({token.value for token in hits}) <= 1,
            "conflicting " + label + " at " + ", ".join(token.locator for token in hits))
    return cited(hits[0], *hits[1:]) if hits else None


def _cell_labels(text):
    for row in records(text):
        if len(row) == 1 and not row[0].value:
            continue
        require(2 <= len(row) <= 3, "invalid labelled sheet at " + row[0].locator)
        if row[0].key in ("field", "parameter", "label") and row[1].key == "value":
            continue
        name, unit = heading(row[0])
        token = cited(row[1], row[0], *row[2:])
        value = _field_value(name, token, unit)
        yield from _normalized(name, _field_value(name, value, row[2].value) if len(row) == 3 else value)


def _label(fragment):
    match = LABEL.fullmatch(fragment)
    if match and not re.search(r"(?:^|[\s+\-T])\d{1,2}:\d{2}\b", fragment[:match.start(2) + 2]):
        return match
    return None


def _continued(fragment, rest):
    match = _label(fragment)
    if not match:
        return False
    name = key(match[1])
    if name in LEGENDS or re.match(CAPTION, match[2], re.I):
        return re.match(r"[^;|,=:]+\s*=\s*" + CAPTION, rest, re.I)
    if name in LISTS:
        continuation = re.split(r"[;|]|\.(?=\s|$)", rest, maxsplit=1)[0].strip()
        return re.fullmatch(r"\w[\w.-]*(?:\s*,\s*\w[\w.-]*)*", continuation)
    if name in ORIGINS and not re.search(r"[,;]", match[2]):
        return re.match(r"[+\-.\d]", rest)
    return False


RESTRICTED_USE = (r"(?:recommend(?:ation|ations|ing)?|construction|construct(?:ing)?|build(?:ing)?|"
                  r"quot(?:e|ing|es|ations?)|pricing|procurement)")
USE_LIST = rf"{RESTRICTED_USE}(?:(?:,\s*(?:(?:and|or) )?| (?:and|or) |/)(?:no )?{RESTRICTED_USE})*"
ORGANIZATION_SUFFIX = re.compile(r"\b(?:Inc|Ltd|Co|Corp|Assoc|Bros|[A-Z](?:\.[A-Z])+)$", re.I)
AXIS = re.compile(r"(?:^|[:=,;|])\s*([xy])\s*[:=]\s*[\[(]?\s*[+-]?(?:\d|\.\d)", re.I)


def _abbreviation(fragment, rest):
    if re.search(r"\b(?:rev\.?|revision)\s+[A-Z]$", fragment, re.I):
        return False
    if fragment.endswith("p.u") or re.search(r"\b(?:rev|project no)$", fragment, re.I) and rest:
        return True
    if ORGANIZATION_SUFFIX.search(fragment) and re.match(r"(?:Ltd|Inc|Corp|KG|LLC|PLC|and)\b|,", rest, re.I):
        return True
    if not rest or not re.search(r"\b(?:[A-Z]|Mr|Ms|Mrs|Dr|Prof)$", fragment):
        return False
    match = _label(fragment)
    if match and key(match[1]) in PROJECT | REVISION | OPTION | LISTS | {"station id", "station code"}:
        return False
    if (pair := _phrase(fragment)) and pair[0] in PROJECT | REVISION | {"station id", "station code"}:
        return False
    following = re.split(r"\.\s|[;|]", rest, maxsplit=1)[0]
    return not (_label(following) or _phrase(following) or CONTROL.match(following))


def _leading_field(rest):
    if joint := JOINT_CHANNELS.match(rest):
        return joint[0]
    for separator in SEPARATORS.finditer(rest):
        mark = separator[0]
        if separator.lastgroup == "date" or mark[0] in '"([':
            continue
        if mark == "." and re.search(r"\brev$", rest[:separator.start()], re.I):
            continue
        return rest[:separator.start()].strip()
    return rest.strip()


def _field_name(fragment):
    if label := _label(fragment):
        return key(label[1])
    if phrase := _phrase(fragment):
        return phrase[0]
    if JOINT_CHANNELS.fullmatch(fragment):
        return "weather channels"
    return ""


def _starts_clause(mark, fragment, following):
    if mark in {"and", ","} and re.match(RESTRICTED_USE + r"\b", following, re.I):
        if re.fullmatch(rf"(?:no |do not |never )?{USE_LIST}", fragment, re.I):
            return False
    if match := _label(following):
        return bool(re.fullmatch(r"[\w][\w .%°²()\[\]/-]*", match[1]))
    left = _field_name(fragment)
    if mark in {"–", "—"} and _heading_project(following):
        return True
    if _field_name(following) or re.fullmatch(BRACKET_CODE, following):
        return bool(left or mark in {"–", "—", "/"} or TITLE.fullmatch(fragment) or _heading_project(fragment))
    if not mark or mark == "/":
        return False
    if left and (DIRECTIVE.match(following) or SAFETY.search(following)):
        return True
    if mark in {"and", ",", "–", "—"} and SAFETY.search(following):
        return not re.fullmatch(r"(?:caution|warning|attention)", fragment, re.I)
    if left in PROVENANCE | IDENTITY.keys() | {"issued by", "site", "site name", "station id", "station code"}:
        return bool(CONTROL.search(following) or UNITS.search(following) or re.match(r"[+\-.\d]", following))
    return False


def _boundary(mark, fragment, rest):
    if not mark.strip() and re.search(r"\b(?:supersedes|replaces|corrects)\b", fragment, re.I):
        return False
    if mark == ".":
        return not _abbreviation(fragment, rest)
    if mark == "/":
        following = _leading_field(rest)
        return bool(_field_name(following) in BANNER_NAMES and
                    (_field_name(fragment) in BANNER_NAMES or TITLE.fullmatch(fragment) or _heading_project(fragment)))
    if mark in BANNER_MARKS and _bare_banner(fragment + mark + _leading_field(rest)):
        return False
    if mark in ("·", "•"):
        return True
    axes = {axis.lower() for axis in AXIS.findall(fragment)}
    if len(axes) == 1 and (other := AXIS.match(rest)) and other[1].lower() not in axes:
        return False
    if mark in (";", "|", "\t"):
        return not _continued(fragment, rest)
    following = _leading_field(rest)
    if mark.strip() == "and" and JOINT_CHANNELS.fullmatch(fragment + " and " + following.rstrip(". ")):
        return False
    if len(axes) == 2 and material("", Token(following, "")):
        return True
    return _starts_clause("," if mark.startswith(",") else mark.strip(), fragment, following)


def _clauses(line, index):
    start = 0
    for mark in SEPARATORS.finditer(line):
        if mark.lastgroup == "date" or mark[0][0] in '"([':
            continue
        fragment = line[start:mark.start()].strip()
        rest = line[mark.end():].lstrip()
        if not _boundary(mark[0].casefold(), fragment, rest):
            continue
        if fragment:
            if mark[0] == "." and ORGANIZATION_SUFFIX.search(fragment):
                fragment += "."
            yield Token(fragment, f"line:{index}:char:{line.index(fragment, start) + 1}")
        start = mark.end()
    if fragment := line[start:].strip():
        yield Token(fragment, f"line:{index}:char:{line.index(fragment, start) + 1}")


def _banner(line, index):
    delimiter = _delimiter(line)
    if lead := re.match(r"\s*([^,;|\t:=]+?)\s*([,;|\t])", line):
        if key(lead[1]) in BANNER_NAMES:
            delimiter = lead[2]
    if not delimiter:
        return ()
    first = line.partition(delimiter)[0].strip(' "')
    starts_with_label = heading(Token(first, ""))[0] in BANNER_NAMES
    if not starts_with_label and (line.count(delimiter) < 4 or _label(first)):
        return ()
    try:
        cells = next(csv.reader([line], delimiter=delimiter, skipinitialspace=True, strict=True))
    except csv.Error as error:
        raise ValueError(f"invalid_csv at line:{index}") from error
    row = tuple(Token(cell, f"line:{index}:column:{column}", column) for column, cell in enumerate(cells, 1))
    if len(row) % 2 and starts_with_label:
        return ()
    pairs = row[len(row) % 2:]
    if not pairs or any(heading(name)[0] not in BANNER_NAMES for name in pairs[::2]):
        return ()
    if any(value.key in BANNER_NAMES for value in pairs[1::2]):
        return ()
    return row


ABSENT = re.compile(r"(?:absent|none|unavailable|missing|omitted|not (?:present|available|supplied|provided|measured|recorded|collected|mapped))", re.I)
PRESENT = re.compile(r"(?:measured|present|available|recorded|provided|supplied)", re.I)
OPTIONAL = r"(?:wind(?: speed)?|dhi|diffuse(?: horizontal)?(?: irradiance)?)"
CHANNEL = re.compile(rf"({OPTIONAL})(?: (?:channel|data|measurements?|observations?))?", re.I)
CHANNEL_STATE = re.compile(rf"{CHANNEL.pattern} (?:is |are |was |were )?({ABSENT.pattern}|{PRESENT.pattern})", re.I)
JOINT_CHANNELS = re.compile(rf"({OPTIONAL}) and ({OPTIONAL})(?: measurements?| data| channels?)?"
                            rf"(?:\s*[:=]\s*|\s+(?:are |were )?)({ABSENT.pattern}|{PRESENT.pattern})", re.I)
PAIR = re.compile(rf"([+-]?[\d.]+\s*{ANGLE_UNIT}?\s*(?:north|south|[NS]))\s*[,;/ ]\s*"
                  rf"([+-]?[\d.]+\s*{ANGLE_UNIT}?\s*(?:east|west|[EW]))", re.I)


def _normalized(name, token):
    name = IDENTITY.get(name, name)
    if name in PROJECT | REVISION | {"document id"} and re.fullmatch(BRACKET_CODE, token.value):
        token = cited(token.part(token.value[1:-1]), token)
    zone = re.fullmatch(r"([\w.-]+)\s+(?:belongs to|is in)\s+(?:the )?zone\s+([\w.-]+)", token.value, re.I)
    if name in {"station id", "station identifier", "station code"} and zone:
        yield name, cited(token.part(zone[1]), token)
        yield "station zone", cited(token.part(zone[2]), token)
    elif name in {"coordinates", "station coordinates"} and (pair := PAIR.fullmatch(token.value)):
        yield "latitude", cited(token.part(pair[1]), token)
        yield "longitude", cited(token.part(pair[2]), token)
    elif name in DST_NAMES:
        excluded = {"excluded", "disabled", "off", "no", "none", "not applied", "not used", "not observed"}
        basis = "no daylight saving" if token.key in excluded else "DST: " + token.value
        yield "time basis", cited(token.part(basis), token)
    elif (channel := CHANNEL.fullmatch(name)) and (ABSENT.fullmatch(token.value) or PRESENT.fullmatch(token.value)):
        role = "wind" if channel[1].startswith("wind") else "diffuse"
        state = "present" if PRESENT.fullmatch(token.value) else "absent"
        yield role + " channel", cited(token.part(state), token)
    elif name in {"weather columns", "channel mapping"}:
        yield "channel legend", token
    elif name in {"weather series", "series file", "weather series file", "weather series reference", "series reference"}:
        yield "weather file", token
    elif name in {"calendar", "calendar year"} and (year := re.fullmatch(r"(?:local )?Gregorian(?: year)? (\d{4})", token.value, re.I)):
        yield "calendar year", cited(token.part(year[1]), token)
    elif name == "time basis" and re.search(r"\bUTC\b|[+-]\d", token.value, re.I):
        yield "time zone", token
    elif name == "intervals":
        yield "cadence", token
    else:
        yield name, token


def _station_phrase(text):
    if match := CHANNEL_STATE.fullmatch(text):
        return key(match[1]), match[2]
    if match := CHANNEL_MAP.fullmatch(text):
        return "channel legend", f"{match[2]}={match[1]} {match[3] or ''}".rstrip()
    if re.fullmatch(r"(?:no (?:DST|daylight saving(?:s)?(?: time)?)|(?:DST|daylight saving(?:s)?(?: time)?) (?:is )?(?:not used|disabled))", text, re.I):
        return "time basis", "no daylight saving"
    if match := re.fullmatch(rf"no ({OPTIONAL})(?: (?:channel|data|measurements?|observations?))?(?: (?:was |were |is |are )?(?:provided|measured|recorded|supplied))?", text, re.I):
        return key(match[1]), "absent"
    if match := re.fullmatch(r"(hourly|\d+[ -](?:minutes?|min|seconds?|hours?)) (?:intervals?|observations?|readings|samples)", text, re.I):
        return "cadence", match[1].replace("-", " ")
    if re.fullmatch(r"(?:fixed |local standard time )?\(?UTC(?:[+-]\d{1,2}(?::\d{2})?)?\)?", text, re.I):
        return "utc offset", text
    if match := re.fullmatch(r"(?:the )?(?:station|site) (?:is )?(?:located )?at ([(+\-.\d].*)", text, re.I):
        return "station coordinates", match[1]
    if PAIR.fullmatch(text):
        return "station coordinates", text
    return None


def _project_code(value):
    if not re.fullmatch(CODE, value) or re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return False
    if key(value) in BANNER_NAMES | {"id", "code", "ref", "reference", "number", "no", "owner", "manager", "team",
                                     "approval", "design", "planning", "office", "update", "name", "summary"}:
        return False
    return value.isupper() or bool(re.search(r"\d|[_.-]", value))


def _implicit_code(value):
    if not _project_code(value) or not value[0].isalpha():
        return False
    if value.casefold() in SUFFIXES or UNITS.fullmatch(value) or CONTROL.fullmatch(value) or SAFETY.fullmatch(value):
        return False
    return not re.fullmatch(r"(?:[a-z]|[km]?w(?:h|p)?|[km]?[va]|k?va|mm?[23]|hz|degc|usd|eur|gbp|signed|issued|final)", value, re.I)


def _plausible(name, value):
    if name in {"year", "calendar year", "weather year", "observation year"}:
        return re.fullmatch(r"[0-9]{4}", value)
    if name in COORDINATES | HEIGHTS:
        if name in COORDINATES and re.fullmatch(rf"{DIRECTION}\s*[+\-.\d]+\s*{ANGLE_UNIT}?", value, re.I):
            return True
        match = NUMBER.fullmatch(value)
        return match and (COORDINATE_UNIT.fullmatch(match[2]) or re.fullmatch(r"[a-zA-Z°/]*", match[2]))
    if CHANNEL.fullmatch(name):
        return ABSENT.fullmatch(value) or PRESENT.fullmatch(value)
    if name in {"date", "issue date", "survey date", "signed on"}:
        return re.fullmatch(DATE, value, re.I)
    if name == "status":
        return re.fullmatch(r"(?:formally )?(?:issued|signed|approved|final|active|draft|unsigned|withdrawn|expired)", value, re.I)
    if name in {"site", "site name", "project site", "source"}:
        if key(value).partition(" ")[0] in {"access", "material", "files", "visit", "conditions", "documents", "data"}:
            return False
        return re.fullmatch(r"[A-Z\d][\w.'’-]*(?:\s+(?:[A-Z\d][\w.'’-]*|of|the|and|&))*", value)
    if name == "project":
        return _project_code(value)
    if name in PROJECT | REVISION | {"station", "weather station", "document id"}:
        return re.fullmatch(CODE, value)
    return True


def _phrase(text):
    if result := _station_phrase(text):
        return result
    if match := ISSUED.fullmatch(text):
        return "issue date", match[1]
    if re.match(r"for project\b", text, re.I):
        text = text[4:]
    if key(text) in BANNER_NAMES:
        return None
    match = PHRASE.fullmatch(text)
    if not match:
        return None
    name, value = key(match[1]), match[2]
    if re.fullmatch(r"(?:(?:and )?(?:weather )?station )?(?:information|metadata|instructions|data|details|report|summary|record|survey|notes|schedule)", value, re.I):
        return None
    if name == "site" and re.fullmatch(r"and (?:weather )?station", value, re.I):
        return None
    name = IDENTITY.get(name, name)
    if name in {"signed by", "issued by", "issuer"}:
        return name, value
    value = re.sub(r"^(?:is|are|of|equals|mark|denote|represent|at|uses?)\s+", "", value, flags=re.I)
    if name in PROJECT | REVISION | {"document id", "site"} and re.fullmatch(BRACKET_CODE, value):
        value = value[1:-1]
    elif value.startswith(("(", "[")) and value.endswith((")", "]")):
        return None
    if not _plausible(name, value):
        return None
    return name, value


def _mapping(name, value):
    if SAFETY.search(name):
        return False
    if re.fullmatch(r"(?:ghi|dhi|wind speed|ambient temperature|(?:global|diffuse) horizontal irradiance)\s*[\[(][^\])]+[\])]", name, re.I):
        return True
    if not re.match(CAPTION, value, re.I):
        return False
    if key(name) in {"station", "station id", "station identifier", "station code"}:
        return bool(re.match(r"station (?:id|identifier|code)\s*(?:[;|]|$)", value, re.I))
    if key(name) in CONVENTION_NAMES:
        return ";" in value or "yyyy" in value.casefold()
    return key(name) not in BANNER_NAMES or key(name) in {"dhi", "wind speed", "wind"}


def _site_heading(text):
    first = key(text).partition(" ")[0]
    if first in BANNER_NAMES | OPTION | {"model", "module", "inverter", "column", "equipment", "document"}:
        return False
    return bool(_plausible("site", text) and not TITLE.fullmatch(text) and not DIRECTIVE.match(text)
                and not SAFETY.search(text) and not CONTROL.search(text))


def _bare_banner(text):
    match = TITLE_CODE.fullmatch(text)
    if not match or not _implicit_code(match[2]) or not re.search(r"\d", match[2]):
        return None
    if match[3] and not _site_heading(match[3]):
        return None
    return match


def _heading_project(text):
    if re.match(r"(?:we|i|please|this|these|they)\b", text, re.I):
        return None
    if issue := re.fullmatch(rf"({CODE})\s*\(rev(?:ision)?\.?\s+({CODE})\)", text, re.I):
        if _implicit_code(issue[1]):
            return (("project", issue.span(1)), ("revision", issue.span(2)))
    if banner := _bare_banner(text):
        parts = [("", banner.span(1)), ("project", banner.span(2))]
        if banner[3]:
            parts.append(("site", banner.span(3)))
        return parts
    reference = PROJECT_REF.search(text)
    if reference and reference.end() == len(text):
        title = re.sub(r"\s+for$", "", text[:reference.start()].rstrip(), flags=re.I)
        if TITLE.fullmatch(title) and _project_code(reference[1].strip("()[]")):
            return (("", (0, len(title))), ("project", reference.span(1)))
    suffix = re.fullmatch(rf"(?:(.+?)\s+)?({BRACKET_CODE})", text)
    if suffix and _implicit_code(suffix[2][1:-1]):
        if not suffix[1]:
            return (("project", suffix.span(2)),)
        if TITLE.fullmatch(suffix[1]):
            return (("", suffix.span(1)), ("project", suffix.span(2)))
        label = re.match(r"site(?: name)?(?:\s*[:=]\s*|\s+)", suffix[1], re.I)
        start = label.end() if label else 0
        if _site_heading(suffix[1][start:]):
            return (("site", (start, suffix.end(1))), ("project", suffix.span(2)))
    prefix = re.fullmatch(rf"({BRACKET_CODE})\s+(.+)", text)
    if prefix and TITLE.fullmatch(prefix[2]) and _implicit_code(prefix[1][1:-1]):
        return (("", prefix.span(2)), ("project", prefix.span(1)))
    return None


def _identity_entries(token):
    text = token.value
    titled = re.fullmatch(r"(.+?)\s+[—–]\s+(.+)", text)
    if titled and TITLE.fullmatch(titled[1]) and " " in titled[2] and _site_heading(titled[2]) and not _implicit_code(titled[2]):
        yield "", token.span(*titled.span(1))
        yield "site", cited(token.span(*titled.span(2)), token)
    elif match := ISSUED.fullmatch(text):
        yield "issue date", cited(token.part(match[1]), token)
        if match[2]:
            yield "issuer", cited(token.span(*match.span(2)), token)
    elif match := DATED_PARTY.fullmatch(text):
        party = key(match[1])
        yield party, cited(token.part(match[2]), token)
        yield "signed on" if party == "signed by" else "issue date", cited(token.span(*match.span(3)), token)
    elif parts := _heading_project(text):
        for name, (start, end) in parts:
            if name == "project" and text[start] in "([":
                start += 1
                end -= 1
            part = token.span(start, end)
            yield name, cited(part, token) if name else part


def _entry(token):
    text = token.value
    if identity := tuple(_identity_entries(token)):
        yield from identity
        return
    joint = JOINT_CHANNELS.fullmatch(text)
    missing = re.fullmatch(rf"no ({OPTIONAL}) or ({OPTIONAL})(?: measurements?| data| channels?)?", text, re.I)
    if pair := joint or missing:
        for channel in pair.groups()[:2]:
            yield from _normalized(key(channel), cited(token.part(joint[3] if joint else "absent"), token))
        return
    if match := re.fullmatch(rf'(?:column\s+)?("[^"]+"|[\w.-]+)\s+(?:is|means|records|contains)\s+({CAPTION}.*)', text, re.I):
        yield "channel legend", cited(token.part(match[1] + "=" + match[2]), token)
        return
    if match := _label(text):
        label = token.part(match[1])
        if _mapping(label.value, match[2]):
            yield "channel legend", token
            return
        name, unit = heading(label)
        yield from _normalized(name, _field_value(name, cited(token.part(match[2]), token if unit else label), unit))
    elif pair := _phrase(text):
        name, value = pair
        yield from _normalized(name, cited(token.part(value), token))
    else:
        yield "", token


def _wraps(token):
    match = _label(token.value)
    if match and not match[2]:
        return key(match[1]) in LEGENDS
    if match and key(match[1]) in BANNER_NAMES:
        return False
    return re.search(r"(?:,|\b(?:and|or|is|are|must|shall|of|for|by|at|with|on|in|to|from|the|an|the approved))$", token.value, re.I)


def _joined(parts):
    if len(parts) == 1:
        return parts[0]
    return cited(parts[0].part(" ".join(part.value for part in parts)), *parts)


def _continuation(previous, token):
    if label := _label(token.value):
        return previous.value.endswith((":", "=")) and _mapping(label[1], label[2])
    if _wraps(previous):
        return True
    if re.match(r"(?:is|are|was|were)\s+", token.value) and not _label(previous.value):
        return True
    if re.search(r"\b(?:first|second|third|last)$", previous.value, re.I) and re.match(r"scope\b", token.value, re.I):
        return True
    if re.search(r"\b(?:of|on|for) (?:the )?(?:plane|section|face)$", previous.value, re.I):
        return True
    return (token.value[0].islower() and not _phrase(token.value) and not DIRECTIVE.match(token.value)
            and not SAFETY.match(token.value) and not TITLE.fullmatch(previous.value))


def _fragments(lines):
    pending = []
    for index, line in enumerate(lines, 1):
        row = _banner(line, index)
        if row or not line.strip():
            if pending:
                yield _joined(pending)
                pending.clear()
            if row:
                yield row
            continue
        for token in _clauses(line, index):
            if pending and not _continuation(pending[-1], token):
                yield _joined(pending)
                pending.clear()
            pending.append(token)
            plain = not (_label(token.value) or _phrase(token.value))
            if not line.rstrip().endswith(token.value) or not (plain or _wraps(token)):
                yield _joined(pending)
                pending.clear()
    if pending:
        yield _joined(pending)


def labels(text):
    lines = text.splitlines()
    first, following = _first_lines(lines)
    if _tabular(first, following):
        yield from _cell_labels(text)
        return
    for fragment in _fragments(lines):
        if isinstance(fragment, Token):
            yield from _entry(fragment)
        else:
            if len(fragment) % 2:
                yield "", fragment[0]
                fragment = fragment[1:]
            for label, value in zip(fragment[::2], fragment[1::2]):
                name, unit = heading(label)
                yield from _normalized(name, _field_value(name, cited(value, label), unit))


def project_mentions(text: str) -> tuple[Token, ...]:
    """Return each cited project reference, without choosing between conflicting scopes."""
    mentions = []
    for name, token in labels(text):
        if name in PROJECT:
            if re.fullmatch(CODE, token.value):
                mentions.append(token)
            continue
        for match in PROJECT_REF.finditer(token.value):
            code = match[1].strip("()[]")
            if _project_code(code):
                start = match.start(1) + int(match[1] != code)
                mentions.append(cited(token.span(start, start + len(code)), token))
    return tuple(mentions)


def _first_lines(lines):
    nonempty = (line for line in lines if line.strip())
    return next(nonempty, ""), next(nonempty, "")


def _tabular(line, following):
    if not line or re.search(r"[:=]|[.!?](?:\s|$)", re.sub(r'"[^"]*"', '', line)):
        return False
    delimiter = _delimiter(line)
    if not delimiter or re.match(r"\s*(?:dear|hello|thanks?|thank you|(?:best |kind )?regards)\b", line, re.I):
        return False
    if re.match(r"\s*(?:field|parameter|label)\s*[,;\t|]\s*value\b", line, re.I):
        return True
    if banner := _banner(line, 1):
        if len(banner) != 2 or not following or delimiter not in following or _banner(following, 2):
            return False
    if delimiter == "," and re.search(r",\s+", line):
        cells = re.sub(r'"[^"]*"', '', line).split(",")
        if any(len(cell.split()) > 3 or re.search(r"\b(?:and|with|at|for|from|we|the)\b", cell, re.I) for cell in cells):
            return False
    if any(_phrase(part.strip()) for part in line.split(delimiter) if key(part) not in BANNER_NAMES):
        return False
    if following is None:
        return line.count(delimiter) >= 2
    return delimiter in following and not _label(following.strip())


def table_parts(text):
    lines = text.splitlines()
    nonempty = (index for index, line in enumerate(lines) if line.strip())
    index = next(nonempty, None)
    for following in nonempty:
        if _tabular(lines[index], lines[following]):
            return "\n".join(lines[:index]), "\n" * index + "\n".join(lines[index:])
        index = following
    if index is not None and _tabular(lines[index], None):
        return "\n".join(lines[:index]), "\n" * index + "\n".join(lines[index:])
    return text, ""


def table(text, aliases, *, book=None, titles=(), defaults=()):
    prefix, body = table_parts(text)
    entries = tuple(labels(prefix))
    if book is not None:
        validate_scope(entries, book.project)
        reject_unknown(book, entries, set(defaults), titles)
    rows = (row for row in records(body) if any(cell.value for cell in row))
    header = next(rows, ())
    require(header, "missing table header")
    names = []
    for token in header:
        name, unit = heading(token)
        names.append((aliases.get(name, name), unit))
    require(len(set(name for name, unit in names)) == len(names), "duplicate table column at " + header[0].locator)
    for row in rows:
        require(len(row) == len(header), "incomplete row at " + row[0].locator)
        cells = {name: (cited(cell, title), unit) for (name, unit), cell, title in zip(names, row, header)}
        for name, token in entries:
            if name in defaults:
                field = aliases.get(name, name)
                require(field not in cells, "ambiguous table axis at " + token.locator)
                cells[field] = (token, "")
        yield cells


def validate_scope(entries, scope):
    for name, token in entries:
        require(name not in PROJECT or token.value == scope, "project_scope_mismatch at " + token.locator)
        require(token.value, "missing_value at " + token.locator)


def reject_unknown(book, entries, allowed, titles):
    for name, token in entries:
        if name in allowed | PROVENANCE or not name and token.key in titles:
            continue
        if material(name, token):
            subject = token.value if SAFETY.search(token.value) else name or "unlabelled text"
            book.issue(token, "unknown_material_clause: clarify " + subject)
