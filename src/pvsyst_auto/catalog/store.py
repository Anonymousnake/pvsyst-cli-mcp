"""Independent file-backed component catalog store, index search, and PVsyst workspace sync."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import threading
import time
from typing import Any, Iterator

from pvsyst_auto.project.paths import atomic_replace, is_reparse_point, safe_filename

INDEX_SCHEMA_VERSION = 1
CATALOG_SUBDIRS: dict[str, tuple[str, str]] = {
    "PAN": ("PVmodules", ".PAN"),
    "OND": ("Inverters", ".OND"),
    "BESS": ("Batteries", ".BTR"),
}
BESS_SPEC_DIR = "BessSystems"
PROVENANCE_DIR = "Provenance"
INDEX_FILENAME = "catalog_index.json"
LOCK_FILENAME = ".catalog.lock"
_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")
_COMPONENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")
_OTHER_COMPONENT_EXTS = {".pan", ".ond", ".btr", ".json"}

_PROCESS_LOCKS_GUARD = threading.Lock()
_PROCESS_LOCKS: dict[str, threading.RLock] = {}
_THREAD_LOCK_DEPTH = threading.local()


def default_catalog_dir() -> Path:
    env = os.environ.get("PVSYST_CATALOG_DIR", "").strip()
    if env:
        return Path(env).expanduser()
    return Path.cwd() / "pvsyst_catalog"


def _normalize_ctype(component_type: str) -> str:
    raw = str(component_type or "").strip().upper()
    ctype = "BESS" if raw == "BTR" else raw
    if ctype not in CATALOG_SUBDIRS:
        raise ValueError(f"Unsupported component_type {component_type!r}; expected PAN, OND, or BESS")
    return ctype


def validate_component_id(component_id: Any) -> str:
    if not isinstance(component_id, str) or not component_id or component_id != component_id.strip():
        raise ValueError("component_id must be a non-empty string without surrounding whitespace")
    if ".." in component_id or not _COMPONENT_ID_RE.fullmatch(component_id):
        raise ValueError("component_id must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$ and not contain '..'")
    safe_filename(f"{component_id}.provenance.json", ".json")
    return component_id


def make_component_id(component_type: str, manufacturer: str, model: str) -> str:
    ctype = _normalize_ctype(component_type)
    raw = f"{ctype}_{manufacturer}_{model}"
    slug = _SLUG_RE.sub("_", raw).strip("._-")
    while ".." in slug:
        slug = slug.replace("..", "_")
    if not slug:
        raise ValueError("Cannot derive a valid component_id from manufacturer and model")
    return validate_component_id(slug[:120])


def make_native_filename(component_type: str, stem: str) -> str:
    ctype = _normalize_ctype(component_type)
    _, ext = CATALOG_SUBDIRS[ctype]
    clean = _SLUG_RE.sub("_", stem).strip("._-")
    while ".." in clean:
        clean = clean.replace("..", "_")
    if clean.lower().endswith(ext.lower()):
        clean = clean[: -len(ext)]
    name = f"{clean[:140]}{ext}"
    return safe_filename(name, ext)


def validate_explicit_native_filename(component_type: str, filename: Any) -> str:
    """Strictly validate a caller-supplied native filename without silently mutating it."""
    ctype = _normalize_ctype(component_type)
    _, ext = CATALOG_SUBDIRS[ctype]
    if not isinstance(filename, str) or not filename or filename != filename.strip() or not filename.isprintable():
        raise ValueError("native_filename must be a non-empty printable filename without surrounding spaces")
    if "/" in filename or "\\" in filename or ".." in filename:
        raise ValueError("native_filename must not contain path separators or '..'")
    if filename.lower().endswith(ext.lower()):
        candidate = filename
    else:
        suffix = Path(filename).suffix.lower()
        if suffix in _OTHER_COMPONENT_EXTS:
            raise ValueError(f"native_filename extension {suffix!r} does not match {ctype} ({ext})")
        candidate = f"{filename}{ext}"
    return safe_filename(candidate, ext)


def assert_no_reparse_ancestors(path: Path, *, label: str = "Path") -> None:
    """Reject any symlink or Windows reparse point on `path` or any existing ancestor component."""
    abs_path = Path(os.path.abspath(str(path.expanduser())))
    parts = abs_path.parts
    if not parts:
        return
    cur = Path(parts[0])
    for part in parts[1:]:
        cur = cur / part
        if is_reparse_point(cur):
            raise ValueError(f"{label} cannot traverse a symlink or reparse point: {cur}")


def _check_safe_dir(root: Path, sub: str | None = None, *, create: bool = False) -> Path:
    assert_no_reparse_ancestors(root, label="Catalog root")
    if root.exists() and not root.is_dir():
        raise ValueError(f"Catalog root is not a directory: {root}")
    if create:
        root.mkdir(parents=True, exist_ok=True)
    resolved_root = root.resolve()
    if sub is None:
        return resolved_root
    target = resolved_root / sub
    if is_reparse_point(target):
        raise ValueError(f"Catalog folder {sub!r} cannot be a symlink or reparse point")
    if target.exists() and not target.is_dir():
        raise ValueError(f"Catalog folder {sub!r} is not a directory")
    if create:
        target.mkdir(parents=True, exist_ok=True)
    resolved_target = target.resolve()
    if resolved_target.parent != resolved_root or resolved_target.name != sub:
        raise ValueError(f"Catalog folder {sub!r} resolves outside catalog root")
    return resolved_target


def _safe_catalog_child(root_dir: Path, expected_subdir: str, relpath: Any, expected_ext: str) -> Path:
    """Validate an index relpath strictly stays as `<expected_subdir>/<safe_filename>` with zero reparse points."""
    if not isinstance(relpath, str) or not relpath or "\\" in relpath or relpath.startswith("/"):
        raise ValueError(f"Invalid catalog relative path: {relpath!r}")
    parts = relpath.split("/")
    if len(parts) != 2 or parts[0] != expected_subdir:
        raise ValueError(f"Catalog path {relpath!r} must lie directly under {expected_subdir!r}")
    fname = safe_filename(parts[1], expected_ext)
    sub_dir = _check_safe_dir(root_dir, expected_subdir, create=False)
    child = sub_dir / fname
    if is_reparse_point(child):
        raise ValueError(f"Catalog artifact cannot be a symlink or reparse point: {relpath}")
    resolved_child = child.resolve()
    if resolved_child.parent != sub_dir or resolved_child.name != fname:
        raise ValueError(f"Catalog artifact resolves outside {expected_subdir!r}: {relpath}")
    return resolved_child


def _read_regular_file_bytes(path: Path) -> bytes:
    """Read a regular file without following symlinks or reparse points."""
    if is_reparse_point(path):
        raise ValueError(f"Refusing to read symlink or reparse point: {path.name}")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(os.fspath(path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Expected regular file, got non-regular entry: {path.name}")
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            return stream.read()
    finally:
        if fd >= 0:
            os.close(fd)


def _casefold_collision(folder: Path, filename: str) -> Path | None:
    if not folder.is_dir():
        return None
    target_cf = filename.casefold()
    for entry in folder.iterdir():
        if entry.name.casefold() == target_cf:
            return entry
    return None


def _get_process_lock(key: str) -> threading.RLock:
    with _PROCESS_LOCKS_GUARD:
        lock = _PROCESS_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PROCESS_LOCKS[key] = lock
        return lock


def _acquire_os_file_lock(lock_path: Path, timeout_s: float = 30.0) -> int:
    if is_reparse_point(lock_path):
        raise ValueError("Catalog lock file cannot be a symlink or reparse point")
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(os.fspath(lock_path), flags, 0o600)
    try:
        if os.name == "nt":
            import msvcrt

            if os.fstat(fd).st_size == 0:
                os.write(fd, b"\0")
            deadline = time.monotonic() + timeout_s
            while True:
                os.lseek(fd, 0, os.SEEK_SET)
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out waiting for catalog lock: {lock_path}")
                    time.sleep(0.02)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
        return fd
    except BaseException:
        os.close(fd)
        raise


def _release_os_file_lock(fd: int) -> None:
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@contextmanager
def _catalog_lock(root: Path, *, create: bool = False) -> Iterator[Path]:
    """Serialize catalog operations across both threads/instances and OS processes."""
    resolved_root = _check_safe_dir(root, create=create)
    lock_key = str(resolved_root).casefold() if os.name == "nt" else str(resolved_root)
    proc_lock = _get_process_lock(lock_key)
    depths: dict[str, int] = getattr(_THREAD_LOCK_DEPTH, "depths", None)
    if depths is None:
        depths = {}
        _THREAD_LOCK_DEPTH.depths = depths

    with proc_lock:
        depth = depths.get(lock_key, 0)
        depths[lock_key] = depth + 1
        os_fd: int | None = None
        try:
            if depth == 0 and resolved_root.exists():
                os_fd = _acquire_os_file_lock(resolved_root / LOCK_FILENAME)
            yield resolved_root
        finally:
            try:
                if os_fd is not None:
                    _release_os_file_lock(os_fd)
            finally:
                new_depth = depths.get(lock_key, 1) - 1
                if new_depth <= 0:
                    depths.pop(lock_key, None)
                else:
                    depths[lock_key] = new_depth


def _same_file_safe(a: Path, b: Path) -> bool:
    try:
        return a.exists() and b.exists() and os.path.samefile(a, b)
    except OSError:
        return False


def _rollback_snapshots(snapshots: list[tuple[Path, bytes | None]], original_exc: BaseException) -> None:
    rollback_errors: list[str] = []
    for path, prev in reversed(snapshots):
        try:
            if prev is None:
                path.unlink(missing_ok=True)
            else:
                atomic_replace(path, prev)
        except OSError as rb_exc:
            rollback_errors.append(f"{path.name}: {rb_exc}")
    if rollback_errors:
        raise RuntimeError(
            f"Operation failed ({original_exc}); rollback also failed: {'; '.join(rollback_errors)}"
        ) from original_exc


class CatalogStore:
    """Process-safe, symlink-guarded independent PVsyst component library."""

    def __init__(self, root: Path | str | None = None) -> None:
        self.root = Path(root) if root is not None else default_catalog_dir()

    def _index_path_in(self, root_dir: Path) -> Path:
        idx = root_dir / INDEX_FILENAME
        if is_reparse_point(idx):
            raise ValueError("catalog_index.json cannot be a symlink or reparse point")
        return idx

    def _load_index_unlocked(self, root_dir: Path) -> dict[str, Any]:
        idx = self._index_path_in(root_dir)
        if not idx.exists():
            return {"schema_version": INDEX_SCHEMA_VERSION, "components": {}}
        raw = _read_regular_file_bytes(idx)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("components"), dict):
            raise ValueError("Corrupted catalog_index.json")
        return data

    def load_index(self) -> dict[str, Any]:
        with _catalog_lock(self.root, create=False) as root_dir:
            return self._load_index_unlocked(root_dir)

    def _save_index_unlocked(self, root_dir: Path, index_data: dict[str, Any]) -> Path:
        idx = self._index_path_in(root_dir)
        encoded = (json.dumps(index_data, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
        atomic_replace(idx, encoded)
        return idx

    def preflight_save(
        self,
        *,
        component_id: str,
        component_type: str,
        native_filename: str,
        has_bess_spec: bool = False,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        """Validate target catalog paths and ownership/collision rules without mutating disk."""
        cid = validate_component_id(component_id)
        ctype = _normalize_ctype(component_type)
        subdir, ext = CATALOG_SUBDIRS[ctype]
        safe_native = safe_filename(native_filename, ext)
        safe_prov = safe_filename(f"{cid}.provenance.json", ".json")
        safe_bess = safe_filename(f"{cid}.bess.json", ".json") if has_bess_spec else None

        with _catalog_lock(self.root, create=False) as root_dir:
            index_data = self._load_index_unlocked(root_dir)
            existing_id_match = next(
                (k for k in index_data["components"] if k.casefold() == cid.casefold()),
                None,
            )
            self._check_ownership_and_collisions(
                root_dir=root_dir,
                index_data=index_data,
                component_id=cid,
                existing_id_match=existing_id_match,
                subdir=subdir,
                safe_native=safe_native,
                safe_prov=safe_prov,
                safe_bess=safe_bess,
                overwrite=overwrite,
            )
            return {
                "component_id": cid,
                "native_relpath": f"{subdir}/{safe_native}",
                "provenance_relpath": f"{PROVENANCE_DIR}/{safe_prov}",
                "bess_spec_relpath": f"{BESS_SPEC_DIR}/{safe_bess}" if safe_bess else None,
            }

    def _check_ownership_and_collisions(
        self,
        *,
        root_dir: Path,
        index_data: dict[str, Any],
        component_id: str,
        existing_id_match: str | None,
        subdir: str,
        safe_native: str,
        safe_prov: str,
        safe_bess: str | None,
        overwrite: bool,
    ) -> None:
        target_rels = {
            f"{subdir}/{safe_native}".casefold(): f"{subdir}/{safe_native}",
            f"{PROVENANCE_DIR}/{safe_prov}".casefold(): f"{PROVENANCE_DIR}/{safe_prov}",
        }
        if safe_bess is not None:
            target_rels[f"{BESS_SPEC_DIR}/{safe_bess}".casefold()] = f"{BESS_SPEC_DIR}/{safe_bess}"

        # Always enforce artifact ownership against OTHER catalog entries, even when overwrite=True.
        for other_id, other_entry in index_data["components"].items():
            if other_id == existing_id_match:
                continue
            for rel_key in ("native_relpath", "provenance_relpath", "bess_spec_relpath"):
                other_rel = other_entry.get(rel_key)
                if isinstance(other_rel, str) and other_rel.casefold() in target_rels:
                    raise FileExistsError(
                        f"Catalog artifact {target_rels[other_rel.casefold()]!r} is owned by another component {other_id!r}"
                    )

        if not overwrite and existing_id_match is not None:
            raise FileExistsError(f"Component {component_id!r} already exists in catalog (pass overwrite=True)")

        owned_rels: set[str] = set()
        if existing_id_match is not None:
            existing_entry = index_data["components"][existing_id_match]
            for rel_key in ("native_relpath", "provenance_relpath", "bess_spec_relpath"):
                val = existing_entry.get(rel_key)
                if isinstance(val, str):
                    owned_rels.add(val.casefold())

        checks: list[tuple[str, str]] = [(subdir, safe_native), (PROVENANCE_DIR, safe_prov)]
        if safe_bess is not None:
            checks.append((BESS_SPEC_DIR, safe_bess))

        for folder_name, fname in checks:
            folder = root_dir / folder_name
            if not folder.exists():
                continue
            if is_reparse_point(folder):
                raise ValueError(f"Catalog folder {folder_name!r} cannot be a symlink or reparse point")
            collision = _casefold_collision(folder, fname)
            if collision is not None:
                if is_reparse_point(collision):
                    raise ValueError(f"Target catalog file cannot be a symlink or reparse point: {collision.name}")
                coll_rel = f"{folder_name}/{collision.name}".casefold()
                if not overwrite:
                    raise FileExistsError(f"Catalog file already exists: {folder_name}/{collision.name}")
                if coll_rel not in owned_rels:
                    raise FileExistsError(
                        f"Refusing to overwrite catalog file not owned by {component_id!r}: {folder_name}/{collision.name}"
                    )

    def save_component(
        self,
        *,
        component_id: str,
        component_type: str,
        native_filename: str,
        native_bytes: bytes,
        index_entry: dict[str, Any],
        provenance_record: dict[str, Any],
        bess_spec: dict[str, Any] | None = None,
        overwrite: bool = False,
    ) -> dict[str, str]:
        """Atomically persist native file, optional BESS spec, provenance, and index entry."""
        cid = validate_component_id(component_id)
        ctype = _normalize_ctype(component_type)
        subdir, ext = CATALOG_SUBDIRS[ctype]
        safe_native = safe_filename(native_filename, ext)
        safe_prov = safe_filename(f"{cid}.provenance.json", ".json")
        safe_bess = safe_filename(f"{cid}.bess.json", ".json") if bess_spec is not None else None

        with _catalog_lock(self.root, create=True) as root_dir:
            index_data = self._load_index_unlocked(root_dir)
            existing_id_match = next(
                (k for k in index_data["components"] if k.casefold() == cid.casefold()),
                None,
            )
            self._check_ownership_and_collisions(
                root_dir=root_dir,
                index_data=index_data,
                component_id=cid,
                existing_id_match=existing_id_match,
                subdir=subdir,
                safe_native=safe_native,
                safe_prov=safe_prov,
                safe_bess=safe_bess,
                overwrite=overwrite,
            )

            native_dir = _check_safe_dir(root_dir, subdir, create=True)
            prov_dir = _check_safe_dir(root_dir, PROVENANCE_DIR, create=True)
            bess_dir = _check_safe_dir(root_dir, BESS_SPEC_DIR, create=True) if safe_bess else None

            native_path = native_dir / safe_native
            prov_path = prov_dir / safe_prov
            bess_path = (bess_dir / safe_bess) if (bess_dir and safe_bess) else None

            for p in (native_path, prov_path, bess_path):
                if p is not None and is_reparse_point(p):
                    raise ValueError(f"Target catalog file cannot be a symlink or reparse point: {p.name}")

            # Collect any prior artifact paths owned by existing_id_match that will be superseded by a rename.
            superseded: list[tuple[Path, Path | None]] = []
            if existing_id_match is not None:
                old_entry = index_data["components"][existing_id_match]
                old_ctype = old_entry.get("component_type", ctype)
                old_sub, old_ext = CATALOG_SUBDIRS.get(old_ctype, (subdir, ext))
                for rel_key, exp_sub, exp_ext, new_p in (
                    ("native_relpath", old_sub, old_ext, native_path),
                    ("provenance_relpath", PROVENANCE_DIR, ".json", prov_path),
                    ("bess_spec_relpath", BESS_SPEC_DIR, ".json", bess_path),
                ):
                    old_rel = old_entry.get(rel_key)
                    if isinstance(old_rel, str):
                        try:
                            old_p = _safe_catalog_child(root_dir, exp_sub, old_rel, exp_ext)
                        except ValueError:
                            continue
                        if old_p != new_p:
                            superseded.append((old_p, new_p))

            snapshots: list[tuple[Path, bytes | None]] = []
            for p in (native_path, prov_path, bess_path):
                if p is not None:
                    snapshots.append((p, _read_regular_file_bytes(p) if p.exists() else None))
            idx_path = self._index_path_in(root_dir)
            snapshots.append((idx_path, _read_regular_file_bytes(idx_path) if idx_path.exists() else None))

            try:
                atomic_replace(native_path, native_bytes)
                prov_bytes = (json.dumps(provenance_record, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
                atomic_replace(prov_path, prov_bytes)
                if bess_path is not None and bess_spec is not None:
                    bess_bytes = (json.dumps(bess_spec, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
                    atomic_replace(bess_path, bess_bytes)

                entry_copy = dict(index_entry)
                entry_copy["sha256"] = hashlib.sha256(native_bytes).hexdigest()
                entry_copy["native_relpath"] = f"{subdir}/{safe_native}"
                entry_copy["provenance_relpath"] = f"{PROVENANCE_DIR}/{safe_prov}"
                if bess_path is not None and safe_bess is not None:
                    entry_copy["bess_spec_relpath"] = f"{BESS_SPEC_DIR}/{safe_bess}"
                else:
                    entry_copy.pop("bess_spec_relpath", None)
                if existing_id_match and existing_id_match != cid:
                    del index_data["components"][existing_id_match]
                index_data["components"][cid] = entry_copy
                self._save_index_unlocked(root_dir, index_data)
            except BaseException as exc:
                _rollback_snapshots(snapshots, exc)
                raise

            # Clean up superseded renamed artifacts only after the index commit succeeded.
            for old_p, new_p in superseded:
                if old_p.exists() and (new_p is None or not _same_file_safe(old_p, new_p)):
                    try:
                        old_p.unlink(missing_ok=True)
                    except OSError:
                        pass

            out = {
                "native_file": str(native_path),
                "provenance_file": str(prov_path),
                "index_file": str(idx_path),
            }
            if bess_path is not None:
                out["bess_spec_file"] = str(bess_path)
            return out

    def get(self, component_id: str) -> dict[str, Any]:
        with _catalog_lock(self.root, create=False) as root_dir:
            index_data = self._load_index_unlocked(root_dir)
            entry = index_data["components"].get(component_id)
            if entry is None:
                raise FileNotFoundError(f"Component {component_id!r} not found in catalog")
            ctype = _normalize_ctype(entry.get("component_type", ""))
            subdir, ext = CATALOG_SUBDIRS[ctype]
            _safe_catalog_child(root_dir, subdir, entry.get("native_relpath"), ext)

            prov_path = _safe_catalog_child(root_dir, PROVENANCE_DIR, entry.get("provenance_relpath"), ".json")
            prov = json.loads(_read_regular_file_bytes(prov_path).decode("utf-8")) if prov_path.exists() else None

            bess = None
            if entry.get("bess_spec_relpath") is not None:
                bp = _safe_catalog_child(root_dir, BESS_SPEC_DIR, entry["bess_spec_relpath"], ".json")
                if bp.exists():
                    bess = json.loads(_read_regular_file_bytes(bp).decode("utf-8"))
            return {"component_id": component_id, "entry": entry, "provenance": prov, "bess_spec": bess}

    def search(
        self,
        *,
        component_type: str | None = None,
        manufacturer: str | None = None,
        query: str | None = None,
        min_power_kw: float | None = None,
        max_power_kw: float | None = None,
        ac_voltage_v: float | None = None,
        coupling_type: str | None = None,
        min_idc_per_mppt_a: float | None = None,
        bifacial: bool | None = None,
        min_system_voltage_v: float | None = None,
        min_mppt: int | None = None,
        verified_only: bool = False,
    ) -> list[dict[str, Any]]:
        ctype_filter = _normalize_ctype(component_type) if component_type else None
        q = query.casefold().strip() if query else None
        mfr = manufacturer.casefold().strip() if manufacturer else None

        results: list[dict[str, Any]] = []
        index_data = self.load_index()
        for cid, entry in sorted(index_data["components"].items()):
            entry_type = entry.get("component_type")
            if ctype_filter and entry_type != ctype_filter:
                continue
            if mfr and mfr not in str(entry.get("manufacturer", "")).casefold():
                continue
            if q:
                hay = f"{cid} {entry.get('manufacturer', '')} {entry.get('model', '')} {entry.get('native_filename', '')}".casefold()
                if q not in hay:
                    continue
            if verified_only and not entry.get("native_verified", False):
                continue
            specs = entry.get("specs", {})
            p_kw = specs.get("pnom_ac_kw") or specs.get("rated_power_kw") or (
                (specs.get("pnom_w") / 1000.0) if specs.get("pnom_w") else None
            )
            if min_power_kw is not None and (p_kw is None or p_kw < min_power_kw):
                continue
            if max_power_kw is not None and (p_kw is None or p_kw > max_power_kw):
                continue
            if ac_voltage_v is not None:
                v_ac = specs.get("vout_ac_v") or specs.get("ac_voltage_v")
                if v_ac is None or abs(float(v_ac) - ac_voltage_v) > 15.0:
                    continue
            if coupling_type is not None and specs.get("coupling_type") != coupling_type:
                continue
            if min_idc_per_mppt_a is not None:
                idc_m = specs.get("idc_max_per_mppt_a")
                if idc_m is None or float(idc_m) < min_idc_per_mppt_a:
                    continue
            if bifacial is not None:
                if entry_type != "PAN":
                    continue
                is_bi = specs.get("bifacial")
                if is_bi is None:
                    bf = specs.get("bifaciality_factor")
                    is_bi = bool(bf is not None and float(bf) > 0)
                if bool(is_bi) is not bifacial:
                    continue
            if min_system_voltage_v is not None:
                if entry_type == "PAN":
                    vmax = specs.get("vmax_iec_v")
                elif entry_type == "OND":
                    vmax = specs.get("vabs_max_v")
                else:
                    vmax = specs.get("nominal_voltage_v")
                if vmax is None or float(vmax) < min_system_voltage_v:
                    continue
            if min_mppt is not None:
                mppt = specs.get("nb_mppt")
                if mppt is None or int(mppt) < min_mppt:
                    continue
            results.append({"component_id": cid, **entry})
        return results

    def sync_to_workspace(
        self,
        workspace: Path | str,
        *,
        component_ids: list[str] | None = None,
        overwrite: bool = False,
        include_bess_specs: bool = False,
    ) -> dict[str, Any]:
        """Copy catalog .PAN/.OND/.BTR files (and optional BESS specs) into a PVsyst workspace."""
        ws = Path(workspace)
        assert_no_reparse_ancestors(ws, label="Workspace")
        if not ws.is_dir():
            raise ValueError(f"Workspace must be an existing non-symlink directory: {workspace}")
        ws_resolved = ws.resolve()
        compos = ws_resolved / "ComposPV"
        if is_reparse_point(compos):
            raise ValueError("Workspace ComposPV directory cannot be a symlink or reparse point")
        compos.mkdir(parents=True, exist_ok=True)

        with _catalog_lock(self.root, create=False) as root_dir:
            index_data = self._load_index_unlocked(root_dir)
            all_items = index_data["components"]
            if component_ids is not None:
                missing = [cid for cid in component_ids if cid not in all_items]
                if missing:
                    raise FileNotFoundError(f"Unknown catalog component_id(s): {', '.join(missing)}")
                selected = [(cid, all_items[cid]) for cid in component_ids]
            else:
                selected = sorted(all_items.items())

            copied: list[dict[str, str]] = []
            skipped_existing: list[dict[str, str]] = []

            for cid, entry in selected:
                ctype = _normalize_ctype(entry.get("component_type", ""))
                subdir, ext = CATALOG_SUBDIRS[ctype]
                src = _safe_catalog_child(root_dir, subdir, entry.get("native_relpath"), ext)
                if not src.exists():
                    raise FileNotFoundError(f"Catalog native file missing for {cid}: {entry.get('native_relpath')}")
                native_bytes = _read_regular_file_bytes(src)
                expected_sha = entry.get("sha256")
                if not isinstance(expected_sha, str) or hashlib.sha256(native_bytes).hexdigest() != expected_sha:
                    raise ValueError(f"Catalog integrity check failed for {cid}: native file SHA-256 mismatch")

                bess_bytes: bytes | None = None
                b_fname: str | None = None
                if include_bess_specs and ctype == "BESS":
                    b_rel = entry.get("bess_spec_relpath")
                    if not b_rel:
                        raise FileNotFoundError(f"Catalog BESS spec path missing in index for {cid}")
                    b_src = _safe_catalog_child(root_dir, BESS_SPEC_DIR, b_rel, ".json")
                    if not b_src.exists():
                        raise FileNotFoundError(f"Catalog BESS spec file missing for {cid}: {b_rel}")
                    bess_bytes = _read_regular_file_bytes(b_src)
                    parsed_bess = json.loads(bess_bytes.decode("utf-8"))
                    if not isinstance(parsed_bess, dict):
                        raise ValueError(f"Corrupted BESS spec JSON for {cid}")
                    b_fname = safe_filename(b_src.name, ".json")

                # Preflight BOTH target directories and files before writing anything.
                dest_dir = compos / subdir
                if is_reparse_point(dest_dir):
                    raise ValueError(f"Workspace ComposPV/{subdir} cannot be a symlink or reparse point")
                fname = safe_filename(src.name, ext)
                dest = dest_dir / fname
                if is_reparse_point(dest):
                    raise ValueError(f"Workspace destination cannot be a symlink or reparse point: {dest}")
                native_collision = _casefold_collision(dest_dir, fname)
                if native_collision is not None and is_reparse_point(native_collision):
                    raise ValueError(f"Workspace destination cannot be a symlink or reparse point: {native_collision}")

                b_dir: Path | None = None
                b_dest: Path | None = None
                bess_collision: Path | None = None
                if bess_bytes is not None and b_fname is not None:
                    ud = ws_resolved / "UserData"
                    if is_reparse_point(ud):
                        raise ValueError("Workspace UserData cannot be a symlink or reparse point")
                    b_dir = ud / "BessCatalog"
                    if is_reparse_point(b_dir):
                        raise ValueError("Workspace UserData/BessCatalog cannot be a symlink or reparse point")
                    b_dest = b_dir / b_fname
                    if is_reparse_point(b_dest):
                        raise ValueError(f"Workspace BESS spec destination cannot be a symlink or reparse point: {b_dest}")
                    bess_collision = _casefold_collision(b_dir, b_fname)
                    if bess_collision is not None and is_reparse_point(bess_collision):
                        raise ValueError(f"Workspace BESS spec destination cannot be a symlink or reparse point: {bess_collision}")

                if not overwrite and (native_collision is not None or bess_collision is not None):
                    skip_rec: dict[str, str] = {"component_id": cid}
                    if native_collision is not None:
                        skip_rec["destination"] = str(native_collision)
                    if bess_collision is not None:
                        skip_rec["bess_spec_destination"] = str(bess_collision)
                    skipped_existing.append(skip_rec)
                    continue

                snapshots: list[tuple[Path, bytes | None]] = [
                    (dest, _read_regular_file_bytes(dest) if dest.exists() else None)
                ]
                if b_dest is not None:
                    snapshots.append((b_dest, _read_regular_file_bytes(b_dest) if b_dest.exists() else None))

                try:
                    dest_dir.mkdir(parents=True, exist_ok=True)
                    atomic_replace(dest, native_bytes)
                    record = {"component_id": cid, "component_type": ctype, "destination": str(dest)}
                    if b_dir is not None and b_dest is not None and bess_bytes is not None:
                        b_dir.mkdir(parents=True, exist_ok=True)
                        atomic_replace(b_dest, bess_bytes)
                        record["bess_spec_destination"] = str(b_dest)
                except BaseException as exc:
                    _rollback_snapshots(snapshots, exc)
                    raise

                # On case-sensitive FS, remove differently-cased superseded collision after overwrite.
                for coll, new_target in ((native_collision, dest), (bess_collision, b_dest)):
                    if coll is not None and new_target is not None and coll.exists() and not _same_file_safe(coll, new_target):
                        try:
                            coll.unlink(missing_ok=True)
                        except OSError:
                            pass

                copied.append(record)

            return {
                "status": "synced",
                "workspace": str(ws_resolved),
                "copied_count": len(copied),
                "skipped_existing_count": len(skipped_existing),
                "copied": copied,
                "skipped_existing": skipped_existing,
            }
