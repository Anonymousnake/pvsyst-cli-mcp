"""Simulation orchestration MCP operations; weather, storage, results, and engineering live in sibling api modules."""
from __future__ import annotations
from pvsyst_auto.contracts.evidence import with_evidence

from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context
from pydantic import Field, StrictBool, StrictInt, StrictStr

from pvsyst_auto.api.context import (
    categorized_tool,
    cli,
    optional_path,
    resolve_lazy_attr,
    simulation_csv_path,
    simulation_preflight,
    variant_store,
    workspace_path,
)
from pvsyst_auto.api.schemas import (
    HouseTaskRequest,
    SingleDesignRequest,
    StrictNum,
    _StrictModel,
)
from pvsyst_auto.native.cli import VAR_GROUPS, build_sfi

_LAZY_EXPORTS = {
    "poll_batch_sweep_job": "pvsyst_auto.workflows.batch",
    "run_batch_sweep": "pvsyst_auto.workflows.batch",
    "simulate_design": "pvsyst_auto.workflows.design",
    "optimize_variant": "pvsyst_auto.workflows.optimize",
}


def __getattr__(name: str):
    if mod_path := _LAZY_EXPORTS.get(name):
        return resolve_lazy_attr(globals(), name, mod_path)
    if target := _COMPAT_EXPORTS.get(name):
        from importlib import import_module

        mod = import_module(f"pvsyst_auto.api.{target}")
        return getattr(mod, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class BatchSweepRequest(_StrictModel):
    """Parametric PVsyst UserBatch sweep specification (Cartesian grid or explicit scenarios)."""

    project: StrictStr
    variant: StrictStr
    sweep_name: StrictStr
    grid: dict[StrictStr, list[Any]] | None = None
    scenarios: list[dict[StrictStr, Any]] | None = None
    result_variables: list[StrictStr] | None = None
    sort_by: StrictStr = "E_Grid"
    sort_descending: StrictBool = True
    export_hourly: StrictBool = False
    log_level: StrictInt | None = 3
    allow_window_creation: StrictBool | None = None
    use_cache: StrictBool = False
    surrogate_top_k: Annotated[StrictInt, Field(ge=1, le=50)] | None = None
    surrogate_mode: Literal["rbf", "physics_bvh"] = "rbf"


@categorized_tool()
def pvsyst_build_sfi(filename: str, variables: str = "all_common", time_step: str = "hour") -> dict:
    """Create a new export definition (.SFI) in workspace/Models from a preset group
    (energy, inverter_losses, all_common, shading, soiling, grid_limit, grid_storage, bifacial)
    or comma-separated vi* variables, with time_step='hour' (default), 'subhour', 'day', or 'month'."""
    with cli()._lock:
        target = workspace_path("Models", filename, ".sfi")
        names = (VAR_GROUPS[variables] if variables in VAR_GROUPS
                 else [part.strip() for part in variables.split(",")])
        build_sfi(target, list(names), time_step=time_step)
    return {"sfi": str(target), "variables": list(names), "time_step": time_step.strip().lower()}


@categorized_tool()
def pvsyst_run_batch_sweep(
    spec: BatchSweepRequest | None = None,
    dry_run: StrictBool = True,
    background: StrictBool | None = None,
    job_id: StrictStr | None = None,
    ctx: Context | None = None,
) -> dict:
    """Use for parametric multi-variable PVsystCLI sweeps (tilt, pitch, albedo, soiling, MPPT, <=100 scenarios) on an existing project/variant (use pvsyst_optimize_bess_sizing for fast BESS capacity sweeps).
    When background is omitted, sweeps with >=4 scenarios automatically run in the background (poll with job_id) to avoid MCP timeouts; pass background=false to force synchronous execution."""
    from pvsyst_auto.workflows.progress import make_progress
    prog = make_progress(ctx)
    if job_id is not None:
        if spec is not None:
            raise ValueError("Provide either job_id (to poll an existing background sweep) or spec, not both")
        prog.report(0, 1, f"Polling batch sweep job {job_id}")
        res = resolve_lazy_attr(globals(), "poll_batch_sweep_job", "pvsyst_auto.workflows.batch")(cli(), job_id)
        prog.report(1, 1, f"Batch sweep job {job_id}: {res.get('status', 'unknown')}")
        return res
    if spec is None:
        raise ValueError("Provide spec to start/preview a batch sweep, or job_id to poll a running background sweep")
    prog.report(0, 2, f"Starting batch sweep {spec.sweep_name} (dry_run={dry_run})")
    res = resolve_lazy_attr(globals(), "run_batch_sweep", "pvsyst_auto.workflows.batch")(
        cli(),
        project=spec.project,
        variant=spec.variant,
        sweep_name=spec.sweep_name,
        grid=spec.grid,
        scenarios=spec.scenarios,
        result_variables=spec.result_variables,
        sort_by=spec.sort_by,
        sort_descending=spec.sort_descending,
        export_hourly=spec.export_hourly,
        dry_run=dry_run,
        background=background,
        log_level=spec.log_level,
        allow_window_creation=spec.allow_window_creation,
        use_cache=spec.use_cache,
        surrogate_top_k=spec.surrogate_top_k,
        surrogate_mode=spec.surrogate_mode,
    )
    prog.report(2, 2, f"Batch sweep {spec.sweep_name}: {res.get('status', 'done')}")
    return res


@categorized_tool()
def pvsyst_optimize_variant(
    project: StrictStr, variant: StrictStr, csv_name: StrictStr,
    max_iterations: Annotated[StrictInt, Field(ge=1, le=5)] = 2,
    allow_resize: StrictBool = True,
    min_ambient_c: StrictNum = -10.0,
    max_operating_c: StrictNum = 65.0,
    thresholds: dict[StrictStr, StrictNum] | None = None,
    sfi_name: StrictStr | None = None,
    time_step: Literal["hour", "subhour"] = "hour",
    allow_window_creation: StrictBool | None = None,
    dry_run: StrictBool = True,
    confirm: StrictBool = False,
) -> dict:
    """Use after pvsyst_diagnose_results to automatically clone, patch, and re-simulate an existing variant to resolve anomalies (use pvsyst_run_engineering_task for deliberate design revisions/repowering).
    Default dry_run=true returns deterministic remediation actions and diffs; dry_run=false with confirm=true clones sequential variants up to max_iterations (1..5)."""
    return resolve_lazy_attr(globals(), "optimize_variant", "pvsyst_auto.workflows.optimize")(
        cli(), variant_store(),
        project=project, variant=variant, csv_name=csv_name,
        max_iterations=max_iterations, allow_resize=allow_resize,
        min_ambient_c=min_ambient_c, max_operating_c=max_operating_c,
        thresholds=thresholds, sfi_name=sfi_name, time_step=time_step,
        allow_window_creation=allow_window_creation,
        dry_run=dry_run, confirm=confirm,
    )


def _house_request(spec: HouseTaskRequest) -> dict:
    request = spec.model_dump(exclude_none=True)
    if spec.design_sources and "purpose" not in spec.model_fields_set:
        request.pop("purpose", None)
    if spec.design_sources and spec.electrical_basis and "min_ambient_temp_c" not in spec.electrical_basis.model_fields_set:
        request["electrical_basis"].pop("min_ambient_temp_c", None)
    return request


def _run_house_task_sync(
    current,
    store,
    spec: HouseTaskRequest,
    *,
    dry_run: bool,
    confirm: bool,
    resume: bool,
    retry_simulation: bool,
    verbose: bool,
) -> dict:
    from pvsyst_auto.workflows.house import run_house_task

    request = _house_request(spec)
    delivery = request.pop("delivery_zip", None)
    source_report = None
    if spec.design_sources is None and spec.purpose == "as_built":
        from pvsyst_auto.workflows._house_sources import resolve_house_design_sources
        request, locks = resolve_house_design_sources(store, request)
        if locks.get("issues"):
            return {"status": "blocked", "stage": "as_built", "dry_run": dry_run,
                    "native_consumption_verified": False, "issues": locks["issues"]}
    if spec.design_sources is not None:
        if spec.design_sources.inspect_only and delivery is not None:
            raise ValueError("Delivery requires an executable project design")
        if spec.design_sources.inspect_only and not dry_run:
            raise ValueError("inspect_only requires dry_run=true")
        from pvsyst_auto.api.schemas_facts import expand_manifest
        from pvsyst_auto.workflows._house_sources import resolve_house_design_sources
        from pvsyst_auto.workflows.execution import summarize_sources

        manifest = None
        try:
            request["design_sources"], manifest = expand_manifest(store.workspace, request["design_sources"])
        except (OSError, ValueError) as exc:
            return {
                "status": "blocked", "stage": "design_sources", "dry_run": dry_run,
                "native_consumption_verified": False,
                "issues": [{"field": "design_sources.manifest",
                            "message": "Invalid or unreadable workspace manifest" if isinstance(exc, OSError) or hasattr(exc, "errors") else str(exc)}],
            }
        request, source_report = resolve_house_design_sources(store, request, manifest=manifest)
        if spec.design_sources.inspect_only:
            return {
                "status": "blocked" if source_report.get("issues") else "inspected",
                "stage": "design_sources", "dry_run": True,
                "issues": source_report.get("issues", []),
                "warnings": source_report.get("warnings", []),
                "design_facts": source_report,
            }
        if source_report.get("issues"):
            return {
                "status": "blocked", "stage": "design_sources", "dry_run": dry_run,
                "native_consumption_verified": False,
                "issues": source_report["issues"],
                "warnings": source_report.get("warnings", []),
                "design_facts": source_report if verbose else summarize_sources(source_report),
            }
        request = HouseTaskRequest.model_validate(request).model_dump(exclude_none=True)
    if delivery is not None:
        from pvsyst_auto.workflows.execution import delivery_preflight, finish_delivery
        if stopped := delivery_preflight(store, delivery, dry_run):
            return stopped
    if spec.physical_layout:
        from pvsyst_auto.workflows.physical_design import prepare_roof
        try:
            request, layout_report = prepare_roof(store, request)
            request = HouseTaskRequest.model_validate(request).model_dump(exclude_none=True)
        except (ValueError, KeyError, OSError, ArithmeticError) as exc:
            return {
                "status": "blocked", "stage": "physical_layout", "dry_run": dry_run,
                "native_consumption_verified": False,
                "issues": [{"field": "physical_layout", "message": str(exc)}],
            }
    from pvsyst_auto.workflows._design_outputs import house_target
    from pvsyst_auto.workflows._run_receipt import record_success
    capture = not dry_run and confirm and house_target(store, request['new_project'], resume)
    result = run_house_task(
        store, store.components, current, request=request,
        dry_run=dry_run, confirm=confirm, resume=resume,
        retry_simulation=retry_simulation, verbose=verbose or bool(delivery),
    )
    if source_report is not None:
        from pvsyst_auto.workflows._house_sources import attach_house_design_facts
        attach_house_design_facts(result, source_report, verbose=verbose or bool(delivery))
    if spec.physical_layout:
        from pvsyst_auto.workflows.physical_design import attach_roof
        attach_roof(result, layout_report, verbose or bool(delivery))
    if capture:
        record_success(store, current, 'house', spec, request, result, source_report)
    if delivery:
        delivered = finish_delivery(store, result, request, delivery, dry_run=dry_run, verbose=verbose)
        if 'run_receipt' in result:
            delivered['run_receipt'] = result['run_receipt']
        return delivered
    return with_evidence(result)


@categorized_tool()
def pvsyst_run_house_task(
    spec: HouseTaskRequest | None = None,
    dry_run: StrictBool = True,
    confirm: StrictBool = False,
    resume: StrictBool = False,
    retry_simulation: StrictBool = False,
    verbose: StrictBool = False,
    background: StrictBool = False,
    job_id: StrictStr | None = None,
) -> dict:
    """Model 3D rooftop PV with roof planes, obstacles and design_sources. Use pvsyst_simulate_design for ground arrays.
    Build .pvc2 and a native variant. Run or resume annual CLI simulation. For long runs set background=true, dry_run=false, confirm=true and poll job_id."""
    if job_id is not None:
        if (spec is not None or background or not dry_run or confirm or resume or retry_simulation or verbose):
            raise ValueError("When job_id is provided, pass only job_id to poll an existing background house task")
        from pvsyst_auto.workflows._sim_jobs import poll_sim_job
        return poll_sim_job(cli().workspace, tool_name="pvsyst_run_house_task", job_id=job_id)
    if spec is None:
        raise ValueError("Provide spec to preview/run a house task, or job_id to poll an existing background job")
    current = cli()
    store = variant_store()
    if background:
        if dry_run or not confirm:
            raise ValueError("background=true requires dry_run=false and confirm=true")
        from pvsyst_auto.api.runtime import current_runtime
        from pvsyst_auto.workflows._sim_jobs import house_job_targets, submit_sim_job

        req_payload = {
            "spec": _house_request(spec),
            "dry_run": False, "confirm": True, "resume": resume,
            "retry_simulation": retry_simulation, "verbose": verbose,
        }
        bound_rt = current_runtime.get()
        return submit_sim_job(
            workspace=current.workspace,
            tool_name="pvsyst_run_house_task",
            request_payload=req_payload,
            output_targets=house_job_targets(current.workspace, req_payload["spec"], include_receipt=True),
            runtime=bound_rt,
            runner=lambda: _run_house_task_sync(
                current, store, spec,
                dry_run=False, confirm=True, resume=resume,
                retry_simulation=retry_simulation, verbose=verbose,
            ),
        )
    return _run_house_task_sync(
        current, store, spec,
        dry_run=dry_run, confirm=confirm, resume=resume,
        retry_simulation=retry_simulation, verbose=verbose,
    )


@simulation_preflight
def _simulation_options(
    *,
    sfi_name: str, csv_name: str, pdf_name: str, met_name: str, rvt_name: str,
    params_name: str, batch_params_name: str, batch_rvt_name: str, site_name: str,
    synthetic_weather: bool, time_step: str, start_date: str, end_date: str,
    report_language: str, report_pages: str, recompute_shading: bool | None,
    log_level: int | None, allow_window_creation: bool | None,
) -> dict:
    return dict(
        sfi=optional_path("Models", sfi_name, ".sfi"),
        out_csv=simulation_csv_path(csv_name),
        report_pdf=optional_path("Results", pdf_name, ".pdf"),
        met=optional_path("Meteo", met_name, ".met"),
        rvt=optional_path("Models", rvt_name, ".rvt"),
        params=optional_path("UserData", params_name, ".dat"),
        batch_params=optional_path("UserBatch", batch_params_name, ".csv"),
        batch_rvt=optional_path("UserBatch", batch_rvt_name, ".rvt"),
        site=optional_path("Sites", site_name, ".sit"),
        synthetic_weather=synthetic_weather, time_step=time_step or None,
        start_date=start_date or None, end_date=end_date or None,
        report_language=report_language or None,
        report_pages=[p.strip() for p in report_pages.split(",")] if report_pages else None,
        recompute_shading=recompute_shading, log_level=log_level,
        allow_window_creation=allow_window_creation,
    )


@simulation_preflight
def _preflight_simulation(current, project, variant, options, met_name, batch_params_name, synthetic_weather,
                          start_date, end_date):
    current.preflight_run_simulation(project, variant, **options)
    if not synthetic_weather and not batch_params_name:
        from pvsyst_auto.workflows.execution import check_run_weather
        check_run_weather(current.workspace, project, variant, met_name,
                          start_date=start_date or None, end_date=end_date or None)


def _run_simulation_sync(
    current,
    project: str,
    variant: str,
    *,
    options: dict,
    met_name: str,
    site_name: str,
    csv_name: str,
    batch_params_name: str,
    synthetic_weather: bool,
    start_date: str,
    end_date: str,
    allow_window_creation: bool | None,
    store=None,
) -> dict:
    with current._lock:
        # Pure filename/path/date/output checks run before any license query or help launch.
        _preflight_simulation(current, project, variant, options, met_name, batch_params_name, synthetic_weather,
                              start_date, end_date)
        from pvsyst_auto.project.paths import read_pending_synthetic_bootstrap
        pending = read_pending_synthetic_bootstrap(current.workspace, project) if synthetic_weather else None
        should_rebind = bool(
            synthetic_weather and pending is not None and site_name
            and (not pending.get("site") or pending["site"].casefold() == site_name.casefold())
        )
        if should_rebind and not csv_name:
            raise ValueError(
                f"Finalizing pending synthetic project {project} requires csv_name so generated weather can be verified and rebound"
            )
        license_state = current.license_info(allow_window_creation=allow_window_creation)
        if license_state.get("status") == "TRIAL" and license_state.get("remaining_executions") == 0:
            raise ValueError("PVsystCLI reports no remaining trial executions")
        from pvsyst_auto.native.cli import PVsystReportError
        try:
            sim_result = current.run_simulation(project, variant, **options)
        except PVsystReportError as exc:
            return {**exc.result, "diagnostics": current._redact(exc.result["diagnostics"]),
                    "report_error": current._redact(exc.result["report_error"]), "native_consumption_verified": False}
        if should_rebind and sim_result.get("csv"):
            from pvsyst_auto.project.synthesize import rebind_synthetic_meteo
            active_store = store if store is not None else variant_store()
            if not rebind_synthetic_meteo(active_store, project, site_name, Path(sim_result["csv"]), sim_result):
                sim_result["status"] = "needs_review"
        if sim_result.get("csv") and not options.get("batch_params"):
            from pvsyst_auto.engineering.diagnostics import compact_diagnostics_summary, diagnose_simulation_csv

            try:
                active_store = store if store is not None else variant_store()
                diag = diagnose_simulation_csv(
                    sim_result["csv"], store=active_store, project=project, variant=variant,
                )
            except (ValueError, OSError):
                try:
                    diag = diagnose_simulation_csv(sim_result["csv"])
                except (ValueError, OSError):
                    diag = None
            if diag is not None:
                sim_result["physical_diagnostics"] = compact_diagnostics_summary(diag)
                if diag.get("needs_review") or diag.get("status") == "blocked":
                    sim_result["status"] = "needs_review"
                else:
                    sim_result.setdefault("status", "completed")
        return sim_result


@categorized_tool()
def pvsyst_run_simulation(
    project: str = "", variant: str = "",
    sfi_name: str = "", csv_name: str = "", pdf_name: str = "",
    met_name: str = "", rvt_name: str = "",
    params_name: str = "", batch_params_name: str = "",
    batch_rvt_name: str = "", site_name: str = "",
    synthetic_weather: StrictBool = False,
    time_step: str = "", start_date: str = "", end_date: str = "",
    report_language: str = "", report_pages: str = "",
    recompute_shading: StrictBool | None = None,
    log_level: StrictInt | None = None,
    allow_window_creation: StrictBool | None = None,
    background: StrictBool = False,
    job_id: StrictStr | None = None,
    replay_zip: StrictStr = "",
) -> dict:
    """Run a prepared project/variant. Use dotted dates (2025.01.01), hour/subhour, an existing Models SFI and language codes (en). PDF requires windows. Poll background runs with job_id only.
    Or check replay_zip in Results; add only a fresh csv_name to replay its SFI in isolation."""
    if job_id is not None:
        has_exec_arg = any((
            project, variant, sfi_name, csv_name, pdf_name, met_name, rvt_name,
            params_name, batch_params_name, batch_rvt_name, site_name, synthetic_weather,
            time_step, start_date, end_date, report_language, report_pages,
            recompute_shading is not None, log_level is not None,
            allow_window_creation is not None, background, replay_zip,
        ))
        if has_exec_arg:
            raise ValueError("When job_id is provided, pass only job_id to poll an existing background simulation")
        from pvsyst_auto.workflows._sim_jobs import poll_sim_job
        return poll_sim_job(cli().workspace, tool_name="pvsyst_run_simulation", job_id=job_id)
    if replay_zip:
        from pvsyst_auto.replay import check_archive, replay_package

        if any((project, variant, sfi_name, pdf_name, met_name, rvt_name, params_name, batch_params_name,
                batch_rvt_name, site_name, synthetic_weather, time_step, start_date, end_date, report_language,
                report_pages, recompute_shading is not None, log_level is not None, allow_window_creation is not None,
                background)):
            raise ValueError("Use replay_zip with only a fresh csv_name; the checked ZIP supplies the run settings")
        package = workspace_path("Results", replay_zip, ".zip")
        if not csv_name:
            return check_archive(package)
        return replay_package(package, cli_path=cli().cli, output_csv=simulation_csv_path(csv_name))
    if not project or not variant:
        raise ValueError("Provide project and variant to run a simulation, or job_id to poll an existing background job")
    current = cli()
    options = _simulation_options(
        sfi_name=sfi_name, csv_name=csv_name, pdf_name=pdf_name, met_name=met_name, rvt_name=rvt_name,
        params_name=params_name, batch_params_name=batch_params_name, batch_rvt_name=batch_rvt_name,
        site_name=site_name, synthetic_weather=synthetic_weather, time_step=time_step,
        start_date=start_date, end_date=end_date, report_language=report_language,
        report_pages=report_pages, recompute_shading=recompute_shading,
        log_level=log_level, allow_window_creation=allow_window_creation,
    )

    def run():
        return _run_simulation_sync(
            current, project, variant,
            options=options, met_name=met_name, site_name=site_name,
            csv_name=csv_name, batch_params_name=batch_params_name,
            synthetic_weather=synthetic_weather, start_date=start_date,
            end_date=end_date, allow_window_creation=allow_window_creation,
        )

    if background:
        _preflight_simulation(current, project, variant, options, met_name, batch_params_name, synthetic_weather,
                              start_date, end_date)
        from pvsyst_auto.api.runtime import current_runtime
        from pvsyst_auto.workflows._sim_jobs import simulation_job_targets, submit_sim_job

        req_payload = {
            "project": project, "variant": variant, "sfi_name": sfi_name, "csv_name": csv_name,
            "pdf_name": pdf_name, "met_name": met_name, "rvt_name": rvt_name,
            "params_name": params_name, "batch_params_name": batch_params_name,
            "batch_rvt_name": batch_rvt_name, "site_name": site_name,
            "synthetic_weather": synthetic_weather, "time_step": time_step,
            "start_date": start_date, "end_date": end_date,
            "report_language": report_language, "report_pages": report_pages,
            "recompute_shading": recompute_shading, "log_level": log_level,
            "allow_window_creation": allow_window_creation,
        }
        return submit_sim_job(
            workspace=current.workspace,
            tool_name="pvsyst_run_simulation",
            request_payload=req_payload,
            output_targets=simulation_job_targets(current.workspace, options),
            runtime=current_runtime.get(),
            runner=run,
        )
    return run()


_SIMULATION_MIRRORS = frozenset((
    "design_evidence", "loss_provenance", "physical_effects", "selected", "scene_summary", "metrics",
    "exported_columns", "utility_summary", "design_summary", "weather_comparison",
))


def _same_json(left, right):
    # Python considers False == 0 even inside nested objects; those are different wire values.
    if left is right:
        return True
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_same_json(v, right[k]) for k, v in left.items())
    if isinstance(left, list):
        return len(left) == len(right) and all(_same_json(a, b) for a, b in zip(left, right))
    return left == right


def _deduplicate_simulation_preview(result: dict) -> dict:
    """Remove only exact mirrors at the response boundary; leave packaging inputs intact."""
    out = result
    preview = out.get("preview")
    if isinstance(preview, dict) and isinstance(sim := preview.get("simulation"), dict):
        duplicate = {key for key in _SIMULATION_MIRRORS.intersection(sim, out) if _same_json(sim[key], out[key])}
        if duplicate:
            out = {**out, "preview": {**preview, "simulation": {k: v for k, v in sim.items() if k not in duplicate}}}
    evidence = out.get("design_evidence")
    if (
        isinstance(evidence, dict)
        and "loss_provenance" in evidence
        and "loss_provenance" in out
        and _same_json(evidence["loss_provenance"], out["loss_provenance"])
    ):
        out = {**out, "design_evidence": {k: v for k, v in evidence.items() if k != "loss_provenance"}}
    return out


def _simulate_design_sync(
    spec: SingleDesignRequest,
    *,
    dry_run: bool,
    verbose: bool,
    preview_html_name: str | None,
    dxf_output_name: str | None,
    sld_output_name: str | None,
    apply_cabling_feedback: bool,
    cabling_options: dict[str, Any] | None,
    ctx: Context | None,
) -> dict:
    from pvsyst_auto.workflows.progress import make_progress
    prog = make_progress(ctx)
    original = spec
    delivery = spec.delivery_zip
    if spec.iteration or delivery is not None:
        from pvsyst_auto.workflows.execution import delivery_preflight, finish_delivery, compact_execution
        store = variant_store()
        if delivery is not None and (stopped := delivery_preflight(store,delivery,dry_run)):
            return stopped
        raw = spec.model_dump(exclude_unset=True,exclude_none=True,exclude={'iteration','delivery_zip'})
        extras = dict(preview_html_name=preview_html_name,dxf_output_name=dxf_output_name,sld_output_name=sld_output_name,
                      apply_cabling_feedback=apply_cabling_feedback,cabling_options=cabling_options)
        def execute(candidate,plan):
            return pvsyst_simulate_design(SingleDesignRequest.model_validate(candidate),dry_run=plan,verbose=True,ctx=ctx,**extras)
        if spec.iteration:
            if any(extras.values()):
                raise ValueError('Generate optional CAD and preview outputs separately from budgeted iteration')
            from pvsyst_auto.workflows.iteration import iterate
            result,chosen = iterate(store,cli(),raw,spec.iteration.model_dump(exclude_none=True),run=execute,dry_run=dry_run)
            if delivery:
                result = finish_delivery(store,result,chosen,delivery,dry_run=dry_run,verbose=verbose)
            else:
                result = with_evidence(result if verbose else compact_execution(result))
            return result if verbose else _deduplicate_simulation_preview(result)
        if (spec.design_sources and spec.design_sources.inspect_only) or (spec.device_check and spec.device_check.mode!='require'):
            raise ValueError('Delivery requires an executable project design')
        spec = SingleDesignRequest.model_validate(raw)
        public_verbose, verbose = verbose, True
    spec_dict = spec.model_dump(exclude_none=True)
    input_report = None
    device_options = spec_dict.pop("device_check", None)
    if apply_cabling_feedback and (spec.routed_network or (spec.placement and spec.placement.dc_routing)):
        raise ValueError('Choose one source for cable losses')
    if spec.placement and 'scope' not in spec.model_fields_set:
        spec_dict.pop('scope', None)
    if spec.design_sources or spec.wiring or spec.network or spec.loss_model or spec.placement or spec.routed_network:
        from pvsyst_auto.workflows.execution import resolve_project_inputs, summarize_sources
        if spec.design_sources and "mode" not in spec.weather.model_fields_set:
            spec_dict.get("weather", {}).pop("mode", None)
        if spec.auto_sizing is not None:
            spec_dict["auto_sizing"] = spec.auto_sizing.model_dump(exclude_none=True, exclude_unset=True)
        if spec.network:
            for row, model in zip(spec_dict['network']['zones'], spec.network.zones):
                if 'orientation_id' not in model.model_fields_set:
                    row.pop('orientation_id', None)
        manifest = None
        if spec.design_sources:
            from pvsyst_auto.api.schemas_facts import expand_manifest
            try:
                spec_dict['design_sources'], manifest = expand_manifest(variant_store().workspace, spec_dict['design_sources'])
            except (OSError, ValueError) as exc:
                return {'status':'blocked', 'stage':'design_sources', 'dry_run':dry_run,
                        'issues':[{'field':'design_sources.manifest', 'message': 'Invalid or unreadable workspace manifest' if isinstance(exc, OSError) or hasattr(exc, 'errors') else str(exc)}]}
        spec_dict, input_report = resolve_project_inputs(variant_store(), spec_dict, manifest=manifest)
        if spec.design_sources and spec.design_sources.inspect_only:
            if not dry_run:
                raise ValueError('inspect_only requires dry_run=true')
            return {'status':'blocked' if input_report['issues'] else 'inspected', 'stage':'design_sources',
                    'dry_run':True, 'issues':input_report['issues'], 'warnings':input_report['warnings'], 'design_facts':input_report}
        if input_report["issues"]:
            return {"status": "blocked", "stage": "design_sources", "dry_run": dry_run,
                    "issues": input_report["issues"], "warnings": input_report["warnings"],
                    "design_facts": input_report if verbose else summarize_sources(input_report)}
        spec = SingleDesignRequest.model_validate(spec_dict)
    if device_options:
        if device_options['mode']=='require' and input_report and (len(input_report.get('networks',[]))>1 or
                any(c.get('equivalent') for c in input_report.get('networks',[]))):
            return {'status':'blocked','stage':'device_check','dry_run':dry_run,
                    'issues':[{'field':'device_check','message':'Qualify all distinct circuits and equivalents separately'}]}
        from pvsyst_auto.workflows.device_check import qualify, bind_check
        device_result = qualify(cli(), variant_store(), spec_dict, device_options, dry_run)
        if device_options['mode'] != 'require' or device_result['status'] == 'blocked':
            return device_result
        input_report = bind_check(variant_store(), spec_dict, input_report, device_result)
    if input_report is None and spec.subarrays is not None and spec.auto_sizing is not None:
        auto_unset = spec.auto_sizing.model_dump(exclude_unset=True, exclude_none=True)
        if auto_unset:
            spec_dict["auto_sizing"] = auto_unset
        else:
            spec_dict.pop("auto_sizing", None)
    elif input_report is None and spec.auto_sizing is not None:
        for key in ("min_ambient_c", "min_operating_c", "max_operating_c"):
            if key not in spec.auto_sizing.model_fields_set:
                spec_dict["auto_sizing"].pop(key, None)
    if apply_cabling_feedback and spec.sensitivity is not None:
        raise ValueError("Sensitivity requires a single baseline. Run cabling feedback separately")
    if apply_cabling_feedback and isinstance(spec_dict.get("losses"), dict) and any(spec_dict["losses"].get(key) is not None for key in ("dc_wiring_loss_pct", "dc_wiring")):
        raise ValueError(
            "Cannot combine losses.dc_wiring_loss_pct or losses.dc_wiring with apply_cabling_feedback=true; "
            "choose either explicit STC DC wiring loss or 3D cabling-loss closed-loop feedback."
        )
    ws = cli().workspace
    prog.report(0, 3, f"Preflight design {spec_dict.get('new_project', '')} ({spec_dict.get('scope', '')})")
    is_sharded_req = (
        spec_dict.get("zones") is not None
        or (
            spec_dict.get("variant_policy") == "independent"
            and len((spec_dict.get("ground_layout") or {}).get("sub_orientations") or ()) > 8
        )
    )
    if is_sharded_req and (dxf_output_name or sld_output_name or apply_cabling_feedback or preview_html_name):
        raise ValueError(
            "Single-variant CAD/SLD/cabling/preview_html outputs are not supported on multi-zone sharded designs; "
            "omit dxf_output_name, sld_output_name, apply_cabling_feedback, and preview_html_name."
        )
    if preview_html_name is not None:
        from pvsyst_auto.project.paths import workspace_file
        prev_target = workspace_file(ws, "Results", preview_html_name, ".html")
        if not dry_run and prev_target.exists():
            raise FileExistsError(f"Preview HTML already exists: {prev_target.name}; choose a new preview_html_name")
    if dxf_output_name is not None or sld_output_name is not None:
        from pvsyst_auto.workflows.execution import preflight_design_cad_targets
        preflight_design_cad_targets(workspace=ws, dxf_output_name=dxf_output_name, sld_output_name=sld_output_name, dry_run=dry_run)
    prog.report(1, 3, f"Running synthesis & simulation (dry_run={dry_run})")
    solved_preview_scene: dict[str, Any] = {}
    res = resolve_lazy_attr(globals(), "simulate_design", "pvsyst_auto.workflows.design")(
        cli(), variant_store(), spec=spec_dict, dry_run=dry_run, verbose=verbose, preview_scene_out=solved_preview_scene,
        **({"input_report": input_report} if input_report is not None else {}),
    )
    if device_options:
        res['device_check'] = device_result
    if input_report is not None:
        from pvsyst_auto.workflows.execution import summarize_sources
        res["design_facts"] = input_report if verbose else summarize_sources(input_report)
        if not verbose and res.get("design_evidence"):
            res["design_evidence"].pop("source_report", None)
    eff_spec = solved_preview_scene.pop("_effective_spec", None) or spec_dict
    if not dry_run and not is_sharded_req and spec.scope != 'stand_alone':
        from pvsyst_auto.workflows._run_receipt import record_success
        record_success(variant_store(), cli(), 'design', original, eff_spec, res, input_report)
    prog.report(3, 3, f"Design finished ({res.get('status', 'done')})")
    if res.get("status") not in ("blocked", "error", "failed") and not res.get("sharding_summary"):
        want_bom = bool(
            dxf_output_name or sld_output_name or apply_cabling_feedback
            or (preview_html_name is not None and isinstance(cabling_options, dict) and any(
                cabling_options.get(k) for k in ("mv_collection", "grading_piles", "n_mv_transformers", "mv_transformer_ac_kw")
            ))
        )
        if want_bom:
            from pvsyst_auto.workflows.execution import maybe_run_design_cad_and_cabling
            res.update(maybe_run_design_cad_and_cabling(
                cli=cli(), store=variant_store(), spec=eff_spec, result=res,
                dxf_output_name=dxf_output_name, sld_output_name=sld_output_name,
                apply_cabling_feedback=apply_cabling_feedback, cabling_options=cabling_options,
                resimulate=bool(apply_cabling_feedback), dry_run=dry_run,
            ))
        if preview_html_name is not None and not dry_run:
            from pvsyst_auto.workflows.preview_html import maybe_write_design_preview_html
            res.update(maybe_write_design_preview_html(
                preview_html_name=preview_html_name, workspace=ws, spec=eff_spec, prep_result=res, overwrite=False,
                solved_preview_scene=(solved_preview_scene or None),
            ))
    if delivery is not None:
        result = finish_delivery(store, res, raw, delivery, dry_run=dry_run, verbose=public_verbose)
        if 'run_receipt' in res:
            result['run_receipt'] = res['run_receipt']
        return result if public_verbose else _deduplicate_simulation_preview(result)
    return with_evidence(res if verbose else _deduplicate_simulation_preview(res))


@categorized_tool(meta={"ui": {"resourceUri": "ui://pvsyst/preview/latest"}})
def pvsyst_simulate_design(
    spec: SingleDesignRequest | None = None,
    dry_run: StrictBool = True,
    verbose: StrictBool = False,
    preview_html_name: StrictStr | None = None,
    dxf_output_name: StrictStr | None = None,
    sld_output_name: StrictStr | None = None,
    apply_cabling_feedback: StrictBool = False,
    cabling_options: dict[StrictStr, Any] | None = None,
    background: StrictBool = False,
    job_id: StrictStr | None = None,
    ctx: Context | None = None,
) -> dict:
    """Default for ONE new greenfield fixed/ground or stand_alone project; use pvsyst_run_house_task for 3D rooftops. Set spec.delivery_zip for handover. Preview spec.iteration for permitted trials or spec.decision for budgeted verification. Supports sizing, weather, 3D, preview_html_name, DXF/SLD and apply_cabling_feedback. For long runs set background=true, dry_run=false; poll with job_id only."""
    if job_id is not None:
        if (spec is not None or background or not dry_run or verbose or preview_html_name is not None
                or dxf_output_name is not None or sld_output_name is not None
                or apply_cabling_feedback or cabling_options is not None):
            raise ValueError("When job_id is provided, pass only job_id to poll an existing background design job")
        from pvsyst_auto.workflows._design_jobs import poll_design_job
        return poll_design_job(cli().workspace, job_id=job_id)
    if spec is None:
        raise ValueError("Provide spec to preview/simulate a design, or job_id to poll an existing background job")
    if spec.decision is not None:
        if background or apply_cabling_feedback or any(value is not None for value in (
                preview_html_name, dxf_output_name, sld_output_name, cabling_options)):
            raise ValueError('Decision studies require synchronous execution without optional outputs')
        from pvsyst_auto.api._decision_entry import dispatch
        outer = spec.model_dump(mode='json', exclude_unset=True, exclude={'decision'})
        return dispatch(variant_store(), cli(), route='design', outer=outer, raw=spec.decision, dry_run=dry_run)
    if background:
        if dry_run:
            raise ValueError("background=true requires dry_run=false")
        from pvsyst_auto.api.runtime import current_runtime
        from pvsyst_auto.workflows._design_jobs import submit_design_job
        current = cli()
        spec_dump = spec.model_dump(exclude_none=True)
        if spec.design_sources and spec.auto_sizing is not None:
            spec_dump["auto_sizing"] = spec.auto_sizing.model_dump(exclude_unset=True, exclude_none=True)
        extras = dict(
            preview_html_name=preview_html_name, dxf_output_name=dxf_output_name,
            sld_output_name=sld_output_name, apply_cabling_feedback=apply_cabling_feedback,
            cabling_options=cabling_options, verbose=verbose,
        )
        return submit_design_job(
            workspace=current.workspace,
            spec_dict=spec_dump,
            extras=extras,
            runtime=current_runtime.get(),
            runner=lambda: _simulate_design_sync(
                spec, dry_run=False, verbose=verbose, preview_html_name=preview_html_name,
                dxf_output_name=dxf_output_name, sld_output_name=sld_output_name,
                apply_cabling_feedback=apply_cabling_feedback, cabling_options=cabling_options, ctx=None,
            ),
        )
    return _simulate_design_sync(
        spec, dry_run=dry_run, verbose=verbose, preview_html_name=preview_html_name,
        dxf_output_name=dxf_output_name, sld_output_name=sld_output_name,
        apply_cabling_feedback=apply_cabling_feedback, cabling_options=cabling_options, ctx=ctx,
    )



_COMPAT_EXPORTS = {
    **{
        k: "engineering"
        for k in (
            "EngineeringChanges",
            "EngineeringRevisionRequest",
            "FeasibilityStudyRequest",
            "pvsyst_suggest_sizing",
            "pvsyst_project_handoff",
            "pvsyst_run_engineering_task",
            "pvsyst_evaluate_economics",
            "pvsyst_generate_report",
            "pvsyst_export_engineering_delivery",
            "pvsyst_run_feasibility_study",
            "pvsyst_compare_design_options",
        )
    },
    **{
        k: "weather"
        for k in (
            "pvsyst_prepare_weather",
            "pvsyst_resolve_location",
            "pvsyst_acquire_weather",
        )
    },
    **{
        k: "storage"
        for k in (
            "pvsyst_prepare_load_profile",
            "pvsyst_create_grid_storage_system",
            "pvsyst_optimize_bess_sizing",
        )
    },
    **{
        k: "results"
        for k in (
            "pvsyst_read_results",
            "pvsyst_diagnose_results",
        )
    },
    **{
        k: "schemas"
        for k in (
            "AgeingLossSpec",
            "BatteryPackDesign",
            "BessSizingParams",
            "BessVerifyConfig",
            "BifacialUpdates",
            "ConstantNativeLoad",
            "DailyNativeLoad",
            "EconomicsFinancialConfig",
            "EconomicsScenarioInput",
            "EconomicsSensitivityConfig",
            "EconomicsTariffConfig",
            "EconomicsTouPeriod",
            "FeasibilityBessSizingConfig",
            "FeasibilityInlineComponent",
            "FeasibilityReportConfig",
            "GridAvailabilityProfile",
            "GridStorageDesign",
            "GridStorageUpdates",
            "LossRequest",
            "NativeLoadRequest",
            "P50P90Spec",
            "ReportScenarioInput",
            "SourceDeclarationRequest",
            "SourceTextRequest",
            "TrackingControls",
            "TransformersConfig",
        )
    },
    "DesignOptionsRequest": "schemas_design",
    **{
        k: "schemas_repower"
        for k in (
            "ACCablingUpdates",
            "AutoResizeSpec",
            "ComponentSwapSpec",
            "DCCablingUpdates",
            "RepowerEconomicsSpec",
            "SubarrayComponentOverride",
            "SubarraySizingOverride",
        )
    },
}


__all__ = sorted(
    {
        "BatchSweepRequest",
        "HouseTaskRequest",
        "SingleDesignRequest",
        "StrictNum",
        "pvsyst_build_sfi",
        "pvsyst_optimize_variant",
        "pvsyst_run_batch_sweep",
        "pvsyst_run_house_task",
        "pvsyst_run_simulation",
        "pvsyst_simulate_design",
    }
    | set(_COMPAT_EXPORTS)
)


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_COMPAT_EXPORTS))
