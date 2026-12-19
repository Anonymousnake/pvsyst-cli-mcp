"""Reserve business outputs for background feasibility and BESS workflows."""
from __future__ import annotations

from collections.abc import Callable
import math
from pathlib import Path
from typing import Any

from pvsyst_auto.contracts.jobs import BackgroundJobUnsupportedError, JobTargetSet
from pvsyst_auto.project.paths import project_name, safe_filename, variant_id
from pvsyst_auto.workflows._design_outputs import design_job_targets
from pvsyst_auto.workflows._feasibility_house import house_manifest_name
from pvsyst_auto.workflows._job_targets import _targets
from pvsyst_auto.workflows._optimize_helpers import (
    enforce_sharded_stage2_preflight, validate_calendar_storage,
)
from pvsyst_auto.workflows._sim_job_store import workspace_root
from pvsyst_auto.workflows._sim_jobs import poll_sim_job, submit_sim_job
from pvsyst_auto.modeling.partition import analyze_and_partition

_FEAS = "pvsyst_run_feasibility_study"
_BESS = "pvsyst_optimize_bess_sizing"
_COMPONENT_DIR = {"PAN": "PVmodules", "OND": "Inverters", "BTR": "Batteries"}


def _number(value, minimum: float, field: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or value < minimum:
        raise ValueError(f"Invalid {field}")
    return float(value)


def _grid(payload, field, maximum, minimum):
    values = payload.get(field)
    if not isinstance(values, list) or not 1 <= len(values) <= maximum:
        raise ValueError(f"{field} must contain 1..{maximum} numbers")
    return {_number(v, minimum, field) for v in values}


def bess_job_targets(workspace: Path, request_payload: dict) -> JobTargetSet:
    """Stage 1 consumes a read-only baseline; Stage 2 claims every possible winning CSV."""
    payload = request_payload
    k = payload.get("verify_top_k", 0)
    if type(k) is not int or not 0 <= k <= 5:
        raise ValueError("verify_top_k must be an integer in 0..5")
    if k == 0:
        return JobTargetSet(())
    cfg = payload.get("verify_config")
    if not isinstance(cfg, dict) or not cfg:
        raise ValueError("verify_config is required when verify_top_k > 0")
    if payload.get("dry_run", True) is not False or payload.get("confirm") is not True:
        raise ValueError("Background Stage 2 requires dry_run=false and confirm=true")
    if payload.get("catalog_bess") is not None:
        raise BackgroundJobUnsupportedError("Catalog-selected Stage 2 CSV names depend on live hardware selection")
    if cfg.get("variant_prefix") is None:
        raise BackgroundJobUnsupportedError("Set verify_config.variant_prefix; next-free variants are not static")
    project = project_name(cfg.get("project"))
    if not isinstance(cfg["variant_prefix"], str):
        raise ValueError("verify_config.variant_prefix must be a string")
    prefix = cfg["variant_prefix"].strip()
    variants = [variant_id(f"{prefix}{rank}") for rank in range(1, k + 1)]
    unit = _number(cfg.get("battery_unit_kwh"), 0.01, "verify_config.battery_unit_kwh")
    series = cfg.get("series_count", 1)
    if type(series) is not int or not 1 <= series <= 100:
        raise ValueError("Invalid verify_config.series_count")

    # Stage 2 rounds twice (parallel pack count, then actual installed kWh).
    # Rank is unknown before execution, but every possible name is enumerable.
    energies = _grid(payload, "bess_kwh_values", 20, 0.0)
    powers = _grid(payload, "pcs_kw_values", 15, 0.01)
    parallel_counts = {max(1, round(e / (unit * series))) for e in energies if e > 0}
    actual_kwh = {round(parallel * series * unit, 2) for parallel in parallel_counts}
    sizes = {round(energy) for energy in actual_kwh}
    kw = {int(round(max(0.1, p))) for p in powers}
    paths = [Path("Projects") / project, Path("Models") / f"{prefix}_bess_verify.SFI"]
    for variant in variants:
        paths.append(Path("Projects") / f"{Path(project).stem}.{variant}")
        paths.extend(Path("Results") / f"{variant}_{energy}kWh_{power}kW.csv"
                     for energy in sizes for power in kw)
    return JobTargetSet(tuple(_targets(workspace_root(workspace), paths)))


def feasibility_job_targets(workspace: Path, spec_dict: dict) -> JobTargetSet:
    spec = spec_dict
    validate_calendar_storage(spec)
    enforce_sharded_stage2_preflight(spec)
    for key in ("iteration", "ageing_years", "pareto", "tmy_synthesis"):
        if spec.get(key) is not None:
            raise BackgroundJobUnsupportedError(f"Background feasibility does not support {key}")
    root = workspace_root(workspace)
    paths, families = [], []
    design = spec.get("design")
    if spec.get("house_run_manifest") is not None:
        house_manifest_name(spec["house_run_manifest"])
        if design is not None or spec.get("existing_csv") is not None:
            raise ValueError("Provide exactly one feasibility baseline source")
    if design is not None:
        layout = design.get("ground_layout") or {}
        if design.get("sensitivity") is not None or design.get("edit") is not None:
            raise BackgroundJobUnsupportedError("Design sensitivity/edit can create additional project variants")
        if design.get("design_sources"):
            raise BackgroundJobUnsupportedError("Study design source binding may choose weather names at runtime")
        hz = design.get("horizon")
        if ((hz is not None and hz.get("mode") not in {"none", "profile", "dem_local"})
                or (hz is None and (design.get("weather") or {}).get("fetch_horizon"))):
            raise BackgroundJobUnsupportedError("Background feasibility cannot reserve derived horizon cache paths")
        if len(layout.get("sub_orientations") or ()) > 8:
            raise BackgroundJobUnsupportedError("Background feasibility cannot enumerate >8 sub_orientations shards")
        if design.get("zones") is not None:
            zones = design.get("zones")
            if not isinstance(zones, (list, tuple)) or not zones or not design.get("new_project"):
                raise BackgroundJobUnsupportedError("Background sharded feasibility requires non-empty zones and design.new_project")
            shards, diagnostics, _ = analyze_and_partition(design)
            if diagnostics or not shards:
                detail = diagnostics[0].message if diagnostics else "unable to enumerate sharded zones"
                raise BackgroundJobUnsupportedError(f"Background feasibility sharding preflight failed: {detail}")
            for shard in shards:
                plan = design_job_targets(root, shard["spec"], {})
                plan.ensure_supported()
                paths.extend(plan.targets)
                families.extend(plan.family_prefixes)
            # The merged CSV is the Stage-1 screening input and must be reserved too.
            year = design.get("year")
            if year is None:
                raise BackgroundJobUnsupportedError("Background sharded feasibility requires design.year")
            paths.append(Path("Results") / f"{Path(design['new_project']).stem}_sharded_{year}.csv")
        else:
            plan = design_job_targets(root, design, {})
            plan.ensure_supported()
            paths.extend(plan.targets)
            families.extend(plan.family_prefixes)
            if design.get("scope", "fixed_unshaded_grid") == "fixed_unshaded_grid" and not design.get("subarrays"):
                # clone_project copies *all* native variants of the discovered template.
                families.append(Path("Projects") / (Path(design["new_project"]).stem + ".V"))

    for item in spec.get("synthesize_components") or ():
        kind = str(item.get("component_type", "")).upper()
        if kind not in _COMPONENT_DIR:
            raise ValueError("synthesize_components requires PAN, OND or BTR")
        name = safe_filename(str(item.get("new_name") or "").strip(), "." + kind, 180)
        paths.extend([Path("ComposPV") / _COMPONENT_DIR[kind] / name,
                      Path("Results") / safe_filename(name + ".sources.json", ".json")])

    if bess := spec.get("bess_sizing"):
        stage2 = bess_job_targets(root, {**bess, "dry_run": False, "confirm": True})
        paths.extend(stage2.targets)
        families.extend(stage2.family_prefixes)

    if report := spec.get("report"):
        # run_feasibility_study supplies this fallback explicitly to generate_report.
        study = str(spec.get("study_name") or "").strip()
        html = report.get("output_name") or f"{study}_feasibility.html"
        for name, suffix in ((html, ".html"), (report.get("excel_output_name"), ".xlsx"),
                             (report.get("interactive_3d_name"), ".html")):
            if name is not None:
                paths.append(Path("Results") / safe_filename(name, suffix))
    return JobTargetSet(tuple(_targets(root, paths)), tuple(_targets(root, families)))


def _submit(workspace, tool, payload, plan, runtime, runner):
    plan.ensure_supported()
    return submit_sim_job(workspace=workspace, tool_name=tool, request_payload=payload,
                          output_targets=list(plan.targets), family_prefixes=plan.family_prefixes,
                          runtime=runtime, runner=runner)


def submit_feasibility_job(*, workspace: Path, spec_dict: dict, verbose: bool,
                           force_rerun: bool, runtime: Any, runner: Callable[[], dict]) -> dict:
    payload = {"spec": spec_dict, "verbose": verbose, "force_rerun": force_rerun}
    return _submit(workspace, _FEAS, payload, feasibility_job_targets(workspace, spec_dict), runtime, runner)


def poll_feasibility_job(workspace: Path, *, job_id: str) -> dict:
    return poll_sim_job(workspace, tool_name=_FEAS, job_id=job_id)


def submit_bess_job(*, workspace: Path, request_payload: dict,
                    runtime: Any, runner: Callable[[], dict]) -> dict:
    return _submit(workspace, _BESS, request_payload, bess_job_targets(workspace, request_payload), runtime, runner)


def poll_bess_job(workspace: Path, *, job_id: str) -> dict:
    return poll_sim_job(workspace, tool_name=_BESS, job_id=job_id)
