"""Background execution shared by the simulation and house MCP operations."""
from __future__ import annotations

from collections.abc import Callable
from contextvars import Context, ContextVar, copy_context
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
from threading import Thread
from typing import Any
from uuid import uuid4

from pvsyst_auto.workflows._job_targets import (
    _family_prefixes, _overlap, _relative, _targets, house_job_targets, simulation_job_targets,
)
from pvsyst_auto.workflows._sim_job_store import JobStore, validate_id, workspace_root


_SECRET = re.compile(
    r"(?i)(?:license[ ._-]*key|host[ ._-]*id|customer[ ._-]*id|activation[ ._-]*key"
    r"|api[ ._-]*key|password|passwd|secret|authorization|bearer\s|(?:^|[^a-z])token\b)"
)


def _key(root: Path, tool_name: str, payload: dict) -> str:
    data = json.dumps([os.path.normcase(str(root)), tool_name, payload], sort_keys=True,
                      separators=(",", ":"), ensure_ascii=True, allow_nan=False, default=os.fspath)
    return hashlib.sha256(data.encode("ascii")).hexdigest()


def _redact(text: str) -> str:
    if not _SECRET.search(text):
        return text
    return "\n".join("[redacted]" if _SECRET.search(line) else line for line in text.splitlines())


def _safe(value: Any, ancestors: frozenset[int] = frozenset()) -> Any:
    """Keep JSON data, never persist opaque object reprs, credentials or NaN."""
    if id(value) in ancestors:
        return "[circular reference]"
    if len(ancestors) >= 64:
        return "[depth limit]"
    if isinstance(value, (str, Path)):
        return _redact(str(value))
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    nested = ancestors | {id(value)}
    if isinstance(value, dict):
        return {str(key): "[redacted]" if _SECRET.search(str(key)) else _safe(item, nested)
                for key, item in value.items() if isinstance(key, (str, int, float)) or key is None}
    if isinstance(value, (list, tuple)):
        return [_safe(item, nested) for item in value]
    return "[not serializable]"


def _public(record: dict) -> dict:
    fields = ("job_id", "tool_name", "job_status", "created_at", "started_at",
              "finished_at", "business_status", "result", "error")
    reply = {key: record[key] for key in fields if key in record}
    reply["background"] = True
    if record.get("job_status") in ("queued", "running"):
        reply["poll_hint"] = f"Poll with {record['tool_name']}(job_id='{record['job_id']}')"
    return reply


def _runtime_binding(runtime: Any) -> ContextVar | None:
    """Keep only the owning server binding, not transport handles or launch queues."""
    if runtime is None:
        return None
    for var, value in copy_context().items():
        if var.name == "pvsyst_server_runtime" and value is runtime:
            return var
    # Explicit Python submissions need not be inside a server call. Look up the
    # slot exported alongside the supplied Runtime type, without importing api.
    module = sys.modules.get(type(runtime).__module__)
    slot = getattr(module, "current_runtime", None)
    return slot if isinstance(slot, ContextVar) else None


def _run(store: JobStore, job_id: str, runtime_var: ContextVar | None, runtime: Any,
         runner: Callable[[], dict]) -> None:
    try:
        if not store.start(job_id):
            return
        try:
            token = runtime_var.set(runtime) if runtime_var is not None else None
            try:
                result = runner()
            finally:
                if token is not None:
                    runtime_var.reset(token)
            if not isinstance(result, dict):
                raise TypeError("Background runner must return a dictionary")
            result = _safe(result)
            outcome = {"job_status": "completed", "result": result}
            if "status" in result:
                outcome["business_status"] = result["status"]
        except BaseException as exc:
            try:
                message = _redact(str(exc))[:4000]
            except Exception:
                message = "Background runner failed"
            outcome = {"job_status": "failed", "error": f"{type(exc).__name__}: {message}"}
        store.finish(job_id, outcome)
    finally:
        store.detach(job_id)


def submit_sim_job(*, workspace: Path, tool_name: str, request_payload: dict,
                   output_targets: list[str], runtime: Any, runner: Callable[[], dict],
                   family_prefixes: tuple[str, ...] | list[str] = ()) -> dict:
    store = JobStore(workspace)
    key = _key(store.workspace, tool_name, request_payload)
    targets = _targets(store.workspace, output_targets)
    prefixes = _family_prefixes(store.workspace, family_prefixes)
    runtime_var = _runtime_binding(runtime)
    with store.locked(create=True):
        active = store.active()
        for record in active:
            # Older records may still reserve targets without a usable dedup key.
            if record["tool_name"] == tool_name and record.get("dedup_key") == key:
                return {**_public(record), "deduplicated": True}
        for record in active:
            if conflict := _overlap(record, tool_name, targets, prefixes):
                raise ValueError(f"Output target {conflict} conflicts with active job {record['job_id']}")
        job_id = uuid4().hex
        worker = Thread(target=Context().run, name=f"sim-job-{job_id[:10]}", daemon=True,
                        args=(_run, store, job_id, runtime_var, runtime, runner))
        record = store.register(job_id=job_id, tool_name=tool_name, key=key,
                                targets=targets, worker=worker, family_prefixes=prefixes)
        return {**_public(record), "deduplicated": False}


def poll_sim_job(workspace: Path, *, tool_name: str, job_id: str) -> dict:
    validate_id(job_id)
    store = JobStore(workspace)
    with store.locked():
        return _public(store.read(job_id, tool_name=tool_name))
