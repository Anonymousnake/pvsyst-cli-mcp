"""Bind delivery inputs from saved models and declared high-level result metadata."""
from __future__ import annotations

import csv
import io
import json
import os
from pathlib import Path

from pvsyst_auto.components.store import ComponentStore

from pvsyst_auto.project.paths import project_name, safe_filename, variant_id
from pvsyst_auto.pvobject import objects

from ._house_assets import component_references, inventory_for_record, verify_inventory
from ._handover_files import AssetChanged, digest
from ._handover_native import MET_HEADER_LIMIT, ProjectedStream, normalize_weather


COMPONENTS = {"PAN": ("PVModule", "ComposPV/PVmodules"), "OND": ("GInverter", "ComposPV/Inverters")}
OUTPUTS = {
    "csv": ("Results", ".csv"), "pdf": ("Results", ".pdf"), "sfi": ("Models", ".sfi"),
    "scene": ("UserData", ".pvc2"),
}
OPTIONAL = {
    "cad": (("dxf_path", "dxf_name", "dxf_output_name", "dxf"), {".dxf"}),
    "preview_html": (("preview_html_path", "preview_html_name", "interactive_3d_preview_name", "preview_html"), {".html"}),
    "sld": (("sld_path", "sld_name", "sld_output_name", "sld"), {".svg", ".pdf", ".dxf"}),
    "engineering_report": (("engineering_report_path", "engineering_report_name", "engineering_report"), {".pdf", ".md", ".xlsx"}),
}


def mapping(value):
    return value if isinstance(value, dict) else {}


def get(record, *keys):
    for key in keys:
        record = mapping(record).get(key)
    return record


def recorded_hash(*values):
    hashes = {digest(val) for val in values if val is not None}
    if len(hashes) > 1:
        raise AssetChanged("Conflicting recorded checksums for a delivery asset")
    return next(iter(hashes), None)


class Inventory:
    def __init__(self, workspace):
        self.workspace = workspace
        self.coverage = []
        self.snapshots = {}
        self.projections = {}
        self.delivered = {}

    def stream(self, snap, sink=None):
        projection = self.projections.get(snap.relative)
        output = ProjectedStream(*projection, sink=sink) if projection else sink
        self.workspace.scan(snap.relative, expected=snap, sink=output)
        if projection:
            return output.checksum.hexdigest(), output.size
        return snap.sha256, snap.size

    def note(self, role, required, state, *, relative=None, reason=None):
        entry = {"role": role, "required": required, "state": state}
        if relative is not None:
            entry["relative"] = relative
        if reason is not None:
            entry["reason"] = reason
        self.coverage.append(entry)
        return entry

    def add(self, role, folder, value, suffix, *, required=True, expected=None, capture=False, prefix=0,
            archive=True, found_state="included", check_prefix=None):
        if value is None:
            self.note(role, required, "missing" if required else "not_provided")
            return None, None
        rel = self.workspace.bind(folder, value, suffix)
        if role == "meteo":
            prefix = MET_HEADER_LIMIT + 1
        try:
            snap, data = self.workspace.scan(rel, keep_bytes=capture, prefix=prefix, check_prefix=check_prefix)
        except FileNotFoundError:
            self.note(role, required, "missing", relative=rel)
            return None, None
        if expected is not None and expected != snap.sha256:
            raise AssetChanged(f"Delivery asset differs from the run record: {rel}")
        previous = self.snapshots.get(rel.casefold())
        if previous is not None:
            if previous[0].relative != rel and previous[0].stamp != snap.stamp:
                raise ValueError("Case-insensitive delivery asset collision")
            if previous[0].sha256 != snap.sha256 or previous[0].stamp != snap.stamp:
                raise AssetChanged(f"Delivery asset changed: {rel}")
            snap = previous[0]
        self.snapshots[rel.casefold()] = (snap, archive or (previous is not None and previous[1]))
        if role in ("native_variant", "source_variant", "cabling_variant", "meteo"):
            projected = normalize_weather(data, met=role == "meteo")
            if projected != data:
                self.projections[snap.relative] = (len(data), projected)
                self.delivered[snap.relative] = self.stream(snap)
        checksum, size = self.delivered.setdefault(snap.relative, (snap.sha256, snap.size))
        entry = self.note(role, required, found_state, relative=snap.relative)
        entry.update(sha256=checksum, bytes=size,
                     binding="recorded_sha256" if expected else "workspace_snapshot")
        if snap.relative in self.projections:
            entry["normalization"] = "absolute_weather_NomFSource_basename"
        return snap, data

    def document(self, role, relative):
        self.note(role, False, "included", relative=relative)

    def missing_required(self):
        return [item for item in self.coverage if item["required"] and item["state"] == "missing"]


def one_value(values, message):
    distinct = {item.casefold(): item for item in values if item is not None}
    if len(distinct) > 1:
        raise ValueError(message)
    return next(iter(distinct.values()), None)


def block_values(blocks, object_type, field, *, paths=None):
    return [value for block in blocks if block.object_type == object_type and (paths is None or block.path in paths)
            for _, value in block.fields.get(field, []) if value]


def asset_meta(result, key):
    return mapping(get(result, "input_assets", key))


def run_identity(result, spec):
    preview = mapping(get(result, "preview", "simulation"))
    house = result.get("operation") in ("engineering_house", "house_task") or "native_import" in result
    project = one_value([result.get("working_project"), preview.get("working_project"), spec.get("new_project")],
                        "Run project conflicts with supplied spec")
    project = project_name(project)
    variant = one_value([result.get("working_variant"), result.get("variant"), preview.get("working_variant")],
                        "Run contains conflicting variant identifiers")
    return project, variant_id(variant or "VC0"), house, preview


def _project_hashes(result, preview):
    hashes = {}
    for record in (result, preview):
        for name, value in mapping(record.get("working_files")).items():
            key = name.casefold()
            hashes[key] = recorded_hash(hashes.get(key), digest(value))
    snapshot = mapping(get(result, "input_handoff", "input_snapshot"))
    artifacts = mapping(result.get("artifacts"))
    for field, role in (("project_sha256", "working_project"), ("variant_sha256", "native_variant")):
        if snapshot.get(field) and artifacts.get(role):
            name = Path(artifacts[role]).name.casefold()
            hashes[name] = recorded_hash(hashes.get(name), snapshot[field])
    if not hashes:
        for tx in preview.get("transactions", ()):
            files = mapping(get(tx, "result", "files"))
            hashes.update({name: value for name, value in files.items() if isinstance(value, str)})
    return {name.casefold(): sha for name, sha in hashes.items()}


def _check_model_bytes(data, root_type):
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1252")
    blocks = objects(text)
    if not any(not block.path and block.object_type == root_type for block in blocks):
        raise ValueError(f"Saved model has no {root_type} root")
    return blocks


def _project_inputs(inventory, result, project, variant, house, preview):
    artifacts = mapping(result.get("artifacts"))
    records = _project_hashes(result, preview)
    stem = project[:-4]
    active_name = f"{stem}.{variant}"
    declared = [("project", project, artifacts.get("working_project") or get(artifacts, "simulate", "project"))]
    if house and variant != "VC0":
        declared.append(("source_variant", f"{stem}.VC0", artifacts.get("working_variant")))
    declared.append(("native_variant", active_name, artifacts.get("native_variant") or (
        artifacts.get("working_variant") if house and variant == "VC0" else get(artifacts, "simulate", "variant"))))
    result_blocks = {}
    for role, expected_name, locator in declared:
        suffix = Path(expected_name).suffix
        if locator and inventory.workspace.bind("Projects", locator, suffix).rsplit("/", 1)[1].casefold() != expected_name.casefold():
            raise ValueError(f"Artifact conflicts with the bound {role}")
        expected = records.get(expected_name.casefold())
        if role == "native_variant":
            expected = recorded_hash(expected, get(result, "grid_export_limit", "applied", "variant_sha256"),
                                     get(result, "design_evidence", "grid_export_limit", "applied", "variant_sha256"))
        _, data = inventory.add(role, "Projects", locator or expected_name, suffix,
                                expected=digest(expected) if expected is not None else None, capture=True)
        if data is not None:
            result_blocks[role] = _check_model_bytes(data, "pvProject" if role == "project" else "pvVCalcul")
    return result_blocks


def _weather_inputs(inventory, result, models):
    project = models.get("project", [])
    active = models.get("native_variant", [])
    evidence = mapping(get(result, "design_evidence", "weather"))
    plan = mapping(result.get("plan"))
    input_hashes = mapping(get(result, "design_evidence", "design_input_sha256"))
    site_names = (block_values(active, "pvSite", "NomF", paths={"PVObject_SiteSimul"}) or
                  block_values(project, "pvSite", "NomF", paths={"PVObject_SitePrj"}))
    met_names = (block_values(active, "pvMeteo", "NomF", paths={"PVObject_MeteoSimul"}) or
                 block_values(project, "pvProject", "MeteoFileName"))
    context = {}
    for role, folder, ext, values, keys, label in (
        ("site", "Sites", ".sit", site_names, ("site_name", "sit_name", "site"), "Geographical Site"),
        ("meteo", "Meteo", ".met", met_names, ("met_name", "met_name", "met"), "Weather data"),
    ):
        meta = asset_meta(result, role)
        provided = [meta.get("name"), evidence.get(keys[0]), plan.get(keys[2])]
        name = one_value(values + provided, f"Saved {role} conflicts with the run binding")
        expected = recorded_hash(meta.get("sha256"), input_hashes.get(keys[1]))
        if role == "meteo":
            expected = recorded_hash(expected, evidence.get("met_sha256"), evidence.get("meteo_sha256"),
                                     result.get("generated_meteo_sha256"))
        inventory.add(role, folder, name, ext, expected=expected)
        if name:
            context[label] = safe_filename(name, ext)
    return context


def _component_metadata(result, kind, name):
    candidates = [mapping(get(result, "design_evidence", "components", kind)),
                  mapping(get(result, "selected", kind)), asset_meta(result, kind)]
    candidates.extend(mapping(row) for row in result.get("database_references", ()) if isinstance(row, dict))
    return [item for item in candidates if isinstance(item.get("name"), str) and item["name"].casefold() == name.casefold()]


def _sidecar(inventory, snap, documents):
    name = snap.relative.rsplit("/", 1)[1]
    locators = [("Results", f"{name}.sources.json")]
    if name.lower().endswith(".ond"):
        locators.append(("ComposPV/Inverters", f"{name[:-4]}.ond.json"))
    for folder, locator in locators:
        source, data = inventory.add("component_source", folder, locator, ".json", required=False, capture=True,
                                     archive=False, found_state="source_projected")
        if data is None:
            continue
        raw = json.loads(data)
        if not isinstance(raw, dict):
            raise ValueError("Component source sidecar must contain an object")
        claimed = raw.get("sha256") or get(raw, "artifacts", "component", "sha256")
        if claimed is not None and digest(claimed) != snap.sha256:
            entry = inventory.coverage[-1]
            entry.update(state="stale_optional", reason="Sidecar digest differs from the packaged component")
            continue
        if claimed is None:
            inventory.coverage[-1].update(state="unbound_optional", reason="No component SHA-256 in sidecar")
            continue
        path = f"sources/{name}/{source.relative.rsplit('/', 1)[1]}"
        documents[path] = (raw, source)
        inventory.coverage[-1]["projected_member"] = path


def _house_component_bindings(workspace, result, models):
    active = models.get("native_variant") or models.get("source_variant")
    if not active:
        if "component_inventory" in result:
            raise AssetChanged("Cannot verify house component inventory without its saved variant")
        return {}, True
    refs = component_references(active)
    if models.get("native_variant") and models.get("source_variant"):
        source = component_references(models["source_variant"])
        if {key: item[1] for key, item in source.items()} != {key: item[1] for key, item in refs.items()}:
            raise AssetChanged("House source and saved variant disagree on subarray components")
    # Only a configured root may authorize reading installed loose component files.
    # Never open an absolute source_path supplied by a result or manifest.
    installed = os.environ.get("PVSYST_BUILTIN_COMPONENTS")
    builtin_recorded = any(row.get("library") == "builtin"
                           for row in (*mapping(get(result, "input_assets")).values(),
                                       *(mapping(result.get("component_inventory")).get("assets") or ()))
                           if isinstance(row, dict))
    if builtin_recorded and not installed:
        import sys
        ctx_mod = sys.modules.get("pvsyst_auto.api.context")
        configured_fn = getattr(ctx_mod, "components", None) if ctx_mod is not None else None
        if callable(configured_fn):
            try:
                configured = configured_fn()
                if configured.workspace == workspace.root.resolve():
                    installed = configured.builtin
            except (ValueError, OSError, RuntimeError):
                pass  # A missing trusted installed library cannot pass hash verification.
    store = ComponentStore(workspace.root, installed)
    house_inventory = inventory_for_record(store, result, refs)
    paths = verify_inventory(store, house_inventory, refs)
    bindings = {asset.key()[:2]: {
        "name": paths[asset.key()[:2]].name if paths[asset.key()[:2]] else asset.filename,
        "library": asset.library, "sha256": asset.sha256,
    } for asset in (*house_inventory.assets, *house_inventory.database_dependencies)}
    return bindings, house_inventory.retrospective_evidence_incomplete


def _components(inventory, result, spec, models, documents, *, house_bindings=None):
    external = []
    for kind, (field, folder) in COMPONENTS.items():
        names = {}
        for role in ("native_variant", "source_variant"):
            for name in block_values(models.get(role, []), "pvSubArray", field):
                name = safe_filename(name, "." + kind)
                names.setdefault(name.casefold(), name)
        if not names and not (kind == "OND" and spec.get("scope", result.get("scope")) == "stand_alone"):
            inventory.note(kind, True, "missing", reason="Component reference absent from saved model")
        for name in names.values():
            if house_bindings is None:
                records = _component_metadata(result, kind, name)
            else:
                binding = house_bindings.get((kind, name.casefold()))
                records = [binding] if binding else []
                if binding:
                    name = binding["name"]
            library = one_value([row.get("library") for row in records], "Conflicting component library declarations")
            if library in ("builtin", "database", "embedded_builtin"):
                entry = {"kind": kind, "name": name, "library": library,
                         "reason": "PVsyst installation component reference"}
                for field in ("manufacturer", "model"):
                    value = next((row[field] for row in records if isinstance(row.get(field), str)), None)
                    if value is not None:
                        entry[field] = value
                external.append(entry)
                inventory.note(kind, False, "external_reference", reason=name)
                continue
            if library not in (None, "workspace"):
                inventory.note(kind, True, "missing", reason=f"Unknown library binding for {name}")
                continue
            if library is None and any(row.get("resolution") == "native_database_or_unavailable" for row in records):
                # This native result did not establish whether a database entry can be resolved elsewhere.
                external.append({"kind": kind, "name": name, "library": "native_database_or_unavailable",
                                 "reason": "Native run identified this reference without a workspace asset"})
                inventory.note(kind, result.get("native_consumption_verified") is not True,
                               "external_reference" if result.get("native_consumption_verified") is True else "missing", reason=name)
                continue
            expected = recorded_hash(*(row.get("sha256") for row in records))
            snap, _ = inventory.add(kind, folder, name, "." + kind, expected=expected)
            if snap is not None:
                _sidecar(inventory, snap, documents)
    return external


def _check_csv(data, expected):
    observed = {}
    labels = {key.casefold() for key in expected}
    for row in csv.reader(io.StringIO(data.decode("utf-8-sig", errors="replace")), delimiter=";"):
        if row and row[0].strip().casefold() == "date":
            break
        if row and row[0].strip().casefold() in labels:
            key = row[0].strip()
            if key in observed or key not in expected or len(row) < 2:
                raise ValueError("Duplicate or ambiguous native CSV context field")
            observed[key] = row[1].strip()
    if any(observed.get(key, "").casefold() != value.casefold() for key, value in expected.items()):
        raise ValueError("Native CSV is not bound to the recorded project, variant and weather")
    return observed


def _check_pdf(header):
    if not header.startswith(b"%PDF-"):
        raise ValueError("Declared native PDF does not have a PDF header")


def _result_files(inventory, result, project, variant, house, preview, context, spec):
    top = mapping(result.get("artifacts"))
    sources = {**mapping(preview.get("artifacts")), **top, **mapping(top.get("simulate"))}
    expected_context = {"Project": project, "Simulation variant": f"{project[:-4]}.{variant}", **context}
    for role, (folder, ext) in OUTPUTS.items():
        value = sources.get(role)
        meta = asset_meta(result, role)
        if value is None:
            value = meta.get("name")
        if role == "scene" and value:
            if not house or inventory.workspace.bind(folder, value, ext).rsplit("/", 1)[1].casefold() != (project[:-4] + "_house.pvc2").casefold():
                raise ValueError("Only the generated house scene is a deliverable")
        required = role in ("csv", "sfi") or role == "pdf" and (not house or spec.get("report_pdf") is not False)
        expected = recorded_hash(meta.get("sha256"), get(result, "output_guards", role), get(result, "result_files", role),
                                 get(result, "metrics", "sha256") if role == "csv" else None)
        if role == "csv":
            expected = recorded_hash(expected, get(result, "grid_export_limit", "observed", "csv_sha256"),
                                     get(result, "design_evidence", "grid_export_limit", "observed", "csv_sha256"))
        validate = {"csv": lambda header: _check_csv(header, expected_context), "pdf": _check_pdf}.get(role)
        _, data = inventory.add(role, folder, value, ext, required=required, expected=expected,
                                prefix={"csv": 65536, "pdf": 8}.get(role, 0), check_prefix=validate)
        if role == "csv" and data is not None:
            context = _check_csv(data, expected_context)
    return context


def optional_results(inventory, result):
    artifacts = mapping(result.get("artifacts"))
    scopes = [result, artifacts, *(mapping(result.get(key)) for key in ("cad", "dxf_export", "sld_export", "cabling_feedback", "report"))]
    for role, (keys, extensions) in OPTIONAL.items():
        collected = []
        for scope in scopes:
            for key in keys:
                value = scope.get(key)
                locator = get(value, "path") or get(value, "name") if isinstance(value, dict) else value
                if locator is None:
                    continue
                if not isinstance(locator, str) or Path(locator).suffix.lower() not in extensions:
                    raise ValueError(f"Unsupported {role} artifact filename")
                ext = Path(locator).suffix.lower()
                name = inventory.workspace.bind("Results", locator, ext).rsplit("/", 1)[1]
                collected.append((name, ext, get(value, "sha256")))
        if not collected:
            inventory.note(role, False, "not_provided")
        names = {item[0].casefold() for item in collected}
        if len(names) > 1:
            raise ValueError(f"Conflicting {role} artifacts")
        if collected:
            name, ext, _ = collected[0]
            inventory.add(role, "Results", name, ext, required=False,
                          expected=recorded_hash(*(item[2] for item in collected)))


def collect_run(inventory, result, spec):
    start = len(inventory.coverage)
    project, variant, house, preview = run_identity(result, spec)
    design_hash = recorded_hash(result.get("design_digest"), get(result, "design_evidence", "design_digest"),
                                get(result, "plan", "design_digest"))
    if design_hash is None:
        inventory.note("design_identity", True, "missing", reason="Verbose result omitted the shared design digest")
    if result.get("native_consumption_verified") is not True:
        inventory.note("native_execution", True, "missing", reason="Result does not verify native consumption")
    models = _project_inputs(inventory, result, project, variant, house, preview)
    context = _weather_inputs(inventory, result, models)
    sources = {}
    bindings, incomplete = _house_component_bindings(inventory.workspace, result, models) if house else (None, False)
    if incomplete:
        inventory.note("component_inventory", True, "missing",
                       reason="Historical house run lacks fingerprints for all component references")
    external = _components(inventory, result, spec, models, sources, house_bindings=bindings)
    if spec.get("scope", result.get("scope")) == "stand_alone":
        inventory.note("standalone_inputs", True, "missing",
                       reason="Standalone battery, controller and load source assets are outside this delivery scope")
    context = _result_files(inventory, result, project, variant, house, preview, context, spec)
    feedback_variant = result.get("authoritative_cabling_variant")
    feedback_csv = result.get("authoritative_cabling_csv")
    if feedback_variant is not None or feedback_csv is not None:
        if feedback_variant is None or feedback_csv is None:
            inventory.note("cabling_feedback", True, "missing", reason="Incomplete authoritative cabling run binding")
        else:
            feedback_variant = variant_id(feedback_variant)
            feedback_name = f"{project[:-4]}.{feedback_variant}"
            _, model = inventory.add("cabling_variant", "Projects", feedback_name, f".{feedback_variant}", capture=True)
            if model is not None:
                _check_model_bytes(model, "pvVCalcul")
            _, header = inventory.add("cabling_csv", "Results", feedback_csv, ".csv", prefix=65536)
            if header is not None:
                expected = {k: v for k, v in context.items() if k in ("Geographical Site", "Weather data")}
                _check_csv(header, {**expected, "Project": project, "Simulation variant": feedback_name})
    optional_results(inventory, result)
    known = {"kind": "house" if house else "design", "project": project, "variant": variant, "design_digest": design_hash}
    critical_roles = {"project", "source_variant", "native_variant", "csv", "cabling_variant", "cabling_csv"}
    critical = [row for row in inventory.coverage[start:] if row["role"] in critical_roles]
    known["historical_binding_missing"] = sorted({row["relative"] for row in critical
                                                  if row.get("binding") == "workspace_snapshot"})
    verified = all(row.get("binding") == "recorded_sha256" for row in critical)
    known["historical_binding_status"] = "verified_run_hashes" if verified else "historical_binding_unavailable"
    if incomplete:
        known["retrospective_evidence_incomplete"] = True
    return known, external, context, sources, models.get("native_variant", [])



def collect_shards(inventory, result, spec):
    """Read only the exact native manifests paired to the advertised shard CSVs."""
    shards = get(result, "sharding_summary", "shards")
    if not isinstance(shards, list) or not 1 <= len(shards) <= 64:
        raise ValueError("Invalid executed shard inventory")
    if get(result, "sharding_summary", "shard_count") != len(shards):
        raise ValueError("Executed shard count does not match the recorded inventory")
    project = project_name(spec.get("new_project"))
    inventory.add("merged_csv", "Results", get(result, "artifacts", "merged_csv"), ".csv",
                  expected=recorded_hash(get(result, "metrics", "sha256")))
    projects = set()
    rows = []
    for row in shards:
        if not isinstance(row, dict):
            raise ValueError("Invalid shard record")
        child = project_name(row.get("project"))
        if child.casefold() in projects:
            raise ValueError("Duplicate executed shard project")
        projects.add(child.casefold())
        child_digest = digest(row["design_digest"]) if row.get("design_digest") is not None else None
        child_csv = inventory.workspace.bind("Results", row.get("csv"), ".csv")
        _, data = inventory.add("shard_run_manifest", "Results", Path(child_csv).with_suffix(".json").name, ".json",
                                capture=True, archive=False, found_state="source_projected")
        inventory.coverage[-1]["project"] = child
        if data is None:
            rows.append(({"kind": "design", "project": child, "variant": None, "design_digest": child_digest}, None, [], {}, {}, []))
            continue
        run = json.loads(data)
        if (not isinstance(run, dict) or run.get("status") not in ("completed", "needs_review")
                or run.get("stage") != "completed" or run.get("working_project") != child):
            raise ValueError("Shard manifest does not identify a completed native project")
        if recorded_hash(run.get("design_digest"), child_digest) is None:
            inventory.note("shard_design_identity", True, "missing", reason=child)
        run_csv = get(run, "artifacts", "csv") or get(run, "artifacts", "simulate", "csv")
        if inventory.workspace.bind("Results", run_csv, ".csv").casefold() != child_csv.casefold():
            raise ValueError("Shard CSV does not match its run manifest")
        start = len(inventory.coverage)
        identity, external, context, sources, blocks = collect_run(inventory, run, {"new_project": child})
        for item in inventory.coverage[start:]:
            item["project"] = child
            if "projected_member" in item:
                item["projected_member"] = f"shards/{child}/" + item["projected_member"]
        rows.append((identity, run, external, context, sources, blocks))
    return project, rows
