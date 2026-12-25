"""Read surveyed roof lines, preserving the individual run tags and fitted counts."""
from __future__ import annotations

import re
from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal

from ._constraint_text import COUNT, count


TAG = r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}'
_METRES = r'([0-9]{1,6}(?:\.[0-9]{1,8})?)\s*m\b'
_SIDES = ('west', 'east')
_COORDINATES = {'west x m': 'west_x_m', 'low y m': 'low_y_m'}
_LINE_TOTALS = ('total frames', 'line frames', 'line total frames')
_FRAME_COUNT = re.compile(r'[1-9][0-9]{0,5}')
_RETIRED = re.compile(r'\b(?:no|not|never|draft|example|superseded|obsolete|proposed|alternative|assume|ignore|discarded)\b', re.I)
_SURVEY = (
    (rf'\b(?:roof|deck),? {_METRES} east[-\s]west (?:by|x) {_METRES} north[-\s]south', ('width_m', 'depth_m')),
    (rf'\bperimeter (?:service )?strips?,? each {_METRES} (?:deep|wide)', ('perimeter_clearance_m',)),
    (rf'\bmaximum upper (?:frame )?edge above (?:roof|deck):? {_METRES}', ('max_upper_edge_m',)),
    (rf'\blower (?:frame )?edge {_METRES} above (?:roof|deck)', ('lower_edge_m',)),
    (rf'\bseparated by (?:a )?{_METRES} (?:clear )?(?:walkway|aisle)', ('walkway_m',)),
    (rf'\b{_METRES} (?:open )?(?:joint|gap) between neighbou?rs', ('joint_m',)),
)


@dataclass(frozen=True)
class Run:
    line: str
    side: str
    circuit: str
    frames: int
    references: tuple[str, ...]

    @property
    def scope(self):
        return {'line': self.line, 'run': self.side, 'circuit': self.circuit}


def setout_header(names):
    return ('line' in names and ('west x m' in names or 'low y m' in names)
            and any(f'{side} frames' in names and f'{side} circuit' in names for side in _SIDES))


def clauses(texts, pattern):
    expression = re.compile(pattern.replace(' ', r'\s+'), re.I)
    for text in texts:
        if text.source.format == 'csv':
            continue
        for match in expression.finditer(text.text):
            start = bisect_right(text.starts, match.start()) - 1
            end = bisect_right(text.starts, match.end() - 1) - 1
            before = text.text[max(0, match.start() - 200):match.start()]
            prefix = re.split(r'[;.!?]|\n\s*\n', before)[-1]
            suffix = text.text[match.end():match.end() + 80]
            if _RETIRED.search(prefix) or re.match(r'\s*,?\s*(?:except|excluding|unless|but|if|subject to)\b', suffix, re.I):
                continue
            evidence = text.evidence(start)
            quote = text.text[match.start():match.end()]
            evidence.update(text=quote, quote=quote, end_line=end + 1, **text.source.metadata())
            yield match, evidence


def claim(review, texts, field, pattern, message):
    found = {}
    for match, evidence in clauses(texts, pattern):
        value = match.groups() or (True,)
        reference = review.explicit(field, value[0] if len(value) == 1 else list(value), evidence,
                                    raw=evidence['text'])
        found[value] = reference
    if not found:
        review.ask(field, message)
    elif len(found) > 1:
        review.issue(field, 'Resolve inconsistent roof register declarations before combining the records.')
    else:
        return next(iter(found.items()))
    return None


def _survey(review, texts):
    values = {}
    for pattern, fields in _SURVEY:
        for match, evidence in clauses(texts, pattern):
            for field, raw in zip(fields, match.groups()):
                value = float(raw)
                review.explicit(field, value, evidence, unit='m', raw=raw)
                if values.setdefault(field, value) != value:
                    review.issue(field, 'Confirm which surveyed roof dimension governs.')


def _read_line(review, row, evidence, line, origins):
    location = {'line': line}
    line_refs = []
    for column, field in _COORDINATES.items():
        value = row.get(column, '')
        if not re.fullmatch(r'-?[0-9]{1,6}(?:\.[0-9]{1,8})?', value):
            review.ask('setout', f'Confirm the metric coordinates of roof line {line}.')
            continue
        line_refs.append(review.explicit(field, float(value), evidence, location, unit='m', raw=value, column=column))
    if len(line_refs) == len(_COORDINATES):
        origin = tuple(Decimal(row[column]) for column in _COORDINATES)
        previous = origins.setdefault(origin, line)
        if previous != line:
            review.issue('setout', f'Lines {previous} and {line} have the same surveyed origin. Confirm the physical line count.')
    for column in _LINE_TOTALS:
        if column not in row:
            continue
        total = row[column]
        if not re.fullmatch(r'[1-9][0-9]{0,6}', total):
            review.ask('line_frames', f'Confirm the total fitted frames on line {line}.')
            continue
        line_refs.append(review.explicit('line_frames', int(total), evidence, location, unit='frames', raw=total, column=column))
        sides = [row.get(f'{side} frames', '') for side in _SIDES]
        if all(_FRAME_COUNT.fullmatch(value) for value in sides) and int(total) != sum(map(int, sides)):
            review.issue('line_frames', f'The frame total on line {line} differs from its west and east run counts.')
    for side in _SIDES:
        tag_column = f'{side} circuit'
        count_column = f'{side} frames'
        circuit = row.get(tag_column, '')
        raw = row.get(count_column, '')
        scope = {**location, 'run': side}
        if valid_tag(circuit):
            scope['circuit'] = circuit
            tag_id = review.explicit('run_circuit', circuit, evidence, scope, column=tag_column)
        if not _FRAME_COUNT.fullmatch(raw):
            review.ask('run_frames', f'Confirm the fitted frame count on the {side} run of line {line}.')
            continue
        frames = review.explicit('run_frames', int(raw), evidence, scope, raw=raw, unit='frames', column=count_column)
        if 'circuit' not in scope:
            review.ask('run_circuit', f'Identify the circuit on the {side} run of line {line}.')
            continue
        yield Run(line, side, circuit, int(raw), (*line_refs, frames, tag_id))


def valid_tag(value):
    return bool(re.fullmatch(TAG, value)) and value.lower() not in {'unknown', 'tbd', 'na', 'none', 'spare'}


def _coverage(review, texts, lines):
    pattern = (rf'\bset[-\s]?out (?:ledger|register|schedule) ({TAG}) (?:lists|records|covers) '
               rf'(?:each|every|all(?: {COUNT})?) (?:physical )?(?:rack )?lines?\b')
    registers = {}
    for match, evidence in clauses(texts, pattern):
        register = match[1]
        dependencies = []
        if match[2]:
            quantity = count(match[2])
            dependencies.append(review.explicit('declared_line_count', quantity, evidence, {'register': register},
                                                unit='lines', raw=match[2]))
            if quantity != len(lines):
                review.issue('declared_line_count', f'{register} declares {quantity} lines but lists {len(lines)} distinct identifiers.')
        registers[register] = review.explicit('setout_coverage', register, evidence, raw=match[0], depends=dependencies)
    if len(registers) > 1:
        review.issue('setout_coverage', 'Identify the controlling set-out before joining roof lines to circuit records.')
    elif registers:
        register, reference = next(iter(registers.items()))
        return (register,), reference
    else:
        review.ask('setout_coverage', 'Confirm that the set-out lists every installed roof line.')
    return None


def read_layout(review, texts, table):
    _survey(review, texts)
    if any(name.endswith((' frames', ' circuit')) and name not in _LINE_TOTALS and name.split()[0] not in _SIDES
           for name in table.columns):
        review.ask('setout', 'Account for the additional frame or circuit columns in the roof set-out.')
    fitted = claim(review, texts, 'fitted_counts',
                   r'\bcounts (?:are|represent) (?:fitted|installed) (?:frames|modules) (?:in (?:that|each)|per) run\b',
                   'Confirm that run counts are fitted modules, excluding loose stock.')
    pair = claim(review, texts, 'paired_runs',
                 r'\b(?:each|every) line (?:has|carries) (?:a )?west run and (?:an? )?east run\b',
                 'Confirm the number and sides of the runs on each line.')
    runs = []
    lines = Counter()
    circuits = Counter()
    origins = {}
    for row, evidence in table.rows(review):
        line = row['line']
        if not valid_tag(line):
            review.ask('setout', 'Identify each physical line in the roof set-out.')
            continue
        lines[line.casefold()] += 1
        for side in _SIDES:
            tag = row.get(f'{side} circuit', '')
            if valid_tag(tag):
                circuits[tag.casefold()] += 1
        runs.extend(_read_line(review, row, evidence, line, origins))
    coverage = _coverage(review, texts, lines)
    if not runs:
        review.ask('setout', 'Supply the fitted counts and circuit tags for the installed roof lines.')
    if any(count > 1 for count in (*lines.values(), *circuits.values())):
        review.issue('setout', 'Resolve repeated line or circuit identifiers in the roof set-out.')
    distinct = {run.circuit: run for run in runs if lines[run.line.casefold()] == circuits[run.circuit.casefold()] == 1}
    return distinct, {'coverage': coverage, 'fitted': fitted, 'pair': pair}


_DISTANCE = r'[0-9]{1,9}(?:\.[0-9]{1,8})?'
_BAY_FIELDS = ('x min m', 'x max m', 'y min m', 'y max m', 'first low y m', 'seat pitch m')
_ZONES = {'outside roof', 'rail allocation', 'first bearing line', 'repeat bearing lines'}
_ASSEMBLY = {
    'frame joint': ('frame_joint_m', 'clear', 'inside one cassette'),
    'cassette joint': ('cassette_joint_m', 'clear', 'between cassettes'),
    'lower edge height': ('lower_edge_m', 'above surface', 'each rail row'),
    'upper edge clearance': ('max_upper_edge_m', 'maximum above surface', 'each rail row'),
    'access depth': ('min_access_depth_m', 'minimum in plan', 'between occupied rows'),
}


def read_bays(review, texts, table):
    _survey(review, texts)
    north = []
    for match, evidence in clauses(texts, r'\b(?:successive pitch north|seat pitch runs north|proceed north by pitch)\b'):
        north.append(review.explicit('pitch_north', True, evidence, raw=match[0]))
    if not table:
        review.ask('bay', 'Supply the buildable bay limits, first bearing, pitch and available seats.')
        return set()
    if {'bay', 'zone'}.issubset(table.columns) or {'seats in bay', 'seats in zone'}.issubset(table.columns):
        review.issue('available_seats', 'Distinguish per-bay seats from zone totals before combining roof records.')
        return set()
    identifiers = set()
    label = 'bay' if 'bay' in table.columns else 'zone'
    seats = 'seats in ' + label
    positions = []
    for row, evidence in table.rows(review):
        name = row[label]
        if not name:
            review.ask('bay', 'Identify each buildable roof bay.')
            continue
        if name.casefold() in identifiers:
            review.issue('bay', f'Resolve repeated roof bay {name}.')
        identifiers.add(name.casefold())
        scope = {'bay': name}
        dimensions = {}
        references = []
        for column in _BAY_FIELDS:
            raw = row.get(column, '')
            if not re.fullmatch(_DISTANCE, raw):
                review.ask('bay', f'Confirm the metric seat positions and limits of {name}.')
                continue
            dimensions[column] = Decimal(raw)
            reference = review.explicit('bay_' + column.replace(' ', '_'), float(raw), evidence, scope,
                                        column=column, unit='m', raw=raw)
            if column in ('first low y m', 'seat pitch m'):
                references.append(reference)
        raw = row.get(seats, '')
        quantity = None
        if re.fullmatch(r'[1-9][0-9]{0,5}', raw):
            quantity = int(raw)
            references.append(review.explicit('available_seats', quantity, evidence, scope, column=seats, unit='seats', raw=raw))
        else:
            review.ask('available_seats', f'Confirm the number of available seats in {name}.')
        if len(dimensions) == len(_BAY_FIELDS):
            west, east, south, top, first, pitch = dimensions.values()
            if west >= east or south >= top or not south <= first <= top or pitch <= 0:
                review.issue('bay', f'Check the ordering of the {name} limits, first bearing and positive pitch.')
            elif north and quantity:
                last = first + (quantity - 1) * pitch
                if last > top:
                    review.issue('available_seats', f'The final listed seat in {name} lies north of its bay limit.')
                positions.append((scope, last, references))
    if not identifiers:
        review.ask('bay', 'Supply the individual bay records, not just their column headings.')
    if review.complete:
        for scope, last, references in positions:
            review.derived('last_available_seat_y_m', float(last), references + north, 'm', scope)
    return identifiers


def _register_unit(review, table):
    declarations = list(clauses([table.text], r'\b(?:all )?register dimensions (?:are )?in (millimetres|millimeters|metres|meters|mm|m)\b'))
    units = set()
    for match, evidence in declarations:
        unit = 'mm' if match[1].lower().startswith(('milli', 'mm')) else 'm'
        units.add(unit)
        reference = review.explicit('register_unit', unit, evidence, raw=match[1])
    if len(units) > 1:
        review.issue('register_unit', 'Resolve conflicting dimensional units for the rail register.')
    elif units:
        return unit, reference
    else:
        review.ask('register_unit', 'Confirm the unit of the rail register before using its dimensions.')
    return None


def _measurement(review, field, raw, evidence, scope, column, unit_basis):
    unit, declaration = unit_basis
    scale = Decimal('0.001') if unit == 'mm' else Decimal(1)
    values = tuple(Decimal(part) * scale for part in raw.split(':'))
    value = [float(item) for item in values] if len(values) > 1 else float(values[0])
    reference = review.explicit(field, value, evidence, scope, column=column, unit='m', raw_unit=unit,
                                raw=raw, depends=[declaration])
    return values, reference


def _zone_rows(review, table, unit_basis):
    zones = {}
    references = []
    repeat_count = None
    for row, evidence in table.rows(review):
        zone = row['item'].casefold()
        if zone not in _ZONES:
            continue
        if zone in zones:
            review.issue('rail_allocation', f'Resolve the duplicate {zone} entry in the rail register.')
            return
        scope = {'zone': row['item'], 'constraint': row['constraint']}
        horizontal = row['x extent']
        vertical = row['y extent']
        field = 'zone_y_m'
        if zone == 'repeat bearing lines':
            step = re.fullmatch(rf'step ({_DISTANCE}) north', vertical, re.I)
            repeats = re.fullmatch(r'([0-9]{1,6}) after first', row['constraint'], re.I)
            if not step or not repeats:
                review.ask('bearing_pitch_m', 'Clarify repeat direction, pitch and number of bearings after the first.')
                continue
            repeat_count = int(repeats[1])
            references.append(review.explicit('repeat_bearings', repeat_count, evidence, scope, unit='lines',
                                               column='constraint', raw=repeats[1]))
            vertical = step[1]
            field = 'bearing_pitch_m'
        elif zone == 'first bearing line':
            field = 'first_bearing_y_m'
        interval = rf'{_DISTANCE}:{_DISTANCE}'
        if not re.fullmatch(interval, horizontal) or not re.fullmatch(interval if field == 'zone_y_m' else _DISTANCE, vertical):
            review.ask('rail_allocation', f'Confirm both coordinate extents for {zone}.')
            continue
        if not unit_basis:
            continue
        x_limits, x_id = _measurement(review, 'zone_x_m', horizontal, evidence, scope, 'x extent', unit_basis)
        y_limits, y_id = _measurement(review, field, vertical, evidence, scope, 'y extent', unit_basis)
        references.extend((x_id, y_id))
        zones[zone] = x_limits, y_limits
        if x_limits[0] >= x_limits[1] or len(y_limits) == 2 and y_limits[0] >= y_limits[1]:
            review.issue('rail_allocation', f'The {zone} extents must increase from minimum to maximum.')
    if not _ZONES.issubset(zones):
        review.ask('rail_allocation', 'Supply the roof and rail limits and the first and repeating bearing records.')
        return
    roof = zones['outside roof']
    allocation = zones['rail allocation']
    first, repeat = zones['first bearing line'], zones['repeat bearing lines']
    pitch = repeat[1][0]
    last = first[1][0] + repeat_count * pitch
    if any(inner[0] < outer[0] or inner[1] > outer[1] for inner, outer in zip(allocation, roof)):
        review.issue('rail_allocation', 'The allocated rail zone extends outside the stated roof boundary.')
    if (pitch <= 0 or first[1][0] < allocation[1][0] or last > allocation[1][1]
            or any(limits[0] < allocation[0][0] or limits[1] > allocation[0][1] for limits in (first[0], repeat[0]))):
        review.issue('bearing_pitch_m', 'The bearing sequence does not fit the allocated rail zone with a positive pitch.')
    if review.complete:
        review.derived('available_bearings', repeat_count + 1, references, 'lines', {'zone': 'rail allocation'})


def _assembly_rows(review, table, unit_basis):
    recorded = set()
    for row, evidence in table.rows(review):
        key = row['unit'].casefold()
        column = 'dimension or count'
        raw = row[column]
        scope = {'basis': row['scope']}
        if key in recorded:
            review.issue('rail_assembly', f'Reconcile duplicate {key} entries before laying out the rail rows.')
            continue
        recorded.add(key)
        if key in _ASSEMBLY:
            field, qualifier, basis = _ASSEMBLY[key]
            reading = re.fullmatch(rf'({_DISTANCE}) {qualifier}', raw, re.I)
            if not reading or row['scope'].casefold() != basis:
                review.ask('rail_assembly', f'Confirm the measurement and scope for {key}.')
            elif unit_basis:
                _measurement(review, field, reading[1], evidence, scope, column, unit_basis)
        elif key == 'module frames':
            frames = re.fullmatch(r'([1-9][0-9]{0,4}) side by side', raw, re.I)
            if frames and row['scope'].casefold() == 'per cassette':
                review.explicit('frames_per_cassette', int(frames[1]), evidence, scope, unit='frames/cassette',
                                column=column, raw=frames[1])
            else:
                review.ask('frames_per_cassette', 'Confirm the positive number of module frames in each complete cassette.')
        elif key == 'complete cassettes':
            bounds = re.fullmatch(r'([1-9][0-9]{0,4}) minimum,\s*([1-9][0-9]{0,4}) maximum', raw, re.I)
            if not bounds or row['scope'].casefold() != 'per occupied line':
                review.ask('cassettes_per_line', 'Confirm complete cassette bounds for each occupied line.')
            elif int(bounds[1]) > int(bounds[2]):
                review.issue('cassettes_per_line', 'The minimum cassette count exceeds the maximum.')
            else:
                review.explicit('cassettes_per_line', [int(bounds[1]), int(bounds[2])], evidence, scope,
                                unit='cassettes/line', raw=raw, column=column, selectable=True)
        elif key == 'continuous rail row':
            if row['scope'].casefold() == 'per occupied line' and re.fullmatch(r'[1-9][0-9]{0,3}', raw):
                review.explicit('rows_per_occupied_line', int(raw), evidence, scope, unit='rows/line', raw=raw, column=column)
            else:
                review.ask('rows_per_occupied_line', 'Confirm the number of continuous rail rows on each occupied line.')
    if not {'module frames', 'complete cassettes', 'continuous rail row'}.issubset(recorded):
        review.ask('rail_assembly', 'Supply the frame count per cassette and the cassette and row counts per occupied line.')


def read_rails(review, zones, assembly):
    unit_basis = _register_unit(review, zones or assembly) if zones or assembly else None
    if zones:
        _zone_rows(review, zones, unit_basis)
    else:
        review.ask('rail_allocation', 'Provide the rail allocation and bearing sequence.')
    if assembly:
        if zones and zones.text is not assembly.text:
            unit_basis = _register_unit(review, assembly)
        _assembly_rows(review, assembly, unit_basis)
    else:
        review.ask('rail_assembly', 'Supply the cassette dimensions, joints and per-line limits.')
