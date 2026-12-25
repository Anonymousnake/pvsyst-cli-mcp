"""Keep site controls and choices separate from closed field quantities."""
from __future__ import annotations

import re

from ._constraint_text import COUNT, count


_NUMBER = r'(\d{1,8}(?:\.\d{1,8})?)'
_SIGNED = r'([+-]?\d{1,8}(?:\.\d{1,8})?)'
TAKE_UP = r'(\d{1,6}(?:(?:,\s*\d{1,6}){0,20},?\s+or\s+|\s+to\s+|\s*[-–]\s*)\d{1,6})'


def count_choices(text):
    values = [int(number) for number in re.findall(r'\d+', text)]
    discrete = 'or' in text.lower()
    if min(values) < 1 or len(set(values)) != len(values) or (not discrete and values[0] > values[-1]):
        raise ValueError('Expected distinct positive counts or an increasing whole-count range')
    return {'options' if discrete else 'range': values}


def read_survey(register, doc):
    _field_controls(register, doc)
    register.read(doc, 'tilt_deg', rf'\b(?:common )?fixed plane: {_NUMBER} degrees from level\b',
                  lambda match: float(match[1]), '°')
    register.read(doc, 'bearing_deg', rf'\bbearing {_NUMBER} degrees clockwise from north\b',
                  lambda match: float(match[1]), '°')
    register.read(doc, 'setout_origin', r'\bwest end of the southern lower frame edge for each east-west rack row\b',
                  lambda match: match[0])
    register.read(doc, 'table_clearance_basis', r'\btable spacing is clear edge to edge eastward\b')
    for section, header in doc.matches(r'\bplan control \((?:metres|meters|m)\)'):
        patterns = (
            ('land_bounds_m', rf'\bflat rectangle E {_SIGNED} to {_SIGNED}, N {_SIGNED} to {_SIGNED}\b'),
            ('setback_m', rf'\bkeep {_NUMBER} clear to each boundary\b'),
            ('lower_edge_m', rf'\blowest glass plane at {_NUMBER} above grade\b'),
            ('upper_edge_limit_m', rf'\bupper edge limit {_NUMBER} above grade\b'),
        )
        for field, pattern in patterns:
            for match, evidence in doc.matches(pattern):
                if not section.end() <= match.start() <= section.end() + 1000:
                    continue
                if re.search(r'\r?\n\s*\r?\n', doc.text[section.end():match.start()]):
                    continue
                value = float(match[1]) if len(match.groups()) == 1 else dict(zip(
                    ('west', 'east', 'south', 'north'), map(float, match.groups())))
                register.explicit(doc, field, value, {**evidence, 'header_line': header['line'],
                                                       'header': header['text']}, unit='m', raw=match[0])


def read_options(register, doc):
    _commercial(register, doc)
    _construction(register, doc)
    for label, field, unit in (('rack rows', 'row_count', ''), ('tables per row', 'tables_per_row', ''),
                               ('row pitch', 'row_pitch_m', 'm'), ('rack pitch', 'row_pitch_m', 'm')):
        suffix = r' m\b' if unit else r'\b'
        pattern = rf'\b{label}(?: range| options)?\s*[:=]\s*{_NUMBER}\s*(to|or|[-–])\s*{_NUMBER}{suffix}'
        for match, evidence in doc.matches(pattern):
            convert = float if unit else int
            if not unit and not (match[1].isdecimal() and match[3].isdecimal()):
                continue
            values = [convert(match[1]), convert(match[3])]
            key = 'options' if match[2].lower() == 'or' else 'range'
            if min(values) <= 0 or (key == 'range' and values[1] < values[0]):
                register.issue(field, 'Confirm valid positive limits for the ground layout choice.')
                continue
            register.explicit(doc, field, {key: values}, evidence, unit=unit, selectable=True, raw=match[0])
            register.ask(field, f'Confirm the chosen {label} before using this layout option.')


def _field_controls(register, doc):
    for field, pattern in (
        ('tilt_deg', rf'\bfixed {_NUMBER} degrees (?:from|above) horizontal\b'),
        ('bearing_deg', rf'\b{_NUMBER} degrees (?:clockwise from|east of) true north\b'),
        ('lower_edge_m', rf'\btoe (?:elevation|height) {_NUMBER} m\b'),
        ('upper_edge_limit_m', rf'\b(?:highest module edge at most|upper edge limit) {_NUMBER} m\b'),
        ('setback_m', rf'\b{_NUMBER} m inside perimeter\b'),
        ('table_gap_m', rf'\b{_NUMBER} m clear between tables\b'),
        ('cassette_gap_mm', rf'\bcassettes abreast, west and east, {_NUMBER} mm clear between\b'),
        ('bay_gap_mm', rf'\bbetween successive bays leave {_NUMBER} mm clear east-west\b'),
    ):
        unit = '°' if field.endswith('_deg') else field.rsplit('_', 1)[1]
        register.read(doc, field, pattern, lambda match: float(match[1]), unit)
    register.read(doc, 'setback_m', rf'\b{COUNT} met(?:res|ers) clear inside each outside edge\b',
                  lambda match: count(match[1]), 'm')
    register.read(doc, 'frame_gap', rf'\bleave {_NUMBER} mm between adjacent frames along a course\b',
                  lambda match: float(match[1]), 'mm')
    register.read(doc, 'course_gap', rf'\b{_NUMBER} mm between courses in the inclined plane\b',
                  lambda match: float(match[1]), 'mm')
    register.read(doc, 'cassette_orientation', r'\b(landscape|portrait); long frame edge (east-west|north-south)\b',
                  lambda match: {'orientation': match[1].lower(), 'long_axis': match[2].lower()})
    register.read(doc, 'lane_order', r'\blane positions are numbered south to north anew in each block\b')
    register.read(doc, 'table_order', r'\bfirst table at the lane start; fill from west to east\b')
    register.read(doc, 'bay_order', r'\bcontiguous run from the west\b')
    register.read(doc, 'row_datum', r'\b(?:southern lower module edge in each row|lower southern frame edges at the listed northings)\b',
                  lambda match: match[0])
    metric = next(doc.matches(r'\b(?:local met(?:res|ers)|met(?:res|ers) east and north)\b'), None)
    if not metric:
        return
    header = metric[1]
    for field, pattern, keys in (
        ('land_extents_m', rf'\brectangle {_NUMBER} east by {_NUMBER} north\b', ('east', 'north')),
        ('land_extents_m', rf'\beast extent {_NUMBER}, north extent {_NUMBER}\b', ('east', 'north')),
        ('service_lane_n_m', rf'\bcross-field lane from north {_SIGNED} to {_SIGNED} fully open\b', ('south', 'north')),
        ('row_start_e_m', rf'\ball rows start at east {_SIGNED}\b', ()),
        ('lane_start_e_m', rf'\bstart every lane at east {_SIGNED}\b', ()),
    ):
        for match, evidence in doc.matches(pattern):
            if match.start() < metric[0].start():
                continue
            value = dict(zip(keys, map(float, match.groups()))) if keys else float(match[1])
            register.explicit(doc, field, value, {**evidence, 'header_line': header['line'], 'header': header['text']},
                              unit='m', raw=match[0])


def _commercial(register, doc):
    for field, pattern, basis in (
        ('dc_capacity_range', rf'\b(?:connected module nameplate:|plant DC at STC between) {_NUMBER} (?:to|and) {_NUMBER} (kWp|MWp) inclusive\b', 'plant'),
        ('dc_ac_ratio_range', rf'\bDC nameplate divided by nominal AC: {_NUMBER} to {_NUMBER} inclusive for each conversion unit\b', 'per_inverter'),
        ('dc_ac_ratio_range', rf'\beach generator group behind one inverter between {_NUMBER} and {_NUMBER} kWp per nominal kW AC inclusive\b', 'per_inverter'),
    ):
        for match, evidence in doc.matches(pattern):
            unit = 'kWp' if field == 'dc_capacity_range' else 'kWp/kW'
            raw_unit = match[3] if field == 'dc_capacity_range' else unit
            scale = 1000 if raw_unit.lower() == 'mwp' else 1
            low, high = (round(float(value) * scale, 8) for value in (match[1], match[2]))
            if not 0 < low <= high:
                register.issue(field, 'Check the positive inclusive limits of the commercial design range.')
                continue
            register.explicit(doc, field, {'range': [low, high], 'inclusive': True}, evidence,
                              raw=match[0], raw_unit=raw_unit, unit=unit, selectable=True, scope={'basis': basis})
    register.read(doc, 'declared_blocks', rf'\bfor the {COUNT} service blocks\b', lambda match: count(match[1]))
    register.read(doc, 'declared_strips', rf'\bfor the {COUNT} leased strips\b', lambda match: count(match[1]))
    register.read(doc, 'equal_bay_count', r'\bequal numbers of complete bays in each strip\b')
    register.read(doc, 'uniform_format', r'\bone rack format for the entire site\b')
    register.read(doc, 'uniform_lane_build', r'\bone table format and count throughout\b')
    register.read(doc, 'all_lanes_required', r'\bno incomplete tables or unused lanes\b')
    register.read(doc, 'uniform_equipment', r'\b(?:one module type, one converter type|one model per equipment class)\b')


def _construction(register, doc):
    register.read(doc, 'rows_per_lane', rf'\b{COUNT} rack rows? per lane\b', lambda match: count(match[1]))
    register.read(doc, 'rows_per_bay', rf'\beach bay spans all {COUNT} rows of its own bank\b',
                  lambda match: count(match[1]))
    register.read(doc, 'cassettes_per_bay_row', rf'\bper bay in each row: {COUNT} cassettes? abreast\b',
                  lambda match: count(match[1]))
    pattern = rf'\b(?:order|choose|allow) {TAKE_UP} (?:whole |complete )?tables per lane\b'
    for match, evidence in doc.matches(pattern):
        try:
            options = count_choices(match[1])
        except ValueError as exc:
            register.issue('tables_per_lane', str(exc))
            continue
        register.explicit(doc, 'tables_per_lane', options, evidence, selectable=True,
                          raw=match[0], scope={'basis': 'per_lane'})
    code = r'([\w.-]{1,64})'
    register.read(doc, 'cassette_codes', rf'\brack cassette (?:one|1) {code} or {code} assembly per cassette position\b',
                  lambda match: {'options': list(match.groups())}, selectable=True, scope={'basis': 'per_cassette'})
    register.read(doc, 'bed_codes', rf'\bsteel bed {code} / {code} each table\b',
                  lambda match: {'options': list(match.groups())}, selectable=True, scope={'basis': 'per_table'})


def _check_formats(register, kind):
    field = kind + '_format'
    formats = register.keyed(field, kind)
    orders = register.local.get(kind + '_codes', [])
    if orders and not formats:
        register.ask(field, f'Supply frame counts and dimensions for the released {kind} order codes.')
    for order in orders:
        codes = [code.casefold() for code in order['value']['options']]
        if len(set(codes)) != len(codes) or (formats and set(codes) != set(formats)):
            register.issue(field, f'Reconcile the {kind} order codes with the land schedule before sizing strings.')


def review_choices(register):
    for kind in ('bed', 'cassette'):
        _check_formats(register, kind)
    for field, message in (
        ('dc_capacity_range', 'Choose and document a plant DC capacity within the released interval.'),
        ('dc_ac_ratio_range', 'Confirm the DC to nominal AC ratio for each inverter, not just the plant average.'),
        ('tables_per_lane', 'Choose a permitted number of complete tables per lane.'),
        ('bays_per_bank', 'Choose the occupied bays for each bank within its own lease limits.'),
        ('cassette_format', 'Select one permitted cassette format before sizing the field.'),
        ('bed_format', 'Select the bed format before assigning string lengths and trackers.'),
    ):
        choices = register.local.get(field, [])
        if not choices:
            continue
        if field in ('dc_capacity_range', 'dc_ac_ratio_range', 'tables_per_lane') and any(
                fact['value'] != choices[0]['value'] for fact in choices):
            register.issue(field, 'Conflicting design choices or intervals. Identify the controlling release.')
        else:
            register.ask(field, message)
    if register.one('uniform_equipment'):
        register.ask('equipment_selection', 'Confirm the single module and inverter model pairing for this field.')
    target = register.resolved('target_dc_kw')
    if target:
        for release in register.local.get('dc_capacity_range', []):
            low, high = release['value']['range']
            if not low <= target['value'] <= high:
                register.issue('dc_capacity_range', 'The recorded plant DC target is outside the released nameplate interval.')
