"""Delimited text cells and OOXML spreadsheets with physical cell locations."""

import csv
from dataclasses import dataclass
from io import BytesIO, StringIO
from posixpath import normpath
import xml.etree.ElementTree as ET
from zipfile import BadZipFile, ZipFile

from ..domain import require


_MAX_XLSX_XML_BYTES = 16 * 1024 * 1024
_MAX_XLSX_CELLS = 200_000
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


def _xml_part(archive, name, budget):
    info = archive.getinfo(name)
    require(info.file_size <= budget[0], 'xlsx_xml_limit_exceeded')
    raw = archive.read(info)
    require(len(raw) <= budget[0], 'xlsx_xml_limit_exceeded')
    budget[0] -= len(raw)
    head = raw[:4096].upper()
    require(b'<!DOCTYPE' not in head and b'<!ENTITY' not in head, 'unsafe_xlsx_xml')
    try:
        return ET.fromstring(raw)
    except ET.ParseError as error:
        raise ValueError(f'invalid_xlsx_xml:{name}') from error


def _cell_coords(ref, fallback_row, fallback_col):
    if not ref:
        return fallback_row, fallback_col, f'R{fallback_row}C{fallback_col}'
    letters, digits = [], []
    for ch in ref:
        if ch.isascii() and ch.isalpha() and not digits:
            letters.append(ch.upper())
        elif ch.isascii() and ch.isdigit():
            digits.append(ch)
        else:
            raise ValueError(f'invalid_cell_ref:{ref}')
    require(letters and digits, f'invalid_cell_ref:{ref}')
    col = 0
    for ch in letters:
        col = col * 26 + (ord(ch) - 64)
    return int(''.join(digits)), col, ''.join(letters) + ''.join(digits)


def _shared_strings(archive, names, budget):
    if 'xl/sharedStrings.xml' not in names:
        return ()
    root = _xml_part(archive, 'xl/sharedStrings.xml', budget)
    items = []
    for entry in root:
        if _tag(entry) == 'si':
            items.append(''.join(node.text or '' for node in entry.iter() if _tag(node) == 't'))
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
        text = ''.join(node.text or '' for node in cell.iter() if _tag(node) == 't')
        return text, False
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
    for r_idx, row_node in enumerate(sheet_data, 1):
        if _tag(row_node) != 'row':
            continue
        cells = []
        for c_idx, cell in enumerate(row_node, 1):
            if _tag(cell) != 'c':
                continue
            cell_budget[0] -= 1
            require(cell_budget[0] >= 0, 'xlsx_cell_limit_exceeded')
            row_no, col_no, ref = _cell_coords(cell.attrib.get('r', ''), r_idx, c_idx)
            value, uncomputed = _cell_value(cell, shared)
            if uncomputed:
                issues.append(('extraction_gap', f'sheet:{name}!{ref}',
                               'Formula cell has no cached value; recalculate and resave the workbook.'))
            elif value != '':
                cells.append(TableCell(row_no, col_no, f'sheet:{name}!{ref}', value))
        if cells:
            rows.append(tuple(cells))
    return tuple(rows), tuple(issues)


def _workbook_part_issues(names):
    issues = []
    for name in sorted(names):
        lower = name.lower()
        if lower.startswith(('xl/comments', 'xl/threadedcomments/')):
            issues.append(('extraction_gap', name, 'Worksheet comments are not extracted.'))
        elif lower.startswith(('xl/drawings/', 'xl/charts/', 'xl/pivottables/')):
            issues.append(('unsupported_format', name, 'Embedded drawings, charts, or pivot tables are not extracted.'))
    return issues


def extract_xlsx(data: bytes) -> XlsxExtraction:
    """Extract visible OOXML worksheet cells and report hidden/unsupported workbook parts."""
    require(type(data) is bytes and data, 'expected_xlsx_bytes')
    try:
        archive_ctx = ZipFile(BytesIO(data))
    except BadZipFile as error:
        raise ValueError('invalid_xlsx_archive') from error
    with archive_ctx as archive:
        names = set(archive.namelist())
        budget = [_MAX_XLSX_XML_BYTES]
        cell_budget = [_MAX_XLSX_CELLS]
        shared = _shared_strings(archive, names, budget)
        sheets, issues = [], _workbook_part_issues(names)
        for name, state, target in _sheet_targets(archive, names, budget):
            if state != 'visible':
                issues.append(('extraction_gap', f'sheet:{name}', f'Hidden worksheet ({state}) was excluded.'))
                continue
            require(target in names, f'missing_xlsx_sheet:{target}')
            rows, sheet_issues = _sheet_rows(_xml_part(archive, target, budget), name, shared, cell_budget)
            issues.extend(sheet_issues)
            if rows:
                sheets.append(XlsxSheet(name, rows))
    return XlsxExtraction(tuple(sheets), tuple(issues))
