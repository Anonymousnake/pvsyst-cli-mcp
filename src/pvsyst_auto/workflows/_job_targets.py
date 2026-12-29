"""Output target normalization and overlap for workspace-local background jobs."""
from __future__ import annotations

import csv
import hashlib
import os
from pathlib import Path
import re

from pvsyst_auto.native.cli import batch_summary_name
from pvsyst_auto.native.csv_reader import _csv_encoding
from pvsyst_auto.project.paths import (
    is_reparse_point, project_name, project_path, safe_filename, workspace_file,
)
from pvsyst_auto.workflows._handover_files import delivery_filename
from pvsyst_auto.workflows._sim_job_store import workspace_root


_HOUSE = "pvsyst_run_house_task"
_RUN = re.compile(r"(.+_house_run)[0-9]{2,}(\.(?:csv|pdf))\Z")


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


def _family_prefixes(root: Path, paths) -> list[str]:
    # An explicit folder separator prevents "Results/" from also matching a
    # sibling such as "ResultsArchive". Other prefixes are plain file stems.
    names = set()
    for path in paths:
        name = _relative(root, path).as_posix()
        if os.fspath(path).endswith(("/", "\\")):
            name += "/"
        names.add(name.lower() if os.name == "nt" else name)
    return sorted(names)


def receipt_name(project):
    key = project_name(project).casefold().encode('utf-8')
    return 'r' + hashlib.sha256(key).hexdigest()[:23] + '.run.json'


def house_job_targets(workspace: Path, spec: dict, *, include_receipt=False) -> list[str]:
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
    if include_receipt:
        paths.append(root / 'Results' / receipt_name(project))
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


def _overlap(active: dict, tool_name: str, targets: list[str],
             family_prefixes: tuple[str, ...] | list[str] = ()) -> str | None:
    previous = set(active["output_targets"])
    shared = previous.intersection(targets)
    if shared:
        return min(shared)
    previous_prefixes = active.get("family_prefixes", ())
    matches = (
        {target for target in targets if any(target.startswith(prefix) for prefix in previous_prefixes)}
        | {target for target in previous if any(target.startswith(prefix) for prefix in family_prefixes)}
        | {max(a, b, key=len) for a in previous_prefixes for b in family_prefixes
           if a.startswith(b) or b.startswith(a)}
    )
    if matches:
        return min(matches)
    # A house retry selects runNN inside its checkpoint lock. Reserve the whole
    # family for the house job without reading or mutating a business manifest.
    if _HOUSE in (active["tool_name"], tool_name):
        house, other = (previous, targets) if active["tool_name"] == _HOUSE else (set(targets), previous)
        for target in other:
            match = _RUN.fullmatch(target)
            if match and match[1] + "01" + match[2] in house:
                return target
    return None


