"""Expand direct wiring inputs into physical strings and independent MPPTs."""

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from decimal import Decimal
import math

from .. import domain
from ..domain import require
from .electrical import (
    _fields, _limits, _limits_for_mppt, _module, _number, _thermal_violations, ac_rating, port_orientation,
)


def _series_window(panel, limits):
    ceiling = min(limits.absolute, panel.max_voltage or limits.absolute)
    low = math.ceil(limits.minimum / panel.vmp_min)
    high = math.floor(min(limits.maximum / panel.vmp_max, ceiling / panel.voc))
    for _, point in panel.extremes:
        low = max(low, math.ceil(limits.minimum / point[1]))
        high = min(high, math.floor(min(limits.maximum / point[1], ceiling / point[3])))
    # The independent PAN linear Voc bound can be tighter than the diode result.
    while high >= low and any(_thermal_violations("PAN", panel, high, limits, ceiling)):
        high -= 1
    require(high >= low, "no string length meets cold Voc and the MPPT voltage window")
    return low, high


def _capacity(panel, limits, ports, requested):
    operating = max([panel.imp] + [row[2] for _, row in panel.extremes])
    short = max([panel.isc] + [row[4] for _, row in panel.extremes])
    ratings = (_limits_for_mppt(limits, port) for port in range(1, ports + 1))
    parallel = tuple(min(r.terminals, math.floor(r.operating / operating),
                         math.floor(r.short_circuit / short)) for r in ratings)
    if requested is not None:
        uniform = min(parallel)
        require(requested <= uniform,
                f"strings_per_mppt {requested} exceeds terminal or current limit {uniform} (per MPPT: {parallel})")
        parallel = (requested,) * ports
    capacity = sum(parallel)
    if limits.total_operating is not None:
        capacity = min(capacity, math.floor(limits.total_operating / operating))
    require(capacity > 0, "no string meets MPPT and converter current limits")
    return parallel, capacity, operating


def _watts(module):
    watts = Decimal(str(_number(_fields(module), "PNom")))
    require(watts > 0, "invalid PAN nominal power")
    return watts


def _target(design, module):
    total = design.total_quantity
    if design.wiring.target_kwp is None:
        return total
    target = int(Decimal(str(design.wiring.target_kwp)) * 1000 // _watts(module))
    require(total is None or total <= target, f"total_quantity {total} exceeds target_kwp capacity {target}")
    return target if total is None else total


def _inventory(wiring, ports, capacity, window, target, max_devices):
    low, high = window
    if wiring.modules_per_string is not None:
        series = wiring.modules_per_string
        require(low <= series <= high, f"series count {series} outside Voc and MPPT range {low}..{high}")
        low = high = series
    count = wiring.string_count
    if wiring.modules_per_string and wiring.strings_per_mppt and wiring.inverter_count:
        full = ports * wiring.strings_per_mppt * wiring.inverter_count
        require(count in (None, full), f"string_count {count} conflicts with full MPPT loading {full}")
        count = full
    if count is None:
        require(target is not None, "supply string_count, MPPT loading, target_kwp or total_quantity")
        count = min(target // low, (target + high - 1) // high)
        if max_devices is not None:
            count = min(count, capacity * max_devices)
        count = max(count, wiring.inverter_count or 1)
    devices = wiring.inverter_count or (count + capacity - 1) // capacity
    require(max_devices is None or devices <= max_devices, "inverter capacity exceeds approved_capacity_kw")
    require(devices <= count <= devices * capacity,
            f"{count} strings cannot be allocated to {devices} inverters with capacity {capacity} each")
    if wiring.modules_per_string is not None:
        return count, devices, count * high, low, high
    require(target is not None, "supply modules_per_string, target_kwp or total_quantity")
    quantity = min(target, count * high)
    require(quantity >= count * low, f"target {target} below minimum {count * low} modules for {count} strings")
    return count, devices, quantity, low, high


def _split(count, slots):
    size, remainder = divmod(count, slots)
    return [size + (i < remainder) for i in range(slots)]


def _loads(count, devices, parallel, capacity):
    """Balance strings, leaving any remainder to trackers with the most headroom."""
    require(count <= devices * capacity, "converter current limit exceeded")
    order = sorted(range(len(parallel)), key=lambda i: (parallel[i], -i))
    for index, size in enumerate(_split(count, devices), 1):
        loads = [0] * len(parallel)
        for position, port in enumerate(order):
            loads[port] = min(parallel[port], size // (len(parallel) - position))
            size -= loads[port]
        for port, number in enumerate(loads, 1):
            if number:
                yield index, port, number


def _device_options(parallel, capacity, low, high, max_loss):
    """One representative per (string count, module count) on one inverter."""
    options = {(0, 0): ()}
    remaining = sum(parallel)
    for port, cap in enumerate(parallel, 1):
        remaining -= cap
        following = dict(options)
        for (strings, modules), groups in options.items():
            for size in range(min(cap, capacity - strings), 0, -1):
                count = strings + size
                unused = max(0, capacity - count - remaining)
                for length in range(high, low - 1, -1):
                    total = modules + size * length
                    if (unused + count) * high - total > max_loss:
                        break
                    following.setdefault((count, total), groups + ((port, size, length),))
        options = following
    options.pop((0, 0), None)
    return options


def _better_layout(inventory, parallel, capacity, gap, fixed_count):
    """Find a closer feasible total by reducing a fully loaded array.

    A state records how many modules (and, for a fixed register, strings)
    are removed. Breadth-first search keeps the shortest realization, since
    any remaining devices can be filled to capacity without changing it.
    """
    count, devices, target, low, high = inventory
    deficit = devices * capacity * high - target
    max_loss = deficit + gap - 1
    missing = devices * capacity - count if fixed_count else 0
    options = _device_options(parallel, capacity, low, high, max_loss)
    full = options.pop((capacity, capacity * high))
    steps = {}
    for (strings, modules), groups in options.items():
        loss = capacity * high - modules
        removed = capacity - strings if fixed_count else 0
        if removed <= missing and loss <= max_loss:
            steps.setdefault((loss, removed), groups)
    start = (0, 0)
    previous = {start: None}
    frontier = [start]
    best = None
    for _ in range(devices):
        following = []
        for state in frontier:
            for (loss, removed), groups in steps.items():
                key = state[0] + loss, state[1] + removed
                if key[0] > max_loss or key[1] > missing or key in previous:
                    continue
                previous[key] = state, groups
                if key[0] >= deficit and key[1] == missing:
                    best = key
                    max_loss = key[0] - 1
                else:
                    following.append(key)
        if not following or max_loss < deficit:
            break
        frontier = following
    if best is None:
        return None
    layouts = []
    while best != start:
        best, groups = previous[best]
        layouts.append(groups)
    layouts.extend([full] * (devices - len(layouts)))
    return [(device, port, series) for device, layout in enumerate(layouts, 1)
            for port, size, series in layout for _ in range(size)]


def _size_strings(inventory, parallel, capacity, max_devices, fixed_count):
    count, devices, quantity, _, _ = inventory
    loads = list(_loads(count, devices, parallel, capacity))
    base, extra = divmod(quantity, count)
    lengths = [base] * len(loads)
    for index in sorted(range(len(loads)), key=lambda i: -loads[i][2]):
        size = loads[index][2]
        if size <= extra:
            lengths[index] += 1
            extra -= size
    if extra:
        better = _better_layout(inventory, parallel, capacity, extra, fixed_count)
        if better and (sum(series for _, _, series in better) == quantity or devices == max_devices):
            return better
        if max_devices is None or devices < max_devices:
            # Separate the two lengths. Rounding the two inverter counts up
            # independently needs at most one additional physical inverter.
            longer = quantity % count
            runs = []
            offset = 0
            for n, series in ((count - longer, base), (longer, base + 1)):
                units = (n + capacity - 1) // capacity
                runs.extend((device + offset, port, series)
                            for device, port, size in _loads(n, units, parallel, capacity)
                            for _ in range(size))
                offset += units
            return runs
    return [(device, port, length) for (device, port, size), length in zip(loads, lengths, strict=True)
            for _ in range(size)]


def _temperatures(design):
    low, high = design.min_cell_c, design.max_cell_c
    return {"min_cell_c": low if low is not None else min(0, high or 0),
            "max_cell_c": high if high is not None else max(70, low or 0)}


def _dome_runs(inventory, wiring, parallel, capacity, max_devices, mode):
    """Mirror string lengths. Dual faces may share a converter but never a port."""
    count, _, quantity, low, high = inventory
    if count % 2:
        require(wiring.string_count is None, "Dome needs an even string count or explicit faces")
        count += 1 if (count + 1) * low <= quantity else -1
    require(count > 0, "insufficient modules for both Dome faces")
    quantity = min(quantity, count * high)
    base, extra = divmod(quantity // 2, count // 2)
    require(base >= low, "insufficient modules for both Dome faces")
    # A port carries a single length, and in dual mode a single face.
    groups = []
    for length, number in ((base, count // 2 - extra), (base + 1, extra)):
        if not number:
            continue
        for face in ((0, 1) if mode == "dual_mppt" else (None,)):
            size = number if face is not None else 2 * number
            groups.append((length, face, size))
    ports = sorted((i for i, cap in enumerate(parallel, 1) if cap), key=lambda i: -parallel[i - 1])
    minimum = sum(math.ceil(size / max(parallel)) for _, _, size in groups)
    devices = max(wiring.inverter_count or 1, math.ceil(minimum / len(ports)), math.ceil(count / capacity))
    while devices <= count and (max_devices is None or devices <= max_devices):
        runs = _face_loads(groups, devices, ports, parallel, capacity)
        if runs:
            return runs
        devices += 1
    raise ValueError("Dome faces exceed available MPPT or converter capacity")


def _face_loads(groups, devices, ports, parallel, capacity):
    loads = [0] * devices
    used = [0] * devices
    faces = [[], []]
    free = devices
    unassigned = sum(size for _, _, size in groups)
    for length, face, size in sorted(groups, key=lambda item: -item[2]):
        for index in range(size):
            if index == 0 or remaining == 0:
                available = [i for i in range(devices) if used[i] < len(ports) and loads[i] < capacity]
                if not available:
                    return None
                unit = min(available, key=lambda i: (loads[i], used[i]))
                if not used[unit]:
                    free -= 1
                port = ports[used[unit]]
                used[unit] += 1
                # Leave one string for each requested inverter that has yet to be connected.
                remaining = min(parallel[port - 1], capacity - loads[unit], unassigned - free)
            side = face if face is not None else index % 2
            faces[side].append((unit + 1, port, length))
            remaining -= 1
            unassigned -= 1
            loads[unit] += 1
    return faces[0] + faces[1] if all(loads) else None


def _automatic(design, module, inverter, dome=None):
    require(len(design.geometry) <= 1, "supply a topology assigning strings to each plane")
    plane = design.geometry[0].plane_id if design.geometry else "plane-1"
    wiring = design.wiring
    limits = _limits(inverter, {})
    temperatures = _temperatures(design)
    panel = _module(module, {"cell_min_temperature": temperatures["min_cell_c"],
                             "cell_max_temperature": temperatures["max_cell_c"]})
    ports = inverter.mppt_count
    parallel, capacity, operating = _capacity(panel, limits, ports, wiring.strings_per_mppt)
    max_devices = wiring.inverter_count
    if design.approved_capacity_kw is not None:
        allowed = int(Decimal(str(design.approved_capacity_kw)) // ac_rating(inverter))
        max_devices = min(allowed, max_devices) if max_devices is not None else allowed
    inventory = _inventory(wiring, ports, capacity, _series_window(panel, limits),
                           _target(design, module), max_devices)
    if dome is None:
        runs = _size_strings(inventory, parallel, capacity, max_devices, wiring.string_count is not None)
    else:
        runs = _dome_runs(inventory, wiring, parallel, capacity, max_devices, dome.wiring)
    strings = tuple(domain.StringAssignment(f"S{i}", plane, module.model, length, f"INV{device}", port)
                    for i, (device, port, length) in enumerate(runs, 1))
    return domain.Topology("auto", strings), parallel, Decimal(str(operating))


def _provenance(design, topology, quantity):
    wiring = design.wiring
    prior = {item.parameter: item for item in design.provenance}
    counts = Counter((s.inverter_id, s.mppt) for s in topology.strings)
    lengths = sorted({s.module_count for s in topology.strings})
    values = {"topology": f"{topology.name} ({len(topology.strings)} strings)",
              "modules_per_string": ", ".join(map(str, lengths)), "string_count": len(topology.strings),
              "strings_per_mppt": max(counts.values()), "inverter_count": len({key[0] for key in counts}),
              "total_modules": quantity}
    if wiring.target_kwp is not None:
        values["target_kwp"] = f"{wiring.target_kwp:g} kWp"
    for key, value in values.items():
        name = "wiring." + key
        if getattr(wiring, key, None) is not None:
            yield prior.get(name, domain.InputProvenance(name, str(value), "user_assumption", "user_input"))
        else:
            yield domain.InputProvenance(name, str(value), "system_default", "derived_from_wiring")
    if design.total_quantity is not None:
        yield prior.get("total_quantity", domain.InputProvenance(
            "total_quantity", f"{design.total_quantity} modules", "user_assumption", "user_input"))
    if wiring.topology is None:
        for key, value in _temperatures(design).items():
            if getattr(design, key) is None:
                yield domain.InputProvenance("wiring." + key, f"{value:g} °C", "system_default",
                                             "reference_matrix", "Verify site temperature for sizing.")
            else:
                yield prior.get(key, domain.InputProvenance(key, f"{value:g} °C", "user_assumption", "user_input"))


def component_pool(components, module=None, inverter=None):
    for item, kind in ((module, "PAN"), (inverter, "OND")):
        if item is not None:
            require(item.kind == kind and (not components or item in components), f"conflicting {kind} identity")
    pool = components or tuple(c for c in (module, inverter) if c is not None)
    require(all(c.kind in ("PAN", "OND", "BTR") and c.model for c in pool),
            "supply identified PAN, OND or BTR components")
    require(len({(c.kind, c.model) for c in pool}) == len(pool), "duplicate component snapshot")
    return pool


def study_components(design, pool):
    """Apply OND-specific study limits to both sizing and final electrical checks."""
    refs = {}
    for array in _arrays(design):
        ref = array.inverter
        model = _component(pool, "OND", ref).model
        require(refs.setdefault(model, ref) == ref, f"conflicting MPPT limits for {model}")
    result = []
    for c in pool:
        if c.kind == "OND":
            ref = refs.get(c.model, design)
            for key, limit in (("operating_current_a", ref.imax_mppt_a),
                               ("short_circuit_current_a", ref.isc_max_mppt_a)):
                if limit is not None:
                    rating = getattr(c, key)
                    require(rating is None or limit <= rating, f"{c.model}: MPPT {key} exceeds the OND limit")
                    c = replace(c, **{key: limit})
        result.append(c)
    return tuple(result)


def _component(pool, kind, ref=None):
    choices = [c for c in pool if c.kind == kind]
    if ref is not None:
        choices = [c for c in choices if ref.source_id in (c.model, c.sha256, f"{c.model}.{kind}")]
    require(len(choices) == 1, f"missing or ambiguous {kind}: {ref.source_id if ref else kind}")
    return choices[0]


def _arrays(design):
    return design.features.subarrays if isinstance(design, domain.DetailedDesignSpec) else ()


@dataclass(frozen=True, slots=True)
class Circuit:
    id: str
    plane_id: str
    module: domain.NativeComponentSnapshot
    inverter: domain.NativeComponentSnapshot | None
    strings: tuple[domain.StringAssignment, ...]
    face: str | None = None
    bifacial: domain.BifacialSpec | None = None

    @property
    def module_count(self):
        return sum(s.module_count for s in self.strings)


def _group_strings(design, topology, panels):
    arrays = _arrays(design)
    owners = {}
    planes = defaultdict(list)
    for array in arrays:
        planes[array.plane_id, panels[array.id].model].append(array.id)
        if array.wiring.topology:
            for string in array.wiring.topology.strings:
                owners[string.string_id] = array.id
    groups = defaultdict(list)
    for string in topology.strings:
        if design.wiring.topology:
            matches = planes[string.plane_id, string.module_model]
            require(len(matches) == 1, "supply unambiguous subarray topology for installed strings")
            owner = matches[0]
        else:
            owner = owners.get(string.string_id, string.string_id.rpartition(":")[0])
        require(owner in panels, f"unbound string {string.string_id}")
        groups[owner].append(string)
    return groups


def array_wiring(array, topology):
    # A shared count describes the entire bank, even if a member only uses part of it.
    count = array.wiring.inverter_count if array.inverter_group is None else None
    return replace(array.wiring, topology=topology, inverter_count=count)


def array_circuits(design, topology, components):
    """Recover ownership from typed connections, independently of component tuple order."""
    arrays = _arrays(design)
    if not arrays:
        panel = _component(components, "PAN")
        inverter = _component(components, "OND") if any(c.kind == "OND" for c in components) else None
        groups = defaultdict(list)
        for string in topology.strings:
            groups[string.plane_id].append(string)
        return tuple(Circuit(key, key, panel, inverter, tuple(strings)) for key, strings in groups.items())
    panels = {a.id: _component(components, "PAN", a.module) for a in arrays}
    groups = _group_strings(design, topology, panels)
    circuits = []
    for a in arrays:
        strings = tuple(groups[a.id])
        require(strings and all(s.plane_id == a.plane_id for s in strings), f"missing or misplaced strings: {a.id}")
        if a.wiring.topology:
            require(strings == a.wiring.topology.strings, f"changed subarray topology: {a.id}")
        else:
            array_wiring(a, domain.Topology(a.id, strings))
        inverter = _component(components, "OND", a.inverter)
        circuit = Circuit(a.id, a.plane_id, panels[a.id], inverter, strings, a.face, a.bifacial)
        require(a.total_quantity in (None, circuit.module_count), f"total_quantity mismatch for {a.id}")
        if a.wiring.target_kwp is not None:
            require(circuit.module_count <= _target(a, circuit.module), f"{a.id} exceeds target_kwp")
        circuits.append(circuit)
    return tuple(circuits)


def physical_inverters(circuits):
    devices = {}
    for circuit in circuits:
        ond = circuit.inverter
        require(ond is not None and ond.mppt_count, "missing OND MPPT count")
        for key in {s.inverter_id for s in circuit.strings}:
            device = domain.Inverter(key, ond.model, ond.mppt_count)
            require(devices.setdefault(key, device) == device, f"conflicting OND for physical inverter {key}")
    return tuple(devices[key] for key in sorted(devices))


def dome_faces(circuit, dome):
    """Preserve each installed MPPT group when dividing an implicit dual Dome."""
    strings = circuit.strings
    require(circuit.module_count % 2 == 0, "Dome requires equal module quantities or explicit faces")
    if dome.wiring == "dual_mppt":
        ports = defaultdict(list)
        for s in strings:
            ports[s.inverter_id, s.mppt].append(s)
        groups = tuple(ports.values())
    else:
        groups = tuple((s,) for s in strings)
    target = circuit.module_count // 2
    front, back = [], []
    for group in groups:
        size = sum(s.module_count for s in group)
        if size <= target:
            front.extend(group)
            target -= size
        else:
            back.extend(group)
    if not target:
        return tuple(front), tuple(back)
    # Installed groups can be interleaved. Find a balanced subset without moving their MPPTs.
    return _balanced_faces(groups, circuit.module_count // 2)


def _balanced_faces(groups, target):
    previous = {0: None}
    for index, group in enumerate(groups):
        size = sum(s.module_count for s in group)
        for total in tuple(previous):
            if total + size <= target:
                previous.setdefault(total + size, (total, index))
        if target in previous:
            break
    require(target in previous, "Dome needs equal faces and independent MPPTs for dual_mppt")
    selected = set()
    while target:
        target, index = previous[target]
        selected.add(index)
    return tuple(tuple(s for i, group in enumerate(groups) if (i in selected) == front for s in group)
                 for front in (True, False))


def _check_shared_owners(design, circuits):
    """Recheck the group-wide counts and exclusive ports on externally supplied wiring."""
    arrays = _arrays(design)
    if not any(a.inverter_group is not None for a in arrays):
        return
    devices = defaultdict(set)
    ports = {}
    owners = {}
    for array, circuit in zip(arrays, circuits, strict=True):
        group = array.inverter_group
        if group is not None:
            require(design.wiring.topology is None and array.wiring.topology is None,
                    "inverter_group requires automatic wiring")
        for string in circuit.strings:
            key = string.inverter_id
            require(owners.setdefault(key, group) == group, f"conflicting inverter_group for {key}")
            if group is not None:
                devices[group].add(key)
                port = key, string.mppt
                require(ports.setdefault(port, array.id) == array.id, f"mixed subarrays on MPPT {port}")
    for array in arrays:
        if array.inverter_group is not None:
            require(array.wiring.inverter_count in (None, len(devices[array.inverter_group])),
                    f"{array.inverter_group}: shared inverter_count mismatch")


def _connections(design, circuits):
    _check_shared_owners(design, circuits)
    mounts = {m.plane_id: m for m in design.features.mounts}
    planes = {g.plane_id: g for g in design.geometry}
    ports = {}
    for c in circuits:
        m, g = mounts[c.plane_id], planes[c.plane_id]
        groups = ((c.face, c.strings),)
        if m.dome and not c.face:
            groups = zip(("front", "back"), dome_faces(c, m.dome), strict=True)
        for face, strings in groups:
            orientation = port_orientation(g, m, face)
            for s in strings:
                port = s.inverter_id, s.mppt
                rating = (s.module_model, s.module_count, orientation)
                require(ports.setdefault(port, rating) == rating, f"incompatible strings on MPPT {port}")


def checked_circuits(design, topology, pool):
    """Check each PAN quantity, then the combined nameplate capacity in watts."""
    circuits = array_circuits(design, topology, pool)
    quantity = sum(c.module_count for c in circuits)
    require(design.total_quantity in (None, quantity),
            f"total_quantity {design.total_quantity} conflicts with topology total {quantity}")
    for c in circuits:
        require(all(s.module_model == c.module.model for s in c.strings), "wiring module model mismatch")
    if design.wiring.target_kwp is not None:
        watts = sum(c.module_count * _watts(c.module) for c in circuits)
        require(watts <= Decimal(str(design.wiring.target_kwp)) * 1000, "topology exceeds target_kwp")
    if isinstance(design, domain.DetailedDesignSpec):
        if design.wiring.topology:
            require(design.wiring.topology == topology, "topology differs from supplied circuits")
        require({c.plane_id for c in circuits} == {g.plane_id for g in design.geometry},
                "geometry and wiring plane mismatch")
        _connections(design, circuits)
        if any(c.inverter for c in circuits):
            devices = physical_inverters(circuits)
            if design.approved_capacity_kw is not None:
                check_capacity(devices, pool, design.approved_capacity_kw)
    return circuits


def check_inventory(design, module, topology, *, components=()):
    circuits = checked_circuits(design, topology, component_pool(components, module))
    return sum(c.module_count for c in circuits)


def check_capacity(devices, components, approved):
    ratings = {c.model: ac_rating(c) for c in components if c.kind == "OND"}
    total = sum(ratings[d.model] for d in devices)
    require(total <= Decimal(str(approved)),
            f"inverter capacity {total.normalize():f} kW exceeds approved_capacity_kw {approved:g} kW")


@dataclass(frozen=True, slots=True)
class _Batch:
    """Strings from one array, one series length and one compatible orientation."""
    strings: tuple[domain.StringAssignment, ...]
    parallel: tuple[int, ...]
    amps: Decimal
    watts: Decimal


def _member(design, array, pool, plane, mount):
    panel = _component(pool, "PAN", array.module)
    ond = _component(pool, "OND", array.inverter)
    wiring = array.wiring
    shared = array.inverter_group is not None
    if shared:
        require(wiring.topology is None, "inverter_group requires automatic subarray wiring")
        if wiring.string_count or wiring.target_kwp or array.total_quantity:
            wiring = replace(wiring, inverter_count=None)
    local = domain.DirectDesignSpec(design.scope, design.family, design.purpose, geometry=(plane,),
                                    wiring=wiring, total_quantity=array.total_quantity,
                                    min_cell_c=design.min_cell_c, max_cell_c=design.max_cell_c)
    if wiring.topology:
        return local, ond, wiring.topology.strings, ()
    require(design.purpose != "as_built", "supply installed topology for as_built")
    dome = None if array.face else mount.dome
    topology, parallel, amps = _automatic(local, panel, ond, dome)
    strings = tuple(replace(s, string_id=f"{array.id}:{s.string_id}", inverter_id=f"{array.id}:{s.inverter_id}")
                    for s in topology.strings)
    if not shared:
        return local, ond, strings, ()
    faces = (strings,)
    if dome and dome.wiring == "dual_mppt":
        faces = dome_faces(Circuit(array.id, array.plane_id, panel, ond, strings), dome)
    batches = []
    for face in faces:
        lengths = defaultdict(list)
        for string in face:
            lengths[string.module_count].append(string)
        for length, runs in lengths.items():
            batches.append(_Batch(tuple(runs), parallel, amps, _watts(panel) * length))
    return local, ond, strings, batches


def _port_options(loads, batch, remaining, limits):
    """Try a full tracker first, then smaller groups if another device needs the headroom."""
    ports, current, power, asymmetric = limits
    seen = set()
    for index in sorted(range(len(loads)), key=loads.__getitem__):
        load = loads[index]
        if load in seen or len(load[0]) == ports:
            continue
        seen.add(load)
        used, amps, watts = load
        count = remaining
        if current is not None:
            count = min(count, int((current - amps) // batch.amps))
        if power is not None:
            count = min(count, int((power - watts) // batch.watts))
        available = (p for p in range(ports) if p not in used) if asymmetric else (len(used),)
        for port in available:
            for size in range(min(count, batch.parallel[port]), 0, -1):
                load_after = (*used, port), amps + size * batch.amps, watts + size * batch.watts
                yield index, port, size, load_after


def _pack(batches, devices, limits):
    """Backtrack over independent ports, treating equally loaded inverters as interchangeable."""
    loads = [((), 0, 0)] * devices
    slots = []
    choices = []
    pos = offset = 0
    # Suffix lower bounds rule out splits that leave too few ports for later arrays.
    minimum = [0] * (len(batches) + 1)
    for i in reversed(range(len(batches))):
        minimum[i] = minimum[i + 1] + math.ceil(len(batches[i].strings) / max(batches[i].parallel))
    while pos < len(batches):
        batch = batches[pos]
        if len(choices) == len(slots):
            remaining = len(batch.strings) - offset
            needed = math.ceil(remaining / max(batch.parallel)) + minimum[pos + 1]
            if len(slots) + needed > devices * limits[0]:
                choices.append(iter(()))
            else:
                choices.append(_port_options(loads, batch, remaining, limits))
        option = next(choices[-1], None)
        if option is None:
            choices.pop()
            if not slots:
                return None
            pos, offset, index, previous, _, _ = slots.pop()
            loads[index] = previous
            continue
        index, port, size, new_load = option
        slots.append((pos, offset, index, loads[index], port, size))
        loads[index] = new_load
        offset += size
        if offset == len(batch.strings):
            pos += 1
            offset = 0
    layout = [{} for _ in range(devices)]
    for pos, start, index, _, port, size in slots:
        batch = batches[pos]
        layout[index][port] = replace(batch, strings=batch.strings[start:start + size])
    return layout


def _spread(layout, extra):
    """Split a feasible assignment onto the same port of another identical inverter."""
    for groups in layout.copy():
        while extra and (len(groups) > 1 or len(next(iter(groups.values())).strings) > 1):
            port, batch = groups.popitem()
            if len(batch.strings) > 1:
                groups[port] = replace(batch, strings=batch.strings[1:])
            layout.append({port: replace(batch, strings=batch.strings[:1])})
            extra -= 1
    return extra


def _assign_ports(group, layout, ports):
    # Once the inverter count is fixed, use spare independent trackers before paralleling.
    for index, groups in enumerate(layout, 1):
        for spare in range(ports):
            if spare in groups:
                continue
            port, batch = max(groups.items(), key=lambda item: len(item[1].strings))
            if len(batch.strings) == 1:
                break
            take = min(batch.parallel[spare], (len(batch.strings) + 1) // 2)
            if take:
                groups[port] = replace(batch, strings=batch.strings[:-take])
                groups[spare] = replace(batch, strings=batch.strings[-take:])
        for port, batch in groups.items():
            for string in batch.strings:
                yield string.string_id, replace(string, inverter_id=f"{group}:INV{index}", mppt=port + 1)


def _shared_layout(group, ond, batches, requested, approved):
    ports = ond.mppt_count
    ratings = _limits(ond, {})
    total = ratings.total_operating
    current = Decimal(str(total)) if total else None
    converter = _fields(ond, converter=True)
    # Only a declared DC input ceiling constrains array watts. PMaxOUT limits AC capacity.
    dc_kw = _number(converter, "PMaxDC", "PMaxIN", optional=True)
    require(dc_kw is None or dc_kw >= 0, "invalid converter DC power limit")
    power = Decimal(str(dc_kw)) * 1000 if dc_kw else None
    minimum = math.ceil(sum(math.ceil(len(b.strings) / max(b.parallel)) for b in batches) / ports)
    count = sum(len(b.strings) for b in batches)
    if ratings.per_mppt:
        capacity = sum(max(caps) for caps in zip(*(b.parallel for b in batches), strict=True))
        minimum = max(minimum, math.ceil(count / capacity))
    for attr, limit in (("amps", current), ("watts", power)):
        if limit is not None:
            sizes = [getattr(b, attr) for b in batches]
            capacity = int(limit // min(sizes))
            require(max(sizes) <= limit, f"{group}: string exceeds converter {attr} limit")
            demand = sum(len(b.strings) * getattr(b, attr) for b in batches)
            minimum = max(minimum, math.ceil(demand / limit), math.ceil(count / capacity))
    maximum = count if approved is None else min(count, int(Decimal(str(approved)) // ac_rating(ond)))
    if requested is not None:
        require(requested <= maximum, f"{group}: inverter_count exceeds string count or approved_capacity_kw")
        maximum = requested
    for devices in range(minimum, maximum + 1):
        layout = _pack(batches, devices, (ports, current, power, bool(ratings.per_mppt)))
        if layout is not None:
            if requested is not None:
                require(_spread(layout, requested - devices) == 0,
                        f"{group}: cannot spread across requested inverter_count")
            return layout
    raise ValueError(f"{group}: MPPT ports or converter current/power exceed inverter_count or approved_capacity_kw")


def _shared_strings(design, groups, independent):
    layouts = {}
    flexible = []
    for group, items in groups.items():
        ond = items[0][0]
        require(all(item[0].model == ond.model for item in items), f"{group}: shared arrays require the same OND")
        counts = {count for _, _, count in items if count is not None}
        require(len(counts) <= 1, f"{group}: conflicting shared inverter_count")
        batches = [b for _, parts, _ in items for b in parts]
        layout = _shared_layout(group, ond, batches, next(iter(counts), None), design.approved_capacity_kw)
        layouts[group] = layout, ond.mppt_count
        if not counts and design.wiring.inverter_count:
            flexible.append((ac_rating(ond), group))
    if groups and design.wiring.inverter_count:
        extra = design.wiring.inverter_count - len(independent) - sum(len(layout) for layout, _ in layouts.values())
        require(extra >= 0, "project inverter_count below required shared MPPT or converter capacity")
        for _, group in sorted(flexible):
            extra = _spread(layouts[group][0], extra)
        require(not extra, "project inverter_count exceeds available strings or fixed group counts")
    assigned = {}
    for group, (layout, ports) in layouts.items():
        assigned.update(_assign_ports(group, layout, ports))
    return assigned


def _expand_arrays(design, pool):
    planes = {g.plane_id: g for g in design.geometry}
    mounts = {m.plane_id: m for m in design.features.mounts}
    members = []
    groups = defaultdict(list)
    independent = set()
    for a in _arrays(design):
        local, ond, strings, batches = _member(design, a, pool, planes[a.plane_id], mounts[a.plane_id])
        members.append((a, local, strings))
        if a.inverter_group is None:
            independent.update(s.inverter_id for s in strings)
        else:
            groups[a.inverter_group].append((ond, batches, a.wiring.inverter_count))
    assigned = _shared_strings(design, groups, independent)
    strings, origins = [], []
    for a, local, runs in members:
        topology = a.wiring.topology or domain.Topology("auto", tuple(assigned.get(s.string_id, s) for s in runs))
        strings.extend(topology.strings)
        quantity = sum(s.module_count for s in topology.strings)
        origins.extend(replace(p, parameter=f"subarrays.{a.id}.{p.parameter}")
                       for p in _provenance(local, topology, quantity))
    topology = domain.Topology("subarrays", tuple(strings))
    if groups:
        replace(design.wiring, topology=topology)
    return topology, tuple(origins)


def expand_wiring(
    design: domain.DirectDesignSpec,
    *,
    module: domain.NativeComponentSnapshot | None = None,
    inverter: domain.NativeComponentSnapshot | None = None,
    components: tuple[domain.NativeComponentSnapshot, ...] = (),
) -> tuple[domain.Topology, tuple[domain.InputProvenance, ...]]:
    """Keep physical connections or size each array using its own PAN and OND."""
    pool = component_pool(components, module, inverter)
    if isinstance(design, domain.DetailedDesignSpec):
        pool = study_components(design, pool)
    topology = design.wiring.topology
    if _arrays(design) and topology is None:
        topology, origins = _expand_arrays(design, pool)
        checked_circuits(design, topology, pool)
        return topology, origins
    if not _arrays(design):
        module, inverter = _component(pool, "PAN"), _component(pool, "OND")
    if topology is None:
        require(design.purpose != "as_built", "supply installed topology for as_built")
        mounts = design.features.mounts if isinstance(design, domain.DetailedDesignSpec) else ()
        topology, _, _ = _automatic(design, module, inverter, mounts[0].dome if mounts else None)
    quantity = check_inventory(design, module, topology, components=pool)
    return topology, tuple(_provenance(design, topology, quantity))
