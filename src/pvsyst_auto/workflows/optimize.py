"""Bounded Diagnose -> Patch -> Re-simulate optimization loop for PVsyst variants.

Never mutates the baseline variant in place. Default dry_run=True produces deterministic,
physics-grounded remediation patches and unified diff previews. Explicit dry_run=False with
confirm=True clones a new sequential variant per iteration (max_iterations in 1..5), applies
safe parameter updates, runs PVsystCLI, re-diagnoses, and stops immediately once high/critical
anomalies clear or no further deterministic patch applies.
"""
from __future__ import annotations

import inspect
import math
from pathlib import Path
from typing import Any

from pvsyst_auto.components.single_diode import (
    synthesize_btr_from_datasheet,
    synthesize_ond_from_datasheet,
    synthesize_pan_from_datasheet,
)
from pvsyst_auto.energy.storage import plan_tou_storage_schedule
from pvsyst_auto.engineering.diagnostics import (
    SEVERITY_ORDER,
    compact_diagnostics_summary,
    diagnose_simulation_csv,
)
from pvsyst_auto.engineering.economics import _resolve_result_csv, evaluate_economics
from pvsyst_auto.engineering.sizing import suggest_sizing
from pvsyst_auto.native.cli import VAR_GROUPS, build_sfi, summarize_results
from pvsyst_auto.scene.native_records import _next_variant_id
from pvsyst_auto.project.paths import project_name, safe_filename, variant_id, workspace_file
from pvsyst_auto.workflows._feasibility_house import resolve_feasibility_house_source
from pvsyst_auto.workflows._optimize_helpers import (
    _parse_int, _parse_float, _sizing_max_series, _record_nmod_serie_action,
    remediation_updates, study_ageing_years, validate_calendar_storage,
    enforce_sharded_stage2_preflight,
)
from pvsyst_auto.workflows._run_evidence import evaluate_run_gate
from pvsyst_auto.workflows._bess_decision import apply_study_ranking, study_bess_gate
from pvsyst_auto.workflows.bess_optimize import optimize_bess_sizing
from pvsyst_auto.workflows.design import simulate_design
from pvsyst_auto.workflows.report import generate_report

MAX_ITERATIONS_CAP = 5


def _summarize_egrid_kwh(csv_path: Path) -> float | None:
    try:
        entry = summarize_results(csv_path, ("E_Grid",))["summary"].get("E_Grid") or {}
        val = entry.get("energy_kwh")
        if val is None:
            val = entry.get("observed_energy_kwh")
        if val is None:
            val = entry.get("sum")
        return round(float(val), 2) if val is not None else None
    except (ValueError, KeyError, TypeError):
        return None


def propose_remediations(
    store,
    project: str,
    variant: str,
    diag: dict,
    *,
    allow_resize: bool = True,
    min_ambient_c: float = -10.0,
    max_operating_c: float = 65.0,
) -> dict[str, Any]:
    """Map diagnostic findings + .VC0 parameters into deterministic safe parameter patches."""
    vc_info = store.inspect_parameters(project, variant)
    subarrays = vc_info.get("subarrays") or []
    orientations = vc_info.get("orientations") or []
    sub0 = subarrays[0] if subarrays else None
    orient0 = orientations[0] if orientations else None

    findings = sorted(
        diag.get("findings") or [],
        key=lambda f: -SEVERITY_ORDER.get(f.get("severity", "info"), 0),
    )

    # Attempt optional suggest_sizing lookup if PAN/OND exist for accurate voltage bounds
    sizing_hint = None
    if sub0 is not None:
        inv_state = sub0.get("inverter_state") or {}
        pan_name = inv_state.get("PVModule")
        ond_name = inv_state.get("GInverter")
        vals = sub0.get("values") or {}
        n_ser = _parse_int(vals.get("NModSerie"))
        n_str = _parse_int(vals.get("NStringCh"))
        if pan_name and ond_name and n_ser and n_str:
            try:
                # Estimate target DC kW from current module count * PNom
                pan_entry = store.components.list("PAN", query=Path(pan_name).stem, limit=5)["items"]
                pnom = next((i["specs"].get("pnom_w") for i in pan_entry
                             if i["name"].casefold() == Path(pan_name).name.casefold()
                             and (i.get("specs") or {}).get("pnom_w")), None)
                if pnom:
                    est_dc_kw = (n_ser * n_str * pnom) / 1000.0
                    sizing_hint = suggest_sizing(
                        store, pan_name=pan_name, ond_name=ond_name,
                        target_dc_kw=est_dc_kw,
                        min_ambient_c=min_ambient_c, max_operating_c=max_operating_c,
                    )
            except (ValueError, OSError, KeyError):
                sizing_hint = None

    sub_updates, orient_updates, actions, advisories = remediation_updates(
        sub0, orient0, findings, sizing_hint, allow_resize)

    diff_preview = ""
    if sub_updates or orient_updates:
        try:
            preview = store.update_parameters(
                project,
                variant,
                orientation_id=orient0["id"] if (orient_updates and orient0) else None,
                subarray_id=sub0["id"] if (sub_updates and sub0) else None,
                orientation_updates=orient_updates or None,
                subarray_updates=sub_updates or None,
                dry_run=True,
            )
            diff_preview = preview.get("diff", "")
        except ValueError as exc:
            for act in actions:
                advisories.append({
                    "finding_code": act["finding_code"],
                    "action": "manual_review",
                    "message": f"{act['reason']} (automatic variant update unavailable: {exc})",
                })
            sub_updates = {}
            orient_updates = {}
            actions = []
            diff_preview = ""

    return {
        "has_executable_patch": bool(sub_updates or orient_updates),
        "orientation_id": orient0["id"] if (orient_updates and orient0) else None,
        "subarray_id": sub0["id"] if (sub_updates and sub0) else None,
        "orientation_updates": orient_updates,
        "subarray_updates": sub_updates,
        "actions": actions,
        "advisories": advisories,
        "diff_preview": diff_preview,
    }


def optimize_variant(
    cli,
    store,
    *,
    project: str,
    variant: str,
    csv_name: str,
    max_iterations: int = 2,
    allow_resize: bool = True,
    min_ambient_c: float = -10.0,
    max_operating_c: float = 65.0,
    thresholds: dict[str, float] | None = None,
    sfi_name: str | None = None,
    time_step: str = "hour",
    allow_window_creation: bool | None = None,
    dry_run: bool = True,
    confirm: bool = False,
) -> dict[str, Any]:
    """Propose or execute bounded Diagnose -> Clone -> Patch -> Re-simulate iterations."""
    if type(dry_run) is not bool or type(confirm) is not bool or type(allow_resize) is not bool:
        raise ValueError("dry_run, confirm, and allow_resize must be strict booleans")
    if type(max_iterations) is not int or not 1 <= max_iterations <= MAX_ITERATIONS_CAP:
        raise ValueError(f"max_iterations must be an integer in 1..{MAX_ITERATIONS_CAP}")
    if time_step not in ("hour", "subhour"):
        raise ValueError("time_step must be 'hour' or 'subhour'")

    proj = project_name(project)
    base_var = variant_id(variant)
    safe_csv = safe_filename(csv_name, ".csv")
    csv_path = workspace_file(cli.workspace, "Results", safe_csv, ".csv")
    if not csv_path.is_file():
        raise FileNotFoundError(f"Baseline result CSV not found in Results/: {safe_csv}")

    baseline_diag = diagnose_simulation_csv(
        csv_path, store=store, project=proj, variant=base_var, thresholds=thresholds
    )
    baseline_egrid = _summarize_egrid_kwh(csv_path)
    baseline_summary = {
        "variant": base_var,
        "csv": safe_csv,
        "e_grid_sum": baseline_egrid,
        "weighted_pr": baseline_diag.get("weighted_pr"),
        "diagnostics": compact_diagnostics_summary(baseline_diag),
    }

    if baseline_diag.get("status") == "blocked":
        return {
            "status": "blocked",
            "issues": list(baseline_diag.get("issues") or ["Baseline diagnostics blocked"]),
            "dry_run": dry_run,
            "project": proj,
            "baseline_variant": base_var,
            "baseline_csv": safe_csv,
            "baseline": baseline_summary,
            "proposed_remediation": None,
            "iterations": [],
            "recommended_variant": base_var,
            "converged": False,
        }

    first_proposal = propose_remediations(
        store, proj, base_var, baseline_diag,
        allow_resize=allow_resize, min_ambient_c=min_ambient_c, max_operating_c=max_operating_c,
    )

    result: dict[str, Any] = {
        "status": "preview",
        "dry_run": dry_run,
        "project": proj,
        "baseline_variant": base_var,
        "baseline_csv": safe_csv,
        "baseline": baseline_summary,
        "proposed_remediation": first_proposal,
        "iterations": [],
        "recommended_variant": base_var,
        "converged": not baseline_diag["needs_review"] and not first_proposal["has_executable_patch"],
    }

    if not baseline_diag["needs_review"] and not first_proposal["has_executable_patch"]:
        result["status"] = "no_action_needed"
        return result

    if dry_run:
        result["status"] = "preview" if first_proposal["has_executable_patch"] else "advisory_only"
        return result

    if not confirm:
        result["status"] = "blocked"
        result["issues"] = ["Execution requires confirm=true alongside dry_run=false; baseline was not modified."]
        return result

    if not first_proposal["has_executable_patch"]:
        result["status"] = "advisory_only"
        return result

    # Prepare SFI once for all re-simulation iterations
    if sfi_name:
        sfi_path = workspace_file(cli.workspace, "Models", safe_filename(sfi_name, ".sfi"), ".sfi")
        if not sfi_path.is_file():
            raise FileNotFoundError(f"Requested SFI not found in Models/: {sfi_name}")
    else:
        step_suffix = "_subhour" if time_step == "subhour" else ""
        sfi_stem = f"{Path(proj).stem}_{base_var}_opt{step_suffix}"
        sfi_path = workspace_file(cli.workspace, "Models", f"{sfi_stem}.SFI", ".sfi")
        if not sfi_path.is_file():
            build_sfi(sfi_path, list(VAR_GROUPS["all_common"]), time_step=time_step)

    current_var = base_var
    current_diag = baseline_diag
    current_proposal = first_proposal
    best_var = base_var
    best_score = (
        0 if not baseline_diag["needs_review"] else 1,
        baseline_diag["finding_count"],
        -(baseline_diag.get("weighted_pr") or 0.0),
    )

    for iteration in range(1, max_iterations + 1):
        if not current_proposal["has_executable_patch"]:
            break
        next_var = _next_variant_id(store, proj)
        store.clone(proj, current_var, next_var)
        store.update_parameters(
            proj,
            next_var,
            orientation_id=current_proposal["orientation_id"],
            subarray_id=current_proposal["subarray_id"],
            orientation_updates=current_proposal["orientation_updates"] or None,
            subarray_updates=current_proposal["subarray_updates"] or None,
            dry_run=False,
        )
        out_name = f"{Path(proj).stem}_{next_var}_opt{iteration:02d}.csv"
        out_csv = workspace_file(cli.workspace, "Results", out_name, ".csv")
        cli.run_simulation(
            proj,
            next_var,
            sfi=sfi_path,
            out_csv=out_csv,
            time_step=time_step,
            allow_window_creation=allow_window_creation,
        )
        next_diag = diagnose_simulation_csv(
            out_csv, store=store, project=proj, variant=next_var, thresholds=thresholds
        )
        next_egrid = _summarize_egrid_kwh(out_csv)

        iter_record = {
            "iteration": iteration,
            "source_variant": current_var,
            "new_variant": next_var,
            "csv": out_name,
            "applied_actions": current_proposal["actions"],
            "e_grid_sum": next_egrid,
            "weighted_pr": next_diag.get("weighted_pr"),
            "diagnostics": compact_diagnostics_summary(next_diag),
        }
        result["iterations"].append(iter_record)

        if next_diag.get("status") == "blocked":
            result["status"] = "blocked"
            result["issues"] = list(next_diag.get("issues") or ["Iteration diagnostics blocked"])
            result["converged"] = False
            break

        score = (
            0 if not next_diag["needs_review"] else 1,
            next_diag["finding_count"],
            -(next_diag.get("weighted_pr") or 0.0),
        )
        if score < best_score:
            best_score = score
            best_var = next_var

        current_var = next_var
        current_diag = next_diag
        if not current_diag["needs_review"] and current_diag["finding_count"] == 0:
            result["converged"] = True
            result["status"] = "converged"
            break
        current_proposal = propose_remediations(
            store, proj, current_var, current_diag,
            allow_resize=allow_resize, min_ambient_c=min_ambient_c, max_operating_c=max_operating_c,
        )
        if not current_diag["needs_review"] and not current_proposal["has_executable_patch"]:
            result["converged"] = True
            result["status"] = "converged"
            break
    else:
        result["status"] = "improved" if best_var != base_var else "stopped_max_iterations"

    if result["status"] == "preview":
        result["status"] = "improved" if best_var != base_var else "stopped_max_iterations"
    result["recommended_variant"] = best_var
    return result


def _synthesize_inline_component(comp_store, item: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise ValueError("synthesize_components[] entries must be dicts")
    kind = str(item.get("component_type", "")).upper()
    if kind not in ("PAN", "OND", "BTR"):
        raise ValueError("synthesize_components[].component_type must be 'PAN', 'OND', or 'BTR'")
    new_name = str(item.get("new_name") or "").strip()
    manufacturer = str(item.get("manufacturer") or "").strip()
    model = str(item.get("model") or "").strip()
    if not new_name or not manufacturer or not model:
        raise ValueError("synthesize_components[] requires new_name, manufacturer, and model")
    raw_params = item.get("params", {})
    if not isinstance(raw_params, dict):
        raise ValueError(
            f"synthesize_components[{new_name}].params must be a dict for {kind} synthesis "
            f"(got {type(raw_params).__name__}). For datasheet_text extraction or cited-provenance "
            "component synthesis, use pvsyst_build_sourced_component."
        )
    if any(not isinstance(k, str) for k in raw_params):
        raise ValueError(f"synthesize_components[{new_name}].params keys must be strings")
    params = dict(raw_params)
    synth_fn = {"PAN": synthesize_pan_from_datasheet, "OND": synthesize_ond_from_datasheet, "BTR": synthesize_btr_from_datasheet}[kind]
    sig = inspect.signature(synth_fn)
    has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    kw_params = [
        (name, param) for name, param in sig.parameters.items()
        if name not in ("manufacturer", "model")
        and param.kind in (inspect.Parameter.KEYWORD_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    allowed_params = sorted(name for name, _ in kw_params)
    required_params = sorted(name for name, param in kw_params if param.default is inspect.Parameter.empty)
    unknown = [] if has_var_kw else sorted(set(params) - set(allowed_params))
    missing = [name for name in required_params if name not in params]
    valid_hint = f"Valid {kind} params: {', '.join(allowed_params)}. " if allowed_params else ""
    if unknown or missing:
        problems: list[str] = []
        if unknown:
            problems.append(f"unknown param(s): {', '.join(unknown)}")
        if missing:
            problems.append(f"missing required param(s): {', '.join(missing)}")
        raise ValueError(
            f"Invalid synthesize_components params for {kind} ({new_name}): {'; '.join(problems)}. "
            f"{valid_hint}"
            "For datasheet_text extraction or cited-provenance component synthesis, use pvsyst_build_sourced_component."
        )
    try:
        text, meta = synth_fn(manufacturer=manufacturer, model=model, **params)
    except TypeError as exc:
        detail = str(exc).strip() or repr(exc)
        raise ValueError(
            f"Invalid synthesize_components params for {kind} ({new_name}): {detail}. "
            f"{valid_hint}"
            "For datasheet_text extraction or cited-provenance component synthesis, use pvsyst_build_sourced_component."
        ) from exc
    except ValueError as exc:
        if not str(exc).strip():
            raise ValueError(f"Failed to synthesize {kind} component '{new_name}' ({manufacturer} {model}): invalid parameter value") from exc
        raise
    target = comp_store._path(kind, new_name)
    exists = target.is_file()
    if not dry_run and not exists:
        comp_store.create(kind, new_name, text)
    return {
        "component_type": kind, "file_name": new_name, "path": str(target),
        "already_exists": exists, "created": (not dry_run and not exists), "metadata": meta,
    }


_SCREENING_NOTE = ("Stage-1 screening only (verify_top_k=0 or unverified); native PVsystCLI storage verification "
                   "required before equipment recommendation.")
_METER_NOTE = "Meter boundary conflict: demand and self-consumption savings cannot support a recommendation."


def _meter_conflict(meter):
    meter = meter or {}
    return any(s in ("blocked", "conflict") for s in (meter.get("status"), meter.get("comparison_status"),
               meter.get("overall_status"), (meter.get("comparison") or {}).get("status")))


def _meter_dependent(spec):
    tariff = spec.get("tariff") or {}
    calendar = spec.get("calendar") or {}
    return any(t.get("demand_charge") or t.get("mode") in ("tou", "self_consumption", "self_consumption_flat")
               for t in [tariff, *(calendar.get("phases") or [])]) or bool(calendar.get("demand_charge"))


def _storage_headline(summary, result, gate_blocked):
    decision = result.get("recommendation") or {}
    if not decision:
        return
    scope = decision.get("scope")
    summary.update(bess_recommendation_scope=scope, bess_metric_source=decision.get("metric_source"))
    if gate_blocked or scope == "withheld":
        summary["bess_recommendation_scope"] = "withheld"
        summary["bess_recommendation_note"] = "Storage recommendation withheld due to verification gate or incomplete evidence."
        return
    fields = ("label", "strategy", "bess_kwh", "pcs_kw", "npv", "irr_pct")
    winner = decision.get("selected")
    if scope == "screening":
        summary["recommended_bess"] = None
        leader = winner or result.get("best") or {}
        if (leader.get("bess_kwh") or 0) > 0:
            summary["bess_screening_leader"] = {k: leader.get(k) for k in fields}
        summary["bess_recommendation_note"] = _SCREENING_NOTE
    elif scope in ("full", "verified_subset") and winner:
        if (winner.get("bess_kwh") or 0) > 0:
            summary["recommended_bess"] = {k: winner.get(k) for k in fields}
        else:
            summary["recommended_bess"] = None
            summary["bess_recommendation_note"] = "PV-only baseline ranked first."


def run_feasibility_study(
    cli, store, *, spec: dict[str, Any], dry_run: bool = True, confirm: bool = False, verbose: bool = False, force_rerun: bool = False, progress: Any = None,
) -> dict[str, Any]:
    """Preview or execute a full end-to-end PV / PV+BESS feasibility study."""
    if any(type(flag) is not bool for flag in (dry_run, confirm, verbose, force_rerun)):
        raise ValueError("dry_run, confirm, verbose, and force_rerun must be strict booleans")
    if not isinstance(spec, dict):
        raise ValueError("spec must be a dict")
    if not dry_run and not confirm:
        raise ValueError("Executing pvsyst_run_feasibility_study (dry_run=False) requires confirm=True")

    validate_calendar_storage(spec)
    # Reject Stage-2 native verification before component synthesis or design side effects.
    enforce_sharded_stage2_preflight(spec)
    meter_args = {k: spec[k] for k in ("meter_comparison", "meter_settlement") if spec.get(k) is not None}
    meter_validation = None
    if meter_args:
        from pvsyst_auto.workflows._report_meter import build_meter_report_bundle
        meter_validation = build_meter_report_bundle(**meter_args).to_dict()
    meter_conflict = _meter_conflict(meter_validation) or _meter_conflict(spec.get("meter_validation"))
    calendar_args = {"calendar": spec["calendar"]} if spec.get("calendar") is not None else {}
    study_name = str(spec.get("study_name") or "").strip()
    if not study_name or len(study_name) > 100:
        raise ValueError("spec.study_name must be 1..100 characters")
    existing_csv, design_spec = spec.get("existing_csv"), spec.get("design")
    house = resolve_feasibility_house_source(cli.workspace, spec)

    ageing_years = study_ageing_years(spec, design_spec, existing_csv)

    ws: Path = cli.workspace
    comp_store = store.components
    stages: list[dict[str, Any]] = []
    est_cli_calls = 0

    financial_cfg = spec.get("financial")
    raw_study_p50 = next(
        (v for v in (
            spec.get("p50_p90"),
            (design_spec or {}).get("p50_p90"),
            (financial_cfg or {}).get("p50_p90"),
            (financial_cfg or {}).get("uncertainty"),
        ) if v is not None),
        None,
    )
    study_p50 = None
    study_p50_pass = None
    if raw_study_p50 is not None:
        from pvsyst_auto.energy.p50_p90 import resolve_p50_p90_config
        study_p50 = resolve_p50_p90_config(raw_study_p50)
        study_p50_pass = study_p50 if study_p50 is not None else {"enabled": False}

    raw_synth = spec.get("synthesize_components")
    if raw_synth is not None and not isinstance(raw_synth, list):
        raise ValueError("spec.synthesize_components must be a list of component dicts")
    synth_items = raw_synth or []
    synth_results = [_synthesize_inline_component(comp_store, item, dry_run=dry_run) for item in synth_items]
    if synth_items:
        stages.append({"stage": "components", "status": "ready" if dry_run else "completed", "count": len(synth_results)})

    sim_result: dict[str, Any] | None = None
    baseline_csv_path: Path | None = None
    baseline_csv_name: str | None = None
    proj_name: str | None = spec.get("existing_project")
    var_name: str | None = spec.get("existing_variant")
    installed_dc_kw: float | None = float(spec["installed_dc_kw"]) if spec.get("installed_dc_kw") is not None else None
    sharding_summary: dict[str, Any] | None = None

    if house:
        baseline_csv_path, baseline_csv_name = house["csv_path"], house["csv_name"]
        proj_name, var_name, installed_dc_kw = house["project"], house["variant"], house["installed_dc_kw"]
        stages.append(house["stage_entry"])
    elif existing_csv:
        baseline_csv_path = _resolve_result_csv(ws, existing_csv)
        baseline_csv_name = baseline_csv_path.name
        if installed_dc_kw is None:
            raise ValueError("spec.installed_dc_kw is required when reusing spec.existing_csv")
        stages.append({"stage": "simulation", "status": "reused", "csv_name": baseline_csv_name})
    else:
        if design_spec is None:
            raise ValueError("spec.design is required when neither spec.existing_csv nor spec.house_run_manifest is provided")
        est_cli_calls += 1
        if (design_spec.get("weather") or {}).get("mode") in ("csv", "open_meteo", "pvgis_tmy", "nasa_power"):
            est_cli_calls += 2
        if installed_dc_kw is None and design_spec.get("target_dc_kw") is not None:
            installed_dc_kw = float(design_spec["target_dc_kw"])
        design_call = {**design_spec, "p50_p90": spec["p50_p90"]} if (spec.get("p50_p90") is not None and "p50_p90" not in design_spec) else design_spec
        if progress is not None: progress.report(1, 4, f"Running design simulation for {study_name}")
        sim_result, sim_resumed = (
            __import__("pvsyst_auto.workflows.progress", fromlist=["run_or_resume_design_candidate"]).run_or_resume_design_candidate(ws, cli=cli, store=store, scope="feasibility_design", cache_payload={"design": design_call, "verbose": verbose}, runner=lambda: simulate_design(cli, store, spec=design_call, dry_run=False, verbose=verbose), extract_csv=lambda r: (
                (((r.get("artifacts") or {}).get("simulate") or {}).get("csv")
                  or (r.get("artifacts") or {}).get("merged_csv")
                  or ((r.get("sharding_summary") or {}).get("merged_csv")))
                if isinstance(r, dict) else None
            ), force_rerun=force_rerun)
            if not dry_run else (simulate_design(cli, store, spec=design_call, dry_run=True, verbose=verbose), False)
        )
        sim_status = sim_result.get("status", "unknown")
        if sim_status in ("blocked", "failed", "ready_for_weather"):
            stages.append({"stage": "simulation", "status": sim_status, "issues": sim_result.get("issues")})
            return {
                "status": sim_status, "dry_run": dry_run, "study_name": study_name, "stages": stages,
                "synthesized_components": synth_results, "simulation": sim_result,
                "issues": sim_result.get("issues") or [],
                **({"meter_validation": meter_validation} if meter_args else {}),
            }
        raw_artifacts = sim_result.get("artifacts") or {}
        sharding_summary = sim_result.get("sharding_summary")
        sim_artifacts = raw_artifacts.get("simulate") if isinstance(raw_artifacts.get("simulate"), dict) else raw_artifacts
        sim_preview = (sim_result.get("preview") or {}).get("simulation") or {}
        selected_tpl = (sim_result.get("selected") or {}).get("template") or {}
        enforce_sharded_stage2_preflight(spec, sharding_summary)
        proj_name = sim_artifacts.get("project_name") or sim_artifacts.get("project") or design_spec.get("new_project")
        var_name = sim_artifacts.get("variant") or selected_tpl.get("variant") or design_spec.get("variant") or "VC0"
        if not dry_run:
            csv_ref = (
                sim_artifacts.get("csv")
                or sim_artifacts.get("merged_csv")
                or (sim_preview.get("artifacts") or {}).get("csv")
                or (sim_preview.get("artifacts") or {}).get("merged_csv")
                or (sharding_summary or {}).get("merged_csv")
            )
            if csv_ref:
                baseline_csv_path = _resolve_result_csv(ws, Path(csv_ref).name)
                baseline_csv_name = baseline_csv_path.name
            actual_dc = (
                (spec.get("installed_dc_kw") if spec.get("installed_dc_kw") is not None else None)
                or (sharding_summary or {}).get("total_dc_kw")
                or (sim_result.get("metrics") or {}).get("nominal_dc_power_kw")
                or sim_preview.get("nominal_dc_power_kw")
                or (sim_preview.get("capacity_plan") or {}).get("installed_dc_kw")
                or (sim_result.get("sizing") or {}).get("actual_dc_kw")
            )
            if actual_dc is not None:
                installed_dc_kw = float(actual_dc)
        if spec.get("installed_dc_kw") is None and isinstance(sharding_summary, dict):
            summary_dc = sharding_summary.get("total_dc_kw")
            if summary_dc is not None:
                installed_dc_kw = float(summary_dc)
        stages.append({"stage": "simulation", "status": sim_status, "project": proj_name, "variant": var_name, "csv_name": baseline_csv_name})

    diag_project = None if sharding_summary is not None else proj_name
    diag_variant = None if sharding_summary is not None else var_name
    diag_result: dict[str, Any] | None = None
    diag_blocked = False
    verification_gate: dict[str, Any] | None = None
    if baseline_csv_path is not None and baseline_csv_path.is_file():
        diag_result = diagnose_simulation_csv(
            baseline_csv_path, store=store if (diag_project and diag_variant) else None,
            project=diag_project, variant=diag_variant, thresholds=spec.get("thresholds"),
        )
        strict_gate_diag = (
            diagnose_simulation_csv(baseline_csv_path, store=store if (diag_project and diag_variant) else None, project=diag_project, variant=diag_variant)
            if spec.get("thresholds") else diag_result
        )
        verification_gate = evaluate_run_gate(
            strict_gate_diag, store=store, csv_path=baseline_csv_path, project=diag_project, variant=diag_variant,
            provenance=spec.get("provenance"),
            selection_meta=spec.get("selection_meta"),
        )
        diag_blocked = diag_result.get("status") == "blocked"
        diag_stage_status = "blocked" if diag_blocked else ("needs_review" if diag_result.get("needs_review") else "ok")
        stages.append({"stage": "diagnostics", "status": diag_stage_status, "finding_count": diag_result.get("finding_count", 0), "confidence_tier": verification_gate["confidence_tier"]})
    else:
        stages.append({"stage": "diagnostics", "status": "planned"})

    tariff_cfg, financial_cfg, sensitivity_cfg, bess_cfg = (
        spec.get("tariff"), spec.get("financial"), spec.get("sensitivity"), spec.get("bess_sizing"),
    )
    tou_result: dict[str, Any] | None = None
    if tariff_cfg and tariff_cfg.get("mode") == "tou" and tariff_cfg.get("tou_schedule"):
        if spec.get("auto_tou_schedule") or bess_cfg:
            raw_pcs_vals = (bess_cfg or {}).get("pcs_kw_values")
            pcs_vals = [float(v) for v in raw_pcs_vals] if raw_pcs_vals else [max(1.0, (installed_dc_kw or 100.0) * 0.5)]
            bp = (bess_cfg or {}).get("bess_params") or {}
            tou_result = plan_tou_storage_schedule(
                tou_schedule=tariff_cfg["tou_schedule"],
                charge_power_kw=max(pcs_vals), discharge_power_kw=max(pcs_vals),
                cycles_per_day=int(bp["cycles_per_day"]) if bp.get("cycles_per_day") is not None else 2,
                round_trip_efficiency=float(bp["round_trip_efficiency"]) if bp.get("round_trip_efficiency") is not None else 0.88,
                min_spread=float(bp["min_spread"]) if bp.get("min_spread") is not None else 0.05,
                default_import_rate=float(tariff_cfg["import_tariff"]) if tariff_cfg.get("import_tariff") is not None else 0.0,
                default_export_rate=float(tariff_cfg["feed_in_tariff"]) if tariff_cfg.get("feed_in_tariff") is not None else 0.0,
            )
            stages.append({"stage": "tou_schedule", "status": tou_result["status"], "planned_cycles_count": tou_result["planned_cycles_count"]})

    bess_result: dict[str, Any] | None = None
    enforce_sharded_stage2_preflight(spec, sharding_summary)
    if bess_cfg:
        if not isinstance(bess_cfg, dict) or "bess_kwh_values" not in bess_cfg or "pcs_kw_values" not in bess_cfg:
            raise ValueError("spec.bess_sizing must be a dict with bess_kwh_values and pcs_kw_values")
        if (not tariff_cfg and not spec.get("calendar")) or not financial_cfg:
            raise ValueError("spec.financial and either spec.tariff or spec.calendar are required when spec.bess_sizing is configured")
        verify_k = int(bess_cfg["verify_top_k"]) if bess_cfg.get("verify_top_k") is not None else 0
        pcs_capex_kw = float(bess_cfg["pcs_capex_per_kw"]) if bess_cfg.get("pcs_capex_per_kw") is not None else 0.0
        est_cli_calls += verify_k
        if baseline_csv_path is not None and baseline_csv_path.is_file():
            bess_result = optimize_bess_sizing(
                workspace=ws, cli=cli, store=store, baseline_csv=baseline_csv_path,
                installed_dc_kw=installed_dc_kw or 100.0,
                bess_kwh_values=bess_cfg["bess_kwh_values"], pcs_kw_values=bess_cfg["pcs_kw_values"],
                tariff=tariff_cfg, financial=financial_cfg, calendar=spec.get("calendar"),
                strategies=bess_cfg.get("strategies"), load_profile=bess_cfg.get("load_profile"),
                bess_params=bess_cfg.get("bess_params"), pcs_capex_per_kw=pcs_capex_kw,
                rank_by=bess_cfg.get("rank_by") or "npv", verify_top_k=verify_k,
                verify_config=bess_cfg.get("verify_config"), catalog_bess=bess_cfg.get("catalog_bess"),
                dry_run=dry_run, confirm=confirm, verbose=True,
            )
            stages.append({"stage": "bess_optimization", "status": bess_result["status"], "evaluated_count": bess_result["evaluated_count"], "screening_best": (bess_result.get("best") or {}).get("label")})
            if verify_k and not dry_run and verification_gate:
                verification_gate = study_bess_gate(bess_result, verification_gate)
            elif diag_result is not None and isinstance(bess_result.get("best"), dict) and float(bess_result["best"].get("bess_kwh") or 0.0) > 0:
                cat_bess_sel = bess_result.get("catalog_bess_selection") or {}
                exp_rte = (((cat_bess_sel.get("recommended") or {}).get("unit_specs") or {}).get("round_trip_efficiency_pct"))
                if exp_rte is None:
                    bp_rte = (bess_cfg.get("bess_params") or {}).get("round_trip_efficiency")
                    exp_rte = float(bp_rte) * 100.0 if bp_rte is not None else None
                verification_gate = evaluate_run_gate(
                    strict_gate_diag, store=store, csv_path=baseline_csv_path, project=diag_project, variant=diag_variant,
                    bess_metrics=bess_result["best"],
                    expected_bess_rte_pct=float(exp_rte) if exp_rte is not None else None,
                    usable_bess_kwh=float(bess_result["best"].get("bess_kwh") or 0.0),
                    provenance=spec.get("provenance"),
                    selection_meta=spec.get("selection_meta"),
                )
        else:
            stages.append({"stage": "bess_optimization", "status": "planned", "grid_bess_kwh": bess_cfg["bess_kwh_values"], "grid_pcs_kw": bess_cfg["pcs_kw_values"], "verify_top_k": verify_k})

    if meter_conflict and _meter_dependent(spec) and verification_gate:
        from pvsyst_auto.engineering.verification_gate import merge_verification_gates
        verification_gate = merge_verification_gates(verification_gate, {"red_flags": [{
            "code": "METER_BOUNDARY_CONFLICT", "source": "meter_validation", "message": _METER_NOTE}]})

    econ_result: dict[str, Any] | None = None
    report_scenarios: list[dict[str, Any]] = []
    study_rank = (bess_cfg or {}).get("rank_by") or "npv"
    if baseline_csv_name is not None:
        report_scenarios.append({"label": f"{study_name}_Baseline", "csv_name": baseline_csv_name, "project": diag_project, "variant": diag_variant, "installed_dc_kw": installed_dc_kw})
        if house:
            report_scenarios[0]["house_run_manifest"] = house["house_run_manifest"]
        for vc in ((bess_result or {}).get("stage2_verification") or {}).get("verified_comparisons") or ():
            if not vc.get("comparable"):
                continue
            vc_sc: dict[str, Any] = {
                "label": vc["label"], "csv_name": vc["csv_name"],
                "project": (bess_cfg.get("verify_config") or {}).get("project") if bess_cfg else proj_name,
                "variant": vc["variant"], "installed_dc_kw": installed_dc_kw, "battery_kwh": vc["actual_battery_kwh"],
            }
            if vc.get("capex_total") is not None:
                vc_sc["capex_total"] = vc["capex_total"]
            report_scenarios.append(vc_sc)

    ageing_sweep_result: dict[str, Any] | None = None
    ageing_batch_csv: str | None = None
    if ageing_years is not None:
        est_cli_calls += 1
        from pvsyst_auto.workflows._study_ageing import study_ageing_sweep
        stage, ageing_sweep_result = study_ageing_sweep(
            cli, store, project=proj_name, variant=var_name, study=study_name, years=ageing_years,
            financial=financial_cfg or {}, dry_run=dry_run,
        )
        stages.append(stage)
        ageing_batch_csv = stage.get("batch_csv")

    if financial_cfg is not None or tariff_cfg is not None or calendar_args:
        if report_scenarios:
            econ_result = evaluate_economics(
                workspace=ws,
                scenarios=[{k: v for k, v in sc.items() if k in ("label", "csv_name", "installed_dc_kw", "battery_kwh", "capex_total") and v is not None} for sc in report_scenarios],
                ageing_batch_csv=ageing_batch_csv,
                financial=financial_cfg, tariff=tariff_cfg, sensitivity=sensitivity_cfg,
                p50_p90=study_p50_pass, include_cashflow_schedule=True, rank_by=study_rank, **calendar_args,
            )
            apply_study_ranking(bess_result or {}, econ_result, verification_gate, report_scenarios[0]["label"])
            stages.append({"stage": "economics", "status": "ok", "best_scenario": econ_result["best_scenario"], "has_sensitivity": sensitivity_cfg is not None and sensitivity_cfg.get("enabled", True)})
        else:
            stages.append({"stage": "economics", "status": "planned"})

    tmy_result: dict[str, Any] | None = None
    pareto_result: dict[str, Any] | None = None
    if spec.get("tmy_synthesis") is not None or spec.get("pareto") is not None:
        from pvsyst_auto.workflows._feasibility_advanced import run_feasibility_pareto_and_tmy

        tmy_result, pareto_result, adv_stages = run_feasibility_pareto_and_tmy(
            ws, spec, baseline_csv_path=baseline_csv_path, installed_dc_kw=installed_dc_kw, dry_run=dry_run,
        )
        stages.extend(adv_stages)

    report_cfg = spec.get("report")
    report_result: dict[str, Any] | None = None
    if report_cfg:
        out_name = report_cfg.get("output_name") or f"{study_name}_feasibility.html"
        safe_out = safe_filename(out_name, ".html")
        out_path = workspace_file(ws, "Results", safe_out, ".html")
        if out_path.exists() and not report_cfg.get("overwrite", False):
            raise FileExistsError(f"Report already exists: {out_path.name}; choose a new output_name or set overwrite=true")
        excel_name = report_cfg.get("excel_output_name")
        if excel_name is not None:
            ex_path = workspace_file(ws, "Results", safe_filename(excel_name, ".xlsx"), ".xlsx")
            if ex_path.exists() and not report_cfg.get("overwrite", False):
                raise FileExistsError(f"Excel report already exists: {ex_path.name}; choose a new excel_output_name or set overwrite=true")
        if report_cfg.get("interactive_3d_name"):
            from pvsyst_auto.workflows._feasibility_advanced import preflight_feasibility_analytics_preview
            preflight_feasibility_analytics_preview(ws, report_cfg)
        if report_scenarios:
            report_result = generate_report(
                workspace=ws, store=store, title=report_cfg.get("title") or f"{study_name} Feasibility Report",
                output_name=safe_out, scenarios=report_scenarios, ageing_batch_csv=ageing_batch_csv,
                financial=financial_cfg, tariff=tariff_cfg, sensitivity=sensitivity_cfg,
                p50_p90=study_p50_pass, bess_optimization=bess_result, rank_by=study_rank,
                language=report_cfg.get("language", "zh"), plotlyjs=report_cfg.get("plotlyjs", "cdn"),
                thresholds=spec.get("thresholds"), overwrite=bool(report_cfg.get("overwrite", False)), dry_run=dry_run,
                **({"interactive_3d_name": report_cfg.get("interactive_3d_name")} if house else {}),
                # A Stage 2 winner has its own variant; never bind its CSV to the baseline manifest.
                **({"house_run_manifest": house["house_run_manifest"]} if house and len(report_scenarios) == 1 else {}),
                **calendar_args, **meter_args,
                excel_output_name=excel_name, provenance=spec.get("provenance"), verification_gate=verification_gate,
                **({"sharding_summary": sharding_summary} if sharding_summary is not None else {}),
            )
            eff_rep_gate = (
                report_result.get("verification_gate")
                if isinstance(report_result, dict) and isinstance(report_result.get("verification_gate"), dict)
                else verification_gate
            )
            verification_gate = eff_rep_gate
            eff_rep_blocked = bool(eff_rep_gate and eff_rep_gate.get("suppress_headline_economics"))
            if eff_rep_blocked and econ_result:
                apply_study_ranking(bess_result or {}, econ_result, verification_gate, report_scenarios[0]["label"])
            if not dry_run and not eff_rep_blocked and pareto_result and pareto_result.get("pareto_front") and report_result.get("excel_report_path"):
                from pvsyst_auto.workflows._delivery_hooks import inject_preconstruction_sheets_into_xlsx

                inject_preconstruction_sheets_into_xlsx(Path(report_result["excel_report_path"]), pareto_opt=pareto_result)
            if not dry_run and not house and report_cfg.get("interactive_3d_name"):
                from pvsyst_auto.workflows._feasibility_advanced import publish_feasibility_analytics_preview

                publish_feasibility_analytics_preview(
                    ws, report_cfg=report_cfg, report_result=report_result,
                    title=report_cfg.get("title") or f"{study_name} Feasibility Report",
                    csv_path=baseline_csv_path, bess_result=bess_result,
                    pareto_result=pareto_result, gate_blocked=eff_rep_blocked,
                )
            stages.append({"stage": "report", "status": report_result["status"], "report_path": report_result["report_path"]})
            if report_result.get("excel_report_path"):
                stages[-1]["excel_report_path"] = report_result["excel_report_path"]
        else:
            stages.append({"stage": "report", "status": "planned", "report_path": str(out_path), "language": report_cfg.get("language", "zh")})
            if excel_name is not None:
                stages[-1]["excel_report_path"] = str(workspace_file(ws, "Results", safe_filename(excel_name, ".xlsx"), ".xlsx"))

    exec_summary: dict[str, Any] = {"installed_dc_kw": installed_dc_kw, "estimated_cli_calls": est_cli_calls}
    meter_conflict = meter_conflict or _meter_conflict((report_result or {}).get("meter_validation"))
    if meter_conflict:
        exec_summary["meter_boundary_conflict"] = True
        exec_summary.setdefault("warnings", []).append(_METER_NOTE)
    if isinstance(sharding_summary, dict):
        exec_summary["shard_count"] = sharding_summary.get("shard_count")
    sim_needs_review = bool(sim_result and sim_result.get("status") == "needs_review")
    diag_needs_review = bool(diag_result and diag_result.get("needs_review"))
    gate_blocked = bool(verification_gate and (verification_gate.get("suppress_headline_economics") or
                        verification_gate.get("traffic_light") == "red" or verification_gate.get("allow_investment_conclusion") is False))
    gate_blocked = gate_blocked or (meter_conflict and _meter_dependent(spec))
    combined_needs_review = (sim_needs_review or diag_needs_review or gate_blocked or bool((ageing_sweep_result or {}).get("warnings"))
                             or (bess_result or {}).get("status") == "needs_review")
    if diag_result:
        exec_summary.update(weighted_pr=diag_result.get("weighted_pr"), needs_review=combined_needs_review, finding_count=diag_result.get("finding_count"))
    elif sim_needs_review:
        exec_summary["needs_review"] = True
    if verification_gate is not None:
        exec_summary["confidence_tier"] = verification_gate["confidence_tier"]
        exec_summary["traffic_light"] = verification_gate["traffic_light"]
        exec_summary["allow_investment_conclusion"] = verification_gate["allow_investment_conclusion"]
    sc0 = None
    if gate_blocked:
        exec_summary["investment_conclusion_blocked"] = True
        exec_summary["diagnostic_only_notice"] = (_METER_NOTE if meter_conflict and _meter_dependent(spec)
                                                  else verification_gate.get("verdict_zh", "Investment conclusion withheld."))
    elif econ_result and econ_result.get("scenarios"):
        sc0 = next((sc for sc in econ_result["scenarios"] if sc["label"] == econ_result.get("best_scenario")), econ_result["scenarios"][0])
        exec_summary["financial_scenario"] = sc0["label"]
        f0 = sc0["financials"]
        exec_summary.update({
            "currency": econ_result["currency"], "year1_energy_kwh": sc0["year1_energy_kwh"],
            "lcoe": f0["lcoe"], "npv": f0["npv"], "irr_pct": f0["irr_pct"],
            "simple_payback_years": f0["simple_payback_years"], "year1_demand_savings": f0.get("year1_demand_savings", 0.0),
        })
    top_p50 = None if gate_blocked else ((sc0.get("p50_p90") if sc0 else None) or (sim_result.get("p50_p90") if sim_result else None))
    if top_p50 is not None:
        exec_summary.update({
            "p50_yield_kwh": top_p50["yields_kwh"]["P50"],
            "p90_yield_kwh": top_p50["yields_kwh"]["P90"],
            "combined_uncertainty_pct": top_p50["combined_uncertainty_pct"],
        })
        if isinstance(bank := top_p50.get("financing_bankability"), dict):
            exec_summary.update({"p90_min_dscr": bank.get("p90_min_dscr"), "p90_llcr": bank.get("p90_llcr")})
    if bess_result and bess_result.get("recommendation"):
        _storage_headline(exec_summary, bess_result, gate_blocked)
    if not gate_blocked and pareto_result and pareto_result.get("champions"):
        exec_summary["pareto_champions"] = pareto_result["champions"]
    if report_result and not dry_run:
        exec_summary["report_path"] = report_result.get("report_path")

    bess_blocked = bool(bess_result and bess_result.get("status") == "blocked_no_match")
    final_status = "blocked" if (diag_blocked or bess_blocked) else ("ready" if dry_run else ("needs_review" if combined_needs_review else "completed"))
    out = {
        "status": final_status, "dry_run": dry_run, "study_name": study_name, "stages": stages,
        "executive_summary": exec_summary, "synthesized_components": synth_results,
        "simulation": sim_result, "diagnostics": diag_result, "tou_schedule": tou_result,
        "bess_optimization": bess_result, "economics": econ_result, "report": report_result,
    }
    if meter_conflict:
        out.setdefault("warnings", []).append(_METER_NOTE)
    if sharding_summary is not None:
        out["sharding_summary"] = sharding_summary
    if meter_args:
        out["meter_validation"] = (report_result or {}).get("meter_validation", meter_validation)
    if house:
        out["house_run_binding"] = {k: v for k, v in house.items() if k not in ("csv_path", "stage_entry")}
    if tmy_result is not None:
        out["tmy_synthesis"] = tmy_result
    if pareto_result is not None:
        if gate_blocked and not dry_run:
            out["pareto_optimization"] = {
                "status": "suppressed_by_verification_gate",
                "evaluated_count": pareto_result.get("evaluated_count", 0),
                "pareto_front_count": pareto_result.get("pareto_front_count", 0),
                "reason": verification_gate["verdict_zh"] if verification_gate else "Verification gate blocked headline economics",
            }
        else:
            out["pareto_optimization"] = pareto_result
    if verification_gate is not None: out["verification_gate"] = verification_gate
    if ageing_sweep_result is not None: out["ageing_sweep"] = ageing_sweep_result
    if top_p50 is not None: out["p50_p90"] = top_p50
    if sim_result is not None and locals().get("sim_resumed"): out["resumed_candidates"] = 1
    if progress is not None: progress.report(4, 4, f"Feasibility study {study_name} finished ({final_status})")
    return __import__("pvsyst_auto._response_compact", fromlist=["compact_feasibility_response"]).compact_feasibility_response(out, verbose=verbose)
