"""Read text operators only. Display coordinates start at the visible top left."""

from dataclasses import dataclass
from io import BytesIO
from itertools import groupby
from math import isfinite
from operator import attrgetter

from ..domain import ExtractionBatch, Source, require
from .tables import read_rows
from .tokens import Evidence, Token


@dataclass(frozen=True, slots=True)
class PositionedCell:
    page: int
    x: float
    y: float
    text: str

    def __post_init__(self):
        require(type(self.page) is int and self.page >= 1, 'invalid_page')
        for value in (self.x, self.y):
            require(type(value) in (int, float) and isfinite(value), 'invalid_coordinate')
        require(type(self.text) is str and self.text.strip(), 'blank_cell')


def page_rows(cells):
    row = []
    columns = set()
    for cell in cells:
        if row and (cell.y - baseline > 1.5 or cell.y != baseline and cell.x in columns):
            yield tuple(sorted(row, key=attrgetter('x')))
            row = []
            columns.clear()
        if not row:
            baseline = cell.y
        where = f'page:{cell.page}:x:{cell.x}:y:{cell.y}'
        row.append(Token(cell.text, where, cell.x))
        columns.add(cell.x)
    if row:
        yield tuple(sorted(row, key=attrgetter('x')))


def extract_cells(cells: tuple[PositionedCell, ...], *, source: Source, scope: str) -> ExtractionBatch:
    book = Evidence(source, scope)
    require(type(cells) is tuple and all(type(cell) is PositionedCell for cell in cells),
            'expected positioned cells')
    ordered = sorted(cells, key=attrgetter('page', 'y', 'x', 'text'))
    for page, group in groupby(ordered, key=attrgetter('page')):
        read_rows(book, page_rows(group), 'pdf')
    if not ordered:
        book.diagnostics.append('missing_text_layer: supply positioned text cells')
    return book.batch()


def displayed(page, matrix, text_matrix):
    left, bottom, right, top = map(float, page.cropbox)
    horizontal = text_matrix[4] * matrix[0] + text_matrix[5] * matrix[2] + matrix[4]
    vertical = text_matrix[4] * matrix[1] + text_matrix[5] * matrix[3] + matrix[5]
    rotation = page.rotation % 360
    require(rotation in (0, 90, 180, 270), 'unsupported_page_rotation')
    return {
        0: (horizontal - left, top - vertical),
        90: (vertical - bottom, horizontal - left),
        180: (right - horizontal, vertical - bottom),
        270: (top - vertical, right - horizontal),
    }[rotation]


def text_layer(data):
    try:
        from pypdf import PdfReader
        from pypdf.errors import PyPdfError
    except ImportError as error:
        raise ValueError('pdf_reader_unavailable: supply positioned text cells') from error
    cells = []
    origins = []

    def before(operator, operands, matrix, text_matrix):
        if operator in (b'Tj', b'TJ') and not origins:
            origins.append(displayed(page, matrix, text_matrix))

    def visit(text, matrix, text_matrix, font, size):
        if text.strip():
            coordinates = origins.pop() if origins else displayed(page, matrix, text_matrix)
            cells.append(PositionedCell(number, *coordinates, text.strip()))

    require(data.startswith(b'%PDF-'), 'invalid_pdf')
    try:
        reader = PdfReader(BytesIO(data), strict=True)
        require(not reader.is_encrypted, 'encrypted_pdf: supply authorized text layer')
        for number, page in enumerate(reader.pages, 1):
            origins.clear()
            page.extract_text(visitor_operand_before=before, visitor_text=visit)
    except (PyPdfError, KeyError, IndexError, TypeError, OverflowError) as error:
        raise ValueError('invalid_pdf_text_layer') from error
    return tuple(cells)
