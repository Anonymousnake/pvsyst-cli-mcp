"""Validate and bind a feasibility baseline from a completed house run."""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any

from pvsyst_auto.project.paths import safe_filename
from pvsyst_auto.results import fingerprint
from pvsyst_auto.workflows._report_run import _bound, _power_conflict, _record, resolve_scenario_house_run


def compute_economics_revision_sha256(*, csv_sha256: str | None, tariff: dict | None,
                                      calendar: dict | None, financial: dict | None) -> str:
    """Bind the economics inputs to the exact baseline bytes, independent of dict order."""
    data = {"csv_sha256": csv_sha256, "tariff": tariff, "calendar": calendar, "financial": financial}
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def house_manifest_name(name: str) -> str:
    """Require a clean file name, never a path or an arbitrary JSON artifact."""
    safe_filename(name, ".json")
    if name != name.strip() or not name.lower().endswith("_house_task.json"):
        raise ValueError("Expected a clean *_house_task.json filename in Results")
    return name


def _positive_kw(value: Any) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError("House run installed_dc_kw must be a finite positive number")
    return float(value)


def resolve_feasibility_house_source(workspace: Path, spec: dict[str, Any]) -> dict[str, Any]:
    """Validate the exclusive source selector; return a binding only for house reuse."""
    sources = [k for k in ("design", "existing_csv", "house_run_manifest") if spec.get(k) is not None]
    if len(sources) != 1 or not spec[sources[0]]:
        raise ValueError("Provide exactly one of spec.design, spec.existing_csv or spec.house_run_manifest")
    if sources[0] != "house_run_manifest":
        return {}
    name = house_manifest_name(spec["house_run_manifest"])
    record = _record(workspace, name)
    if (record.get("native_consumption_verified") is not True
            or record.get("status") not in ("completed", "needs_review")
            or record.get("phase", "completed") != "completed"):
        raise ValueError("House run must be completed with native_consumption_verified=true")
    scenario = {"house_run_manifest": name}
    for key in ("project", "variant"):
        value = spec.get("existing_" + key)
        if value is not None:
            if not isinstance(value, str) or not value:
                raise ValueError(f"House run {key} mismatch")
            scenario[key] = value
    try:
        bound = resolve_scenario_house_run(workspace, scenario)
    except ValueError as exc:
        if str(exc).startswith("Stale house run CSV:"):
            raise ValueError(f"{exc} (output guard mismatch)") from exc
        raise
    if _record(workspace, name) != record:
        raise ValueError("House run manifest changed during resolution")
    csv = _bound(workspace, "Results", bound["csv_name"], ".csv")
    if not csv.is_file():
        raise FileNotFoundError(f"House run CSV is missing: {csv.name}")
    recorded, supplied = bound.get("installed_dc_kw"), spec.get("installed_dc_kw")
    if recorded is not None:
        recorded = _positive_kw(recorded)
    power = _positive_kw(supplied) if supplied is not None else _positive_kw(recorded)
    if recorded is not None and _power_conflict(power, recorded):
        raise ValueError("House run installed_dc_kw mismatch")
    identity = {k: bound[k] for k in ("project", "variant", "csv_name", "house_run_manifest")}
    metadata = {k: record[k] for k in ("coordinate_frame", "geometry_audit", "auto_layout_summary") if k in record}
    if record.get("status") == "needs_review":
        metadata["house_status"] = "needs_review"
    verified_csv = bound.get("csv_sha256")
    baseline_sha = verified_csv or fingerprint(csv)
    revision = compute_economics_revision_sha256(csv_sha256=baseline_sha, tariff=spec.get("tariff"),
                                                 calendar=spec.get("calendar"), financial=spec.get("financial"))
    provenance = {"historical_binding_status": bound["historical_binding_status"],
                  "repricing_basis": {"csv_sha256": baseline_sha, "verified_csv_sha256": verified_csv,
                                      **({"variant_sha256": bound["variant_sha256"]} if "variant_sha256" in bound else {})},
                  "economics_revision_sha256": revision}
    return {**identity, **provenance, "csv_path": csv, "installed_dc_kw": power, "house_metadata": metadata,
            "stage_entry": {"stage": "simulation", "status": "reused_house_run", **identity, **provenance}}
