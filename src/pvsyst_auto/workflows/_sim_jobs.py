"""Background execution shared by the simulation and house MCP operations."""
from __future__ import annotations

from collections.abc import Callable
from contextvars import Context, ContextVar, copy_context
import csv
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

from pvsyst_auto.native.cli import batch_summary_name
from pvsyst_auto.native.csv_reader import _csv_encoding
from pvsyst_auto.project.paths import (
    is_reparse_point, project_name, project_path, safe_filename, workspace_file,
)
from pvsyst_auto.workflows._handover_files import delivery_filename
from pvsyst_auto.workflows._sim_job_store import JobStore, validate_id, workspace_root


_HOUSE = "pvsyst_run_house_task"
_RUN = re.compile(r"(.+_house_run)[0-9]{2,}(\.(?:csv|pdf))\Z")
_SECRET = re.compile(
    r"(?i)(?:license[ ._-]*key|host[ ._-]*id|customer[ ._-]*id|activation[ ._-]*key"
    r"|api[ ._-]*key|password|passwd|secret|authorization|bearer\s|(?:^|[^a-z])token\b)"
)


def _relative(root: Path, value: str | Path) -> Path:
    """Require ordinary in-workspace names even for caller-supplied absolute paths."""
    path = Path(value)
    if path.anchor:
        if not path.is_absolute() or not path.is_relative_to(root):
            raise ValueError("Output target must be inside the workspace")
        path = path.relative_to(root)
    if not path.parts or path.parts[0].lower() == ".pvsyst_mcp_jobs":
        raise ValueError("Invalid output target")
    current = root
    for part in path.parts:
        safe_filename(part, "")
        if part.split(".", 1)[0].rstrip().lower() in {"conin$", "conout$"}:
            raise ValueError("Invalid output target name")
        current /= part
        if is_reparse_point(current):
            raise ValueError("Output target cannot use a symlink or reparse point")
    resolved = current.resolve()
    if not resolved.is_relative_to(root) or resolved == root:
        raise ValueError("Output target escapes the workspace")
    return resolved.relative_to(root)


def _targets(root: Path, paths) -> list[str]:
    names = {_relative(root, path).as_posix() for path in paths}
    return sorted({name.lower() for name in names} if os.name == "nt" else names)


def house_job_targets(workspace: Path, spec: dict) -> list[str]:
    root = workspace_root(workspace)
    project = project_name(spec.get("new_project"))
    prefix = Path(project).stem + "_house"
    paths = [
        project_path(root, project), project_path(root, project, "VC0"),
        project_path(root, project, "VC1"),
        root / "UserData" / (prefix + ".pvc2"),
        root / "Models" / (prefix + ".SFI"),
        root / "Results" / (prefix + "_task.json"),
        root / "Results" / (prefix + "_run01.csv"),
    ]
    if spec.get("report_pdf") is not False:
        paths.append(root / "Results" / (prefix + "_run01.pdf"))
    if spec.get("delivery_zip") is not None:
        paths.append(root / "Results" / delivery_filename(spec["delivery_zip"], ".zip"))
    return _targets(root, paths)


def _option_path(root: Path, value: str | Path, folder: str, suffix: str) -> Path:
    path = Path(value)
    if not path.anchor and len(path.parts) == 1:
        path = Path(folder) / path
    relative = _relative(root, path)
    if relative.parent != Path(folder):
        raise ValueError(f"Expected a file in workspace/{folder}")
    return workspace_file(root, folder, relative.name, suffix)


def simulation_job_targets(workspace: Path, options: dict) -> list[str]:
    root = workspace_root(workspace)
    paths = []
    for option, suffix in (("out_csv", ".csv"), ("report_pdf", ".pdf")):
        if options.get(option):
            paths.append(_option_path(root, options[option], "Results", suffix))
    if options.get("batch_params"):
        params = _option_path(root, options["batch_params"], "UserBatch", ".csv")
        paths.append(root / "UserBatch" / batch_summary_name(params.name))
        # Mirror the native preflight's SIM_* rows. Distinct parameter files may
        # write the same hourly output even when their summary names differ.
        if params.is_file():
            with params.open("r", encoding=_csv_encoding(params), errors="replace", newline="") as stream:
                for row in csv.reader(stream, delimiter=";"):
                    if len(row) > 1 and re.fullmatch(r"SIM_[A-Za-z0-9_-]+", row[0].strip()) and row[1].strip():
                        paths.append(root / "UserHourly" / safe_filename(row[1].strip(), ".csv"))
    return _targets(root, paths)


def _overlap(active: dict, tool_name: str, targets: list[str]) -> str | None:
    previous = set(active["output_targets"])
    shared = previous.intersection(targets)
    if shared:
        return min(shared)
    # A house retry selects runNN inside its checkpoint lock. Reserve the whole
    # family for the house job without reading or mutating a business manifest.
    if _HOUSE in (active["tool_name"], tool_name):
        house, other = (previous, targets) if active["tool_name"] == _HOUSE else (set(targets), previous)
        for target in other:
            match = _RUN.fullmatch(target)
            if match and match[1] + "01" + match[2] in house:
                return target
    return None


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
                   output_targets: list[str], runtime: Any, runner: Callable[[], dict]) -> dict:
    store = JobStore(workspace)
    key = _key(store.workspace, tool_name, request_payload)
    targets = _targets(store.workspace, output_targets)
    runtime_var = _runtime_binding(runtime)
    with store.locked(create=True):
        active = store.active()
        for record in active:
            # Older records may still reserve targets without a usable dedup key.
            if record["tool_name"] == tool_name and record.get("dedup_key") == key:
                return {**_public(record), "deduplicated": True}
        for record in active:
            if conflict := _overlap(record, tool_name, targets):
                raise ValueError(f"Output target {conflict} conflicts with active job {record['job_id']}")
        job_id = uuid4().hex
        worker = Thread(target=Context().run, name=f"sim-job-{job_id[:10]}", daemon=True,
                        args=(_run, store, job_id, runtime_var, runtime, runner))
        record = store.register(job_id=job_id, tool_name=tool_name, key=key,
                                targets=targets, worker=worker)
        return {**_public(record), "deduplicated": False}


def poll_sim_job(workspace: Path, *, tool_name: str, job_id: str) -> dict:
    validate_id(job_id)
    store = JobStore(workspace)
    with store.locked():
        return _public(store.read(job_id, tool_name=tool_name))
