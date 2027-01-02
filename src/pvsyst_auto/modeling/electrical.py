"""Digest-bound silicon module qualification and physical DC input allocation."""

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from decimal import Decimal
import math
import re

from pvsyst_auto import domain
from pvsyst_auto.domain import (
    FIELD_SPECS, Finding, InstalledWiring, Inverter, NativeComponentSnapshot, ProjectSpec, require,
)


_REFERENCE_POINTS = ((1000, 25), (200, 25), (500, 25), (1000, 0), (1000, 50), (1000, 70))
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?")


def _fields(component, *, converter=False):
    """Keep native object ownership; a nested commercial field is not an electrical rating."""
    roots = {"pvmodule", "module", "tpvmodule"} if component.kind == "PAN" else {
        "pvginverter", "inverter", "tgridinverter",
    }
    values = defaultdict(list)
    owners = set()
    paths = {("converter",), ("tconverter",)} if converter else {()}
    for field in component.fields:
        path = tuple(part.casefold() for part in field.path)
        if path and path[0] in roots:
            path = path[1:]
        if path not in paths:
            continue
        owners.add(field.path)
        values[field.key.casefold()].append(field.raw.strip())
    require(len(owners) <= 1, "ambiguous electrical object; cite a single component")
    return values


def _number(fields, key, *aliases, optional=False):
    tokens = [token for name in (key, *aliases) for token in fields.get(name.casefold(), ())]
    if not tokens and optional:
        return None
    require(len(tokens) == 1, f"missing or ambiguous {key}; supply one native rating")
    require(_NUMBER.fullmatch(tokens[0]), f"invalid {key} numeric rating or unit")
    value = float(tokens[0])
    require(math.isfinite(value), f"nonfinite {key}")
    return value


def _current(fields, key, summary, *aliases):
    raw = _number(fields, key, *aliases, optional=True)
    if raw is None:
        require(summary is not None, f"missing module {key} in A")
        return summary
    require(summary is None or summary == raw, f"contradictory module {key}")
    return raw


@dataclass(frozen=True, slots=True)
class _Diode:
    isc: float
    voc: float
    imp: float
    vmp: float
    cells: int
    series: float
    shunt: float
    rp_zero: float
    rp_exp: float
    mu_isc: float
    mu_gamma: float
    gamma: float | None


def _parameters(pan, fields):
    require(fields.get("technol") in (["mtSiMono"], ["mtSiPoly"]),
            "require a declared silicon PAN; do not substitute silicon for another technology")
    require(_number(fields, "GRef") == 1000 and _number(fields, "TRef") == 25,
            "require STC reference 1000 W/m2 and 25 degC")
    cells = _number(fields, "NCelS")
    require(cells.is_integer() and 1 <= cells <= 500, "invalid series cell count NCelS")
    params = _Diode(
        _current(fields, "ISC", pan.short_circuit_current_a), _number(fields, "Voc"),
        _current(fields, "Imp", pan.operating_current_a, "Impp"), _number(fields, "Vmp", "Vmpp"),
        int(cells), _number(fields, "RSerie"), _number(fields, "RShunt"),
        _number(fields, "Rp_0"), _number(fields, "Rp_Exp"),
        _number(fields, "MuISC") / 1000, _number(fields, "muGamma"), _number(fields, "Gamma", optional=True),
    )
    require(0 < params.imp < params.isc and 0 < params.vmp < params.voc, "invalid PAN STC IV points")
    require(params.series >= 0 and 0 < params.shunt <= params.rp_zero, "invalid PAN resistances")
    require(0 <= params.rp_exp <= 20, "invalid Rp_Exp")
    return params


def _saturation(params, gamma):
    thermal = gamma * params.cells * 1.380649e-23 * 298.15 / 1.602176634e-19
    numerator = params.isc * (1 + params.series / params.shunt) - params.voc / params.shunt
    denominator = (math.exp(min(700, params.voc / thermal))
                   - math.exp(min(700, params.isc * params.series / thermal)))
    require(denominator > 0 and numerator > 0, "inconsistent PAN saturation current")
    return numerator / denominator


def _solve(params, points):
    from pvsyst_auto.native.kernel import (
        evaluate_single_diode_matrix_rs, simulate_single_diode_pmp_rs, solve_pan_stc_mpp_rs,
    )

    solved = solve_pan_stc_mpp_rs(params.isc, params.voc, params.imp, params.vmp,
                                  params.cells, params.series, params.shunt)
    require(solved is not None and all(math.isfinite(value) and value > 0 for value in solved),
            "PAN STC single-diode fit failed; qualify the IV points and resistances")
    voltage, current, fitted_gamma = solved
    gamma = fitted_gamma if params.gamma is None else params.gamma
    require(0.4 <= gamma <= 3.5, "invalid PAN Gamma")
    point = simulate_single_diode_pmp_rs(
        1000, 25, params.voc, params.isc, params.cells, gamma, params.mu_gamma,
        params.series, params.shunt, params.rp_zero, params.rp_exp,
        _saturation(params, gamma), params.mu_isc,
    )
    matrix = evaluate_single_diode_matrix_rs(
        params.isc, params.voc, params.series, params.shunt, gamma, params.mu_isc,
        params.mu_gamma, params.cells, points, params.rp_zero, params.rp_exp,
    )
    require(len(matrix) == len(points),
            f"incomplete single-diode matrix: received {len(matrix)} rows for {len(points)} requested "
            f"irradiances and cell temperatures (W/m2, degC): {points}")
    _validate_matrix(matrix, point)
    require(abs(point[0] / (voltage * current) - 1) <= 0.01, "PAN Gamma contradicts STC fit")
    return matrix


def _validate_matrix(matrix, point):
    for row in matrix:
        require(len(row) == 5 and all(math.isfinite(value) and value > 0 for value in row),
                "nonphysical single-diode matrix")
        power, volts, amps, voc, isc = row
        require(volts < voc and amps < isc and math.isclose(power, volts * amps),
                "inconsistent matrix IV point")
    require(all(math.isclose(actual, expected, rel_tol=1e-5) for actual, expected in
                zip(point, matrix[0][:3], strict=True)), "single-diode STC evaluations disagree")
    stc, low, middle, cold, warm, hot = matrix[:len(_REFERENCE_POINTS)]
    require(low[0] < middle[0] < stc[0] and cold[0] > stc[0] > warm[0] > hot[0],
            "nonphysical irradiance or temperature response")


@dataclass(frozen=True, slots=True)
class _Module:
    vmp_min: float
    vmp_max: float
    voc: float
    imp: float
    isc: float
    max_voltage: float | None
    matrix: tuple[tuple[float, ...], ...]
    extremes: tuple[tuple[float, tuple[float, ...]], ...]
    mu_voc_mv: float | None
    concurrent: tuple[tuple[float, tuple[float, ...]], ...]


def _certificates(ledger, snapshots):
    certificates = defaultdict(dict)
    ranges = {}
    citations = defaultdict(set)
    resolved = set(ledger.resolved_ids)
    for fact in ledger.facts:
        spec = FIELD_SPECS[fact.field]
        if fact.field not in domain.COMPONENT_RATING_FIELDS or fact.field == "equipment" or fact.fact_id not in resolved:
            continue
        if fact.scope == "module" and fact.condition == "operating":
            continue
        field = "total_terminals" if fact.scope == "inverter" and fact.field == "terminal_count" else fact.field
        for key in _certificate_targets(fact, ledger.scope, snapshots):
            value = fact.normalized
            low, high = ranges.get((key, field), (value, value))
            low, high = min(low, value), max(high, value)
            require(Decimal(str(high)) - Decimal(str(low)) <= Decimal(str(spec.tolerance)),
                    f"conflicting certificate {field} for {key[1]}")
            ranges[key, field] = low, high
            certificates[key][field] = low
            citations[key].add(fact.fact_id)
    return certificates, citations


def _certificate_targets(fact, scope, snapshots):
    kind = "PAN" if fact.scope == "module" else "OND"
    targets = {(kind, model) for model in (fact.applicability, fact.model_column)
               if (kind, model) in snapshots}
    require(len(targets) <= 1, "ambiguous component certificate model")
    if targets:
        yield from targets
    elif (fact.field in ("cell_min_temperature", "cell_max_temperature") and fact.applicability == scope
          and fact.model_column in ("project", "survey", fact.field, scope)):
        yield from (key for key in snapshots if key[0] == "PAN")


def _temperature_points(certificate):
    low = certificate.get("cell_min_temperature")
    high = certificate.get("cell_max_temperature")
    if low is not None and high is not None:
        require(low <= high, "supply ordered minimum and maximum cell temperatures")
    return tuple((1000, value) for value in dict.fromkeys((low, high)) if value is not None)


def _temperature_coverage(modules, certificates):
    if not any(module.extremes for module in modules.values()):
        return "STC and reference matrix only; verify site temperature and irradiance extremes"
    missing = [f"{model} {label}" for model in sorted(modules)
               for key, label in (("cell_min_temperature", "minimum"), ("cell_max_temperature", "maximum"))
               if key not in certificates["PAN", model]]
    coverage = "Declared cell temperatures checked at 1000 W/m2; verify site irradiance extremes"
    if missing:
        coverage += "; supply missing design cell temperature: " + ", ".join(missing)
    return coverage


def _module(pan, certificate, concurrent=()):
    fields = _fields(pan)
    params = _parameters(pan, fields)
    limits = [_number(fields, name) for name in ("VMaxIEC", "VMaxUL") if name.casefold() in fields]
    require(all(limit > 0 for limit in limits), "invalid module system voltage rating")
    extremes = _temperature_points(certificate)
    samples = tuple(dict.fromkeys((*extremes, *concurrent)))
    points = _REFERENCE_POINTS + tuple(point for point in samples if point not in _REFERENCE_POINTS)
    matrix = _solve(params, points)
    power, voltage, current, voc, isc = matrix[0]
    require(math.isclose(params.voc, voc, rel_tol=1e-5) and math.isclose(params.isc, isc, rel_tol=1e-5),
            "STC matrix contradicts PAN open or short circuit")
    nominal = _number(fields, "PNom")
    declared = {"rated_power": nominal, "operating_current": params.imp, "short_circuit_current": params.isc,
                "operating_voltage": params.vmp, "open_circuit_voltage": params.voc}
    for field, value in declared.items():
        require(abs(certificate.get(field, value) - value) <= FIELD_SPECS[field].tolerance,
                f"certificate {field} contradicts PAN {pan.model}")
    require(nominal > 0 and all(abs(value - nominal) <= 0.01 * nominal for value in (power, params.vmp * params.imp)),
            "PAN nominal and STC power differ by more than 1 percent")
    return _Module(min(params.vmp, voltage), max(params.vmp, voltage), params.voc,
                   max(params.imp, current), params.isc, min(limits, default=None), tuple(matrix[:len(_REFERENCE_POINTS)]),
                   tuple((point[1], matrix[points.index(point)]) for point in extremes),
                   _number(fields, "muVocSpec", optional=True),
                   tuple((point[1], matrix[points.index(point)]) for point in samples))


@dataclass(frozen=True, slots=True)
class _Limits:
    terminals: int
    operating: float
    short_circuit: float
    minimum: float
    maximum: float
    absolute: float
    total_operating: float | None
    terminal_current: float | None
    terminal_short: float | None
    per_mppt: tuple[tuple[int, float, float], ...] = ()


def _limits_for_mppt(limits, mppt):
    if not limits.per_mppt:
        return limits
    terminals, operating, short = limits.per_mppt[mppt - 1]
    return replace(limits, terminals=terminals, operating=operating, short_circuit=short, per_mppt=())


def _uniform_rating(fields, prefix):
    main = _number(fields, prefix + "Main", optional=True)
    secondary = _number(fields, prefix + "Sec", optional=True)
    for value in (main, secondary):
        if value is not None:
            require(value >= 0, f"invalid OND {prefix} rating")
            if prefix in ("NbInputs", "NbMPPT"):
                require(value > 0 and value.is_integer(), f"invalid OND {prefix} count")
    if secondary:
        require(main == secondary, f"asymmetric {prefix} ratings; require explicit per-tracker mapping")
    return main or None


def _terminals(ond, root):
    total = _number(root, "NbInputs", optional=True)
    if total is not None:
        require(total > 0 and total.is_integer(), "invalid OND NbInputs total input count")
        require(int(total) % ond.mppt_count == 0, "OND NbInputs total is not divisible by NbMPPT")
        require(ond.terminals_per_mppt == int(total) // ond.mppt_count,
                "OND per-MPPT terminals disagree with total NbInputs")
    require(ond.terminals_per_mppt is not None, "missing OND terminals per MPPT")
    return ond.terminals_per_mppt


def _check_pair(fields, expected, *names, fallback=None):
    main = _number(fields, *(key + "Main" for key in names), optional=True)
    secondary = _number(fields, *(key + "Sec" for key in names), optional=True)
    if main is None:
        require(secondary is None, f"unpaired OND {names[0]}Sec")
        main = fallback
    require(expected == (main, main if secondary is None else secondary),
            f"contradictory OND {names[0]} main or secondary rating")


def _paired_ratings(ond, fields):
    require(ond.mppt_count == 2, "main and secondary ratings require two MPPTs")
    terminals, operating, short = zip(*ond.mppt_limits, strict=True)
    total = _number(fields, "NbInputs", optional=True)
    require(total is None or total == sum(terminals), "OND NbInputs disagrees with main and secondary counts")
    uniform = terminals[0] if terminals[0] == terminals[1] else None
    require(ond.terminals_per_mppt == uniform, "contradictory OND NbInputs summary")
    _check_pair(fields, terminals, "NbInputs", fallback=total / 2 if total else None)
    _check_pair(fields, operating, "IMax", "IMaxDC", "IDCMax")
    _check_pair(fields, short, "IscMax", fallback=_number(fields, "IscMax", "I_sc", optional=True))
    for key in ("NbMPPT", "PNom", "PMax"):
        _uniform_rating(fields, key)
    require(ond.operating_current_a <= min(operating) and ond.short_circuit_current_a <= min(short),
            "OND summary exceeds MPPT ratings")
    return min(terminals), ond.operating_current_a, ond.short_circuit_current_a, ond.mppt_limits


def _port_ratings(ond, converter):
    require(ond.mppt_count is not None, "missing OND MPPT count")
    root = _fields(ond)
    declared_terminals = None if ond.mppt_limits else _terminals(ond, root)
    require(ond.operating_current_a is not None and ond.operating_current_a > 0,
            "provide a positive per-MPPT operating current limit in A")
    if ond.short_circuit_current_a is None and ("iscmaxsec" in root or "iscmaxsec" in converter):
        raise ValueError("provide per-MPPT operating currents (IMaxMain/IMaxSec) for asymmetric short-circuit ratings")
    require(ond.short_circuit_current_a is not None and ond.short_circuit_current_a > 0,
            "provide a positive per-MPPT short-circuit current limit in A")
    require(ond.short_circuit_current_a >= ond.operating_current_a,
            "OND short-circuit rating must cover the operating rating")
    declared = _number(root, "NbMPPT", optional=True)
    require(declared is None or declared == ond.mppt_count, "contradictory OND MPPT count")
    has_total = "nbinputs" in root
    for key, tokens in converter.items():
        root[key].extend(tokens)
    if ond.mppt_limits:
        return _paired_ratings(ond, root)
    ratings = {key: _uniform_rating(root, key) for key in (
        "NbInputs", "NbMPPT", "IscMax", "IMax", "IMaxDC", "IDCMax", "PNom", "PMax",
    )}
    if has_total and ratings["NbInputs"] is not None:
        require(ratings["NbInputs"] == declared_terminals, "OND NbInputs disagrees with port ratings")
    terminals = min(declared_terminals, int(ratings["NbInputs"] or declared_terminals))
    operating = min([ond.operating_current_a] + [ratings[key] for key in ("IMax", "IMaxDC", "IDCMax") if ratings[key]])
    short = min(ond.short_circuit_current_a, ratings["IscMax"] or ond.short_circuit_current_a)
    require(short >= operating, "inconsistent OND per-MPPT current limits")
    return terminals, operating, short, ()


def _certified_ports(ports, operating, short, certificate):
    # Summaries are the smaller native ratings unless a study supplied tighter limits.
    op_cap = certificate.get("operating_current", math.inf)
    sc_cap = certificate.get("short_circuit_current", math.inf)
    if operating < min(op for _, op, _ in ports):
        op_cap = min(op_cap, operating)
    if short < min(sc for _, _, sc in ports):
        sc_cap = min(sc_cap, short)
    result = tuple((n, min(op, op_cap), min(sc, sc_cap)) for n, op, sc in ports)
    require(all(sc >= op for _, op, sc in result), "merged short-circuit rating must cover the operating rating")
    return result


def _limits(ond, certificate):
    fields = _fields(ond, converter=True)
    terminals, operating, short, ports = _port_ratings(ond, fields)
    require("modeoper" not in fields or fields["modeoper"] == ["MPPT"], "require an MPPT converter")
    minimum = _number(fields, "VMppMin")
    maximum = _number(fields, "VMPPMax")
    absolute = _number(fields, "VAbsMax")
    require(0 < minimum < maximum <= absolute, "invalid converter MPPT voltage window")
    total = _number(fields, "IDCMax", optional=True)
    alternate = _number(fields, "IMaxDC", optional=True)
    require(total is None or total >= 0, "provide a valid converter operating current rating")
    require(alternate is None or alternate > 0, "provide a valid IMaxDC rating")
    require(not total or alternate is None or total == alternate, "contradictory converter current ratings")
    total_terminals = sum(n for n, _, _ in ports) if ports else terminals * ond.mppt_count
    counts = {"mppt_count": ond.mppt_count, "terminal_count": ond.terminals_per_mppt if ports else terminals,
              "total_terminals": total_terminals}
    for field, count in counts.items():
        require(certificate.get(field, count) == count, f"certificate {field} contradicts OND {ond.model}")
    minimum = max(minimum, certificate.get("mppt_min_voltage", minimum))
    maximum = min(maximum, certificate.get("mppt_max_voltage", maximum))
    absolute = min(absolute, certificate.get("absolute_voltage", absolute))
    require(minimum < min(maximum, absolute), "no common certified voltage window")
    if ports:
        ports = _certified_ports(ports, operating, short, certificate)
    operating = min(operating, certificate.get("operating_current", operating))
    short = min(short, certificate.get("short_circuit_current", short))
    require(short >= operating, "merged short-circuit rating must cover the operating rating")
    if "terminal_current" in certificate and "terminal_short_circuit" in certificate:
        require(certificate["terminal_short_circuit"] >= certificate["terminal_current"],
                "terminal short-circuit rating must cover the operating rating")
    return _Limits(terminals, operating, short, minimum, maximum, absolute, total or alternate,
                   certificate.get("terminal_current"), certificate.get("terminal_short_circuit"), ports)


def _bind(spec, components):
    require(type(components) is tuple and all(type(item) is NativeComponentSnapshot for item in components),
            "provide native component snapshots")
    snapshots = {(item.kind, item.model): item for item in components}
    require(len(snapshots) == len(components), "duplicate component snapshot")
    require(len(components) == len(spec.equipment), "supply exactly the specified PAN and OND inventory")
    evidence = {}
    for equipment in spec.equipment:
        key = ("PAN" if equipment.kind == "module" else "OND", equipment.model)
        require(key in snapshots and snapshots[key].sha256 == equipment.sha256,
                "component model or digest mismatch; decode the specified equipment")
        evidence[key] = equipment.fact_id
    return snapshots, evidence


def ac_rating(inverter):
    power = _number(_fields(inverter, converter=True), "PMaxOUT")
    require(power > 0, f"{inverter.model}: supply a positive AC inverter rating in kW")
    return Decimal(str(power))


def port_orientation(plane, mount, face):
    """A single mixed Dome can put opposing strings on one physical input."""
    if mount.dome:
        return plane.plane_id, face if mount.dome.wiring == "dual_mppt" else None
    if mount.tracking:
        return mount.tracking
    return plane.tilt_deg, plane.azimuth_deg % 360


def _plant_ports(spec, physical, snapshots):
    """Recheck saved bindings, including the string boundary between paired Dome faces."""
    plant = spec.intent.plant
    mounts = {m.plane_id: m for m in plant.mounts}
    planes = {p.plane_id: p for p in spec.planes}
    strings = {s.string_id: s for s in spec.wiring.topology.strings}
    for model in {a.inverter_model for a in plant.arrays}:
        ac_rating(snapshots["OND", model])
    counts = Counter()
    for table in plant.tables:
        counts[table.array_id, table.orientation_id] += table.rows * table.columns
    ports = {}
    for array in plant.arrays:
        plane = planes[array.plane_id]
        mount = mounts[array.plane_id]
        orientations = iter(array.orientation_ids)
        orientation = next(orientations)
        for key in array.string_ids:
            run = strings[key]
            device = physical.get(run.inverter_id)
            require(device and device.model == array.inverter_model,
                    f"{run.inverter_id}: physical inverter model mismatch")
            if not counts[array.id, orientation]:
                orientation = next(orientations)
            counts[array.id, orientation] -= run.module_count
            require(counts[array.id, orientation] >= 0, "a string crosses array orientations")
            direction = port_orientation(plane, mount, orientation)
            port = run.inverter_id, run.mppt
            require(ports.setdefault(port, direction) == direction, f"incompatible orientations on MPPT {port}")


def _allocation(spec, inverters, snapshots):
    require(type(inverters) is tuple and all(type(item) is Inverter for item in inverters),
            "provide physical inverter inventory")
    physical = {item.inverter_id: item for item in inverters}
    require(len(physical) == len(inverters), "duplicate physical inverter")
    if isinstance(spec.intent, domain.DetailedIntent):
        _plant_ports(spec, physical, snapshots)
    for inverter in inverters:
        ond = snapshots.get(("OND", inverter.model))
        require(ond is not None, "unknown inverter model")
        require(inverter.mppt_count == ond.mppt_count, "physical MPPT count must match OND")
    counts = Counter()
    groups = defaultdict(list)
    for string in spec.wiring.topology.strings:
        require(("PAN", string.module_model) in snapshots, "unknown module model")
        inverter = physical.get(string.inverter_id)
        require(inverter is not None, "unknown physical inverter")
        require(string.mppt <= inverter.mppt_count, "unknown MPPT on physical inverter")
        counts[string.plane_id] += string.module_count
        groups[inverter.inverter_id, string.mppt].append(string)
    require({key[0] for key in groups} == physical.keys(), "unassigned physical inverter")
    require(counts.keys() == {plane.plane_id for plane in spec.planes}, "unknown or unassigned plane")
    require(all(counts[plane.plane_id] <= plane.module_capacity for plane in spec.planes),
            "string inventory exceeds plane capacity")
    require(counts.total() == spec.intent.module_count, "module total differs from cited project quantity")
    return physical, groups


def _quantity(value):
    return format(Decimal(str(value)).normalize(), "f")


def _thermal_violations(model, module, count, limits, ceiling):
    bound = "VAbsMax" if ceiling == limits.absolute else "module system voltage"
    for temperature, point in module.extremes:
        basis = f"{model} at {_quantity(temperature)} degC, 1000 W/m2"
        vmp, voc = count * point[1], count * point[3]
        if not limits.minimum <= vmp <= limits.maximum or voc > ceiling:
            yield (f"{basis}, single-diode: Vmp {count} x {point[1]} = {vmp} V "
                   f"(MPPT range {_quantity(limits.minimum)}..{_quantity(limits.maximum)} V), "
                   f"Voc {count} x {point[3]} = {voc} V ({bound} {_quantity(ceiling)} V)")
        if module.mu_voc_mv is not None:
            slope = Decimal(str(module.mu_voc_mv)) / 1000
            linear = count * (Decimal(str(module.voc)) + slope * (Decimal(str(temperature)) - 25))
            if linear > Decimal(str(ceiling)):
                yield (f"{basis}, PAN muVocSpec {module.mu_voc_mv} mV/degC: Voc = "
                       f"{count} x ({module.voc} + ({slope}) x ({_quantity(temperature)} - 25)) = {_quantity(linear)} V "
                       f"> {bound} {_quantity(ceiling)} V")


def _series_findings(subject, types, modules, limits, evidence):
    findings = []
    for model, count in sorted(types):
        module = modules[model]
        ceiling = min(limits.absolute, module.max_voltage) if module.max_voltage else limits.absolute
        lower = math.ceil(limits.minimum / module.vmp_min)
        upper = math.floor(min(limits.maximum / module.vmp_max, ceiling / module.voc))
        if not lower <= count <= upper:
            detail = (f"{model} series count {count} violates STC MPPT or absolute voltage range {lower}..{upper}: "
                      f"Vmp {count} x {module.vmp_min}..{module.vmp_max} = "
                      f"{count * module.vmp_min}..{count * module.vmp_max} V "
                      f"(MPPT {_quantity(limits.minimum)}..{_quantity(limits.maximum)} V), "
                      f"Voc {count} x {module.voc} = {count * module.voc} V (VAbsMax {_quantity(limits.absolute)} V, "
                      f"effective ceiling {_quantity(ceiling)} V)")
            findings.append(Finding("hard_infeasible", subject, evidence, detail))
        elif any(not limits.minimum <= row[1] * count <= limits.maximum or row[3] * count > ceiling
                 for row in module.matrix[1:]):
            findings.append(Finding("review", subject, evidence, "reference matrix voltage outside window"))
        if module.max_voltage is None:
            findings.append(Finding("review", subject, evidence, f"verify {model} system voltage rating"))
        findings.extend(Finding("hard_infeasible", subject, evidence, detail)
                        for detail in _thermal_violations(model, module, count, limits, ceiling))
    return findings


def _terminal_findings(subject, strings, modules, limits, evidence):
    for string in strings:
        module = modules[string.module_model]
        checks = (("operating", module.imp, 2, limits.terminal_current),
                  ("short-circuit", module.isc, 4, limits.terminal_short))
        for name, nominal, index, rating in checks:
            samples = [(point[index], f"{_quantity(temperature)} degC") for temperature, point in module.extremes]
            current, basis = max([(nominal, "STC"), *samples])
            if rating is not None and current > rating:
                detail = (f"{string.string_id} at {basis}, 1000 W/m2: terminal {name} current "
                          f"{current} A exceeds {_quantity(rating)} A")
                yield Finding("hard_infeasible", subject, evidence, detail)


def _qualified_modules(snapshots, certificates, groups):
    """Evaluate each PAN once, including every other endpoint on its physical inverter."""
    connected = defaultdict(set)
    for (inverter, _), strings in groups.items():
        connected[inverter].update(item.module_model for item in strings)
    samples = defaultdict(set)
    for models in connected.values():
        points = {point for model in models for point in _temperature_points(certificates["PAN", model])}
        for model in models:
            samples[model].update(points)
    return {model: _module(item, certificates[kind, model], sorted(samples[model]))
            for (kind, model), item in snapshots.items() if kind == "PAN"}


def _concurrent_currents(strings, modules):
    connected = [modules[string.module_model] for string in strings]
    points = [dict(module.concurrent) for module in connected]
    for temperature in sorted({t for module in connected for t, _ in module.extremes}):
        operating = math.fsum(rows[temperature][2] for rows in points)
        short = math.fsum(rows[temperature][4] for rows in points)
        yield temperature, operating, short


def _tracker_findings(subject, strings, modules, planes, limits, evidence):
    types = {(item.module_model, item.module_count) for item in strings}
    orientations = {(planes[item.plane_id].tilt_deg, planes[item.plane_id].azimuth_deg % 360)
                    for item in strings}
    currents = tuple(modules[item.module_model].imp for item in strings)
    shorts = tuple(modules[item.module_model].isc for item in strings)
    operating, short = math.fsum(currents), math.fsum(shorts)
    checks = (
        (len(types) > 1, "incompatible parallel string lengths or module models"),
        (len(strings) > limits.terminals, "terminal count exceeded"),
        (operating > limits.operating, f"STC operating current sum{currents} = {operating} A exceeds {_quantity(limits.operating)} A"),
        (short > limits.short_circuit, f"STC short-circuit current sum{shorts} = {short} A exceeds {_quantity(limits.short_circuit)} A"),
    )
    findings = [Finding("hard_infeasible", subject, evidence, detail) for failed, detail in checks if failed]
    findings.extend(_terminal_findings(subject, strings, modules, limits, evidence))
    for temperature, amps, isc in _concurrent_currents(strings, modules):
        if amps > limits.operating or isc > limits.short_circuit:
            detail = (f"At {_quantity(temperature)} degC, 1000 W/m2 sum of {len(strings)} strings: "
                      f"concurrent operating current {amps} A (max {_quantity(limits.operating)} A), "
                      f"short-circuit {isc} A (max {_quantity(limits.short_circuit)} A)")
            findings.append(Finding("hard_infeasible", subject, evidence, detail))
    if len(orientations) > 1:
        findings.append(Finding("review", subject, evidence, "mixed orientations share one tracker"))
    findings.extend(_series_findings(subject, types, modules, limits, evidence))
    matrices = [modules[item.module_model].matrix[1:] for item in strings]
    for rows in zip(*matrices, strict=True):
        if (math.fsum(row[2] for row in rows) > limits.operating
                or math.fsum(row[4] for row in rows) > limits.short_circuit):
            findings.append(Finding("review", subject, evidence, "reference matrix exceeds tracker current limit"))
            break
    if not any(item.status == "hard_infeasible" for item in findings):
        detail = f"STC: {len(strings)} strings, operating {operating:.6g} A, short-circuit {short:.6g} A"
        findings.append(Finding("pass", subject, evidence, detail))
    return findings, operating


def validate_electrical(
    spec: ProjectSpec, inverters: tuple[Inverter, ...], *, components: tuple[NativeComponentSnapshot, ...],
) -> tuple[Finding, ...]:
    """Check the actual string assignments. Reference points are not site design extremes."""
    require(type(spec) is ProjectSpec, "provide a cited project specification")
    snapshots, citations = _bind(spec, components)
    physical, groups = _allocation(spec, inverters, snapshots)
    certificates, proof = _certificates(spec.ledger, snapshots)
    limits = {model: _limits(item, certificates[kind, model]) for (kind, model), item in snapshots.items() if kind == "OND"}
    modules = _qualified_modules(snapshots, certificates, groups)
    planes = {plane.plane_id: plane for plane in spec.planes}
    wiring = spec.wiring
    register = wiring.supporting_fact_ids if type(wiring) is InstalledWiring else ()
    totals = defaultdict(list)
    evidence = defaultdict(set)
    findings = []
    for (inverter_id, mppt), strings in sorted(groups.items()):
        model = physical[inverter_id].model
        refs = {citations["OND", model], *register, *proof["OND", model]}
        refs.update(citations["PAN", item.module_model] for item in strings)
        for item in strings:
            refs.update(proof["PAN", item.module_model])
        refs.update(planes[item.plane_id].geometry_fact_id for item in strings)
        evidence[inverter_id].update(refs)
        port = _limits_for_mppt(limits[model], mppt)
        results, operating = _tracker_findings(f"{inverter_id}:MPPT:{mppt}", strings, modules,
                                               planes, port, tuple(sorted(refs)))
        totals[inverter_id].append(operating)
        findings.extend(results)
    for inverter_id, currents in totals.items():
        maximum = limits[physical[inverter_id].model].total_operating
        if maximum is None:
            findings.append(Finding("review", inverter_id, tuple(sorted(evidence[inverter_id])),
                                    "verify the undeclared converter total operating current rating"))
        elif math.fsum(currents) > maximum:
            findings.append(Finding("hard_infeasible", inverter_id, tuple(sorted(evidence[inverter_id])),
                                    f"STC converter total operating current sum{tuple(currents)} = "
                                    f"{math.fsum(currents)} A exceeds {_quantity(maximum)} A"))
        if maximum is not None:
            connected = [item for item in wiring.topology.strings if item.inverter_id == inverter_id]
            for temperature, amps, short in _concurrent_currents(connected, modules):
                if amps > maximum:
                    detail = (f"At {_quantity(temperature)} degC, 1000 W/m2 sum of {len(connected)} strings: "
                              f"converter total operating current {amps} A exceeds {_quantity(maximum)} A")
                    findings.append(Finding("hard_infeasible", inverter_id, tuple(sorted(evidence[inverter_id])), detail))
    coverage = _temperature_coverage(modules, certificates)
    references = set(citations.values()).union(*(proof["PAN", model] for model in modules))
    findings.append(Finding("review", spec.ledger.scope, tuple(sorted(references)), coverage))
    return tuple(findings)
