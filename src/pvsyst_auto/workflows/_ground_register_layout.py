"""Read measured field rows and expand only a covered table schedule."""
from __future__ import annotations

import csv
import re
from decimal import Decimal

from ._ground_register_options import TAKE_UP, count_choices


_COLUMNS = {
    'row': 'row', 'rack_row': 'row', 'row_id': 'row', 'strip': 'row',
    'tables': 'tables', 'table_count': 'tables', 'west_e_m': 'west_e_m', 'toe_n_m': 'toe_n_m',
    'clear_ew_m': 'clear_ew_m', 'unit_tag': 'unit_tag', 'inverter_tag': 'unit_tag',
    'bank': 'bank', 'group': 'bank', 'way': 'way', 'job': 'job', 'sheet': 'sheet', 'issue': 'issue',
}
_REQUIRED = {'row', 'tables', 'west_e_m', 'toe_n_m', 'clear_ew_m'}
_ID = re.compile(r'(?!(?:tbd|unknown|none|missing|n\.?a\.?)$)\w[\w.-]{0,63}', re.I)


def valid_tag(value):
    return bool(_ID.fullmatch(value))


def _column(cell):
    key = re.sub(r'\s+', '_', cell.strip().lower())
    if key.endswith(('_group', '_bank')):
        return 'bank'
    return _COLUMNS.get(key, key)


def _parse_row(columns, cells):
    if len(cells) != len(columns):
        return None
    row = {name: cell.strip() for name, cell in zip(columns, cells) if name in _COLUMNS.values()}
    if not valid_tag(row['row']) or not re.fullmatch(r'[1-9]\d{0,5}', row['tables']):
        return None
    row['tables'] = int(row['tables'])
    for field in ('west_e_m', 'toe_n_m', 'clear_ew_m'):
        if not re.fullmatch(r'[+-]?\d{1,9}(?:\.\d{1,8})?', row[field]):
            return None
        row[field] = float(row[field])
    if row['clear_ew_m'] < 0:
        return None
    return row


def read_rows(register, doc):
    for first, line in enumerate(doc.lines, 1):
        if not re.search(r'\b(?:west_e_m|toe_n_m|clear_ew_m)\b', line, re.I):
            continue
        delimiter = max((',', ';', '\t'), key=line.count)
        try:
            columns = [_column(cell) for cell in next(csv.reader([line], delimiter=delimiter, strict=True))]
        except csv.Error:
            continue
        if not {'row', 'tables'}.issubset(columns):
            continue
        register.explicit(doc, 'setout_columns', columns, doc.evidence(first))
        if len(register.inputs['setout_columns']) > 1:
            register.issue('row_setout', 'Identify a single governing setout before joining multiple sheets.')
        if not _REQUIRED.issubset(columns) or len(set(columns)) != len(columns):
            register.issue('row_setout', 'Provide unique setout columns including row, tables, west E, toe N and clear E-W gap in metres.')
            return True
        for number, body in enumerate(doc.lines[first:], first + 1):
            if not body.strip():
                continue
            try:
                row = _parse_row(columns, next(csv.reader([body], delimiter=delimiter, strict=True)))
            except csv.Error:
                row = None
            evidence = doc.evidence(number, header_line=first, header=line.rstrip('\r\n'))
            if row is None:
                register.explicit(doc, 'incomplete_row', body.strip(), evidence)
                register.issue('row_setout', f'Check incomplete or invalid setout at {evidence["source_id"]}, line {number}.')
                continue
            scope = {key: row[key] for key in ('job', 'sheet', 'row') if row.get(key)}
            register.explicit(doc, 'row_setout', row, evidence, scope=scope)
        return True
    return False


def _bank_coverage(register, rows, declared):
    expected = register.one('bank_count')
    if not expected:
        return True
    assigned = {}
    for row in rows:
        bank = row['value'].get('bank', '')
        if not valid_tag(bank):
            if declared:
                return True
            register.ask('row_coverage', 'Confirm the field row count or provide the missing outgoing bank assignments.')
            return False
        assigned[bank.casefold()] = assigned.get(bank.casefold(), 0) + 1
    if len(assigned) != expected['value']:
        register.issue('bank_count', 'The row setout does not cover the declared outgoing groups.')
        return False
    if not declared and len(set(assigned.values())) > 1:
        register.ask('row_coverage', 'Outgoing groups list different numbers of rows. Confirm the complete row count before totaling the setout.')
        return False
    return True


def _coverage(register, rows):
    if register.one('incomplete_register'):
        register.ask('row_coverage', 'Replace the partial or draft register with the complete accepted field setout.')
        return None
    job = register.one('completion_job')
    if job and any(row['value'].get('job', job['value']) != job['value'] for row in rows):
        register.issue('row_setout', 'The completion record and the row register identify different jobs.')
    for key in ('job', 'sheet', 'issue'):
        values = {row['value'].get(key) for row in rows}
        if len(values) > 1 or '' in values:
            register.issue('row_setout', 'Provide one complete setout for one job, sheet and issue.')
    labels = [row['value']['row'].casefold() for row in rows]
    if len(set(labels)) != len(rows):
        register.issue('row_setout', 'Row identifiers must be unique within the setout.')
    if len({(item['value']['west_e_m'], item['value']['toe_n_m']) for item in rows}) != len(rows):
        register.issue('row_setout', 'Two rows share the same setout point. Confirm row coordinates.')
    declared = register.one('declared_rows')
    coverage = register.one('row_coverage')
    if declared and declared['value'] != len(rows):
        register.issue('declared_rows', 'The setout does not cover the declared count of rack rows.')
    allocation = register.one('units_per_row')
    unit_count = None
    if allocation and allocation['value'] == 1:
        if not register.agrees('inverter_count', len(rows)):
            return None
        unit_count = register.resolved('inverter_count')
    independently_counted = declared or unit_count
    numbered = [re.fullmatch(r'([^\d]*)(\d{1,7})', label) for label in labels]
    if all(numbered) and len({item[1] for item in numbered}) == 1:
        numbers = sorted(int(item[2]) for item in numbered)
        if numbers != list(range(numbers[0], numbers[0] + len(rows))) or (not independently_counted and numbers[0] != 1):
            register.issue('row_setout', 'Check missing or repeated row numbers against a complete schedule.')
    elif not independently_counted:
        register.ask('row_coverage', 'Confirm the total row count for the non-sequential row labels.')
        return None
    if not declared and not coverage:
        register.ask('row_coverage', 'Confirm the complete field row count or supply an exhaustive setout record.')
        return None
    if register.errors or not _bank_coverage(register, rows, independently_counted):
        return None
    basis = [coverage, declared, job, register.one('bank_count')]
    if unit_count:
        basis.extend((unit_count, allocation))
    return register.derive('row_count', len(rows), *(fact for fact in basis if fact), *rows)


def _pitch(register, rows, coverage):
    north = sorted(Decimal(str(row['value']['toe_n_m'])) for row in rows)
    pitches = {float(second - first) for first, second in zip(north, north[1:])}
    if len(pitches) == 1 and min(pitches) > 0:
        register.derive('row_pitch_m', min(pitches), coverage, *rows, unit='m')


def _rating(register, module_count):
    power = register.resolved('module.pnom_wp')
    if power:
        installed = module_count['value'] * power['value'] / 1000
        declared = register.resolved('target_dc_kw')
        if declared and abs(declared['value'] - installed) > 1e-6:
            register.issue('installed_dc_kw', 'Completed module inventory and selected STC rating disagree with the recorded DC target.')
            return
        return register.derive('installed_dc_kw', installed, module_count, power, unit='kWp')


def review_layout(register):
    rows = register.inputs.get('row_setout', [])
    if not rows:
        if register.one('rack_build') or register.one('setout_columns'):
            register.ask('row_setout', 'Supply the surveyed row register with complete table counts and row unit tags.')
        return
    coverage = _coverage(register, rows)
    if not coverage:
        return
    _pitch(register, rows, coverage)
    total = sum(row['value']['tables'] for row in rows)
    declared = register.one('declared_tables')
    if declared and total != declared['value']:
        register.issue('table_count', 'The row sums disagree with the declared complete table inventory.')
        return
    if not register.agrees('table_count', total):
        return
    table_count = register.derive('table_count', total, coverage, *rows, *([declared] if declared else []))
    sequence = register.one('table_sequence')
    build = register.one('rack_build')
    installed = register.one('table_type')
    ticket = register.one('ticket_type')
    common = register.one('uniform_build')
    if installed and ticket and installed['value'] != ticket['value']:
        register.issue('table_type', 'The fabrication ticket does not identify the installed table type.')
        return
    if not all((sequence, build, common or installed)):
        register.ask('rack_build', 'Confirm the complete table numbering, installed courses and frames across all rows.')
        return
    details = build['value']
    series = details['frames_per_course']
    courses = details['courses']
    start = sequence['value']
    prefix = register.one('table_position_prefix')
    if prefix and prefix['value'] != start['prefix']:
        register.issue('table_sequence', 'The installed table positions and the numbered sequence use different prefixes.')
        return
    if min(series, courses, start['first']) <= 0:
        register.issue('rack_build', 'Table positions, courses and frames must be positive.')
        return
    register.reserve(total + len(rows) + 2)
    basis = [item for item in (build, common, sequence, installed, ticket, prefix) if item]
    per_table = register.derive('modules_per_table', courses * series, *basis)
    tables = []
    for row in rows:
        record = row['value']
        row_modules = register.derive('row_module_count', record['tables'] * per_table['value'],
                                      row, per_table, scope=row['scope'])
        for offset in range(record['tables']):
            number = start['first'] + offset
            label = start['prefix'] + str(number).zfill(start['digits'])
            value = {'row': record['row'], 'table': label, 'position': number, 'modules': per_table['value'],
                     'courses': courses, 'frames_per_course': series, 'orientation': details['orientation']}
            if installed:
                value['table_type'] = installed['value']
            tables.append(register.derive('table', value, row, sequence, per_table, row_modules, coverage,
                                          scope={**row['scope'], 'table': label}))
    if not register.agrees('module_count', total * per_table['value']):
        return
    modules = register.derive('module_count', total * per_table['value'], table_count, per_table, *tables)
    return tables, coverage, _rating(register, modules)


_FIELD_HEADS = {
    'bay_limits': ('lease option', 'westmost bay', 'last bay available', 'permitted take-up'),
    'block': ('block', 'first lane n', 'lane count', 'pitch n', 'service lines n after block'),
    'cassette_format': ('type', 'courses up slope', 'modules side by side per course'),
}
_BED_LABELS = {'frames across east': 'frames_across', 'levels up slope': 'levels',
               'frame long axis': 'long_axis', 'clear east joint mm': 'east_joint_mm',
               'clear slope joint mm': 'slope_joint_mm'}


def _split_table(line, delimiter):
    if delimiter:
        return [cell.strip() for cell in next(csv.reader([line], delimiter=delimiter, strict=True))]
    return re.split(r'\s{2,}', line.strip())


def _positive(value):
    if not re.fullmatch(r'\d{1,6}', value) or int(value) == 0:
        raise ValueError('Expected a positive whole count')
    return int(value)


def _distance(value):
    if not re.fullmatch(r'[+-]?\d{1,8}(?:\.\d{1,8})?', value):
        raise ValueError('Expected a finite coordinate')
    return float(value)


def _bank(register, doc, heads, cells, evidence):
    label = re.fullmatch(r'([\w.-]{1,64})\s+northing', cells[0], re.I)
    if not label or not _ID.fullmatch(label[1]):
        raise ValueError('Expected a bank northing record')
    numbers = [_positive(value) for value in heads[1:]]
    northings = [_distance(value) for value in cells[1:]]
    if sorted(numbers) != list(range(1, len(numbers) + 1)) or len(set(northings)) != len(numbers):
        raise ValueError('Duplicate, missing or ambiguous bank row')
    register.explicit(doc, 'bank_rows', {'row_numbers': numbers, 'northings': northings}, evidence,
                      unit=evidence.get('coordinate_unit', ''), local_record=True, scope={'bank': label[1]})
    if evidence.get('coordinate_unit'):
        register.reserve(len(numbers))
        for number, north, raw in zip(numbers, northings, cells[1:]):
            register.explicit(doc, 'bank_row_northing_m', north, {**evidence, 'column': str(number)},
                              unit='m', raw=raw, local_record=True, scope={'bank': label[1], 'row': number})


def _lease(register, doc, cells, evidence):
    first, last = map(_positive, cells[1:3])
    choice = re.fullmatch(rf'{TAKE_UP}\s+bays?', cells[3], re.I)
    if not choice or not _ID.fullmatch(cells[0]):
        raise ValueError('Expected named bank and permitted take-up options')
    options = count_choices(choice[1])
    if max(options.get('options') or options['range']) > last - first + 1:
        raise ValueError('Take-up options exceed available bay positions')
    scope = {'bank': cells[0]}
    register.explicit(doc, 'bay_limits', {'first': first, 'last': last}, evidence, local_record=True, scope=scope)
    register.explicit(doc, 'bays_per_bank', options, evidence, selectable=True, scope=scope,
                      raw=cells[3])


def _block(register, doc, cells, evidence):
    first, lanes, pitch = _distance(cells[1]), _positive(cells[2]), _distance(cells[3])
    service = [] if cells[4] in ('-', '–', '—') else [_distance(item.strip()) for item in cells[4].split('/')]
    if not _ID.fullmatch(cells[0]) or pitch <= 0 or (service and (len(service) != 2 or service[0] >= service[1])):
        raise ValueError('Expected a block, positive lane pitch and an ordered service band')
    register.explicit(doc, 'block', {'first_lane_n': first, 'lane_count': lanes, 'pitch_n': pitch,
                                    'service_lines_n': service}, evidence, unit=evidence.get('coordinate_unit', ''),
                      local_record=True, scope={'block': cells[0]})
    register.explicit(doc, 'lane_count', lanes, {**evidence, 'column': 'Lane count'}, raw=cells[2],
                      local_record=True, scope={'block': cells[0]})
    if evidence.get('coordinate_unit'):
        register.explicit(doc, 'lane_pitch_m', pitch, {**evidence, 'column': 'Pitch N'}, raw=cells[3],
                          local_record=True, scope={'block': cells[0]}, unit='m')


def _bed_formats(register, doc, first, heads, rows):
    codes = [head.split()[-1] for head in heads]
    if not all(_ID.fullmatch(code) for code in codes):
        raise ValueError('Expected a bed code for every column')
    formats = [{} for code in codes]
    for cells in rows:
        field = _BED_LABELS.get(cells[0].lower())
        if not field or field in formats[0] or len(cells) != len(codes) + 1:
            raise ValueError('Check bed format rows and column alignment')
        for details, value in zip(formats, cells[1:]):
            if field == 'long_axis':
                if value.lower() not in ('east-west', 'north-south'):
                    raise ValueError('Expected an explicit module axis')
                details[field] = value.lower()
            elif field.endswith('_mm'):
                details[field] = _distance(value)
                if details[field] < 0:
                    raise ValueError('Negative joint width')
            else:
                details[field] = _positive(value)
    if not {'levels', 'frames_across'}.issubset(formats[0]):
        raise ValueError('Incomplete level and frame matrix')
    for code, details in zip(codes, formats):
        evidence = doc.evidence(first, first + len(rows), header_line=first, column=code)
        register.explicit(doc, 'bed_format', details, evidence, selectable=True, scope={'bed': code})


def _head_type(heads):
    names = tuple(' '.join(cell.lower().replace('_', ' ').split()) for cell in heads)
    if names and names[0] == 'row within bank' and len(names) > 1:
        return 'bank_rows'
    if names and all(re.fullmatch(r'(?:[\w.-]+ )?bed [\w.-]+', name) for name in names):
        return 'bed_format'
    return next((field for field, expected in _FIELD_HEADS.items() if names == expected), None)


def read_field_tables(register, doc):
    metric = next(doc.matches(r'\b(?:local met(?:res|ers)|met(?:res|ers) east and north)\b'), None)
    for first, line in enumerate(doc.lines, 1):
        if not re.search(r'\b(?:row within bank|lease option|first lane|courses up slope|bed)\b', line, re.I):
            continue
        delimiter = next((sep for sep in ('\t', '|', ';', ',') if sep in line), None)
        try:
            heads = _split_table(line, delimiter)
        except csv.Error:
            continue
        if heads and heads[0].casefold() in ('', 'property', 'metric'):
            heads = heads[1:]
        field = _head_type(heads)
        if not field:
            continue
        number = first
        try:
            matrix = []
            for number, body in enumerate(doc.lines[first:], first + 1):
                if not body.strip():
                    break
                cells = _split_table(body, delimiter)
                if field == 'bed_format':
                    if len(matrix) == len(_BED_LABELS):
                        break
                    matrix.append(cells)
                    continue
                if field == 'cassette_format' and not _ID.fullmatch(cells[0]) and number > first + 1:
                    break
                if len(cells) != len(heads):
                    raise ValueError('Column count differs from the header')
                evidence = doc.evidence(number, header_line=first, header=line.rstrip('\r\n'))
                if metric and metric[1]['line'] < first:
                    evidence.update(coordinate_unit='m', unit_line=metric[1]['line'], unit_text=metric[1]['text'])
                if field == 'bank_rows':
                    _bank(register, doc, heads, cells, evidence)
                elif field == 'bay_limits':
                    _lease(register, doc, cells, evidence)
                elif field == 'block':
                    _block(register, doc, cells, evidence)
                elif field == 'cassette_format':
                    if not _ID.fullmatch(cells[0]):
                        raise ValueError('Missing cassette type')
                    register.explicit(doc, field, {'courses': _positive(cells[1]), 'frames_across': _positive(cells[2])},
                                      evidence, selectable=True, scope={'cassette': cells[0]})
            if field == 'bed_format':
                _bed_formats(register, doc, first, heads, matrix)
            elif number == first or not doc.lines[first].strip():
                raise ValueError('Missing rows')
        except (csv.Error, ValueError) as exc:
            register.issue(field, f'Check {doc.source.entry["id"]}, line {number}: {exc}.')


def _shared_take_up(choices):
    common = None
    low, high = 1, float('inf')
    for choice in choices:
        value = choice['value']
        if 'range' in value:
            low = max(low, value['range'][0])
            high = min(high, value['range'][1])
        else:
            options = set(value['options'])
            common = options if common is None else common & options
    return low <= high if common is None else any(low <= item <= high for item in common)


def _review_banks(register):
    banks = register.keyed('bank_rows', 'bank')
    limits = register.keyed('bay_limits', 'bank')
    choices = register.keyed('bays_per_bank', 'bank')
    expected = register.one('declared_strips')
    if not banks and not limits:
        if expected or register.one('rows_per_bay'):
            register.ask('bank_rows', 'Supply the surveyed bank northings and corresponding lease options for all strips.')
        return
    across = register.one('rows_per_bay')
    if banks and limits and set(banks) != set(limits):
        register.issue('bank_rows', 'The bank names in the lease options and northing rows do not match.')
    elif not banks or not limits:
        register.ask('bank_rows', 'Match each bank northing schedule with its own permitted bay take-up.')
    if expected and len(banks) != expected['value']:
        register.issue('declared_strips', 'The bank rows do not cover the declared leased strips.')
    if choices and register.one('equal_bay_count') and not _shared_take_up(choices.values()):
        register.issue('bays_per_bank', 'No common permitted take-up satisfies equal bays in each bank.')
    for bank in banks.values():
        numbers = bank['value']['row_numbers']
        if across and len(numbers) != across['value']:
            register.issue('bank_rows', 'A bank does not span the declared number of rows per bay.')
        register.derive('bank_row_count', len(numbers), bank, scope=bank['scope'])
        if not bank['unit']:
            register.ask('bank_rows', 'Confirm the unit of the bank northing schedule.')
            continue
        north = sorted(Decimal(str(value)) for value in bank['value']['northings'])
        pitches = {float(second - first) for first, second in zip(north, north[1:])}
        if len(pitches) == 1:
            register.derive('bank_row_pitch_m', min(pitches), bank, unit='m', scope=bank['scope'])


def _review_blocks(register):
    blocks = register.keyed('block', 'block')
    expected = register.one('declared_blocks')
    if not blocks:
        if expected or register.one('all_lanes_required'):
            register.ask('block', 'Supply the complete service block register with first northings, lane counts and pitches.')
        return
    if not expected:
        register.ask('declared_blocks', 'Confirm the number of service blocks before treating the lane schedule as exhaustive.')
    if expected and len(blocks) != expected['value']:
        register.issue('declared_blocks', 'The lane schedule does not cover the declared service blocks.')
    order = register.one('lane_order')
    total = sum(block['value']['lane_count'] for block in blocks.values())
    if register.errors:
        return
    if not order or not all(block['unit'] for block in blocks.values()):
        register.ask('lane_order', 'Confirm lane numbering within each block and the unit of northing and pitch.')
        return
    register.reserve(total + int(bool(expected)))
    used = {}
    for block in blocks.values():
        data = block['value']
        for offset in range(data['lane_count']):
            north = round(data['first_lane_n'] + offset * data['pitch_n'], 8)
            if north in used or any(band[0] <= north <= band[1] for item in blocks.values()
                                    if (band := item['value']['service_lines_n'])):
                register.issue('block', 'Check coincident lanes and lane northings inside reserved service bands.')
                return
            used[north] = (block, offset + 1)
    if expected:
        register.derive('available_lane_count', total, expected, *blocks.values())
    for north, (block, lane) in used.items():
        register.derive('lane_northing_m', north, block, order, unit='m', scope={**block['scope'], 'lane': lane})


def review_field_tables(register):
    _review_banks(register)
    _review_blocks(register)
