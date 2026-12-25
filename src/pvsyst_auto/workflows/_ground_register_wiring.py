"""Trace closed course-to-socket rules, without inventing string or unit tags."""
from __future__ import annotations

from ._constraint_text import COUNT, count
from ._ground_register_layout import valid_tag


_TAG = r'([A-Z0-9][A-Z0-9_-]{0,31})'


def read_terminations(register, doc):
    _bay_rules(register, doc)
    _lane_rules(register, doc)
    register.read(doc, 'course_ports',
                  rf'\bat each ([A-Z]+) position the entire low course is one series circuit landed on {_TAG}; '
                  rf'the entire high course is one series circuit landed on {_TAG}\b',
                  lambda match: {'prefix': match[1], 'low': match[2], 'high': match[3]})
    register.read(doc, 'tracker_rule',
                  r'\bboth land at the row unit, tracker number equal to ([A-Z]+) number\b',
                  lambda match: match[1])
    register.read(doc, 'separate_ports', rf'\b{_TAG} and {_TAG} are separate sockets of that tracker\b',
                  lambda match: sorted((match[1], match[2])))
    register.read(doc, 'closed_landings', r'\bno other landings, parallels or row transfers\b')


def _bay_rules(register, doc):
    register.read(doc, 'panels_per_opening', rf'\bPV (?:panel|module) {COUNT} per frame opening\b',
                  lambda match: count(match[1]))
    register.read(doc, 'units_per_bay', rf'\b(?:conversion unit|inverter) {COUNT} per occupied bay within a bank\b',
                  lambda match: count(match[1]), scope={'basis': 'occupied_bay'})
    register.read(doc, 'cassette_series', r'\b(?:one|1|each) cassette in series as (?:one|1|a single) string\b')
    register.read(doc, 'bay_port_rule',
                  rf'\b(?:for|in) each bay (?:land|connect) west and east cassettes of each row (?:at|to) separate ports {_TAG} and {_TAG} '
                  r'of the same-numbered tracker on (?:that|the) bay unit\b',
                  lambda match: {'west': match[1], 'east': match[2], 'tracker': 'row_number'},
                  scope={'basis': 'each_row_in_occupied_bay'})
    register.read(doc, 'bank_collector', rf'\b{COUNT} (\d{{1,6}}) A bar per bank, {COUNT} (\d{{1,6}}) A ways\b',
                  lambda match: {'bars': count(match[1]), 'bar_a': int(match[2]),
                                 'ways': count(match[3]), 'way_a': int(match[4])}, scope={'basis': 'per_bank'})
    register.read(doc, 'no_interbank_dc', r'\bno inter-bank DC links\b')


def _lane_rules(register, doc):
    allocation = r'\b(?![^\r\n]*\b(?:not|except|exclude|example|superseded|optionally|instead)\b)[^\r\n]{0,120}?\b'
    register.read(doc, 'units_per_lane', rf'(?m)^[^\S\r\n]*inverter{allocation}{COUNT} per lane\b',
                  lambda match: count(match[1]), scope={'basis': 'per_lane'})
    register.read(doc, 'all_bed_openings', rf'(?m)^[^\S\r\n]*(?:laminate|PV module){allocation}every (?:[\w.-]+ )?opening\b')
    register.read(doc, 'bed_tracker_rule',
                  r'\beach bed (?:is assigned to|uses) its own tracker in west-to-east order from input (\d{1,5}) on the lane inverter\b',
                  lambda match: {'first_input': int(match[1]), 'order': 'west_to_east'}, scope={'basis': 'per_lane'})
    register.read(doc, 'bed_port_rule',
                  rf'\b(?:terminate|connect) the {COUNT} lowest levels? (?:together )?as (?:a single|one) series string on port {_TAG} '
                  rf'and the upper {COUNT} (?:together )?as a separate series string on port {_TAG}\b',
                  lambda match: {'lower_levels': count(match[1]), 'lower_port': match[2],
                                 'upper_levels': count(match[3]), 'upper_port': match[4]}, scope={'basis': 'per_bed'})
    register.read(doc, 'no_bed_joins', r'\bno inter-bed links, split strings or external joins\b')
    register.read(doc, 'unused_trackers_idle', r'\bleave any unallocated trackers idle\b')
    for field, equipment, basis in (('branch_current_a', 'branch', 'lane'), ('bus_current_a', 'bus', 'block')):
        register.read(doc, field, rf'\bone (\d{{1,6}}) A {equipment} per {basis}\b',
                      lambda match: int(match[1]), 'A', scope={'basis': 'per_' + basis})


def _bay_connections(register):
    formats = register.keyed('cassette_format', 'cassette')
    series = register.one('cassette_series')
    rule = register.one('bay_port_rule')
    openings = register.one('panels_per_opening')
    if not (formats or series or rule or register.local.get('bank_rows')):
        return
    lengths = []
    if not formats or not series or not openings or openings['value'] != 1:
        register.ask('cassette_series', 'Confirm each cassette format, one panel per opening and a whole cassette per series string.')
    else:
        for cassette in formats.values():
            shape = cassette['value']
            scope = {**cassette['scope'], 'basis': 'cassette_option'}
            modules = register.derive('modules_per_cassette', shape['courses'] * shape['frames_across'],
                                      cassette, openings, *register.local.get('cassette_codes', []), scope=scope)
            lengths.append(register.derive('modules_per_string', modules['value'], modules, series, scope=scope))
    units = register.one('units_per_bay')
    across = register.one('cassettes_per_bay_row')
    row_count = register.one('rows_per_bay')
    if not all((rule, units, series, across, row_count)):
        register.ask('bay_port_rule', 'Confirm the bay converter allocation, full row coverage and west/east tracker ports.')
        return
    ports = rule['value']
    if (ports['west'].casefold() == ports['east'].casefold() or across['value'] != 2
            or units['value'] != 1 or not row_count['value']):
        register.issue('bay_port_rule', 'The occupied bay needs distinct west/east sockets and one unit serving every row.')
        return
    basis = {'basis': 'per_occupied_bay'}
    quantity = register.derive('cassettes_per_bay', row_count['value'] * across['value'], row_count, across, scope=basis)
    strings = register.derive('strings_per_bay', quantity['value'], quantity, series, rule, units, scope=basis)
    register.derive('trackers_per_bay', row_count['value'], row_count, rule, units, scope=basis)
    for length in lengths:
        register.derive('modules_per_bay', length['value'] * strings['value'], length, strings,
                        scope={**length['scope'], **basis})
    register.reserve(sum(len(bank['value']['row_numbers']) for bank in register.local.get('bank_rows', [])))
    for bank in register.local.get('bank_rows', []):
        for number in bank['value']['row_numbers']:
            register.derive('bay_row_connection', {'mppt': number, 'west_port': ports['west'], 'east_port': ports['east']},
                            bank, rule, units, quantity, series, scope={**bank['scope'], **basis, 'row': number})


def _bed_connections(register):
    formats = register.keyed('bed_format', 'bed')
    ports = register.one('bed_port_rule')
    tracker = register.one('bed_tracker_rule')
    units = register.one('units_per_lane')
    openings = register.one('all_bed_openings')
    joins = register.one('no_bed_joins')
    if not (formats or ports or tracker or register.local.get('block')):
        return
    if not all((formats, ports, tracker, units, openings, joins)):
        register.ask('bed_port_rule', 'Confirm the bed options, filled openings, complete level strings and tracker assignment per lane.')
        return
    rule = ports['value']
    if (units['value'] != 1 or tracker['value']['first_input'] < 1
            or min(rule['lower_levels'], rule['upper_levels']) < 1
            or rule['lower_port'].casefold() == rule['upper_port'].casefold()):
        register.issue('bed_port_rule', 'Confirm one lane unit, a positive first tracker and two distinct level-string ports.')
        return
    for bed in formats.values():
        shape = bed['value']
        scope = {**bed['scope'], 'basis': 'bed_option'}
        if shape['levels'] != rule['lower_levels'] + rule['upper_levels']:
            register.issue('bed_port_rule', f'The two level strings do not cover bed {scope["bed"]} exactly.')
            continue
        modules = register.derive('modules_per_bed', shape['frames_across'] * shape['levels'], bed, openings,
                                  *register.local.get('bed_codes', []), scope=scope)
        strings = []
        for part in ('lower', 'upper'):
            local = {**scope, 'levels': part, 'port': rule[part + '_port']}
            strings.append(register.derive('modules_per_string', shape['frames_across'] * rule[part + '_levels'],
                                           modules, ports, joins, tracker, units, scope=local))
        register.derive('strings_per_bed', len(strings), *strings, scope=scope)


def review_connection_rules(register):
    _bay_connections(register)
    _bed_connections(register)


def _units(register, rows, coverage, dc_power):
    allocation = register.one('units_per_row')
    tags = [row['value'].get('unit_tag', '') for row in rows]
    if not allocation or not all(map(valid_tag, tags)):
        register.ask('unit_tag', 'Confirm one assigned inverter and its unique tag for every rack row.')
        return
    if allocation['value'] != 1 or len(set(tag.casefold() for tag in tags)) != len(tags):
        register.issue('unit_tag', 'The row tags do not establish one distinct conversion unit per row.')
        return
    count = register.derive('inverter_count', len(rows), coverage, allocation, *rows)
    power = register.resolved('inverter.nominal_ac_kw')
    if power:
        installed = len(rows) * power['value']
        declared = register.resolved('ac_capacity_kw')
        if declared and abs(declared['value'] - installed) > 1e-6:
            register.issue('installed_ac_kw', 'Row assignments and selected nominal rating disagree with the recorded AC capacity.')
        else:
            ac_power = register.derive('installed_ac_kw', installed, count, power, unit='kW')
            if dc_power and installed > 0:
                register.derive('dc_ac_ratio', dc_power['value'] / installed, dc_power, ac_power)
    return count


def _branches(register, rows, units):
    banks = register.one('bank_count')
    if not banks and not any('bank' in row['value'] or 'way' in row['value'] for row in rows):
        return
    pairs = set()
    for row in rows:
        bank = row['value'].get('bank', '')
        way = row['value'].get('way', '')
        if not valid_tag(bank) or not valid_tag(way):
            register.ask('branch', 'Confirm the outgoing bank and way for each row unit.')
            return
        pair = (bank.casefold(), int(way) if way.isdecimal() else way.casefold())
        if pair in pairs:
            register.issue('branch', 'Duplicate bank and way allocation. Confirm each row branch termination.')
            return
        pairs.add(pair)
    if banks and len({bank for bank, way in pairs}) != banks['value']:
        register.issue('bank_count', 'The branch schedule does not cover the declared outgoing groups.')
        return
    register.derive('branch_count', len(pairs), units, *rows, *([banks] if banks else []))


def review_wiring(register, tables, coverage, dc_power):
    rows = register.inputs['row_setout']
    units = _units(register, rows, coverage, dc_power)
    if not units:
        return
    _branches(register, rows, units)
    ports = register.one('course_ports')
    tracker = register.one('tracker_rule')
    separate = register.one('separate_ports')
    closed = register.one('closed_landings')
    sequence = register.one('table_sequence')
    if not all((ports, tracker, separate, closed)):
        register.ask('string_connection', 'Supply the complete series circuit, tracker and separate socket assignments for every table.')
        return
    rule = ports['value']
    names = [rule['low'], rule['high']]
    if (len(set(name.casefold() for name in names)) != 2 or sorted(names) != separate['value']
            or not rule['prefix'] == tracker['value'] == sequence['value']['prefix']):
        register.issue('string_connection', 'The course, position and tracker socket records disagree.')
        return
    if any(fact['value']['courses'] != len(names) for fact in tables):
        register.issue('course_ports', 'The two-course landing schedule does not cover the recorded table build.')
        return
    limit = register.resolved('inverter.mppt_count')
    sockets = register.resolved('inverter.ports_per_mppt')
    if limit and max(item['value']['position'] for item in tables) > limit['value']:
        register.issue('tracker_rule', 'A numbered tracker exceeds the selected inverter tracker count.')
        return
    if sockets and len(names) > sockets['value']:
        register.issue('course_ports', 'The selected tracker has too few separate sockets for these circuits.')
        return
    totals = {'modules_per_string': tables[0]['value']['frames_per_course'], 'string_count': len(tables) * len(names),
              'used_mppt_count': len(tables), 'strings_per_mppt': len(names)}
    checks = [register.agrees(field, value) for field, value in totals.items()]
    if not all(checks):
        return
    by_row = {item['value']['row']: item for item in rows}
    register.reserve(len(tables) * len(names) + 4)
    links = []
    for table in tables:
        layout = table['value']
        row = by_row[layout['row']]
        for course in ('low', 'high'):
            assignment = {'row': layout['row'], 'table': layout['table'], 'course': course,
                          'unit_tag': row['value']['unit_tag'], 'mppt': layout['position'],
                          'port': rule[course], 'modules_per_string': layout['frames_per_course']}
            links.append(register.derive('string_connection', assignment, table, row, units, ports, tracker,
                                         separate, closed, scope={**table['scope'], 'course': course}))
    for field, value in totals.items():
        register.derive(field, value, *links)
