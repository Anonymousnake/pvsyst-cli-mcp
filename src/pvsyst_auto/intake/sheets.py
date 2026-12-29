"""Source-located labelled sheets and delimited tables shared by loose document readers."""

import re

from ..domain import require
from .text import records
from .tokens import NUMBER, Token, cited, key, scaled


PROJECT = {"project", "project id", "project scope", "scope"}
REVISION = {"revision", "rev", "document revision"}
OPTION = {"option", "option id", "candidate", "candidate id", "alternative"}
PROVENANCE = PROJECT | REVISION | {"document id", "date", "prepared by", "survey date", "source"}


def identifier(value):
    require(re.fullmatch(r"[\w][\w.-]{0,89}", value), "expected a single identifier")
    return value


def column(option):
    return "candidate=" + identifier(option.value) if option else "project"


def heading(token):
    match = re.fullmatch(r"(.+?)\s*(?:\[([^]]+)\]|\(([^)]+)\))", token.value)
    if not match:
        return token.key, ""
    return key(match[1]), match[2] or match[3]


def unit_value(token, unit):
    if not unit:
        return token
    match = NUMBER.fullmatch(token.value)
    require(match and (not match[2] or match[2] == unit), "incompatible_units")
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


def labels(text):
    first = next((line for line in text.splitlines() if line.strip()), "")
    if not re.search(r"[:=]", first) and any(symbol in first for symbol in ",;\t|"):
        for row in records(text):
            if len(row) == 1 and not row[0].value:
                continue
            require(2 <= len(row) <= 3, "invalid labelled sheet at " + row[0].locator)
            if row[0].key in ("field", "parameter", "label") and row[1].key == "value":
                continue
            name, unit = heading(row[0])
            token = cited(row[1], row[0], *row[2:])
            yield name, unit_value(unit_value(token, unit), row[2].value if len(row) == 3 else "")
        return
    for index, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        token = Token(line.strip(), f"line:{index}")
        parts = re.split(r"\s*[:=]\s*", token.value, maxsplit=1)
        if len(parts) == 1:
            yield "", token
        else:
            name, unit = heading(token.part(parts[0]))
            yield name, unit_value(cited(token.part(parts[1]), token), unit)


def table_parts(text):
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if re.match(r"^[^,;\t|:=]+[:=]", line) or not any(mark in line for mark in ",;\t|"):
            continue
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
