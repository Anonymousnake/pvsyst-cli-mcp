"""Resolve direct design inputs and bind the resulting physical fields to their evidence."""

from collections import Counter, defaultdict
from dataclasses import dataclass, fields as members_of, replace
import json
import math
from typing import Literal

from .. import domain
from ..domain.evidence import equivalent
from ..domain.values import Value, finite_number, logical_name_key, require
from .effects import required_variables
from .electrical import validate_electrical
from .ground import GroundFitError, GroundOptions, plan_ground_layout
from .reconcile import reconcile
from .roof import RoofFitError, RoofOptions, plan_roof_layout
from .scene import _MIN_TABLE_GAP_M, _row_capacity, panel_dimensions, rack_sizes, resolve_scene, table_columns
from .wiring import (
    array_circuits, check_capacity, checked_circuits, component_pool, physical_inverters, study_components,
)

__all__ = ("Field", "evidence_holds", "resolve_fields", "solve", "placement")

_Source = domain.ExtractionBatch | domain.EvidenceLedger


@dataclass(frozen=True, slots=True)
class Field(Value):
    family: Literal["fixed_ground", "ci_roof"]
    tilt_deg: float
    azimuth_deg: float
    width_m: float
    depth_m: float
    elevation_m: float
    pitch_m: float
    module_width_m: float
    module_length_m: float
    columns: int
    rows: int
    wiring_loss: float
    mismatch: float

    def _check(self):
        require(self.columns > 0 and self.rows > 0, "invalid table dimensions")
        require(0 <= self.tilt_deg < 90 and -180 < self.azimuth_deg <= 180, "invalid survey orientation")
        require(self.elevation_m >= 0 and self.pitch_m >= 0, "invalid elevation or pitch")
        require(0 <= self.wiring_loss <= 1 and 0 <= self.mismatch <= 1, "invalid cited loss fraction")
        require(min(self.width_m, self.depth_m, self.module_width_m, self.module_length_m) > 0, "invalid field extent")


def evidence_holds(source: _Source, scope) -> domain.HoldSet:
    """Keep unit, extraction and physical conflicts separate from commercial inputs."""
    _, holds = reconcile(source, scope)
    return holds


def _counts(topology):
    counts = Counter()
    for run in topology.strings:
        counts[run.plane_id] += run.module_count
    return counts


def _dimensions(geometry):
    if geometry.boundary:
        x, y = zip(*geometry.boundary, strict=True)
        width, depth = max(x) - min(x), max(y) - min(y)
        for stated, actual in ((geometry.width_m, width), (geometry.depth_m, depth)):
            require(stated is None or math.isclose(stated, actual, abs_tol=1e-6),
                    f"dimensions disagree with boundary on {geometry.plane_id}")
        return width, depth
    require(geometry.width_m is not None and geometry.depth_m is not None,
            f"supply width_m and depth_m or boundary for {geometry.plane_id}")
    return geometry.width_m, geometry.depth_m


def _field(design, geometry, circuits, mount):
    size = panel_dimensions(circuits[0].module)
    width, depth = _dimensions(geometry)
    if mount:
        racks, pitch = rack_sizes(geometry, mount, circuits, width, depth, design.family)
        columns, rows = racks[0].columns, racks[0].rows
    else:
        quantity = sum(c.module_count for c in circuits)
        columns, rows, pitch = _fixed_grid(design, geometry, quantity, size, width, depth)
    tracking = mount.tracking if mount else None
    tilt = 0 if tracking else geometry.tilt_deg
    azimuth = tracking.axis_azimuth_deg if tracking else geometry.azimuth_deg
    return Field(design.family, tilt, 180 if azimuth == -180 else azimuth,
                 width, depth, geometry.elevation_m or 0, pitch, *size, columns, rows,
                 0.015 if design.wiring_loss is None else design.wiring_loss,
                 0.02 if design.mismatch is None else design.mismatch)


def _fixed_grid(design, geometry, quantity, size, width, depth):
    across, length = size
    rows = geometry.module_rows or 1
    require(quantity % rows == 0, f"{quantity} modules cannot fill {rows} rows per table")
    projected = rows * length * math.cos(math.radians(geometry.tilt_deg))
    pitch = geometry.pitch_m
    if pitch is None:
        pitch = projected + (0.5 if design.family == "fixed_ground" else 0)
    columns = geometry.table_columns
    if columns is None:
        columns = 1
        if not geometry.boundary and not geometry.exclusions:
            margin = 2 * geometry.setback_m
            columns = table_columns(quantity // rows, width - margin, across, depth - margin, projected, pitch)
    require(quantity % (columns * rows) == 0,
            f"{quantity} modules cannot fill complete {columns} x {rows} tables on {geometry.plane_id}")
    return columns, rows, pitch


def _origins(design, geometry, field, prior, mount):
    prefix = "geometry." if len(design.geometry) == 1 else f"geometry.{geometry.plane_id}."
    panel = prior.get("module")
    dimensions = {"module_width_m": "PAN.LargApp", "module_length_m": "PAN.LongApp"}
    for member in members_of(Field):
        key = member.name
        # Keep the original survey angles distinct from the resolved horizontal tracker axis.
        survey_angle = mount and mount.tracking and key in ("tilt_deg", "azimuth_deg")
        value = getattr(geometry if survey_angle else field, key)
        if key in dimensions:
            locator = dimensions[key]
            source = panel.source if panel and panel.kind == "document_fact" else locator
            yield domain.InputProvenance(prefix + key, str(value), "document_fact", source, locator)
            continue
        if key in ("family", "wiring_loss", "mismatch"):
            name = key
            given = getattr(design, key) is not None
        else:
            attr = {"columns": "table_columns", "rows": "module_rows"}.get(key, key)
            name = prefix + attr
            given = getattr(geometry, attr, None) is not None
            if key in ("azimuth_deg", "tilt_deg") and value == 0:
                given = False
        if name in prior:
            yield prior[name]
            continue
        source = {"pitch_m": "projected_table_depth", "width_m": "boundary",
                  "depth_m": "boundary"}.get(key, "default_" + key)
        yield domain.InputProvenance(name, str(value), "user_assumption" if given else "system_default",
                                     "user_input" if given else source)


def resolve_fields(
    design: domain.DirectDesignSpec,
    *,
    module: domain.NativeComponentSnapshot | None = None,
    topology: domain.Topology,
    components: tuple[domain.NativeComponentSnapshot, ...] = (),
) -> tuple[tuple[Field, ...], tuple[domain.InputProvenance, ...]]:
    """Derive all compiler fields from the survey, PAN dimensions and string inventory."""
    pool = component_pool(components, module)
    groups = defaultdict(list)
    for circuit in checked_circuits(design, topology, pool):
        groups[circuit.plane_id].append(circuit)
    require(groups.keys() == {g.plane_id for g in design.geometry}, "geometry and wiring plane mismatch")
    mounts = {m.plane_id: m for m in design.features.mounts} if isinstance(design, domain.DetailedDesignSpec) else {}
    prior = {item.parameter: item for item in design.provenance}
    fields = []
    origins = {}
    for geometry in design.geometry:
        circuits = groups[geometry.plane_id]
        mount = mounts.get(geometry.plane_id)
        field = _field(design, geometry, circuits, mount)
        fields.append(field)
        for item in _origins(design, geometry, field, prior, mount):
            origins[item.parameter] = item
        if len(circuits) > 1:
            for circuit in circuits:
                for name, value in zip(("LargApp", "LongApp"), panel_dimensions(circuit.module)):
                    parameter = f"subarrays.{circuit.id}.module.{name}"
                    origins[parameter] = domain.InputProvenance(parameter, str(value), "document_fact",
                                                                circuit.module.model, "PAN." + name)
    if design.export_limit_kw is None:
        grid = domain.InputProvenance("grid.export_limit_kw", "无额外限电", "system_default",
                                      "default_no_export_cap", "Verify the export setpoint at the grid connection.")
    else:
        grid = domain.InputProvenance("grid.export_limit_kw", f"{design.export_limit_kw:g} kW",
                                      "user_assumption", "user_input")
    origins[grid.parameter] = grid
    return tuple(fields), tuple(origins.values())


def _ring_key(points):
    if points and points[-1] == points[0]:
        points = points[:-1]
    vertices = tuple((round(finite_number(x), 6), round(finite_number(y), 6)) for x, y in points)
    require(len(set(vertices)) == len(vertices) >= 3, "invalid DXF ring")
    start = vertices.index(min(vertices))
    ordered = vertices[start:] + vertices[:start]
    return min(ordered, ordered[:1] + ordered[:0:-1])


def _drawing_inputs(ledger, facts, geometry, design):
    """Resolve the actual drawing first, then check its outline and holes together."""
    prefix = "geometry." if len(design.geometry) == 1 else f"geometry.{geometry.plane_id}."
    names = {item.source for item in design.provenance
             if item.parameter == prefix + "boundary" and item.kind == "document_fact"}
    if geometry.source_file is not None:
        names.add(geometry.source_file)
    require(len(names) <= 1, f"conflicting boundary sources for {geometry.plane_id}")
    name = next(iter(names), None)
    if name is None and geometry.layer is None:
        return ()
    require(geometry.boundary, f"missing DXF boundary for {geometry.plane_id}")
    if name is not None:
        documents = {logical_name_key(doc.display_name): doc for doc in ledger.documents}
        document = documents.get(logical_name_key(name))
        source = document.logical_id if document else name
    drawings = defaultdict(dict)
    boundaries = {}
    target = _ring_key(geometry.boundary)
    for fact in facts:
        if fact.field != "dxf_ring" or name is not None and fact.source_id != source:
            continue
        data = json.loads(fact.normalized)
        require(data.get("unit", "m") == "m", "DXF rings require metre units")
        key = _ring_key(data["vertices"])
        identity = fact.source_id, fact.revision
        drawings[identity][key] = fact.fact_id
        if key == target and geometry.layer in (None, data.get("layer", fact.applicability)):
            boundaries[identity] = fact.fact_id
    require(len(boundaries) == 1, f"missing or ambiguous DXF boundary for {geometry.plane_id}")
    identity, outline = boundaries.popitem()
    rings = drawings[identity]
    keys = tuple(map(_ring_key, geometry.exclusions))
    require(all(key in rings for key in keys), f"DXF rings for {geometry.plane_id} must share one drawing")
    return (outline, *(rings[key] for key in keys))


def _fact(facts, key, subject=None, *, scope=None, optional=False):
    items = [f for f in facts if f.field == key and (scope is None or f.scope == scope)
             and (subject is None or f.applicability == subject)]
    if not items and optional:
        return None
    require(items and equivalent(items), "missing or conflicting " + key)
    return min(items, key=lambda f: f.fact_id)


def _equipment(ledger, facts, components):
    entries = []
    files = {d.logical_id for d in ledger.documents if d.display_name.lower().endswith((".pan", ".ond", ".btr"))}
    sources = {(s.source_id, s.revision): s for s in ledger.sources}
    equipment = defaultdict(list)
    for fact in facts:
        if fact.field == "equipment":
            equipment[fact.scope, fact.normalized].append(fact)
    require(len(components) != 2 or len(equipment) == 2, "conflicting equipment")
    for snapshot in components:
        kind = {"PAN": "module", "OND": "inverter", "BTR": "battery"}[snapshot.kind]
        matches = equipment[kind, snapshot.model]
        require(matches, f"equipment identity mismatch: {snapshot.model}")
        direct = {"input:" + kind, f"input:{kind}:{snapshot.model}"}
        bound = [f for f in matches if f.source_id in direct or f.source_id in files]
        for citation in bound:
            source = sources[citation.source_id, citation.revision]
            require(source.sha256 == snapshot.sha256, f"equipment digest mismatch: {snapshot.model}")
        fact = min(bound or matches, key=lambda f: f.fact_id)
        entries.append(domain.Equipment(kind, snapshot.model, snapshot.sha256, fact.fact_id))
    return tuple(entries)


def _derived(key, value, subject, scope, inputs, rule):
    basis = inputs[0]
    ids = tuple(dict.fromkeys(item.fact_id for item in inputs))
    identity = domain.fingerprint("modeling", key, value, subject, ids, rule)
    fact = domain.CandidateFact(identity, rule, basis.source_id, basis.revision, key, str(value), value,
                                domain.FIELD_SPECS[key].unit, "modeling." + rule, "declared", subject, scope)
    return fact, domain.Derivation(identity, ids, rule)


def _bind_geometry(ledger, facts, design, fields, topology, modules):
    by_id = {fact.fact_id: fact for fact in facts}
    counts = _counts(topology)
    losses = tuple(f for f in facts if f.field in ("wiring_loss", "mismatch"))
    planes, derived = [], []
    for geometry, field in zip(design.geometry, fields, strict=True):
        key = geometry.plane_id
        survey = _fact(facts, "geometry", key)
        require(survey.normalized == domain.canonical_bytes(geometry).decode(), f"geometry mismatch for {key}")
        applied = tuple(f for f in losses if f.applicability in (design.scope, key))
        for fact in applied:
            require(fact.normalized == getattr(field, fact.field), f"conflicting {fact.field}")
        rings = _drawing_inputs(ledger, facts, geometry, design)
        models = dict.fromkeys(s.module_model for s in topology.strings if s.plane_id == key)
        inputs = (survey, *(modules[m] for m in models), *applied, *(by_id[i] for i in rings))
        derived.append(_derived("geometry", domain.canonical_bytes(field).decode(), key, "plane", inputs, "field"))
        planes.append(domain.Plane(key, field.tilt_deg, field.azimuth_deg, counts[key], derived[-1][0].fact_id))
    return tuple(planes), derived


def _intent(design, facts, topology, weather, wind, derived, plant):
    site = _fact(facts, "site")
    require(design.site is None or site.normalized == design.site.name, "site identity mismatch")
    count = sum(s.module_count for s in topology.strings)
    total = _fact(facts, "total_quantity", optional=True)
    if total is None:
        inputs = tuple(f for f in facts if f.field in ("geometry", "equipment"))
        derived.append(_derived("total_quantity", count, design.scope, "project", inputs, "topology"))
        total = derived[-1][0]
    require(total.normalized == count, f"total_quantity {total.normalized} conflicts with topology total {count}")
    limit = _fact(facts, "export_limit", optional=True)
    require((limit.normalized if limit is not None else None) == design.export_limit_kw,
            "conflicting export_limit_kw")
    args = (site.normalized, site.fact_id, weather, count, total.fact_id, wind,
            design.export_limit_kw, limit.fact_id if limit is not None else None)
    if plant is not None:
        return domain.DetailedIntent(*args, plant=plant)
    return domain.PhysicalIntent(*args)


def _bind_temperatures(design, modules, facts, derived, topology):
    for field, value in (("cell_min_temperature", design.min_cell_c),
                         ("cell_max_temperature", design.max_cell_c)):
        if value is None:
            continue
        for model, module in modules.items():
            plane = next((s.plane_id for s in topology.strings if s.module_model == model), None)
            if plane is not None:
                survey = _fact(facts, "geometry", plane)
                derived.append(_derived(field, value, model, "module", (survey, module), field))


def _circuits(design, topology, facts, parent):
    require((design.purpose == "revision") == (parent is not None), "provide a parent only for revisions")
    if design.wiring.topology is not None:
        require(design.wiring.topology == topology, "topology differs from supplied circuits")
    else:
        # Revalidate the caller's supplied topology against the typed string and device counts.
        replace(design.wiring, topology=topology)
    runs = {s.string_id for s in topology.strings}
    require(not any(f.field == "string_state" and f.normalized == "disconnected" and f.applicability in runs
                    for f in facts), "cannot energize disconnected strings")
    if design.purpose == "as_built":
        installed = tuple(f.fact_id for f in facts if f.field == "installed_wiring")
        return domain.InstalledWiring(topology, installed), None
    if parent is None:
        return domain.ProposedWiring(topology), None
    original = _verified_parent(parent)
    require(original.ledger.scope == design.scope, "unrelated parent scope")
    prior = original.wiring.topology.topology_id
    return domain.ProposedWiring(topology, prior), domain.ParentLineage(original.spec_id, prior)


def _verified_parent(parent):
    require(type(parent) is domain.NativeReceipt, "require a verified parent receipt")
    variant, = (item for item in parent.execution.dependencies if item.role == "variant")
    proofs = {"saved_model": variant.sha256, "dependencies": domain.fingerprint("native-inventory", parent.execution.dependencies),
              "intervals": domain.fingerprint("native-intervals", parent.result_sha256, parent.readback)}
    require(parent.saved_model.saved_sha256 == variant.sha256
            and all(item.status == "verified" and item.evidence_sha256 == proofs[item.check] for item in parent.findings),
            "require a verified parent receipt")
    return parent.execution.model.spec


def _grid(design, facts, components, devices):
    capacity = _fact(facts, "approved_capacity", optional=True)
    approved = design.approved_capacity_kw
    require((capacity.normalized if capacity else None) == approved, "conflicting approved_capacity_kw")
    if approved is not None:
        check_capacity(devices, components, approved)
        if design.export_limit_kw is not None:
            require(design.export_limit_kw <= approved, "export_limit_kw exceeds approved_capacity_kw")
        storage = design.features.storage if isinstance(design, domain.DetailedDesignSpec) else None
        if storage and storage.grid_limit_kw is not None:
            require(storage.grid_limit_kw <= approved, "grid_limit_kw exceeds approved_capacity_kw")


def _check_ports(topology):
    ports = defaultdict(set)
    groups = defaultdict(set)
    for string in topology.strings:
        ports[string.inverter_id].add(string.mppt)
        groups[string.inverter_id, string.mppt].add(string.plane_id)
    for ids in ports.values():
        require(max(ids) == len(ids), "cannot renumber sparse physical MPPTs")
    require(all(len(group) == 1 for group in groups.values()), "different planes require independent MPPTs")
    return sorted(ports)


def _losses(field):
    return domain.Loss("dc_wiring", field.wiring_loss), domain.Loss("mismatch", field.mismatch)


def _pv_findings(spec, devices, components):
    """Qualify the complete PV circuit independently of the AC-coupled battery bank."""
    if any(c.kind == "BTR" for c in components):
        equipment = tuple(e for e in spec.equipment if e.kind != "battery")
        components = tuple(c for c in components if c.kind != "BTR")
        intent = replace(spec.intent, plant=replace(spec.intent.plant, storage=None))
        spec = replace(spec, equipment=equipment, intent=intent)
    return list(validate_electrical(spec, devices, components=components))


def _model(spec, facts, design, components, fields):
    if isinstance(spec.intent, domain.DetailedIntent):
        devices = physical_inverters(array_circuits(design, spec.wiring.topology, components))
    else:
        inverter = components[1]
        ids = _check_ports(spec.wiring.topology)
        devices = tuple(domain.Inverter(name, inverter.model, inverter.mppt_count) for name in ids)
    _grid(design, facts, components, devices)
    findings = _pv_findings(spec, devices, components)
    failures = [item.detail for item in findings if item.status == "hard_infeasible"]
    require(not failures, "hard_infeasible: " + "; ".join(failures))
    storage = spec.intent.plant.storage if isinstance(spec.intent, domain.DetailedIntent) else None
    if spec.intent.export_limit_kw is None and not (storage and storage.grid_limit_kw is not None):
        findings.append(domain.Finding("review", design.scope, (spec.intent.site_fact_id,),
                                       "No additional export cap applied. Verify the grid setpoint."))
    if spec.family == "ci_roof":
        for plane in spec.planes:
            if not any(f.field == "roof_section" and f.applicability == plane.plane_id for f in facts):
                findings.append(domain.Finding("review", plane.plane_id, (plane.geometry_fact_id,),
                                               "Verify roof sections and structural loading."))
    variables = ("E_Grid", "EOutInv", "EArray", "IL_Imax", "IL_Pmax", "GlobInc")
    if isinstance(spec.intent, domain.DetailedIntent):
        variables = required_variables(spec.intent.plant, mapped_wind=spec.intent.mapped_wind,
                                       export_limit_kw=spec.intent.export_limit_kw)
    elif spec.intent.mapped_wind:
        variables += ("WindVel",)
    return domain.ModelPlan(spec, devices, _losses(fields[0]), variables, tuple(findings), spec.holds)


def solve(
    design: domain.DirectDesignSpec,
    *,
    ledger: domain.EvidenceLedger,
    components: tuple[domain.NativeComponentSnapshot, ...],
    topology: domain.Topology,
    weather_digest: domain.Digest,
    mapped_wind: bool,
    candidate_id: str = "base",
    parent: domain.NativeReceipt | None = None,
    load: domain.LoadSeries | None = None,
) -> tuple[domain.ModelPlan, tuple[Field, ...]]:
    """Build a cited, placeable model from the prepared design and expanded wiring."""
    require(ledger.purpose == design.purpose, "wrong design purpose")
    detailed = isinstance(design, domain.DetailedDesignSpec)
    if detailed:
        require(any(c.kind == "BTR" for c in components) == (design.features.storage is not None),
                "supply BTR equipment exactly when storage is requested")
        components = study_components(design, components)
    else:
        require(tuple(c.kind for c in components) == ("PAN", "OND"), "supply PAN and OND in order")
    facts, holds = reconcile(ledger, design.scope, candidate_id=candidate_id)
    require(not holds.prohibits("launch"), "; ".join(h.code + ": " + h.remedy for h in holds.holds))
    fields, _ = resolve_fields(design, topology=topology, components=components)
    equipment = _equipment(ledger, facts, components)
    modules = {e.model: ledger.cite(e.fact_id, "equipment") for e in equipment if e.kind == "module"}
    planes, derived = _bind_geometry(ledger, facts, design, fields, topology, modules)
    plant = resolve_scene(design, fields, topology, components, ledger=ledger, load=load) if detailed else None
    intent = _intent(design, facts, topology, weather_digest, mapped_wind, derived, plant)
    _bind_temperatures(design, modules, facts, derived, topology)
    wiring, lineage = _circuits(design, topology, facts, parent)
    additions, links = zip(*derived, strict=True)
    bound = domain.with_derived_facts(ledger, additions, links)
    spec = domain.ProjectSpec(bound, design.family, intent, planes, equipment, wiring, lineage, bound.holds)
    model = _model(spec, facts, design, components, fields)
    placement(model, fields)
    return model, fields


def _geometry(ledger, plane, field):
    citation = ledger.cite(plane.geometry_fact_id, "geometry")
    require(citation.normalized == domain.canonical_bytes(field).decode(), "survey changed after solving")
    link = next((item for item in ledger.derivations if item.fact_id == citation.fact_id), None)
    require(link and link.rule == "field", "missing field derivation")
    survey = ledger.cite(link.input_ids[0], "geometry")
    geometry = domain.decode_value(domain.GeometrySpec, json.loads(survey.normalized))
    require(geometry.plane_id == plane.plane_id == survey.applicability, "wrong survey plane")
    return geometry


def _roof_tables(plane, field, geometry, boundary, count):
    length = field.rows * field.module_length_m
    projected = length * math.cos(math.radians(plane.tilt_deg))
    gap = field.pitch_m - projected if field.pitch_m else 0
    require(gap >= -1e-9 or count == 1, "roof pitch below projected table depth")
    raised = geometry.pitch_m is not None and gap > 1e-9
    mounting = "raised" if raised else "flush"
    local = replace(plane, azimuth_deg=0, module_capacity=count)

    def pack(row_gap):
        col_gap = _MIN_TABLE_GAP_M if count > 1 else 0
        options = RoofOptions(field.columns * field.module_width_m, length, col_gap, row_gap,
                              geometry.setback_m, geometry.clearance_m, field.elevation_m, mounting)
        return plan_roof_layout(boundary, geometry.exclusions, plane=local, options=options)

    if count > 1 and not raised:
        try:
            tables = pack(_MIN_TABLE_GAP_M)
            if len(tables) >= count:
                return tuple(table[0] for table in tables[:count])
        except RoofFitError:
            pass
    tables = pack(gap if raised else 0)
    return tuple(table[0] for table in tables[:count])


def _ground_tables(plane, field, geometry, boundary, count):
    cutouts = geometry.exclusions
    if cutouts and geometry.clearance_m:
        from pvsyst_auto.native.kernel import offset_polygon_2d_rs

        cutouts = tuple(tuple(map(tuple, offset_polygon_2d_rs(ring, geometry.clearance_m))) for ring in cutouts)
    rectangle = not geometry.boundary and not cutouts
    options = GroundOptions(plane.tilt_deg, 0, field.pitch_m, field.module_width_m, field.module_length_m,
                            field.rows, field.elevation_m, setback_m=geometry.setback_m,
                            max_table_columns=None if rectangle else geometry.table_columns)
    tables = plan_ground_layout(boundary, cutouts, options=options)
    width = field.columns * field.module_width_m
    step = width + _MIN_TABLE_GAP_M
    points = []
    for table in tables:
        left = min(p[0] for p in table)
        # The kernel rounds strips down to whole modules. Only a clear rectangle has a known free remainder.
        right = field.width_m - geometry.setback_m if rectangle else max(p[0] for p in table)
        front = -max(p[1] for p in table)
        if points and abs(points[-1][1] - front) <= 1e-7:
            left = max(left, points[-1][0] + step)
        fit = _row_capacity(right - left, width, _MIN_TABLE_GAP_M)
        for index in range(fit):
            points.append((left + index * step, front, field.elevation_m))
            if len(points) == count:
                return tuple(points)
    return tuple(points)


def _local_tables(plane, field, geometry):
    boundary = geometry.boundary or ((0., 0.), (field.width_m, 0.), (field.width_m, field.depth_m), (0., field.depth_m))
    quantity = field.columns * field.rows
    count, remainder = divmod(plane.module_capacity, quantity)
    require(not remainder, "incomplete table inventory")
    pack = _roof_tables if field.family == "ci_roof" else _ground_tables
    try:
        points = pack(plane, field, geometry, boundary, count)
    except (GroundFitError, RoofFitError):
        points = ()
    require(len(points) == count, f"{plane.plane_id}: maximum {len(points) * quantity} modules, "
                                  f"target {plane.module_capacity} modules")
    return points


def placement(model, field):
    """Return one XYZ sequence for a single plane, or one sequence per plane."""
    spec = model.spec
    fields = (field,) if isinstance(field, Field) else field
    require(len(fields) == len(spec.planes), "wrong number of fields")
    groups = []
    solved = defaultdict(list)
    if isinstance(spec.intent, domain.DetailedIntent):
        plant = spec.intent.plant
        planes = {a.id: a.plane_id for a in plant.arrays}
        for table in plant.tables:
            solved[planes[table.array_id]].append(table.origin_m)
    for plane, survey in zip(spec.planes, fields, strict=True):
        geometry = _geometry(spec.ledger, plane, survey)
        require(_losses(survey) == model.losses and survey.family == spec.family, "field differs from model")
        require(geometry.origin_m is not None or geometry.boundary or len(fields) == 1,
                "missing plane_origin for multi-plane site")
        if solved:
            groups.append(tuple(solved[plane.plane_id]))
            continue
        origin = geometry.origin_m or (0., 0.)
        angle = math.radians(plane.azimuth_deg)
        cosine, sine = math.cos(angle), math.sin(angle)
        points = _local_tables(plane, survey, geometry)
        world = ((origin[0] + across * cosine + uphill * sine,
                  origin[1] - across * sine + uphill * cosine, height)
                 for across, uphill, height in points)
        if survey.family == "ci_roof":
            world = ((-east + 0.0, -north + 0.0, height + 0.0) for east, north, height in world)
        groups.append(tuple(world))
    require(solved or len({point for group in groups for point in group}) == sum(map(len, groups)),
            "overlapping table origins: check survey coordinates")
    return groups[0] if len(groups) == 1 else tuple(groups)
