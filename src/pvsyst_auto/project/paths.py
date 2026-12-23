"""Shared workspace paths and atomic file I/O helpers."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
import time
import uuid
from collections.abc import Callable
from pathlib import Path


def safe_filename(name: str, extension: str, max_length: int = 255) -> str:
    if (not isinstance(name, str) or len(name) <= len(extension) or name in (".", "..")
            or len(name) > max_length or name.rstrip(" .") != name
            or re.search(r'[\\/:*?"<>|\x00-\x1f]', name)
            or not name.lower().endswith(extension.lower())
            or re.fullmatch(r"(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])", name.split(".")[0].rstrip(" "), re.I)):
        raise ValueError(f"Expected a {extension} filename without directories")
    return name


def battery_reference_name(name: str) -> str:
    """Validate a filename to be written into a native BatteryFile field."""
    name = safe_filename(name, ".BTR")
    if name != name.lstrip():
        raise ValueError("Battery references cannot start with whitespace; rename the BTR before using it")
    return name


def project_name(project: str) -> str:
    return safe_filename(project, ".PRJ", 180)


VARIANT_ID_RE = re.compile(r"V[C-Z][0-9A-Za-z]", re.IGNORECASE | re.ASCII)


def variant_id(variant: str) -> str:
    if not isinstance(variant, str) or not VARIANT_ID_RE.fullmatch(variant):
        raise ValueError("Variant must be a VC0-VZZ identifier without directories")
    return variant.upper()


def workspace_folder(workspace: Path, folder: str) -> Path:
    root = workspace.resolve(strict=True)
    parent = (root / folder).resolve()
    if parent != root and root not in parent.parents:
        raise ValueError("Workspace folder resolves outside the workspace")
    return parent


def workspace_file(workspace: Path, folder: str, filename: str, extension: str) -> Path:
    safe_filename(filename, extension)
    parent = workspace_folder(workspace, folder)
    target = (parent / filename).resolve()
    if target.parent != parent:
        raise ValueError("File resolves outside its workspace folder")
    return target


def project_root(workspace: Path) -> Path:
    ws = workspace.resolve()
    root = ws / "Projects"
    if root.is_symlink():
        raise ValueError("Projects directory resolves outside workspace")
    resolved = root.resolve()
    if resolved.parent != ws:
        raise ValueError("Projects directory resolves outside workspace")
    return resolved


def native_path_for_io(path: Path) -> Path:
    """Use Windows extended syntax for resolved native paths beyond MAX_PATH."""
    if os.name != "nt":
        return path
    absolute = str(path)
    if len(absolute) < 260 or absolute.startswith("\\\\?\\"):
        return path
    if absolute.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + absolute[2:])
    return Path("\\\\?\\" + absolute)


def native_workspace_layout(workspace: Path) -> dict:
    """Inspect native workspace markers without assuming a required basename."""
    missing = []
    for folder in ("Projects", "Sites", "Meteo", "Models", "ComposPV", "Results"):
        try:
            marker = project_root(workspace) if folder == "Projects" else workspace_folder(workspace, folder)
            if marker.is_dir():
                next(marker.iterdir(), None)
            elif marker.exists() or is_reparse_point(workspace / folder):
                raise ValueError("expected a directory")
            else:
                missing.append(folder)
        except (OSError, ValueError) as exc:
            raise ValueError(f"Workspace preflight failed at {workspace / folder}: {exc}") from None
    if "Projects" in missing:
        raise ValueError(f"Workspace preflight failed at {workspace}: Projects directory is missing. "
                         "Select the workspace root containing Projects, or create an isolated native workspace.")
    return {"missing_markers": missing, "directory_name": workspace.name}


def workspace_load_error(workspace: Path, layout: dict, output: str) -> str | None:
    if "does not contain a workspace" in output.casefold() or re.search(r"loading workspace .* failed", output, re.I):
        missing = ", ".join(layout["missing_markers"]) or "none"
        return (f"Workspace load failed for {workspace} (missing layout markers: {missing}). "
                "Use a workspace initialized by this PVsyst build or the verified isolated workspace layout.")
    return None


def project_entries(root: Path) -> list[Path]:
    """A fresh workspace can lack Projects. Propagate access and non-directory errors."""
    try:
        return list(root.iterdir())
    except FileNotFoundError:
        return []


def project_path(workspace: Path, project: str, variant: str | None = None) -> Path:
    project_name(project)
    name = project if variant is None else f"{project[:-4]}.{variant_id(variant)}"
    root = project_root(workspace)
    path = root / name
    if path.is_symlink() or path.resolve().parent != root:
        raise ValueError("Symlink or escaping project files are not supported")
    return path


def stage(path: Path, data: bytes) -> Path:
    """Write `data` to a new hidden temporary file beside `path` and flush it to disk."""
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("xb") as stream:
            stream.write(data)
            # Persist the bytes before any rename, so a crash cannot publish an empty file.
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return temporary


def atomic_replace(path: Path, data: bytes, verify: Callable[[], None] | None = None) -> None:
    """Replace or create `path` with `data` in one rename."""
    temporary = stage(path, data)
    try:
        if verify is not None:
            verify()
        for attempt in range(6):
            try:
                os.replace(temporary, path)
                break
            except PermissionError as exc:
                if os.name != "nt" or getattr(exc, "winerror", None) not in (5, 32) or attempt == 5:
                    raise
                time.sleep(0.02 * (attempt + 1))
    finally:
        temporary.unlink(missing_ok=True)


def replace_checked(path: Path, expected: bytes, candidate: bytes, read: Callable[[Path], bytes],
                    message: str, *, prepare: Callable[[], object] | None = None,
                    verify: Callable[[], None] | None = None):
    """Replace `path` with `candidate` only while it still holds the inspected bytes `expected`."""
    def unchanged() -> None:
        if read(path) != expected:
            raise ValueError(message)

    def recheck() -> None:
        unchanged()
        if verify is not None:
            verify()

    unchanged()
    prepared = prepare() if prepare is not None else None
    atomic_replace(path, candidate, recheck)
    return prepared


def publish_new(path: Path, data: bytes) -> None:
    """Create `path` with `data` but never overwrite it, like an exclusive "xb" open."""
    temporary = stage(path, data)
    try:
        (os.rename if os.name == "nt" else os.link)(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def is_reparse_point(path: Path) -> bool:
    """True for symlinks or Windows directory junctions / reparse points."""
    if path.is_symlink():
        return True
    try:
        st = os.lstat(path)
    except OSError:
        return False
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400))


def workspace_state_dir(workspace: Path, *, create: bool = False) -> Path | None:
    """Resolve an external per-workspace state directory from PVSYST_STATE_DIR when configured."""
    raw = os.environ.get("PVSYST_STATE_DIR", "").strip()
    if not raw:
        return None
    raw_path = Path(raw).expanduser()
    if is_reparse_point(raw_path):
        raise ValueError("PVSYST_STATE_DIR must not be a symlink or reparse point")
    state_root = raw_path.resolve(strict=False)
    ws_resolved = workspace.resolve(strict=False)
    if state_root == ws_resolved or ws_resolved in state_root.parents or state_root in ws_resolved.parents:
        raise ValueError("PVSYST_STATE_DIR must resolve outside the PVsyst workspace")
    # Use NTFS ordinal lowercase on Windows instead of Unicode casefold() so Straße != Strasse.
    ws_norm = str(ws_resolved).lower() if os.name == "nt" else str(ws_resolved)
    digest = hashlib.sha256(ws_norm.encode("utf-8")).hexdigest()[:12]
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", ws_resolved.name).strip("._-") or "workspace"
    target = state_root / f"{slug}_{digest}"
    if is_reparse_point(target):
        raise ValueError("Per-workspace state directory must not be a symlink or junction")
    resolved_target = target.resolve(strict=False)
    if resolved_target != target:
        raise ValueError("Per-workspace state directory resolves away from its expected canonical directory")
    if create:
        target.mkdir(parents=True, exist_ok=True)
        if is_reparse_point(target) or target.resolve(strict=False) != target:
            raise ValueError("Per-workspace state directory must stay a direct directory under PVSYST_STATE_DIR")
    return resolved_target


def write_json(path: Path, record, first: bool = False) -> None:
    """Save `record` as an indented ASCII JSON checkpoint."""
    payload = json.dumps(record, ensure_ascii=True, allow_nan=False, indent=2) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    if first:
        with path.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(payload)
        return
    atomic_replace(path, payload.encode("utf-8"))


_BUILTIN_BOOTSTRAP_METS_CF = frozenset({"geneva_mn90_syn.met", "geneva_mn82_syn.met", "geneva_mn81_syn.met"})


def _legacy_pending_synthetic_marker(workspace: Path, project: str, *, create_dir: bool = False) -> Path | None:
    project_name(project)
    ws = Path(workspace).resolve()
    root = project_root(ws)
    folder = root / ".mcp-synthetic-pending"
    if is_reparse_point(folder):
        raise ValueError("Legacy pending synthetic marker folder resolves outside workspace")
    if create_dir:
        folder.mkdir(parents=True, exist_ok=True)
        if is_reparse_point(folder):
            raise ValueError("Legacy pending synthetic marker folder resolves outside workspace")
    elif not folder.exists():
        return None
    resolved_folder = folder.resolve(strict=False)
    if resolved_folder.parent != root:
        raise ValueError("Legacy pending synthetic marker folder resolves outside workspace")
    marker = resolved_folder / f"{Path(project).stem.casefold()}.pending.json"
    if is_reparse_point(marker) or marker.resolve(strict=False).parent != resolved_folder:
        raise ValueError("Legacy pending synthetic marker file resolves outside workspace")
    return marker


def _pending_synthetic_marker(workspace: Path, project: str, *, create_dir: bool = False) -> tuple[Path | None, bool]:
    """Return ``(marker_path, is_external_state_dir)``."""
    project_name(project)
    ws = Path(workspace).resolve()
    state_dir = workspace_state_dir(ws, create=create_dir)
    if state_dir is not None:
        folder = state_dir / "synthetic-pending"
        if is_reparse_point(folder):
            raise ValueError("Pending synthetic marker folder resolves outside PVSYST_STATE_DIR")
        if create_dir:
            folder.mkdir(parents=True, exist_ok=True)
            if is_reparse_point(folder):
                raise ValueError("Pending synthetic marker folder resolves outside PVSYST_STATE_DIR")
        resolved = folder.resolve(strict=False)
        if resolved.parent != state_dir:
            raise ValueError("Pending synthetic marker folder resolves outside PVSYST_STATE_DIR")
        marker = resolved / f"{Path(project).stem.casefold()}.pending.json"
        if is_reparse_point(marker) or marker.resolve(strict=False).parent != resolved:
            raise ValueError("Pending synthetic marker file resolves outside PVSYST_STATE_DIR")
        return marker, True
    return _legacy_pending_synthetic_marker(ws, project, create_dir=create_dir), False


def mark_pending_synthetic_bootstrap(workspace: Path, project: str, *, site_name: str, bootstrap_met: str) -> None:
    """Persist a pending synthetic-bootstrap marker cleared only after verified weather binding."""
    marker, is_external = _pending_synthetic_marker(workspace, project, create_dir=True)
    assert marker is not None
    # When PVSYST_STATE_DIR is active, external state is authoritative and never mutates workspace legacy files.
    write_json(marker, {"status": "pending", "project": project, "site": site_name, "bootstrap_met": bootstrap_met}, first=False)


def read_pending_synthetic_bootstrap(workspace: Path, project: str) -> dict | None:
    """Read an active pending synthetic-bootstrap marker if present."""
    marker, is_external = _pending_synthetic_marker(workspace, project, create_dir=False)
    if marker is not None and marker.is_file():
        try:
            data = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"project": project, "site": "", "bootstrap_met": ""}
        if isinstance(data, dict) and data.get("status") == "cleared":
            return None
        return data if isinstance(data, dict) else {"project": project, "site": "", "bootstrap_met": ""}
    if is_external:
        legacy = _legacy_pending_synthetic_marker(workspace, project, create_dir=False)
        if legacy is None or not legacy.is_file():
            return None
        try:
            data = json.loads(legacy.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {"project": project, "site": "", "bootstrap_met": ""}
        except (OSError, ValueError):
            return {"project": project, "site": "", "bootstrap_met": ""}
    return None


def clear_pending_synthetic_bootstrap(workspace: Path, project: str) -> None:
    """Remove any pending synthetic-bootstrap marker after verified weather rebinding."""
    marker, is_external = _pending_synthetic_marker(workspace, project, create_dir=False)
    if is_external:
        legacy = _legacy_pending_synthetic_marker(workspace, project, create_dir=False)
        if legacy is not None and legacy.is_file():
            # Record an authoritative external tombstone without touching or unlinking legacy workspace files.
            ext_marker, _ = _pending_synthetic_marker(workspace, project, create_dir=True)
            assert ext_marker is not None
            write_json(ext_marker, {"status": "cleared", "project": project}, first=False)
        elif marker is not None:
            marker.unlink(missing_ok=True)
        return
    if marker is not None:
        marker.unlink(missing_ok=True)


def assert_no_pending_synthetic_bootstrap(workspace_or_store, project: str) -> None:
    """Block ordinary simulations on a project still holding pending synthetic bootstrap weather."""
    ws = Path(getattr(workspace_or_store, "workspace", workspace_or_store)).resolve()
    if (pending := read_pending_synthetic_bootstrap(ws, project)) is not None:
        site = pending.get("site") or "<site>.SIT"
        boot = pending.get("bootstrap_met") or "bootstrap .MET"
        raise ValueError(
            f"Project {project} still references pending synthetic bootstrap weather ({boot}) for site {site}; "
            f"run a single simulation with site_name='{site}' and synthetic_weather=True (or bind a real .MET) first."
        )
    # Legacy fallback for prepared projects created before markers existed
    try:
        prj = project_path(ws, project)
        if not prj.is_file():
            return
        text = prj.read_bytes().decode("utf-8-sig", errors="replace")
    except (OSError, ValueError):
        return
    met_m = re.search(r"(?m)^\s*MeteoFileName=([^\r\n]+)", text)
    site_m = re.search(r"(?s)PVObject_SitePrj=pvSite.*?^\s*NomF=([^\r\n]+).*?End of PVObject pvSite", text)
    if not met_m or not site_m:
        return
    met_name, site_name = met_m.group(1).strip(), site_m.group(1).strip()
    if (met_name.casefold() in _BUILTIN_BOOTSTRAP_METS_CF
            and not (ws / "Meteo" / met_name).is_file()
            and site_name and not site_name.lower().startswith("geneva")):
        raise ValueError(
            f"Project {project} still references bootstrap weather ({met_name}) for site {site_name}; "
            f"pass site_name='{site_name}' and synthetic_weather=True (or an explicit met_name) instead."
        )


def create_isolated_workspace(tmp_root: Path) -> Path:
    """Create the empty directory tree required by both installed PVsyst 8.1 builds."""
    ws = tmp_root / "PVsyst8.1_Data"
    ws.mkdir(parents=True, exist_ok=False)
    for sub in (
        "ComposPV/Batteries",
        "ComposPV/Clients",
        "ComposPV/Gensets",
        "ComposPV/Inverters",
        "ComposPV/Pumps",
        "ComposPV/PVmodules",
        "ComposPV/Regulators",
        "ComposPV/RegulPmp",
        "ComposPV/Sellers",
        "DataMeas",
        "Meteo",
        "Models",
        "Other",
        "Projects",
        "Results",
        "Shadings",
        "Sites",
        "Templates",
        "UserBatch",
        "UserData",
        "UserHourly",
        "UserHourlyParams",
        "UserImages",
        "UserOptimization",
        "UserRecycleBin",
    ):
        (ws / sub).mkdir(parents=True, exist_ok=True)
    return ws


def get_sweep_cache_dir(workspace: Path) -> Path:
    """Return isolated sweep_cache directory strictly outside the workspace (PVSYST_STATE_DIR or OS local cache)."""
    state_root = workspace_state_dir(workspace, create=True)
    if state_root is None:
        ws_key = hashlib.sha256(str(Path(workspace).resolve()).casefold().encode("utf-8")).hexdigest()[:16]
        base = Path(os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_CACHE_HOME") or tempfile.gettempdir())
        state_root = base / "pvsyst-cli-mcp" / "workspaces" / ws_key
    root = state_root / "sweep_cache"
    root.mkdir(parents=True, exist_ok=True)
    return root
