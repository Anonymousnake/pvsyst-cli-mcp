"""Balanced, positive-sequence reference-point flow for a radial AC route graph."""
from __future__ import annotations

from collections import defaultdict, deque
import math

from pvsyst_auto.engineering._routed_inventory import positive_number, unique_key


AC_KINDS = {'lv_ac', 'mv_ac'}
AC_ENDPOINTS = {
    'lv_ac': ({'inverter_ac', 'lv_bus'}, {'lv_bus', 'tx_lv', 'grid'}),
    'mv_ac': ({'tx_mv', 'mv_bus'}, {'mv_bus', 'grid'}),
}


def ac_sources(request, inventory):
    declared = {}
    for source in request.ac_sources:
        key = unique_key(declared, source.inverter_id, 'AC source inverter')
        declared[key] = source
    active = {key: device for key, device in inventory.inverters.items() if device['ports']}
    if inventory.inverters:
        if unknown := declared.keys() - active.keys():
            raise ValueError(f'AC sources reference inactive or unknown physical inverters: {sorted(unknown)}')
    sources = {}
    for key in sorted(active.keys() | declared.keys()):
        if key in declared:
            item = declared[key]
            values = item.inverter_id, item.active_kw, item.reactive_kvar, 'declared', item.reference or request.reference
        else:
            device = active[key]
            nominal = device.get('installed_ac_kw')
            if nominal is not None:
                nominal = positive_number(nominal, f'Physical inverter {device["id"]!r} installed_ac_kw')
            values = device['id'], nominal, 0, 'nameplate_unity_pf_estimate', request.reference
        sources['inverter_ac', key, None] = dict(zip(
            ('inverter_id', 'active_kw', 'reactive_kvar', 'basis', 'reference'), values))
    return sources


def _same_voltage(voltages, key, voltage):
    previous = voltages.setdefault(key, voltage)
    if previous != voltage:
        raise ValueError(f'AC voltage conflict at {key[0]} {key[1]!r}: {previous:g} V vs {voltage:g} V')


def _ac_graph(cables, transformers, sources):
    """Build one outgoing edge per node and index voltage at electrical junctions."""
    edges, degree, voltages = {}, dict.fromkeys(sorted(sources), 0), {}
    for key, tx in transformers.items():
        low, high = ('tx_lv', key, None), ('tx_mv', key, None)
        edges[low] = (high, 'transformer', key)
        degree[low], degree[high] = 0, 1
        voltages[low], voltages[high] = tx.lv_voltage_v, tx.mv_voltage_v
    for cable in cables:
        if cable.kind not in AC_KINDS:
            continue
        a, b = cable.source.key(), cable.target.key()
        if a in edges:
            raise ValueError(f'Multiple outgoing AC paths at {a[0]} {a[1]!r}; use parallel for identical conductors')
        edges[a] = (b, cable.kind, cable.id.casefold())
        degree.setdefault(a, 0)
        degree[b] = degree.get(b, 0) + 1
        _same_voltage(voltages, a, cable.voltage_v)
        _same_voltage(voltages, b, cable.voltage_v)
    grids = [key for key in degree if key[0] == 'grid']
    if len(grids) > 1:
        raise ValueError('The routed AC network supports one grid connection point')
    queue = deque(key for key, count in degree.items() if count == 0)
    order = []
    while queue:
        node = queue.popleft()
        order.append(node)
        if node in edges:
            target = edges[node][0]
            degree[target] -= 1
            if degree[target] == 0:
                queue.append(target)
    if len(order) != len(degree):
        raise ValueError('The routed AC network contains a cycle')
    grid = grids[0] if grids else None
    reaches_grid = {grid} if grid else set()
    for node in reversed(order):
        if node in edges and edges[node][0] in reaches_grid:
            reaches_grid.add(node)
    return edges, order, reaches_grid, grid, voltages


def _send_power(record, pin, qin, loss_w):
    record.update(active_kw_in=pin, reactive_kvar=qin, loss_w=loss_w, active_kw_out=None)
    if loss_w is None:
        return None, qin
    remaining = pin - loss_w / 1000
    if remaining < 0:
        record['flow_issue'] = 'reverse_active_power_required'
        return None, qin
    record['active_kw_out'] = remaining
    return remaining, qin


def _transformer_flow(tx, record, pin, qin):
    if pin is None or qin is None:
        record['flow_issue'] = 'upstream_power_unknown'
        return _send_power(record, pin, qin, None)
    kva = math.hypot(pin, qin)
    factor = kva / tx.rating_kva
    record.update(apparent_kva_in=kva, load_fraction=factor, overloaded=factor > 1,
                  lv_current_a=kva * 1000 / (math.sqrt(3) * tx.lv_voltage_v),
                  mv_current_a=None, load_loss_w=None)
    if tx.no_load_loss_w is None:
        record['flow_issue'] = 'transformer_loss_data_missing'
        return _send_power(record, pin, qin, None)
    load_loss = tx.rated_load_loss_w * factor**2
    record['load_loss_w'] = load_loss
    pout, qout = _send_power(record, pin, qin, tx.no_load_loss_w + load_loss)
    if pout is not None:
        record['mv_current_a'] = math.hypot(pout, qout) * 1000 / (math.sqrt(3) * tx.mv_voltage_v)
    return pout, qout


def _cable_flow(record, voltage, pin, qin):
    if pin is None or qin is None:
        record['flow_issue'] = record['flow_issue'] or 'upstream_power_unknown'
        return _send_power(record, pin, qin, None)
    current = 1000 * math.hypot(pin, qin) / (math.sqrt(3) * voltage)
    record.update(current_a=current, current_per_conductor_a=current / record['parallel'], voltage_v=voltage)
    resistance = record['resistance_ohm']
    if resistance is None:
        record['flow_issue'] = record['flow_issue'] or 'cable_length_unknown'
        return _send_power(record, pin, qin, None)
    return _send_power(record, pin, qin, 3 * current**2 * resistance)


def _aggregate(values, index):
    if not values or any(flow[index] is None for flow in values):
        return None
    return math.fsum(flow[index] for flow in values)


def resolve_ac(request, sources, transformers, ledger):
    edges, order, reaches_grid, grid, voltages = _ac_graph(request.cables, transformers, sources)
    inflows = defaultdict(list)
    for node, source in sources.items():
        inflows[node].append((source['active_kw'], source['reactive_kvar']))
    tx_ledger, injection, unfed = [], None, []
    for node in order:
        inputs = inflows.pop(node, [])
        pin, qin = _aggregate(inputs, 0), _aggregate(inputs, 1)
        if node == grid:
            grid_id = next(cable.target.id for cable in request.cables if cable.target.key() == node)
            injection = {'id': grid_id, 'voltage_v': voltages[node],
                         'active_kw': pin, 'reactive_kvar': qin}
        if node not in edges:
            continue
        if not inputs:
            unfed.append({'kind': node[0], 'id': node[1]})
        target, kind, key = edges[node]
        if kind == 'transformer':
            tx = transformers[key]
            record = tx.model_dump(exclude_none=True)
            record.update(reference=tx.reference or request.reference, kind=kind, projection='report_only',
                          reaches_grid=node in reaches_grid, load_loss_w=None, flow_issue=None)
            flow = _transformer_flow(tx, record, pin, qin)
            tx_ledger.append(record)
        else:
            record = ledger[key]
            record['reaches_grid'] = node in reaches_grid
            flow = _cable_flow(record, voltages[node], pin, qin)
        inflows[target].append(flow)
    missing_origins = sorted(sources[key]['inverter_id'] for key in sources.keys() - reaches_grid)
    ends = [{'kind': node[0], 'id': node[1]} for node in order
            if node != grid and node not in edges and node not in sources]
    unresolved = [entry['id'] for entry in ledger.values() if entry['kind'] in AC_KINDS and
                  (entry['loss_w'] is None or entry.get('flow_issue'))]
    unresolved.extend(tx['id'] for tx in tx_ledger if tx['loss_w'] is None or tx.get('flow_issue'))
    overloads = [entry['id'] for entry in tx_ledger if entry.get('overloaded')]
    complete = bool(sources and grid and not (missing_origins or ends or unfed or unresolved or overloads))
    if injection is not None:
        injection['complete'] = complete
    return tx_ledger, injection, {
        'complete': complete, 'grid_present': grid is not None, 'missing_inverter_paths': missing_origins,
        'unfed_terminals': unfed, 'open_terminals': ends, 'unresolved_loss_or_flow_ids': unresolved,
        'transformer_overloads': overloads,
    }
