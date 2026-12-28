"""Locate front-STC module columns without inferring order codes or units."""
from __future__ import annotations

import re
from dataclasses import replace
from itertools import islice

from pvsyst_auto.components._pan_text import named_pan_units

from ._design_fact_lines import check_pdf_matrix
from ._design_facts_extract import (
    _MAX_RECORDS, _cell_record, _key, _split_label, _table_body, _table_records, _warn,
)
from ._equipment_text import superseded
from ._pv_fact_tables import model_matrix


_STC = {'pmax': ('W', 'Wp'), 'vmp': ('V',), 'imp': ('A',), 'voc': ('V',), 'isc': ('A',)}


def _module_records(rows, source, block, offset):
    header_line, header = rows[0]
    if len(header) > 128:
        raise ValueError(f'Invalid table width at line {header_line}')
    if source.get('equipment') not in (None, 'module'):
        raise ValueError('Declared equipment role disagrees with module STC ratings')
    if superseded(source):
        raise ValueError('Superseded module evidence')
    lines = block.text.splitlines()
    numbered = list(zip(block.line_numbers or range(1, len(lines) + 1), map(str.strip, lines)))
    preceding = [item for item in numbered if item[0] < header_line and item[1]]
    heading = next((item for item in reversed(preceding) if re.search(r'\b(STC|NMOT|NOCT|PTC)\b|^\|', item[1], re.I)), None)
    if not heading or not re.search(r'\bSTC\b', heading[1], re.I) or re.search(
            r'\b(?:NMOT|NOCT|PTC|rear|gain|not)\b|^\|', heading[1], re.I):
        raise ValueError('No unambiguous front STC heading for this table')
    check_pdf_matrix([header[0], *header[offset:]], [(line, [cells[0], *cells[offset:]]) for line, cells in rows])
    units = named_pan_units(numbered)
    body, unit_lines = [], {}
    for number, cells in _table_body(rows):
        label, suffix = _split_label(cells[0])
        key = _key(label)
        if key not in _STC:
            continue
        if key in unit_lines:
            raise ValueError(f'Duplicate {label} row at line {number}')
        unit, unit_line = (cells[1], number) if offset == 2 else units.get(key, (suffix, number))
        if unit not in _STC[key] or suffix and suffix != unit or key in units and units[key][0] not in _STC[key]:
            raise ValueError(f'Confirm {label} units at line {number}')
        body.append((number, [label, unit, *cells[offset:]]))
        unit_lines[key] = unit_line
    for cell in model_matrix(header_line, [header[0], 'Unit', *header[offset:]], body, 2, 'module'):
        record = _cell_record(cell, block, source)
        context = {**record.metadata, 'stc_line': heading[0]}
        context['column_index'] -= 2 - offset
        if cell.field != 'model':
            context['unit_line'] = unit_lines[_key(cell.label)]
        yield replace(record, rating_evidence=tuple(context.items()))


def pdf_table_records(rows, source, block, report):
    number, header = rows[0]
    offset = 2 if len(header) > 1 and _key(header[1]) in {'unit', 'units'} else 1
    labels = {_key(_split_label(cells[0])[0]) for _, cells in rows[1:]}
    table = None
    if _key(header[0]) in {'model', 'module model'} and _STC.keys() <= labels and len(header) > offset:
        table = {'source_id': source['id'], 'page': block.page, 'header_line': number, 'equipment': 'module',
                 'candidates': [name[:160] for name in header[offset:128]]}
        if source.get('group'):
            table['group'] = source['group']
        report.setdefault('model_tables', []).append(table)
    try:
        records = _module_records(rows, source, block, offset) if table else _table_records(rows, source, block)
        records = list(islice(records, _MAX_RECORDS + 1))
    except ValueError as exc:
        if table:
            table['reason'] = str(exc)
        _warn(report, f"design_sources.sources.{source['id']}",
              f"PDF page {block.page}, line {number}: skipped ambiguous table ({exc}). Check model/STC alignment.")
        return
    yield from records


def ordered_columns(rows, tables, config, spec):
    if not tables:
        return rows
    selected = config.get('module_model') or (spec.get('module') or {}).get('model')
    orders = {}
    signed = []
    for index, (source, row) in enumerate(rows):
        if superseded(source.entry) or superseded(row.metadata):
            continue
        if (row.label_key in {'module model', 'module.model', 'ordered module model'}
                and source.entry['kind'] in {'design', 'single_line', 'schedule'}
                and re.search(r'^\s*Signed (?:single[- ]line|(?:purchase )?order|equipment schedule)\b', row.block.text, re.I | re.M)):
            row = replace(row, equipment='module', model=row.value,
                          rating_evidence=(*row.rating_evidence, ('installed', True), ('identity_register', 1)))
            rows[index] = source, row
            signed.append({'source_id': source.entry['id'], 'line': row.line, 'model': row.value})
        if row.equipment == 'module' and row.metadata.get('installed'):
            orders[_key(row.value)] = row.value
    if selected:
        orders[_key(selected)] = selected
    matches = []
    for table in tables:
        if signed:
            table['order_sources'] = signed
        if table.get('reason'):
            continue
        hits = [name for name in table['candidates'] if _key(name) in orders]
        if len(orders) > 1:
            table['reason'] = 'Conflicting ordered models'
        elif not (signed or selected):
            table['reason'] = 'No signed order or exact model selector'
        elif len(hits) != 1:
            table['reason'] = f"No unique column for {next(iter(orders.values()))}"
        else:
            matches.append((table, hits[0]))
    if len(matches) == 1:
        table, model = matches[0]
        table['selected'] = model
        chosen = table['source_id'], table['page'], table['header_line']
    elif matches:
        for table, model in matches:
            table['reason'] = f'Multiple STC tables for {model}'
    return [(source, row) for source, row in rows if 'stc_line' not in row.metadata or
            len(matches) == 1 and (source.entry['id'], row.block.page, row.metadata['header_line']) == chosen]
