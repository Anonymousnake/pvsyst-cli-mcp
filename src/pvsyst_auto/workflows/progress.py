"""MCP native progress reporting bridge and isolated SHA-256 resumable checkpoints.

Checkpoints live strictly outside PVSYST_WORKSPACE (under PVSYST_STATE_DIR/checkpoints
or the OS local cache directory) and verify the target simulation CSV's SHA-256 before
serving a resumed candidate so deleted or modified workspace outputs always rerun cleanly.
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any, Callable
import uuid

from pvsyst_auto._accel import EXPECTED_RUST_CORE_VERSION
from pvsyst_auto.native.cli import PVsystError
from pvsyst_auto.project.paths import is_reparse_point
from pvsyst_auto.project.paths import get_sweep_cache_dir

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class ProgressReporter:
    """Thread-safe sync bridge to MCP Context.report_progress(progress, total, message)."""

    def __init__(self, ctx: Any = None, *, callback: Callable[[float, float | None, str], None] | None = None) -> None:
        self._ctx = ctx
        self._callback = callback
        self.events: list[tuple[float, float | None, str]] = []

    def report(self, progress: float, total: float | None = None, message: str = "") -> None:
        self.events.append((float(progress), float(total) if total is not None else None, str(message)))
        if self._callback is not None:
            try:
                self._callback(float(progress), float(total) if total is not None else None, str(message))
            except Exception:
                pass
        if self._ctx is None:
            return
        try:
            import anyio
            anyio.from_thread.run(
                self._ctx.report_progress,
                float(progress),
                float(total) if total is not None else None,
                str(message) if message else None,
            )
        except Exception:
            # Outside an active MCP request or client without progressToken: degrade silently.
            pass


def make_progress(ctx: Any = None, *, callback: Callable[[float, float | None, str], None] | None = None) -> ProgressReporter:
    return ProgressReporter(ctx, callback=callback)


def _checkpoint_dir(workspace: Path) -> Path:
    base = get_sweep_cache_dir(workspace).parent / "checkpoints"
    if base.exists() and is_reparse_point(base):
        raise ValueError("Checkpoint directory must not be a symlink or reparse point")
    base.mkdir(parents=True, exist_ok=True)
    return base


def _file_sha256(path: Path) -> str | None:
    try:
        if not path.is_file() or is_reparse_point(path):
            return None
        h = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _has_reparse_ancestor(path: Path, stop: Path) -> bool:
    cur = path
    while True:
        if cur.exists() and is_reparse_point(cur):
            return True
        if cur == stop or cur.parent == cur:
            break
        cur = cur.parent
    return False


def _is_contained_file(workspace: Path, candidate: Path) -> bool:
    try:
        ws_root = workspace.resolve()
        if is_reparse_point(workspace) or _has_reparse_ancestor(candidate, ws_root):
            return False
        resolved = candidate.resolve()
        resolved.relative_to(ws_root)
        return resolved.is_file()
    except (OSError, ValueError):
        return False


_INPUT_DIRS = {
    ".pan": ("ComposPV/PVmodules",), ".ond": ("ComposPV/Inverters",), ".btr": ("ComposPV/Batteries",),
    ".gen": ("ComposPV/Gensets",), ".sit": ("Sites",), ".met": ("Meteo",),
    ".hor": ("Horizons", "UserData", "Sites"), ".pvc2": ("ShadingScenes", "UserData"), ".shd": ("Shadings",),
    ".csv": ("UserData", "Meteo", "LoadProfiles", "UserHourlyParams", "Results"),
    ".json": ("Results", "UserData"), ".sfi": ("Models",),
    **{ext: ("UserData",) for ext in (".pvc", ".dxf", ".geojson", ".kml", ".kmz", ".tif", ".tiff")},
}


def _collect_input_hashes(workspace: Path, payload: Any) -> dict[str, str]:
    """A missing or ambiguous file is not a stable input. Never guess by basename."""
    found = {}

    def walk(node, field=""):
        if isinstance(node, dict):
            if node.get("auto_dem") or node.get("mode") in ("open_meteo", "nasa_power", "pvgis_tmy", "synthetic_from_site"):
                raise ValueError("Unpinned remote or synthetic input")
            for k, value in node.items():
                walk(value, k)
        elif isinstance(node, (tuple, list)):
            for value in node:
                walk(value, field)
        elif isinstance(node, str) and node:
            ext = Path(node).suffix.lower()
            if ext not in _INPUT_DIRS:
                if field in ("geotiff_name", "csv_name", "file_name", "load_manifest_name"):
                    raise ValueError("Unknown file dependency")
                return
            if Path(node).name != node:
                raise ValueError("Unresolved input path")
            paths = [workspace / sub / node for sub in _INPUT_DIRS[ext] if (workspace / sub / node).is_file()]
            if len(paths) != 1 or not _is_contained_file(workspace, paths[0]):
                raise ValueError("Unresolved workspace dependency")
            path = paths[0]
            digest = _file_sha256(path)
            if not digest:
                raise ValueError("Unhashable workspace dependency")
            found[path.relative_to(workspace).as_posix()] = digest

    walk(payload)
    return found


def _native_inputs(store, csv_path: Path, record) -> dict[str, str]:
    """Resolve the project, actual subarrays, weather and file references consumed by this run."""
    ws = store.workspace
    context = {}
    with csv_path.open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.reader(stream, delimiter=";"):
            if row and row[0].lower() == "date":
                break
            if len(row) > 1 and row[0].strip() in ("Project", "Simulation variant", "Weather data", "Geographical Site"):
                key = row[0].strip()
                if key in context:
                    raise ValueError("Ambiguous native output")
                context[key] = row[1].strip()
    project = context["Project"]
    variant = Path(context["Simulation variant"]).suffix[1:]
    if Path(context["Simulation variant"]).stem.casefold() != Path(project).stem.casefold():
        raise ValueError("Inconsistent native context")
    files = [store._path(project), store._path(project, variant)]
    info = store.inspect(project, variant)
    refs = [context["Weather data"], context["Geographical Site"]]
    if not info["subarrays"]:
        raise ValueError("Missing subarray bindings")
    for array in info["subarrays"]:
        for kind in ("PAN", "OND"):
            name, = array["references"][kind]
            refs.append(name)
    for names in info.get("system_references", {}).values():
        refs.extend(names)
    if any(Path(name).suffix.lower() not in _INPUT_DIRS for name in refs):
        raise ValueError("Unresolved native component or weather reference")
    for path in files:
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            value = line.partition("=")[2].strip()
            if value and Path(value).suffix.lower() in _INPUT_DIRS:
                refs.append(value)
    for key, value in ((record.get("artifacts") or {}).get("simulate") or {}).items():
        if value and key in ("pdf", "manifest", "sfi", "scene"):
            files.append(Path(value))
    inputs = _collect_input_hashes(ws, refs)
    for path in files:
        if not _is_contained_file(ws, path) or not (digest := _file_sha256(path)):
            raise ValueError("Missing bound native file")
        inputs[path.resolve().relative_to(ws.resolve()).as_posix()] = digest
    return inputs


def compute_checkpoint_key(workspace: Path, *, scope: str, payload: dict[str, Any], cli_version="") -> str:
    dependencies = payload
    if scope == "compare_design_options" and payload.get("kind") == "roof" and isinstance(payload.get("spec"), dict):
        # Source descriptions affect identity but never designate files to read.
        dependencies = {**payload, "spec": {k: v for k, v in payload["spec"].items() if k != "declarations"}}
    envelope = {"schema": 2, "scope": scope, "workspace": str(workspace.resolve()), "payload": payload,
                "solver_version": EXPECTED_RUST_CORE_VERSION, "cli_version": cli_version,
                "inputs": _collect_input_hashes(workspace, dependencies)}
    raw = json.dumps(envelope, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def load_verified_checkpoint(workspace: Path, key: str, *, store=None) -> dict[str, Any] | None:
    """Return a cached simulation payload iff its recorded workspace CSV still exists with matching SHA-256."""
    if not isinstance(key, str) or not _SHA256_RE.fullmatch(key):
        return None
    try:
        path = _checkpoint_dir(workspace) / f"{key}.json"
        if not path.is_file() or is_reparse_point(path):
            return None
        doc = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(doc, dict) or doc.get("key") != key or not isinstance(doc.get("record"), dict):
            return None
        csv_path_str = doc.get("csv_path")
        csv_sha = doc.get("csv_sha256")
        if not isinstance(csv_path_str, str) or not isinstance(csv_sha, str) or not _SHA256_RE.fullmatch(csv_sha):
            return None
        csv_path = Path(csv_path_str)
        if not _is_contained_file(workspace, csv_path):
            return None
        if _file_sha256(csv_path) != csv_sha:
            return None
        if store is not None and doc.get("inputs") != _native_inputs(store, csv_path, doc["record"]):
            return None
        return dict(doc["record"])
    except (OSError, ValueError, TypeError, KeyError, AttributeError, csv.Error):
        return None


def save_verified_checkpoint(workspace: Path, key: str, *, record: dict[str, Any], csv_path: str | None, store=None, cli_version="") -> bool:
    """Atomically store a completed simulation record + CSV digest into the isolated checkpoint directory."""
    if not isinstance(key, str) or not _SHA256_RE.fullmatch(key) or not csv_path:
        return False
    target_csv = Path(csv_path)
    if not _is_contained_file(workspace, target_csv):
        return False
    csv_sha = _file_sha256(target_csv)
    if not csv_sha:
        return False
    tmp: Path | None = None
    try:
        cdir = _checkpoint_dir(workspace)
        target = cdir / f"{key}.json"
        tmp = cdir / f".{key}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        doc = {"schema": 2, "key": key, "csv_path": str(target_csv.resolve()), "csv_sha256": csv_sha, "record": record}
        if store is not None:
            doc.update(inputs=_native_inputs(store, target_csv, record), cli_version=cli_version, solver_version=EXPECTED_RUST_CORE_VERSION)
        tmp.write_text(json.dumps(doc, ensure_ascii=False, default=str), encoding="utf-8")
        os.replace(tmp, target)
        tmp = None
        return True
    except (OSError, ValueError, TypeError, KeyError, AttributeError, csv.Error):
        return False
    finally:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def run_or_resume_design_candidate(
    workspace: Path,
    *,
    scope: str,
    cache_payload: dict[str, Any],
    runner: Callable[[], dict[str, Any]],
    extract_csv: Callable[[dict[str, Any]], str | None],
    force_rerun: bool = False, cli=None, store=None,
) -> tuple[dict[str, Any], bool]:
    """Disable automatic reuse if input identities or the CLI build are uncertain."""
    try:
        version = cli.version() if cli is not None else ""
        if cli is not None and (store is None or not isinstance(version, str) or not re.search(r"rev\.?\s*\d+", version, re.I)):
            raise ValueError("CLI build unavailable")
        key = compute_checkpoint_key(workspace, scope=scope, payload=cache_payload, cli_version=version)
    except (ValueError, OSError, AttributeError, PVsystError, subprocess.TimeoutExpired):
        return runner(), False
    if not force_rerun:
        cached = load_verified_checkpoint(workspace, key, store=store)
        if cached is not None:
            return cached, True
    fresh = runner()
    if isinstance(fresh, dict) and fresh.get("status") in ("completed", "needs_review"):
        try:
            if key == compute_checkpoint_key(workspace, scope=scope, payload=cache_payload, cli_version=version):
                save_verified_checkpoint(workspace, key, record=fresh, csv_path=extract_csv(fresh), store=store, cli_version=version)
        except (ValueError, OSError):
            pass  # Inputs changed or disappeared during execution.
    return fresh, False
