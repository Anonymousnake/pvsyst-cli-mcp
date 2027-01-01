"""Offline reconstruction of a physical model, its measured output and its economics."""

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
import json
from math import fsum
from zipfile import ZipFile

from . import domain, intake
from .domain import require
from .intake.bundle import json_object
from .native.session import compile_native_plan


@dataclass
class Run:
    metadata: dict
    receipt: domain.NativeReceipt
    inputs: dict[str, bytes]
    result: bytes
    documents: dict[str, intake.Document]
    direct_input: bytes | None = None
    pdf: bytes | None = None

    def prepared(self, files):
        if self.direct_input is None:
            return None
        raw = self.metadata["spec"]
        require(type(raw) is dict, "invalid stored design")
        cls = domain.DetailedDesignSpec if raw.get("type") == "DetailedDesignSpec" else domain.DirectDesignSpec
        spec = domain.decode_value(cls, raw)
        packet = prepare(files, spec, self.documents)
        require(direct_input(packet) == self.direct_input, "saved design input mismatch")
        return packet

    def reconstruct(self, files):
        packet = self.prepared(files)
        if packet is None:
            return None, None
        plan = self.receipt.execution
        roles = {d.role: self.inputs[d.name] for d in plan.dependencies if d.role in ("MET", "SIT")}
        model, compiled, points = compile_design(files, packet, self.documents, roles["MET"], roles["SIT"])
        require(execution(model, compiled, plan.runtime) == plan and dict(compiled.inputs) == self.inputs,
                "independent native compilation mismatch")
        return packet, points


def prepare(files, spec, documents):
    docs = tuple(dict.fromkeys(documents.values()))
    if documents["weather"].extension != "met":
        return intake.prepare_design(spec, documents=docs)
    met, sit = documents["weather"], documents["site"]
    return intake.prepare_met_design(spec, tuple(d for d in docs if d not in (met, sit)), met, sit, files.met_inputs)


def component_inputs(packet, documents):
    """Recover each inspected component by content for ratings and compilation."""
    bodies = {(d.extension.upper(), sha256(d.data).hexdigest()): d.data
              for d in set(documents.values()) if d.extension in ("pan", "ond", "btr")}
    inputs = []
    for snapshot in packet.components or (packet.module, packet.inverter):
        key = snapshot.kind, snapshot.sha256
        require(key in bodies, f"{snapshot.model} changed after inspection")
        inputs.append((snapshot.kind, snapshot.model, bodies[key]))
    if isinstance(packet.design, domain.DetailedDesignSpec):
        return dict(components=tuple(inputs))
    return dict(panel=inputs[0][2], inverter=inputs[1][2])


def direct_input(packet):
    return domain.canonical_bytes(("pvsyst_auto", "direct-input", ("design", packet.design)))


def pricing_spec(data):
    terms = dict(data)
    terms.pop("sources", None)
    periods = []
    for period in terms.pop("periods", ()):
        values = dict(period)
        values["months"] = tuple(values.get("months", ()))
        periods.append(domain.TariffPeriodSpec(**values))
    return domain.PricingSpec(periods=tuple(periods), **terms)


def grid_energy(receipt):
    grid = next((s for s in receipt.readback.series if s.variable == "E_Grid"), None)
    require(grid is not None and grid.unit == "kWh", "missing signed E_Grid kWh")
    intent = receipt.execution.model.spec.intent
    limit = intent.export_limit_kw
    if isinstance(intent, domain.DetailedIntent) and intent.plant.storage and intent.plant.storage.grid_limit_kw is not None:
        limit = intent.plant.storage.grid_limit_kw
    if limit is not None:
        maximum = limit * receipt.execution.output.cadence_seconds / 3600
        require(max(grid.samples) <= maximum + 0.001, "interval exceeds the grid export limit")
    return fsum(grid.samples)


def _limited_components(packet):
    design = packet.design
    limits = {packet.inverter.model: design}
    if isinstance(design, domain.DetailedDesignSpec) and design.features.subarrays:
        limits = {a.inverter.source_id: a.inverter for a in design.features.subarrays}
    for snapshot in packet.components or (packet.module, packet.inverter):
        if snapshot.kind == "OND":
            ref = limits[snapshot.model]
            for field, limit in (("operating_current_a", ref.imax_mppt_a),
                                 ("short_circuit_current_a", ref.isc_max_mppt_a)):
                if limit is not None:
                    observed = getattr(snapshot, field)
                    require(observed is None or limit <= observed, f"{snapshot.model}: MPPT {field} exceeds OND limit")
                    snapshot = replace(snapshot, **{field: limit})
        yield snapshot


def solve(packet, weather_digest):
    from . import modeling

    weather = packet.weather
    station = packet.station
    require(len(weather.timestamps_utc) == 8760 and weather.cadence_seconds == 3600,
            "native compilation requires 8760 hourly weather intervals")
    start = datetime.fromtimestamp(weather.timestamps_utc[0] + station.offset * 60, timezone.utc)
    require((start.month, start.day, start.hour, start.minute, start.second) == (1, 1, 0, 0, 0)
            and datetime(start.year, 12, 31).timetuple().tm_yday == 365,
            "native compilation requires a full non-leap year of local hourly weather")
    if isinstance(weather, domain.WeatherSeries):
        require(min(weather.temperature_c) > -273.15 and (weather.dhi_w_m2 is None or all(
                d <= g for d, g in zip(weather.dhi_w_m2, weather.ghi_w_m2, strict=True))), "invalid weather observations")
    design = packet.design
    components = tuple(_limited_components(packet))
    if isinstance(design, domain.DetailedDesignSpec):
        topology, wiring = modeling.expand_wiring(design, components=components)
        _, geometry = modeling.resolve_fields(design, components=components, topology=topology)
    else:
        module, inverter = components
        topology, wiring = modeling.expand_wiring(design, module=module, inverter=inverter)
        _, geometry = modeling.resolve_fields(design, module=module, topology=topology)
    model, fields = modeling.solve(design, ledger=packet.ledger, components=components,
                                   topology=topology, weather_digest=weather_digest,
                                   mapped_wind=weather.wind_m_s is not None, load=packet.load)
    points = modeling.placement(model, fields)
    origins = {p.parameter: p for p in (*geometry, *wiring, *packet.provenance)}
    return model, fields[0] if len(fields) == 1 else fields, points, tuple(origins.values())


def compile_design(files, packet, documents, met, sit):
    site = files.inspect_site(sit)
    for field, expected, tolerance in (("latitude", packet.station.latitude, 0.01),
                                       ("longitude", packet.station.longitude, 0.01),
                                       ("elevation_m", packet.station.elevation_m, 2)):
        require(field in site and abs(site[field] - expected) <= tolerance, "compiled station coordinates differ")
    if documents["weather"].extension == "met":
        _, expected_met, expected_sit = files.met_inputs(documents["weather"].data, documents["site"].data,
                                                         packet.station)
        require((met, sit) == (expected_met, expected_sit), "changed native station inputs")
    model, field, points, _ = solve(packet, sha256(met).hexdigest())
    compiled = files.compile(model, field, points, packet.station, packet.weather, met, sit, parent_variant=None,
                             load=packet.load, **component_inputs(packet, documents))
    return model, compiled, points


def execution(model, compiled, runtime):
    return compile_native_plan(model, dependencies=compiled.dependencies, runtime=runtime, output=compiled.output,
                               materialization_sha256=compiled.materialization_sha256)


def metrics(receipt, dc_kwp, pricing, load):
    from . import decision

    diagnostics = decision.summarize_diagnostics(receipt, dc_kwp=dc_kwp)
    require(diagnostics["grid_kwh"] == grid_energy(receipt), "grid energy mismatch")
    economics = None
    if pricing is not None:
        economics = decision.calculate_economics(receipt, pricing_spec(pricing), dc_kwp=dc_kwp, load=load)
    return dict(diagnostics=diagnostics, economics=economics)


def _recompute(files, run):
    plan = run.receipt.execution
    packet, points = run.reconstruct(files)
    files.validate(run.receipt, run.inputs, run.result, packet.weather if packet else None, points)
    meta = run.metadata
    capacity = files.capacity(plan.model, run.inputs, plan.dependencies)
    require(all(meta[key] == value for key, value in capacity.items()), "capacity mismatch")
    values = metrics(run.receipt, capacity["dc_kwp"], meta["pricing"], packet.load if packet else None)
    for key, value in values.items():
        require(json.loads(json.dumps(value)) == meta[key], f"recomputed {key} mismatch")
    return values


def _read_run(data):
    from .delivery.integrity import verify_archive

    artifact = verify_archive(data)
    binding, = artifact.adjudication.receipts
    receipt = binding.receipt
    with ZipFile(BytesIO(data)) as archive:
        meta = json_object(archive.read("evidence/run.json"))
        inputs = {d.name: archive.read("runs/01/native/" + d.name) for d in receipt.execution.dependencies}
        result = archive.read("runs/01/native/UserHourly/Intervals.csv")
        report = "runs/01/native/UserReports/Report.pdf"
        pdf = archive.read(report) if report in archive.namelist() else None
        require(pdf is None or pdf.startswith(b"%PDF-"), "invalid official PDF report")
        documents = {}
        for key, record in meta["documents"].items():
            content = archive.read("evidence/source/" + record["id"])
            documents[key] = intake.Document(record["name"], record["kind"], "1", content)
        direct = archive.read("evidence/inputs.json") if meta.get("spec") else None
    require(meta["run_id"] == binding.candidate_id and isinstance(meta["provenance"], dict)
            and set(meta["provenance"]) == {"facts", "assumptions", "defaults"}, "run metadata mismatch")
    return Run(meta, receipt, inputs, result, documents, direct, pdf=pdf)


def rank(rows, objective, reference):
    require(objective in ("energy", "year1_revenue", "npv", "incremental_npv"), "unsupported objective")
    field = "npv" if objective == "incremental_npv" else objective
    scores = []
    for row in rows:
        if field == "energy":
            value = row["diagnostics"].get("useful_yield_kwh")
            if value is None:
                value = row["diagnostics"]["grid_kwh"]
        else:
            value = (row.get("economics") or {}).get(field)
        if value is not None:
            scores.append(dict(name=row["name"], run_id=row["run_id"], value=value))
    if field != "energy":
        currencies = {r["economics"]["currency"] for r in rows if r.get("economics")}
        require(len(currencies) <= 1, "comparison requires a common currency")
    baseline = next((r for r in scores if r["name"] == reference), None)
    if objective == "incremental_npv":
        require(baseline is not None, "incremental NPV needs a priced reference candidate")
        offset = baseline["value"]
        for row in scores:
            row["value"] -= offset
    elif baseline is not None:
        for row in scores:
            row["delta"] = row["value"] - baseline["value"]
    scores.sort(key=lambda row: -row["value"])
    if not scores:
        return dict(objective=objective, ranking=[], recommendation=None, warnings=["No comparable objective values"])
    best = [row["name"] for row in scores if row["value"] == scores[0]["value"]]
    return dict(objective=objective, reference=reference, ranking=scores, recommendation=best[0],
                selected_id=best[0], tied=best if len(best) > 1 else [])


def read_runs(data):
    """A comparison groups independently sealed runs, each with its own ledger and request."""
    with ZipFile(BytesIO(data)) as archive:
        if "comparison.json" not in archive.namelist():
            return [_read_run(data)]
        require(data[-22:-18] == b"PK\x05\x06" and not archive.comment, "invalid comparison ZIP ending")
        members = archive.infolist()
        require(len(members) <= 10000 and sum(m.file_size for m in members) <= 512 * 1024**2,
                "oversized comparison")
        manifest = json_object(archive.read("manifest.json"))["files"]
        require(type(manifest) is dict, "invalid comparison manifest")
        names = set(manifest) | {"manifest.json"}
        require(len(names) == len(members) and set(archive.namelist()) == names, "comparison inventory mismatch")
        for name, digest in manifest.items():
            require(sha256(archive.read(name)).hexdigest() == digest, "comparison member changed")
        comparison = json_object(archive.read("comparison.json"))
        ids = comparison["run_ids"]
        require(type(ids) is list and ids and all(type(i) is str and "/" not in i and "\\" not in i for i in ids)
                and len(ids) == len(set(ids)), "invalid run selection")
        require(set(manifest) == {"comparison.json", "report.md", "summary.csv", *[f"runs/{i}.zip" for i in ids]},
                "missing or unbound comparison member")
        runs = [_read_run(archive.read(f"runs/{key}.zip")) for key in ids]
        require([r.metadata["run_id"] for r in runs] == ids, "comparison run identity mismatch")
        rows = [r.metadata for r in runs]
        ranking = rank(rows, rows[0].get("objective") or "energy", rows[0].get("reference"))
        require(comparison == dict(run_ids=ids, **ranking), "comparison differs from verified metrics")
        return runs


def verify_study(files, data, mode):
    require(mode in ("integrity", "recompute"), "unsupported verification mode")
    runs = read_runs(data)
    results = []
    for run in runs:
        row = {"run_id": run.metadata["run_id"], "provenance": run.metadata["provenance"],
               "unverified_items": run.metadata["unverified_items"]}
        if mode == "recompute":
            row.update(_recompute(files, run))
        results.append(row)
    return dict(status="ok", mode=mode, archive_integrity="passed", runs=results,
                engineering_recomputation="passed" if mode == "recompute" else "not_requested")
