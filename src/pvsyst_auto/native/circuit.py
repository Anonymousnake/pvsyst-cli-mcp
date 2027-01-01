"""Map physical MPPT ports and logical array bindings to PVsyst subarrays."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal
from itertools import count, groupby

from .. import domain
from ..domain import require
from . import effects as native_effects


@dataclass(frozen=True)
class Subarray:
    array_id: str
    orientations: tuple[int, ...]
    strings: tuple[domain.StringAssignment, ...]
    first_count: int


def _nested(rows, indent):
    return [" " * indent + row for row in rows]


def _bound_strings(plant, strings):
    """ArrayBinding orders strings by face. Preserve whole strings at the boundary."""
    mounts = {m.plane_id: m for m in plant.mounts}
    modules = Counter()
    for table in plant.tables:
        modules[table.array_id, table.orientation_id] += table.rows * table.columns
    for binding in plant.arrays:
        dome = mounts[binding.plane_id].dome
        ids = binding.orientation_ids
        require(len(ids) == 1 or len(ids) == 2 and dome, "invalid subarray orientations")
        face = ids[0]
        for key in binding.string_ids:
            run = strings[key]
            if not modules[binding.id, face]:
                face = ids[-1]
            modules[binding.id, face] -= run.module_count
            require(modules[binding.id, face] >= 0, "string crosses orientation boundary")
            separate = dome and dome.wiring == "dual_mppt"
            yield (binding.id, run.module_count, face if separate else None), run, face


def detailed_arrays(model):
    """Separate owners only where PVsyst needs a distinct series length, face or sharing group."""
    plant = model.spec.intent.plant
    strings = {s.string_id: s for s in model.spec.wiring.topology.strings}
    assigned = tuple(_bound_strings(plant, strings))
    members = defaultdict(set)
    for key, run, _ in assigned:
        members[run.inverter_id].add(key)
    # An array can own a whole inverter and share another one with a different array.
    peers = {device: frozenset(keys) for device, keys in members.items()}
    groups = defaultdict(list)
    for key, run, face in assigned:
        groups[key, peers[run.inverter_id]].append((run, face))
    reserved = {a.id: a.native_id for a in plant.arrays}
    extra = count(max(reserved.values()) + 1)
    result = {}
    for ((logical, _, _), _peers), group in groups.items():
        identifier = reserved.pop(logical) if logical in reserved else next(extra)
        orientations = tuple(dict.fromkeys(face for _, face in group))
        result[identifier] = Subarray(logical, orientations, tuple(run for run, _ in group),
                                      sum(face == orientations[0] for _, face in group))
    return result


def _ports(model):
    assignments = defaultdict(lambda: defaultdict(list))
    for string in model.spec.wiring.topology.strings:
        assignments[string.inverter_id][string.mppt].append(string)
    for device in model.inverters:
        ports = assignments[device.inverter_id]
        require(sorted(ports) == list(range(1, len(ports) + 1)), "cannot renumber sparse physical MPPTs")
        yield device, tuple(ports[index] for index in sorted(ports))


def _fixed_arrays(model, ports):
    orientations = {plane.plane_id: index for index, plane in enumerate(model.spec.planes, 1)}

    def layout(item):
        device, groups = item
        return device.model, tuple((g[0].plane_id, g[0].module_model, g[0].module_count, len(g)) for g in groups)

    result = {}
    for _, devices in groupby(ports, layout):
        by_type = defaultdict(list)
        for device, groups in devices:
            for group in groups:
                for run in group:
                    by_type[run.plane_id, run.module_model, run.module_count].append(run)
        for (plane, _, _), runs in by_type.items():
            identifier = len(result) + 1
            result[identifier] = Subarray(str(identifier), (orientations[plane],), tuple(runs), len(runs))
    return result


def _layouts(ports, arrays, effects):
    owners = {s.string_id: key for key, array in arrays.items() for s in array.strings}
    for device, groups in ports:
        layout = []
        for group in groups:
            ids = {owners[s.string_id] for s in group}
            require(len(ids) == 1, "mixed subarrays on a physical MPPT")
            layout.append((ids.pop(), len(group)))
        cable = native_effects.inverter_cable(effects, device.inverter_id)
        yield device.model, device.mppt_count, tuple(layout), cable


def _branch(identifier, parallel, repeat, direct):
    identity = [f"SubArrayId={identifier}", f"SubArrayName=Field {identifier}"]
    leaf = ["StringNode Start;", f"  NElements={parallel}", *_nested(identity, 2), "StringNode End;"]
    if direct:
        return leaf
    return ["MPPTNode Start;", f"  NElements={repeat}", *_nested(identity, 2), "  Children=Start",
            *_nested(leaf, 4), "  Children=End", "MPPTNode End;"]


def _inverter_nodes(layouts, inverters):
    nodes, sharing = [], {}
    for (model, ports, layout, cable), devices in groupby(layouts):
        require(ports == inverters[model][1], "physical MPPT count differs from OND")
        members = {identifier for identifier, _ in layout}
        shared = len(members) > 1
        leader = min(members)
        for identifier in members:
            require(sharing.setdefault(identifier, members) == members, "inconsistent power-sharing group")
        parent = 0 if shared else leader
        nodes.extend(["InverterNode Start;", f"  NElements={sum(1 for _ in devices)}", f"  SubArrayId={parent}",
                      f"  SubArrayName=Field {parent}", *_nested(cable, 2), "  Children=Start"])
        for (identifier, parallel), repeats in groupby(layout):
            nodes.extend(_nested(_branch(identifier, parallel, sum(1 for _ in repeats), ports == 1), 4))
        nodes.extend(["  Children=End", "InverterNode End;"])
    return nodes, {key: min(group) if len(group) > 1 else -1 for key, group in sharing.items()}


def dc_overrides(arrays, specs):
    """Resolve logical IDs (including split sections) and native SubArrayId aliases."""
    if not specs:
        return {}
    by_id = {spec.subarray_id: spec for spec in specs}
    owners = {}
    overrides = {}
    for key, array in arrays.items():
        matches = {array.array_id, str(key)} & by_id.keys()
        require(len(matches) <= 1, f"conflicting DC resistance overrides for subarray {key}")
        if matches:
            name = matches.pop()
            require(owners.setdefault(name, array.array_id) == array.array_id,
                    f"ambiguous DC resistance subarray ID: {name}")
            overrides[key] = by_id[name]
    unknown = by_id.keys() - owners.keys()
    require(not unknown, f"unknown DC resistance subarrays: {sorted(unknown)}")
    return overrides


def _subarray(identifier, array, sharing, panel, inverter, losses, effects, override):
    panel_name, iam, vmp, imp = panel
    inverter_name, ports, rating = inverter
    devices = {s.inverter_id for s in array.strings}
    channels = 1 if ports == 1 else len({(s.inverter_id, s.mppt) for s in array.strings})
    mixed = len(array.orientations) == 2
    flags = 0x001A0402 if sharing >= 0 else 0x001A0002
    second = []
    if mixed:
        flags |= 0x40
        second.append(f"  NoOrientation2={array.orientations[1]}")
    fields = native_effects.subarray_fields(effects, array.array_id)
    dc_loss = override.stc_loss_fraction if override is not None else losses["dc_wiring"]
    if override is not None:
        resistance_mohm = override.resistance_mohm
    elif dc_loss == 0:
        resistance_mohm = Decimal("0")
    else:
        n_mod = array.strings[0].module_count
        n_str = len(array.strings)
        r_stc_mohm = (Decimal(n_mod) * vmp / (Decimal(n_str) * imp)) * Decimal(1000)
        resistance_mohm = dc_loss * r_stc_mohm
    return ["PVObject_=pvSubArray", f"  Comment=Field {identifier}", "  Version=8.1.7", f"  Flags=${flags:08X}",
            "  Flags2=$0021" if mixed else "  Flags2=$0020", f"  SubArrayId={identifier}",
            f"  PVModule={panel_name}", f"  GInverter={inverter_name}", f"  NModSerie={array.strings[0].module_count}",
            f"  NStringCh={len(array.strings)}", f"  NStrOrient1={array.first_count}",
            f"  NoOrientation={array.orientations[0]}", *second, f"  NInverter={len(devices)}", f"  NInvMPPT={channels}",
            "  SEIsHeterogeneousString=False,", f"  PowerSharingInverterId={sharing}",
            f"  PNomAC_InMPPT={rating / ports:.6f}", *_nested(fields, 2),
            f"  PMismMPP={losses['mismatch'] * 100:f}", "  PMismUFixe=2.50", "  LightSoaking=0.00",
            f"  RSCablageCh={resistance_mohm:.3f}", f"  RSCablagePC={dc_loss * 100:f}", "  VDiodeSerie=0.00", "  PVObject_IAM=pvIAM",
            *_nested(iam, 4), "  End of PVObject pvIAM", "  WiringResistance=TWiringResistance", "    TypeLayout=1",
            "    TypeMetal=1", "    NGroupS=1", "    NGroupP=1", "    NChamp=1", "    Resistivity=18.800",
            f"    TargetLoss={dc_loss:f}", "    NoSect=1,1,1,", "  EndTags", "End of PVObject pvSubArray"]


def _main_flags(effects):
    flags = 0x00100400
    specs = effects.losses.transformers
    if specs:
        flags |= 0x00400000
        if specs.mv.iron_loss_kw is not None:
            flags |= 0x00040000
        if specs.hv:
            flags |= 0x00080000
        if specs.mv.night_disconnect or specs.hv and specs.hv.night_disconnect:
            flags |= 0x20000000
    return f"${flags:08X}"


def render_circuit(model, panels, inverters, effects):
    ports = tuple(_ports(model))
    arrays = (detailed_arrays(model) if isinstance(model.spec.intent, domain.DetailedIntent)
              else _fixed_arrays(model, ports))
    nodes, sharing = _inverter_nodes(_layouts(ports, arrays, effects), inverters)
    wrapped = native_effects.wrap_transformers(effects, nodes)
    main = native_effects.main_fields(effects, flags=_main_flags(effects), flags2="$082A")
    losses = {item.kind: Decimal(str(item.fraction)) for item in model.losses}
    overrides = dc_overrides(arrays, effects.losses.dc_wiring_mohm)
    devices = {device.inverter_id: device.model for device in model.inverters}
    children = []
    for key, array in sorted(arrays.items()):
        first = array.strings[0]
        children.extend(_subarray(key, array, sharing[key], panels[first.module_model],
                                  inverters[devices[first.inverter_id]], losses, effects, overrides.get(key)))
    return ("PVObject_PVMainArray=pvMainArray", *_nested(main, 2),
            "  Alpha=0.9", "  UFAverEffic=18.4", "  UseSpectralCorr=False",
            "  PVObject_SystemCircuit=pvCircuit", "    Version=8.1.7", "    Flags=$00", "    PaperOrient=poPortrait",
            "    ShowLegend=True", "    BaseNode=Start", "      InjectionPointNode Start;", "        NElements=1",
            "        Children=Start", *_nested(wrapped, 10), "        Children=End", "      InjectionPointNode End;",
            "    BaseNode=End", "  End of PVObject pvCircuit", "  SubArrays=Start", *_nested(children, 4),
            "  EndTags", "End of PVObject pvMainArray")
