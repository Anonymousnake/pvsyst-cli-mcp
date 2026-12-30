"""Delimited text cells with one-based physical line and column locations."""

import csv
from dataclasses import dataclass
from io import StringIO

from ..domain import require


@dataclass(frozen=True, slots=True)
class TableCell:
    row: int
    col: int
    locator: str
    raw: str


def _delimiter(text):
    """Consider separators only outside quoted fields of the first nonblank record."""
    separators = set()
    quoted = False
    for char in text:
        if char == '"':
            quoted = not quoted
        elif not quoted and char in ',;\t':
            separators.add(char)
        elif not quoted and char in '\r\n':
            break
    require(len(separators) <= 1, 'ambiguous_table_delimiter')
    return next(iter(separators), ',')


def extract_table_rows(text: str) -> tuple[tuple[TableCell, ...], ...]:
    """Keep empty cells, original field whitespace and quoted line endings after CSV decoding."""
    require(type(text) is str and '\0' not in text, 'expected_table_text')
    text = text.removeprefix('\ufeff')
    separator = _delimiter(text.lstrip('\r\n'))
    reader = csv.reader(StringIO(text, newline=''), delimiter=separator, strict=True)
    rows = []
    start = 1
    try:
        for fields in reader:
            end = reader.line_num
            span = str(start) if start == end else f'{start}-{end}'
            rows.append(tuple(TableCell(start, index, f'line:{span}:column:{index}', field)
                              for index, field in enumerate(fields or [''], 1)))
            start = end + 1
    except csv.Error as error:
        raise ValueError(f'invalid_csv at line:{reader.line_num}') from error
    return tuple(rows)


def read_rows(book, rows, kind):
    """Surface unbound positioned rows without making field or authority claims."""
    for row in rows:
        if any(cell.value for cell in row):
            book.issue(row[0], f'needs_binding:{kind}')
