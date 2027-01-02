"""Inspect files and prepare direct engineering inputs with traceable origins."""

from dataclasses import dataclass, fields, replace
from decimal import Decimal
import json
import math
from types import MappingProxyType

from .. import domain
from ..domain import DirectDesignSpec, InputProvenance, fingerprint, require
from . import bundle, claims, policy, registers
from .bundle import Decoded, Document, Station
from .design import feature_origins
from .tokens import Evidence, Token


def _one(items, label, *, optional=False):
    values = tuple(items)
    if optional and not values:
        return None
    require(len(values) == 1, f"missing or ambiguous {label}")
    return values[0]


@dataclass(frozen=True, slots=True)
class Inspection:
    scope: str
    documents: tuple[Document, ...]
    ledger: domain.EvidenceLedger
    decoded: tuple[Decoded, ...]
    blocks: tuple[domain.SourceBlock, ...]
    block_texts: MappingProxyType[int, str]
    station: Station | None

    @property
    def intake_state(self) -> domain.IntakeState:
        return "blocked" if self.ledger.holds.prohibits("launch") else "ready"

    @property
    def conflicts(self):
        return self.ledger.conflicts

    @property
    def holds(self):
        return self.ledger.holds

    @property
    def extraction_gaps(self):
        return self.ledger.extraction_gaps

    @property
    def evidence_id(self):
        return self.ledger.evidence_id

    @property
    def batch(self):
        return domain.ExtractionBatch(self.ledger.sources, self.ledger.facts, self.ledger.diagnostics)

    def site(self) -> Station:
        require(self.station is not None, "missing station")
        return self.station

    def weather(self) -> domain.WeatherSeries:
        return _one((d.series for d in self.decoded if isinstance(d.series, domain.WeatherSeries)), "weather")

    def load(self) -> domain.LoadSeries:
        series = self.optional_load()
        require(series is not None, "missing load")
        return series

    def optional_load(self) -> domain.LoadSeries | None:
        return _one((d.series for d in self.decoded if isinstance(d.series, domain.LoadSeries)), "load", optional=True)

    def register(self, installed: bool) -> tuple[domain.Topology, tuple[registers.CircuitRow, ...]]:
        require(type(installed) is bool, "expected installation status")
        return _one((d.register for d in self.decoded if d.register and (d.document.kind == "installed") == installed),
                    "circuit register")

    def document(self, kind: str) -> Document:
        return _one((d.document for d in self.decoded if kind in (d.document.kind, d.format)), "document")


@dataclass(frozen=True, slots=True)
class PreparedDesign:
    design: DirectDesignSpec | domain.DetailedDesignSpec
    ledger: domain.EvidenceLedger
    station: Station
    weather: domain.WeatherSeries
    module: domain.NativeComponentSnapshot
    inverter: domain.NativeComponentSnapshot
    documents: tuple[Document, ...]
    load: domain.LoadSeries | None = None
    provenance: tuple[InputProvenance, ...] = ()
    unverified_items: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    components: tuple[domain.NativeComponentSnapshot, ...] = ()


def _table_register(item, scope):
    kind = registers.register_format(item.view)
    if not kind:
        return item
    doc = item.document
    try:
        if kind == "leads":
            return replace(item, format=kind, machine=True, leads=registers.extract_leads(doc.data))
        topology, rows = registers.extract_circuit_register(doc.data, source_id=doc.logical_id, revision=doc.revision)
        book = Evidence(doc.source(scope), scope)
        if doc.kind == "installed":
            book.add(Token(book.source.sha256, "register"), "installed_wiring", topology.topology_id,
                     "installed", "project", scope)
            for row in rows:
                if row.terminal is not None:
                    run = row.assignment
                    endpoint = json.dumps([run.string_id, run.inverter_id, str(run.mppt), row.terminal])
                    book.add(Token(endpoint, row.locator), "installed_wiring", endpoint, "installed", "project", scope)
        return replace(item, format=kind, machine=True, register=(topology, rows), facts=tuple(book.facts))
    except ValueError as error:
        gap = domain.ExtractionGap(doc.logical_id, "extraction_gap", "register", str(error))
        return replace(item, format=kind, gaps=(gap,))


def _decode(scope, documents):
    return tuple(_table_register(d, scope) if d.format == "table" else d
                 for d in bundle.extract_documents(scope, documents))


def _ledger(scope, purpose, decoded, inputs=()):
    sources = tuple(d.document.source(scope) for d in decoded) + tuple(book.source for book in inputs)
    facts = tuple(f for item in (*decoded, *inputs) for f in item.facts)
    documents = tuple(d.document.source_document() for d in decoded)
    gaps = tuple(gap for d in decoded for gap in d.gaps)
    tariffs = tuple((d.document.logical_id, band) for d in decoded for band in d.tariffs)
    return policy.resolve(scope, purpose, sources, facts, documents, gaps, tariffs)


def inspect_documents(scope: str, documents: tuple[Document, ...]) -> Inspection:
    decoded = _decode(scope, documents)
    station = _one((d.station for d in decoded if d.station), "station", optional=True)
    blocks, texts = bundle.source_blocks(decoded)
    return Inspection(scope, tuple(d.document for d in decoded), _ledger(scope, "design", decoded),
                      decoded, blocks, texts, station)


def _station(site, decoded):
    file = _one((d for d in decoded if d.station), "station", optional=True)
    observed = file.station if file else None
    if site is not None:
        country = site.country or (observed.country if observed else "XX")
        supplied = Station(site.name, site.latitude, site.longitude, site.elevation_m, site.utc_offset_minutes,
                           site.calendar, site.cadence_seconds, country)
        require(observed is None or observed == supplied, "conflicting station inputs")
        return supplied, file
    require(observed is not None, "missing station")
    return observed, file


def _select(label, supplied, matches, *, optional=False):
    item = _one(matches, label, optional=True)
    if item is None:
        require(optional or supplied is not None, f"missing {label}")
        return supplied, None
    observed = item.component or item.series
    require(supplied is None or observed == supplied, f"conflicting {label} inputs")
    return observed, item.document.name


def _inventory(decoded, snapshots):
    inventory = {}
    sources = {}
    for item in decoded:
        if item.component:
            snapshot = item.component
            key = snapshot.kind, snapshot.model
            require(snapshot.model, f"missing model in {item.document.name}")
            require(inventory.setdefault(key, snapshot) == snapshot, f"conflicting {snapshot.kind} {snapshot.model}")
            require(snapshot.kind != "BTR" or key not in sources, "ambiguous BTR documents")
            sources[key] = item.document
    for snapshot in snapshots:
        require(type(snapshot) is domain.NativeComponentSnapshot and snapshot.kind in ("PAN", "OND", "BTR")
                and snapshot.model, "invalid equipment snapshot")
        key = snapshot.kind, snapshot.model
        require(snapshot.kind != "BTR" or key not in inventory, "ambiguous BTR snapshots")
        require(inventory.setdefault(key, snapshot) == snapshot, f"conflicting {snapshot.kind} {snapshot.model}")
    return inventory, sources


def _bind_arrays(design, inventory, sources, origins):
    # Source files need not have the same name as the model on the nameplate.
    aliases = {(kind, f"{model}.{kind}"): model for kind, model in inventory}
    aliases.update({(kind, doc.name): model for (kind, model), doc in sources.items()})
    aliases.update({(kind, doc.logical_id): model for (kind, model), doc in sources.items()})
    arrays = []
    used = {}
    for array in design.features.subarrays:
        refs = {}
        for label in ("module", "inverter"):
            ref = getattr(array, label)
            name = f"subarrays.{array.id}.{label}"
            model = aliases.get((ref.kind, ref.source_id), ref.source_id)
            key = ref.kind, model
            require(key in inventory, f"{name}: missing {ref.kind} source {ref.source_id}")
            refs[label] = replace(ref, source_id=model)
            require(used.setdefault(key, refs[label]) == refs[label], f"{name}: conflicting MPPT limits")
            origins.append(_origin(name, model, document=sources[key].name if key in sources else None))
            for field in ("imax_mppt_a", "isc_max_mppt_a"):
                value = getattr(ref, field)
                if value is not None:
                    origins.append(_origin(name + "." + field, f"{_number(value)} A"))
        arrays.append(replace(array, **refs))
    require(used.keys() == {k for k in inventory if k[0] != "BTR"}, "unreferenced equipment in subarray inputs")
    return replace(design, features=replace(design.features, subarrays=tuple(arrays)))


def _bind_battery(design, inventory, sources, origins):
    storage = design.features.storage if isinstance(design, domain.DetailedDesignSpec) else None
    key = _one((k for k in inventory if k[0] == "BTR"), "BTR", optional=True)
    if key is None:
        require(not storage or storage.battery is None, "storage.battery: missing BTR source")
        return design
    require(storage is not None, "BTR requires storage")
    model = inventory[key].model
    doc = sources.get(key)
    aliases = {model, f"{model}.BTR"}
    if doc:
        aliases.update((doc.name, doc.logical_id))
    require(storage.battery is None or storage.battery.source_id in aliases, "storage.battery: conflicting BTR source")
    origins.append(_origin("storage.battery", model, document=doc.name if doc else None))
    storage = replace(storage, battery=domain.ComponentRef("BTR", model))
    return replace(design, features=replace(design.features, storage=storage))


def _equipment(design, decoded, snapshots):
    inventory, sources = _inventory(decoded, snapshots)
    origins, books = [], []
    arrays = isinstance(design, domain.DetailedDesignSpec) and design.features.subarrays
    if arrays:
        design = _bind_arrays(design, inventory, sources, origins)
    design = _bind_battery(design, inventory, sources, origins)
    components = []
    for label, kind in (("module", "PAN"), ("inverter", "OND"), ("battery", "BTR")):
        selected = [key for key in inventory if key[0] == kind]
        require(selected or kind == "BTR", f"missing {kind}")
        require(arrays or len(selected) <= 1, f"conflicting {kind} inputs")
        for key in selected:
            snapshot = inventory[key]
            components.append(snapshot)
            if not arrays and kind != "BTR":
                origins.append(_origin(label, snapshot.model, document=sources[key].name if key in sources else None))
            if key not in sources:
                books.append(_component_book(design.scope, label, snapshot, multiple=len(selected) > 1))
    return design, tuple(components), origins, books


def _wiring(design, decoded, components):
    wiring = design.wiring
    item = _one((d for d in decoded if d.register), "circuit register", optional=True)
    if item:
        topology = item.register[0]
        require(wiring.topology is None or wiring.topology.strings == topology.strings, "conflicting wiring inputs")
        require(design.purpose != "as_built" or item.document.kind == "installed", "expected installed wiring")
        wiring = replace(wiring, topology=topology)
    if wiring.topology:
        models = {c.model for c in components if c.kind == "PAN"}
        require(all(s.module_model in models for s in wiring.topology.strings), "wiring model mismatch")
    return wiring, item.document.name if item else None


def _resolved_design(design, station, decoded, wiring):
    site = domain.SiteSpec(station.site, station.latitude, station.longitude, station.elevation_m,
                           station.offset, station.country, station.calendar, station.cadence_seconds)
    geometry = claims.geometry_from_drawings(design.geometry, decoded)
    return replace(design, site=site, geometry=geometry, wiring=wiring,
                   total_quantity=design.total_quantity if design.total_quantity is not None else wiring.module_count,
                   wiring_loss=0.015 if design.wiring_loss is None else design.wiring_loss,
                   mismatch=0.02 if design.mismatch is None else design.mismatch)


def _direct_book(scope, label, value, digest=None):
    identity = fingerprint("direct-input", label, value)
    return Evidence(domain.Source("input:" + label, "1", digest or identity, identity), scope)


def _project_facts(book, design, site_file):
    if site_file is None:
        for key in ("name", "latitude", "longitude", "elevation_m", "utc_offset_minutes", "calendar", "cadence_seconds"):
            value = getattr(design.site, key)
            book.add(Token(str(value), "site." + key), "site" if key == "name" else key, value,
                     "declared", "project", book.project)
    for key, value in (("export_limit", design.export_limit_kw), ("approved_capacity", design.approved_capacity_kw),
                       ("total_quantity", design.total_quantity), ("wiring_loss", design.wiring_loss),
                       ("mismatch", design.mismatch)):
        if value is not None:
            book.add(Token(str(value), key), key, value, "declared", "project", book.project)
    for plane in design.geometry:
        payload = domain.canonical_bytes(plane).decode()
        book.add(Token(payload, plane.plane_id), "geometry", payload, "declared", "plane", plane.plane_id)
        for key in ("tilt_deg", "azimuth_deg", "pitch_m"):
            value = getattr(plane, key)
            if value is not None:
                book.add(Token(str(value), plane.plane_id + "." + key), key, value, "declared", "plane", plane.plane_id)


def _component_book(scope, label, snapshot, *, multiple):
    source = f"{label}:{snapshot.model}" if multiple else label
    book = _direct_book(scope, source, snapshot, snapshot.sha256)
    model = snapshot.model
    book.add(Token(model, label), "equipment", model, "declared", label, model)
    if label == "module":
        for key, value in (("operating_current", snapshot.operating_current_a),
                           ("short_circuit_current", snapshot.short_circuit_current_a)):
            if value is not None:
                book.add(Token(str(value), key), key, value, "STC", "module", model)
    elif label == "inverter":
        for key, value, level in (("mppt_count", snapshot.mppt_count, "inverter"),
                                  ("terminal_count", snapshot.terminals_per_mppt, "mppt")):
            if value is not None:
                book.add(Token(str(value), key), key, value, "declared", level, model)
    return book


def _origin(key, value, *, document=None, default=None, note=None):
    if document:
        return InputProvenance(key, value, "document_fact", document, note)
    if default:
        return InputProvenance(key, value, "system_default", default, note)
    return InputProvenance(key, value, "user_assumption", "user_input", note)


def _number(value):
    return str(value).removesuffix(".0")


def _display(key, value):
    if key in ("wiring_loss", "mismatch"):
        percent = format(Decimal(str(value)) * 100, "f")
        return (percent.rstrip("0").rstrip(".") if "." in percent else percent) + "%"
    if isinstance(value, domain.Topology):
        return f"{value.name} ({len(value.strings)} strings)"
    if isinstance(value, tuple):
        return f"{value} m"
    units = {"utc_offset_minutes": "min", "cadence_seconds": "s", "latitude": "deg",
             "longitude": "deg", "target_kwp": "kWp", "min_cell_c": "°C", "max_cell_c": "°C"}
    suffix = "deg" if key.endswith("_deg") else "m" if key.endswith("_m") else None
    unit = units.get(key, suffix)
    text = _number(value) if isinstance(value, float) else str(value)
    return f"{text} {unit}" if unit else text


def _site_origins(site, file):
    supplied = bundle.json_object(file.document.data) if file else None
    for member in fields(site):
        key = member.name
        value = getattr(site, key)
        name = {"name": "site", "utc_offset_minutes": "offset"}.get(key, key)
        if file:
            implicit = name not in supplied
        else:
            implicit = value == member.default or (key == "country" and value == "XX")
        yield _origin("site." + key, _display(key, value),
                      document=file.document.name if file and not implicit else None,
                      default="default_" + key if implicit else None)


def _geometry_origins(geometry):
    for plane in geometry:
        prefix = "geometry." if len(geometry) == 1 else f"geometry.{plane.plane_id}."
        for member in fields(plane):
            key = member.name
            value = getattr(plane, key)
            if value is None or value == ():
                continue
            drawing = plane.source_file if key in ("boundary", "layer", "source_file") else None
            default = "default_" + key if value == member.default else None
            yield _origin(prefix + key, _display(key, value), document=drawing, default=default)


_QUALITY = "losses.module_quality_loss"


def _pan_tolerance(snapshot):
    values = {}
    for field in snapshot.fields:
        if field.path == ("pvModule",) and field.key in ("PNomTolLow", "PNomTolUp"):
            value = float(field.raw)
            require(math.isfinite(value) and "_" not in field.raw and values.get(field.key, value) == value,
                    f"invalid or conflicting PAN {field.key}")
            values[field.key] = value
    if len(values) == 2:
        low, up = values["PNomTolLow"], values["PNomTolUp"]
        return round(-0.25 * (low + up) / 100, 6), low, up


def _quality_default(components):
    tolerances = [_pan_tolerance(s) for s in components if s.kind == "PAN"]
    if not tolerances or None in tolerances:
        return None, None
    effective, low, up = tolerances[0]
    if not effective or any(value != effective for value, _, _ in tolerances):
        return None, None
    note = f"由 PAN 功率公差（{low:g}%..{up:+g}%）推导的 PVsyst 默认值"
    return effective, _origin(_QUALITY, str(effective), default="PAN_PNomTol", note=note)


def _design_origins(raw, design, site_file, wiring_file, quality):
    yield _origin("scope", design.scope)
    yield _origin("family", design.family)
    yield _origin("purpose", design.purpose, default="default_purpose" if design.purpose == "design" else None)
    yield from _site_origins(design.site, site_file)
    yield from _geometry_origins(design.geometry)
    for member in fields(design.wiring):
        value = getattr(design.wiring, member.name)
        if value is not None:
            yield _origin("wiring." + member.name, _display(member.name, value),
                          document=wiring_file if member.name == "topology" else None)
    if design.total_quantity is not None:
        yield _origin("total_quantity", f"{design.total_quantity} modules",
                      default="derived_from_wiring" if raw.total_quantity is None else None)
    if design.export_limit_kw is None:
        yield _origin("grid.export_limit_kw", "无额外限电", default="default_no_export_cap")
    else:
        yield _origin("grid.export_limit_kw", f"{_number(design.export_limit_kw)} kW")
    if design.approved_capacity_kw is not None:
        yield _origin("grid.approved_capacity_kw", f"{_number(design.approved_capacity_kw)} kW")
    for key in ("imax_mppt_a", "isc_max_mppt_a"):
        value = getattr(design, key)
        if value is not None:
            yield _origin("inverter." + key, f"{_number(value)} A")
    for key in ("wiring_loss", "mismatch", "min_cell_c", "max_cell_c"):
        value = getattr(design, key)
        if value is not None:
            default = "default_" + key if getattr(raw, key) is None else None
            yield _origin(key, _display(key, value), default=default)
    if not isinstance(design, domain.DetailedDesignSpec):
        default_uc = 29 if design.family == "fixed_ground" else 20
        note = "开敞支架默认热损系数" if design.family == "fixed_ground" else "屋面安装默认热损系数"
        yield _origin("losses.u_const", f"{default_uc} W/m²K", default="default_u_const", note=note)
        if quality:
            yield quality


def _file_origins(decoded):
    for item in decoded:
        snap = item.component
        if snap and snap.kind == "OND" and snap.mppt_limits:
            limits = "; ".join(f"MPPT{i}: {terminals}口/{op:g}A/{sc:g}A"
                               for i, (terminals, op, sc) in enumerate(snap.mppt_limits, 1))
            yield _origin(f"ratings.{snap.model}.mppt_limits", limits, document=item.document.name, note="OND Main/Sec")
        counts = {f.applicability: f.normalized for f in item.facts if f.field == "mppt_count"}
        for fact in item.facts:
            if fact.field in domain.COMPONENT_RATING_FIELDS and fact.field != "equipment":
                key = f"ratings.{fact.applicability}.{fact.field}"
                value, note = f"{fact.normalized} {fact.unit}", fact.locator
                if fact.field == "terminal_count" and fact.scope == "mppt":
                    value = f"{fact.normalized} per MPPT"
                    count = counts.get(fact.applicability)
                    total = f"，整机共 {fact.normalized * count} 个" if count else ""
                    note = f"{fact.locator} (每路 MPPT 端子数{total})"
                yield _origin(key, value, document=item.document.name, note=note)
        for band in item.tariffs:
            value = f"{_number(band.rate)} {band.currency}/kWh"
            note = f"{band.account}, {band.day_type}, {band.months or 'all'}, {band.start_minute}-{band.end_minute} min"
            yield _origin(f"pricing.{band.direction}_rate", value, document=item.document.name, note=note)


def _merge_origins(supplied, observed):
    """Keep explicit annotations on matching values without duplicating a resolved default on reuse."""
    known = {item.parameter for item in observed}
    annotations = {(item.parameter, item.value): item for item in supplied}
    result = [item for item in supplied if item.parameter not in known]
    for item in observed:
        prior = annotations.get((item.parameter, item.value))
        if prior and "document_fact" not in (prior.kind, item.kind) and item.source != "default_no_export_cap":
            item = prior
        result.append(item)
    return tuple(dict.fromkeys(result))


def _feature_risks(features, shading):
    if features.obstacles or features.horizon or any(m.parapet_height_m for m in features.mounts):
        yield "请结合现场照片核实所建遮挡物及地平线的覆盖范围与尺寸"
    else:
        yield shading
    if features.storage:
        yield "储能仿真未计入电芯多年衰减与更换周期，请结合厂家质保曲线核实"
    cable = features.losses.ac_wiring
    if isinstance(cable, domain.ACLossTarget) and cable.loss_fraction:
        yield "交流电缆由额定损耗比例估算，需核实实际长度与截面"
    if features.losses.u_wind:
        yield "请核实气象风速与组件安装处风速的代表性"
    if any(b and b.enabled and b.height_above_ground_m is None
           for b in (features.bifacial, *(a.bifacial for a in features.subarrays))):
        yield "双面模型未单独指定离地高度，请核实实际安装高度"


def _component_risks(design, components):
    explicit = any(p.parameter == _QUALITY and p.kind == "user_assumption" for p in design.provenance)
    for snap in components:
        for field in snap.fields:
            if field.key != "DataSource" or field.path[1:] not in ((), ("PVObject_Commercial",)):
                continue
            ds = field.raw.strip()
            if ds.startswith("Nameplate,"):
                yield f"设备 {snap.model}（.{snap.kind}）由铭牌参数自建（{ds}），正式设计建议核实厂家官方 .{snap.kind} 文件"
        if explicit and snap.kind == "PAN" and isinstance(design, domain.DetailedDesignSpec):
            tolerance = _pan_tolerance(snap)
            if tolerance and any(tolerance[1:]) and tolerance[0] != design.features.losses.module_quality_loss:
                yield (f"{snap.model} 的 PAN 功率公差与指定的 losses.module_quality_loss 不一致，"
                       "PVsystCLI 8.1.7 会按 PNomTolLow/PNomTolUp 计算，除非 .PAN 公差为 0/0")


def _unverified(design, components=()):
    no_cap = "未提供并网限电参数，本次按无额外限电计算"
    roof = "未核验屋面结构荷载与剖面细节"
    shading = "未计入周边建筑、女儿墙、树木及远景山体遮挡，请以现场照片为主、结合地图数据核实"
    items = []
    if design.export_limit_kw is None:
        items.append(no_cap)
    if design.family == "ci_roof":
        items.append(roof)
    features = design.features if isinstance(design, domain.DetailedDesignSpec) else None
    if features:
        items.extend(_feature_risks(features, shading))
    else:
        items.append(shading)
    limits = [design] + ([a.inverter for a in features.subarrays] if features else [])
    if any(v.imax_mppt_a is not None or v.isc_max_mppt_a is not None for v in limits):
        items.append("每路 MPPT 电流上限采用工程假设，需对照逆变器铭牌核实")
    items.extend(_component_risks(design, components))
    # Regenerate derived notes in the same order when replaying an already prepared design.
    derived = {no_cap, roof, shading, *items}
    supplied = (note for note in design.unverified_items if note not in derived)
    return tuple(dict.fromkeys((*supplied, *items)))


def _intervals(decoded, station, weather_series, load_series):
    weather, weather_file = _select("weather", weather_series,
                                    (d for d in decoded if isinstance(d.series, domain.WeatherSeries)))
    load, load_file = _select("load", load_series, (d for d in decoded if isinstance(d.series, domain.LoadSeries)),
                              optional=True)
    require(type(weather) is domain.WeatherSeries and weather.cadence_seconds == station.cadence_seconds,
            "weather cadence mismatch")
    if load is not None:
        require(type(load) is domain.LoadSeries and load.cadence_seconds == weather.cadence_seconds
                and load.timestamps_utc == weather.timestamps_utc, "unaligned load and weather")
    return weather, weather_file, load, load_file


def _assemble(design, decoded, station, site_file, snapshots, intervals, native=()):
    weather, weather_file, load, load_file = intervals
    design, components, equipment, books = _equipment(design, decoded, snapshots)
    wiring, wiring_file = _wiring(design, decoded, components)
    resolved = _resolved_design(design, station, decoded, wiring)
    effective, quality = _quality_default(components)
    if isinstance(resolved, domain.DetailedDesignSpec):
        if not resolved.provenance:
            resolved = replace(resolved, provenance=tuple(feature_origins(resolved.features, family=resolved.family)))
        resolved = claims.roof_mounts(resolved, components)
        prior = next((p for p in resolved.provenance if p.parameter == _QUALITY), None)
        if quality and prior and prior.kind == "system_default":
            losses = replace(resolved.features.losses, module_quality_loss=effective)
            provenance = tuple(quality if p == prior else p for p in resolved.provenance)
            resolved = replace(resolved, features=replace(resolved.features, losses=losses), provenance=provenance)
    origins = list(_design_origins(design, resolved, site_file, wiring_file, quality))
    origins.extend(equipment)
    if native:
        origins.append(_origin("weather", weather_file, document=weather_file))
        if load is not None and isinstance(design, domain.DetailedDesignSpec):
            origins.append(_origin("load", f"{len(load.timestamps_utc)} × {load.cadence_seconds} s", document=load_file))
    else:
        for label, series, file in (("weather", weather, weather_file), ("load", load, load_file)):
            if series is not None:
                description = f"{len(series.timestamps_utc)} × {series.cadence_seconds} s"
                origins.append(_origin(label, description, document=file))
                if file is None:
                    books.append(_direct_book(design.scope, label, series, series.source_sha256))
    origins.extend(_file_origins(decoded))
    unverified = _unverified(resolved, components)
    origins = _merge_origins(resolved.provenance, origins)
    resolved = replace(resolved, provenance=origins, unverified_items=unverified)
    book = _direct_book(design.scope, "design", resolved)
    _project_facts(book, resolved, site_file)
    ledger = _ledger(design.scope, design.purpose, decoded, (book, *books))
    if native:
        ledger = replace(ledger, sources=ledger.sources + tuple(d.source(design.scope) for d in native),
                         documents=ledger.documents + tuple(d.source_document() for d in native))
    warnings = tuple(f"{gap.source_id} ({gap.locator}) {gap.detail}" for gap in ledger.extraction_gaps)
    inverter = next(c for c in components if c.kind == "OND")
    return PreparedDesign(resolved, ledger, station, weather, components[0], inverter,
                          tuple(d.document for d in decoded), load, origins, unverified, warnings, components)


def prepare_design(design: DirectDesignSpec | domain.DetailedDesignSpec, *, documents: tuple[Document, ...] = (),
                   weather_series: domain.WeatherSeries | None = None, load_series: domain.LoadSeries | None = None,
                   module_snapshot: domain.NativeComponentSnapshot | None = None,
                   inverter_snapshot: domain.NativeComponentSnapshot | None = None,
                   component_snapshots: tuple[domain.NativeComponentSnapshot, ...] = ()) -> PreparedDesign:
    require(isinstance(design, DirectDesignSpec) and type(documents) is tuple, "expected design and documents")
    decoded = _decode(design.scope, documents) if documents else ()
    station, site_file = _station(design.site, decoded)
    decoded = bundle.redecode_intervals(design.scope, decoded, station)
    intervals = _intervals(decoded, station, weather_series, load_series)
    snapshots = list(component_snapshots)
    for snapshot, kind in ((module_snapshot, "PAN"), (inverter_snapshot, "OND")):
        if snapshot is not None:
            require(isinstance(snapshot, domain.NativeComponentSnapshot) and snapshot.kind == kind,
                    f"invalid {kind} snapshot")
            snapshots.append(snapshot)
    return _assemble(design, decoded, station, site_file, snapshots, intervals)


def prepare_met_design(design, documents, met, sit, met_inputs):
    """Use the native time axis without fabricating weather observations."""
    decoded = _decode(design.scope, documents)
    station, site_file = _station(design.site, decoded)
    decoded = bundle.redecode_intervals(design.scope, decoded, station)
    axis, _, _ = met_inputs(met.data, sit.data, station)
    load, load_file = _select("load", None, (d for d in decoded if isinstance(d.series, domain.LoadSeries)),
                              optional=True)
    if any(d.kind == "load" for d in documents):
        require(load and load.timestamps_utc == tuple(axis.timestamps_utc), "load and MET coverage differ")
    return _assemble(design, decoded, station, site_file, (), (axis, met.name, load, load_file), (met, sit))
