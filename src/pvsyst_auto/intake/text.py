"""Labelled lines and delimited records with physical line/column citations."""

import csv
from dataclasses import replace
from io import StringIO
import re

from ..domain import require
from .equipment import Axes, CONDITIONS, RATINGS, TEST, UNIT, label, observe
from .tokens import Token, cited


def records(text):
    first = next((line for line in text.splitlines() if line.strip()), '')
    delimiter = max((',', ';', '\t', '|'), key=first.count)
    if not first.count(delimiter):
        for number, line in enumerate(text.splitlines(), 1):
            cells = re.split(r'\s{2,}', line.strip()) if not re.search('[:=]', line) else [line]
            yield tuple(Token(cell, f'line:{number}:column:{index}', index)
                        for index, cell in enumerate(cells, 1))
        return
    reader = csv.reader(StringIO(text, newline=''), delimiter=delimiter, strict=True)
    try:
        start = 1
        for fields in reader:
            end = reader.line_num
            span = str(start) if start == end else f'{start}-{end}'
            yield tuple(Token(cell, f'line:{span}:column:{index}', index)
                        for index, cell in enumerate(fields or [''], 1))
            start = end + 1
    except csv.Error as error:
        raise ValueError(f'invalid_csv at line:{reader.line_num}') from error


def labelled(book, heading, value, axes, units):
    name = heading.key
    basis = cited(value, heading)
    if name in ('model', 'model number', 'type', 'model no.'):
        return Axes(model=basis, condition=None if axes.model else axes.condition)
    if name in ('condition', 'test condition', 'conditions'):
        return replace(axes, condition=basis)
    if name in ('plane', 'plane id', 'roof plane'):
        return replace(axes, plane=basis)
    if name in ('string', 'string id', 'home run', 'homerun', 'circuit', 'run'):
        return replace(axes, string=basis)
    if name in ('tracker', 'mppt'):
        return replace(axes, tracker=basis)
    if name in ('period', 'band', 'tou'):
        return replace(axes, period=basis)
    item = label(heading.value)
    if item and item.field == 'equipment':
        current = Axes(model=basis, role=item.scope, condition=None if axes.model else axes.condition)
        observe(book, heading, value, replace(current, condition=None))
        return current
    local = replace(axes, unit=units.resolve(item, axes.condition)) if item else axes
    if item and item.field not in RATINGS:
        if axes.condition and TEST.search(axes.condition.value):
            local = replace(local, condition=None)
    observe(book, heading, value, local)
    return axes


def read_line(book, token, axes, units):
    for match in re.finditer(r'[^;]+', token.text):
        part = match[0].strip()
        locator = f'{token.locator}:char:{match.start() + 1}'
        parts = re.split(r'\s*[:=]\s*', part, maxsplit=1)
        if len(parts) == 2:
            axes = labelled(book, Token(parts[0], locator), Token(parts[1], locator), axes, units)
        elif token.key in CONDITIONS or TEST.search(part):
            axes = replace(axes, condition=Token(part.strip('[]()'), locator))
        elif part:
            book.issue(token, 'unlabelled_text')
    return axes


def legend_entries(entries):
    if len(entries) % 2 == 0 and all(label(entry.value) for entry in entries[::2]):
        for name, unit in zip(entries[::2], entries[1::2]):
            yield cited(name.part(f'{name.value}={unit.value}'), name, unit)
    else:
        yield from entries


class Legends:
    def __init__(self):
        self.fields = {}
        self.bands = []

    def read(self, book, row):
        first = row[0]
        match = re.match(r'^(?:unit legend|legend|units?)\s*(?:[:=]\s*|$)', first.value, re.I)
        if not match:
            return False
        entries = list(row[1:])
        if first.value[match.end():]:
            entries.insert(0, first.part(first.value[match.end():]))
        if entries and all(not entry.value or UNIT.fullmatch(entry.value) for entry in entries):
            self.bands.append(tuple(cited(entry, first) for entry in entries))
            return True
        if first.key == 'unit' and any(entry.key in ('field', 'value', 'model') for entry in entries):
            return False
        for entry in legend_entries(entries):
            for pair in re.split('[;,]', entry.value):
                if pair.strip():
                    self.bind(book, first, entry, pair)
        return True

    def bind(self, book, first, entry, pair):
        parts = re.split(r'\s*(?:[:=]|\bin\b)\s*', pair.strip(), maxsplit=1)
        item = label(parts[0])
        if item and item.unit and len(parts) == 1:
            parts.append(item.unit)
        if not item or len(parts) != 2 or not parts[1]:
            book.issue(entry, 'ambiguous_unit_legend')
            return
        unit = cited(entry.part(parts[1]), first, entry)
        identity = (item.field, item.condition, item.scope)
        prior = self.fields.get(identity)
        if prior and prior.value != unit.value or item.unit and item.unit != unit.value:
            book.issue(entry, 'ambiguous_unit_legend')
            unit = unit.part('ambiguous')
        self.fields[identity] = cited(unit, prior)

    def resolve(self, item, test, *supplied):
        condition = CONDITIONS.get(test.key) if test else item.condition
        matched = [unit for (field, duty, scope), unit in self.fields.items()
                   if field == item.field and (not duty or duty == condition) and (not scope or scope == item.scope)]
        matched.extend(token for token in supplied if token and token.value)
        if not matched:
            return None
        require(len({token.value for token in matched}) == 1, 'incompatible_units')
        return cited(matched[0], *matched[1:])
