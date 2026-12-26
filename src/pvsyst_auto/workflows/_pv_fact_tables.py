"""Read electrical releases with explicit model axes and scoped ratings."""
from __future__ import annotations

import re

from ._equipment_catalog import Cell, _role, model_code
from ._equipment_columns import Column, column
from ._schedule_csv import read_csv_rows
from ._equipment_text import catalog_cells


_NAMES = {
    'pmp': 'module.pnom_wp', 'rated pmp': 'module.pnom_wp', 'peak power': 'module.pnom_wp',
    'nominal power': 'module.pnom_wp', 'series fuse': 'module.max_series_fuse_a',
    'system maximum': 'module.max_system_voltage_v', 'system max': 'module.max_system_voltage_v',
    'max system': 'module.max_system_voltage_v',
    'ac nominal active': 'inverter.nominal_ac_kw', 'nominal': 'inverter.nominal_ac_kw',
    'ac continuous maximum active': 'inverter.max_ac_kw', 'continuous maximum active': 'inverter.max_ac_kw',
    'maximum continuous active': 'inverter.max_ac_kw', 'continuous max': 'inverter.max_ac_kw',
    'ac apparent capability': 'inverter.max_apparent_kva',
    'ac line current ceiling': 'inverter.max_line_current_a', 'max line': 'inverter.max_line_current_a',
    'maximum ac line current': 'inverter.max_line_current_a', 'ac line maximum': 'inverter.max_line_current_a',
    'permitted connected array stc': 'inverter.max_connected_kwp', 'connected max': 'inverter.max_connected_kwp',
    'maximum connected dc': 'inverter.max_connected_kwp', 'array stc maximum': 'inverter.max_connected_kwp',
    'dc absolute maximum': 'inverter.max_dc_voltage_v', 'absolute dc voltage': 'inverter.max_dc_voltage_v',
    'absolute': 'inverter.max_dc_voltage_v', 'dc reference': 'inverter.reference_dc_v',
    'dc start': 'inverter.start_voltage_v', 'dc wake': 'inverter.start_voltage_v', 'wake': 'inverter.start_voltage_v',
    'independent mppt': 'inverter.mppt_count', 'mppt': 'inverter.mppt_count',
    'physical inputs per tracker': 'inverter.ports_per_mppt', 'ports each': 'inverter.ports_per_mppt',
    'track low': 'inverter.mppt_min_v', 'track high': 'inverter.mppt_max_v',
    'mppt lower': 'inverter.mppt_min_v', 'mppt upper': 'inverter.mppt_max_v',
    'full low': 'inverter.full_power_min_v', 'full high': 'inverter.full_power_max_v',
    'full power lower': 'inverter.full_power_min_v', 'full power upper': 'inverter.full_power_max_v',
}
_SCOPE = {'input': 'port', 'port': 'port', 'tracker': 'mppt', 'mppt': 'mppt',
          'unit': 'unit', 'bridge': 'unit', 'converter': 'unit', 'inverter': 'unit'}
_UNIT = re.compile(r'\s+(k?V(?: ?DC)?|[kM]?W(?:p|ac)?|[kM]?VA|m?A|count)$', re.I)


def _key(text):
    return ' '.join(text.casefold().replace('_', ' ').replace('-', ' ').split())


def _rating(label, unit, line, scope=''):
    raw = label.replace('_', ' ')
    if re.search(r'\b(?:slope|change|efficiency|relative|rear|noct|nmot|pct|temperature)\b|%', raw, re.I):
        return None
    if match := _UNIT.search(raw):
        if unit and unit != match[1] and (unit.casefold() != match[1].casefold() or unit[0] in 'Mm'):
            raise ValueError(f'Conflicting equipment units at line {line}')
        unit, raw = match[1], raw[:match.start()]
    stem = _key(raw)
    if stem == 'stc' and unit.casefold() not in {'w', 'wp', 'kw', 'kwp'}:
        return None
    if stem in {'tracking window', 'full output window', 'full active power range'}:
        stem = 'mppt range' if stem == 'tracking window' else 'full power range'
    if stem == 'physical inputs' and scope in {'tracker', 'mppt'}:
        stem = 'physical inputs per tracker'
    if stem in {'working maximum', 'short maximum'} and scope in _SCOPE:
        stem = ('run ' if stem == 'working maximum' else 'isc ') + _SCOPE[scope]
    if match := re.fullmatch(r'(input|tracker|unit|port|mppt) operating / short circuit', stem):
        stem = 'continuous / short circuit per ' + _SCOPE[match[1]]
    if stem.startswith('fault '):
        stem = 'isc ' + stem[6:]
    if stem in _NAMES:
        return Column((_NAMES[stem],), unit)
    return column(stem, unit, line)


def _cells(model, line, specs, header_line, declared, identity, context):
    role = _role((item for item, *_ in specs), declared, line)
    if not role:
        return
    if not model_code(model):
        raise ValueError(f'Expected an exact equipment code at line {line}')
    context = (('header_line', header_line), *context)
    yield Cell(role, model, 'model', model, '', line, identity, identity, context)
    for item, number, value, label, heading in specs:
        normalized = re.sub(r'\s+to\s+', '-', value, flags=re.I) if item.separator == '-' else value
        for field, part in zip(item.fields, item.values(normalized, number)):
            yield Cell(role, model, field, part, item.unit, number, heading, label, context + (('raw_cell', value),))


def model_matrix(header_line, header, body, offset, declared):
    models = header[offset:]
    if len(models) > 128 or len({model.casefold().replace('–', '-') for model in models}) != len(models):
        raise ValueError(f'Duplicate or excessive equipment columns at line {header_line}')
    rows = []
    for number, cells in body:
        if len(cells) != len(header):
            raise ValueError(f'Equipment table row width differs from header at line {number}')
        if item := _rating(cells[0], cells[1] if offset == 2 else '', number):
            rows.append((item, number, cells))
    for index, model in enumerate(models, offset):
        specs = [(item, number, cells[index], cells[0], model) for item, number, cells in rows]
        yield from _cells(model, header_line, specs, header_line, declared, model, (('column_index', index + 1),))


def _row_table(number, header, body, declared, long_form):
    keys = [_key(cell) for cell in header]
    if len(keys) != len(set(keys)) or len(keys) > 128:
        raise ValueError(f'Duplicate or excessive equipment columns at line {number}')
    identities = [key for key in keys if key in {'article', 'code', 'order code', 'model'}]
    if len(identities) != 1:
        raise ValueError(f'Ambiguous model identity at line {number}')
    code = identities[0]
    columns = None
    for line, cells in body:
        if len(cells) != len(keys):
            raise ValueError(f'Equipment table row width differs from header at line {line}')
        data = dict(zip(keys, cells))
        context = tuple((key, data[key]) for key in ('status', 'region', 'variant', 'suffix', 'grid') if key in data)
        if data.get('status'):
            context += (('status_line', line), ('status_column', header[keys.index('status')]))
        if data.get('revision'):
            context += (('table_revision', data['revision']), ('revision_column', header[keys.index('revision')]))
        if maker := data.get('maker') or data.get('manufacturer') or data.get('synthetic make'):
            context += (('manufacturer', maker),)
        if long_form:
            scope = _key(data.get('scope', ''))
            label = data['characteristic']
            item = _rating(label, data['unit'], line, scope)
            if not item or (scope and scope not in _SCOPE):
                continue
            if scope in {'input', 'port', 'tracker', 'mppt'} and not item.fields[0].startswith(('inverter.mppt_', 'inverter.port_', 'inverter.full_power_', 'inverter.ports_')):
                continue
            specs = [(item, line, data['value'], label, header[keys.index('value')])]
            context += (('rating_scope', scope),)
        else:
            if columns is None:
                columns = [(index, label, item) for index, label in enumerate(header) if (item := _rating(label, '', number))]
            specs = [(item, line, cells[index], label, label) for index, label, item in columns]
        yield from _cells(data[code], line, specs, number, declared, header[keys.index(code)], context)


def _split(line):
    return re.split(r'\s{2,}|\t', line.strip())


def _single_ratings(lines, declared):
    for start, line in enumerate(lines):
        parts = re.split(r'\s+[|/]\s+', line.strip())
        if len(parts) < 3 or not model_code(parts[1]) or not re.search(r'\b(?:converter|inverter)\b', parts[2], re.I):
            continue
        model = parts[1]
        specs = []
        for index in range(start + 1, min(len(lines), start + 6)):
            text = lines[index].strip()
            if not text:
                continue
            if not re.match(r'AC (?:continuous duty|plate|capability)\b', text, re.I):
                break
            for field, pattern in (
                ('nominal_ac_kw', r'\bnominal\s+(\d+(?:\.\d+)?)\s*(kW)\b'),
                ('nominal_ac_kw', r'\b(\d+(?:\.\d+)?)\s*(kW)\s+nominal\b'),
                ('max_ac_kw', r'\b(\d+(?:\.\d+)?)\s*(kW)\s+maximum continuous active\b'),
                ('max_ac_kw', r'^AC continuous duty\s+nominal [^;]+;\s*extended\s+\w+\s+(\d+(?:\.\d+)?)\s*(kW) maximum$'),
                ('max_apparent_kva', r'\b(\d+(?:\.\d+)?)\s*(kVA)\b'),
            ):
                if match := re.search(pattern, text, re.I):
                    specs.append((Column(('inverter.' + field,), match[2]), index + 1, match[1], text, model))
        yield from _cells(model, start + 1, specs, start + 1, declared, model, ())
    for index, line in enumerate(lines[:-1]):
        labels = _split(line)
        if set(map(_key, labels)) != {'pmp', 'vmp', 'imp', 'voc', 'isc'} or len(labels) != 5:
            continue
        values = _split(lines[index + 1])
        if len(values) != 6 or _key(values[0]) not in {'stc', 'plate'}:
            continue
        candidates = []
        for number in range(max(0, index - 14), index):
            parts = re.split(r'\s+\|\s+', lines[number].strip())
            if len(parts) == 2 and re.match(r'(?:common to|module\b|monofacial\b)', parts[1], re.I):
                candidates.extend((number, word) for word in parts[0].split() if model_code(word))
        if len(candidates) == 1:
            start, model = candidates[0]
            specs = [(_rating(label, '', index + 1), index + 2, value, label, label)
                     for label, value in zip(labels, values[1:])]
            yield from _cells(model, start + 1, specs, index + 1, declared, model, ())
    for index, line in enumerate(lines):
        if not re.fullmatch(r'Quantity\s+STC value\s+Slope.*', line.strip(), re.I):
            continue
        candidates = [(number, lines[number].split(',')[0].strip()) for number in range(max(0, index - 14), index)
                      if re.match(r'^[\w.+-]+,\s*(?:monofacial|mono[- ]Si|bifacial)\b', lines[number], re.I)]
        if len(candidates) != 1:
            continue
        start, model = candidates[0]
        specs = []
        names = {'peak power': 'pnom_wp', 'open voltage': 'voc_v', 'working voltage': 'vmp_v',
                 'short current': 'isc_a', 'working current': 'imp_a'}
        for number in range(index + 1, min(len(lines), index + 7)):
            cells = _split(lines[number])
            if len(cells) != 3 or _key(cells[0]) not in names:
                break
            item = Column(('module.' + names[_key(cells[0])],), '')
            specs.append((item, number + 1, cells[1], cells[0], 'STC value'))
        yield from _cells(model, start + 1, specs, index + 1, declared, model, ())


_CONVERTER = re.compile(r'\b(?:converter|inverter) manufacturer\s*:\s*(.+?)\.\s*Model\s*:\s*([\w./+-]+?)(?:\.(?:\s|$)|$)', re.I)
_SPEC = re.compile(r'\b(continuous AC active power|maximum AC active power|independent MPPT count|'
                   r'(?:string )?sockets per tracker|DC absolute maximum|MPPT window|start|socket fuse|'
                   r'max operating input per tracker|short-circuit limit per tracker|permitted DC)\s*:?\s*'
                   r'(\d+(?:\.\d+)?(?: to \d+(?:\.\d+)?)?)\s*(kWp|kW|V|A)?(?=[.;,]|$)', re.I)
_SPEC_NAMES = {'independent mppt count': 'mppt count', 'string sockets per tracker': 'ports per mppt',
               'sockets per tracker': 'ports per mppt', 'mppt window': 'mppt range',
               'max operating input per tracker': 'run mppt', 'short circuit limit per tracker': 'isc mppt',
               'permitted dc': 'maximum connected dc'}


def converter_cells(lines, line_numbers):
    """A named converter section may follow a separate module matrix on the same page."""
    for start, text in enumerate(lines):
        identity = _CONVERTER.search(text)
        if not identity:
            continue
        maker, model = identity.groups()
        number = line_numbers[start] if line_numbers else start + 1
        specs = []
        for index in range(start, min(start + 16, len(lines))):
            if index > start and re.search(r'\b(?:model|manufacturer)\s*:', lines[index], re.I):
                break
            line = line_numbers[index] if line_numbers else index + 1
            for match in _SPEC.finditer(lines[index]):
                label, value, unit = match.groups()
                if item := _rating(_SPEC_NAMES.get(_key(label), label), unit or '', line):
                    specs.append((item, line, value, label, model))
        if specs:
            yield from _cells(model, number, specs, number, 'inverter', model, ())
            yield Cell('inverter', model, 'manufacturer', maker, '', number, model, 'manufacturer', ())


def pv_cells(lines, declared, consumed, *, csv_file, parsed_rows=None):
    remaining = lines.copy()
    if csv_file and lines:
        if parsed_rows is None:
            _, parsed_rows = read_csv_rows("\n".join(lines))
        header = parsed_rows[0][1]
        keys = [_key(cell) for cell in header]
        fields = set(keys)
        long_form = {'characteristic', 'unit', 'value'} <= fields
        by_row = not fields.isdisjoint({'article', 'code', 'order code'}) and (
            long_form or not fields.isdisjoint({'pmp w', 'pmp wp', 'nominal kw', 'continuous max kw', 'mppt count'}))
        by_column = keys[:2] in (['property', 'unit'], ['parameter', 'unit']) and any(
            re.match(r'(?:rated )?pmp\b|ac (?:continuous|nominal) ', row[0], re.I)
            for _, row in parsed_rows[1:])
        if by_column or by_row:
            body = parsed_rows[1:]
            if by_column:
                yield from model_matrix(1, header, body, 2, declared)
            else:
                yield from _row_table(1, header, body, declared, long_form)
            consumed.update(range(1, len(lines) + 1))
            return
    if not csv_file:
        yield from _single_ratings(lines, declared)
        for start, text in enumerate(remaining):
            header = _split(text)
            if len(header) < 2 or _key(header[0]) not in {'order code', 'type', 'code', 'article', 'model'}:
                continue
            matrix = all(map(model_code, header[1:]))
            horizontal = any(_key(label) in {'pmp w', 'pmp wp', 'nominal kw', 'continuous max kw'} for label in header[1:])
            if not horizontal and not matrix:
                continue
            body = []
            for index in range(start + 1, len(lines)):
                cells = _split(lines[index])
                if len(cells) < 2:
                    break
                body.append((index + 1, cells))
            if matrix and not any(re.match(r'(?:rated )?pmp\b|(?:ac )?nominal active\b|(?:ac )?continuous maximum active\b',
                                           cells[0], re.I) for _, cells in body):
                continue
            if not body:
                continue
            if matrix:
                yield from model_matrix(start + 1, header, body, 1, declared)
            else:
                yield from _row_table(start + 1, header, body, declared, False)
            for index in range(start, start + len(body) + 1):
                consumed.add(index + 1)
                remaining[index] = ''
    yield from catalog_cells(remaining, declared, consumed, csv_file=csv_file)
