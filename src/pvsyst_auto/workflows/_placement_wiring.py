"""Capacity selection, stable module ownership and audited DC route generation."""
from __future__ import annotations

from collections import deque
import math

from pvsyst_auto.engineering.network import _ond_port_caps, solve_network
from pvsyst_auto.engineering.wiring_search import _equipment
from pvsyst_auto.scene.exclusions import point_in_polygon, segments_intersect
from pvsyst_auto.workflows.report_layout import _table_corners_3d


def electrical_options(electrical, target_tolerance):
    return dict(voltage_standard=electrical.voltage_standard, min_ambient_c=electrical.min_ambient_c,
                min_operating_c=electrical.min_operating_c, max_operating_c=electrical.max_operating_c,
                min_dc_ac_ratio=electrical.min_dc_ac_ratio, max_dc_ac_ratio=electrical.max_dc_ac_ratio,
                capacity_tolerance_pct=target_tolerance, beta_vmp_pct_per_c=electrical.beta_vmp_pct_per_c,
                alpha_isc_pct_per_c=electrical.alpha_isc_pct_per_c,
                **({'beta_voc_pct_per_c': electrical.beta_voc_pct_per_c} if electrical.beta_voc_pct_per_c is not None else {}))


def ratings(electrical):
    return dict(mppt_max_operating_current_a=electrical.mppt_max_operating_current_a,
                mppt_max_short_circuit_current_a=electrical.mppt_max_short_circuit_current_a,
                rating_reference=electrical.rating_reference)


def electrical_basis(store, pan, ond, electrical, options):
    assumptions = []
    equipment = _equipment(store, pan, ond, electrical.voltage_standard, ratings(electrical), options, assumptions)
    if electrical.beta_voc_pct_per_c is None and not any('derived from PAN' in item for item in assumptions):
        raise ValueError('Declare beta_voc_pct_per_c or select a PAN with a usable Voc temperature coefficient')
    equipment['port_caps'] = _ond_port_caps(store, ond)
    return equipment, assumptions


def _port_limit(equipment, wire):
    ports, connectors = equipment['ports'], equipment['connectors']
    caps = equipment['port_caps']
    # Without evenly documented connectors the physical solver authorizes one per MPPT.
    connectors_per_port = connectors // ports if connectors and connectors % ports == 0 else 1
    return min(wire.max_strings_per_mppt, connectors_per_port, caps['max_inputs'] or 64,
               math.floor(min(equipment['i_mppt'], caps['max_operating_current_a'] or math.inf,
                              equipment['idc'] / ports, caps['inverter_idcmax_a'] * 1.001 / ports) / equipment['hot_imp']),
               math.floor(equipment['isc_mppt'] / equipment['hot_isc']))


def capacities(request, candidate, equipment, tables, series, target):
    wire = request.electrical
    if not (series * equipment['cold_voc'] <= equipment['v_abs'] and
            equipment['v_min'] <= series * equipment['hot_vmp'] and series * equipment['cold_vmp'] <= equipment['v_max']):
        raise ValueError('Series count fails the cold Voc or temperature-adjusted MPPT voltage window')
    rows = candidate.module_rows
    quantum = series // math.gcd(series, rows)
    strings_fit = sum((t['module_columns'] // quantum) * quantum * rows // series for t in tables)
    ports = equipment['ports']
    fixed_units = len(request.dc_routing.inverter_terminals) if request.dc_routing else wire.inverter_count
    choices = []
    for load in range(1, _port_limit(equipment, wire) + 1):
        per_inv = load * ports
        ratio = series * per_inv * equipment['module_kw'] / equipment['ac_kw']
        if not wire.min_dc_ac_ratio <= ratio <= wire.max_dc_ac_ratio:
            continue
        for units in ([fixed_units] if fixed_units is not None else range(1, min(128, strings_fit // per_inv) + 1)):
            count = units * per_inv
            if (count > strings_fit or count > 4000 or count * series > 100_000
                    or (count * series) % rows):
                continue
            dc_kw = count * series * equipment['module_kw']
            if target is not None and abs(dc_kw - target) > target * request.target_tolerance_pct / 100 + 1e-8:
                continue
            choices.append((count, units, load, dc_kw, ratio))
    if not choices:
        raise ValueError(f'No complete inverter fleet satisfies the rating, target and whole-string table capacity ({strings_fit} strings fit)')
    return sorted(choices, key=lambda v: (abs(v[3] - target) if target is not None else -v[3], v[1], abs(v[4] - 1.1), v[2]))


def _module_point(corners, row, col, table, along_w, chord_w, config):
    tracker = 'axis_azimuth_deg' in table
    along_size = table['larg_shed_m'] if tracker else table['long_shed_m']
    chord_size = table['long_shed_m'] if tracker else table['larg_shed_m']
    x = (col * (along_w + config.spacing_x_m) + along_w / 2) / along_size
    y = (row * (chord_w + config.spacing_y_m) + chord_w / 2) / chord_size
    a, b, c = (corners[0], corners[3], corners[1]) if tracker else (corners[0], corners[1], corners[3])
    return [round(a[i] + x * (b[i] - a[i]) + y * (c[i] - a[i]), 6) for i in range(3)]


def build_inventory(tables, candidate, dimensions, series, request):
    table_rows, strings, modules = [], [], []
    w, h = dimensions['width_m'], dimensions['length_m']
    along, chord = (h, w) if candidate.module_orientation == 'landscape' else (w, h)
    for idx, table in enumerate(tables, 1):
        table_id = f'T{idx:04d}'
        corners = _table_corners_3d(table)
        positions = [(row, col) for col in range(table['module_columns']) for row in (
            range(table['module_rows']) if col % 2 == 0 else range(table['module_rows'] - 1, -1, -1))]
        member_ids = []
        for start in range(0, len(positions), series):
            string_id = f'S{len(strings) + 1:06d}'
            member_ids.append(string_id)
            members = []
            for pos, (row, col) in enumerate(positions[start:start + series], 1):
                identifier = f'{table_id}-R{row + 1:02d}-C{col + 1:03d}'
                point = _module_point(corners, row, col, table, along, chord, request)
                modules.append(dict(id=identifier, table_id=table_id, string_id=string_id, string_position=pos,
                                    row=row + 1, column=col + 1, center_enu_m=point))
                members.append(identifier)
            # Preserve both modeled terminals, using the midpoint as the cable plan's approximate home-run origin.
            head, tail = modules[-len(members)]['center_enu_m'], modules[-1]['center_enu_m']
            terminal = [round((a + b) / 2, 6) for a, b in zip(head, tail)]
            strings.append(dict(id=string_id, table_id=table_id, modules_per_string=series, module_ids=members,
                                first_module_enu_m=head, last_module_enu_m=tail, terminal_enu_m=terminal))
        table_rows.append({**table, 'id': table_id, 'string_ids': member_ids,
                           'corners_enu_m': [list(corner) for corner in corners]})
    return dict(tables=table_rows, strings=strings, modules=modules)


def _segment_clear(a, b, polygon, exclusions):
    def crosses(loop):
        return any(segments_intersect(*a, *b, *p, *q) for p, q in zip(loop, loop[1:] + loop[:1]))

    if not point_in_polygon(*a, polygon) or not point_in_polygon(*b, polygon) or crosses(polygon):
        return False
    return all(not (point_in_polygon(*a, loop) or point_in_polygon(*b, loop) or crosses(loop)) for loop in exclusions)


def _assign(strings, unit_count, strings_per_unit, wire, polygon, exclusions):
    if wire is None:
        return [[(item, None) for item in strings[start:start + strings_per_unit]]
                for start in range(0, len(strings), strings_per_unit)]
    if len(strings) * unit_count > 150_000:
        raise ValueError('DC route assignment exceeds 150,000 string-to-station checks')
    if len({tuple(pt) for pt in wire.inverter_terminals}) != unit_count:
        raise ValueError('Inverter routing terminals must have distinct locations')
    options = []
    for item in strings:
        start = item['terminal_enu_m']
        feasible = []
        # Half the endpoint separation represents breakout to the modeled midpoint.
        breakout = math.dist(item['first_module_enu_m'], item['last_module_enu_m']) / 2
        for idx, end in enumerate(wire.inverter_terminals):
            length = math.dist(start, end) + breakout + wire.terminal_lead_m
            if length <= wire.max_run_m and _segment_clear(start[:2], end[:2], polygon, exclusions):
                feasible.append((length, idx))
        if not feasible:
            raise ValueError(f'String {item["id"]} has no clear DC corridor within max_run_m')
        options.append((len(feasible), item['id'], item, sorted(feasible)))
    # Augment assignments when a feasible station is occupied, preserving deterministic tie order.
    feasible_by_id = {identifier: group for _, identifier, _, group in options}
    items = {identifier: item for _, identifier, item, _ in options}
    units = [{} for _ in range(unit_count)]
    for _, identifier, _, _ in sorted(options):
        queue, from_station, from_string = deque([identifier]), {}, {identifier: None}
        free = None
        while queue and free is None:
            member = queue.popleft()
            for length, station in feasible_by_id[member]:
                if station in from_station:
                    continue
                from_station[station] = (member, length)
                if len(units[station]) < strings_per_unit:
                    free = station
                    break
                for resident in units[station]:
                    if resident not in from_string:
                        from_string[resident] = station
                        queue.append(resident)
        if free is None:
            raise ValueError(f'No capacity-constrained DC station assignment can include {identifier}')
        station = free
        while station is not None:
            member, length = from_station[station]
            units[station][member] = length
            station = from_string[member]
            if station is not None:
                units[station].pop(member)
    return [[(items[identifier], length) for identifier, length in sorted(group.items())] for group in units]


def bind_network(inventory, request, polygon, exclusions, equipment, allocation):
    count, unit_count, load, _, _ = allocation
    per_inv = load * equipment['ports']
    strings = inventory['strings']
    batches = _assign(strings, unit_count, per_inv, request.dc_routing, polygon, exclusions)
    inverters, port_rows, circuits, cable_rows, terminals = [], [], [], [], []
    wire = request.dc_routing
    for unit, batch in enumerate(batches, 1):
        inv_id = f'INV{unit:03d}'
        inverters.append(dict(id=inv_id, required=True))
        for port in range(1, equipment['ports'] + 1):
            part = batch[(port - 1) * load:port * load]
            target = dict(kind='mppt', id=inv_id, mppt=port)
            port_rows.append(dict(inverter_id=inv_id, mppt=port, string_ids=[item['id'] for item, _ in part]))
            if wire:
                terminals.append({**target, 'enu_m': wire.inverter_terminals[unit - 1]})
            for item, length in part:
                item.update(inverter_id=inv_id, mppt=port)
                circuits.append({k: item[k] for k in ('id', 'modules_per_string', 'inverter_id', 'mppt')})
                if wire:
                    source = dict(kind='string', id=item['id'])
                    terminals.append({**source, 'enu_m': item['terminal_enu_m']})
                    cable = {k: v for k, v in wire.model_dump(exclude_none=True).items()
                             if k in ('metal', 'section_mm2', 'conductor_c', 'resistance_ohm_per_km_20')}
                    cable_rows.append(dict(id=f'DC-{item["id"]}', kind='dc_string', source=source, target=target,
                                           one_way_m=length, length_basis='estimated', **cable))
    inventory.update(inverters=inverters, ports=port_rows)
    modules = len(inventory['modules'])
    network = dict(zones=[dict(id='Placement', orientation_id=1, module_count=modules, available_slots=modules,
                              string_count=count, strings=circuits)], inverters=inverters,
                   search_limit=250_000, **ratings(request.electrical))
    route = None if wire is None else dict(reference=wire.reference, cables=cable_rows, terminals=terminals)
    return network, route


def confirm_network(store, network, options, pan, ond, scope, capacity):
    search = solve_network(store, pan_name=pan, ond_name=ond,
                           network={k: v for k, v in network.items() if k != 'search_limit'},
                           scope=scope, target_dc_kw=round(capacity, 3), purpose='new_design', **options)
    if search['status'] != 'ready' or not search['recommended']:
        reasons = [issue.get('message', str(issue)) for issue in search['issues']]
        raise ValueError('Physical network did not confirm the generated ports: ' + '; '.join(reasons + search['questions']))
    mapping = search['recommended']['mapping']
    expected = {(row['id'], row['inverter_id'], row['mppt']) for row in network['zones'][0]['strings']}
    actual = {(row['id'], row['inverter_id'], row['mppt']) for row in mapping['strings']}
    if actual != expected or mapping['inferred_string_groups']:
        raise ValueError('Resolved wiring differs from the fully locked generated string inventory')
    return search
