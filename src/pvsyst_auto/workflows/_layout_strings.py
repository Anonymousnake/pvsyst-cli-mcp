"""Select physical strings and admit them to compatible inverter inputs."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
import math

from pvsyst_auto.project.synthesize import DEFAULT_OND_NAME
from pvsyst_auto.workflows.house_auto import _is_readable_pan, _validate_pan_ond_envelope

from ._layout_geometry import Cell, _identity
from pvsyst_auto.contracts.layout import InverterLocation, PhysicalInverter, PhysicalLayout, PhysicalLockedString, PhysicalPort


@dataclass(frozen=True)
class String:
    id: str
    cells: tuple[Cell, ...]
    lock: PhysicalLockedString | None = None

    @property
    def plane(self):
        return self.cells[0].plane

    @property
    def buildings(self):
        return {cell.building for cell in self.cells}


@dataclass(frozen=True)
class Device:
    model: PhysicalInverter
    ond: str
    ports: tuple[PhysicalPort, ...]
    locations: tuple[InverterLocation, ...]
    capacity: int
    ac_kw: float
    ac_basis: str
    declared_mppts: int | None
    auto: bool = False


def _unique(records, label):
    keys = [r.id.casefold() for r in records]
    if len(set(keys)) != len(keys):
        raise ValueError(f"Duplicate {label} IDs (ignoring case)")


def string_budget(options, string_kw):
    capacity = min(options.max_strings or 1024, 1024)
    if options.max_dc_kw is not None and options.max_dc_kw + 1e-9 < capacity * string_kw:
        capacity = math.floor((options.max_dc_kw + 1e-9) / string_kw)
    if (options.target_strings or len(options.locked_strings)) > capacity:
        raise ValueError("Requested or locked string count exceeds site capacity")
    return min(capacity, options.target_strings or capacity)


def devices_for(store, spec, options, pan, string_kw, needed, pending):
    explicit = options.inverters
    _unique(explicit, "inverter")
    result, model_info = {}, {}
    default_ond = spec.get("ond_name") or DEFAULT_OND_NAME
    declared_buildings = {r.building_id for r in options.roofs}
    for inv in sorted(explicit or [PhysicalInverter(id="INV-001", ports=[PhysicalPort(id="MPPT-01", max_strings=1)])], key=lambda d: d.id):
        ond = inv.ond_name or default_ond
        if ond not in model_info:
            model_info[ond] = _validate_pan_ond_envelope(
                store, store.components, pan_name=pan, ond_name=ond, n_mod_serie=options.modules_per_string
            )
        limits, _, max_parallel = model_info[ond]
        limits = limits or {}
        mppts = limits["nb_mppt"] if limits.get("nb_mppt_declared") else None
        connectors = limits["nb_inputs"] if limits.get("nb_inputs_declared") else None
        if not (mppts and connectors and _is_readable_pan(store.components, pan)):
            pending.append({"code": "equipment_limits_incomplete", "ond_name": ond,
                            "pan_name": pan, "declared_mppts": mppts, "declared_inputs": connectors})
        if not explicit:
            port_count = min(mppts or 1, 64, needed)
            ports = tuple(PhysicalPort(id=f"MPPT-{i:02d}", max_strings=max_parallel or 1) for i in range(1, port_count + 1))
            inv = inv.model_copy(update={"ports": list(ports)})
        _unique(inv.ports, f"port on {inv.id}")
        _unique(inv.candidates, f"candidate on {inv.id}")
        if mppts is not None and len(inv.ports) > mppts:
            raise ValueError(f"Inverter {inv.id} declares more ports than its OND MPPT count ({mppts})")
        for port in inv.ports:
            if port.exact_strings is not None and port.exact_strings > port.max_strings:
                raise ValueError(f"Port {inv.id}/{port.id} exact_strings exceeds max_strings")
            if max_parallel is not None and (port.exact_strings or 0) > max_parallel:
                raise ValueError(f"Port {inv.id}/{port.id} exact_strings exceeds PAN/OND parallel limit ({max_parallel})")
            if port.building_ids is not None and set(port.building_ids) - declared_buildings:
                raise ValueError(f"Port {inv.id}/{port.id} refers to an undeclared building")
        ports = tuple(sorted(inv.ports, key=lambda p: p.id))
        caps = [min(p.max_strings, max_parallel or p.max_strings) for p in ports]
        ports = tuple(p.model_copy(update={"max_strings": cap}) for p, cap in zip(ports, caps))
        capacity = min(sum(caps), inv.max_strings or sum(caps), connectors or sum(caps))
        if inv.max_dc_kw is not None and inv.max_dc_kw + 1e-9 < capacity * string_kw:
            capacity = math.floor((inv.max_dc_kw + 1e-9) / string_kw)
        if sum(p.exact_strings or 0 for p in ports) > capacity:
            raise ValueError(f"Inverter {inv.id} locked port counts exceed its total capacity")
        compatible = tuple(p for p in sorted(inv.candidates, key=lambda p: p.id)
                           if inv.body_size_m is None or p.available_size_m is None
                           or all(size <= available for size, available in zip(inv.body_size_m, p.available_size_m)))
        if inv.locked_location_id is not None:
            compatible = tuple(p for p in compatible if p.id == inv.locked_location_id)
        if (inv.candidates or inv.locked_location_id) and not compatible:
            raise ValueError(f"Inverter {inv.id} has no fitting candidate for its position constraint")
        ond_ac_kw = limits.get("pnom_ac_kw")
        if inv.nominal_ac_kw is not None and ond_ac_kw is not None and abs(inv.nominal_ac_kw - ond_ac_kw) > 0.01:
            raise ValueError(f"Inverter {inv.id} nominal_ac_kw conflicts with OND PNomConv ({ond_ac_kw})")
        ac_kw = ond_ac_kw or inv.nominal_ac_kw or 7.5
        ac_basis = "ond" if ond_ac_kw is not None else "caller" if inv.nominal_ac_kw is not None else "native_default"
        if ac_basis == "native_default" and options.max_ac_kw is not None:
            raise ValueError(f"Inverter {inv.id} needs an AC rating to enforce max_ac_kw")
        result[inv.id] = Device(inv, ond, ports, compatible, capacity, ac_kw, ac_basis, mppts, not explicit)
        if not explicit:
            count = min(64, math.ceil(needed / capacity)) if capacity else 0
            for i in range(2, count + 1):
                ident = f"INV-{i:03d}"
                result[ident] = Device(inv.model_copy(update={"id": ident}), ond, ports, (), capacity, ac_kw, ac_basis, mppts, True)
    return result


def polyline(points):
    return math.fsum(math.dist(a, b) for a, b in zip(points, points[1:]))


def _series_hops(string):
    via = string.lock.series_links if string.lock else {}
    return [polyline([a.center, *via.get(i, []), b.center])
            for i, (a, b) in enumerate(zip(string.cells, string.cells[1:]), start=1)]


def _scope(cell, options):
    return (cell.plane, "" if options.allow_cross_building else cell.building,
            "" if options.allow_cross_table else cell.block.table.name)


def _cell_order(cell):
    return (cell.building, cell.block.roof.roof_mesh, cell.block.table.origin_enu[1],
            cell.block.table.origin_enu[0], cell.row, cell.col if cell.row % 2 else -cell.col, cell.id)


def _shade_difference(left, right):
    if left.shade is None or right.shade is None:
        return 0.0
    return sum(a != b for a, b in zip(left.shade, right.shade)) / len(left.shade)


def _draft(pool, options, *, shade_first):
    """Generate local strings with a bounded neighborhood around the current packing position."""
    length = options.modules_per_string
    pool = sorted(pool, key=_cell_order)
    if shade_first:
        pool.sort(key=lambda c: (c.building, c.block.roof.roof_mesh, round((c.shade_fraction or 0) * 10)))
    result = []
    while len(pool) >= length:
        group = [pool.pop(0)]
        while len(group) < length:
            left = group[-1]
            nearby = pool[:max(32, 2 * length)]
            best = None
            for i, right in enumerate(nearby):
                distance = math.dist(left.center, right.center)
                if options.max_series_link_m is not None and distance > options.max_series_link_m + 1e-9:
                    continue
                change = _shade_difference(group[0], right)
                cost = (left.building != right.building, left.block.roof.roof_mesh != right.block.roof.roof_mesh,
                        distance + 3.0 * change, distance, i)
                if best is None or cost < best:
                    best = cost
            if best is None:
                break
            group.append(pool.pop(best[-1]))
        if len(group) == length:
            ids = [c.id for c in group]
            result.append(String(_identity("S-", *sorted(ids)), tuple(group)))
        else:
            # Try the remainder from a new seed without permanently consuming its neighbors.
            pool = sorted([*group[1:], *pool], key=_cell_order)
    return result


def locked_strings_for(cells, options: PhysicalLayout):
    _unique(options.locked_strings, "locked string")
    locked, reserved = [], set()
    for lock in sorted(options.locked_strings, key=lambda s: s.id):
        if len(lock.module_ids) != options.modules_per_string:
            raise ValueError(f"Locked string {lock.id} length differs from modules_per_string")
        if len(set(lock.module_ids)) != len(lock.module_ids) or reserved.intersection(lock.module_ids):
            raise ValueError(f"Locked string {lock.id} repeats a module already bound to a locked string")
        missing = set(lock.module_ids) - cells.keys()
        if missing:
            raise ValueError(f"Locked string {lock.id} refers to unavailable module IDs {sorted(missing)}")
        if lock.port_id and not lock.inverter_id:
            raise ValueError(f"Locked string {lock.id} port_id requires inverter_id")
        if any(not 1 <= i < len(lock.module_ids) for i in lock.series_links):
            raise ValueError(f"Locked string {lock.id} has an out-of-range series waypoint index")
        members = tuple(cells[k] for k in lock.module_ids)
        if len({_scope(cell, options) for cell in members}) != 1:
            raise ValueError(f"Locked string {lock.id} mixes incompatible orientations, buildings or tables")
        string = String(lock.id, members, lock)
        if options.max_series_link_m is not None and any(hop > options.max_series_link_m + 1e-9 for hop in _series_hops(string)):
            raise ValueError(f"Locked string {lock.id} violates max_series_link_m")
        reserved.update(lock.module_ids)
        locked.append(string)
    return locked, reserved


def string_candidates(cells, options: PhysicalLayout, locked, reserved):
    scopes = defaultdict(list)
    for cell in cells.values():
        if cell.id not in reserved:
            scopes[_scope(cell, options)].append(cell)
    for shade_first in (False, True):
        draft = [string for key in sorted(scopes) for string in _draft(scopes[key], options, shade_first=shade_first)]
        if {s.id.casefold() for s in draft}.intersection(s.id.casefold() for s in locked):
            raise ValueError("A locked string ID collides with a generated string ID")
        yield [*locked, *draft]


def terminals(string, port, location):
    ends = {}
    for polarity, cell in (("negative", string.cells[0]), ("positive", string.cells[-1])):
        offset = getattr(port, polarity + "_offset_enu_m")
        waypoints = getattr(string.lock, polarity + "_via_enu_m") if string.lock else None
        if location is None:
            ends[polarity] = (None, waypoints, None)
            continue
        point = [round(a + b, 6) for a, b in zip(location.position_enu_m, offset or (0, 0, 0))]
        ends[polarity] = (point, waypoints, polyline([cell.center, *(waypoints or []), point]))
    return ends


def _eligible(string, device, port, options):
    lock = string.lock
    if lock and ((lock.inverter_id and lock.inverter_id != device.model.id) or (lock.port_id and lock.port_id != port.id)):
        return None
    if port.building_ids is not None and string.buildings - set(port.building_ids):
        return None
    if port.exact_strings == 0 or device.capacity == 0:
        return None
    distances = {}
    for location in device.locations or (None,):
        runs = terminals(string, port, location)
        lengths = [length for _, _, length in runs.values()]
        limit = options.max_home_run_estimate_m
        if limit is not None and any(length is None or length > limit + 1e-9 for length in lengths):
            continue
        distances[location.id if location else None] = sum(length for length in lengths if length is not None)
    return distances or None


def _fits_beside(candidate, size, other, other_size):
    if candidate is None or other is None:
        return True
    offsets = [abs(a - b) for a, b in zip(candidate.position_enu_m, other.position_enu_m)]
    if max(offsets) <= 1e-9:
        return False
    if size is None or other_size is None:
        return True
    return any(delta >= (a + b) / 2 - 1e-9 for delta, a, b in zip(offsets, size, other_size))


def _pick_locations(by_port, remaining_locs, devices, eligibility):
    candidate_costs = {}
    for inv, _ in by_port:
        if inv in candidate_costs:
            continue
        points = {loc.id: loc for loc in devices[inv].locations}
        members = [(key, s) for key, seq in by_port.items() if key[0] == inv for s in seq]
        candidate_costs[inv] = sorted((sum(eligibility[s.id][key][loc] for key, s in members), loc or "", points.get(loc))
                                      for loc in remaining_locs[inv])
    order = sorted(candidate_costs, key=lambda inv: (len(candidate_costs[inv]), inv))
    chosen = {}
    remaining_trials = 4096

    def place(i, score):
        nonlocal remaining_trials
        if i == len(order):
            return score
        inv = order[i]
        size = devices[inv].model.body_size_m
        for cost, _, candidate in candidate_costs[inv]:
            remaining_trials -= 1
            if remaining_trials < 0:
                break
            if all(_fits_beside(candidate, size, other, devices[key].model.body_size_m) for key, other in chosen.items()):
                chosen[inv] = candidate
                result = place(i + 1, score + cost)
                if result is not None:
                    return result
                del chosen[inv]
        return None

    score = place(0, 0.0)
    return (score, chosen) if score is not None else None


def assign_ports(strings, devices, options, budget):
    """Greedy constrained packing with deterministic alternative orderings for exact targets."""
    ports = {(d.model.id, p.id): p for d in devices.values() for p in d.ports}
    eligibility = {s.id: {key: ds for key, port in ports.items()
                          if (ds := _eligible(s, devices[key[0]], port, options)) is not None} for s in strings}
    for string in strings:
        if string.lock and not eligibility[string.id]:
            raise ValueError(f"Locked string {string.id} conflicts with ports, building restrictions or home-run limits")
    if sum(p.exact_strings or 0 for p in ports.values()) > budget:
        raise ValueError("Locked port counts exceed site or target string capacity")
    strategies = (
        lambda s: (len(eligibility[s.id]),),
        lambda s: (len(eligibility[s.id]), s.plane),
        lambda s: (len(eligibility[s.id]), tuple(-v for v in s.plane)),
    )
    best = None
    for priority in strategies:
        order = sorted(strings, key=lambda s: (s.lock is None, *priority(s)))
        by_port, by_device = defaultdict(list), Counter()
        remaining_locs = {key: {loc.id for loc in d.locations} or {None} for key, d in devices.items()}
        assigned = 0
        active_ac_kw = 0.0
        for string in order:
            if assigned == budget:
                break
            possible = []
            for key, lengths in eligibility[string.id].items():
                inv, _ = key
                port, members = ports[key], by_port.get(key) or []
                cap = port.exact_strings if port.exact_strings is not None else port.max_strings
                if (len(members) >= cap or by_device[inv] >= devices[inv].capacity
                        or (members and members[0].plane != string.plane)):
                    continue
                if (not by_device[inv] and options.max_ac_kw is not None
                        and active_ac_kw + devices[inv].ac_kw > options.max_ac_kw + 1e-9):
                    continue
                if not members and len(by_port) >= 64:
                    continue
                locs = remaining_locs[inv].intersection(lengths)
                if not locs:
                    continue
                unmet = sum(max(0, (p.exact_strings or 0) - len(by_port.get(k) or [])) for k, p in ports.items())
                if port.exact_strings is None and string.lock is None and budget - assigned <= unmet:
                    continue
                # Keep neighboring strings of comparable shade together at an active MPPT.
                proximity = 0.0
                if members:
                    proximity = min(math.dist(s.cells[0].center, string.cells[0].center)
                                    + 3.0 * _shade_difference(s.cells[0], string.cells[0]) for s in members)
                rank = (port.exact_strings is None, not bool(by_device[inv]), not bool(members),
                        min(lengths[loc] for loc in locs) + proximity, key)
                possible.append((rank, key, locs))
            if possible:
                _, key, locs = min(possible)
                by_port[key].append(string)
                if not by_device[key[0]]:
                    active_ac_kw += devices[key[0]].ac_kw
                by_device[key[0]] += 1
                remaining_locs[key[0]] = locs
                assigned += 1
        if any(s.lock and all(s.id != member.id for members in by_port.values() for member in members) for s in strings):
            continue
        if any(p.exact_strings is not None and len(by_port.get(k) or []) != p.exact_strings for k, p in ports.items()):
            continue
        if not assigned or (options.target_strings is not None and assigned != options.target_strings):
            continue
        placement = _pick_locations(by_port, remaining_locs, devices, eligibility)
        if placement is None:
            continue
        routing_score, chosen_locations = placement
        score = (-assigned, len(by_device), len(by_port), routing_score)
        if best is None or score < best[0]:
            best = score, dict(by_port), chosen_locations
        if assigned == budget and not any(d.locations for d in devices.values()):
            break
    return best
