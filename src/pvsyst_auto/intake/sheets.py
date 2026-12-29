"""Source-located labelled sheets and delimited tables shared by loose document readers."""

import re

from ..domain import require
from .text import records
from .tokens import NUMBER, Token, cited, key, scaled


PROJECT = {"project", "project id", "project scope", "scope"}
REVISION = {"revision", "rev", "document revision"}
OPTION = {"option", "option id", "candidate", "candidate id", "alternative"}
PROVENANCE = PROJECT | REVISION | {"document id", "date", "prepared by", "survey date", "source"}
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
LEGENDS = {"channel legend", "weather channels", "weather legend"}
CAPTION = r"(?:interval start|station id|horizontal global|horizontal diffuse|ambient|wind)\b"
SEPARATORS = re.compile(r'"(?:[^"]|"")*"|\([^()]*\)|\[[^\[\]]*\]|[;|]|\.(?=\s|$)')
LABEL = re.compile(r"([^:=;,|]+?)\s*[:=]\s*(.*)")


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


def one(entries, names, *, required=False):
    hits = [value for name, value in entries if name in names]
    label = sorted(names)[0]
    require(not required or hits, "missing " + label)
    require(len({token.value for token in hits}) <= 1, "conflicting " + label)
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
        yield name, unit_value(unit_value(token, unit), row[2].value if len(row) == 3 else "")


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
        return re.match(r"[^;|:=]+\s*=\s*" + CAPTION, rest, re.I)
    if name in LISTS:
        continuation = re.split(r"[;|]|\.(?=\s|$)", rest, maxsplit=1)[0].strip()
        return re.fullmatch(r"\w[\w.-]*(?:\s*,\s*\w[\w.-]*)*", continuation)
    if name in ORIGINS and not re.search(r"[,;]", match[2]):
        return re.match(r"[+\-.\d]", rest)
    return False


def _abbreviation(fragment, rest):
    if fragment.endswith("p.u"):
        return True
    if not rest or not re.search(r"\b(?:[A-Z]|Mr|Ms|Mrs|Dr|Prof)$", fragment):
        return False
    match = _label(fragment)
    if match and key(match[1]) in PROJECT | REVISION | OPTION | LISTS:
        return False
    return not _label(re.split(r"\.\s|[;|]", rest, maxsplit=1)[0])


def _clauses(line, index):
    start = 0
    for mark in SEPARATORS.finditer(line):
        if mark[0] not in (";", "|", "."):
            continue
        fragment = line[start:mark.start()].strip()
        rest = line[mark.end():].lstrip()
        if mark[0] == ".":
            if _abbreviation(fragment, rest):
                continue
        elif _continued(fragment, rest):
            continue
        if fragment:
            yield Token(fragment, f"line:{index}:char:{line.index(fragment, start) + 1}")
        start = mark.end()
    if fragment := line[start:].strip():
        yield Token(fragment, f"line:{index}:char:{line.index(fragment, start) + 1}")


def labels(text):
    lines = text.splitlines()
    first, following = _first_lines(lines)
    if _tabular(first, following):
        yield from _cell_labels(text)
        return
    for index, line in enumerate(lines, 1):
        for token in _clauses(line, index):
            match = _label(token.value)
            if not match:
                yield "", token
            else:
                label = token.part(match[1])
                name, unit = heading(label)
                yield name, unit_value(cited(token.part(match[2]), token if unit else label), unit)


def _first_lines(lines):
    nonempty = (line for line in lines if line.strip())
    return next(nonempty, ""), next(nonempty, "")


def _tabular(line, following):
    if not line or re.search(r"[:=]|[.!?](?:\s|$)", re.sub(r'"[^"]*"', '', line)):
        return False
    delimiter = max(",;\t|", key=line.count)
    if delimiter not in line:
        return False
    if re.match(r"\s*(?:field|parameter|label)\s*[,;\t|]\s*value\b", line, re.I):
        return True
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
        if name not in allowed | PROVENANCE and not (not name and token.key in titles):
            book.issue(token, "unknown_material_clause: clarify " + (name or "unlabelled text"))
