"""Bind claims to a completed run and to the source records of the actual inputs."""
from __future__ import annotations

import csv as csv_reader
import hashlib
import json
from pathlib import Path

from pvsyst_auto.engineering._workspace_catalog import _sidecar_verifies_bytes
from pvsyst_auto.engineering.verification_gate import evaluate_verification_gate
from pvsyst_auto.project.paths import is_reparse_point, project_name, safe_filename, variant_id, workspace_file
from pvsyst_auto.results import fingerprint, verify_native_csv_context


class _PreliminaryTierError(ValueError):
    """Cryptographically verified run whose inputs use synthesized/reanalysis (non-measured) trust tiers."""


def _matches_digest(value, sha):
    return isinstance(value, str) and value.strip().casefold() == sha


def _has_citation(record):
    return all(isinstance(record.get(k), str) and record[k].strip() for k in ("sourceID", "locator"))


def _verified_references(source):
    refs = source.get("provenance")
    return isinstance(refs, list) and bool(refs) and all(
        isinstance(r, dict) and r.get("reference_match") is True and _has_citation(r) for r in refs)


def _measurements(components, asset):
    record = _source(components, asset["name"])
    return (_matches_digest(record.get("sha256"), asset["sha256"])
            and record.get("source_type") in ("measured", "measured_8760") and _has_citation(record))


def _resolve_inputs(store, manifest, csv_path, project, variant, diagnostics):
    from pvsyst_auto.workflows.revision import COMPONENT_KINDS, load_engineering_run

    run = load_engineering_run(store, manifest, project=project, variant=variant, csv_name=csv_path.name)
    if run["status"] != "completed":
        raise _PreliminaryTierError("Native run still requires engineering review")
    if Path(run["artifacts"]["csv"]).resolve() != csv_path.resolve() or run.get("database_references"):
        raise ValueError("The run has unresolved assets or a different CSV")
    project, variant = run["working_project"], run["working_variant"]
    assets = run["input_assets"]
    verify_native_csv_context(csv_path, {"Project": project, "Simulation variant": f"{Path(project).stem}.{variant}",
                                        "Weather data": assets["meteo"]["name"], "Geographical Site": assets["site"]["name"]})
    met = store.workspace / "Meteo" / assets["meteo"]["name"]
    with met.open("rb") as stream:
        header = stream.read(65536).lower().replace(b" ", b"")
    if b"typem=synthetic" in header or not _measurements(store.components, assets["meteo"]):
        raise _PreliminaryTierError("Missing measured weather source or digest mismatch")
    has_load = "E_User" in diagnostics.get("analyzed_columns", []) or "load_source" in assets
    if has_load and ("load_source" not in assets or not _measurements(store.components, assets["load_source"])):
        raise ValueError("Missing measured load source or digest mismatch")
    info = store.inspect(project, variant)
    required = set()
    for array in info["subarrays"]:
        for kind in ("PAN", "OND"):
            name, = array["references"][kind]
            required.add((kind, name.casefold()))
    for kind, names in info.get("system_references", {}).items():
        required.update((kind, name.casefold()) for name in names)
    observed = []
    for asset in assets.values():
        kind = COMPONENT_KINDS.get(asset["folder"])
        if not kind:
            continue
        name = asset["name"]
        if asset["library"] != "workspace":
            raise ValueError("A built-in component has no workspace source record")
        source = _source(store.components, name)
        data = store.components._path(kind, name).read_bytes()
        bound, clean = _sidecar_verifies_bytes(source, data)
        matches = _matches_digest(source.get("sha256"), asset["sha256"])
        if not clean or not matches or not _verified_references(source):
            if bound and matches:
                raise _PreliminaryTierError(f"Synthesized or preliminary component record for {name}")
            raise ValueError(f"Unverified references or electrical defaults for {name}")
        observed.append({"role": kind, "name": name, "trust_tier": "datasheet_verified"})
    if not required or {(item["role"], item["name"].casefold()) for item in observed} != required:
        raise ValueError("Run input assets do not cover the actual variant components")
    return {"manifest": manifest, "components": observed, "weather_source": "measured",
            "load_source": "measured" if has_load else None, "csv_sha256": run["result_files"]["csv"]}


_MAX_JSON = 5 * 1024 * 1024


def _obj(value):
    return value if isinstance(value, dict) else {}


def _record(path):
    if is_reparse_point(path) or not path.is_file() or path.stat().st_size > _MAX_JSON:
        return {}
    with path.open("rb") as stream:
        data = stream.read(_MAX_JSON + 1)
    return _obj(json.loads(data)) if len(data) <= _MAX_JSON else {}


def _results(workspace):
    root = Path(workspace).resolve(strict=True)
    parent = root / "Results"
    if is_reparse_point(parent) or parent.resolve() != parent:
        raise ValueError("Linked Results directory not allowed")
    return parent


def _source(components, name):
    path = _results(components.workspace) / safe_filename(name + ".sources.json", ".json")
    return _record(path)


def _identity(record):
    request = _obj(record.get("request") or record.get("request_summary"))
    project = (record.get("working_project") or request.get("new_project") or record.get("new_project")
               or record.get("project") or request.get("project"))
    variant = record.get("working_variant") or record.get("variant") or request.get("variant")
    csv = (_obj(record.get("artifacts")).get("csv") or record.get("csv_name") or
           _obj(record.get("run")).get("csv"))
    if not csv and isinstance(record.get("runs"), list) and record["runs"]:
        csv = _obj(record["runs"][-1]).get("csv")
    return project, variant, csv


def _matches_csv(saved, csv, folder):
    if not isinstance(saved, str) or not saved:
        return False
    target = Path(saved)
    if target.name.casefold() != csv.name.casefold():
        return False
    if target.parent == Path("."):
        return True
    if target.parent == Path("Results"):
        target = folder.parent / target
    if (not target.is_absolute() or is_reparse_point(target.parent) or target.parent.resolve() != folder
            or is_reparse_point(target) or target.resolve().parent != folder):
        raise ValueError("Recorded CSV is outside Results")
    return True


def _companion(store, csv, project, variant):
    folder = _results(store.workspace)
    if (is_reparse_point(csv) or is_reparse_point(csv.parent) or not csv.is_file()
            or csv.resolve().parent != folder):
        return None
    if not folder.is_dir():
        return None
    found = None
    for path in folder.iterdir():
        name = path.name.casefold()
        if not name.endswith(".json") or not (name == csv.stem.casefold() + ".json"
                or name.endswith("_house_task.json") or "_design" in name or "_annual_" in name):
            continue
        if name.endswith(".sources.json"):
            continue
        try:
            record = _record(path)
        except (OSError, ValueError, RecursionError):
            continue
        rp, rv, recorded_csv = _identity(record)
        if not all(isinstance(x, str) and x for x in (rp, rv, recorded_csv)):
            continue
        if ((project is not None and rp.casefold() != project.casefold()) or
                (variant is not None and rv.casefold() != variant.casefold())):
            continue
        if not _matches_csv(recorded_csv, csv, folder):
            continue
        if found is not None:
            raise ValueError("Ambiguous companion manifests identify this CSV")
        found = (path.name, record, project_name(rp), variant_id(rv))
    return found


def _manifest(store, csv, name):
    """Read a named companion only when its recorded CSV matches this Results file."""
    folder = _results(store.workspace)
    if (is_reparse_point(csv) or is_reparse_point(csv.parent) or not csv.is_file()
            or csv.resolve().parent != folder):
        return None
    record = _record(folder / safe_filename(name, ".json"))
    rp, rv, saved = _identity(record)
    if not _matches_csv(saved, csv, folder):
        return None
    return name, record, project_name(rp), variant_id(rv)


def discover_companion_target(store, csv_path, *, provenance=None) -> tuple[str, str] | None:
    """Best-effort diagnostic context; only evaluate_run_gate decides verification."""
    if store is None or not isinstance(getattr(store, "workspace", None), (str, Path)):
        return None
    try:
        csv = Path(csv_path)
        with store.lock:
            if "run_manifest_name" in (provenance or {}):
                candidate = _manifest(store, csv, provenance["run_manifest_name"])
            else:
                candidate = _companion(store, csv, None, None)
            if not candidate:
                return None
            _, record, rp, rv = candidate
            if record.get("status") not in ("completed", "needs_review"):
                return None
            _csv_hash(record, csv)
            _crosscheck_csv(csv, rp, rv, None)
            path = store._path(rp, rv)
            if not is_reparse_point(path) and path.is_file():
                return rp, rv
    except (OSError, ValueError, RuntimeError, KeyError, csv_reader.Error):
        pass
    return None


def _csv_hash(record, csv):
    expected = []
    aliases = {"csv", "csv_sha256", csv.name.casefold(), "results/" + csv.name.casefold()}
    for key in ("output_guards", "result_files"):
        entries = record.get(key)
        if entries is None:
            continue
        if not isinstance(entries, dict):
            raise ValueError("Invalid run output guards")
        for role, value in entries.items():
            same_path = False
            try:
                same_path = Path(role).resolve() == csv.resolve()
            except (OSError, ValueError, RuntimeError):
                pass
            if role.replace("\\", "/").removeprefix("./").casefold() in aliases or same_path:
                expected.append(value.get("sha256") if isinstance(value, dict) else value)
    for value in (record.get("csv_sha256"), _obj(record.get("metrics")).get("sha256")):
        if value is not None:
            expected.append(value)
    if not expected:
        return None
    actual = fingerprint(csv)
    if any(not _matches_digest(d, actual) for d in expected):
        raise ValueError("Stale run CSV: recorded SHA-256 differs from the diagnosed file")
    return actual


def _asset_name(row, ext, fallback=None):
    name = row.get("filename") or row.get("name")
    if not name and isinstance(row.get("path"), str):
        name = Path(row["path"]).name
    if not name and isinstance(row.get("component_id"), str):
        name = row["component_id"]
    name = name or fallback
    return safe_filename(name, "." + ext) if name else None


def _component(store, kind, row, fallback):
    name = _asset_name(row, kind, fallback)
    if not name:
        return None
    library = row.get("library", "workspace")
    if library in ("database", "builtin"):
        return {"role": kind, "name": name, "trust_tier": "builtin_proxy", "library": library}
    if library != "workspace":
        raise ValueError(f"Unknown component library for {name}")
    path = store.components._path(kind, name)
    tier = "unverified"
    if path.is_file():
        raw = store.components._read(path)
        sha = hashlib.sha256(raw).hexdigest()
        if "sha256" in row and not _matches_digest(row["sha256"], sha):
            raise ValueError(f"Stale run component: {name}")
        source = _source(store.components, name)
        bound, clean = _sidecar_verifies_bytes(source, raw)
        if clean and _verified_references(source):
            tier = "datasheet_verified"
        elif ((bound and (source.get("synthesized") or source.get("template") or
                          _obj(source.get("source_evidence")).get("artifact_origin") in ("synthesis", "template_reconstruction")))
              or ("sha256" in row and row.get("artifact_origin") in ("synthesis", "template_reconstruction"))):
            tier = "synthesized"
    elif row.get("sha256"):
        raise ValueError(f"Missing run component: {name}")
    return {"role": kind, "name": name, "trust_tier": tier, "library": library}


def _weather(store, rec, assets, req, plan):
    design = _obj(_obj(rec.get("design_evidence")).get("weather"))
    weather = _obj(req.get("weather") or rec.get("weather"))
    row = _obj(assets.get("meteo") or assets.get("met_name"))
    name = _asset_name(row, "MET", design.get("met_name") or plan.get("met") or req.get("met_name")
                       or _obj(rec.get("native_context")).get("Weather data") or rec.get("met_name"))
    hints = [design.get("source"), design.get("mode"), weather.get("mode"), weather.get("source"),
             design.get("csv_data_source"), rec.get("weather_source"), _obj(rec.get("provenance")).get("weather_source"),
             _obj(rec.get("weather_provenance")).get("source"), _obj(rec.get("weather_provenance")).get("provider")]
    measured = False
    if name:
        met = workspace_file(store.workspace, "Meteo", name, ".MET")
        if met.is_file():
            sha = fingerprint(met)
            if "sha256" in row and not _matches_digest(row["sha256"], sha):
                raise ValueError(f"Stale run weather: {name}")
            source = _source(store.components, name)
            if _matches_digest(source.get("sha256"), sha):
                hints.extend((source.get("source_type"), source.get("source"), source.get("provider")))
                measured = source.get("source_type") in ("measured", "measured_8760") and _has_citation(source)
            with met.open("rb") as stream:
                if b"typem=synthetic" in stream.read(65536).lower().replace(b" ", b""):
                    hints.append("synthetic")
        elif row.get("sha256"):
            raise ValueError(f"Missing run weather: {name}")
        else:
            name = None
    labels = {s.strip().casefold() for s in hints if isinstance(s, str)}
    if req.get("synthetic_weather") is True or any("synthetic" in label for label in labels):
        return "synthetic"
    if any("era5" in label for label in labels) or labels & {"open_meteo", "open-meteo"}:
        return "reanalysis_era5"
    return "measured" if measured else ("existing_met" if name else "unknown")


def _crosscheck_csv(csv, project, variant, met_name):
    # Older exports may omit context rows. A present but contradictory row is never evidence.
    expected = {"project": project, "simulation variant": f"{Path(project).stem}.{variant}"}
    if met_name:
        expected["weather data"] = met_name
    with csv.open("rb") as stream:
        prefix = stream.read(65536).decode("utf-8-sig", errors="replace")
    seen = set()
    for row in csv_reader.reader(prefix.splitlines(), delimiter=";"):
        key = row[0].strip().casefold() if row else ""
        if key == "date":
            break
        if key in expected:
            if key in seen or len(row) < 2 or row[1].strip().casefold() != expected[key].casefold():
                raise ValueError(f"Companion manifest contradicts native CSV {key}")
            seen.add(key)


def _preliminary(store, rec, name, csv, csv_sha, project, variant):
    req = _obj(rec.get("request") or rec.get("request_summary"))
    plan = _obj(rec.get("plan"))
    assets = {**_obj(rec.get("inputs")), **_obj(rec.get("input_assets"))}
    equipment = _obj(_obj(rec.get("design_evidence")).get("components"))
    inv = _obj(rec.get("component_inventory"))
    components = []
    for kind in ("PAN", "OND"):
        rows = [row for row in (*inv.get("assets", []), *inv.get("database_dependencies", []))
                if _obj(row).get("kind") == kind]
        if not rows:
            rows = [val for k, val in assets.items()
                    if isinstance(k, str) and k.startswith(f"{kind}:") and isinstance(val, dict)]
        if not rows:
            selected = _obj(_obj(rec.get("selected")).get(kind))
            base = {**selected, **_obj(equipment.get(kind)), **_obj(assets.get(kind))}
            refs = _obj(plan.get("component_references")).get(kind)
            if refs and not base:
                rows = [{"name": ref} for ref in (refs if isinstance(refs, list) else [refs])]
            else:
                rows = [base]
        for row in rows:
            field = kind.lower()
            row.setdefault("library", _obj(plan.get("component_libraries")).get(kind, "workspace"))
            item = _component(store, kind, row, plan.get(field) or req.get(field + "_name") or rec.get(field + "_name"))
            if item:
                components.append(item)
    met = _obj(assets.get("meteo") or assets.get("met_name"))
    _crosscheck_csv(csv, project, variant, _asset_name(met, "MET", plan.get("met") or req.get("met_name")))
    weather = _weather(store, rec, assets, req, plan)
    if not components and weather == "unknown":
        raise ValueError("Companion manifest does not identify the simulation inputs")
    return {"manifest": name, "components": components, "weather_source": weather, "load_source": None,
            "csv_sha256": csv_sha, "csv_binding": "verified_sha256" if csv_sha else "recorded_name_only",
            "project": project, "variant": variant, "run_status": rec.get("status")}


def evaluate_run_gate(diagnostics, *, store, csv_path, project, variant, provenance=None, **kwargs):
    claims = dict(provenance or {})
    manifest = claims.get("run_manifest_name")
    evidence = None
    auto = "run_manifest_name" not in claims
    assumptions = list(claims.get("assumptions") or ())
    if store is not None and csv_path is not None:
        csv = Path(csv_path)
        try:
            with store.lock:
                if auto:
                    candidate = _companion(store, csv, project, variant)
                    if candidate:
                        manifest, record, rp, rv = candidate
                        sha = _csv_hash(record, csv)
                        if record.get("operation") in {"engineering_revision", "engineering_house"}:
                            try:
                                evidence = _resolve_inputs(store, manifest, csv, rp, rv, diagnostics)
                            except _PreliminaryTierError:
                                pass
                            except (ValueError, OSError, KeyError, TypeError, AttributeError):
                                if record["operation"] != "engineering_house":
                                    raise
                        if evidence is not None:
                            # A measured sidecar must not overrule a run that explicitly used reanalysis/synthesis.
                            source = _weather(store, record, _obj(record.get("input_assets")),
                                              _obj(record.get("request")), _obj(record.get("plan")))
                            if source in ("reanalysis_era5", "synthetic"):
                                evidence["weather_source"] = source
                                assumptions.append(f"{manifest}: recorded weather source is {source}, not measured.")
                        else:
                            if record.get("status") not in {"completed", "needs_review"}:
                                raise ValueError("Companion run is not completed")
                            evidence = _preliminary(store, record, manifest, csv, sha, rp, rv)
                            assumptions.append(f"{manifest}: {record['status']}; historical component, weather and "
                                               "applicable load verification is incomplete.")
                            assumptions.append(f"Recorded weather source: {evidence['weather_source']}.")
                elif isinstance(manifest, str) and manifest:
                    evidence = _resolve_inputs(store, manifest, csv, project, variant, diagnostics)
        except (ValueError, OSError, KeyError, TypeError, AttributeError, csv_reader.Error, RuntimeError) as exc:
            evidence = None
            assumptions.append(f"Run evidence unavailable: {exc}")
    if evidence:
        evidence.update(manifest_name=manifest, auto_discovered_manifest=auto)
        if auto and claims.get("weather_source") in (None, "measured", "measured_8760"):
            claims["weather_source"] = evidence["weather_source"]
    claims["assumptions"] = assumptions
    gate = evaluate_verification_gate(diagnostics, provenance=claims, _bound_inputs=evidence, **kwargs)
    if evidence:
        gate.update(manifest_name=manifest, auto_discovered_manifest=auto)
    return gate
