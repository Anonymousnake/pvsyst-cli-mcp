"""Expand direct wiring inputs into physical strings and independent MPPTs."""

from collections import Counter
from decimal import Decimal
import math

from .. import domain
from ..domain import require
from .electrical import _fields, _limits, _module, _number, _thermal_violations


def ac_rating(inverter):
    power = _number(_fields(inverter, converter=True), "PMaxOUT")
    require(power > 0, "supply a positive AC inverter rating in kW")
    return Decimal(str(power))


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
    parallel = min(limits.terminals, math.floor(limits.operating / operating),
                   math.floor(limits.short_circuit / short))
    if requested is not None:
        require(requested <= parallel, f"strings_per_mppt {requested} exceeds terminal or current limit {parallel}")
        parallel = requested
    capacity = parallel * ports
    if limits.total_operating is not None:
        capacity = min(capacity, math.floor(limits.total_operating / operating))
    require(capacity > 0, "no string meets MPPT and converter current limits")
    return parallel, capacity


def _target(design, module):
    total = design.total_quantity
    if design.wiring.target_kwp is None:
        return total
    watts = Decimal(str(_number(_fields(module), "PNom")))
    require(watts > 0, "invalid PAN nominal power")
    target = int(Decimal(str(design.wiring.target_kwp)) * 1000 // watts)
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


def _loads(count, devices, ports, parallel, capacity):
    """Use all available independent trackers before paralleling strings."""
    require(count <= devices * capacity, "converter current limit exceeded")
    for index, size in enumerate(_split(count, devices), 1):
        for port, number in enumerate(_split(size, min(size, ports)), 1):
            require(number <= parallel, "MPPT terminal or current limit exceeded")
            yield index, port, number


def _device_options(ports, parallel, capacity, low, high, max_loss):
    """One representative per (string count, module count) on one inverter."""
    options = {(0, 0): ()}
    for remaining in reversed(range(min(ports, capacity))):
        following = dict(options)
        for (strings, modules), groups in options.items():
            for size in range(min(parallel, capacity - strings), 0, -1):
                count = strings + size
                unused = max(0, capacity - count - remaining * parallel)
                for length in range(high, low - 1, -1):
                    total = modules + size * length
                    if (unused + count) * high - total > max_loss:
                        break
                    following.setdefault((count, total), groups + ((size, length),))
        options = following
    options.pop((0, 0), None)
    return options


def _better_layout(inventory, ports, parallel, capacity, gap, fixed_count):
    """Find a closer feasible total by reducing a fully loaded array.

    A state records how many modules (and, for a fixed register, strings)
    are removed. Breadth-first search keeps the shortest realization, since
    any remaining devices can be filled to capacity without changing it.
    """
    count, devices, target, low, high = inventory
    deficit = devices * capacity * high - target
    max_loss = deficit + gap - 1
    missing = devices * capacity - count if fixed_count else 0
    options = _device_options(ports, parallel, capacity, low, high, max_loss)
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
            for port, (size, series) in enumerate(layout, 1) for _ in range(size)]


def _size_strings(inventory, ports, parallel, capacity, max_devices, fixed_count):
    count, devices, quantity, _, _ = inventory
    loads = list(_loads(count, devices, ports, parallel, capacity))
    base, extra = divmod(quantity, count)
    lengths = [base] * len(loads)
    for index in sorted(range(len(loads)), key=lambda i: -loads[i][2]):
        size = loads[index][2]
        if size <= extra:
            lengths[index] += 1
            extra -= size
    if extra:
        better = _better_layout(inventory, ports, parallel, capacity, extra, fixed_count)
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
                            for device, port, size in _loads(n, units, ports, parallel, capacity)
                            for _ in range(size))
                offset += units
            return runs
    return [(device, port, length) for (device, port, size), length in zip(loads, lengths, strict=True)
            for _ in range(size)]


def _temperatures(design):
    low, high = design.min_cell_c, design.max_cell_c
    return {"min_cell_c": low if low is not None else min(0, high or 0),
            "max_cell_c": high if high is not None else max(70, low or 0)}


def _automatic(design, module, inverter):
    require(len(design.geometry) <= 1, "supply a topology assigning strings to each plane")
    plane = design.geometry[0].plane_id if design.geometry else "plane-1"
    wiring = design.wiring
    limits = _limits(inverter, {})
    temperatures = _temperatures(design)
    panel = _module(module, {"cell_min_temperature": temperatures["min_cell_c"],
                             "cell_max_temperature": temperatures["max_cell_c"]})
    ports = inverter.mppt_count
    parallel, capacity = _capacity(panel, limits, ports, wiring.strings_per_mppt)
    max_devices = wiring.inverter_count
    if design.approved_capacity_kw is not None:
        allowed = int(Decimal(str(design.approved_capacity_kw)) // ac_rating(inverter))
        max_devices = min(allowed, max_devices) if max_devices is not None else allowed
    inventory = _inventory(wiring, ports, capacity, _series_window(panel, limits),
                           _target(design, module), max_devices)
    runs = _size_strings(inventory, ports, parallel, capacity, max_devices, wiring.string_count is not None)
    strings = tuple(domain.StringAssignment(f"S{i}", plane, module.model, length, f"INV{device}", port)
                    for i, (device, port, length) in enumerate(runs, 1))
    return domain.Topology("auto", strings)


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


def check_inventory(design, module, topology):
    """Check the topology at both expansion and the independent solve boundary."""
    require(all(s.module_model == module.model for s in topology.strings), "wiring module model mismatch")
    quantity = sum(s.module_count for s in topology.strings)
    require(design.total_quantity in (None, quantity),
            f"total_quantity {design.total_quantity} conflicts with topology total {quantity}")
    if design.wiring.target_kwp is not None:
        require(quantity <= _target(design, module), "topology exceeds target_kwp")
    return quantity


def expand_wiring(
    design: domain.DirectDesignSpec,
    *,
    module: domain.NativeComponentSnapshot,
    inverter: domain.NativeComponentSnapshot,
) -> tuple[domain.Topology, tuple[domain.InputProvenance, ...]]:
    """Keep explicit circuits, or size a single-plane array within its DC ratings."""
    require(module.kind == "PAN" and module.model and inverter.kind == "OND" and inverter.model,
            "supply identified PAN and OND components")
    topology = design.wiring.topology
    if topology is None:
        require(design.purpose != "as_built", "supply installed topology for as_built")
        topology = _automatic(design, module, inverter)
    quantity = check_inventory(design, module, topology)
    return topology, tuple(_provenance(design, topology, quantity))
