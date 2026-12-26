"""Join installed schedules and complete termination registers to cited source rows."""
from __future__ import annotations

import csv
import re
from collections import defaultdict

from ._design_facts_extract import _Record, _TAG, _issue, _key
from ._equipment_catalog import model_code
from ._equipment_text import retired_sections, superseded


_ITEMS = {'pv module': 'module', 'module': 'module', 'string inverter': 'inverter',
          'inverter': 'inverter', 'converter': 'inverter'}
_BAY_FIELDS = {'record', 'tables_in_bay', 'courses_per_table', 'columns_per_table', 'converter_tag'}


def _cite(source, block, number):
    return source.evidence(_Record('', '', block, number, source.entry.get('group'), None,
                                   original=block.text.splitlines()[number - 1].strip()[:320]))


def _register(source, block, number, line, model, column, role=None, maker=None):
    if not model_code(model):
        raise ValueError(f'Expected one exact installed model at line {number}')
    group = source.entry.get('group')
    original = line.strip()[:320]
    yield source, _Record('installed_article', model, block, number, group, role, column=column, original=original)
    if maker and role:
        yield source, _Record('manufacturer', maker, block, number, group, role, model, 'maker', original=original)


def _receipts(source, block, lines, rows, runs, positions):
    for number, data in rows:
        role = _ITEMS.get(_key(data['item']))
        if not role or not re.fullmatch(r'yes|true|accepted|1|\d{4}-\d{2}-\d{2}', data['accepted'], re.I):
            continue
        yield from _register(source, block, number, lines[number - 1], data['order_code'], 'order_code', role, data.get('maker'))
        scope = data.get('quantity_scope', '')
        count = data.get('quantity', '')
        if role == 'module' and (match := re.fullmatch(r'per (\w+) run in every row', scope, re.I)):
            runs[_key(match[1])].append((source, block, number, count))
        elif role == 'inverter' and _key(scope) == 'at this position' and count == '1':
            positions.append(_key(data.get('location', '')))


def _termination(source, block, lines, runs, positions):
    series = re.search(r'\b(?:each|every) run(?: on [\w.-]+)? is (?:one|a single) series (?:circuit|string)\b', block.text, re.I)
    if not series or not runs or not positions:
        return
    group = source.entry.get('group')
    for start, text in enumerate(lines):
        header = re.split(r'\s{2,}|\t', text.strip())
        if len(header) < 2 or _key(header[0]) not in {'position', 'inverter'}:
            continue
        if not all(re.fullmatch(r'MPPT\s+\d+', cell, re.I) for cell in header[1:]):
            continue
        if len(set(map(_key, header))) != len(header):
            raise ValueError('Duplicate MPPT headings in termination register')
        mapped, tags, kinds, links = [], set(), set(), []
        for number, line in enumerate(lines[start + 1:], start + 2):
            if not line.strip():
                break
            cells = re.split(r'\s{2,}|\t', line.strip())
            if len(cells) != len(header) or not re.fullmatch(_TAG, cells[0]):
                raise ValueError(f'Invalid termination register at line {number}')
            mapped.append(_key(cells[0]))
            for column, cell in zip(header[1:], cells[1:]):
                for tag in cell.split():
                    key = _key(tag)
                    matches = [kind for kind in runs if key.endswith(kind)]
                    if len(matches) != 1 or not re.fullmatch(_TAG, tag) or key in tags:
                        raise ValueError(f'Ambiguous or repeated string termination at line {number}')
                    tags.add(key)
                    kinds.update(matches)
                    link = f'String {tag} -> {cells[0]}/{column}'
                    links.append(_Record('string_connection', link, block, number, group, None,
                                         column=column, original=line.strip()))
        if sorted(mapped) != sorted(positions) or len(mapped) != len(set(mapped)) or kinds != set(runs):
            raise ValueError('Installed positions and run types do not match the termination register')
        proof = _cite(source, block, block.text.count('\n', 0, series.start()) + 1)
        for records in runs.values():
            for other, receipt, number, count in records:
                yield other, _Record('modules_per_string', count, receipt, number, group, None, column='quantity',
                                     rating_evidence=(('series_source', proof),))
        for link in links:
            yield source, link


def _bay_wiring(source, block, rows, texts):
    references = {data['record'] for _, data in rows}
    if len(references) != 1 or '' in references:
        return
    reference = re.escape(references.pop())
    proofs = {}
    for other, document, _ in texts:
        text = document.text
        if not re.search(rf'(?<![\w-]){reference}(?![\w-])', text, re.I):
            continue
        for name, pattern in (
            ('coverage', r'\ball (?:listed |installed )?tables are (?:complete|fully populated)\b[.;,]?\s+no (?:spare|empty|unused)\b'),
            ('series', r'\b(?:each|every) course,? all positions in series\b'),
            ('lower', r'\blower course, all positions in series\b'),
            ('upper', r'\bupper course, all positions in series\b'),
            ('parallel', r'\btwo inputs (?:are )?parallel(?:ed)? on (?:the |one )?independent tracker (?:per table|with the same\s+number as the table)\b'),
        ):
            if match := re.search(pattern, text, re.I):
                proofs[name] = _cite(other, document, text.count('\n', 0, match.start()) + 1)
    if 'coverage' not in proofs or not ('series' in proofs or {'lower', 'upper'} <= proofs.keys()):
        return
    tags = set()
    group = source.entry.get('group')
    for number, data in rows:
        tag = data['converter_tag']
        counts = [data[key] for key in ('tables_in_bay', 'courses_per_table', 'columns_per_table')]
        if not re.fullmatch(_TAG, tag) or _key(tag) in tags or not all(re.fullmatch(r'[1-9]\d{0,2}', value) for value in counts):
            raise ValueError(f'Duplicate converter or incomplete bay register at line {number}')
        tags.add(_key(tag))
        tables, courses, columns = map(int, counts)
        if courses != 2 or 'parallel' not in proofs or tables > 256:
            raise ValueError('Confirm course coverage and tracker assignment for every table')
        yield source, _Record('modules_per_string', str(columns), block, number, group, None, column='columns_per_table',
                              rating_evidence=(('wiring_sources', proofs),))
        for index in range(1, tables + 1):
            yield source, _Record('feeder_summary', f'{tag}/MPPT {index}: {courses}', block, number, group, None,
                                  column='courses_per_table', rating_evidence=(('wiring_sources', proofs),))


def _scope_records(documents, models):
    runs, positions, bays, texts = defaultdict(list), [], [], []
    for source, block in documents:
        lines = block.text.splitlines()
        if not lines or retired_sections(block.text):
            continue
        if source.format == 'csv':
            header = [_key(cell) for cell in next(csv.reader([lines[0]]))]
            fields = set(header)
            receipt = {'item', 'accepted', 'order_code'} <= fields
            if not receipt and not _BAY_FIELDS <= fields:
                continue
            reader = csv.reader(lines, strict=True)
            next(reader)
            rows = []
            for cells in reader:
                if not cells:
                    continue
                if len(cells) != len(header) or len(fields) != len(header):
                    raise ValueError(f'Invalid installation register at line {reader.line_num}')
                rows.append((reader.line_num, dict(zip(header, map(str.strip, cells)))))
            if receipt:
                yield from _receipts(source, block, lines, rows, runs, positions)
            else:
                bays.append((source, block, rows))
            continue
        texts.append((source, block, lines))
        index = None
        for number, line in enumerate(lines, 1):
            cells = re.split(r'\s{2,}|\t', line.strip())
            keys = list(map(_key, cells))
            if 'installed designation' in keys:
                index = keys.index('installed designation')
            elif index is not None:
                if index >= len(cells):
                    index = None
                    continue
                words = cells[index].replace(',', ' ').split()
                matches = [word for word in words if _key(word) in models]
                if matches:
                    if len(matches) != 1 or re.search(r'\b(?:or|not|spare|alternative)\b', line, re.I):
                        raise ValueError(f'Ambiguous installed designation at line {number}')
                    yield from _register(source, block, number, line, matches[0], 'installed designation')
    for source, block, lines in texts:
        yield from _termination(source, block, lines, runs, positions)
    for source, block, rows in bays:
        yield from _bay_wiring(source, block, rows, texts)


def register_records(documents, entries, report, limit):
    scopes = defaultdict(list)
    models = defaultdict(set)
    for source, row in entries:
        if row.label == 'model' and row.model:
            models[_key(row.group or '')].add(_key(row.model))
    for source, block in documents:
        if source.entry['kind'] in {'design', 'schedule', 'single_line'} and not superseded(source.metadata()):
            scopes[_key(source.entry.get('group') or '')].append((source, block))
    for group, blocks in scopes.items():
        records = []
        try:
            for entry in _scope_records(blocks, models[group]):
                if len(records) + len(entries) >= limit:
                    raise ValueError('Source set exceeds the record limit')
                records.append(entry)
        except (ValueError, csv.Error) as exc:
            _issue(report, 'design_sources', str(exc))
        else:
            entries.extend(records)
