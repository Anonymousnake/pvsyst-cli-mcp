"""MCP native progress reporting bridge and isolated SHA-256 resumable checkpoints.

Checkpoints live strictly outside PVSYST_WORKSPACE (under PVSYST_STATE_DIR/checkpoints
or the OS local cache directory) and verify the target simulation CSV's SHA-256 before
serving a resumed candidate so deleted or modified workspace outputs always rerun cleanly.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any, Callable
import uuid

from pvsyst_auto.project.paths import is_reparse_point
from pvsyst_auto.workflows._sweep_cache import get_sweep_cache_dir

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


def _collect_input_hashes(workspace: Path, payload: Any) -> dict[str, str]:
    """Hash referenced workspace component/weather/CAD/GIS files so edits invalidate checkpoints."""
    found: dict[str, str] = {}
    folder_map: dict[str, tuple[str, ...]] = {
        ".pan": ("ComposPV/PVmodules",),
        ".ond": ("ComposPV/Inverters",),
        ".btr": ("ComposPV/Batteries",),
        ".sit": ("Sites",),
        ".met": ("Meteo",),
        ".hor": ("UserData", "Sites"),
        ".pvc": ("UserData",),
        ".pvc2": ("ShadingScenes", "UserData"),
        ".dxf": ("UserData",),
        ".geojson": ("UserData",),
        ".kml": ("UserData",),
        ".kmz": ("UserData",),
        ".csv": ("UserData", "Meteo"),
    }

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            for v in node.values():
                _walk(v)
        elif isinstance(node, list):
            for v in node:
                _walk(v)
        elif isinstance(node, str) and len(node) <= 180:
            low = node.lower()
            for ext, subs in folder_map.items():
                if low.endswith(ext) and node not in found:
                    for sub in subs:
                        cand = workspace / sub / Path(node).name
                        if digest := _file_sha256(cand):
                            found[node] = digest
                            break
                    break

    _walk(payload)
    return found


def compute_checkpoint_key(workspace: Path, *, scope: str, payload: dict[str, Any]) -> str:
    """Compute a deterministic SHA-256 key over canonical request spec + input file digests."""
    envelope = {
        "schema": 1,
        "scope": scope,
        "workspace": str(workspace.resolve()),
        "payload": payload,
        "inputs": _collect_input_hashes(workspace, payload),
    }
    raw = json.dumps(envelope, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def load_verified_checkpoint(workspace: Path, key: str) -> dict[str, Any] | None:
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
        return dict(doc["record"])
    except (OSError, ValueError, TypeError):
        return None


def save_verified_checkpoint(workspace: Path, key: str, *, record: dict[str, Any], csv_path: str | None) -> bool:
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
        doc = {"schema": 1, "key": key, "csv_path": str(target_csv.resolve()), "csv_sha256": csv_sha, "record": record}
        tmp.write_text(json.dumps(doc, ensure_ascii=False, default=str), encoding="utf-8")
        os.replace(tmp, target)
        tmp = None
        return True
    except (OSError, ValueError, TypeError):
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
    force_rerun: bool = False,
) -> tuple[dict[str, Any], bool]:
    """Run one simulation candidate or transparently serve a verified SHA-256 checkpoint."""
    key = compute_checkpoint_key(workspace, scope=scope, payload=cache_payload)
    if not force_rerun:
        cached = load_verified_checkpoint(workspace, key)
        if cached is not None:
            return cached, True
    fresh = runner()
    if isinstance(fresh, dict) and fresh.get("status") in ("completed", "needs_review"):
        save_verified_checkpoint(workspace, key, record=fresh, csv_path=extract_csv(fresh))
    return fresh, False
