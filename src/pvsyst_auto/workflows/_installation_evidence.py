"""Join installed article numbers to exact active catalogue columns in the same scope."""
from __future__ import annotations

import csv
import re
from collections import defaultdict
from dataclasses import replace

from ._design_facts_extract import _Record, _issue, _key
from ._equipment_catalog import model_code
from ._equipment_text import retired_sections, superseded


_ROLE = {
    'pv laminate': 'module', 'pv panel': 'module', 'module': 'module', 'pv module': 'module',
    'conversion unit': 'inverter', 'converter': 'inverter', 'inverter': 'inverter',
}
_INSTALLED = {'installed', 'commissioned', 'fitted', 'in service', 'as built', 'as-built'}


def _entries(lines):
    header = [_key(cell) for cell in next(csv.reader([lines[0]]))] if ',' in lines[0] else []
    if 'article' in header and 'state' in header:
        if len(header) != len(set(header)):
            raise ValueError('Duplicate installation register columns')
        for number, line in enumerate(lines[1:], 2):
            if not line.strip():
                continue
            cells = next(csv.reader([line], strict=True))
            if len(cells) != len(header):
                raise ValueError(f'Incomplete installation register row at line {number}')
            row = dict(zip(header, cells))
            if _key(row['state']) in _INSTALLED:
                yield number, row['article'].strip(), None, row.get('field_tag_or_extent', ''), 'article'
        return
    active = False
    for number, line in enumerate(lines, 1):
        cells = re.split(r'\s{2,}|\t', line.strip())
        if [_key(cell) for cell in cells] == ['installed item', 'type / order line', 'allocation']:
            active = True
        elif active and len(cells) != 3:
            active = False
        elif active and (role := _ROLE.get(_key(cells[0]))):
            item = re.split(r'\s+/\s+', cells[1], maxsplit=1)[0]
            candidates = [token for token in item.split() if model_code(token)]
            if len(candidates) != 1:
                raise ValueError(f'Ambiguous installed article at line {number}')
            yield number, candidates[0], role, cells[2], 'type / order line'


def installation_records(source, block):
    if source.format not in ('txt', 'text', 'csv') or source.entry['kind'] not in ('design', 'schedule', 'single_line'):
        return
    lines = block.text.splitlines()
    if not lines or superseded(source.metadata()) or not re.search(r'\b(?:installed item|article)\b', block.text, re.I):
        return
    retired = retired_sections(block.text)
    for line, model, role, extent, column in _entries(lines):
        if line in retired:
            continue
        if not model_code(model):
            raise ValueError(f'Expected an exact installed part number at line {line}')
        yield _Record('installed_article', model, block, line, source.entry.get('group'), role,
                      column=column, original=lines[line - 1], rating_evidence=(('register_scope', extent),))


def bind_installations(rows, report):
    roles = defaultdict(set)
    for source, row in rows:
        metadata = dict(row.rating_evidence)
        if row.label == 'model' and row.model and 'header_line' in metadata and not (
                superseded(source.metadata()) or superseded(metadata) or metadata.get('ambiguous_identity')):
            roles[_key(row.model), _key(row.group or '')].add(row.equipment)
    bindings = defaultdict(dict)
    for index, (source, row) in enumerate(rows):
        if row.label != 'installed_article':
            continue
        matches = roles[_key(row.value), _key(row.group or '')]
        if len(matches) != 1 or row.equipment and row.equipment not in matches:
            _issue(report, 'installed_article', f"{source.entry['id']}, line {row.line}: confirm the exact installed article and catalogue role.")
            continue
        role, = matches
        bindings[role][_key(row.value)] = row.value
        rows[index] = source, replace(row, label='model', equipment=role, model=row.value,
                                      rating_evidence=(*row.rating_evidence, ('identity_register', 1), ('installed', True)))
    return bindings
