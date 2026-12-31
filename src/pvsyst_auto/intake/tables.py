"""Delimited text cells and OOXML spreadsheets with physical cell locations."""

import csv
from dataclasses import dataclass
from io import BytesIO, StringIO
from posixpath import normpath
import xml.etree.ElementTree as ET
from xml.parsers import expat
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, LargeZipFile, ZipFile
import zlib

from ..domain import require


_MAX_XLSX_XML_BYTES = 16 * 1024 * 1024
_MAX_XLSX_CELLS = 200_000
_MAX_ROW = 1_048_576
_MAX_COLUMN = 16_384
_REL_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"


@dataclass(frozen=True, slots=True)
class TableCell:
    row: int
    col: int
    locator: str
    raw: str


@dataclass(frozen=True, slots=True)
class XlsxSheet:
    name: str
    rows: tuple[tuple[TableCell, ...], ...]


@dataclass(frozen=True, slots=True)
class XlsxExtraction:
    """Each issue is a (code, locator, detail) tuple in workbook order."""

    sheets: tuple[XlsxSheet, ...]
    issues: tuple[tuple[str, str, str], ...]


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


def _tag(element):
    return element.tag.rpartition('}')[2]


@dataclass(slots=True)
class _CellBudget:
    remaining: int
    sheet_name_chars: int

    def charge(self, name):
        self.remaining -= 1
        # Each cell locator repeats the untrusted sheet name.
        self.sheet_name_chars -= len(name)
        require(self.remaining >= 0 and self.sheet_name_chars >= 0, 'xlsx_cell_limit_exceeded')


def _unsafe_declaration(*args):
    raise ValueError('unsafe_xlsx_xml')


def _xml_part(archive, name, budget):
    """Check each chunk with Expat before letting ElementTree consume it."""
    info = archive.getinfo(name)
    guard = expat.ParserCreate()
    guard.StartDoctypeDeclHandler = _unsafe_declaration
    guard.EntityDeclHandler = _unsafe_declaration
    guard.UnparsedEntityDeclHandler = _unsafe_declaration
    guard.NotationDeclHandler = _unsafe_declaration
    tree = ET.XMLParser()
    with archive.open(info, 'r') as member:
        while chunk := member.read(min(64 * 1024, budget[0] + 1)):
            require(len(chunk) <= budget[0], 'xlsx_xml_limit_exceeded')
            budget[0] -= len(chunk)
            guard.Parse(chunk, False)
            tree.feed(chunk)
    guard.Parse(b'', True)
    return tree.close()


def _row_number(raw):
    require(1 <= len(raw) <= 7 and raw.isascii() and raw.isdecimal(), 'invalid_xlsx_row')
    number = int(raw)
    require(1 <= number <= _MAX_ROW, 'invalid_xlsx_row')
    return number


def _cell_coords(ref, fallback_row, fallback_col):
    if ref is None:
        require(1 <= fallback_col <= _MAX_COLUMN, 'invalid_cell_ref')
        col, letters = fallback_col, ''
        while col:
            col, digit = divmod(col - 1, 26)
            letters = chr(65 + digit) + letters
        return fallback_row, fallback_col, f'{letters}{fallback_row}'
    require(2 <= len(ref) <= 10 and ref.isascii(), 'invalid_cell_ref')
    letters = ref.rstrip('0123456789').upper()
    digits = ref[len(letters):]
    require(letters.isalpha() and digits and digits[0] != '0', f'invalid_cell_ref:{ref}')
    col = 0
    for ch in letters:
        col = col * 26 + ord(ch) - 64
    require(col <= _MAX_COLUMN, f'invalid_cell_ref:{ref}')
    return _row_number(digits), col, ref.upper()


def _rich_text(container):
    """Only direct text and rich runs contribute to the value, never phonetic runs (rPh)."""
    return ''.join(node.text or '' for child in container if _tag(child) in ('t', 'r')
                   for node in child.iter() if _tag(node) == 't')


def _shared_strings(archive, names, budget):
    if 'xl/sharedStrings.xml' not in names:
        return ()
    root = _xml_part(archive, 'xl/sharedStrings.xml', budget)
    items = []
    for entry in root:
        if _tag(entry) == 'si':
            items.append(_rich_text(entry))
    return tuple(items)


def _sheet_targets(archive, names, budget):
    require('xl/workbook.xml' in names and 'xl/_rels/workbook.xml.rels' in names, 'invalid_xlsx_workbook')
    rels = {}
    for rel in _xml_part(archive, 'xl/_rels/workbook.xml.rels', budget):
        if _tag(rel) == 'Relationship' and rel.attrib.get('Id') and rel.attrib.get('Target'):
            target = rel.attrib['Target'].lstrip('/')
            rels[rel.attrib['Id']] = target if target.startswith('xl/') else normpath('xl/' + target)
    entries = []
    for node in _xml_part(archive, 'xl/workbook.xml', budget).iter():
        if _tag(node) == 'sheet':
            name = node.attrib.get('name', '')
            rel_id = node.attrib.get(_REL_NS, '')
            require(name and rel_id in rels, 'invalid_xlsx_sheet_ref')
            entries.append((name, node.attrib.get('state', 'visible'), rels[rel_id]))
    return tuple(entries)


def _cell_value(cell, shared):
    kind = cell.attrib.get('t', '')
    formula = next((child for child in cell if _tag(child) == 'f'), None)
    value_node = next((child for child in cell if _tag(child) == 'v'), None)
    if kind == 'inlineStr':
        return ''.join(_rich_text(child) for child in cell if _tag(child) == 'is'), False
    raw = None if value_node is None else (value_node.text or '')
    if formula is not None and (raw is None or raw == ''):
        return '', True
    if raw is None:
        return '', False
    if kind == 's':
        require(raw.isascii() and raw.isdecimal(), 'invalid_shared_string_index')
        index = int(raw)
        require(0 <= index < len(shared), 'shared_string_out_of_range')
        return shared[index], False
    if kind == 'b':
        return ('TRUE' if raw == '1' else 'FALSE'), False
    return raw, False


def _sheet_rows(root, name, shared, cell_budget):
    rows, issues = [], []
    sheet_data = next((node for node in root if _tag(node) == 'sheetData'), None)
    if sheet_data is None:
        return (), ()
    row_no = 0
    for row_node in sheet_data:
        if _tag(row_node) != 'row':
            continue
        cells = []
        occupied = set()
        row_no = _row_number(row_node.get('r', str(row_no + 1)))
        col_no = 0
        for cell in row_node:
            if _tag(cell) != 'c':
                continue
            cell_budget.charge(name)
            row, col, ref = _cell_coords(cell.get('r'), row_no, col_no + 1)
            if not col_no and 'r' not in row_node.attrib:
                row_no = row
            require(row == row_no and col not in occupied, f'invalid_cell_ref:{ref}')
            occupied.add(col)
            col_no = col
            value, uncomputed = _cell_value(cell, shared)
            if uncomputed:
                issues.append(('extraction_gap', f'sheet:{name}!{ref}',
                               'Formula cell has no cached value; recalculate and resave the workbook.'))
            elif value != '':
                cells.append(TableCell(row_no, col_no, f'sheet:{name}!{ref}', value))
        if cells:
            rows.append(tuple(sorted(cells, key=lambda cell: cell.col)))
    return tuple(rows), tuple(issues)


def _workbook_part_issues(names):
    issues = []
    for name in sorted(names):
        lower = name.lower()
        if lower.startswith(('xl/comments', 'xl/threadedcomments/')):
            issues.append(('extraction_gap', name, 'Worksheet comments are not extracted.'))
        elif lower.startswith(('xl/drawings/', 'xl/charts/', 'xl/chartsheets/', 'xl/pivottables/')):
            issues.append(('unsupported_format', name, 'Embedded drawings, charts, or pivot tables are not extracted.'))
    return issues


def _workbook(archive):
    names = set()
    for info in archive.infolist():
        require(info.compress_type in (ZIP_STORED, ZIP_DEFLATED), 'unsupported_xlsx_compression')
        require(not info.flag_bits & 1 and info.filename not in names, 'invalid_xlsx_archive')
        names.add(info.filename)
    budget = [_MAX_XLSX_XML_BYTES]
    cell_budget = _CellBudget(_MAX_XLSX_CELLS, _MAX_XLSX_XML_BYTES)
    shared = _shared_strings(archive, names, budget)
    sheets, issues = [], _workbook_part_issues(names)
    for name, state, target in _sheet_targets(archive, names, budget):
        if state != 'visible':
            issues.append(('extraction_gap', f'sheet:{name}', f'Included hidden worksheet ({state}).'))
        require(target in names, f'missing_xlsx_sheet:{target}')
        rows, sheet_issues = _sheet_rows(_xml_part(archive, target, budget), name, shared, cell_budget)
        issues.extend(sheet_issues)
        if rows:
            sheets.append(XlsxSheet(name, rows))
    return XlsxExtraction(tuple(sheets), tuple(issues))


def extract_xlsx(data: bytes) -> XlsxExtraction:
    """Extract readable OOXML cells and report hidden sheets and unsupported workbook parts."""
    require(type(data) is bytes and data, 'expected_xlsx_bytes')
    try:
        with ZipFile(BytesIO(data)) as archive:
            return _workbook(archive)
    except (BadZipFile, LargeZipFile, zlib.error, EOFError, RuntimeError, ET.ParseError, expat.ExpatError,
            LookupError, UnicodeError) as error:
        raise ValueError('invalid_xlsx_archive') from error
