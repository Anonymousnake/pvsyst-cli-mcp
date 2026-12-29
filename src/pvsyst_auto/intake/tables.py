"""Shared table reader. Column identity follows position, never compacted row order."""

from dataclasses import dataclass, replace
import re

from ..domain import FIELD_SPECS, require
from .commercial import commercial
from .equipment import Axes, CONDITIONS, TEST, UNIT, label, observe
from .registers import CONTEXT, leads, register
from .text import Legends, labelled, read_line
from .tokens import Token, cited, key


PROPERTIES = {'parameter', 'property', 'field', 'quantity', 'duty', 'characteristic', 'description', 'rating'}
MODELS = {'model', 'models', 'module model', 'inverter model', 'model number', 'module type', 'type'}
META = PROPERTIES | {'condition', 'test condition', 'section', 'unit', 'units', 'basis', 'notes'}


@dataclass(frozen=True, slots=True)
class Column:
    heading: Token
    model: Token | None
    condition: Token | None


def align(headings, row):
    positions = [head.x for head in headings]
    require(len(positions) == len(set(positions)), 'ambiguous_headers')
    assigned = {}
    for token in row:
        distances = sorted((abs(token.x - pos), index) for index, pos in enumerate(positions))
        distance, index = distances[0]
        require(index not in assigned, 'ambiguous_column')
        if len(distances) > 1:
            require(distance < distances[1][0], 'ambiguous_column')
            nearest = min(abs(positions[index] - pos) for pos in positions if pos != positions[index])
            require(distance < nearest / 2, 'unbound_column')
        assigned[index] = token
    return tuple(assigned.get(index, head.part('')) for index, head in enumerate(headings))


def condition_cell(token):
    return token.key in CONDITIONS or TEST.fullmatch(token.value) is not None


def column(head, axes):
    if condition_cell(head):
        return Column(head, axes.model, head)
    match = re.fullmatch(r'(.+?)[\s(\[]+(STC|operating|NMOT|NOCT|PTC)[)\]]?', head.value, re.I)
    if match:
        return Column(head, head.part(match[1].strip()), head.part(match[2]))
    return Column(head, head, axes.condition)


def matrix_header(row):
    if len(row) < 2 or row[0].key not in MODELS | PROPERTIES | {'condition', 'section'}:
        return False
    if any(token.key == 'value' for token in row):
        return False
    if row[0].key in ('condition', 'section'):
        return row[1].key in PROPERTIES
    if row[0].key in MODELS and any(label(token.value) or token.key in ('condition', 'item', 'role')
                                    for token in row[1:]):
        return False
    return any(token.key not in META for token in row[1:])


def matrix_axes(row, axes):
    first = row[0].key
    prefix = [row[0]]
    while len(prefix) < len(row) and row[len(prefix)].key in META - {'basis', 'notes'}:
        prefix.append(row[len(prefix)])
    end = len(row) - int(row[-1].key in ('basis', 'notes'))
    require(len(prefix) < end, 'missing_model')
    names = ['unit' if head.key == 'units' else head.key for head in prefix]
    require(len(names) == len(set(names)), 'ambiguous_headers')
    columns = tuple(column(head, axes) for head in row[len(prefix):end])
    role = axes.role
    if first in ('module model', 'module type', 'condition'):
        role = 'module'
    elif first in ('inverter model', 'section'):
        role = 'inverter'
    return Matrix(tuple(prefix), columns, tuple(row[end:]), role)


def row_label(axes, basis):
    heading = next((token for name, token in axes.items() if name in PROPERTIES | MODELS), None)
    require(heading, 'missing_field')
    section = axes.get('section')
    if section and section.key == 'input' and heading.key in ('operating ceiling', 'short circuit ceiling'):
        require(basis and basis.key == 'per mppt', 'ambiguous_current_scope')
        name = heading.key.replace('ceiling', 'current per MPPT')
        return cited(heading.part(name), heading, section, basis)
    if section and section.key in ('mppt', 'tracker', 'per mppt'):
        return cited(heading.part(heading.value + ' per MPPT'), section)
    if basis and TEST.search(basis.value):
        require(basis.key in CONDITIONS, 'unsupported_condition')
        test = axes.get('condition')
        require(not test or CONDITIONS.get(test.key) == CONDITIONS[basis.key], 'ambiguous_condition')
        axes['condition'] = cited(basis, test)
    return heading


@dataclass(frozen=True, slots=True)
class Matrix:
    prefix: tuple[Token, ...]
    columns: tuple[Column, ...]
    suffix: tuple[Token, ...]
    role: str

    def subhead(self, row):
        tests = tuple(token for token in row if token.value and token.key not in ('condition', 'test condition'))
        require(tests and len(tests) % len(self.columns) == 0, 'ambiguous_condition_axis')
        width = len(tests) // len(self.columns)
        result = []
        for index, parent in enumerate(self.columns):
            group = tests[index * width:(index + 1) * width]
            require(all(condition_cell(token) for token in group), 'ambiguous_condition_axis')
            if parent.condition:
                require(all(token.key == parent.condition.key for token in group), 'ambiguous_condition')
            if width == 1:
                aligned = align(tuple(col.heading for col in self.columns) + self.prefix, group)
                require(aligned[index].value, 'unbound_condition')
            else:
                require(group[0].x <= parent.heading.x <= group[-1].x, 'unbound_condition')
            for token in group:
                result.append(Column(token, parent.model, token))
        return replace(self, columns=tuple(result))

    def read(self, book, row, legends, positioned):
        headers = self.prefix + tuple(col.heading for col in self.columns) + self.suffix
        require(positioned or len(row) == len(headers), 'incomplete_row')
        adjacent = None
        if positioned and len(self.prefix) == 1 and len(row) > 2 and row[1].x <= (row[0].x + headers[1].x) / 2:
            if UNIT.fullmatch(row[1].value):
                adjacent = row[1]
                row = (row[0], *row[2:])
        values = align(headers, row)
        axes = {head.key: cited(token, head) for head, token in zip(self.prefix, values) if token.value}
        basis = cited(values[-1], self.suffix[0]) if self.suffix else None
        heading = row_label(axes, basis)
        item = label(heading.value)
        require(item, 'unknown_field')
        require(FIELD_SPECS[item.field].authority == 'manufacturer', 'wrong_field_scope')
        unit = axes.get('unit') or axes.get('units') or adjacent
        test = axes.get('condition') or axes.get('test condition')
        bands = [align(headers, band)[len(self.prefix):] for band in legends.bands]
        self.emit(book, heading, values[len(self.prefix):], unit, test, item, legends, bands)

    def emit(self, book, heading, values, unit, test, item, legends, bands):
        identities = []
        for col in self.columns:
            axis = test or col.condition
            duty = CONDITIONS.get(axis.key, axis.key) if axis else item.condition
            identities.append((col.model.key if col.model else '', duty))
        require(len(identities) == len(set(identities)), 'ambiguous_model_condition')
        for index, (col, token) in enumerate(zip(self.columns, values)):
            if test and col.condition and CONDITIONS.get(test.key) != CONDITIONS.get(col.condition.key):
                book.issue(token, 'ambiguous_condition')
                continue
            condition = test or col.condition
            try:
                bound = legends.resolve(item, condition, unit, *(band[index] for band in bands))
                observe(book, heading, token, Axes(col.model, condition, self.role, unit=bound))
            except ValueError as error:
                book.issue(token, str(error))


def wrapped(rows):
    pending = None
    for row in rows:
        if pending:
            combined = join_rows(pending, row)
            if combined:
                yield combined
                pending = None
                continue
            yield pending
        pending = row
    if pending:
        yield pending


def join_rows(previous, row):
    if not row or not previous:
        return None
    first = previous[0]
    if len(previous) == 1 and not re.search(r'[:=]', first.text) and abs(first.x - row[0].x) <= 2:
        joined = f'{first.value} {row[0].value}'
        if not condition_cell(first) and (label(joined) or key(joined) in MODELS | PROPERTIES):
            return (cited(first.part(joined), row[0]), *row[1:])
    if matrix_header(previous) and any(token.value.endswith('-') for token in previous[1:]):
        if len(row) == len(previous) - 1 and all(abs(head.x - tail.x) <= 2 for head, tail in zip(previous[1:], row)):
            return (first, *(cited(head.part(head.value + tail.value), tail)
                             for head, tail in zip(previous[1:], row)))
    return None


def register_header(row):
    names = {token.key for token in row}
    if 'line' in names and names & {'west frames', 'east frames', 'west x m', 'low y m'}:
        return True
    if names & {'device', 'inverter'} and any(re.match(r'(?:mppt|tracker) ', name) for name in names):
        return True
    if 'value' in names and names & (PROPERTIES | {'key', 'label'}):
        return True
    if names & (CONTEXT | {'line', 'position', 'quantity', 'qty', 'modules', 'plane id'}):
        return any(token.key in CONTEXT or label(token.value) for token in row[1:])
    return all(label(token.value) for token in row)


def repeated_header(headers, row):
    names = {token.key for token in row}
    if len(row) == len(headers) and names == {token.key for token in headers}:
        return True
    return {'model', 'condition'} <= names and any(label(token.value) for token in row)


def condition_row(row):
    cells = [token for token in row if token.value and token.key not in ('condition', 'test condition')]
    return cells and all(condition_cell(token) for token in cells)


class Reader:
    def __init__(self, book, kind, legends):
        self.book = book
        self.kind = kind
        self.legends = legends
        self.axes = Axes()
        self.matrix = None
        self.headers = None

    def read(self, row):
        first = row[0]
        if self.headers and repeated_header(self.headers, row):
            self.headers = row
        elif self.headers:
            values = align(self.headers, row) if self.kind == 'pdf' else row
            register(self.book, self.headers, values, self.kind, self.legends)
        elif self.matrix and not matrix_header(row) and (condition_row(row) or first.key in ('condition', 'test condition')):
            previous = self.matrix
            self.matrix = None
            self.matrix = previous.subhead(row)
        elif matrix_header(row):
            self.headers = None
            self.matrix = matrix_axes(row, self.axes)
        elif len(row) > 1 and register_header(row):
            self.matrix = None
            self.headers = row
        elif self.matrix:
            self.matrix.read(self.book, row, self.legends, self.kind == 'pdf')
        elif len(row) == 1:
            self.axes = read_line(self.book, first, self.axes, self.legends)
        elif len(row) == 2:
            self.axes = labelled(self.book, first, row[1], self.axes, self.legends)
        elif len(row) == 3 and UNIT.fullmatch(row[-1].value):
            observe(self.book, first, row[1], replace(self.axes, unit=row[-1]))
        else:
            self.book.issue(first, 'missing_table_axes')


def table_blocks(rows):
    block = []
    matrix = False
    for row in wrapped(rows):
        empty = not any(token.value for token in row)
        header = not empty and matrix_header(row)
        if empty or header and matrix:
            yield block
            block = []
            matrix = False
        if not empty:
            matrix = matrix or header
            block.append(row)
    if block:
        yield block


def read_rows(book, rows, kind):
    if kind in ('csv', 'commercial'):
        rows = iter(rows)
        first = next(rows, ())
        names = {token.key for token in first}
        if 'station id' in names and names & {'interval start', 'record time', 'timestamp'}:
            book.issue(first[0], 'weather_series: use extract_weather with a fixed offset and cadence')
            return
        rows = (first, *rows) if first else ()
        if 'circuit ref' in names or {'month', 'price per kwh'} <= names:
            try:
                if 'circuit ref' in names:
                    leads(book, rows)
                else:
                    commercial(book, rows)
            except ValueError as error:
                book.issue(first[0], str(error))
            return
    for block in table_blocks(rows):
        units = Legends()
        body = [row for row in block if not units.read(book, row)]
        reader = Reader(book, kind, units)
        for row in body:
            try:
                reader.read(row)
            except ValueError as error:
                book.issue(row[0], str(error))
