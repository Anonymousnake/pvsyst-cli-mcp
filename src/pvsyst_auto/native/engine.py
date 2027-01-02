"""Windows runtime and independent byte-level checks for a compiled field."""

from codecs import BOM_UTF8
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from functools import cached_property
from itertools import repeat
import json
from pathlib import Path

from .. import domain
from ..domain import NativeReceipt, Runtime, fingerprint, require
from ..domain.values import finite_number
from . import catalog, effects
from .cli import NativeBackend, PVsystCLI
from .compiler import Compilation, _component_inputs, compile_field, verify_scene
from .conversion import convert_station
from .materialize import (
    FOLDERS, PDF_REPORT, RESULT, check_inventory, digest, guard_path, materialization_digest, many, one, read_regular,
    relative, safe_name,
)
from .outputs import emit_sfi
from .readback import intervals
from .variant import (
    _flags, _inverter_nodes, _trackers, array_orientations, block_spans, blocks, count, imported_dc_fraction,
    lines, number, own_field_rows, own_fields, read_orientations, saved_model, single, site_offset, value,
)
from .weather import normalize_weather, verify_wind


def _check_power(plan, inputs, observed):
    channels = {series.variable: series.samples for series in observed.series}
    limits = {}
    for item in many(plan, "OND"):
        rows = lines(inputs[item.name])
        limits[value(rows, "Model")] = float(number(rows, "PMaxOUT"))
    require(all(limits.get(device.model, 0) > 0 for device in plan.model.inverters), "missing inverter power limit")
    limit = sum(limits[device.model] for device in plan.model.inverters)
    limit *= plan.output.cadence_seconds / 3600
    grid = channels["E_Grid"]
    output = channels["EOutInv"]
    production = max(channels["EArray"]) if plan.model.spec.intent.export_limit_kw == 0 else max(grid)
    if ("EBatCh" in channels or "E_User" in channels) and max(grid) <= 0:
        production = max(max(channels["EArray"]), max(output))
    require(production > 0, "inconsistent_results: missing positive production")
    discharge = channels.get("EBatDis", repeat(0, len(grid)))
    # PVsyst can slightly exceed PMaxOUT at the clipping knee. Keep the export balance tight.
    ceiling = limit + max(0.001, 0.005 * limit)
    require(limit > 0 and all(export <= max(0.0, ac) + dis + 0.001 and ac <= ceiling
                              for export, ac, dis in zip(grid, output, discharge, strict=True)),
            "inconsistent_results: AC excess")


def check_observations(receipt, inputs, results, weather, origins):
    plan = receipt.execution
    check_inventory(plan, inputs)
    saved = saved_model(plan, inputs)
    if origins is not None:
        verify_scene(inputs[one(plan, "variant").name], inputs[one(plan, "scene").name], plan.model, origins)
    else:
        NativeFiles.validate_project(plan, inputs)
    require(saved == receipt.saved_model and digest(results) == receipt.result_sha256, "saved native evidence changed")
    observed = intervals(results, contract=plan.output, source_sha256=digest(inputs[one(plan, "MET").name]),
                         sfi=inputs[one(plan, "SFI").name], utc_offset_minutes=site_offset(plan, inputs))
    require(observed == receipt.readback, "interval readback mismatch")
    if isinstance(weather, MetCoverage):
        require(weather.source_sha256 == observed.source_sha256 and not plan.output.mapped_wind,
                "MET source mismatch")
    elif weather is not None:
        verify_wind(weather, observed)
    _check_power(plan, inputs, observed)
    proofs = {"saved_model": saved.saved_sha256, "dependencies": fingerprint("native-inventory", plan.dependencies),
              "intervals": fingerprint("native-intervals", receipt.result_sha256, observed)}
    require(all(item.status == "verified" and proofs[item.check] == item.evidence_sha256 for item in receipt.findings),
            "missing or altered verification findings")


def _workspace_file(root, name, *, folder=None, source=None, field=None):
    safe_name(name)
    if folder:
        require(Path(name).name == name, "expected a native dependency filename")
        choices = {path for path in (root / folder / name, root / name) if path.is_file()}
    else:
        choices = {root / name} if (root / name).is_file() else set()
    if len(choices) != 1:
        reason = "ambiguous" if choices else "missing"
        message = f"{reason} native file {name}"
        if source:
            message += f" referenced by {source}"
        if field:
            message += f" ({field})"
        if folder:
            message += f" in {folder}"
        raise ValueError(message)
    path = choices.pop()
    require(path.resolve().is_relative_to(root.resolve()), "native path outside workspace")
    return path, read_regular(path, within=root)


def _project_references(base, prj, project_rows, vc, body):
    met = value(own_fields(single(project_rows, "pvProject")), "MeteoFileName")
    yield "MET", met, prj.name, "pvProject.MeteoFileName"
    yield "scene", prj.with_suffix(".SHD").name, prj.name, "<project>.SHD"
    arrays = [own_fields(array) for array in blocks(body, "pvSubArray")]
    for role, key in (("PAN", "PVModule"), ("OND", "GInverter")):
        refs = sorted({value(array, key) for array in arrays})
        require(refs, "project has no equipment reference")
        for reference in refs:
            yield role, reference, vc.name, f"pvSubArray.{key}"
    system = own_fields(single(body, "pvSystem"))
    batteries = [row.partition("=")[2].strip() for row in system
                 if row.partition("=")[0].strip().casefold() == "batteryfile"]
    require(len(batteries) <= 1, "ambiguous pvSystem.BatteryFile")
    if batteries and batteries[0]:
        yield "BTR", batteries[0], vc.name, "pvSystem.BatteryFile"
    site = single(project_rows, "pvSite")
    sit = next((row.partition("=")[2] for row in site if row.startswith("NomF=")), None)
    if not sit:
        candidates = list((base / FOLDERS["SIT"]).glob("*.SIT"))
        sit = candidates[0].name if len(candidates) == 1 else Path(met).with_suffix(".SIT").name
    yield "SIT", sit, prj.name, "pvSite.NomF"


def _project_files(root, project, variant):
    requested = Path(project)
    if not requested.suffix:
        requested = requested.with_suffix(".PRJ")
    require(requested.suffix.lower() == ".prj", "expected PRJ project")
    prj, data = _workspace_file(root, requested.as_posix(), folder="Projects" if len(requested.parts) == 1 else None)
    base = prj.parent.parent if prj.parent.name.casefold() == "projects" else prj.parent
    require(base.is_relative_to(root), "project dependencies outside workspace")
    if variant:
        code = Path(variant).suffix or "." + variant
        require(Path(variant).name.casefold() == (prj.stem + code).casefold() or variant == code[1:],
                "variant/project mismatch")
        if len(Path(variant).parts) > 1:
            require(root / Path(variant).parent == prj.parent, "variant is outside the selected project")
        require(len(code) == 4 and code.lower().startswith(".vc") and code[-1].isalnum(), "invalid variant")
        vc = prj.with_suffix(code)
    else:
        matches = list(prj.parent.glob(prj.stem + ".VC?"))
        require(len(matches) == 1, "select one project variant")
        vc = matches[0]
    saved = read_regular(vc, within=root)
    names = tuple(_project_references(base, prj, lines(data), vc, lines(saved)))
    assets = {"PRJ": (prj.name, data), "variant": (vc.name, saved)}
    counts = Counter(role for role, *_ in names)
    for role, name, source, field in names:
        key = role if counts[role] == 1 else f"{role}:{name}"
        assets[key] = name, _workspace_file(base, name, folder=FOLDERS[role], source=source, field=field)[1]
    return assets


def _wire_lines(template, fields, extra=""):
    indent = template[:len(template) - len(template.lstrip())] + extra
    ending = "\r\n" if template.endswith("\r\n") else "\n"
    return "".join(f"{indent}{field}{ending}" for field in fields)


def _patch_fields(source, rows, span, updates):
    first, stop = span
    positions = {}
    for index, row in own_field_rows(rows[first:stop]):
        key = row.partition("=")[0].strip()
        if key in updates or key == "WiringResistance":
            require(key not in positions, f"ambiguous wiring field: {key}")
            positions[key] = first + index
    missing = []
    for key, raw in updates.items():
        field = f"{key}={raw}"
        if key in positions:
            index = positions[key]
            source[index] = _wire_lines(source[index], (field,))
        elif key == "TargetLoss":
            if "WiringResistance" in positions:
                index = positions["WiringResistance"]
                source[index] += _wire_lines(source[index], (field,), "  ")
            else:
                missing.extend(("WiringResistance=TWiringResistance", "  " + field, "EndTags"))
        else:
            missing.append(field)
    source[first - 1] += _wire_lines(source[first - 1], missing, "  ")


def _ac_fields(length, material, section, runs):
    require(type(runs) is int and 1 <= runs <= 16, "invalid parallel cable runs")
    require(type(section) is int and section in domain.ISO60228_SECTIONS, "unsupported cable section")
    require(type(material) is str and material.lower() in ("copper", "aluminium"), "invalid cable material")
    equivalent = finite_number(length) / runs
    require(round(equivalent, 2) > 0, "invalid equivalent cable length")
    fields = dict(ACWireNoSect=domain.ISO60228_SECTIONS[section], ACWireLength=f"{equivalent:.1f}")
    return fields, effects.cable_definition(round(equivalent, 2), material, section)


def _cable_counts(rows, spans, total):
    """Accept one cable per native block or one per physical inverter."""
    if total and total == len(spans):
        return [1] * total
    sizes = [count(rows[start:rows.index("Children=Start", start, stop)], "NElements")
             for start, stop in spans]
    require(sizes and min(sizes) > 0 and total == sum(sizes),
            f"expected {len(spans)} InverterNode cables or {sum(sizes)} physical inverter cables")
    return sizes


def _inverter_edit(source, rows, start, stop, profiles):
    node = rows[start:stop]
    first, last = effects.cable_span(node)
    template = source[start + first]
    if len(profiles) == 1:
        return start + first, start + last, _wire_lines(template, profiles[0][1])
    # Clone the complete node, changing only the parent count and its cable.
    body = source[start:stop]
    index = next(i for i, row in enumerate(node) if row.partition("=")[0].strip() == "NElements")
    body[index] = _wire_lines(body[index], ("NElements=1",))
    prefix = source[start - 1] + "".join(body[:first])
    suffix = "".join(body[last:]) + source[stop]
    expanded = "".join(prefix + _wire_lines(template, definition) + suffix for _, definition in profiles)
    return start - 1, stop + 1, expanded


def _patch_ac(source, rows, cables):
    (base, end), = block_spans(rows, "pvCircuit")
    spans = [(base + start, base + stop) for start, stop in effects.inverter_spans(rows[base:end])]
    sizes = _cable_counts(rows, spans, len(cables))
    profiles = [_ac_fields(*cable) for cable in cables]
    default = profiles[0][0]
    (span,) = block_spans(rows, "pvMainArray")
    header = own_fields(rows[slice(*span)])
    flags = _flags(header) if any(row.partition("=")[0].strip() == "Flags" for row in header) else 0
    main = dict(default, ACWireMetal=cables[0][1].title(), Flags=f"${flags | 0x00200000:08X}")
    _patch_fields(source, rows, span, main)
    owners = {}
    edits = []
    offset = 0
    for (start, stop), size in zip(spans, sizes, strict=True):
        group = profiles[offset:offset + size]
        members = {int(row.partition("=")[2]) for row in rows[start:stop]
                   if row.partition("=")[0].strip() == "SubArrayId"}
        for key in members - {0}:
            owners[key] = default if size > 1 or key in owners else group[0][0]
        edits.append(_inverter_edit(source, rows, start, stop, group))
        offset += size
    return default, owners, edits


def _dc_fields(key, resistance, fraction):
    spec = domain.SubarrayResistanceSpec(str(key), resistance, fraction)
    # Both native fields describe the same fraction, including at rounding ties.
    percentage = f"{spec.stc_loss_fraction * 100:.3f}"
    return dict(RSCablageCh=f"{spec.resistance_mohm:.3f}", RSCablagePC=percentage,
                TargetLoss=f"{Decimal(percentage) / 100:.5f}")


def patch_variant_wiring(
    vc0_bytes: bytes, *,
    dc_by_subarray_mohm: Mapping[int, tuple[float, float]] | None = None,
    ac_by_inverter: Sequence[tuple[float, str, int, int]] | None = None,
) -> bytes:
    """Patch only the requested PVObject fields in a copy of an imported variant."""
    if not dc_by_subarray_mohm and ac_by_inverter is None:
        return vc0_bytes
    dc = dict(dc_by_subarray_mohm or {})
    require(all(type(key) is int and key > 0 for key in dc), "expected positive SubArrayId")
    source = vc0_bytes.decode("utf-8-sig").splitlines(keepends=True)
    rows = [line.strip() for line in source]
    edits = []
    if ac_by_inverter is not None:
        default, owners, edits = _patch_ac(source, rows, ac_by_inverter)
    seen = set()
    for span in block_spans(rows, "pvSubArray"):
        key = count(own_fields(rows[slice(*span)]), "SubArrayId")
        require(key > 0 and key not in seen, "duplicate or invalid SubArrayId")
        seen.add(key)
        updates = _dc_fields(key, *dc.pop(key)) if key in dc else {}
        if ac_by_inverter is not None:
            updates.update(owners.get(key, default))
        if updates:
            _patch_fields(source, rows, span, updates)
    require(not dc, f"unknown SubArrayId: {sorted(dc)}")
    for first, last, definition in reversed(edits):
        source[first:last] = [definition]
    return "".join(source).encode("utf-8-sig" if vc0_bytes.startswith(BOM_UTF8) else "utf-8")


def _role_assets(assets, role):
    direct = assets.get(role)
    if direct is not None:
        return (direct,)
    return tuple(value for key, value in sorted(assets.items()) if key.startswith(role + ":"))


def _native_strings(rows, components):
    equipment = {}
    for kind, name, data in components:
        fields = lines(data)
        model = value(fields, "Model")
        equipment[kind, name.casefold()] = model if kind == "PAN" else (model, count(fields, "NbMPPT"))
    arrays = {}
    for block in blocks(rows, "pvSubArray"):
        fields = own_fields(block)
        key = count(fields, "SubArrayId")
        panel = "PAN", value(fields, "PVModule").casefold()
        inverter = "OND", value(fields, "GInverter").casefold()
        require(key > 0 and key not in arrays and panel in equipment and inverter in equipment,
                "invalid native subarray reference")
        arrays[key] = equipment[panel], equipment[inverter], count(fields, "NModSerie"), *array_orientations(fields)
    strings, devices = [], []
    used = Counter()
    for node in _inverter_nodes(rows):
        require(len(devices) + node.size <= 100000, "oversized inverter list")
        for _ in range(node.size):
            device = f"INV{len(devices) + 1}"
            models = set()
            for mppt, (identifier, parallel) in enumerate(_trackers(node, 100000), 1):
                require(identifier in arrays, "unknown native subarray")
                module, inverter, series, orientations, first = arrays[identifier]
                models.add(inverter)
                require(len(strings) + parallel <= 100000, "oversized string list")
                for _ in range(parallel):
                    orientation = orientations[0] if used[identifier] < first else orientations[-1]
                    strings.append(domain.StringAssignment(f"S{len(strings) + 1}", f"plane-{orientation}",
                                                           module, series, device, mppt))
                    used[identifier] += 1
            require(len(models) == 1, "missing or inconsistent native inverter")
            devices.append(domain.Inverter(device, *models.pop()))
    return domain.Topology("native", tuple(strings)), tuple(devices)


def _axis(met, site):
    rows = lines(met.partition(b"VarMeteo, list of")[0])
    header = rows[:rows.index("PVObject_SiteMet=pvSite")]
    require(value(header, "SiteM") == site["name"] and number(header, "TimeShiftTotalMin") == 0
            and number(header, "PasAccum") == 60, "MET station or time step mismatch")
    start, end = (datetime.strptime(value(header, key), "%d/%m/%y %H:%M").replace(tzinfo=timezone.utc)
                  for key in ("DateDebF", "DateFinF"))
    require((start.month, start.day, start.hour) == (1, 1, 0) and end.year == start.year
            and (end.month, end.day, end.hour) == (12, 31, 23) and start.minute == end.minute == 0,
            "expected full-year hourly MET")
    offset = site["utc_offset_minutes"]
    require(number(single(rows, "pvSite"), "TimeZone") * 60 == offset, "MET and SIT time zones differ")
    return start.year, int(start.timestamp()) - 60 * offset, int((end - start).total_seconds() / 3600) + 1


def _optional_number(fields, key, default=None):
    if any(row.partition("=")[0].strip() == key for row in fields):
        return number(fields, key)
    return default


def _has_ac_wiring(circuit, header, arrays):
    return ("CableDefinition=Start" in circuit
            or any(_optional_number(fields, "ACWireLength", 0) > 0 for fields in (header, *arrays))
            or any(number([row], "ACWireLength") > 0 for row in circuit
                   if row.partition("=")[0].strip() == "ACWireLength"))


def _project_warnings(rows, limit, *, routed_dc=False):
    if limit is None:
        yield "Native project has no additional export limit"
    yield from _wiring_warnings(rows, routed_dc=routed_dc)


def _wiring_warnings(rows, *, routed_dc=False):
    main = single(rows, "pvMainArray")
    circuit = single(main, "pvCircuit")
    header = own_fields(main)
    arrays = [own_fields(array) for array in blocks(main, "pvSubArray")]
    has_ac = _has_ac_wiring(circuit, header, arrays)
    has_grid_wire = any(_optional_number(fields, key, 0) > 0
                        for fields in (header, circuit, *arrays) for key in ("MVWireLength", "HVWireLength"))
    if not has_ac and not has_grid_wire and "TransformerNode Start;" not in circuit:
        yield "导入工程交流线缆长度 ACWireLength=0 且未配置变压器/中压线缆，仿真未计入交流线损，请核对逆变器至配电柜/并网点的实际走线与截面"
    dc = [array for array in arrays if _optional_number(array, "RSCablagePC", 0) > 0]
    if any(_optional_number(array, "RSCablageCh") == 0 for array in dc):
        yield "导入工程直流线损百分比 RSCablagePC>0 但等效电阻 RSCablageCh=0，原生实算直流线损将为 0%，请核对各子阵毫欧电阻值"
    elif dc and not routed_dc:
        yield "导入工程直流线损按固定百分比/等效电阻建模，未按逐串实际走线复核，请结合现场桥架与回路长度确认"


def _project_record(assets):
    rows = lines(assets["variant"][1])
    site = NativeFiles.inspect_site(assets["SIT"][1])
    year, start, duration = _axis(assets["MET"][1], site)
    component_assets = [(role, name, data) for role in ("PAN", "OND")
                        for name, data in _role_assets(assets, role)]
    topology, devices = _native_strings(rows, component_assets)
    component_assets.extend(("BTR", name, data) for name, data in _role_assets(assets, "BTR"))
    kinds = {"PAN": "module", "OND": "inverter", "BTR": "battery"}
    components = tuple({"kind": kinds[role], "model": value(lines(data), "Model"), "file": name}
                       for role, name, data in component_assets)
    per_plane = Counter()
    for string in topology.strings:
        per_plane[string.plane_id] += string.module_count
    planes = []
    for block in read_orientations(rows):
        plane = f"plane-{count(block, 'NoOrient')}"
        tracking = value(block, "FieldType") in ("TrackHorizNSAxis", "UnlimTracking")
        tilt = 0.0 if tracking else float(number(block, "FieldTilt"))
        azimuth = float(number(block, "AxisAzim" if tracking else "FieldAzim"))
        planes.append(dict(plane_id=plane, tilt_deg=tilt, azimuth_deg=180 if azimuth == -180 else azimuth,
                           module_capacity=per_plane[plane]))
    system = own_fields(single(rows, "pvSystem"))
    limit = float(number(system, "PLimGrid")) if any(row.startswith("PLimGrid=") for row in system) else None
    record = dict(project=assets["PRJ"][0], variant=assets["variant"][0], site=site["name"], year=year,
                  utc_offset_minutes=site["utc_offset_minutes"], module=topology.strings[0].module_model,
                  inverter=devices[0].model, components=components, geometry=planes,
                  total_quantity=sum(per_plane.values()), export_limit_kw=limit,
                  unverified_items=list(_project_warnings(rows, limit)))
    return record, topology, devices, start, duration


def _project_model(assets, record, topology, devices):
    scope = Path(record["project"]).stem
    payload = json.dumps(record, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()
    source = domain.Source("project", "1", digest(payload), digest(assets["variant"][1]))
    facts = []

    def cite(key, field, observed, level="project", subject=scope):
        unit = domain.FIELD_SPECS[field].unit
        facts.append(domain.CandidateFact(key, key, "project", "1", field, str(observed), observed, unit, field,
                                          "declared", subject, level))
        return key

    cite("site", "site", record["site"])
    cite("offset", "utc_offset_minutes", record["utc_offset_minutes"])
    cite("quantity", "total_quantity", record["total_quantity"])
    limit = record["export_limit_kw"]
    evidence = cite("limit", "export_limit", limit) if limit is not None else None
    intent = domain.PhysicalIntent(record["site"], "site", digest(assets["MET"][1]), record["total_quantity"],
                                   "quantity", False, limit, evidence)
    planes = []
    for plane in record["geometry"]:
        key = plane["plane_id"]
        citation = cite(key, "geometry", key, "plane", key)
        planes.append(domain.Plane(**plane, geometry_fact_id=citation))
    equipment = []
    by_name = {name: data for name, data in assets.values()}
    for item in record["components"]:
        kind, name = item["kind"], item["model"]
        fact_id = cite(f"{kind}:{name}", "equipment", name, kind, name)
        data = by_name[item["file"]]
        equipment.append(domain.Equipment(kind, name, digest(data), fact_id))
    clear = domain.HoldSet(())
    ledger = domain.EvidenceLedger((source,), tuple(facts), "design", scope, tuple(f.fact_id for f in facts), clear)
    spec = domain.ProjectSpec(ledger, "fixed_ground", intent, tuple(planes), tuple(equipment),
                              domain.ProposedWiring(topology), None, clear)
    rows = lines(assets["variant"][1])
    main = single(rows, "pvMainArray")
    arrays = [own_fields(block) for block in blocks(main, "pvSubArray")]
    losses = (domain.Loss("dc_wiring", float(imported_dc_fraction(arrays))),
              domain.Loss("mismatch", float(number(arrays[0], "PMismMPP") / 100)))
    findings = (domain.Finding("pass", scope, ("quantity",), "Native circuit inventory"),)
    required = ("E_Grid", "EOutInv", "EArray", "IL_Imax", "IL_Pmax", "GlobInc")
    if _has_ac_wiring(single(main, "pvCircuit"), own_fields(main), arrays):
        required += ("EACOhmL",)
    if any(row.endswith("=pvGridStorage") for row in rows):
        required += ("EBatCh", "EBatDis", "SOC_End", "CL_Chrg", "CL_InvB")
    if any(row.endswith("=pvLoad") for row in rows):
        required += ("E_User", "EFrGrid", "EDirUse", "E_Miss")
    return domain.ModelPlan(spec, devices, losses, required, findings, clear)


@dataclass(frozen=True)
class MetCoverage:
    """Only the validated native clock is visible. Do not manufacture CSV measurements for MET."""

    source_sha256: str
    timestamps_utc: range
    cadence_seconds: int = 3600
    wind_m_s: None = None


def _rename_native(data, filename):
    header, marker, body = data.partition(b"PVObject_SiteMet=pvSite")
    rows = header.splitlines(keepends=True)
    for index, line in enumerate(rows):
        if line.partition(b"=")[0].strip() == b"NomF":
            previous = line.partition(b"=")[2].strip()
            require(previous, "empty native file reference")
            rows[index] = line.replace(previous, filename, 1)
    return b"".join(rows) + marker + body


class NativeFiles:
    """Pure file operations shared by installed and source-tree providers."""

    roots = staticmethod(catalog.discover_pvsyst_roots)
    resolve_component = staticmethod(catalog.resolve_component_path)
    inspect_component = staticmethod(catalog.inspect_component_file)
    normalize_nameplate = staticmethod(catalog.normalize_nameplate)
    layout = staticmethod(relative)
    compile = staticmethod(compile_field)
    validate = staticmethod(check_observations)

    @staticmethod
    def inspect_project_electrical(root, project, variant) -> dict[str, object]:
        """Read first-array component ratings and the physical inventory without materializing a run."""
        assets = _project_files(root, project, variant)
        main = single(lines(assets["variant"][1]), "pvMainArray")
        arrays = [own_fields(block) for block in blocks(main, "pvSubArray")]
        pan = lines(dict(_role_assets(assets, "PAN"))[value(arrays[0], "PVModule")])
        ond = lines(dict(_role_assets(assets, "OND"))[value(arrays[0], "GInverter")])
        subarrays = {}
        for array in arrays:
            key = count(array, "SubArrayId")
            require(key > 0 and key not in subarrays, "duplicate or invalid SubArrayId")
            series, strings = count(array, "NModSerie"), count(array, "NStringCh")
            require(series > 0 and strings > 0, "invalid DC string counts")
            subarrays[key] = dict(subarray_id=key, orientation_id=count(array, "NoOrientation"),
                                  modules_per_string=series, parallel_strings=strings, module_count=series * strings)
        return dict(pan_model=value(pan, "Model"), pan_vmp_v=float(number(pan, "Vmp")),
                    pan_imp_a=float(number(pan, "Imp")), pan_pmax_w=float(number(pan, "PNom")),
                    ac_power_kw=float(number(ond, "PNomConv")),
                    ac_voltage_v=float(_optional_number(ond, "VOutConv", 380)),
                    inverter_count=sum(node.size for node in _inverter_nodes(main)),
                    subarrays=[subarrays[key] for key in sorted(subarrays)])

    @staticmethod
    def project(root, project, variant, year, *, wiring_overrides=None):
        assets = _project_files(root, project, variant)
        if wiring_overrides is not None:
            name, data = assets["variant"]
            assets["variant"] = name, patch_variant_wiring(data, **wiring_overrides)
        record, topology, devices, start, duration = _project_record(assets)
        require(year is None or year == record["year"], "year differs from MET")
        rows = lines(assets["variant"][1])
        require(single(rows, "pvShading") == single(lines(assets["scene"][1]), "pvShading"),
                "project shading scene mismatch")
        model = _project_model(assets, record, topology, devices)
        # Keep the model reproducible from the files alone. Routing evidence changes the returned advice.
        if wiring_overrides and wiring_overrides.get("dc_by_subarray_mohm"):
            record["unverified_items"] = list(_project_warnings(rows, record["export_limit_kw"], routed_dc=True))
        output = domain.OutputContract(model.spec.intent.weather_sha256, model.required_observations,
                                       "gregorian", start, 3600, duration, False)
        assets["SFI"] = "Export.SFI", emit_sfi(output)
        deps = tuple(domain.Dependency(key.split(":", 1)[0], name, digest(data), True)
                     for key, (name, data) in assets.items())
        return model, Compilation(deps, output, tuple(assets.values())), record

    @staticmethod
    def validate_project(plan, inputs):
        check_inventory(plan, inputs)
        counts = Counter(item.role for item in plan.dependencies)
        assets = {item.role if counts[item.role] == 1 else f"{item.role}:{item.name}":
                  (item.name, inputs[item.name]) for item in plan.dependencies}
        record, topology, devices, start, duration = _project_record(assets)
        require(_project_model(assets, record, topology, devices) == plan.model
                and (start, duration) == (plan.output.start_utc, plan.output.interval_count),
                "native project or weather changed")
        require(single(lines(assets["variant"][1]), "pvShading") == single(lines(assets["scene"][1]), "pvShading"),
                "project shading scene mismatch")
        saved_model(plan, inputs)

    @staticmethod
    def ratings(model, panel=None, inverter=None, *, components=()):
        ratings = {}
        for kind, name, data in _component_inputs(model, panel, inverter, components):
            if kind == "BTR":
                continue
            rating = number(lines(data), "PNom" if kind == "PAN" else "PNomConv")
            require(rating > 0, "invalid equipment rating")
            ratings[kind, name] = rating
        dc = sum(s.module_count * ratings["PAN", s.module_model] for s in model.spec.wiring.topology.strings)
        ac = sum(ratings["OND", device.model] for device in model.inverters)
        return dict(dc_kwp=float(dc / 1000), ac_kw=float(ac))

    @staticmethod
    def capacity(model, inputs, dependencies):
        entries = []
        for dep in dependencies:
            if dep.role in ("PAN", "OND", "BTR"):
                entries.append((dep.role, value(lines(inputs[dep.name]), "Model"), inputs[dep.name]))
        return NativeFiles.ratings(model, components=tuple(entries))

    @staticmethod
    def discover_catalog(workspace_root, kind, *, query, project, source):
        roots = catalog.discover_pvsyst_roots(workspace_root)
        if source == "all":
            return catalog.search_catalog(workspace_root, kind, query=query, project=project, limit=2**63 - 1)
        # Restrict roots before deduplication so a local copy cannot hide a library entry.
        entries = []
        for index, root in enumerate(roots):
            builtin = any(part.casefold() == "dataro" for part in root.parts)
            label = "workspace" if not index else "pvsyst_builtin" if builtin else "pvsyst_user"
            if label == source:
                rows = catalog.search_catalog(root, kind, query=query, project=project, extra_roots=(),
                                              limit=2**63 - 1)
                for row in rows:
                    row["source"] = label
                    if index:
                        row["path"] = str(root / row["path"])
                entries.extend(rows)
        return entries

    @staticmethod
    def create_component(kind, nameplate):
        builder = {"PAN": "build_pan_text", "OND": "build_ond_text", "BTR": "build_btr_text"}[kind]
        normalized = catalog.normalize_nameplate(kind, nameplate)
        return getattr(catalog, builder)(**normalized).encode("utf-8")

    @staticmethod
    def station_file(root, reference, extension):
        ref = Path(reference)
        require(".." not in ref.parts and (ref.is_absolute() or not ref.anchor), "invalid station reference")
        name = ref if ref.suffix else ref.with_suffix(extension)
        require(name.suffix.lower() == extension, "wrong station file type")
        roots = catalog.discover_pvsyst_roots(root)
        direct = name if name.is_absolute() else root / name
        if direct.is_file():
            base = next((folder for folder in roots if direct.is_relative_to(folder)), None)
            require(base is not None and direct.resolve().is_relative_to(base), "unknown station root")
            read_regular(direct, within=base)
            return direct
        matches = [Path(item["path"]) for item in catalog.search_catalog(root, "sites", query=name.name, limit=2**63-1)
                   if item["name"].casefold() == name.name.casefold()]
        if not matches:
            raise FileNotFoundError(name.name)
        require(len(matches) == 1 and not name.is_absolute(), "ambiguous station name")
        return root / matches[0]

    @staticmethod
    def met_inputs(met, sit, station):
        site = NativeFiles.inspect_site(sit)
        require(site["name"] == station.site and site["utc_offset_minutes"] == station.offset
                and abs(site["latitude"] - station.latitude) <= 0.01
                and abs(site["longitude"] - station.longitude) <= 0.01
                and abs(site["elevation_m"] - station.elevation_m) <= 2, "station differs from SIT")
        _, start, count_hours = _axis(met, site)
        header = lines(met.partition(b"VarMeteo, list of")[0])
        for key, field, tolerance in (("Latitude", "latitude", 0.01), ("Longitude", "longitude", 0.01),
                                      ("Altitude", "elevation_m", 2)):
            require(abs(float(number(single(header, "pvSite"), key)) - site[field]) <= tolerance,
                    "MET and SIT station coordinates differ")
        converted = _rename_native(met, b"Station.MET")
        axis = MetCoverage(digest(converted), range(start, start + count_hours * 3600, 3600))
        return axis, converted, _rename_native(sit, b"Station.SIT")

    @staticmethod
    def inspect_site(data):
        site = single(lines(data), "pvSite")
        result = {"name": value(site, "Site")}
        for key, field in (("Latitude", "latitude"), ("Longitude", "longitude"), ("Altitude", "elevation_m"),
                           ("TimeZone", "utc_offset_minutes")):
            if any(row.partition("=")[0].strip() == key for row in site):
                observed = number(site, key)
                if key == "TimeZone":
                    require(observed * 60 == int(observed * 60), "invalid time zone")
                    result[field] = int(observed * 60)
                else:
                    result[field] = float(observed)
        return result


class WindowsEngine:
    files = NativeFiles()
    version = "8.1.7.49382"

    def __init__(self, executable: Path, workspace: Path, *, timeout=120):
        self.workspace = workspace.absolute()
        self.transport = PVsystCLI(executable.resolve(), timeout)

    @cached_property
    def runtime(self):
        runtime = Runtime(digest(read_regular(self.transport.executable)), 1)
        self.transport.validate(runtime)
        return runtime

    def convert(self, station, weather):
        series = normalize_weather(weather, latitude_deg=station.latitude, calendar="gregorian")
        return convert_station(self.transport, self.runtime, series, site=station.site, latitude=station.latitude,
                               longitude=station.longitude, altitude=station.altitude, country=station.country,
                               offset=station.offset)

    def backend(self, inputs, *, case_id, budget=None, replay=False):
        guard_path(self.workspace, within=self.workspace.parent)
        return NativeBackend(inputs=inputs, workspace=self.workspace / ("replay" if replay else "runs"),
                             transport=self.transport, case_sha256=case_id, budget=budget)

    def _run_root(self, receipt: NativeReceipt, replay: bool) -> Path:
        launch = receipt.attempts[-1].launch_id
        return self.workspace / ("replay" if replay else "runs") / launch / "PVsyst8.1_Data"

    def results(self, receipt: NativeReceipt, *, replay: bool = False) -> bytes:
        return read_regular(self._run_root(receipt, replay) / RESULT, within=self.workspace)

    def pdf_report(self, receipt: NativeReceipt, *, replay: bool = False) -> bytes | None:
        path = self._run_root(receipt, replay) / PDF_REPORT
        guard_path(path, within=self.workspace)
        if not path.exists():
            return None
        data = read_regular(path, within=self.workspace)
        require(data.startswith(b"%PDF-"), "invalid or missing official PDF report")
        return data
