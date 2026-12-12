"""Deterministic physical wiring search with a separate PVsyst projection."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from itertools import chain
import math
from typing import Iterator

from pydantic import ValidationError

from pvsyst_auto.components.store import electrical_inventory
from pvsyst_auto.engineering.network_inputs import NetworkRequest
from pvsyst_auto.engineering.wiring_search import _equipment, _field, _num, _resolve_loose_component
from pvsyst_auto.pvobject import objects


_FIXED = 'fixed_unshaded_grid'
_GROUND = ('ground_sheds', 'ground_tracker')
_MAX_PORTS = 131_072
_MAX_WORK = 2_000_000


class _InputError(ValueError):
    def __init__(self, path, message):
        super().__init__(message)
        self.path = path


class _SearchLimit(Exception):
    pass


@dataclass(slots=True)
class _Budget:
    limit: int
    used: int = 0

    def charge(self, count=1):
        if self.used + count > self.limit:
            raise _SearchLimit
        self.used += count


@dataclass(slots=True, eq=False)
class _Zone:
    index: int
    id: str
    orientation: int
    installed: int | None
    slots: int | None
    string_count: int | None
    lengths: tuple[int, ...]
    inverter_ids: frozenset[str] | None
    modules: int = 0
    strings: int = 0

    @property
    def capacity(self):
        return self.installed if self.installed is not None else self.slots

    def complete(self):
        return ((self.installed is None or self.modules == self.installed)
                and (self.string_count is None or self.strings == self.string_count))


@dataclass(slots=True, eq=False)
class _Inverter:
    id: str
    meter: str | None
    required: bool
    inputs_max: int
    strings_max: int
    modules_max: int
    rating_limits: dict
    disabled_ports: tuple[int, ...]
    strings: int = 0
    modules: int = 0
    inputs: int = 0
    active: dict = field(default_factory=dict)


@dataclass(slots=True, eq=False)
class _Port:
    number: int
    inverter: _Inverter
    inputs_max: int
    strings_max: int
    modules_max: int
    zone_ids: frozenset[str] | None
    rating_limits: dict
    inputs: int = 0
    strings: int = 0
    series: int = 0
    orientation: int = 0


@dataclass(slots=True, eq=False)
class _Endpoint:
    port: _Port
    combiner: str | None
    strings_max: int
    series_max: int
    rating_limits: dict = field(default_factory=dict)
    strings: int = 0

    def allows(self, zone):
        return ((zone.inverter_ids is None or self.port.inverter.id in zone.inverter_ids)
                and (self.port.zone_ids is None or zone.id in self.port.zone_ids))

    def capacity(self, zone, series):
        port = self.port
        if series > self.series_max or (port.strings and (port.orientation != zone.orientation or port.series != series)):
            return 0
        inv = port.inverter
        connectors = min(port.inputs_max - port.inputs, inv.inputs_max - inv.inputs)
        if self.combiner is None:
            input_capacity = connectors
        elif self.strings or connectors > 0:
            input_capacity = self.strings_max - self.strings
        else:
            input_capacity = 0
        return min(input_capacity, port.strings_max - port.strings, inv.strings_max - inv.strings,
                   port.modules_max // series - port.strings, (inv.modules_max - inv.modules) // series)


@dataclass(slots=True, frozen=True)
class _Job:
    zone: _Zone
    string_id: str | None = None
    series: int | None = None
    endpoint: _Endpoint | None = None


@dataclass(slots=True, frozen=True)
class _Move:
    job: _Job
    endpoint: _Endpoint
    length: int
    count: int
    next_endpoint: int = 0


@dataclass(slots=True)
class _State:
    active: dict = field(default_factory=dict)
    moves: list[_Move] = field(default_factory=list)
    modules: int = 0
    strings: int = 0
    required_idle: int = 0

    def apply(self, move, direction):
        ep, zone, length = move.endpoint, move.job.zone, move.length
        port = ep.port
        inv = port.inverter
        strings = direction * move.count
        modules = strings * length
        inputs = strings if ep.combiner is None else 0
        if ep.combiner is not None:
            if direction > 0 and ep.strings == 0:
                inputs = 1
            elif direction < 0 and ep.strings == -strings:
                inputs = -1
        if direction > 0:
            if inv.strings == 0:
                self.active[inv.id] = inv
                self.required_idle -= int(inv.required)
            if port.strings == 0:
                inv.active[port.number] = port
                port.series, port.orientation = length, zone.orientation
            self.moves.append(move)
        else:
            self.moves.pop()
        self.modules += modules
        self.strings += strings
        zone.modules += modules
        zone.strings += strings
        ep.strings += strings
        port.strings += strings
        port.inputs += inputs
        inv.modules += modules
        inv.strings += strings
        inv.inputs += inputs
        if direction < 0:
            if port.strings == 0:
                del inv.active[port.number]
            if inv.strings == 0:
                del self.active[inv.id]
                self.required_idle += int(inv.required)


def _unique(items, path):
    result, folded = {}, set()
    for item in items:
        key = item.id.casefold()
        if key in folded:
            raise _InputError(path, f'Duplicate ID {item.id!r}')
        folded.add(key)
        result[item.id] = item
    return result


def _max_units(limit, unit, cap=10_000_000):
    return cap if limit is None else min(cap, math.floor(limit / unit))


def _limit(overrides, field, ceiling=None):
    value = getattr(overrides, field, None)
    if value is None:
        return ceiling
    return value if ceiling is None else min(value, ceiling)


def _string_ceiling(e, op=None, sc=None):
    return min(_max_units(op, e['hot_imp']), _max_units(sc, e['hot_isc']))


def _ond_port_caps(store, ond_name):
    # _equipment rejects known asymmetric OND fields. Respect symmetric positive
    # declarations as additional ceilings even when the request states higher ratings.
    _, _, ond_text = _resolve_loose_component(store.components, 'OND', ond_name)
    operating = {'IMaxMain', 'IMaxSec', 'IMaxDCMain', 'IMaxDCSec', 'IDCMaxMain', 'IDCMaxSec'}
    input_counts = {'NbInputsMain', 'NbInputsSec'}
    ratings, inputs = {}, {}
    for block in objects(ond_text):
        if block.path not in ('', 'Converter'):
            continue
        for name in sorted(operating | input_counts):
            for _, raw in block.fields.get(name, ()):
                try:
                    value = float(raw)
                except ValueError:
                    value = math.nan
                if not math.isfinite(value) or value < 0 or (name in input_counts and not value.is_integer()):
                    raise _InputError('inverter', f'Invalid OND MPPT equipment declaration for {name}')
                if value > 0:
                    table = ratings if name in operating else inputs
                    table[name] = min(table.get(name, value), value)
    return dict(max_operating_current_a=min(ratings.values(), default=None),
                max_inputs=int(min(inputs.values())) if inputs else None, declarations={**ratings, **inputs},
                inverter_idcmax_a=_field(electrical_inventory('OND', ond_text), 'IDCMax'))


def _physical_inputs(request, e, series_upper, assumptions):
    inv_specs = _unique(request.inverters, 'network.inverters')
    combiner_specs = _unique(request.combiners, 'network.combiners')
    zone_specs = _unique(request.zones, 'network.zones')
    if len(inv_specs) * e['ports'] > _MAX_PORTS:
        raise _InputError('network.inverters', f'Inventory exceeds {_MAX_PORTS:,} physical MPPT ports. Solve independent circuits separately')
    hardware_inputs = e['connectors']
    port_caps = e['ond_port_caps']
    port_op = min(e['i_mppt'], port_caps['max_operating_current_a'] or e['i_mppt'])
    if hardware_inputs and hardware_inputs % e['ports'] == 0:
        default_port_inputs = hardware_inputs // e['ports']
    else:
        default_port_inputs = 1
        assumptions.append('One connector per MPPT unless a port connector count is declared. OND does not give an evenly divisible total NbInputs')
    default_port_inputs = min(default_port_inputs, port_caps['max_inputs'] or default_port_inputs)
    inverters, ports, endpoints, direct, boxes, meters = {}, {}, [], {}, {}, {}
    for identifier, spec in sorted(inv_specs.items()):
        if spec.ac_meter_id:
            prior = meters.setdefault(spec.ac_meter_id.casefold(), spec.ac_meter_id)
            if prior != spec.ac_meter_id:
                raise _InputError('network.inverters', f'Use one spelling for AC meter ID {spec.ac_meter_id!r}')
        overrides = {p.mppt: p for p in spec.ports}
        if len(overrides) != len(spec.ports) or any(n > e['ports'] for n in overrides):
            raise _InputError('network.inverters', f'{identifier!r} has duplicate port indices or a port beyond OND NbMPPT')
        inv_op = _limit(spec, 'max_operating_current_a', e['idc'])
        disabled = tuple(sorted(p.mppt for p in spec.ports if not p.enabled))
        inverter = inverters[identifier] = _Inverter(identifier, spec.ac_meter_id, spec.required,
            _limit(spec, 'max_inputs', hardware_inputs) or sum(
                _limit(overrides.get(n), 'max_inputs') or default_port_inputs for n in range(1, e['ports'] + 1)),
            _string_ceiling(e, inv_op, spec.max_short_circuit_current_a), _max_units(spec.max_dc_kw, e['module_kw']),
            dict(max_operating_current_a=inv_op, max_short_circuit_current_a=spec.max_short_circuit_current_a,
                 max_dc_kw=spec.max_dc_kw), disabled)
        for number in range(1, e['ports'] + 1):
            override = overrides.get(number)
            if override is not None and override.zone_ids is not None and set(override.zone_ids) - zone_specs.keys():
                raise _InputError('network.inverters', f'{identifier!r} MPPT {number} references an unknown zone')
            if override is not None and not override.enabled:
                continue
            op = _limit(override, 'max_operating_current_a', port_op)
            sc = _limit(override, 'max_short_circuit_current_a', e['isc_mppt'])
            kw_limit = _limit(override, 'max_dc_kw')
            input_limit = _limit(override, 'max_inputs') or default_port_inputs
            port = ports[identifier, number] = _Port(number, inverter,
                min(input_limit, hardware_inputs or input_limit, port_caps['max_inputs'] or input_limit),
                _string_ceiling(e, op, sc), _max_units(kw_limit, e['module_kw']),
                frozenset(override.zone_ids) if override and override.zone_ids else None,
                dict(max_operating_current_a=op, max_short_circuit_current_a=sc, max_dc_kw=kw_limit))
            endpoints.append(direct.setdefault((identifier, number), _Endpoint(port, None, port.inputs_max, series_upper)))
    for identifier, spec in sorted(combiner_specs.items()):
        port = ports.get((spec.inverter_id, spec.mppt))
        if port is None:
            raise _InputError('network.combiners', f'Combiner {identifier!r} output references an unknown or disabled MPPT')
        endpoint = _Endpoint(port, identifier,
            min(spec.max_inputs, _string_ceiling(e, spec.max_operating_current_a, spec.max_short_circuit_current_a)),
            min(series_upper, _max_units(spec.max_voltage_v, e['cold_voc'])),
            spec.model_dump(include={'max_inputs', 'max_voltage_v', 'max_operating_current_a', 'max_short_circuit_current_a'}))
        endpoints.append(endpoint)
        boxes[identifier] = endpoint
    return inv_specs, inverters, zone_specs, endpoints, direct, boxes


def _compile(request, e, assumed):
    lower = max(1, math.ceil(e['v_min'] / e['hot_vmp']))
    upper = min(200, _max_units(e['v_max'], e['cold_vmp']), _max_units(e['v_abs'], e['cold_voc']))
    if lower > upper:
        raise _InputError('network', 'PAN and OND have no permitted series length in the design temperature envelope')
    inv_specs, inverters, zone_specs, endpoints, direct, boxes = _physical_inputs(request, e, upper, assumed)
    zones, named, anonymous, seen_names = [], [], [], set()
    for index, (identifier, spec) in enumerate(sorted(zone_specs.items())):
        lengths = tuple(sorted(set(spec.allowed_string_lengths or range(lower, upper + 1)) & set(range(lower, upper + 1)), reverse=True))
        if not lengths:
            raise _InputError('network.zones', f'Zone {identifier!r} has no allowable series length in {lower}..{upper}')
        if spec.allowed_inverter_ids is not None and set(spec.allowed_inverter_ids) - inv_specs.keys():
            raise _InputError('network.zones', f'Zone {identifier!r} references an unknown inverter')
        zone = _Zone(index, identifier, spec.orientation_id, spec.module_count, spec.available_slots, spec.string_count,
                     lengths, frozenset(spec.allowed_inverter_ids) if spec.allowed_inverter_ids else None)
        zones.append(zone)
        anonymous.append(_Job(zone))
        min_named_modules = 0
        for item in sorted(spec.strings, key=lambda s: s.id):
            if item.id.casefold() in seen_names:
                raise _InputError('network.zones', f'Duplicate string ID {item.id!r}')
            seen_names.add(item.id.casefold())
            locked = item.inverter_id is not None or item.combiner_id is not None
            endpoint = boxes.get(item.combiner_id) if item.combiner_id is not None else direct.get((item.inverter_id, item.mppt))
            if locked and (endpoint is None or not endpoint.allows(zone)):
                raise _InputError('network.zones', f'String {item.id!r} is locked to an unknown, disabled or disallowed endpoint')
            length = item.modules_per_string
            if length is not None and length not in lengths:
                raise _InputError('network.zones', f'String {item.id!r} has an impermissible series length {length}')
            if endpoint is not None and endpoint.capacity(zone, length or lengths[-1]) < 1:
                raise _InputError('network.zones', f'String {item.id!r} cannot fit the rated limits of its locked endpoint')
            named.append(_Job(zone, item.id, length, endpoint))
            min_named_modules += length or lengths[-1]
        if min_named_modules > zone.capacity:
            raise _InputError('network.zones', f'Named strings exceed the module inventory of zone {identifier!r}')
    named.sort(key=lambda j: (j.endpoint is None, j.series is None, j.zone.index, j.string_id))
    anonymous.sort(key=lambda j: (j.zone.installed is None, len(j.zone.lengths), j.zone.index))
    endpoints_by_inverter = defaultdict(list)
    for index, endpoint in enumerate(endpoints):
        endpoints_by_inverter[endpoint.port.inverter.id].append((index, endpoint))
    eligible, cached = {}, {}
    capacity = _MAX_PORTS * 2
    for zone in zones:
        selection = zone.inverter_ids
        if selection is None:
            continue
        if selection in cached:
            eligible[zone.id] = cached[selection]
            continue
        count = sum(len(endpoints_by_inverter[identifier]) for identifier in selection)
        if count <= capacity:
            capacity -= count
            eligible[zone.id] = cached[selection] = [endpoint for _, endpoint in sorted(
                pair for identifier in selection for pair in endpoints_by_inverter[identifier])]
    return inverters, boxes, zones, named + anonymous, endpoints, eligible, [lower, upper]


def _possible(zone, length, number):
    """Check the zone's remaining exact inventories after a proposed group."""
    modules = zone.capacity - zone.modules - length * number
    if modules < 0:
        return False
    if zone.string_count is None:
        return zone.installed is None or modules == 0 or modules >= zone.lengths[-1]
    strings = zone.string_count - zone.strings - number
    return (strings >= 0 and strings * zone.lengths[-1] <= modules
            and (zone.installed is None or modules <= strings * zone.lengths[0]))


def _choices(job, start, state, endpoints, max_modules, mppts, budget):
    zone = job.zone
    if job.string_id is None and zone.complete() and zone.modules == zone.capacity:
        yield None
        return
    remaining = min(zone.capacity - zone.modules, max_modules - state.modules)
    count_limit = zone.string_count - zone.strings if zone.string_count is not None else 100_000
    if remaining >= zone.lengths[-1] and count_limit:
        indices = range(start, len(endpoints)) if job.endpoint is None else (-1,)
        for index in indices:
            budget.charge()
            endpoint = endpoints[index] if index >= 0 else job.endpoint
            if not endpoint.allows(zone):
                continue
            lengths = (job.series,) if job.series is not None else zone.lengths
            if endpoint.port.strings:
                present = endpoint.port.series
                lengths = (present,) if present in lengths else ()
            for length in lengths:
                budget.charge()
                limit = min(endpoint.capacity(zone, length), remaining // length, count_limit)
                if job.string_id is not None:
                    if limit > 0 and _possible(zone, length, 1):
                        yield _Move(job, endpoint, length, 1)
                    continue
                if index == len(endpoints) - 1 and zone.installed is not None:
                    count, remainder = divmod(zone.capacity - zone.modules, length)
                    numbers = (count,) if not remainder and 0 < count <= limit else ()
                else:
                    balanced = min(limit, math.ceil((remaining // length) / (mppts - endpoint.port.number + 1)))
                    # Try an even load first while still enumerating every positive count once.
                    numbers = chain(range(balanced, 0, -1), range(limit, balanced, -1))
                for number in numbers:
                    budget.charge()
                    if _possible(zone, length, number):
                        yield _Move(job, endpoint, length, number, index + 1)
    if job.string_id is None and zone.complete():
        yield None


def _walk(jobs, endpoints, eligible, state, min_modules, max_modules, mppts, budget):
    def choices_for(index, cursor):
        job = jobs[index]
        return _choices(job, cursor, state, eligible.get(job.zone.id, endpoints), max_modules, mppts, budget)

    # One stack frame per chosen group or zone boundary, without Python recursion.
    frames: list[tuple[int, Iterator, _Move | None]] = [(0, choices_for(0, 0), None)]
    while frames:
        index, choices, incoming = frames[-1]
        try:
            move = next(choices)
        except StopIteration:
            frames.pop()
            if incoming is not None:
                state.apply(incoming, -1)
            continue
        budget.charge()
        if move is not None:
            state.apply(move, 1)
        advance = move is None or move.job.string_id is not None
        next_index = index + int(advance)
        if next_index == len(jobs):
            if min_modules <= state.modules <= max_modules and not state.required_idle:
                yield state
            if move is not None:
                state.apply(move, -1)
        else:
            cursor = 0 if advance else move.next_endpoint
            frames.append((next_index, choices_for(next_index, cursor), move))


def _projection(state, e, scope, orientation_count, declared_mppt_envelope, budget, active_inputs):
    legacy_mppt_limit = e['ond_port_caps']['inverter_idcmax_a'] / e['ports']
    if scope in _GROUND:
        legacy_mppt_limit *= 1.001  # Existing ground explicit-plan comparison.
    rows, port_rows = [], {}
    layouts = defaultdict(list)
    for inv_id, inv in sorted(state.active.items()):
        budget.charge(len(inv.active) + 1)
        groups = defaultdict(list)
        for number, port in sorted(inv.active.items()):
            if port.orientation > orientation_count:
                return None, {}, f'{scope} cannot represent orientation_id={port.orientation} with {orientation_count} orientations'
            if not declared_mppt_envelope and port.strings * e['hot_imp'] > legacy_mppt_limit:
                return None, {}, (f'{scope} native preflight limits {inv_id!r} MPPT {number} to '
                                  f'{legacy_mppt_limit:g} A from OND IDCMax/NbMPPT')
            groups[port.orientation, port.series, port.strings].append(number)
        if len(inv.active) != active_inputs:
            return None, {}, (f'{inv_id!r} has {len(inv.active)} active MPPTs, but the simulation OND declares '
                              f'{active_inputs}. Supply an independently justified active_input_equivalent or revise the network')
        items = sorted(groups.items())
        signature = tuple((key, len(ports)) for key, ports in items)
        layouts[signature, inv_id if scope == _FIXED else None].append((inv_id, items))

    sharing_id = 0
    for (signature, inverter_id), units in layouts.items():
        unit_count = len(units)
        shared = len(signature) > 1
        # Pack identical ground units without losing their physical identity in the port ledger.
        batch_size = min(min(10_000, 100_000 // (ports * key[2])) for key, ports in signature)
        if batch_size == 0:
            return None, {}, 'An electrical group exceeds the native subarray string limit'
        for index, ((orientation, length, load), ports_per_unit) in enumerate(signature):
            for start in range(0, unit_count, batch_size):
                batch = units[start:start + batch_size]
                total_ports = ports_per_unit * len(batch)
                row = dict(label=f'Network subarray {len(rows) + 1}', orientation_id=orientation,
                           n_mod_serie=length, n_string_ch=total_ports * load, n_inv_mppt=total_ports,
                           n_inverter=len(batch), power_sharing_inverter_id=sharing_id + start // batch_size if shared else -1)
                if inverter_id is not None:
                    row['inverter_id'] = inverter_id
                rows.append(row)
                if len(rows) > 32:
                    return None, {}, 'Existing design workflow supports at most 32 explicit subarrays'
                for inv_id, items in batch:
                    for port_no in items[index][1]:
                        port_rows[inv_id, port_no] = len(rows)
        if shared:
            sharing_id += math.ceil(unit_count / batch_size)
    return rows, port_rows, None


@dataclass(slots=True)
class _Candidate:
    rank: tuple
    moves: tuple[_Move, ...]
    modules: int
    strings: int
    rows: list | None
    port_rows: dict
    native_issue: str | None


def _rank(state, e, target, budget):
    kw = state.modules * e['module_kw']
    ac = len(state.active) * e['ac_kw']
    margin = 1.0
    for inverter in state.active.values():
        budget.charge(len(inverter.active) + 1)
        for port in inverter.active.values():
            length = port.series
            margin = min(margin, 1 - length * e['cold_voc'] / e['v_abs'],
                         1 - length * e['cold_vmp'] / e['v_max'], 1 - e['v_min'] / (length * e['hot_vmp']))
    return (round(abs(kw - target), 9), len(state.active), round(abs(kw / ac - 1.1), 9), -round(margin, 12))


def _result(candidate, inverters, boxes, zones, e):
    by_zone, by_port, by_combiner, by_inv = defaultdict(list), defaultdict(list), defaultdict(list), defaultdict(list)
    locked_and_named, inferred = [], []
    for move in candidate.moves:
        job, endpoint = move.job, move.endpoint
        port = endpoint.port
        identifier = port.inverter.id
        route = dict(zone_id=job.zone.id, inverter_id=identifier, mppt=port.number,
                     modules_per_string=move.length, string_count=move.count)
        if endpoint.combiner is not None:
            route['combiner_id'] = endpoint.combiner
            by_combiner[endpoint.combiner].append(move)
        if job.string_id is not None:
            route.update(id=job.string_id, endpoint_locked=job.endpoint is not None, length_declared=job.series is not None)
            locked_and_named.append(route)
        else:
            inferred.append(route)
        by_zone[job.zone.id].append(move)
        by_port[identifier, port.number].append(move)
        by_inv[identifier].append(move)

    def totals(moves):
        return dict(string_count=sum(m.count for m in moves), module_count=sum(m.count * m.length for m in moves))

    zone_rows = []
    for zone in zones:
        allocated = totals(by_zone[zone.id])
        zone_rows.append(dict(id=zone.id, orientation_id=zone.orientation, declared_module_count=zone.installed,
                              available_slots=zone.slots,
                              unused_slots=None if zone.slots is None else zone.slots - allocated['module_count'], **allocated))
    port_groups = defaultdict(list)
    for (identifier, number), moves in sorted(by_port.items()):
        port = moves[0].endpoint.port
        length = moves[0].length
        string_count = sum(m.count for m in moves)
        combiner_ids = sorted({m.endpoint.combiner for m in moves if m.endpoint.combiner is not None})
        port_groups[identifier].append(dict(mppt=number, orientation_id=moves[0].job.zone.orientation,
            modules_per_string=length, string_count=string_count, module_count=length * string_count,
            connected_inputs=len(combiner_ids) + sum(m.count for m in moves if m.endpoint.combiner is None),
            combiner_ids=combiner_ids, native_subarray_id=candidate.port_rows.get((identifier, number)),
            cold_voc_v=length * e['cold_voc'], hot_vmp_v=length * e['hot_vmp'], cold_vmp_v=length * e['cold_vmp'],
            operating_current_a=string_count * e['hot_imp'], short_circuit_current_a=string_count * e['hot_isc'],
            max_inputs=port.inputs_max, **port.rating_limits))
    inv_rows, meter_groups = [], defaultdict(list)
    for identifier, inverter in inverters.items():
        ports = port_groups[identifier]
        used = {p['mppt'] for p in ports}
        allocated = totals(by_inv[identifier])
        row = dict(id=identifier, ac_meter_id=inverter.meter, active=bool(ports), required=inverter.required,
                   installed_ac_kw=e['ac_kw'] if ports else 0,
                   idle_mppts=[n for n in range(1, e['ports'] + 1) if n not in used], ports=ports,
                   disabled_mppts=list(inverter.disabled_ports),
                   connected_inputs=sum(p['connected_inputs'] for p in ports), max_inputs=inverter.inputs_max,
                   operating_current_a=allocated['string_count'] * e['hot_imp'],
                   short_circuit_current_a=allocated['string_count'] * e['hot_isc'], **inverter.rating_limits, **allocated)
        inv_rows.append(row)
        if inverter.meter is not None:
            meter_groups[inverter.meter].append(row)
    combiner_rows = [dict(id=identifier, inverter_id=ep.port.inverter.id, mppt=ep.port.number,
                          **ep.rating_limits, **totals(by_combiner[identifier])) for identifier, ep in boxes.items()]
    meters = [dict(id=identifier, inverter_ids=[r['id'] for r in rows],
                   installed_ac_kw=round(sum(r['installed_ac_kw'] for r in rows), 6)) for identifier, rows in sorted(meter_groups.items())]
    dc = candidate.modules * e['module_kw']
    ac = sum(row['installed_ac_kw'] for row in inv_rows)
    return dict(subarrays=candidate.rows, installed_dc_kw=round(dc, 3), installed_ac_kw=round(ac, 3),
                dc_ac_ratio=round(dc / ac, 6), module_count=candidate.modules, string_count=candidate.strings,
                inverter_count=sum(r['active'] for r in inv_rows), native_issue=candidate.native_issue,
                mapping=dict(zones=zone_rows, strings=locked_and_named, inferred_string_groups=inferred,
                             combiners=combiner_rows, inverters=inv_rows, ac_meters=meters))


def _target_window(zones, e, purpose, target, options):
    mandatory = sum(z.installed or 0 for z in zones)
    available = sum(z.capacity for z in zones)
    minimum, maximum = max(1, mandatory), available
    if target is None:
        return minimum, maximum, available * e['module_kw']
    target = _num(target, 'target_dc_kw', 0.000001, 1e10)
    tolerance = _num(options.get('capacity_tolerance_pct', 8), 'capacity_tolerance_pct', 0, 20) / 100
    if purpose == 'as_built':
        # Existing design workflow consumes DC nameplate rounded to millikilowatts.
        lower = math.ceil((target - 0.00050001) / e['module_kw'])
        upper = math.floor((target + 0.00050001) / e['module_kw'])
        return max(minimum, lower), min(maximum, upper), target
    lower = math.ceil(target * (1 - tolerance) / e['module_kw'] - 1e-9)
    upper = math.floor(target * (1 + tolerance) / e['module_kw'] + 1e-9)
    return max(minimum, lower), min(maximum, upper), target


def solve_network(store, *, pan_name, ond_name, network: dict, target_dc_kw=None, purpose='new_design', **options):
    """Return audited physical wiring and legal ExplicitSubarraySpec rows, with no writes or native calls."""
    answer = dict(status='blocked', issues=[], questions=[], recommended=None, alternatives=[], assumptions=[],
                  estimated=True, requires_review=True, native_runs=0)
    audit = answer['search'] = dict(complete=False, electrical_candidate_count=0, candidate_count=0, work=0,
        ranking=['absolute DC gap', 'active inverter count', 'distance from DC/AC 1.1', 'largest minimum voltage margin',
                 'deterministic traversal order'])
    try:
        if purpose not in ('as_built', 'new_design'):
            raise _InputError('purpose', 'Choose as_built or new_design')
        standard = options.get('voltage_standard', 'IEC')
        if standard not in ('IEC', 'UL'):
            raise _InputError('voltage_standard', 'Choose IEC or UL')
        scope = options.get('scope', _FIXED)
        if scope not in (_FIXED, *_GROUND):
            raise _InputError('scope', 'Network projection supports fixed_unshaded_grid, ground_sheds and ground_tracker')
        orientation_count = options.get('orientation_count', 1 if scope == _FIXED else 8)
        if type(orientation_count) is not int or not 1 <= orientation_count <= 8:
            raise _InputError('orientation_count', 'Orientation count is outside the supported native scope')
        declared_mppt_envelope = options.get('declared_mppt_envelope', False)
        if type(declared_mppt_envelope) is not bool or (declared_mppt_envelope and scope != _FIXED):
            raise _InputError('declared_mppt_envelope', 'A declared MPPT envelope is supported only by the fixed workflow')
        budget = _Budget(options.get('search_limit', 250_000))
        if type(budget.limit) is not int or not 1 <= budget.limit <= _MAX_WORK:
            raise _InputError('search_limit', f'Use an integer search limit in 1..{_MAX_WORK:,}')
        if not isinstance(network, dict):
            raise _InputError('network', 'Expected a network object')
        raw_zones = network.get('zones')
        if isinstance(raw_zones, list) and sum(len(z['strings']) for z in raw_zones
                if isinstance(z, dict) and isinstance(z.get('strings'), list)) > 100_000:
            raise _InputError('network.zones', 'A network supports at most 100,000 named strings')
        request = NetworkRequest.model_validate(network)
        if any(z.module_count is None and z.available_slots is None for z in request.zones):
            raise _InputError('network.zones', 'Provide module_count or available_slots explicitly or in the source group')
        if purpose == 'as_built' and target_dc_kw is None and any(z.module_count is None and z.string_count is None for z in request.zones):
            answer.update(status='needs_review', questions=['Confirm installed DC capacity, or declare module_count or string_count for each as-built zone. Available positions alone do not establish installed inventory.'])
            return answer
        e = answer['equipment'] = _equipment(store, pan_name, ond_name, standard, request.model_dump(
            include={'mppt_max_operating_current_a', 'mppt_max_short_circuit_current_a', 'rating_reference'}), options, answer['assumptions'])
        answer['rating_reference'] = request.rating_reference
        e['ond_port_caps'] = _ond_port_caps(store, ond_name)
        connected = options.get('active_inputs', e['ports'])
        if type(connected) is not int or not 1 <= connected <= e['ports']:
            raise _InputError('network', 'The active-input equivalent must describe a subset of the physical inputs')
        inverters, boxes, zones, jobs, endpoints, eligible, series_range = _compile(request, e, answer['assumptions'])
        minimum, maximum, target = _target_window(zones, e, purpose, target_dc_kw, options)
        audit.update(series_range=series_range, module_range=[minimum, maximum], ranking_target_dc_kw=target,
                     work_limit=budget.limit, scope=scope, orientation_count=orientation_count,
                     declared_mppt_envelope=declared_mppt_envelope)
        if minimum > maximum:
            raise _InputError('target_dc_kw', 'Target tolerance conflicts with the declared zone inventories')
        ratio_min = _num(options.get('min_dc_ac_ratio', 0), 'min_dc_ac_ratio', 0, 100)
        ratio_max = _num(options.get('max_dc_ac_ratio', 100), 'max_dc_ac_ratio', ratio_min, 100)
        native, unsupported, physical = [], None, []
        state = _State(required_idle=sum(inv.required for inv in inverters.values()))
        termination = 'exhausted'
        try:
            for state in _walk(jobs, endpoints, eligible, state, minimum, maximum, e['ports'], budget):
                ratio = state.modules * e['module_kw'] / (len(state.active) * e['ac_kw'])
                if not ratio_min <= ratio <= ratio_max:
                    continue
                rank = _rank(state, e, target, budget)
                rows, port_rows, reason = _projection(state, e, scope, orientation_count, declared_mppt_envelope, budget, connected)
                audit['electrical_candidate_count'] += 1
                if rows is not None:
                    audit['candidate_count'] += 1
                if ((purpose == 'as_built') or (rows is None and unsupported is None)
                        or (rows is not None and (len(native) < 3 or rank < native[-1].rank))):
                    budget.charge(len(state.moves))
                    candidate = _Candidate(rank, tuple(state.moves), state.modules, state.strings, rows, port_rows, reason)
                    if rows is not None:
                        native.append(candidate)
                        native.sort(key=lambda c: c.rank)
                        del native[3:]
                    elif unsupported is None:
                        unsupported = candidate
                    if purpose == 'as_built':
                        physical.append(candidate)
                        if len(physical) == 2:
                            termination = 'ambiguity_proven'
                            break
        except _SearchLimit:
            termination = 'work_limit'
        audit.update(complete=termination == 'exhausted', work=budget.used, termination=termination)
        if len(physical) > 1:
            answer.update(status='needs_review', alternatives=[_result(c, inverters, boxes, zones, e) for c in physical],
                          questions=['Multiple physical wirings meet the supplied facts. Confirm string lengths, per-zone string counts or the labelled string-to-MPPT/combiner connections.'])
        elif termination == 'work_limit' and (purpose == 'as_built' or not native):
            answer.update(status='needs_review', alternatives=[_result(c, inverters, boxes, zones, e) for c in native],
                          questions=['Search limit reached. Supply more locked endpoints, exact string counts or narrower string lengths.'])
        elif native:
            answer.update(status='ready', recommended=_result(native[0], inverters, boxes, zones, e),
                          alternatives=[_result(c, inverters, boxes, zones, e) for c in native[1:]])
            if termination == 'work_limit':
                answer['warnings'] = ['Ranking covers feasible designs visited within the search limit.']
        else:
            issue = unsupported.native_issue if unsupported else 'No physical wiring meets the declared inventories, endpoints and electrical limits'
            answer['issues'].append(dict(field='network', message=issue))
        if unsupported is not None and not native:
            answer['unrepresentable'] = _result(unsupported, inverters, boxes, zones, e)
    except ValidationError as exc:
        for error in exc.errors(include_input=False, include_url=False, include_context=False):
            suffix = ''.join(f'[{part}]' if isinstance(part, int) else f'.{part}' for part in error['loc'])
            answer['issues'].append(dict(field=f'network{suffix}', message=error['msg']))
    except _InputError as exc:
        answer['issues'].append(dict(field=exc.path, message=str(exc)))
    except (ValueError, KeyError, OSError) as exc:
        answer['issues'].append(dict(field='network', message=str(exc)))
    return answer
