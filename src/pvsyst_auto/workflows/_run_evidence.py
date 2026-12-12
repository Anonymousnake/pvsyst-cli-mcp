"""Bind claims to a completed run and to the source records of the actual inputs."""
from __future__ import annotations

from pathlib import Path

from pvsyst_auto.engineering._workspace_catalog import _sidecar_verifies_bytes, read_sources_sidecar
from pvsyst_auto.engineering.verification_gate import evaluate_verification_gate
from pvsyst_auto.results import verify_native_csv_context


def _measurements(components, asset):
    record = read_sources_sidecar(components, asset["name"])
    return (record.get("sha256") == asset["sha256"] and record.get("source_type") in ("measured", "measured_8760")
            and all(isinstance(record.get(k), str) and record[k].strip() for k in ("sourceID", "locator")))


def _resolve_inputs(store, manifest, csv_path, project, variant, diagnostics):
    from pvsyst_auto.workflows.revision import COMPONENT_KINDS, load_engineering_run

    run = load_engineering_run(store, manifest, project=project, variant=variant, csv_name=csv_path.name)
    if run["status"] != "completed":
        raise ValueError("Native run still requires engineering review")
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
        raise ValueError("Missing measured weather source or digest mismatch")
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
        source = read_sources_sidecar(store.components, name)
        data = store.components._path(kind, name).read_bytes()
        refs = source.get("provenance")
        if (not _sidecar_verifies_bytes(source, data)[1] or source.get("sha256") != asset["sha256"]
                or not isinstance(refs, list) or not refs
                or not all(r.get("reference_match") is True and r.get("sourceID") and r.get("locator") for r in refs)):
            raise ValueError(f"Unverified references or electrical defaults for {name}")
        observed.append({"role": kind, "name": name, "trust_tier": "datasheet_verified"})
    if not required or {(item["role"], item["name"].casefold()) for item in observed} != required:
        raise ValueError("Run input assets do not cover the actual variant components")
    return {"manifest": manifest, "components": observed, "weather_source": "measured",
            "load_source": "measured" if has_load else None, "csv_sha256": run["result_files"]["csv"]}


def evaluate_run_gate(diagnostics, *, store, csv_path, project, variant, provenance=None, **kwargs):
    claims = dict(provenance or {})
    manifest = claims.get("run_manifest_name")
    evidence = None
    if isinstance(manifest, str) and manifest and store is not None and csv_path is not None:
        try:
            with store.lock:
                evidence = _resolve_inputs(store, manifest, Path(csv_path), project, variant, diagnostics)
        except (ValueError, OSError, KeyError, TypeError, AttributeError) as exc:
            claims["assumptions"] = [*(claims.get("assumptions") or []), f"Run evidence unavailable: {exc}"]
    return evaluate_verification_gate(diagnostics, provenance=claims, _bound_inputs=evidence, **kwargs)
