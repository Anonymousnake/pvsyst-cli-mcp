"""Read data-only design attachments. No formula evaluation or external link access."""
from __future__ import annotations

import csv
from dataclasses import dataclass
import io
import os
from pathlib import Path
import stat
from zipfile import ZipFile, BadZipFile

from pvsyst_auto.components._pan_text import supplier_pan_text
from pvsyst_auto.project.paths import is_reparse_point, safe_filename
from pvsyst_auto.pvobject import objects


@dataclass(frozen=True)
class SourceBlock:
    text: str
    page: int | None = None
    region: str | None = None


def _local_file(workspace: Path, name: str) -> Path:
    root = workspace.resolve(strict=True)
    path = root
    for part in name.replace('\\', '/').split('/'):
        if part != part.strip() or part in ('', '.', '..') or ':' in part:
            raise ValueError('Source paths must use clean workspace-relative segments, e.g. UserData/readings.csv or Meteo/weather.csv')
        path = path / safe_filename(part, Path(part).suffix)
        if is_reparse_point(path):
            raise ValueError('Source paths cannot contain links, junctions or other reparse points')
    resolved = path.resolve(strict=True)
    if root not in resolved.parents or not stat.S_ISREG(resolved.stat().st_mode):
        raise ValueError('Source must be a regular file inside the workspace')
    return resolved


def checked_meter_file(workspace: Path, folder: str, name: str) -> Path:
    if folder not in {'Results', 'UserHourly', 'UserData'}:
        raise ValueError('Meter folder must be Results, UserHourly or UserData')
    if name != name.strip() or '/' in name or '\\' in name or ':' in name:
        raise ValueError("Expected a .csv filename without directories. For meter_comparison use folder='UserData', csv_name='readings.csv'; "
                         "design_sources uses path='UserData/readings.csv'")
    path = _local_file(workspace, f"{folder}/{safe_filename(name, '.csv')}")
    if path.stat().st_nlink != 1:
        raise ValueError('Meter CSV cannot be a hard link')
    return path


def read_attachment(workspace, name, limit=8 * 1024 * 1024):
    path = _local_file(workspace, name)
    expected = path.stat()
    with path.open('rb') as stream:
        opened = os.fstat(stream.fileno())
        checked = _local_file(workspace, name).stat()
        if (not os.path.samestat(expected, opened) or not os.path.samestat(checked, opened)
                or opened.st_nlink != 1 or not stat.S_ISREG(opened.st_mode)):
            raise ValueError('Source must be one stable, regular workspace file without hard links')
        raw = stream.read(limit + 1)
        final = os.fstat(stream.fileno())
        if (opened.st_mtime_ns, opened.st_size) != (final.st_mtime_ns, final.st_size):
            raise ValueError('Source contents changed during extraction')
    if len(raw) > limit:
        raise ValueError(f'Source exceeds the {limit // 1048576} MiB file limit')
    return path, raw


def supplier_pan_block(raw, entry, summary):
    """Preserve literal text and line/column positions for the equipment table reader."""
    if entry.get('equipment') not in (None, 'module'):
        raise ValueError('Supplier PAN evidence must describe a module')
    text = supplier_pan_text(raw)
    summary.update(format='txt', component_origin='supplier_text', equipment='module')
    return SourceBlock(text, region='Supplier module text')


def spreadsheet(raw, entry):
    """Only accept bounded literal rectangular tables, preserving original row numbers."""
    from openpyxl import load_workbook
    try:
        with ZipFile(io.BytesIO(raw)) as z:
            parts = z.infolist()
            if len(parts) > 256 or sum(i.file_size for i in parts) > 32 * 1024**2:
                raise ValueError('XLSX expanded content exceeds 32 MiB or 256 parts')
            if len({i.filename.casefold() for i in parts}) != len(parts):
                raise ValueError('Duplicate XLSX parts')
            for part in parts:
                name = part.filename.casefold()
                if part.flag_bits & 1 or name.endswith('.bin') or 'externallinks/' in name:
                    raise ValueError('XLSX with macros, external links or encryption is unsupported')
                if name.endswith(('.xml', '.rels')):
                    xml = z.read(part).replace(b'\x00', b'').upper()
                    if b'<!DOCTYPE' in xml or b'<!ENTITY' in xml:
                        raise ValueError('XLSX must not contain document types or XML entities')
        book = load_workbook(io.BytesIO(raw), read_only=True, data_only=False, keep_links=False)
        try:
            sheets = [book[entry['sheet']]] if entry.get('sheet') else [s for s in book if s.sheet_state == 'visible']
            if not 1 <= len(sheets) <= 16:
                raise ValueError('Choose one sheet or supply 1..16 visible worksheets')
            blocks, cells, size = [], 0, 0
            for sheet in sheets:
                sheet.reset_dimensions()
                stream = io.StringIO(newline='')
                writer = csv.writer(stream, lineterminator='\n')
                width = None
                for number, row in enumerate(sheet.iter_rows(), 1):
                    cells += len(row)
                    if number > 6001 or len(row) > 128 or cells > 60000:
                        raise ValueError('Limit workbook to 6001 rows per sheet, 128 columns and 60000 cells total')
                    values = []
                    for cell in row:
                        if cell.data_type in ('f', 'e'):
                            raise ValueError(f'Provide verified literal values for {sheet.title}!{cell.coordinate}')
                        value = '' if cell.value is None else str(cell.value).strip()
                        if '\n' in value or '\r' in value:
                            raise ValueError('XLSX table values must fit on a single line')
                        values.append(value)
                    while values and not values[-1]:
                        values.pop()
                    if values and width is None:
                        width = len(values)
                    if values:
                        values += [''] * (width - len(values))
                    writer.writerow(values)
                    if size + stream.tell() > 300000:
                        raise ValueError('Workbook text exceeds 300,000 characters')
                if width:
                    blocks.append(SourceBlock(stream.getvalue(), region=sheet.title))
                    size += stream.tell()
            if not blocks:
                raise ValueError('Empty XLSX schedule')
            return blocks
        finally:
            book.close()
    except (BadZipFile, KeyError, IndexError, TypeError, AttributeError, OSError, RuntimeError) as exc:
        raise ValueError('Invalid XLSX workbook or sheet selection') from exc
    except Exception as exc:
        if type(exc).__module__.startswith(('xml.', 'lxml.', 'openpyxl.', 'defusedxml.')):
            raise ValueError('Unreadable XLSX part') from exc
        raise


def image_excerpts(raw, entry, report):
    is_png = entry['path'].lower().endswith('.png')
    if not raw.startswith(b'\x89PNG\r\n\x1a\n' if is_png else b'\xff\xd8\xff'):
        raise ValueError('Invalid drawing image signature')
    pieces = entry.get('excerpts', [])
    if not pieces:
        report['questions'].append({'field': 'design_sources.sources.' + entry['id'],
            'message': 'Use vision to transcribe labelled values and String S1 -> INV1/MPPT 1 links with page 1 and the image region.'})
    if any(x['page'] != 1 for x in pieces):
        raise ValueError('Standalone drawing images have one page')
    return [SourceBlock(x['text'], 1, x['region']) for x in pieces]


def project_blocks(raw, ext, summary):
    """Only transfer unambiguous fields. A native grouping is not an as-built terminal map."""
    try:
        text = raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        text = raw.decode('cp1252')
    if '\0' in text or len(text) > 1_000_000:
        raise ValueError('Expected a bounded text PVsyst project or variant')
    blocks = objects(text)
    if not blocks or any(b.problems for b in blocks):
        raise ValueError('Malformed PVsyst project hierarchy')
    lines = []
    for block in blocks:
        for key in ('NomF', 'MeteoFileName'):
            if key in block.fields:
                name = block.one(key)[1]
                if name.lower().endswith(('.met', '.sit')):
                    lines.append(f'{name[-3:]} file: {safe_filename(name, name[-4:])}')
    if ext == 'prj':
        for line in text.splitlines():
            if line.strip().startswith('MeteoFileName='):
                name = line.partition('=')[2].strip()
                if name:
                    lines.append(f"MET file: {safe_filename(name, '.MET')}")
    else:
        arrays = [b for b in blocks if b.object_type == 'pvSubArray']
        orientations = [b for b in blocks if 'FieldType' in b.fields]
        if len(arrays) != 1 or len(orientations) != 1 or orientations[0].one('FieldType')[1] != 'FixedPlane':
            raise ValueError('Variant evidence requires one fixed plane and one subarray. Use a scoped schedule for complex systems')
        array, orient = arrays[0], orientations[0]
        for key, label in [('NModSerie','Modules per string'), ('NStringCh','String count'), ('NInverter','Inverter count'), ('NInvMPPT','Used MPPTs')]:
            lines.append(f'{label}: {int(array.one(key)[1])}')
        for key, label in [('FieldTilt','Tilt'), ('FieldAzim','PVsyst azimuth')]:
            lines.append(f'{label}: {float(orient.one(key)[1])} deg')
        count, used = (int(array.one(k)[1]) for k in ('NStringCh', 'NInvMPPT'))
        if used > 0 and count % used == 0:
            lines.append(f'Strings per MPPT: {count // used}')
        summary['component_files'] = {role: safe_filename(array.one(k)[1], extn) for role, k, extn in
                                      [('module','PVModule','.PAN'), ('inverter','GInverter','.OND')]}
    if not lines:
        raise ValueError('No site or meteorological reference in PVsyst project')
    return [SourceBlock('\n'.join(lines), region='PVsyst project fields')]
