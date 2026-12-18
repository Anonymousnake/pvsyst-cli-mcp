"""Durable background jobs and compatibility pointers for parametric batch sweeps."""
from __future__ import annotations

from collections.abc import Callable
from contextvars import ContextVar
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys
from threading import Event
from typing import Any

from pvsyst_auto.contracts.jobs import (
    ACTIVE_JOB_STATUSES,
    JOB_STATUS_COMPLETED,
    JOB_STATUS_FAILED,
    JOB_STATUS_NEEDS_ATTENTION,
)
from pvsyst_auto.project.paths import publish_new, safe_filename
from pvsyst_auto.workflows._sim_job_store import JobStore, workspace_root
from pvsyst_auto.workflows._sim_jobs import _relative, _safe, poll_sim_job, submit_sim_job

TOOL_NAME = "pvsyst_run_batch_sweep"
SWEEP_STEM_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_POINTER_SUFFIX = "_job.json"
_FIELDS = ("sweep_name", "project", "variant", "scenario_count", "artifacts", "warnings")


def _pointer_path(root: Path, sweep_name: str) -> Path:
    if not isinstance(sweep_name, str) or not SWEEP_STEM_RE.fullmatch(sweep_name):
        raise ValueError("Invalid sweep_name")
    return root / _relative(root, Path("UserBatch") / (sweep_name + _POINTER_SUFFIX))


def batch_job_targets(
    workspace: Path,
    *,
    sweep_name: str,
    params_path: Path,
    summary_path: Path,
    rvt_path: Path,
    job_meta_path: Path,
    hourly_csv_names: list[str] | tuple[str, ...] = (),
) -> list[str]:
    """Reserve every concrete file the background sweep may write."""
    root = workspace_root(workspace)
    pointer = _pointer_path(root, sweep_name)
    if root / _relative(root, job_meta_path) != pointer:
        raise ValueError("Batch job pointer must match sweep_name")
    batch_files = [_relative(root, path) for path in (params_path, summary_path, rvt_path, pointer)]
    if any(path.parent != Path("UserBatch") for path in batch_files):
        raise ValueError("Expected batch files in workspace/UserBatch")
    hourly_files = [
        _relative(root, Path("UserHourly") / safe_filename(name, ".csv"))
        for name in hourly_csv_names
    ]
    return [path.as_posix() for path in (*batch_files, *hourly_files)]


def _bound_runtime() -> Any:
    # Workflow callers can also run without the API layer or a server runtime.
    module = sys.modules.get("pvsyst_auto.api.runtime")
    slot = getattr(module, "current_runtime", None)
    return slot.get(None) if isinstance(slot, ContextVar) else None


def _metadata(record: dict) -> dict:
    fields = {key: record[key] for key in _FIELDS if key in record}
    if not isinstance(fields.get("artifacts"), dict):
        fields["artifacts"] = {}
    if not isinstance(fields.get("warnings"), list):
        fields["warnings"] = []
    return fields


def _publish_pointer(path: Path, job_id: str, metadata: dict) -> None:
    def matches() -> bool:
        current = _read_pointer(path)
        return bool(current and current.get("schema") == 3 and current.get("job_id") == job_id)

    # Either of two racing deduplicated submissions may publish first. Do not
    # overwrite the legacy pointer of a different job or a previous schema.
    if matches():
        return
    record = {"schema": 3, "job_id": job_id, **_safe(_metadata(metadata))}
    payload = (json.dumps(record, ensure_ascii=True, allow_nan=False, indent=2) + "\n").encode("ascii")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        publish_new(path, payload)
    except FileExistsError:
        if not matches():
            raise FileExistsError(f"Batch job pointer already exists: {path.name}; choose a fresh sweep_name") from None


def submit_batch_job(
    *,
    workspace: Path,
    request_payload: dict,
    output_targets: list[str],
    metadata: dict,
    runner: Callable[[], dict],
) -> dict:
    """Reserve outputs before publishing the legacy-name pointer or running PVsyst."""
    root = workspace_root(workspace)
    _pointer_path(root, metadata["sweep_name"])
    ready = Event()
    published = False

    def run_after_pointer() -> dict:
        ready.wait()
        if not published:
            raise RuntimeError("Unable to publish batch job pointer; simulation not started")
        return runner()

    try:
        job = submit_sim_job(
            workspace=root, tool_name=TOOL_NAME, request_payload=request_payload,
            output_targets=output_targets, runtime=_bound_runtime(), runner=run_after_pointer,
        )
        pointer = _pointer_path(root, metadata["sweep_name"])
        _publish_pointer(pointer, job["job_id"], metadata)
        published = True
    finally:
        ready.set()

    return {
        **job, **_metadata(metadata), "status": "running", "stage": "simulation",
        "dry_run": False,
        "message": (
            f"Batch sweep '{metadata['sweep_name']}' is running in the background "
            f"({metadata['scenario_count']} scenarios); {job['poll_hint']}."
        ),
    }


def _read_pointer(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None
    except (UnicodeError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _metadata_for_uuid(workspace: Path, job_id: str) -> dict:
    # Reservations identify the exact pointer without scanning UserBatch.
    store = JobStore(workspace)
    with store.locked():
        record = store.read(job_id, tool_name=TOOL_NAME)
    targets = record.get("output_targets")
    if not isinstance(targets, list):
        return {}
    for target in targets:
        if not isinstance(target, str):
            continue
        path = Path(target)
        if path.parent.as_posix().lower() != "userbatch" or not path.name.lower().endswith(_POINTER_SUFFIX):
            continue
        try:
            pointer = _read_pointer(_pointer_path(store.workspace, path.name[:-len(_POINTER_SUFFIX)]))
        except (OSError, ValueError, RuntimeError):
            continue  # UUID polling remains authoritative even without a usable alias.
        if pointer and pointer.get("schema") == 3 and pointer.get("job_id") == job_id:
            return _metadata(pointer)
    return {}


def _format_poll(job: dict, metadata: dict) -> dict:
    lifecycle = {key: value for key, value in job.items() if key != "result"}
    state = job["job_status"]
    business = job.get("result")
    if state == JOB_STATUS_COMPLETED and isinstance(business, dict):
        return {**business, **lifecycle}
    out = {**metadata, **lifecycle, "stage": "simulation"}
    if state in ACTIVE_JOB_STATUSES:
        started = job.get("started_at") or job.get("created_at")
        try:
            elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(started)).total_seconds()
        except (TypeError, ValueError):
            elapsed = 0.0
        return {**out, "status": "running", "elapsed_seconds": round(max(0.0, elapsed), 1)}
    status = JOB_STATUS_NEEDS_ATTENTION if state == JOB_STATUS_NEEDS_ATTENTION else JOB_STATUS_FAILED
    error = job.get("error") or "Background batch sweep did not produce a completion result."
    return {
        **out, "status": status, "error": error, "issues": [error],
        "native_consumption_verified": False, "results_complete": False,
        "recommendation_scope": "none", "best_scenario": None,
    }


def poll_batch_job(workspace: Path, job_id: str) -> dict:
    """Read a durable job by UUID, or an existing schema-3 or schema-2 sweep alias."""
    if not isinstance(job_id, str) or not SWEEP_STEM_RE.fullmatch(job_id):
        raise ValueError("job_id must be a valid job ID or sweep_name identifier")
    root = workspace_root(workspace)
    try:
        job = poll_sim_job(root, tool_name=TOOL_NAME, job_id=job_id)
    except ValueError as exc:
        # Don't hide corrupt, unsafe or wrong-tool shared records as legacy aliases.
        if not str(exc).startswith(("Unknown job_id", "Invalid job_id")):
            raise
    else:
        metadata = {} if isinstance(job.get("result"), dict) else _metadata_for_uuid(root, job_id)
        return _format_poll(job, metadata)
    if (meta := _read_pointer(_pointer_path(root, job_id))) is None:
        return {
            "status": "not_found", "job_id": job_id,
            "issues": [f"No background batch sweep job found for job_id={job_id!r}"],
        }
    if meta.get("schema") == 3:
        canonical = meta.get("job_id")
        try:
            job = poll_sim_job(root, tool_name=TOOL_NAME, job_id=canonical)
        except ValueError as exc:
            if not str(exc).startswith(("Unknown job_id", "Invalid job_id")):
                raise
            job = {
                "job_id": canonical if isinstance(canonical, str) else job_id,
                "job_status": JOB_STATUS_NEEDS_ATTENTION,
                "error": "The batch job pointer has no worker record. Inspect outputs before retrying.",
            }
        return _format_poll(job, _metadata(meta))
    if meta.get("schema") == 2 and isinstance(meta.get("result"), dict):
        return meta["result"]
    return {
        **_metadata(meta), "status": "unknown", "stage": "simulation", "job_id": job_id,
        "sweep_name": meta.get("sweep_name", job_id),
        "project": meta.get("project"), "variant": meta.get("variant"),
        "scenario_count": meta.get("scenario_count"),
        "issues": ["No worker completion record. A summary alone cannot confirm successful execution."],
    }
