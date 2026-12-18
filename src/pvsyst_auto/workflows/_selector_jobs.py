"""Durable background design comparisons, sharing the standard job registry."""
from __future__ import annotations

from collections.abc import Callable
import json
from pathlib import Path
import re
from threading import Event
from typing import Any

from pvsyst_auto.contracts.jobs import BackgroundJobUnsupportedError, JobTargetSet
from pvsyst_auto.project.paths import atomic_replace, safe_filename
from pvsyst_auto.weather.shared import REMOTE_WEATHER_MODES
from pvsyst_auto.workflows._design_outputs import _output_names
from pvsyst_auto.workflows._job_targets import _family_prefixes, _targets
from pvsyst_auto.workflows._sim_job_store import JobStore, _direct, workspace_root
from pvsyst_auto.workflows._sim_jobs import _redact, poll_sim_job, submit_sim_job

_TOOL = "pvsyst_compare_design_options"


def selector_job_targets(workspace: Path, spec_dict: dict, *, store=None) -> JobTargetSet:
    """Reserve candidate families without running the planner or touching native inputs."""
    root = workspace_root(workspace)
    prefix = spec_dict.get("project_prefix")
    if not isinstance(prefix, str) or not prefix.strip():
        raise BackgroundJobUnsupportedError("Background comparison requires a nonblank project_prefix")
    safe_filename(prefix, "")
    if not spec_dict.get("architectures"):
        raise BackgroundJobUnsupportedError("Background comparison requires nonempty architectures")
    site = spec_dict.get("site") or {}
    weather = spec_dict.get("weather") or {}
    if site.get("auto_dem") or (site.get("terrain") or {}).get("auto_dem"):
        raise BackgroundJobUnsupportedError("Cannot reserve derived auto_dem cache paths")
    if weather.get("fetch_horizon"):
        raise BackgroundJobUnsupportedError("Cannot reserve derived horizon cache paths")
    paths = []
    mode = weather.get("mode", "existing")
    if mode in ("csv", *REMOTE_WEATHER_MODES):
        sit = weather.get("sit_name") or f"{prefix}_shared.SIT"
        met = weather.get("met_name") or f"{prefix}_shared.MET"
        provider = "openmeteo" if mode == "open_meteo" else mode
        csv = weather.get("csv_name") or (f"{prefix}_{provider}.csv" if mode != "csv" else None)
        if not csv:
            raise BackgroundJobUnsupportedError("CSV weather requires csv_name")
        paths.append(Path("Meteo") / safe_filename(csv, ".csv"))
        # The selector uses the same weather preparation and acquisition routines as designs.
        names = _output_names(prefix, spec_dict.get("year"), mode, sit, met, csv, prepare_only=True)
        for key, (folder, name, suffix) in names.items():
            if key != "project_manifest":
                paths.append(Path(folder) / safe_filename(name, suffix))
    elif mode not in ("existing", "synthetic_from_site"):
        raise BackgroundJobUnsupportedError("Unknown shared weather mode")

    rep = spec_dict.get("report")
    if rep is not None:
        html = rep.get("output_name") or f"{prefix}_design_comparison.html"
        for name, suffix in ((html, ".html"), (rep.get("excel_output_name"), ".xlsx"),
                             (rep.get("interactive_3d_name"), ".html")):
            if name is not None:
                paths.append(Path("Results") / safe_filename(name, suffix))
    families = [Path(folder) / (prefix + "_") for folder in ("Projects", "Results", "Models", "UserData")]
    return JobTargetSet(tuple(_targets(root, paths)), tuple(_family_prefixes(root, families)))


def _counts(total=0, completed=0, resumed=0, failed=0, message=""):
    """Completed includes resumed successes; failures are separate."""
    return {"total_candidates": total, "completed_candidates": completed, "resumed_candidates": resumed,
            "failed_candidates": failed, "remaining_candidates": max(0, total - completed - failed),
            "current_message": _redact(str(message))[:1000]}


def _sidecar(store, job_id):
    # Validate the same ancestry, reparse points and file type as job.json.
    return _direct(store._path(job_id).parent, "progress.json", file=True)


class _Progress:
    def __init__(self, store, job_id):
        self.store = store
        self.job_id = job_id
        self.state = _counts(message="Planning candidates")

    def save(self):
        with self.store.locked():
            atomic_replace(_sidecar(self.store, self.job_id), json.dumps(self.state).encode("ascii"))

    def report(self, current, total, message):
        # Selector emits [i/N] before each simulation and one extra tick for ranking.
        step = re.match(r"^\[(\d+)/(\d+)\]", message)
        final = re.fullmatch(r"Completed comparison \((\d+) simulated, (\d+) resumed\)", message)
        if step:
            count = int(step[2])
            self.state = _counts(count, min(count, max(0, int(current))), message=message)
        elif final:
            count = max(0, int(total) - 1)
            completed = min(count, int(final[1]))
            self.state = _counts(count, completed, min(completed, int(final[2])), count - completed, message)
        else:
            count = max(0, int(total or current))
            self.state = _counts(count, min(count, max(0, int(current))), message=message)
        self.save()


def _terminal_progress(result, previous):
    rows = result.get("comparison_table") or []
    candidates = result.get("candidates") or []
    failed = sum(row.get("code") == "SIMULATION_FAILED" for row in (result.get("rejected_candidates") or []))
    completed = len(rows)
    count = max(len(candidates), previous["total_candidates"], completed + failed)
    if result.get("status") == "failed" and "All surviving candidates failed simulation" in (result.get("issues") or []):
        failed = count
    message = previous["current_message"]
    if not message.startswith("Completed comparison"):
        message = "Comparison: " + str(result.get("status", "finished"))
    return _counts(count, completed, min(completed, result.get("resumed_candidates", 0)), failed, message)


def submit_selector_job(*, workspace: Path, store: Any, spec_dict: dict, force_rerun: bool,
                        runtime: Any, runner: Callable[..., dict]) -> dict:
    plan = selector_job_targets(workspace, spec_dict, store=store)
    payload = {"spec": spec_dict, "force_rerun": force_rerun}
    # Registration starts the thread before returning its generated id. Only the
    # new worker waits; deduplicated submissions never start a second worker.
    registered = Event()
    job_id = None

    def run():
        registered.wait()
        if job_id is None:
            raise RuntimeError("Selector registration did not return a job id")
        progress = _Progress(JobStore(workspace), job_id)
        progress.save()
        result = runner(progress)
        if isinstance(result, dict):
            progress.state = _terminal_progress(result, progress.state)
            progress.save()
        return result

    try:
        reply = submit_sim_job(workspace=workspace, tool_name=_TOOL, request_payload=payload,
                               output_targets=list(plan.targets), family_prefixes=plan.family_prefixes,
                               runtime=runtime, runner=run)
        job_id = reply["job_id"]
    finally:
        registered.set()
    return reply


def poll_selector_job(workspace: Path, *, job_id: str) -> dict:
    reply = poll_sim_job(workspace, tool_name=_TOOL, job_id=job_id)
    registry = JobStore(workspace)
    with registry.locked():
        try:
            progress = json.loads(_sidecar(registry, job_id).read_text(encoding="ascii"))
        except (FileNotFoundError, UnicodeError, json.JSONDecodeError):
            # A missing or interrupted legacy sidecar must not hide job.json's result.
            progress = _counts(message=reply["job_status"])
            if isinstance(reply.get("result"), dict):
                progress = _terminal_progress(reply["result"], progress)
    return {**reply, "progress": progress}
