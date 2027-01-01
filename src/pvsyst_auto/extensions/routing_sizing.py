"""Spatial PV string allocation, inverter siting and wiring quantities in SI units."""

from __future__ import annotations

import csv
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import combinations, pairwise, product
from math import cos, fsum, gcd, inf, isfinite, radians, sin, sqrt
from pathlib import Path
from typing import Literal

Point = tuple[float, float, float]
_MPPT_COLUMNS = {
    "inverter_idx": "逆变器", "mppt": "MPPT", "subarray_id": "子阵", "orientation_id": "坡向编号",
    "modules_per_string": "每串块数", "parallel_strings": "并联路数", "module_count": "组件数",
}


def _positive_int(value, field: str) -> int:
    if isinstance(value, str) and value.strip().isdecimal():
        value = int(value)
    if type(value) is not int or value <= 0:
        raise ValueError(f"{field} must be a positive integer")
    return value


def _number(value, field: str, minimum=0.0) -> float:
    if type(value) not in (float, int):
        raise ValueError(f"{field} must be a number")
    try:
        number = float(value)
    except OverflowError as exc:
        raise ValueError(f"{field} is out of range") from exc
    if not isfinite(number) or number < minimum:
        raise ValueError(f"{field} is out of range")
    return number


def _positive(value, field: str) -> float:
    result = _number(value, field)
    if result == 0:
        raise ValueError(f"{field} must be positive")
    return result


def _point(value) -> Point:
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise ValueError("expected XYZ coordinates in metres")
    return tuple(_number(v, "coordinate", -inf) for v in value)


def _manhattan(a: Point, b: Point) -> float:
    return sum(abs(x - y) for x, y in zip(a, b, strict=True))


def load_mppt_schedule(
    source: Path | str | Sequence[Mapping[str, object]],
) -> tuple[dict[str, object], ...]:
    """Read a caller-resolved workspace path or normalize in-memory MPPT rows."""
    if isinstance(source, (str, Path)):
        with Path(source).open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream, strict=True)
            if not reader.fieldnames or len(set(reader.fieldnames)) != len(reader.fieldnames):
                raise ValueError("missing or duplicate MPPT column headers")
            source = list(reader)
    rows = []
    orientations = {}
    for raw in source:
        if not isinstance(raw, Mapping):
            raise ValueError("expected MPPT schedule rows")
        row = {}
        for key, alias in _MPPT_COLUMNS.items():
            if key in raw and alias in raw:
                raise ValueError(f"duplicate MPPT column {key}")
            row[key] = _positive_int(raw.get(key, raw.get(alias)), key)
        if row["module_count"] != row["modules_per_string"] * row["parallel_strings"]:
            raise ValueError("MPPT module_count must equal modules_per_string times parallel_strings")
        tracker = row["inverter_idx"], row["mppt"]
        if orientations.setdefault(tracker, row["orientation_id"]) != row["orientation_id"]:
            raise ValueError(f"mixed orientations on inverter MPPT {tracker}")
        rows.append(row)
    if not rows:
        raise ValueError("empty MPPT schedule")
    return tuple(rows)


@dataclass(frozen=True, slots=True)
class _Module:
    id: str | int
    zone: str | int
    point: Point
    azimuth: float
    width_m: float | None
    length_m: float | None


def _read_module(source, zone_map):
    def get(field):
        return source.get(field) if isinstance(source, Mapping) else getattr(source, field, None)

    identity, zone = get("id"), get("zone")
    if identity is None or zone is None:
        raise ValueError("each module needs an id and a zone")
    declared = get("orientation_id")
    orientation = zone_map.get(zone)
    if declared is not None:
        declared = _positive_int(declared, "orientation_id")
        if orientation is not None and orientation != declared:
            raise ValueError(f"conflicting orientations for zone {zone}")
        orientation = declared
    angle = get("azimuth_deg")
    azimuth = 0.0 if angle is None else _number(angle, "azimuth_deg", -inf)
    # Standalone grouping accepts centres alone. Routed placements include both projected dimensions.
    return _Module(identity, zone, _point(get("center_m")), azimuth, get("width_m"), get("length_m")), orientation


def _module_groups(modules, totals, zone_map):
    """Respect explicit module orientations, then pair unassigned zones in sorted order."""
    known = {zone: _positive_int(o, "orientation_id") for zone, o in (zone_map or {}).items()}
    groups = defaultdict(lambda: defaultdict(list))
    pending = defaultdict(list)
    seen = set()
    for source in modules:
        module, orientation = _read_module(source, known)
        if module.id in seen:
            raise ValueError("duplicate module id")
        seen.add(module.id)
        if orientation is None:
            pending[module.zone].append(module)
        else:
            groups[orientation][module.zone].append(module)
    missing = []
    for zone in sorted(pending):
        declared = [key for key, zones in groups.items() if zone in zones]
        if len(declared) > 1:
            raise ValueError(f"ambiguous orientation for modules in zone {zone}")
        if declared:
            groups[declared[0]][zone].extend(pending[zone])
        else:
            missing.append(zone)
    available = sorted(totals.keys() - groups.keys())
    if len(totals) == 1:
        available = list(totals) * len(missing)
    if len(missing) != len(available):
        raise ValueError("supply zone_orientation_map for ambiguous module zones")
    for zone, orientation in zip(missing, available, strict=True):
        groups[orientation][zone] = pending[zone]
    actual = {o: sum(map(len, zones.values())) for o, zones in groups.items()}
    if actual != totals:
        raise ValueError("module counts by orientation do not match MPPT schedule")
    return groups


def _sweep(modules, angle, axis, reverse, band_m=None):
    """Alternate direction on successive rows in the roof's local XY frame."""
    c, s = cos(angle), sin(angle)
    rows = defaultdict(list)
    for module in modules:
        x, y, z = module.point
        local = x * c - y * s, x * s + y * c
        key = round(local[axis], 3) if band_m is None else round(local[axis] / band_m)
        rows[key].append((local[1 - axis], z, module))
    path = []
    for index, key in enumerate(sorted(rows)):
        row = sorted(rows[key], key=lambda item: item[:2], reverse=bool(index % 2) ^ reverse)
        path.extend(item[2] for item in row)
    return path


def _jumper(modules) -> float:
    return fsum(_manhattan(a.point, b.point) for a, b in pairwise(modules))


def _shortest_sweep(modules, lengths):
    """Prefer exact rows on ties, allowing 1.5 m bands for staggered modules."""
    best, minimum = None, inf
    angles = dict.fromkeys((0.0, radians(modules[0].azimuth)))
    for band_m, angle, axis, reverse in product((None, 1.5), angles, (1, 0), (False, True)):
        path = _sweep(modules, angle, axis, reverse, band_m)
        for ordered in (path, path[::-1]):
            start = 0
            strings = []
            for length in lengths:
                strings.append(ordered[start:start + length])
                start += length
            score = fsum(_jumper(string) for string in strings)
            if score < minimum:
                best, minimum = strings, score
    return best


def _zone_indices(zones, lengths):
    """Assign whole strings to zones, returning None if a string must span zones.

    Try longer strings first. A failed set of remaining capacities rules out
    every permutation of the same partial packing.
    """
    free = list(map(len, zones))
    divisor = gcd(*set(lengths))
    if min(free) < min(lengths) or any(size % divisor for size in free):
        return None
    order = sorted(range(len(lengths)), key=lengths.__getitem__, reverse=True)
    chosen, failed = [], set()
    start = 0
    while len(chosen) < len(order):
        size = lengths[order[len(chosen)]]
        for zone in range(start, len(free)):
            if free[zone] < size:
                continue
            free[zone] -= size
            if failed and tuple(sorted(free)) in failed:
                free[zone] += size
                continue
            chosen.append(zone)
            start = 0
            break
        else:
            if not chosen:
                return None
            failed.add(tuple(sorted(free)))
            previous = chosen.pop()
            free[previous] += lengths[order[len(chosen)]]
            start = previous + 1
    indices = [[] for _ in zones]
    for index, zone in zip(order, chosen, strict=True):
        indices[zone].append(index)
    return indices


def _zone_strings(groups, lengths):
    """Keep whole strings in a single zone when possible within this orientation."""
    zones = [groups[zone] for zone in sorted(groups)]
    if len(zones) == 1:
        return iter(_shortest_sweep(zones[0], lengths))
    allocation = _zone_indices(zones, lengths)
    if allocation is None:
        modules = [module for zone in zones for module in zone]
        return iter(_shortest_sweep(modules, lengths))
    result = [None] * len(lengths)
    for modules, indices in zip(zones, allocation, strict=True):
        indices.sort()
        strings = _shortest_sweep(modules, [lengths[i] for i in indices])
        for i, string in zip(indices, strings, strict=True):
            result[i] = string
    return iter(result)


def _string_record(row, modules, serial):
    points = tuple(m.point for m in modules)
    zones = tuple(m.zone for m in modules)
    zone = zones[0]
    if any(z != zone for z in zones):
        zone = "+".join(dict.fromkeys(map(str, zones)))
    centroid = tuple(fsum(axis) / len(points) for axis in zip(*points, strict=True))
    inverter = f"INV{row['inverter_idx']}"
    mppt = row["mppt"]
    return dict(
        string_id=f"{inverter}-M{mppt}-S{serial}", inverter_id=inverter, mppt=mppt,
        subarray_id=row["subarray_id"], orientation_id=row["orientation_id"], zone=zone,
        module_ids=tuple(m.id for m in modules), module_count=len(modules),
        module_points=points, module_zones=zones, module_extents=tuple((m.width_m, m.length_m) for m in modules),
        first_module_m=points[0], last_module_m=points[-1], centroid_m=centroid,
        home_run_start_m=min((points[0], points[-1]), key=lambda p: _manhattan(p, centroid)),
        intra_string_jumper_m=_jumper(modules),
    )


def cluster_modules_to_strings(modules, mppt_rows, *, zone_orientation_map=None) -> tuple[dict[str, object], ...]:
    """Partition all modules exactly once, preserving the schedule's tracker order."""
    rows = load_mppt_schedule(mppt_rows)
    totals = Counter()
    for row in rows:
        totals[row["orientation_id"]] += row["module_count"]
    groups = _module_groups(modules, totals, zone_orientation_map)
    lengths = defaultdict(list)
    for row in rows:
        lengths[row["orientation_id"]].extend([row["modules_per_string"]] * row["parallel_strings"])
    strings = {key: _zone_strings(zones, lengths[key]) for key, zones in groups.items()}
    counters = Counter()
    result = []
    for row in rows:
        tracker = row["inverter_idx"], row["mppt"]
        for _ in range(row["parallel_strings"]):
            counters[tracker] += 1
            result.append(_string_record(row, next(strings[row["orientation_id"]]), counters[tracker]))
    return tuple(result)


def _feasible_sites(candidates, count, mode):
    sites = []
    seen = set()
    for site in candidates:
        checks = ("accessible", "ventilated", "maintenance_clearance_ok")
        if any(site.get(key, True) is not True for key in checks):
            continue
        capacity = site.get("max_inverters", count)
        if type(capacity) is not int or capacity < 0:
            raise ValueError("max_inverters must be a nonnegative integer")
        if not capacity or (mode == "centralized" and capacity < count):
            continue
        if not site.get("id") or site["id"] in seen:
            raise ValueError("expected distinct candidate site IDs")
        seen.add(site["id"])
        sites.append(dict(site, point_m=_point(site.get("point_m")), max_inverters=capacity))
    if not sites:
        raise ValueError(f"no feasible {mode} site with sufficient capacity")
    if sum(site["max_inverters"] for site in sites) < count:
        raise ValueError("insufficient total site capacity for the requested inverters")
    return sites


def _exact_assignment(costs, capacities):
    """Enumerate site slots, keeping the cheapest placement per inverter subset.

    Paths with the same occupied inverter set have identical options for all
    remaining slots. At most 2**8 states survive each step.
    """
    count = len(costs)
    states = {0: (0.0, (-1,) * count)}
    for site, capacity in enumerate(capacities):
        for _ in range(min(count, capacity)):
            for mask, (total, chosen) in tuple(states.items()):
                for i, row in enumerate(costs):
                    bit = 1 << i
                    if mask & bit:
                        continue
                    new = mask | bit
                    score = total + row[site]
                    if new not in states or score < states[new][0]:
                        states[new] = score, chosen[:i] + (site,) + chosen[i + 1:]
    return states[(1 << count) - 1][1]


def _greedy_assignment(costs, capacities):
    """Assign the most site-sensitive inverters first and improve by pair swaps."""
    free = list(capacities)
    chosen = [0] * len(costs)
    preferences = [sorted(range(len(row)), key=row.__getitem__) for row in costs]
    regret = [row[order[1]] - row[order[0]] if len(order) > 1 else 0
              for row, order in zip(costs, preferences, strict=True)]
    for i in sorted(range(len(costs)), key=regret.__getitem__, reverse=True):
        site = next(j for j in preferences[i] if free[j])
        free[site] -= 1
        chosen[i] = site
    improved = True
    while improved:
        improved = False
        for i, j in combinations(range(len(costs)), 2):
            a, b = chosen[i], chosen[j]
            if costs[i][b] + costs[j][a] < costs[i][a] + costs[j][b]:
                chosen[i], chosen[j] = b, a
                improved = True
    return chosen


def _placement(costs, sites, mode):
    capacities = [site["max_inverters"] for site in sites]
    if mode == "centralized":
        totals = [fsum(column) for column in zip(*costs, strict=True)]
        return [totals.index(min(totals))] * len(costs)
    if len(costs) <= 8 and len(sites) <= 16:
        return _exact_assignment(costs, capacities)
    return _greedy_assignment(costs, capacities)


def _string_endpoints(string):
    if "first_module_m" in string and "last_module_m" in string:
        first, last = _point(string["first_module_m"]), _point(string["last_module_m"])
        return (first, last) if first != last else (first,)
    return (_point(string.get("home_run_start_m", string.get("centroid_m"))),)


def _dc_routes(endpoints, point, distance):
    means, nearest, starts = [], [], []
    for options in endpoints:
        routes = [(_number(distance(start, point), "DC route length"), start) for start in options]
        means.append(fsum(length for length, _ in routes) / len(routes))
        length, start = min(routes, key=lambda route: route[0])
        nearest.append(length)
        starts.append(start)
    return fsum(means), fsum(nearest), starts


def select_inverter_positions(
    strings, candidate_sites, *, inverter_ids, mode="centralized", route_distance_fn=None,
    pcc_point_m=None, ac_weight=2.5,
) -> dict[str, dict[str, object]]:
    """Minimize routed DC plus weighted AC metres, subject to site capacity.

    Score each string by the mean of its two pole routes. Keep the nearer
    endpoint and its distance for home_run_start_m and dc_route_estimate_m.
    Omit AC cost without a PCC.
    """
    ids = tuple(inverter_ids)
    if not ids or len(set(ids)) != len(ids):
        raise ValueError("expected distinct inverter IDs")
    if mode not in ("centralized", "distributed"):
        raise ValueError("expected centralized or distributed siting")
    sites = _feasible_sites(candidate_sites, len(ids), mode)
    grouped = {inv: [] for inv in ids}
    for string in strings:
        if string["inverter_id"] not in grouped:
            raise ValueError("string assigned to an unknown inverter")
        grouped[string["inverter_id"]].append(string)
    distance = _manhattan if route_distance_fn is None else route_distance_fn
    weight = _number(ac_weight, "ac_weight")
    ac = [0.0] * len(sites)
    if pcc_point_m is not None:
        pcc = _point(pcc_point_m)
        ac = [_number(distance(site["point_m"], pcc), "AC route length") for site in sites]
    dc, costs = [], []
    for circuits in grouped.values():
        endpoints = [_string_endpoints(string) for string in circuits]
        routes = [_dc_routes(endpoints, site["point_m"], distance) for site in sites]
        dc.append(routes)
        costs.append([mean + weight * ac[j] for j, (mean, _, _) in enumerate(routes)])
    chosen = _placement(costs, sites, mode)
    result = {}
    for i, j in enumerate(chosen):
        site = sites[j]
        mean, length, starts = dc[i][j]
        for string, start in zip(grouped[ids[i]], starts, strict=True):
            string["home_run_start_m"] = start
        result[ids[i]] = dict(
            site_id=site["id"], point_m=site["point_m"], site_type=site.get("site_type"),
            verified=site.get("verified", False), dc_route_estimate_m=length,
            dc_pair_mean_estimate_m=mean, ac_route_estimate_m=ac[j],
        )
    return result


# Copper reference ampacities at 30 °C. DC is free-air PV cable, AC is tray XLPE.
DC_AMPACITY_A = {4: 55, 6: 70, 10: 98, 16: 132, 25: 176, 35: 218}
AC_AMPACITY_A = {
    10: 65, 16: 87, 25: 114, 35: 141, 50: 171, 70: 218,
    95: 264, 120: 306, 150: 352, 185: 402, 240: 474, 300: 545,
}
DC_SECTIONS_MM2 = tuple(DC_AMPACITY_A)
AC_SECTIONS_MM2 = tuple(AC_AMPACITY_A)

# Budget assumptions in USD per purchase metre, for one PV conductor or four AC cores.
_DC_PRICES = {4: 0.65, 6: 0.92, 10: 1.45, 16: 2.20, 25: 3.30, 35: 4.50}
_AC_COPPER_PRICES = {
    10: 7.5, 16: 10.5, 25: 15, 35: 20, 50: 27, 70: 36,
    95: 47, 120: 58, 150: 71, 185: 86, 240: 109, 300: 134,
}
_AC_ALUMINIUM_PRICES = {
    10: 4, 16: 5, 25: 6.5, 35: 8, 50: 10.5, 70: 14,
    95: 17.5, 120: 21, 150: 25.5, 185: 30, 240: 38, 300: 47,
}


def _ac_data(material, phases, cores):
    if material not in ("copper", "aluminium") or type(phases) is not int or phases not in (1, 3):
        raise ValueError("AC requires copper or aluminium and one or three phases")
    if cores is None:
        cores = 4 if phases == 3 else 3
    if type(cores) is not int or cores < max(2, phases):
        raise ValueError("insufficient AC cable cores")
    aluminium = material == "aluminium"
    rho = 0.0350 if aluminium else 0.0215
    amps = {s: a * (0.78 if aluminium else 1) for s, a in AC_AMPACITY_A.items()}
    defaults = _AC_ALUMINIUM_PRICES if aluminium else _AC_COPPER_PRICES
    return cores, rho, amps, {s: price * cores / 4 for s, price in defaults.items()}


def _cable_data(kind, material, phases, cores, prices):
    if kind == "dc":
        if material != "copper" or cores not in (None, 2):
            raise ValueError("DC requires two single-core copper conductors")
        cores, rho, amps, rates = 2, 0.0225, DC_AMPACITY_A, _DC_PRICES.copy()
    elif kind == "ac":
        cores, rho, amps, rates = _ac_data(material, phases, cores)
    else:
        raise ValueError("expected dc or ac cable kind")
    for section, price in (prices or {}).items():
        if section not in amps:
            raise ValueError(f"unsupported {kind} cable price section {section}")
        rates[section] = _number(price, "cable price")
    return cores, rho, amps, rates


def _electrical_options(amps, *, minimum, derating, current, voltage, max_drop, rho, length, dc, phases):
    """Use the complete DC loop or a single AC phase conductor for resistance."""
    drop_factor = 1 if dc else (sqrt(3) if phases == 3 else 2)
    loss_factor = 1 if dc else (3 if phases == 3 else 2)
    for runs in range(1, 5):
        for section, base in amps.items():
            ampacity = base * derating
            if section < minimum or 1.25 * current > ampacity * runs:
                continue
            resistance = rho * length / (section * runs)
            drop = drop_factor * current * resistance / voltage * 100
            if drop > max_drop:
                continue
            yield dict(
                section_mm2=section, parallel_runs=runs, base_ampacity_a=base,
                derated_ampacity_a=ampacity, total_ampacity_a=ampacity * runs,
                resistance_mohm=resistance * 1000, voltage_drop_pct=drop,
                power_loss_w=loss_factor * current**2 * resistance, power_loss_pct=drop,
            )


def _circuit_lengths(dc, one_way_m, loop_m):
    """Return equivalent one-way metres and the conductor length used for resistance."""
    if loop_m is not None:
        if one_way_m is not None:
            raise ValueError("pass either one_way_m or loop_m, not both")
        if not dc:
            raise ValueError("loop_m is only valid for DC circuits")
        electrical_m = _number(loop_m, "loop_m")
        return electrical_m / 2, electrical_m
    length = _number(one_way_m, "one_way_m")
    return length, 2 * length if dc else length


def size_circuit_cable(
    *, kind: Literal["dc", "ac"], design_current_a: float, system_voltage_v: float,
    one_way_m: float | None = None, loop_m: float | None = None,
    phases: int = 3, material: str = "copper", cores: int | None = None, slack_factor: float = 1.08,
    max_vdrop_pct: float | None = None, ambient_c: float = 40.0, bundling_factor: float = 0.80,
    annual_equiv_hours: float = 1300.0, energy_price_usd_kwh: float = 0.10, lifetime_pv_factor: float = 10.5,
    cable_prices_usd_m: Mapping[int, float] | None = None, min_section_mm2: int | None = None,
) -> dict[str, object]:
    """Minimize purchase cost plus discounted I²R losses at unity power factor.

    A supplied DC loop includes both poles and jumper extensions. Its half
    is the equivalent one-way length for the pair.
    Resistivity is at 70 °C. Only purchased lengths include slack. The 0.45
    multiplier converts equivalent generation hours to full-current loss hours.
    """
    cores, rho, amps, rates = _cable_data(kind, material, phases, cores, cable_prices_usd_m)
    dc = kind == "dc"
    length, electrical_m = _circuit_lengths(dc, one_way_m, loop_m)
    current = _positive(design_current_a, "design_current_a")
    voltage = _positive(system_voltage_v, "system_voltage_v")
    slack = _number(slack_factor, "slack_factor", 1)
    ambient = _number(ambient_c, "ambient_c", -273.15)
    bundling = _number(bundling_factor, "bundling_factor")
    if not 0 < bundling <= 1:
        raise ValueError("bundling_factor must be in (0, 1]")
    if max_vdrop_pct is None:
        max_vdrop_pct = 2.0 if dc else 1.5
    limit = _number(max_vdrop_pct, "max_vdrop_pct")
    minimum = 0 if min_section_mm2 is None else _positive_int(min_section_mm2, "min_section_mm2")
    temperature_factor = sqrt(max(0.1, (90 - ambient) / 60))
    loss_hours = 0.45 * _number(annual_equiv_hours, "annual_equiv_hours")
    tariff = _number(energy_price_usd_kwh, "energy_price_usd_kwh")
    pv_factor = _number(lifetime_pv_factor, "lifetime_pv_factor")
    options = _electrical_options(
        amps, minimum=minimum, derating=temperature_factor * bundling, current=current,
        voltage=voltage, max_drop=limit, rho=rho, length=electrical_m, dc=dc, phases=phases,
    )
    best = None
    for option in options:
        runs = option["parallel_runs"]
        purchase = electrical_m * runs * slack
        rate = rates[option["section_mm2"]]
        capex = purchase * rate
        annual_kwh = option["power_loss_w"] / 1000 * loss_hours
        loss_cost = annual_kwh * tariff * pv_factor
        score = capex + loss_cost
        if best is None or score < best["economic_score_usd"]:
            best = dict(
                **option, conductor_multiplier=2 if dc else runs, purchase_m=purchase,
                total_core_m=purchase if dc else purchase * cores, unit_price_usd_m=rate,
                cable_capex_usd=capex, estimated_annual_loss_kwh=annual_kwh,
                estimated_lifetime_loss_usd=loss_cost, economic_score_usd=score,
            )
    if best is None:
        raise ValueError(f"no feasible {kind} section meets ampacity and voltage drop with up to four runs")
    circuit = dict(
        kind=kind, material=material, phases=None if dc else phases, cores=cores,
        one_way_m=length, loop_m=electrical_m if dc else None, slack_factor=slack,
        design_current_a=current, required_ampacity_a=1.25 * current, system_voltage_v=voltage,
        resistivity_ohm_mm2_m=rho, ambient_c=ambient, temperature_factor=temperature_factor,
        bundling_factor=bundling, max_vdrop_pct=limit,
    )
    return circuit | best


def _native_ac(circuits):
    by_inverter = {}
    for circuit in circuits:
        if circuit.get("kind", "ac") != "ac":
            raise ValueError("expected an AC inverter circuit")
        inverter = circuit["inverter_id"]
        if not inverter or inverter in by_inverter:
            raise ValueError("expected one AC cable specification per inverter")
        material = circuit["material"]
        section = _positive_int(circuit["section_mm2"], "section_mm2")
        runs = _positive_int(circuit["parallel_runs"], "parallel_runs")
        if material not in ("copper", "aluminium") or section not in AC_SECTIONS_MM2 or runs > 4:
            raise ValueError("invalid AC cable specification")
        raw_len = _number(circuit["one_way_m"], "one_way_m")
        by_inverter[inverter] = dict(
            inverter_id=inverter, length_m=max(0.1, round(raw_len, 1)),
            material=material, section_mm2=section, parallel_runs=runs,
        )
    return list(by_inverter.values())


def aggregate_native_wiring(
    string_circuits, ac_circuits, *, pan_vmp_v: float, pan_imp_a: float,
) -> dict[str, object]:
    """Map sized circuits once. Loss fractions describe the same DC resistance.

    Each string supplies resistance_mohm for both polarities and all runs.
    Equating sum(I_mp² R_string) to (N I_mp)² R_eq preserves the STC loss
    even for unequal routes. AC lengths exclude slack and parallel multipliers.
    An explicit feeder uses positive tenths of a metre as required by CableSpec.
    """
    vmp = _positive(pan_vmp_v, "pan_vmp_v")
    imp = _positive(pan_imp_a, "pan_imp_a")
    counts, seen = {}, set()
    groups = defaultdict(list)
    for circuit in string_circuits:
        if circuit.get("kind", "dc") != "dc":
            raise ValueError("expected a DC string circuit")
        key = circuit["subarray_id"]
        if type(key) not in (int, str) or not str(key).strip():
            raise ValueError("expected an integer or string subarray_id")
        size = _positive_int(circuit["module_count"], "module_count")
        if counts.setdefault(key, size) != size:
            raise ValueError(f"unequal string module counts in subarray {key}")
        if "string_id" in circuit:
            if circuit["string_id"] in seen:
                raise ValueError("duplicate DC string circuit")
            seen.add(circuit["string_id"])
        groups[key].append(_number(circuit["resistance_mohm"], "resistance_mohm"))
    if len(set(map(str, groups))) != len(groups):
        raise ValueError("ambiguous numeric and text subarray IDs")
    dc, warnings = {}, []
    for key, resistances in groups.items():
        n = len(resistances)
        equivalent = fsum(resistances) / n**2
        reference = counts[key] * vmp / (n * imp) * 1000
        fraction = equivalent / reference
        dc[key] = round(equivalent, 3), round(fraction, 6)
        if fraction > 0.025:
            warnings.append(f"Subarray {key} DC wiring loss at STC is {fraction:.3%}, above 2.5%")
    return dict(
        dc_by_subarray_mohm=dc, ac_by_inverter=_native_ac(ac_circuits),
        single_deduction_verified=True, warnings=warnings,
    )
