"""Labelled lines and delimited records with physical line/column citations."""

import csv
from dataclasses import replace
from io import StringIO
import re

from ..domain import require
from .equipment import Axes, CONDITIONS, RATINGS, TEST, UNIT, label, observe
from .tokens import Token, cited


QUALIFIED_STC = re.compile(r'(?:^|\. )stc 1000 w/m[2²], am1\.5, 25 °?c\.?$', re.I)
INVERTER_TITLE = re.compile(r'(?:inverter(?: specifications| ratings)?|[^|]+\b(?:drives|inverter)\s*\|'
                            r'\s*signed supply certificate\b.*)', re.I)


def test_condition(token):
    normalized = ' '.join(token.value.strip('[]()').split())
    clause = QUALIFIED_STC.search(normalized)
    if clause and not TEST.search(normalized[:clause.start()]):
        return cited(token.part('STC'), token)
    return token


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
        if axes.role:
            heading = Token(f'{axes.role} model', heading.locator)
            observe(book, heading, value, Axes(role=axes.role, condition=Token('declared', heading.locator)))
        return Axes(model=basis, condition=None if axes.model else axes.condition, role=axes.role)
    if name in ('condition', 'test condition', 'conditions'):
        return replace(axes, condition=test_condition(basis))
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
    isolated = re.match(r'^Disconnected strings:\s*([\w-]+(?:\s*,\s*[\w-]+)*)\.(?:\s|$)', token.value, re.I)
    if isolated and not isolated[1].isdecimal():
        runs = re.split(r'\s*,\s*', isolated[1])
        if len(runs) != len(set(runs)):
            book.issue(token, 'duplicate_disconnected_string')
            return axes
        for run in runs:
            book.add(cited(token.part(run), token), 'string_state', 'disconnected', 'declared', 'string', run)
        return axes
    if re.search(r'\bstc\s+1000\b', token.text, re.I) and len(TEST.findall(token.text)) > 1:
        book.issue(token, 'ambiguous_condition')
        return replace(axes, condition=token)
    for start, end in _clauses(token.text):
        fragment = token.text[start:end]
        start += len(fragment) - len(fragment.lstrip())
        part = fragment.strip().rstrip('.;')
        locator = f'{token.locator}:char:{start + 1}'
        parts = re.split(r'\s*[:=]\s*', part, maxsplit=1)
        if len(parts) == 2:
            axes = labelled(book, Token(parts[0], locator), Token(parts[1], locator), axes, units)
        elif part.strip('[]()').casefold() in CONDITIONS or TEST.search(part):
            condition = test_condition(Token(fragment.strip().strip('[]()'), locator))
            if condition.key not in CONDITIONS:
                condition = Token(part.strip('[]()'), locator)
            axes = replace(axes, condition=condition)
            if condition.key not in CONDITIONS:
                book.issue(token, 'unsupported_condition')
        elif part:
            if site := _site_id(part):
                heading = Token('site', locator)
                observe(book, heading, Token(site, locator), axes)
            elif INVERTER_TITLE.fullmatch(part):
                axes = replace(axes, role='inverter')
            else:
                book.issue(token, 'unlabelled_text')
    return axes


def _site_id(text):
    parts = re.split(r'\s+/\s+', text)
    return parts[1] if len(parts) == 3 and all(parts) and re.fullmatch(r'[\w-]+', parts[1]) else ''


def _clauses(text):
    names = (
        'independent mppts per inverter', 'parallel strings per mppt', 'maximum short circuit current per mppt',
        'maximum operating current per mppt', 'required modules', 'installed modules', 'module model',
        'inverter model', 'mppt per inverter', 'modules per string', 'inverter count', 'site', 'model',
        'condition', 'units', 'unit legend', 'legend', 'pmax', 'pmpp', 'vmp', 'vmpp', 'imp', 'isc', 'voc',
        'operating current', 'short circuit current', 'open circuit voltage', 'maximum power',
        'energized strings', 'energized modules', 'energized terminals', 'required strings',
        'required terminals', 'disconnected strings', 'disconnected modules', 'disconnected terminals',
        'connected dc capacity', 'aggregate active limit',
        'per terminal', 'i_mp,max', 'i_sc,max',
        'trackers', 'inputs', 'terminals', 'total modules', 'modules per plane', 'modules per mppt',
        'approved capacity', 'export limit', 'roof section', 'tariff', 'rate', 'price', 'energy rate',
    )
    pattern = re.compile(r'(?<=\.)\s+((?:' + '|'.join(re.escape(name) for name in names) + r')\s*)(?=[:=])', re.I)
    matches = list(pattern.finditer(text))
    if not matches:
        return tuple((match.start(), match.end()) for match in re.finditer(r'[^;]+', text)) or ((0, len(text)),)
    starts = {0, *(match.start(1) for match in matches)}
    starts.update(match.end() for match in re.finditer(';', text))
    starts = sorted(start for start in starts if start < len(text))
    return tuple((start, end) for start, end in zip(starts, (*starts[1:], len(text))))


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
