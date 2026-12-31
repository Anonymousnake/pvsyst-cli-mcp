"""Verify prepared and saved native objects, not a copy of the requested observations."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from pathlib import PurePosixPath
import re
from unicodedata import normalize

from ..domain import Inverter, Loss, NativeExecutionPlan, SavedModel, StringAssignment, Topology, require
from .materialize import digest, native_text, one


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


def blocks(rows, kind: str) -> list[list[str]]:
    end = "End of TOrientGroup" if kind == "pvOrient" else "End of PVObject " + kind
    start = None
    found = []
    for index, line in enumerate(rows):
        if line.startswith("PVObject_") and line.partition("=")[2] == kind:
            require(start is None, f"nested {kind}")
            start = index + 1
        elif line == end:
            require(start is not None, f"unmatched {kind} end")
            found.append(rows[start:index])
            start = None
    require(start is None and found, f"missing or incomplete {kind}")
    return found


def single(rows, kind: str) -> list[str]:
    matches = blocks(rows, kind)
    require(len(matches) == 1, f"ambiguous {kind}")
    return matches[0]


def own_fields(rows):
    nested = []
    result = []
    for row in rows:
        if row.startswith("PVObject_"):
            nested.append(row.partition("=")[2])
        elif row.startswith("End of PVObject "):
            require(nested and row == "End of PVObject " + nested.pop(), "malformed nested native object")
        elif not nested:
            result.append(row)
    require(not nested, "unclosed nested native object")
    return result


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
    system = own_fields(single(rows, "pvSystem"))
    _check_limit(system, plan.model.spec.intent.export_limit_kw)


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


def _orientations(model, rows):
    orientations = blocks(rows, "pvOrient")
    require(len(orientations) == len(model.spec.planes), "orientation count mismatch")
    if len(orientations) > 1 or "End of Orientations" in rows or any(
            row.partition("=")[0].strip() == "Orientations, list of" for row in rows):
        require(value(rows, "Orientations, list of") == f"{len(orientations)} TOrientGroup"
                and rows.count("End of Orientations") == 1, "orientation list mismatch")
        start = next(index for index, row in enumerate(rows) if row.startswith("Orientations, list of"))
        require(blocks(rows[start:rows.index("End of Orientations")], "pvOrient") == orientations,
                "misplaced orientation")
    result = {}
    for index, plane in enumerate(model.spec.planes, 1):
        observed = orientations[index - 1]
        require(count(observed, "NoOrient") == index and value(observed, "FieldType") in ("FixedPlane", "Sheds")
                and -180 < plane.azimuth_deg <= 180 and number(observed, "FieldTilt") == Decimal(str(plane.tilt_deg))
                and number(observed, "FieldAzim") == Decimal(str(plane.azimuth_deg)), "orientation mismatch")
        result[index] = plane.plane_id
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
    if len(parents) == 1 and parents[0].kind == "TransformerNode":
        require(parents[0].size == 1, "ambiguous transformer inventory")
        parents = parents[0].children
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


def _observations(plan, inputs, rows, arrays):
    model = plan.model
    planes = _orientations(model, rows)
    expected = model.spec.wiring.topology.strings
    devices = []
    slots = defaultdict(list)
    strings, trackers, owners = Counter(), Counter(), defaultdict(set)
    direct = set()
    nodes = _inverter_nodes(rows)
    _sharing(nodes, arrays)
    for node in nodes:
        require(len(devices) + node.size <= len(model.inverters), "excess inverter count")
        for ordinal in range(node.size):
            physical = model.inverters[len(devices)].inverter_id
            evidence = set()
            for mppt, (identifier, size) in enumerate(_trackers(node, len(expected)), 1):
                require(identifier in arrays, "unknown native subarray")
                array = arrays[identifier]
                plane = count(array, "NoOrientation")
                require(plane in planes, "unknown orientation")
                module = _equipment(plan, inputs, array, "module")
                evidence.add(_equipment(plan, inputs, array, "inverter"))
                strings[identifier] += size
                trackers[identifier] += 1
                if node.children[0].kind == "StringNode":
                    direct.add(identifier)
                owners[identifier].add(physical)
                require(strings.total() <= len(expected), "excess string count")
                observed = (planes[plane], module, count(array, "NModSerie"), physical, mppt)
                slots[physical, mppt].extend([observed] * size)
            require(len(evidence) == 1, "missing or inconsistent native inverter")
            devices.append(Inverter(physical, *evidence.pop()))
            require(node.children[0].kind != "StringNode" or devices[-1].mppt_count == 1,
                    "missing physical MPPT nodes")
    for identifier, array in arrays.items():
        expected_channels = 1 if identifier in direct else trackers[identifier]
        require(0 < strings[identifier] == count(array, "NStringCh")
                and expected_channels == count(array, "NInvMPPT")
                and len(owners[identifier]) == count(array, "NInverter"), "subarray multiplicity mismatch")
    assignments = []
    for string in expected:
        slot = slots[string.inverter_id, string.mppt]
        require(slot, "mandatory_readback: missing physical string/MPPT")
        assignments.append(StringAssignment(string.string_id, *slot.pop()))
    return Topology(model.spec.wiring.topology.name, tuple(assignments)), tuple(devices)


def _losses(model, rows, arrays):
    result = []
    for loss in model.losses:
        if loss.kind in ("dc_wiring", "mismatch"):
            key = "RSCablagePC" if loss.kind == "dc_wiring" else "PMismMPP"
            fractions = {number(array, key) / 100 for array in arrays.values()}
            require(len(fractions) == 1, "heterogeneous loss fractions need independent evidence")
            fraction = fractions.pop()
            if loss.kind == "dc_wiring":
                for array in arrays.values():
                    if any(row.partition("=")[0].strip() in ("WiringResistance", "TargetLoss") for row in array):
                        require(number(array, "TargetLoss") == fraction, "inconsistent DC wiring loss target")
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


def saved_model(plan: NativeExecutionPlan, inputs: dict[str, bytes]) -> SavedModel:
    data = inputs[one(plan, "variant").name]
    rows = lines(data)
    require(rows and rows[0] == "PVObject_=pvVCalcul" and rows[-1] == "End of PVObject pvVCalcul",
            "mandatory_readback: expected saved pvVCalcul")
    body = single(rows, "pvVCalcul")
    require(body and value(body[:next((index for index, line in enumerate(body) if line.startswith("PVObject_")),
                                       len(body))], "Version") in ("8.1.6", "8.1.7"), "unsupported variant version")
    _check_context(plan, inputs, body)
    main = single(body, "pvMainArray")
    require(single(body, "pvCircuit") == single(main, "pvCircuit") and "PVObject_SystemCircuit=pvCircuit" in main,
            "misplaced native circuit")
    arrays = {}
    for array in blocks(main, "pvSubArray"):
        array = own_fields(array)
        identifier = count(array, "SubArrayId")
        require(identifier > 0 and identifier not in arrays, "duplicate or invalid subarray")
        require(not any(line.partition("=")[0].strip() == "NoOrientation2" for line in array),
                "ambiguous string orientation")
        require(count(array, "NStrOrient1") == count(array, "NStringCh"), "orientation string count mismatch")
        arrays[identifier] = array
    topology, inverters = _observations(plan, inputs, body, arrays)
    losses = _losses(plan.model, body, arrays)
    observed = SavedModel(topology, inverters, losses, plan.model.model_id, digest(data))
    observed.validate(plan.model)
    return observed
