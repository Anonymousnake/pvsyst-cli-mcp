"""Adapt one decision study to the ordinary synchronous design and revision runners."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path

from pvsyst_auto.api.schemas_decision import parse_request
from pvsyst_auto.contracts.decision import Patch, Receipt, Request, Response, Route, Study
from pvsyst_auto.project.paths import is_reparse_point, safe_filename
from pvsyst_auto.results import fingerprint


def _check_scope(route: Route, outer: dict, request: Request) -> None:
    forbidden = (
        "decision", "iteration", "delivery_zip", "zones", "sensitivity", "standalone", "edit",
        "economics", "owner_settlement", "baseline_csv_name", "availability", "placement", "p50_p90",
    )
    if any(outer.get(key) is not None for key in forbidden):
        raise ValueError("Use decision alone, without other studies, delivery or historical CSVs")
    targets = {"generation_target", "target_generation_kwh", "annual_yield_kwh", "target_kwh", "target_pr"}
    if targets.intersection(outer) or targets.intersection(outer.get("declarations") or {}):
        raise ValueError("A generation target cannot be used to select a decision trial")
    patches = [trial["changes"] for trial in request["authorized_variables"]]
    if route == "revision":
        if outer.get("compare_with_baseline") or outer.get("load_manifest_name"):
            raise ValueError("Decision revisions use only a bound baseline receipt")
        changes = outer["changes"]
        if any("pitch_m" in patch for patch in patches) or (patches and changes != patches[0]):
            raise ValueError("Use the first authorized revision patch as changes; pitch is design-only")
        if len(changes) > 1 or set(changes) - {"tilt", "subarray_sizing", "dc_cabling", "components"}:
            raise ValueError("Unsupported decision revision changes")
        return
    if route != "design" or request.get("baseline_receipt"):
        raise ValueError("Only revisions can reuse a baseline receipt")
    scope = outer.get("scope", "fixed_unshaded_grid")
    layout = outer.get("ground_layout") or {}
    weather = outer.get("weather") or {}
    if (weather.get("mode", "existing") != "existing" or weather.get("monthly_ghi_target") is not None
            or not (weather.get("sit_name") and weather.get("met_name"))):
        raise ValueError("Bind one prepared SIT/MET pair for the decision")
    if (outer.get("sizing_mode", "strict") != "strict" or outer.get("electrical_design") is not None
            or outer.get("shade_aware_mppt") or (outer.get("auto_sizing") is not None and not outer.get("subarrays"))):
        raise ValueError("Freeze sizing before comparing tilt or pitch")
    if (scope not in ("fixed_unshaded_grid", "ground_sheds") or outer.get("variant_policy", "single") != "single"
            or outer.get("purpose") == "as_built" or (outer.get("wiring") or {}).get("purpose") == "as_built"
            or outer.get("fixed_planes")
            or any(layout.get(key) for key in ("sub_orientations", "pvc_name", "dxf_name", "gis_name"))
            or (layout.get("terrain") or {}).get("auto_dem")):
        raise ValueError("Use a single new fixed grid design or regular ground sheds")
    device = outer.get("device_check")
    if device and (device["mode"] != "require" or device.get("cache", True) or device.get("allow_proxy")):
        raise ValueError("Only uncached qualification of the required device pair is supported")
    if ((outer.get("loss_model") or {}).get("alternatives") or (outer.get("design_sources") or {}).get("inspect_only")
            or ((outer.get("losses") or {}).get("unavailability") or {}).get("mode") == "random"):
        raise ValueError("Complete source intake and freeze losses before a decision")
    for patch in patches:
        if "tilt" not in patch and not ("pitch_m" in patch and scope == "ground_sheds" and layout):
            raise ValueError("Design trials change only tilt or regular ground shed pitch")


def _design(trial, variant, changes, dry_run):
    from pvsyst_auto.api.schemas import SingleDesignRequest
    from pvsyst_auto.api.simulation import _simulate_design_sync

    if variant != (trial.get("variant") or "VC0"):
        raise ValueError("A decision cannot change the design variant")
    if changes:
        trial.pop("expected_design_digest", None)
        if "pitch_m" in changes:
            trial["ground_layout"]["pitch_m"] = changes["pitch_m"]
        else:
            trial["tilt"] = changes["tilt"]
    return _simulate_design_sync(
        SingleDesignRequest.model_validate(trial), dry_run=dry_run, verbose=True,
        preview_html_name=None, dxf_output_name=None, sld_output_name=None,
        apply_cabling_feedback=False, cabling_options=None, ctx=None,
    )


def _csv_path(workspace: Path, receipt: Receipt) -> Path:
    if not (receipt["native_consumption_verified"] and receipt["association_verified"]):
        raise ValueError("Unverified decision receipt")
    files = [item for item in receipt["files"] if item["role"] == "csv"]
    if len(files) != 1:
        raise ValueError("Expected exactly one native CSV per receipt")
    reference = files[0]
    folder, _, name = reference["relative"].partition("/")
    if folder != "Results" or is_reparse_point(workspace / folder):
        raise ValueError("Decision CSV must be inside Results")
    path = workspace / folder / safe_filename(name, ".csv")
    if is_reparse_point(path) or not path.is_file():
        raise ValueError("Expected an unlinked result file")
    info = path.stat()
    if info.st_nlink != 1 or info.st_size != reference["bytes"] or fingerprint(path) != reference["sha256"]:
        raise ValueError("Changed decision CSV")
    return path


def _csv_paths(workspace: Path, study: Study) -> dict[str, Path]:
    paths = {}
    for row in study["candidates"]:
        if row["state"] not in ("verified_eligible", "verified_ineligible") or row["native"] is None:
            continue
        try:
            paths[row["candidate_id"]] = _csv_path(workspace, row["native"]["receipt"])
        except (OSError, ValueError):
            if "evidence_changed" not in study["blockers"]:
                study["blockers"].append("evidence_changed")
    return paths


def _matches_seal(path: Path, ledger: dict, request: Request) -> bool:
    identity = {"cost_evidence": None, "baseline_receipt": None, **request}
    if identity.pop("expected_plan_sha256", None) != ledger["study"]["plan_sha256"]:
        return False
    if json.dumps(identity, sort_keys=True) != json.dumps(ledger["study"]["plan"]["request"], sort_keys=True):
        return False
    data = json.dumps(ledger, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    try:
        if is_reparse_point(path.parent) or is_reparse_point(path) or not path.is_file():
            return False
        info = path.stat()
        return info.st_nlink == 1 and info.st_size == len(data) and path.read_bytes() == data
    except OSError:
        return False


def dispatch(store, cli, *, route: Route, outer: dict, raw: dict, dry_run: bool) -> Response:
    request = parse_request(raw)
    _check_scope(route, outer, request)

    from pvsyst_auto.engineering._decision_economics import check_terms
    from pvsyst_auto.engineering.decision import adjudicate
    from pvsyst_auto.workflows._decision_delivery import save_ledger
    from pvsyst_auto.workflows._decision_run import run_study
    from pvsyst_auto.workflows._run_receipt import load_receipt, save_receipt

    def execute(project: str, variant: str, changes: Patch | None, dry_run: bool, /) -> tuple[dict, Receipt | None]:
        trial = deepcopy(outer)
        trial["new_project"] = project
        receipt = None
        if route == "design":
            result = _design(trial, variant, changes, dry_run)
            if not dry_run and (name := result.get("run_receipt")):
                receipt = load_receipt(store, manifest_name=name)
        else:
            from pvsyst_auto.api.engineering import EngineeringRevisionRequest
            from pvsyst_auto.workflows.revision import run_engineering_task

            if changes is None:
                raise ValueError("A revision baseline must be reused, never rerun")
            trial.update(new_variant=variant, changes=changes)
            effective = EngineeringRevisionRequest.model_validate(trial).model_dump(exclude_none=True)
            result = run_engineering_task(cli, store, **effective, dry_run=dry_run)
            if (not dry_run and result.get("native_consumption_verified") is True
                    and result.get("status") in ("completed", "needs_review")):
                receipt = save_receipt(
                    store, operation="revision", original=trial, effective=effective,
                    result=result, source_binding=None,
                )
        return result, receipt

    with store.lock:
        target = store.workspace / "Results" / f"{request['study_id']}.decision.json"
        existing = not dry_run and (is_reparse_point(target.parent) or is_reparse_point(target) or target.exists())
        preflight = check_terms(request=request)
        baseline = None
        if name := request.get("baseline_receipt"):
            try:
                baseline = load_receipt(store, manifest_name=name)
            except ValueError:
                baseline = None
        study = run_study(
            store, cli, route=route, outer=outer, request=request, baseline=baseline,
            execute=execute, preflight=preflight, dry_run=dry_run,
        )
        paths = _csv_paths(store.workspace, study)
        ledger = adjudicate(study=study, csv_paths=paths)
        manifest = None
        conflicts = {"plan_mismatch", "unreconciled_launch", "evidence_changed", "history_unbound"}
        if not dry_run and not conflicts.intersection(study["blockers"]):
            if not existing and not target.exists():
                manifest = save_ledger(store, ledger=ledger)
            elif existing and _matches_seal(target, ledger, request):
                manifest = target.name
            else:
                study["blockers"].append("evidence_changed")
                ledger = adjudicate(study=study, csv_paths=paths)
        return {"decision": ledger, "decision_manifest": manifest}
