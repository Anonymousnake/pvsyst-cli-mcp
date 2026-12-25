"""Planning limits and choices for roof seats and rail assemblies, not as-built quantities."""
from __future__ import annotations

import re

from ._constraint_text import COUNT, count
from ._roof_register_layout import clauses, read_bays, read_rails, valid_tag
from ._roof_register_wiring import bay_wiring, branch_wiring


_HEADERS = {
    'zones': {'item', 'x extent', 'y extent', 'constraint'},
    'assembly': {'unit', 'dimension or count', 'scope'},
    'branches': {'branch schedule', 'individual way', 'release'},
    'lots': {'lot', 'supplier', 'released codes', 'allocation'},
    'purchasing': {'position', 'item code', 'source', 'purchasing status'},
}
_RAIL = re.compile(r'\b(?:rail allocation|repeat bearing lines|complete cassettes|continuous rail row)\b', re.I)
_SEAT = re.compile(r'\bseats?\b[^.]{0,110}\b(?:bay|zone)\b', re.I)
_NUMBER = r'([0-9]{1,8}(?:\.[0-9]{1,8})?)'
_RANGE = rf'{_NUMBER} (?:to|through) {_NUMBER}'
_POWER = rf'\b(?:DC range is|(?:want|require|target)) {_RANGE} (kWdc|kWp) inclusive\b'
_PLANT_RATIO = (rf'\b(?:ratio of (?:installed )?DC (?:nameplate )?to nominal AC|DC/AC ratio) '
                rf'(?:must lie|shall be|is) between {_NUMBER} and {_NUMBER} inclusive,? (?:both )?per converter and for the plant\b')
_BLOCK_RATIO = rf'\bblock DC (?:nameplate )?loading (?:shall be|is) {_RANGE} times nominal (?:active )?AC inclusive\b'
_BAY_LIMITS = (
    ('min_access_depth_m', rf'\b(?:keep|allow) {_NUMBER} (mm|m) clear (?:roof )?(?:in plan )?between (?:successive )?occupied tables'),
    ('column_gap_m', rf'\b(?:leave|allow) {_NUMBER} (mm|m) between columns'),
    ('course_joint_m', rf'(?<![\w.+-]){_NUMBER} (mm|m) joint (?:up the slope )?between courses'),
    ('lower_edge_m', rf'\blow edge (?:is )?{_NUMBER} (mm|m) above roof'),
    ('max_upper_edge_m', rf'\bmaximum top edge {_NUMBER} (mm|m) above roof'),
)
_BAY_RULES = {
    'buildable_bands_only': r'\bregister bands are the only buildable areas\b',
    'no_passage_crossing': r'\bno DC circuits? (?:crossing|may cross) the (?:passage|aisle)\b',
    'no_overhang': r'\bno table overhang beyond the register limits\b',
    'paired_columns': r'\bwhole paired columns only\b',
    'within_bay_wiring': r'\bcontinuous wiring (?:within|inside) (?:a|each) bay is (?:permitted|allowed)\b',
    'all_cabinets_required': r'\ball cabinets required\b',
    'no_shared_inputs': r'\bno shared input between cabinets\b',
    'dedicated_string_pair': r'\beach string goes to its own protected socket pair without external paralleling\b',
    'unused_trackers_allowed': r'\bunused trackers may be isolated\b',
    'equal_strings_per_converter': r'\bequal strings per converter\b',
}
_RAIL_RULES = {
    'consecutive_rows': r'\b(?:place )?occupied rows (?:consecutively|in sequence) from (?:the )?first bearing\b',
    'centered_rows': r'\bcent(?:re|er) each row on the roof east-west cent(?:re|er)line\b',
    'uniform_cassettes': r'\b(?:the )?(?:same|uniform) cassette count (?:for|on) (?:every|each) occupied row\b',
    'last_bearing_optional': r'\b(?:the )?(?:last|final) bearing (?:need not be used|is optional)\b',
    'cross_row_wiring': r'\b(?:series circuits|strings) may (?:span|cross) cassette joints and row ends\b',
    'identical_blocks': r'\buse all connected blocks identically\b',
    'no_parallel_strings': r'\bno parallel strings,? shared trackers\b',
    'unused_inputs_allowed': r'\bempty inputs may be sealed\b',
    'equal_block_populations': r'\bequal populations across blocks\b',
    'sum_maximum_currents': r'\bsum of maximum converter line currents,? not a diversity estimate\b',
}
_COMMON_RULES = {
    'common_string_length': r'\bone (?:common )?string length\b',
    'single_subarray': r'\b(?:a single|one) (?:homogeneous )?subarray\b',
    'single_plane': r'\b(?:a single|one) fixed (?:true-south )?plane\b',
    'single_module_type': r'\bone (?:released )?(?:module type|laminate)\b',
    'single_converter_type': r'\bone (?:released )?converter type\b',
}


def planning_header(names):
    headings = set(names)
    seat_fields = {'seat pitch m', 'first low y m', 'seats in bay', 'seats in zone'}
    if headings.intersection({'bay', 'zone'}) and len(headings.intersection(seat_fields)) >= 2:
        return 'bays'
    return next((name for name, fields in _HEADERS.items() if fields.issubset(headings)), None)


def planning_roof(texts, tables):
    if any(kind == 'bays' or (kind in ('zones', 'assembly') and _RAIL.search(table.text.text))
           for kind, table in tables):
        return True
    return any(re.search(r'\b(?:roof|deck)\b', text.text, re.I) and (_SEAT.search(text.text) or _RAIL.search(text.text))
               for text in texts)


def _flags(review, texts, rules):
    for field, pattern in rules.items():
        for match, evidence in clauses(texts, pattern):
            review.explicit(field, True, evidence, raw=match[0])


def _range(review, texts, field, pattern, basis, unit):
    values = set()
    for match, evidence in clauses(texts, pattern):
        lower, upper = float(match[1]), float(match[2])
        if lower <= 0 or lower > upper:
            review.issue(field, 'Confirm a positive lower bound no greater than the upper bound.')
            continue
        values.add((lower, upper))
        review.explicit(field, [lower, upper], evidence, {'basis': basis, 'inclusive': True}, unit=unit,
                        raw_unit=match[3] if len(match.groups()) > 2 else unit, raw=match[0], selectable=True)
    if len(values) > 1:
        review.issue(field, f'Reconcile conflicting permitted ranges for {basis}.')


def _counts(review, texts, field, pattern, unit):
    values = set()
    for match, evidence in clauses(texts, pattern):
        quantity = count(match[1])
        if quantity < 1:
            review.issue(field, f'Confirm the positive count in {unit}.')
            continue
        values.add(quantity)
        review.explicit(field, quantity, evidence, unit=unit, raw=match[1])
    if len(values) > 1:
        review.issue(field, f'Reconcile conflicting roof counts in {unit}.')


def _bay_options(review, texts):
    _flags(review, texts, _BAY_RULES)
    _counts(review, texts, 'courses_per_table', rf'\beach table has {COUNT} equal landscape courses\b', 'courses/table')
    _counts(review, texts, 'converters_per_cabinet', rf'(?<![\w.,+-]){COUNT} converters? per labelled cabinet\b', 'converters/cabinet')
    for field, pattern in _BAY_LIMITS:
        values = set()
        for match, evidence in clauses(texts, pattern):
            value = float(match[1]) / (1000 if match[2].lower() == 'mm' else 1)
            values.add(value)
            review.explicit(field, value, evidence, unit='m', raw_unit=match[2], raw=match[1])
        if len(values) > 1:
            review.issue(field, 'Confirm which deck measurement governs across the released bays.')
    occupancy = set()
    for match, evidence in clauses(texts, rf'\b(?:a|each) seat may be empty or carry {COUNT} complete tables?\b'):
        if count(match[1]):
            occupancy.add(count(match[1]))
            review.explicit('tables_per_seat', [0, count(match[1])], evidence, raw=match[0],
                            unit='tables/seat', selectable=True)
        else:
            review.ask('tables_per_seat', 'Confirm the permitted positive count for an occupied seat.')
    if len(occupancy) > 1:
        review.issue('tables_per_seat', 'Confirm the permitted number of complete tables on a seat.')
    permissions = set()
    for match, evidence in clauses(texts, rf'\boccupied tracker accepts {COUNT} or {COUNT} equal strings\b'):
        choices = [count(match[1]), count(match[2])]
        if min(choices) < 1:
            review.issue('strings_per_occupied_tracker', 'An occupied tracker cannot have zero strings.')
            continue
        permissions.add(tuple(sorted(choices)))
        review.explicit('strings_per_occupied_tracker', choices, evidence, {'equal_strings': True}, raw=match[0],
                        unit='strings/tracker', selectable=True)
    if len(permissions) > 1:
        review.issue('strings_per_occupied_tracker', 'Resolve the different string options stated for an occupied tracker.')
    for match, evidence in clauses(texts, rf'(?:->|→) {_NUMBER} A collector\b'):
        review.explicit('collector_current_limit_a', float(match[1]), evidence, unit='A', raw=match[1])


def _rail_options(review, texts):
    _flags(review, texts, _RAIL_RULES)
    _counts(review, texts, 'courses_per_row', rf'\bone row is {COUNT} landscape courses? deep\b', 'courses/row')
    _counts(review, texts, 'converters_per_block', rf'\beach block is {COUNT} complete converters?\b', 'converters/block')
    _counts(review, texts, 'pairs_per_occupied_tracker',
            rf'(?<![\w.,+-]){COUNT} positive/negative pairs? per occupied tracker\b', 'pairs/tracker')


def _procurement(review, tables):
    if 'lots' in tables:
        for row, evidence in tables['lots'].rows(review):
            if row['allocation'].casefold() != 'one type throughout':
                continue
            raw = row['released codes']
            codes = re.split(r'\s+or\s+', raw, flags=re.I)
            if not all(valid_tag(code) for code in codes):
                review.ask('released_codes', 'Identify the exact eligible codes for each released lot.')
                continue
            scope = {'lot': row['lot'], 'supplier': row['supplier'], 'allocation': row['allocation']}
            review.explicit('released_codes', codes, evidence, scope, column='released codes', raw=raw, selectable=True)
    if 'purchasing' in tables:
        for row, evidence in tables['purchasing'].rows(review):
            state = row['purchasing status'].casefold()
            if state not in ('dedicated module lot', 'eligible block', 'only released cassette'):
                continue
            scope = {'position': row['position'], 'supplier': row['source'], 'allocation': state}
            if valid_tag(row['item code']):
                review.explicit('released_article', row['item code'], evidence, scope, column='item code',
                                selectable=state == 'eligible block')


def review_options(review, texts, tables):
    rail = any(_RAIL.search(text.text) for text in texts)
    if rail and 'bays' in tables:
        review.issue('register', 'Separate the bay and rail releases or confirm which mounting system governs.')
        return
    if rail:
        read_rails(review, tables.get('zones'), tables.get('assembly'))
        branch_wiring(review, tables.get('branches'))
        _rail_options(review, texts)
        _range(review, texts, 'dc_ac_ratio', _BLOCK_RATIO, 'per block', 'ratio')
        review.ask('rail_occupancy', 'Select the occupied bearings and complete cassettes per row; verify fit and access.')
        review.ask('block_choice', 'Select the permitted converter blocks, occupied inputs and equal string populations.')
    else:
        bays = read_bays(review, texts, tables.get('bays'))
        bay_wiring(review, texts, bays)
        _bay_options(review, texts)
        _range(review, texts, 'dc_ac_ratio', _PLANT_RATIO, 'per converter and plant', 'ratio')
        review.ask('bay_occupancy', 'Choose the occupied seats and whole table columns within each bay and check access.')
        review.ask('cabinet_wiring', 'Confirm string lengths and tracker use for each cabinet without assuming a string per table.')
    _flags(review, texts, _COMMON_RULES)
    _range(review, texts, 'dc_range_kwp', _POWER, 'plant', 'kWp')
    _procurement(review, tables)
    review.ask('design_choice', 'Confirm the released articles, DC nameplate and loading within the applicable design limits.')
