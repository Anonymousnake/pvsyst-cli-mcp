"""Verify prepared and saved native objects, not a copy of the requested observations."""

from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from pathlib import PurePosixPath
import json
import re
from unicodedata import normalize

from ..domain import DetailedIntent, Inverter, Loss, NativeExecutionPlan, SavedModel, StringAssignment, Topology, require
from . import effects as native_effects
from .materialize import digest, native_text, one
from .circuit import dc_overrides, detailed_arrays
from .scene import orientation_map, verify_detailed_scene
from .storage import verify_storage_readback


def lines(data: bytes) -> list[str]:
    text = native_text(data)
    require("\0" not in text, "unsupported binary native object")
    return [line.strip() for line in text.splitlines() if line.strip()]


SITE_LABEL = "PVSYST_AUTO_SITE_UTF8="


def site_identifier(site: str) -> str:
    require(type(site) is str and site.strip(), "invalid site identifier")
    if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9 _-]{0,60}", site) and not site.endswith(" "):
        return site
    prefix = "".join(c for c in normalize("NFKD", site) if c.isascii() and c.isalnum()) or "Site"
    return prefix[:44] + "-" + sha256(site.encode("utf-8")).hexdigest()[:16]


def _raw_value(rows, key: str) -> str:
    matches = [line.partition("=")[2].strip() for line in rows if line.partition("=")[0].strip() == key]
    require(len(matches) == 1 and matches[0], f"mandatory_readback: missing or ambiguous {key}")
    return matches[0]


def value(rows, key: str) -> str:
    raw = _raw_value(rows, key)
    if key in ("Site", "SiteM"):
        labels = [line.rpartition(SITE_LABEL)[2] for line in rows
                  if line.partition("=")[0].strip() == "Comment" and SITE_LABEL in line]
        if labels:
            require(len(labels) == 1, "ambiguous native site label")
            name = bytes.fromhex(labels[0]).decode("utf-8")
            require(site_identifier(name) == raw, "native site identifier mismatch")
            return name
    return raw


def number(rows, key: str) -> Decimal:
    raw = value(rows, key)
    require(re.fullmatch(r"[+-]?[0-9]{1,15}(?:\.[0-9]{1,15})?", raw), f"invalid native number: {key}")
    try:
        result = Decimal(raw)
    except InvalidOperation:
        raise ValueError(f"invalid native number: {key}") from None
    require(result.is_finite(), f"nonfinite native number: {key}")
    return result


def count(rows, key: str) -> int:
    raw = value(rows, key)
    require(re.fullmatch(r"[0-9]{1,9}", raw), f"invalid native count: {key}")
    return int(raw)


def block_spans(rows, kind: str) -> list[tuple[int, int]]:
    """Locate PVObject bodies without losing source positions or line endings."""
    end = {"pvOrient": "End of TOrientGroup", "pvDomeOrient": "End of TDomeOrientGroup"}.get(
        kind, "End of PVObject " + kind)
    start = None
    found = []
    for index, line in enumerate(rows):
        if line.startswith("PVObject_") and line.partition("=")[2] == kind:
            require(start is None, f"nested {kind}")
            start = index + 1
        elif line == end:
            require(start is not None, f"unmatched {kind} end")
            found.append((start, index))
            start = None
    require(start is None and found, f"missing or incomplete {kind}")
    return found


def blocks(rows, kind: str) -> list[list[str]]:
    return [rows[start:end] for start, end in block_spans(rows, kind)]


def single(rows, kind: str) -> list[str]:
    matches = blocks(rows, kind)
    require(len(matches) == 1, f"ambiguous {kind}")
    return matches[0]


def own_field_rows(rows):
    """Yield offsets and text for assignments outside nested PVObjects."""
    nested = []
    for index, row in enumerate(rows):
        if row.startswith("PVObject_"):
            nested.append(row.partition("=")[2])
        elif row.startswith("End of PVObject "):
            require(nested and row == "End of PVObject " + nested.pop(), "malformed nested native object")
        elif not nested:
            yield index, row
    require(not nested, "unclosed nested native object")


def own_fields(rows):
    return [row for _, row in own_field_rows(rows)]


def _site_binding(plan, inputs):
    site = single(lines(inputs[one(plan, "SIT").name]), "pvSite")
    offset = number(site, "TimeZone") * 60
    require(-720 <= offset <= 840 and offset == int(offset), "invalid site UTC offset")
    require(value(site, "Site") == plan.model.spec.intent.site, "site mismatch")
    return int(offset), _raw_value(site, "Site")


def site_offset(plan: NativeExecutionPlan, inputs: dict[str, bytes]) -> int:
    return _site_binding(plan, inputs)[0]


def _check_context(plan, inputs, rows):
    project = single(lines(inputs[one(plan, "PRJ").name]), "pvProject")
    met = PurePosixPath(one(plan, "MET").name).name.casefold()
    require(value(own_fields(project), "MeteoFileName").casefold() == met
            and value(own_fields(single(rows, "pvMeteo")), "NomF").casefold() == met, "weather binding mismatch")
    offset, identifier = _site_binding(plan, inputs)
    site_name = PurePosixPath(one(plan, "SIT").name).name.casefold()
    require("PVObject_SiteSimul=pvSite" in rows and "PVObject_SitePrj=pvSite" in project,
            "missing native simulation or project site")
    for site in blocks(project, "pvSite") + blocks(rows, "pvSite"):
        require(number(site, "TimeZone") * 60 == offset and _raw_value(site, "Site") == identifier,
                "native site mismatch")
        if any(line.partition("=")[0].strip() == "NomF" for line in site):
            require(value(site, "NomF").casefold() == site_name, "native site reference mismatch")
    storage = _check_system(plan.model.spec.intent, rows)
    if storage:
        _check_battery(plan, inputs, storage)
    return own_fields(project)


def _check_battery(plan, inputs, storage):
    items = [d for d in plan.dependencies if d.role == "BTR" and PurePosixPath(d.name).name == storage.battery_file]
    expected = next(e for e in plan.model.spec.equipment if e.kind == "battery" and e.model == storage.battery_model)
    require(len(items) == 1 and items[0].name in inputs and
            digest(inputs[items[0].name]) == items[0].sha256 == expected.sha256, "unbound or changed storage battery")


def _check_system(intent, rows):
    system = own_fields(single(rows, "pvSystem"))
    storage = intent.plant.storage if isinstance(intent, DetailedIntent) else None
    limit = intent.export_limit_kw
    if storage:
        require(value(system, "SystemType") == "Grid", "expected grid storage")
        header = rows[:next((i for i, row in enumerate(rows) if row.startswith("PVObject_")), len(rows))]
        verify_storage_readback(storage, rows, system, _flags(header))
        if storage.grid_limit_kw is not None:
            limit = storage.grid_limit_kw
    _check_limit(system, limit)
    return storage


def _flags(rows):
    raw = value(rows, "Flags")
    require(re.fullmatch(r"\$[a-fA-F0-9]{1,8}", raw), "invalid native flags")
    return int(raw[1:], 16)


def _check_limit(system, limit):
    flags = _flags(system)
    if limit is None:
        require(not flags & 0x01000000 and not any(row.partition("=")[0].strip() == "PLimGrid" for row in system),
                "unexpected grid limit")
    else:
        require(flags & 0x07000000 == 0x05000000 and number(system, "PLimGrid") == Decimal(str(limit)),
                "grid limit mismatch")


def read_orientations(rows):
    starts = {"PVObject_=pvOrient": "End of TOrientGroup", "PVObject_=pvDomeOrient": "End of TDomeOrientGroup"}
    records = []
    current = None
    for index, line in enumerate(rows):
        if line in starts:
            require(current is None, "nested orientation")
            current = index
        elif line in starts.values():
            require(current is not None and line == starts[rows[current]], "unmatched orientation")
            record = rows[current + 1:index]
            dome = value(record, "FieldType") in ("Dome", "DomeBackfaces")
            require(dome == (line == "End of TDomeOrientGroup"), "orientation type mismatch")
            records.append(record)
            current = None
    require(current is None and records, "missing or incomplete orientation")
    if len(records) > 1 or "End of Orientations" in rows or any(row.startswith("Orientations, list of") for row in rows):
        require(value(rows, "Orientations, list of") == f"{len(records)} TOrientGroup"
                and rows.count("End of Orientations") == 1, "orientation list mismatch")
        start = next(i for i, row in enumerate(rows) if row.startswith("Orientations, list of"))
        contents = rows[start + 1:rows.index("End of Orientations")]
        require(sum(line in starts for line in contents) == len(records)
                and sum(line in starts.values() for line in contents) == len(records), "misplaced orientation")
    return records


def _verify_bifacial(rows, spec):
    nested = [row for row in rows if row.startswith("PVObject_")]
    if not spec:
        require(not nested, "unexpected bifacial model")
        return
    child = "Tracker" if spec.model == "Trackers2D" else "Shed"
    kind = f"pvBiFacial{child}s"
    require(nested == ["PVObject_Bifacial=pvBiFacial", f"PVObject_BiFacial{child}Model={kind}"],
            "bifacial model type mismatch")
    parent = single(rows, "pvBiFacial")
    model = single(parent, kind)
    parent = own_fields(parent)
    require(_flags(parent) == _flags(model) == 0 and value(parent, "BifacialModel") == spec.model
            and value(parent, "ParamOrigin") == spec.param_origin,
            "bifacial parameters mismatch")
    for key, expected in (("GroundAlbedo", spec.ground_albedo), ("BiFacialityFactor", spec.bifaciality_factor),
                          ("RearShdFactor", spec.rear_shading_factor), ("MismatchLossFactor", spec.mismatch_loss_factor)):
        require(number(parent, key) == Decimal(f"{expected:.3f}"), "bifacial factor mismatch")
    require(number(model, "HeightGr") == Decimal(f"{spec.height_above_ground_m:.3f}")
            and number(model, "PitchUser") == number(model, "NShedsUser") == -1
            and value(model, "ShedPitchComesFromUser") == "False", "bifacial geometry mismatch")


def _detailed_orientation(rows, key, orient, plane, pitch):
    _verify_bifacial(rows, orient.bifacial)
    fields = own_fields(rows)
    kind = value(fields, "FieldType")
    require(count(fields, "NoOrient") == key, "orientation ID mismatch")
    track = orient.mount.tracking
    if track:
        require(kind == "TrackHorizNSAxis" and number(fields, "AxisAzim") == Decimal(str(track.axis_azimuth_deg))
                and number(fields, "MinPhi") == Decimal(str(track.min_phi_deg))
                and number(fields, "MaxPhi") == Decimal(str(track.max_phi_deg))
                and number(fields, "CentralGap") == Decimal(f"{track.central_gap_m:.2f}")
                and number(fields, "PitchSlope") == Decimal(f"{track.pitch_slope_deg:.1f}")
                and value(fields, "UsesBacktracking") == str(track.backtracking)
                and number(fields, "Pitch") == Decimal(f"{pitch:.3f}")
                and number(fields, "CollectorWidth") == Decimal(f"{orient.chord:.3f}"), "tracking orientation mismatch")
        return
    azimuth = plane.azimuth_deg
    if orient.pair:
        front = key < orient.pair
        require(kind == ("Dome" if front else "DomeBackfaces") and count(fields, "NoPairOrient") == orient.pair
                and value(fields, "IsMainOrient") == str(front), "Dome orientation pair mismatch")
        if not front:
            azimuth = -azimuth
    else:
        require(kind == "FixedPlane", "fixed orientation mismatch")
    require(number(fields, "FieldTilt") == Decimal(str(plane.tilt_deg))
            and number(fields, "FieldAzim") == Decimal(str(azimuth)), "orientation mismatch")


def _orientations(model, rows):
    records = read_orientations(rows)
    spec = model.spec
    result = {}
    if isinstance(spec.intent, DetailedIntent):
        expected = orientation_map(spec.intent.plant)
        planes = {p.plane_id: p for p in spec.planes}
        require(value(rows, "Orientations, list of") == f"{len(expected)} TOrientGroup"
                and len(records) == len(expected), "orientation count mismatch")
        require(sum(row.endswith("=pvBiFacial") for row in rows) == len(spec.intent.plant.bifacial),
                "bifacial orientation count mismatch")
        for (key, orient), observed in zip(expected.items(), records, strict=True):
            plane = planes[orient.mount.plane_id]
            survey = json.loads(spec.ledger.cite(plane.geometry_fact_id, "geometry").normalized)
            _detailed_orientation(observed, key, orient, plane, survey["pitch_m"])
            result[key] = plane.plane_id
        return result
    require(len(records) == len(spec.planes), "orientation count mismatch")
    for index, (plane, observed) in enumerate(zip(spec.planes, records, strict=True), 1):
        kind = value(observed, "FieldType")
        key = count(observed, "NoOrient")
        imported = spec.ledger.cite(plane.geometry_fact_id, "geometry").normalized == plane.plane_id
        require(key > 0 and key not in result and (plane.plane_id == f"plane-{key}" if imported else key == index),
                "orientation ID mismatch")
        if imported and kind in ("TrackHorizNSAxis", "UnlimTracking"):
            azimuth = number(observed, "AxisAzim")
        else:
            require((kind in ("FixedPlane", "Sheds") or imported and kind in ("Dome", "DomeBackfaces"))
                    and number(observed, "FieldTilt") == Decimal(str(plane.tilt_deg)), "orientation mismatch")
            azimuth = number(observed, "FieldAzim")
        require(azimuth == Decimal(str(plane.azimuth_deg)) or imported and azimuth == -180 and plane.azimuth_deg == 180,
                "azimuth mismatch")
        result[key] = plane.plane_id
    return result


@dataclass
class Node:
    kind: str
    fields: list[str] = field(default_factory=list)
    children: list["Node"] = field(default_factory=list)

    @property
    def size(self):
        result = count(self.fields, "NElements")
        require(result > 0, "empty circuit node")
        return result


def _circuit_record(stack, line):
    key, separator, raw = line.partition("=")
    require(separator, "unrecognized circuit record")
    key, raw = key.strip(), raw.strip()
    if raw == "Start":
        stack.append(key)
    elif raw == "End":
        require(len(stack) > 1 and stack.pop() == key, "unmatched native circuit record")
    elif isinstance(stack[-1], Node):
        stack[-1].fields.append(line)
    elif stack[-1] in ("Children", "BaseNode"):
        raise ValueError("misplaced circuit field")


def _circuit(rows):
    tree = Node("root")
    stack = [tree]
    for line in single(rows, "pvCircuit"):
        require(len(stack) <= 64, "excessive native circuit nesting")
        marker = re.fullmatch(r"(\w+Node) (Start|End);", line)
        if not marker:
            _circuit_record(stack, line)
        elif marker[2] == "Start":
            require(len(stack) >= 2 and isinstance(stack[-2], Node)
                    and stack[-1] == ("BaseNode" if len(stack) == 2 else "Children"), "misplaced circuit node")
            node = Node(marker[1])
            stack[-2].children.append(node)
            stack.append(node)
        else:
            require(len(stack) > 1 and isinstance(stack[-1], Node) and stack.pop().kind == marker[1],
                    "invalid native circuit nesting")
    require(len(stack) == 1 and len(tree.children) == 1, "incomplete native circuit")
    root = tree.children[0]
    require(root.kind == "InjectionPointNode" and root.size == 1, "invalid injection point")
    return root.children


def _inverter_nodes(rows):
    parents = _circuit(rows)
    # A transformer bank wraps its children once, regardless of the number of units.
    for _ in range(2):
        if len(parents) != 1 or parents[0].kind != "TransformerNode":
            break
        transformer = parents[0]
        if any(row.partition("=")[0].strip() == "NElements" for row in transformer.fields):
            require(transformer.size == 1, "ambiguous transformer inventory")
        parents = transformer.children
    require(parents and all(node.kind == "InverterNode" for node in parents), "invalid inverter circuit")
    return parents


def _sharing(nodes, arrays):
    groups = {}
    for node in nodes:
        parent = count(node.fields, "SubArrayId")
        members = {count(branch.fields, "SubArrayId") for branch in node.children}
        require(members and members <= arrays.keys(), "unknown native subarray")
        if parent:
            require(members == {parent}, "subarray ownership mismatch")
            array = arrays[parent]
            keys = {row.partition("=")[0].strip() for row in array}
            require("Flags" not in keys or not _flags(array) & 0x400, "unexpected power sharing")
            require("PowerSharingInverterId" not in keys or value(array, "PowerSharingInverterId") == "-1",
                    "unexpected power-sharing group")
            continue
        require(len(members) > 1, "ambiguous shared inverter")
        identifiers = {count(arrays[member], "PowerSharingInverterId") for member in members}
        require(len(identifiers) == 1 and all(_flags(arrays[member]) & 0x400 for member in members),
                "inconsistent power-sharing group")
        identifier = identifiers.pop()
        require(identifier in members, "invalid power-sharing leader")
        require(groups.setdefault(identifier, members) == members, "unrelated shared inverters")


def _trackers(node, bound):
    parent = count(node.fields, "SubArrayId")
    for branch in node.children:
        if branch.kind == "MPPTNode":
            require(len(branch.children) == 1, "ambiguous MPPT circuit")
            leaf = branch.children[0]
            repeat = branch.size
        else:
            require(len(node.children) == 1, "ambiguous direct string circuit")
            leaf = branch
            repeat = 1
        require(leaf.kind == "StringNode" and not leaf.children, "invalid string circuit")
        identifier = count(leaf.fields, "SubArrayId")
        require(identifier == count(branch.fields, "SubArrayId") and parent in (0, identifier),
                "subarray ownership mismatch")
        require(repeat * leaf.size <= bound, "excess circuit multiplicity")
        for index in range(repeat):
            yield identifier, leaf.size


def _equipment(plan, inputs, array, kind):
    role, key = ("PAN", "PVModule") if kind == "module" else ("OND", "GInverter")
    name = value(array, key).casefold()
    matches = [item for item in plan.dependencies if item.role == role
               and PurePosixPath(item.name).name.casefold() == name]
    require(len(matches) == 1, "unbound native equipment")
    item = matches[0]
    models = [entry.model for entry in plan.model.spec.equipment if entry.kind == kind and entry.sha256 == item.sha256]
    require(len(models) == 1, "ambiguous native equipment identity")
    if kind == "module":
        return models[0]
    inverter = lines(inputs[item.name])
    ports = count(inverter, "NbMPPT")
    require(ports > 0, "invalid inverter MPPT count")
    if any(row.partition("=")[0].strip() == "PNomAC_InMPPT" for row in array):
        rating = number(inverter, "PNomConv") / ports
        require(rating > 0 and number(array, "PNomAC_InMPPT") == rating.quantize(Decimal("0.000001")),
                "inconsistent native MPPT rating")
    return models[0], ports


def array_orientations(array):
    first = count(array, "NStrOrient1")
    total = count(array, "NStringCh")
    require(0 < first <= total, "orientation string count mismatch")
    primary = count(array, "NoOrientation")
    if first == total:
        require(not any(row.partition("=")[0].strip() == "NoOrientation2" for row in array),
                "unexpected second orientation")
        return (primary,), first
    secondary = count(array, "NoOrientation2")
    require(primary != secondary and value(array, "Flags2") == "$0021", "invalid second orientation")
    return (primary, secondary), first


def _observations(plan, inputs, rows, arrays, bindings):
    model = plan.model
    planes = _orientations(model, rows)
    expected = model.spec.wiring.topology.strings
    devices = []
    slots = defaultdict(deque)
    strings, trackers, owners = Counter(), Counter(), defaultdict(set)
    direct = set()
    nodes = _inverter_nodes(rows)
    _sharing(nodes, arrays)
    components = {key: (_equipment(plan, inputs, array, "module"), _equipment(plan, inputs, array, "inverter"),
                        count(array, "NModSerie"), *array_orientations(array)) for key, array in arrays.items()}
    quantity = 0
    for node in nodes:
        require(len(devices) + node.size <= len(model.inverters), "excess inverter count")
        for _ in range(node.size):
            physical = model.inverters[len(devices)].inverter_id
            evidence = set()
            for mppt, (identifier, size) in enumerate(_trackers(node, len(expected)), 1):
                module, inverter, series, orientations, first = components[identifier]
                evidence.add(inverter)
                trackers[identifier] += 1
                if node.children[0].kind == "StringNode":
                    direct.add(identifier)
                owners[identifier].add(physical)
                quantity += size
                require(quantity <= len(expected), "excess string count")
                for _ in range(size):
                    orientation = orientations[0] if strings[identifier] < first else orientations[-1]
                    require(orientation in planes, "unknown orientation")
                    slots[physical, mppt].append((identifier, planes[orientation], module, series))
                    strings[identifier] += 1
            require(len(evidence) == 1, "missing or inconsistent native inverter")
            devices.append(Inverter(physical, *evidence.pop()))
            require(node.children[0].kind != "StringNode" or devices[-1].mppt_count == 1,
                    "missing physical MPPT nodes")
    for identifier, array in arrays.items():
        expected_channels = 1 if identifier in direct else trackers[identifier]
        require(0 < strings[identifier] == count(array, "NStringCh") and expected_channels == count(array, "NInvMPPT")
                and len(owners[identifier]) == count(array, "NInverter"), "subarray multiplicity mismatch")
    return _topology(model.spec.wiring.topology, slots, bindings), tuple(devices)


def _topology(expected, slots, bindings):
    bound = {s.string_id: key for key, section in bindings.items() for s in section.strings}
    assignments = []
    for string in expected.strings:
        slot = slots[string.inverter_id, string.mppt]
        require(slot, "mandatory_readback: missing physical string/MPPT")
        identifier, plane, module, series = slot.popleft()
        require(not bound or bound[string.string_id] == identifier, "physical subarray binding mismatch")
        assignments.append(StringAssignment(string.string_id, plane, module, series, string.inverter_id, string.mppt))
    return Topology(expected.name, tuple(assignments))


def _module_rows(plan, inputs, array):
    name = value(array, "PVModule").casefold()
    matches = [item for item in plan.dependencies if item.role == "PAN"
               and PurePosixPath(item.name).name.casefold() == name]
    require(len(matches) == 1, "mandatory_readback: unbound native PAN")
    return lines(inputs[matches[0].name])


def imported_dc_fraction(arrays):
    """Weight different STC percentages by installed module count."""
    percentages = [number(array, "RSCablagePC") for array in arrays]
    require(all(0 <= pc <= 100 for pc in percentages), "invalid DC wiring loss percentage")
    if len(set(percentages)) == 1:
        return percentages[0] / 100
    modules = [count(array, "NModSerie") * count(array, "NStringCh") for array in arrays]
    require(modules and min(modules) > 0, "invalid DC string counts")
    weighted = sum(n * pc for n, pc in zip(modules, percentages, strict=True))
    return round(weighted / sum(modules) / 100, 6)


def _verify_dc_wiring(plan, inputs, array, fraction, override):
    if override is not None:
        expected = Decimal(str(override.resistance_mohm))
        require(0 <= fraction <= 1 and abs(fraction - Decimal(str(override.stc_loss_fraction))) <= Decimal("0.0002"),
                "mandatory_readback: inconsistent DC wiring loss fraction")
    else:
        module = _module_rows(plan, inputs, array)
        vmp, imp = number(module, "Vmp"), number(module, "Imp")
        require(vmp > 0 and imp > 0, "mandatory_readback: invalid PAN STC rating")
        n_mod, n_str = count(array, "NModSerie"), count(array, "NStringCh")
        require(n_mod > 0 and n_str > 0, "mandatory_readback: invalid DC string counts")
        expected = (Decimal("0") if fraction == 0 else
                    fraction * (Decimal(n_mod) * vmp / (Decimal(n_str) * imp)) * Decimal(1000))
    actual = number(array, "RSCablageCh")
    tolerance = max(Decimal("0.01"), expected * Decimal("0.005"))
    if override is None and fraction == 0:
        tolerance = Decimal(0)
    require(actual >= 0 and abs(actual - expected) <= tolerance,
            "mandatory_readback: inconsistent DC wiring resistance")


def _dc_loss(plan, inputs, arrays, bindings, planned):
    spec = plan.model.spec
    intent = spec.intent
    detailed = isinstance(intent, DetailedIntent)
    imported = not detailed and all(spec.ledger.cite(plane.geometry_fact_id, "geometry").normalized == plane.plane_id
                                    for plane in spec.planes)
    overrides = {}
    if detailed and intent.plant.effects.losses.dc_wiring_mohm:
        overrides = dc_overrides(bindings or detailed_arrays(plan.model), intent.plant.effects.losses.dc_wiring_mohm)
    for key, array in arrays.items():
        fraction = number(array, "RSCablagePC") / 100
        override = overrides.get(key)
        if override is not None:
            # TargetLoss and the percentage are independently printed to six decimal places.
            require(abs(number(array, "TargetLoss") - fraction) <= Decimal("0.0000005"),
                    "inconsistent DC wiring loss target")
        elif any(row.partition("=")[0].strip() in ("WiringResistance", "TargetLoss") for row in array):
            require(number(array, "TargetLoss") == fraction, "inconsistent DC wiring loss target")
        if not imported:
            require(override is not None or fraction == Decimal(str(planned)), "inconsistent DC wiring loss fraction")
            _verify_dc_wiring(plan, inputs, array, fraction, override)
    return imported_dc_fraction(arrays.values()) if imported else planned


def _losses(plan, inputs, rows, arrays, bindings=None):
    result = []
    for loss in plan.model.losses:
        if loss.kind == "dc_wiring":
            fraction = _dc_loss(plan, inputs, arrays, bindings, loss.fraction)
        elif loss.kind == "mismatch":
            fractions = {number(array, "PMismMPP") / 100 for array in arrays.values()}
            require(len(fractions) == 1, "heterogeneous loss fractions need independent evidence")
            fraction = fractions.pop()
        elif loss.kind == "soiling":
            require(value(rows, "Soiling") == "Soiling" and value(rows, "IsYearly") == "True"
                    and value(rows, "IsMonthly") == value(rows, "IsFromFile") == "False", "unsupported soiling")
            fraction = number(rows, "YearlyValue")
        elif loss.kind == "transformer":
            nodes = _circuit(rows)
            require(len(nodes) == 1 and nodes[0].kind == "TransformerNode", "missing transformer node")
            fraction = number(nodes[0].fields, "STCIronLossFrac") + number(nodes[0].fields, "STCCopperLossFrac")
        else:
            raise ValueError(f"mandatory_readback: unsupported native {loss.kind} loss basis")
        result.append(Loss(loss.kind, float(fraction)))
    return tuple(result)


def verify_physical_effects(plant, project, main, arrays, bindings, inverters):
    require(arrays.keys() == bindings.keys(), "saved logical subarray inventory mismatch")
    logical = defaultdict(list)
    for key, binding in bindings.items():
        fields = arrays[key]
        require(array_orientations(fields) == (binding.orientations, binding.first_count)
                and value(fields, "Flags2") == ("$0021" if len(binding.orientations) == 2 else "$0020"),
                "saved subarray orientation mismatch")
        logical[binding.array_id].append(fields)
    circuit = single(main, "pvCircuit")
    header = own_fields(main)
    # A split binding must pass on every native section, without merging duplicate fields.
    for index in range(max(map(len, logical.values()))):
        sections = {key: group[min(index, len(group) - 1)] for key, group in logical.items()}
        native_effects.verify_effects(plant.effects, project=project, main=header, arrays=sections,
                                      circuit=circuit, inverters=inverters)


def saved_model(plan: NativeExecutionPlan, inputs: dict[str, bytes]) -> SavedModel:
    data = inputs[one(plan, "variant").name]
    rows = lines(data)
    require(rows and rows[0] == "PVObject_=pvVCalcul" and rows[-1] == "End of PVObject pvVCalcul",
            "mandatory_readback: expected saved pvVCalcul")
    body = single(rows, "pvVCalcul")
    require(body and value(body[:next((index for index, line in enumerate(body) if line.startswith("PVObject_")),
                                       len(body))], "Version") in ("8.1.6", "8.1.7"), "unsupported variant version")
    project = _check_context(plan, inputs, body)
    intent = plan.model.spec.intent
    shading = lines(inputs[one(plan, "scene").name])
    embedded = any(row.endswith("=pvShading") for source in (body, shading) for row in source)
    if isinstance(intent, DetailedIntent) or embedded:
        scene = single(shading, "pvShading")
        require(scene == single(body, "pvShading"), "saved scene differs from bound SHD")
        if isinstance(intent, DetailedIntent):
            verify_detailed_scene(plan.model, body, scene)
    main = single(body, "pvMainArray")
    require(single(body, "pvCircuit") == single(main, "pvCircuit") and "PVObject_SystemCircuit=pvCircuit" in main,
            "misplaced native circuit")
    arrays = {}
    for array in blocks(main, "pvSubArray"):
        array = own_fields(array)
        identifier = count(array, "SubArrayId")
        require(identifier > 0 and identifier not in arrays, "duplicate or invalid subarray")
        arrays[identifier] = array
    bindings = detailed_arrays(plan.model) if isinstance(intent, DetailedIntent) else {}
    topology, inverters = _observations(plan, inputs, body, arrays, bindings)
    if bindings:
        verify_physical_effects(intent.plant, project, main, arrays, bindings, inverters)
    losses = _losses(plan, inputs, body, arrays, bindings)
    observed = SavedModel(topology, inverters, losses, plan.model.model_id, digest(data))
    observed.validate(plan.model)
    return observed
