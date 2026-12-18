"""Validate and bind a feasibility baseline from a completed house run."""
from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from pvsyst_auto.project.paths import safe_filename
from pvsyst_auto.results import fingerprint
from pvsyst_auto.workflows._report_run import _bound, _record, resolve_scenario_house_run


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
    bound = resolve_scenario_house_run(workspace, scenario)
    if _record(workspace, name) != record:
        raise ValueError("House run manifest changed during resolution")
    csv = _bound(workspace, "Results", bound["csv_name"], ".csv")
    if not csv.is_file():
        raise FileNotFoundError(f"House run CSV is missing: {csv.name}")
    if "output_guards" in record:
        guards = record["output_guards"]
        if not isinstance(guards, dict) or guards.get("csv") != fingerprint(csv):
            raise ValueError("House run CSV no longer matches its verified output guard")
    recorded, supplied = bound.get("installed_dc_kw"), spec.get("installed_dc_kw")
    if recorded is not None:
        recorded = _positive_kw(recorded)
    power = _positive_kw(supplied) if supplied is not None else _positive_kw(recorded)
    if recorded is not None and not math.isclose(power, recorded, rel_tol=1e-6):
        raise ValueError("House run installed_dc_kw mismatch")
    identity = {k: bound[k] for k in ("project", "variant", "csv_name", "house_run_manifest")}
    metadata = {k: record[k] for k in ("coordinate_frame", "geometry_audit", "auto_layout_summary") if k in record}
    if record.get("status") == "needs_review":
        metadata["house_status"] = "needs_review"
    return {**identity, "csv_path": csv, "installed_dc_kw": power, "house_metadata": metadata,
            "stage_entry": {"stage": "simulation", "status": "reused_house_run", **identity}}
