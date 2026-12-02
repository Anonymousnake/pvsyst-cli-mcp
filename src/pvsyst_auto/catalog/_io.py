"""Low-level handle-bound file security, read/write locking, and crash-recovery journal for the catalog."""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import re
import shutil
import stat
import threading
import time
from typing import Any, Iterator

from pvsyst_auto.project.paths import atomic_replace, is_reparse_point, safe_filename

LOCK_FILENAME = ".catalog.lock"
SYNC_LOCK_FILENAME = ".catalog_sync.lock"
JOURNAL_FILENAME = ".catalog.journal.json"
TXN_BACKUP_DIR = ".catalog_txn"

_ALLOWED_LIVE_SUBDIRS: dict[str, str] = {
    "PVmodules": ".PAN",
    "Inverters": ".OND",
    "Batteries": ".BTR",
    "Provenance": ".json",
    "BessSystems": ".json",
}
_BACKUP_REL_RE = re.compile(r"^\.catalog_txn/bak_[0-9]+\.bin$")

_PROCESS_LOCKS_GUARD = threading.Lock()
_PROCESS_LOCKS: dict[str, threading.RLock] = {}
_THREAD_LOCK_DEPTH = threading.local()


def _lock_key(path: Path) -> str:
    raw = str(path.resolve())
    return raw.casefold() if os.name == "nt" else raw


def _get_process_lock(key: str) -> threading.RLock:
    with _PROCESS_LOCKS_GUARD:
        lock = _PROCESS_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PROCESS_LOCKS[key] = lock
        return lock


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


def _is_within_pinned(candidate: Path, pinned_root: Path) -> bool:
    if os.name == "nt":
        c_norm = os.path.normcase(str(candidate))
        r_norm = os.path.normcase(str(pinned_root))
        return c_norm == r_norm or c_norm.startswith(r_norm.rstrip("\\") + "\\")
    return candidate == pinned_root or pinned_root in candidate.parents


def assert_within_allowed_root(resolved_dir: Path, allowed_root: Path | None) -> None:
    """Enforce containment inside an already-pinned operator-approved root directory."""
    if allowed_root is None:
        return
    if not _is_within_pinned(resolved_dir, allowed_root):
        raise ValueError(f"Catalog path {resolved_dir} resolves outside approved root {allowed_root}")


def _win_kernel32():
    return ctypes.WinDLL("kernel32", use_last_error=True)


class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]


class _BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("dwFileAttributes", wintypes.DWORD),
        ("ftCreationTime", _FILETIME),
        ("ftLastAccessTime", _FILETIME),
        ("ftLastWriteTime", _FILETIME),
        ("dwVolumeSerialNumber", wintypes.DWORD),
        ("nFileSizeHigh", wintypes.DWORD),
        ("nFileSizeLow", wintypes.DWORD),
        ("nNumberOfLinks", wintypes.DWORD),
        ("nFileIndexHigh", wintypes.DWORD),
        ("nFileIndexLow", wintypes.DWORD),
    ]


class _OVERLAPPED(ctypes.Structure):
    _fields_ = [
        ("Internal", ctypes.c_size_t),
        ("InternalHigh", ctypes.c_size_t),
        ("Offset", wintypes.DWORD),
        ("OffsetHigh", wintypes.DWORD),
        ("hEvent", wintypes.HANDLE),
    ]


def _win_final_path(kernel32, handle) -> Path:
    get_final = kernel32.GetFinalPathNameByHandleW
    get_final.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    get_final.restype = wintypes.DWORD
    buf_len = 512
    while True:
        buf = ctypes.create_unicode_buffer(buf_len)
        needed = get_final(handle, buf, buf_len, 0)
        if needed == 0:
            raise ctypes.WinError(ctypes.get_last_error())
        if needed < buf_len:
            final_raw = buf.value
            break
        buf_len = needed + 1
    if final_raw.startswith("\\\\?\\UNC\\"):
        return Path("\\\\" + final_raw[8:])
    if final_raw.startswith("\\\\?\\"):
        return Path(final_raw[4:])
    return Path(final_raw)


def _win_open_handle(path: Path, access: int, creation: int, flags: int):
    kernel32 = _win_kernel32()
    create_file = kernel32.CreateFileW
    create_file.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    create_file.restype = wintypes.HANDLE
    invalid_handle = ctypes.c_void_p(-1).value
    handle = create_file(os.fspath(path), access, 0x00000007, None, creation, flags, None)
    if handle == invalid_handle:
        raise ctypes.WinError(ctypes.get_last_error())
    return kernel32, handle


def _win_close_handle(kernel32, handle) -> None:
    close_h = kernel32.CloseHandle
    close_h.argtypes = [wintypes.HANDLE]
    close_h.restype = wintypes.BOOL
    close_h(handle)


def _win_file_attributes(kernel32, handle) -> int:
    get_info = kernel32.GetFileInformationByHandle
    get_info.argtypes = [wintypes.HANDLE, ctypes.POINTER(_BY_HANDLE_FILE_INFORMATION)]
    get_info.restype = wintypes.BOOL
    info = _BY_HANDLE_FILE_INFORMATION()
    if not get_info(handle, ctypes.byref(info)):
        raise ctypes.WinError(ctypes.get_last_error())
    return int(info.dwFileAttributes)


def verify_dir_handle_contained(dir_path: Path, *, expected_dir: Path, allowed_root: Path | None = None) -> None:
    """Verify an existing directory handle is non-reparse, matches pinned expected_dir, and stays inside allowed_root."""
    if not dir_path.exists():
        return
    if os.name == "nt":
        # FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT
        kernel32, handle = _win_open_handle(dir_path, 0x00000080, 3, 0x02000000 | 0x00200000)
        try:
            attrs = _win_file_attributes(kernel32, handle)
            if attrs & 0x0400:
                raise ValueError(f"Directory cannot be a symlink or reparse point: {dir_path.name}")
            if not (attrs & 0x0010):
                raise ValueError(f"Expected directory, got non-directory: {dir_path.name}")
            final_p = _win_final_path(kernel32, handle)
            if os.path.normcase(str(final_p)) != os.path.normcase(str(expected_dir)):
                raise ValueError(f"Directory handle resolves outside expected path: {dir_path.name}")
            assert_within_allowed_root(final_p, allowed_root)
        finally:
            _win_close_handle(kernel32, handle)
    else:
        assert_no_reparse_ancestors(dir_path, label="Directory")
        resolved = dir_path.resolve()
        if resolved != expected_dir:
            raise ValueError(f"Directory resolves outside expected path: {dir_path.name}")
        assert_within_allowed_root(resolved, allowed_root)


def _windows_read_regular_anchored(path: Path, expected_parent: Path, allowed_root: Path | None = None) -> bytes:
    """Open `path` with FILE_FLAG_OPEN_REPARSE_POINT and verify against PINNED expected_parent & allowed_root."""
    import msvcrt

    kernel32, handle = _win_open_handle(path, 0x80000000, 3, 0x00200000 | 0x00000080)
    fd = -1
    try:
        attrs = _win_file_attributes(kernel32, handle)
        if attrs & 0x0400:
            raise ValueError(f"Refusing to read symlink or reparse point: {path.name}")
        if attrs & 0x0010:
            raise ValueError(f"Expected regular file, got directory: {path.name}")
        final_path = _win_final_path(kernel32, handle)
        # Compare strictly against ALREADY-pinned expected_parent (never re-resolving expected_parent).
        if os.path.normcase(str(final_path.parent)) != os.path.normcase(str(expected_parent)):
            raise ValueError(f"Opened handle resolves outside validated directory: {path.name}")
        if final_path.name.casefold() != path.name.casefold():
            raise ValueError(f"Opened handle filename mismatch: {path.name}")
        assert_within_allowed_root(final_path, allowed_root)

        fd = msvcrt.open_osfhandle(int(handle), os.O_RDONLY | os.O_BINARY)
        handle = None
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            return stream.read()
    finally:
        if fd >= 0:
            os.close(fd)
        elif handle is not None:
            _win_close_handle(kernel32, handle)


def _posix_read_regular_anchored(path: Path, expected_parent: Path, allowed_root: Path | None = None) -> bytes:
    """Open `path` on POSIX by walking directory FDs with O_DIRECTORY | O_NOFOLLOW."""
    assert_within_allowed_root(expected_parent, allowed_root)
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    parent_abs = Path(os.path.abspath(str(expected_parent)))
    parts = parent_abs.parts
    if not parts:
        raise ValueError("Invalid parent path")

    cur_fd = os.open(parts[0], dir_flags)
    try:
        for part in parts[1:]:
            nxt = os.open(part, dir_flags, dir_fd=cur_fd)
            os.close(cur_fd)
            cur_fd = nxt
        leaf_fd = os.open(path.name, file_flags, dir_fd=cur_fd)
        try:
            st = os.fstat(leaf_fd)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"Expected regular file, got non-regular entry: {path.name}")
            with os.fdopen(leaf_fd, "rb") as stream:
                leaf_fd = -1
                return stream.read()
        finally:
            if leaf_fd >= 0:
                os.close(leaf_fd)
    finally:
        os.close(cur_fd)


def read_regular_file_anchored(path: Path, expected_parent: Path, *, allowed_root: Path | None = None) -> bytes:
    """Handle-bound regular-file read rejecting symlinks, junctions, and directory swaps."""
    if is_reparse_point(path):
        raise ValueError(f"Refusing to read symlink or reparse point: {path.name}")
    if os.name == "nt":
        return _windows_read_regular_anchored(path, expected_parent, allowed_root=allowed_root)
    return _posix_read_regular_anchored(path, expected_parent, allowed_root=allowed_root)


def _win_lock_handle(lock_path: Path, *, exclusive: bool, timeout_s: float = 30.0) -> tuple[Any, Any]:
    """Acquire a Win32 LockFileEx shared (read-only) or exclusive (read-write) cross-process lock."""
    access = (0x80000000 | 0x40000000) if exclusive else 0x80000000  # GENERIC_READ [| GENERIC_WRITE]
    creation = 4 if exclusive else 3  # OPEN_ALWAYS vs OPEN_EXISTING
    kernel32, handle = _win_open_handle(lock_path, access, creation, 0x00200000 | 0x00000080)
    try:
        attrs = _win_file_attributes(kernel32, handle)
        if attrs & 0x0400 or attrs & 0x0010:
            raise ValueError(f"Lock file cannot be a symlink, reparse point, or directory: {lock_path.name}")
        lock_ex = kernel32.LockFileEx
        lock_ex.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
            wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_OVERLAPPED),
        ]
        lock_ex.restype = wintypes.BOOL
        flags = (0x00000002 if exclusive else 0) | 0x00000001  # [LOCKFILE_EXCLUSIVE_LOCK |] LOCKFILE_FAIL_IMMEDIATELY
        ov = _OVERLAPPED()
        deadline = time.monotonic() + timeout_s
        while True:
            if lock_ex(handle, flags, 0, 1, 0, ctypes.byref(ov)):
                return kernel32, handle
            err = ctypes.get_last_error()
            if err != 33:  # ERROR_LOCK_VIOLATION
                raise ctypes.WinError(err)
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting for lock: {lock_path}")
            time.sleep(0.015)
    except BaseException:
        _win_close_handle(kernel32, handle)
        raise


def _win_unlock_handle(kernel32, handle) -> None:
    try:
        unlock_ex = kernel32.UnlockFileEx
        unlock_ex.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_OVERLAPPED)]
        unlock_ex.restype = wintypes.BOOL
        ov = _OVERLAPPED()
        unlock_ex(handle, 0, 1, 0, ctypes.byref(ov))
    finally:
        _win_close_handle(kernel32, handle)


def _acquire_exclusive_lockfile(lock_path: Path, timeout_s: float = 30.0) -> Any:
    if is_reparse_point(lock_path):
        raise ValueError(f"Lock file cannot be a symlink or reparse point: {lock_path.name}")
    if os.name == "nt":
        return _win_lock_handle(lock_path, exclusive=True, timeout_s=timeout_s)
    import fcntl

    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(os.fspath(lock_path), flags, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        return fd
    except BaseException:
        os.close(fd)
        raise


def _release_exclusive_lockfile(token: Any) -> None:
    if os.name == "nt":
        kernel32, handle = token
        _win_unlock_handle(kernel32, handle)
        return
    import fcntl

    try:
        fcntl.flock(token, fcntl.LOCK_UN)
    finally:
        os.close(token)


def _acquire_shared_lockfile_if_exists(lock_path: Path) -> Any | None:
    """Acquire cross-process shared lock on an EXISTING lockfile without ever creating or writing it."""
    if not lock_path.exists():
        return None
    if is_reparse_point(lock_path):
        raise ValueError(f"Lock file cannot be a symlink or reparse point: {lock_path.name}")
    if os.name == "nt":
        try:
            return _win_lock_handle(lock_path, exclusive=False)
        except FileNotFoundError:
            return None
    import fcntl

    try:
        fd = os.open(os.fspath(lock_path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        return fd
    except BaseException:
        os.close(fd)
        raise


def _release_shared_lockfile(token: Any | None) -> None:
    if token is None:
        return
    if os.name == "nt":
        kernel32, handle = token
        _win_unlock_handle(kernel32, handle)
        return
    import fcntl

    try:
        fcntl.flock(token, fcntl.LOCK_UN)
    finally:
        os.close(token)


def _validate_live_relpath(root_dir: Path, relpath: Any) -> Path:
    """Strictly restrict journal live targets to catalog_index.json or allowed artifact subdirs."""
    if not isinstance(relpath, str) or not relpath or "\\" in relpath or relpath.startswith("/"):
        raise ValueError(f"Invalid journal live path: {relpath!r}")
    if relpath == "catalog_index.json":
        target = root_dir / "catalog_index.json"
        if is_reparse_point(target):
            raise ValueError("Journal target catalog_index.json cannot be a reparse point")
        resolved = target.resolve()
        if resolved.parent != root_dir or resolved.name != "catalog_index.json":
            raise ValueError("Journal target catalog_index.json resolves outside catalog root")
        return resolved
    parts = relpath.split("/")
    if len(parts) != 2 or parts[0] not in _ALLOWED_LIVE_SUBDIRS:
        raise ValueError(f"Journal live path outside catalog artifact write set: {relpath!r}")
    sub, fname = parts
    safe_filename(fname, _ALLOWED_LIVE_SUBDIRS[sub])
    sub_dir = root_dir / sub
    if is_reparse_point(sub_dir):
        raise ValueError(f"Journal target subdir cannot be a reparse point: {sub}")
    target = sub_dir / fname
    if is_reparse_point(target):
        raise ValueError(f"Journal target cannot be a reparse point: {relpath}")
    resolved = target.resolve()
    if resolved.parent != sub_dir.resolve() or resolved.name != fname:
        raise ValueError(f"Journal target resolves outside {sub!r}: {relpath}")
    return resolved


def _validate_backup_relpath(root_dir: Path, bak_relpath: Any) -> Path:
    """Strictly restrict journal backup sources to `.catalog_txn/bak_<digits>.bin`."""
    if not isinstance(bak_relpath, str) or not _BACKUP_REL_RE.fullmatch(bak_relpath):
        raise ValueError(f"Invalid journal backup path: {bak_relpath!r}")
    txn_dir = root_dir / TXN_BACKUP_DIR
    if is_reparse_point(txn_dir):
        raise ValueError("Catalog transaction backup dir cannot be a reparse point")
    fname = bak_relpath.split("/", 1)[1]
    bak = txn_dir / fname
    if is_reparse_point(bak):
        raise ValueError(f"Journal backup file cannot be a reparse point: {bak_relpath}")
    resolved = bak.resolve()
    if resolved.parent != txn_dir.resolve() or resolved.name != fname:
        raise ValueError(f"Journal backup resolves outside {TXN_BACKUP_DIR}: {bak_relpath}")
    return resolved


def write_journal(
    root_dir: Path,
    *,
    phase: str,
    backups: dict[str, str | None],
    superseded: list[str],
) -> Path:
    jpath = root_dir / JOURNAL_FILENAME
    if is_reparse_point(jpath):
        raise ValueError("Catalog journal cannot be a symlink or reparse point")
    payload = {"schema_version": 1, "phase": phase, "backups": backups, "superseded": superseded}
    encoded = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    atomic_replace(jpath, encoded)
    return jpath


def clear_journal(root_dir: Path) -> None:
    jpath = root_dir / JOURNAL_FILENAME
    txn_dir = root_dir / TXN_BACKUP_DIR
    if jpath.exists() and not is_reparse_point(jpath):
        jpath.unlink(missing_ok=True)
    if txn_dir.exists() and not is_reparse_point(txn_dir):
        shutil.rmtree(txn_dir, ignore_errors=True)


def stage_journal_backups(root_dir: Path, target_relpaths: list[str], *, allowed_root: Path | None = None) -> dict[str, str | None]:
    """Persist pre-transaction copies of live target files on disk before mutating them."""
    txn_dir = root_dir / TXN_BACKUP_DIR
    if is_reparse_point(txn_dir):
        raise ValueError("Catalog transaction directory cannot be a symlink or reparse point")
    if txn_dir.exists():
        shutil.rmtree(txn_dir)
    txn_dir.mkdir(parents=True, exist_ok=True)

    backups: dict[str, str | None] = {}
    for idx, rel in enumerate(target_relpaths):
        live = _validate_live_relpath(root_dir, rel)
        if live.exists():
            raw = read_regular_file_anchored(live, live.parent, allowed_root=allowed_root)
            bname = safe_filename(f"bak_{idx}.bin", ".bin")
            atomic_replace(txn_dir / bname, raw)
            backups[rel] = f"{TXN_BACKUP_DIR}/{bname}"
        else:
            backups[rel] = None
    return backups


def recover_journal_if_present(root_dir: Path, *, allow_write: bool, allowed_root: Path | None = None) -> None:
    """Strictly validate and recover an interrupted write transaction before exposing catalog state."""
    jpath = root_dir / JOURNAL_FILENAME
    if not jpath.exists():
        return
    if is_reparse_point(jpath):
        raise ValueError("Catalog journal cannot be a symlink or reparse point")
    if not allow_write:
        raise RuntimeError(
            "Interrupted catalog write transaction (.catalog.journal.json) detected on read-only catalog; "
            "open with write access to recover automatically"
        )
    data = json.loads(read_regular_file_anchored(jpath, root_dir, allowed_root=allowed_root).decode("utf-8"))
    if (
        not isinstance(data, dict)
        or set(data.keys()) != {"schema_version", "phase", "backups", "superseded"}
        or data.get("schema_version") != 1
        or data.get("phase") not in ("writing", "committed")
        or not isinstance(data.get("backups"), dict)
        or not isinstance(data.get("superseded"), list)
    ):
        raise ValueError("Corrupted or untrusted catalog journal schema")

    # Validate ALL targets and backup sources BEFORE mutating anything on disk.
    validated_backups: list[tuple[Path, Path | None]] = []
    for rel, bak_rel in data["backups"].items():
        live_p = _validate_live_relpath(root_dir, rel)
        bak_p = None if bak_rel is None else _validate_backup_relpath(root_dir, bak_rel)
        if bak_p is not None and not bak_p.is_file():
            raise RuntimeError(f"Missing journal backup for {rel}: {bak_rel}")
        validated_backups.append((live_p, bak_p))
    validated_superseded: list[tuple[str, Path]] = []
    for rel in data["superseded"]:
        validated_superseded.append((rel, _validate_live_relpath(root_dir, rel)))

    if data["phase"] == "writing":
        for live_p, bak_p in reversed(validated_backups):
            if bak_p is None:
                live_p.unlink(missing_ok=True)
            else:
                live_p.parent.mkdir(parents=True, exist_ok=True)
                atomic_replace(live_p, read_regular_file_anchored(bak_p, bak_p.parent, allowed_root=allowed_root))
    else:
        idx_path = root_dir / "catalog_index.json"
        exact_refs: set[str] = set()
        if idx_path.exists():
            idx_data = json.loads(read_regular_file_anchored(idx_path, root_dir, allowed_root=allowed_root).decode("utf-8"))
            for entry in (idx_data.get("components") or {}).values():
                for rk in ("native_relpath", "provenance_relpath", "bess_spec_relpath"):
                    rv = entry.get(rk)
                    if isinstance(rv, str):
                        exact_refs.add(rv if os.name != "nt" else rv.casefold())
        for rel, old_p in validated_superseded:
            key = rel if os.name != "nt" else rel.casefold()
            if key not in exact_refs:
                old_p.unlink(missing_ok=True)
    clear_journal(root_dir)


@contextmanager
def catalog_read_lock(root: Path, *, allowed_root: Path | None = None) -> Iterator[Path]:
    """Cross-process shared read lock (zero file creation on read-only dirs; deadlock-free recovery)."""
    assert_no_reparse_ancestors(root, label="Catalog root")
    if root.exists() and not root.is_dir():
        raise ValueError(f"Catalog root is not a directory: {root}")
    resolved_root = root.resolve()
    assert_within_allowed_root(resolved_root, allowed_root)

    key = _lock_key(resolved_root)
    proc_lock = _get_process_lock(key)
    with proc_lock:
        sh_token: Any | None = None
        try:
            if resolved_root.exists():
                for _attempt in range(2):
                    sh_token = _acquire_shared_lockfile_if_exists(resolved_root / LOCK_FILENAME)
                    jpath = resolved_root / JOURNAL_FILENAME
                    if not jpath.exists():
                        break
                    # Release shared lock BEFORE acquiring exclusive write lock to avoid self-deadlock.
                    _release_shared_lockfile(sh_token)
                    sh_token = None
                    if os.access(resolved_root, os.W_OK):
                        with catalog_write_lock(resolved_root, create=False, allowed_root=allowed_root):
                            pass
                    else:
                        recover_journal_if_present(resolved_root, allow_write=False, allowed_root=allowed_root)
            yield resolved_root
        finally:
            _release_shared_lockfile(sh_token)


@contextmanager
def catalog_write_lock(root: Path, *, create: bool = True, allowed_root: Path | None = None) -> Iterator[Path]:
    """Exclusive cross-process + in-process lock with automatic journal crash recovery."""
    assert_no_reparse_ancestors(root, label="Catalog root")
    if root.exists() and not root.is_dir():
        raise ValueError(f"Catalog root is not a directory: {root}")
    resolved_check = root.resolve()
    assert_within_allowed_root(resolved_check, allowed_root)
    if create:
        root.mkdir(parents=True, exist_ok=True)
    resolved_root = root.resolve()
    assert_within_allowed_root(resolved_root, allowed_root)
    if resolved_root.exists():
        verify_dir_handle_contained(resolved_root, expected_dir=resolved_root, allowed_root=allowed_root)

    key = _lock_key(resolved_root)
    proc_lock = _get_process_lock(key)
    depths: dict[str, int] = getattr(_THREAD_LOCK_DEPTH, "depths", None)
    if depths is None:
        depths = {}
        _THREAD_LOCK_DEPTH.depths = depths

    with proc_lock:
        depth = depths.get(key, 0)
        depths[key] = depth + 1
        os_token: Any | None = None
        try:
            if depth == 0 and resolved_root.exists():
                os_token = _acquire_exclusive_lockfile(resolved_root / LOCK_FILENAME)
                recover_journal_if_present(resolved_root, allow_write=True, allowed_root=allowed_root)
            yield resolved_root
        finally:
            try:
                if os_token is not None:
                    _release_exclusive_lockfile(os_token)
            finally:
                new_depth = depths.get(key, 1) - 1
                if new_depth <= 0:
                    depths.pop(key, None)
                else:
                    depths[key] = new_depth


@contextmanager
def workspace_sync_lock(workspace_resolved: Path) -> Iterator[None]:
    """Cross-process exclusive lock on a target PVsyst workspace during catalog sync."""
    compos = workspace_resolved / "ComposPV"
    if is_reparse_point(compos):
        raise ValueError("Workspace ComposPV directory cannot be a symlink or reparse point")
    compos.mkdir(parents=True, exist_ok=True)
    key = "ws_sync:" + _lock_key(workspace_resolved)
    proc_lock = _get_process_lock(key)
    with proc_lock:
        os_token = _acquire_exclusive_lockfile(compos / SYNC_LOCK_FILENAME)
        try:
            yield
        finally:
            _release_exclusive_lockfile(os_token)
