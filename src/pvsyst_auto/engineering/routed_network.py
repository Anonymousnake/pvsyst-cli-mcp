"""Calculate and audit a physically routed PV electrical network at one operating point."""
from __future__ import annotations

from collections import defaultdict
import math

from pvsyst_auto.engineering._routed_ac import AC_ENDPOINTS, AC_KINDS, ac_sources, resolve_ac
from pvsyst_auto.engineering._routed_inputs import RoutedNetwork
from pvsyst_auto.engineering._routed_inventory import index_inventory, unique_key
from pvsyst_auto.engineering._routed_projection import project_ac, project_dc
from pvsyst_auto.engineering.electrical_bom import _ALPHA_20, _rho_at_temp


__all__ = ['RoutedNetwork', 'resolve_routed_network']

_TERMINAL_TOL_M = 0.001


def _known_terminal(terminal, inventory, ac, transformers):
    kind, identifier, _ = terminal.key()
    tables = {'string': inventory.named, 'combiner': inventory.combiners, 'mppt': inventory.ports,
              'inverter_ac': ac, 'tx_lv': transformers, 'tx_mv': transformers}
    if kind in tables:
        key = terminal.key() if kind in ('mppt', 'inverter_ac') else identifier
        if key not in tables[kind]:
            raise ValueError(f'Unknown {kind} terminal {terminal.id!r} MPPT={terminal.mppt}')


def _bind_position(positions, endpoint, point):
    given = positions.setdefault(endpoint.key(), point)
    if math.dist(given, point) > _TERMINAL_TOL_M:
        raise ValueError(f'Conflicting ENU coordinates for {endpoint.kind} terminal {endpoint.id!r}')


def _validate_routes(request, inventory, ac, transformers):
    positions, ids, grids = {}, dict.fromkeys(transformers), set()
    for terminal in request.terminals:
        _known_terminal(terminal, inventory, ac, transformers)
        if terminal.key() in positions:
            raise ValueError(f'Duplicate terminal {terminal.kind} {terminal.id!r} MPPT={terminal.mppt}')
        positions[terminal.key()] = terminal.enu_m
        if terminal.kind == 'grid':
            grids.add(terminal.key())
    dc_strings, dc_feeders = {}, {}
    for cable in request.cables:
        ids[unique_key(ids, cable.id, 'routed cable/transformer')] = cable
        for terminal in (cable.source, cable.target):
            _known_terminal(terminal, inventory, ac, transformers)
            if terminal.kind == 'grid':
                grids.add(terminal.key())
        a, b = cable.source.key(), cable.target.key()
        if a == b:
            raise ValueError(f'Cable {cable.id!r} has the same source and target')
        if cable.kind == 'dc_string':
            if a[0] != 'string' or b != inventory.named[a[1]].target:
                raise ValueError(f'Cable {cable.id!r} conflicts with the physical string endpoint')
            dc_strings[unique_key(dc_strings, cable.source.id, 'routed string branch')] = cable
        elif cable.kind == 'dc_feeder':
            if a[0] != 'combiner' or a[1] not in inventory.by_combiner:
                raise ValueError(f'Cable {cable.id!r} requires a physical combiner with connected strings')
            destination = inventory.by_combiner[a[1]][0].port.key
            if b != destination:
                raise ValueError(f'Cable {cable.id!r} conflicts with the physical combiner endpoint')
            dc_feeders[unique_key(dc_feeders, cable.source.id, 'routed combiner feeder')] = cable
        else:
            exits, entries = AC_ENDPOINTS[cable.kind]
            if a[0] not in exits or b[0] not in entries:
                raise ValueError(f'Invalid {cable.kind} endpoints on cable {cable.id!r}: {a[0]} to {b[0]}')
        if cable.one_way_enu_m is not None:
            _bind_position(positions, cable.source, cable.one_way_enu_m[0])
            _bind_position(positions, cable.target, cable.one_way_enu_m[-1])
    if len(grids) > 1:
        raise ValueError('The routed network supports one grid connection point')
    return positions, dc_strings, dc_feeders


def _cable_record(cable, positions, reference):
    start, end = positions.get(cable.source.key()), positions.get(cable.target.key())
    points = cable.one_way_enu_m
    length = cable.one_way_m
    basis = 'estimated' if cable.estimate_straight else cable.length_basis
    method = 'length' if length is not None else 'polyline'
    flow_issue = None
    if cable.estimate_straight:
        method = 'straight_line'
        if start is None or end is None:
            flow_issue = 'terminal_coordinates_missing'
        else:
            points = [start, end]
    if points is not None:
        segments = [math.dist(a, b) for a, b in zip(points, points[1:])]
        if any(step == 0 for step in segments):
            raise ValueError(f'Cable {cable.id!r} has consecutive coincident ENU points')
        length = math.fsum(segments)
    if length is not None:
        if not 0 < length <= 100_000:
            raise ValueError(f'Cable {cable.id!r} requires a one-way length greater than 0 and at most 100 km')
        if start is not None and end is not None and length + _TERMINAL_TOL_M < math.dist(start, end):
            raise ValueError(f'Cable {cable.id!r} is shorter than the straight distance between its terminals')
    rho = _rho_at_temp(cable.metal, cable.conductor_c)
    if cable.resistance_ohm_per_km_20 is None:
        ohm_per_m = rho / cable.section_mm2
        r_basis = 'bulk_metal_model'
    else:
        ohm_per_m = cable.resistance_ohm_per_km_20 / 1000 * (1 + _ALPHA_20[cable.metal] * (cable.conductor_c - 20))
        r_basis = 'declared_conductor_resistance_20c'
    dc = cable.kind not in AC_KINDS
    conductors = (2 if dc else 3) * cable.parallel
    resistance = None if length is None else length * ohm_per_m / cable.parallel * (2 if dc else 1)
    return dict(id=cable.id, kind=cable.kind, source=cable.source.model_dump(exclude_none=True),
                target=cable.target.model_dump(exclude_none=True), reference=cable.reference or reference,
                metal=cable.metal, section_mm2=cable.section_mm2, conductor_c=cable.conductor_c,
                parallel=cable.parallel, voltage_v=cable.voltage_v, path_enu_m=points,
                length_basis=basis, length_method=method, one_way_m=length, conductor_count=conductors,
                conductor_m=None if length is None else conductors * length,
                resistance_kind='dc_loop' if dc else 'ac_per_phase', resistance_basis=r_basis,
                rho_ohm_mm2_m=ohm_per_m * cable.section_mm2, resistance_ohm=resistance,
                current_a=None, current_per_conductor_a=None, loss_w=None, flow_issue=flow_issue,
                projection='report_only')


def _string_current(group, branches):
    if group.id is not None:
        cable = branches.get(group.id.casefold())
        if cable is not None and cable.dc_current_a is not None:
            return cable.dc_current_a, 'declared_string_reference'
    return group.port.current_a, group.port.current_basis


def _dc_record(record, port, current, basis):
    if current is None and record['flow_issue'] is None:
        record['flow_issue'] = 'dc_current_unknown'
    record.update(current_a=current, current_basis=basis, subarray_id=port.subarray_id,
                  physical_mppt={'inverter_id': port.inverter_id, 'mppt': port.number},
                  current_per_conductor_a=None if current is None else current / record['parallel'])
    if current is not None and record['resistance_ohm'] is not None:
        record['loss_w'] = current**2 * record['resistance_ohm']


def _resolve_dc(inventory, branches, feeders, ledger):
    for key, cable in branches.items():
        group = inventory.named[key]
        record = ledger[cable.id.casefold()]
        record.update(string_count=1, zone_id=group.zone_id, modules_per_string=group.port.series,
                      physical_endpoint_locked=group.endpoint_locked)
        _dc_record(record, group.port, *_string_current(group, branches))
    for key, cable in feeders.items():
        groups = inventory.by_combiner[key]
        record = ledger[cable.id.casefold()]
        terms = [(_string_current(group, branches), group.count) for group in groups]
        current = None if any(value is None for (value, _), _ in terms) else math.fsum(
            value * count for (value, _), count in terms)
        record.update(string_count=sum(group.count for group in groups),
                      named_string_ids=[group.id for group in groups if group.id is not None],
                      inferred_string_count=sum(group.count for group in groups if group.id is None),
                      member_current_bases=sorted({basis for (_, basis), _ in terms if basis is not None}))
        _dc_record(record, groups[0].port, current, 'sum_of_physical_combiner_members')
    inference = [{'zone_id': group.zone_id, 'count': group.count, 'modules_per_string': group.port.series,
                  'inverter_id': group.port.inverter_id, 'mppt': group.port.number, 'combiner_id': group.combiner,
                  'subarray_id': group.port.subarray_id} for group in inventory.inferred]
    missing_strings = sorted(inventory.named[key].id for key in inventory.named.keys() - branches.keys())
    missing_feeders = sorted(inventory.combiners[key]['id'] for key in inventory.by_combiner.keys() - feeders.keys())
    unresolved = [entry['id'] for entry in ledger.values() if entry['kind'] not in AC_KINDS and entry['loss_w'] is None]
    unmapped = [{'inverter_id': port.inverter_id, 'mppt': port.number} for port in inventory.ports.values()
                if port.subarray_id is None]
    physical = bool(inventory.ports)
    complete = physical and not (inference or missing_strings or missing_feeders or unresolved)
    return dict(complete=complete, physical_inventory_present=physical, named_string_count=len(inventory.named),
                inferred_string_count=sum(item['count'] for item in inference), inferred_string_groups=inference,
                missing_string_cables=missing_strings, missing_combiner_feeders=missing_feeders,
                unresolved_loss_ids=unresolved, mppts_without_native_subarray=unmapped,
                native_subarrays_without_mppts=inventory.unmapped_rows)


def _bom(ledger, tx_ledger):
    grouped = defaultdict(list)
    for item in ledger.values():
        grouped[item['kind'], item['metal'], item['section_mm2'], item['voltage_v']].append(item)
    cables = []
    for (kind, metal, section, voltage), records in sorted(grouped.items()):
        known = [item for item in records if item['one_way_m'] is not None]
        cables.append(dict(kind=kind, metal=metal, section_mm2=section, voltage_v=voltage, routes=len(records),
                           runs=sum(item['parallel'] for item in records),
                           conductor_pieces=sum(item['conductor_count'] for item in records),
                           known_conductor_m=math.fsum(item['conductor_m'] for item in known),
                           estimated_conductor_m=math.fsum(item['conductor_m'] for item in known
                                                          if item['length_basis'] == 'estimated'),
                           unresolved_route_ids=[item['id'] for item in records if item['one_way_m'] is None]))
    return {'cables': cables, 'transformers': [dict(id=tx['id'], rating_kva=tx['rating_kva'],
                                                  lv_voltage_v=tx['lv_voltage_v'], mv_voltage_v=tx['mv_voltage_v'])
                                             for tx in tx_ledger]}


def _loss_account(ledger, tx_ledger, complete_dc, complete_ac):
    grouped = defaultdict(list)
    for record in (*ledger.values(), *tx_ledger):
        grouped[record['kind']].append(record)
    by_kind = {}
    for kind in ('dc_string', 'dc_feeder', 'lv_ac', 'transformer', 'mv_ac'):
        records = grouped[kind]
        known = [item for item in records if item['loss_w'] is not None]
        by_kind[kind] = dict(known_w=math.fsum(item['loss_w'] for item in known),
                             native_projected_w=math.fsum(item['loss_w'] for item in known if item['projection'] == 'native'),
                             report_only_w=math.fsum(item['loss_w'] for item in known if item['projection'] == 'report_only'),
                             unresolved_declared_count=len(records) - len(known))
    known_total = math.fsum(stage['known_w'] for stage in by_kind.values())
    return dict(by_kind=by_kind, known_total_w=known_total,
                total_w=known_total if complete_dc and complete_ac else None,
                native_projected_w=math.fsum(stage['native_projected_w'] for stage in by_kind.values()),
                report_only_w=math.fsum(stage['report_only_w'] for stage in by_kind.values()))


def resolve_routed_network(config: dict, *, rows: list[dict], networks: list[dict],
                           module_imp_a: float | None = None) -> dict:
    """Return a JSON-serializable ledger and separately scoped native loss payloads."""
    request = RoutedNetwork.model_validate(config)
    inventory = index_inventory(rows, networks, module_imp_a)
    sources = ac_sources(request, inventory)
    transformers = {}
    for item in request.transformers:
        transformers[unique_key(transformers, item.id, 'transformer')] = item
    positions, branches, feeders = _validate_routes(request, inventory, sources, transformers)
    ledger = {cable.id.casefold(): _cable_record(cable, positions, request.reference) for cable in request.cables}
    dc = _resolve_dc(inventory, branches, feeders, ledger)
    tx_ledger, injection, ac = resolve_ac(request, sources, transformers, ledger)
    if request.require_complete and not (dc['complete'] and ac['complete']):
        scopes = ', '.join(name for name, state in (('DC', dc), ('AC', ac)) if not state['complete'])
        raise ValueError(f'Incomplete routed network ({scopes}); inspect completeness with require_complete=false')
    dc_wiring, dc_projection = project_dc(rows, inventory, dc, ledger)
    ac_cabling, ac_projection = project_ac(request, rows, inventory, sources, ledger)
    return dict(reference=request.reference, basis='reference_operating_point',
                assumptions={'ac': 'balanced_three_phase_radial_fixed_voltage_active_losses_only',
                             'dc': 'declared_or_resolved_reference_currents_fixed_conductor_temperature',
                             'parallel_conductors': 'identical_and_equal_current',
                             'inverter_dc_to_ac_conversion': 'independent_ac_source_operating_point'},
                completeness={'complete': dc['complete'] and ac['complete'], 'dc': dc, 'ac': ac},
                dc_wiring=dc_wiring, ac_cabling=ac_cabling,
                projection={'dc': dc_projection, 'ac': ac_projection, 'transformer': 'report_only', 'mv_ac': 'report_only'},
                losses=_loss_account(ledger, tx_ledger, dc['complete'], ac['complete']),
                cables=list(ledger.values()), transformers=tx_ledger, ac_sources=list(sources.values()),
                grid=injection, bom=_bom(ledger, tx_ledger))
