"""Structured launch-boundary diagnostics for PVsystCLI invocation failures."""
from __future__ import annotations

from pathlib import Path
import re
from typing import Any, Sequence

_WORKSPACE_MARKERS = ("Projects", "Sites", "Meteo", "Models", "ComposPV", "Results")
_SECRET_LINE_RE = re.compile(r"(?i)(license key|host id|customer.id|activation key)")


def _redact_tail(text: str, *, max_chars: int = 1200) -> str:
    cleaned = "\n".join(
        "[redacted]" if _SECRET_LINE_RE.search(ln) else ln
        for ln in (text or "").splitlines()
    )
    return cleaned[-max_chars:]


def inspect_workspace_markers(workspace: Path | str | None) -> dict[str, Any]:
    """Check workspace directory existence and standard PVsyst subfolder readability."""
    if workspace is None:
        return {"exists": False, "path_length": 0, "missing_markers": list(_WORKSPACE_MARKERS)}
    ws = Path(workspace)
    exists = ws.is_dir()
    missing: list[str] = []
    unreadable: list[str] = []
    if exists:
        for name in _WORKSPACE_MARKERS:
            sub = ws / name
            if not sub.is_dir():
                missing.append(name)
            else:
                try:
                    next(sub.iterdir(), None)
                except OSError:
                    unreadable.append(name)
    else:
        missing = list(_WORKSPACE_MARKERS)
    return {
        "exists": exists,
        "path_length": len(str(ws)),
        "missing_markers": missing,
        **({"unreadable_markers": unreadable} if unreadable else {}),
    }


def build_launch_failure_record(
    *,
    executable: Path | str,
    cwd: Path | str,
    argv: Sequence[str],
    workspace: Path | str | None,
    attempt: int,
    allow_window_creation: bool | None,
    exit_code: int | None,
    elapsed_s: float,
    output: str,
    workspace_source: str = "cli_arg",
) -> dict[str, Any]:
    """Capture a bounded, redacted failure diagnostic snapshot at the CLI launch boundary."""
    arg_list = [str(a) for a in argv]
    cmd_length = sum(len(a) for a in arg_list) + max(0, len(arg_list) - 1)
    longest_arg = max((len(a) for a in arg_list), default=0)
    project_arg = next((a[3:] for a in arg_list if a.startswith("-p:")), None)
    site_arg = next((a[3:] for a in arg_list if a.startswith("-s:")), None)
    ws_markers = inspect_workspace_markers(workspace)
    project_path_length = (
        len(str(Path(workspace) / "Projects" / project_arg))
        if (workspace is not None and project_arg)
        else 0
    )
    return {
        "attempt": int(attempt),
        "executable": str(executable),
        "cwd": str(cwd),
        "argv": arg_list,
        "arg_count": len(arg_list),
        "cmd_length": cmd_length,
        "longest_arg_length": longest_arg,
        "allow_window_creation": allow_window_creation,
        "workspace": str(workspace) if workspace is not None else None,
        "workspace_source": workspace_source,
        "workspace_markers": ws_markers,
        "project": project_arg,
        "project_path_length": project_path_length,
        "site_flag_passed": site_arg is not None,
        "exit_code": exit_code,
        "elapsed_s": round(float(elapsed_s), 3),
        "output_tail": _redact_tail(output),
    }


def append_launch_failure(
    records: list[dict[str, Any]],
    *,
    cli_exe: Path,
    args: Sequence[str],
    workspace: Path,
    attempt: int,
    allow_window_creation: bool | None,
    exit_code: int | None,
    elapsed_s: float,
    output: str,
) -> list[dict[str, Any]]:
    records.append(build_launch_failure_record(
        executable=cli_exe, cwd=cli_exe.parent, argv=[str(cli_exe), *args],
        workspace=workspace, attempt=attempt, allow_window_creation=allow_window_creation,
        exit_code=exit_code, elapsed_s=elapsed_s, output=output,
    ))
    return records
