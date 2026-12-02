"""Low-level handle-bound file security, read/write locking, and crash-recovery journal for the catalog."""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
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


def assert_within_allowed_root(resolved_dir: Path, allowed_root: Path | None) -> None:
    """Enforce containment inside an operator-approved root directory."""
    if allowed_root is None:
        return
    assert_no_reparse_ancestors(allowed_root, label="Approved catalog root")
    approved = allowed_root.resolve()
    if resolved_dir != approved and approved not in resolved_dir.parents:
        raise ValueError(f"Catalog path {resolved_dir} resolves outside approved root {approved}")


def _windows_read_regular_anchored(path: Path, expected_parent: Path) -> bytes:
    """Open `path` on Windows with FILE_FLAG_OPEN_REPARSE_POINT and verify the opened handle itself."""
    import msvcrt

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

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

    create_file = kernel32.CreateFileW
    create_file.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    create_file.restype = wintypes.HANDLE

    get_info = kernel32.GetFileInformationByHandle
    get_info.argtypes = [wintypes.HANDLE, ctypes.POINTER(_BY_HANDLE_FILE_INFORMATION)]
    get_info.restype = wintypes.BOOL

    get_final = kernel32.GetFinalPathNameByHandleW
    get_final.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    get_final.restype = wintypes.DWORD

    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL

    invalid_handle = ctypes.c_void_p(-1).value
    handle = create_file(
        os.fspath(path),
        0x80000000,  # GENERIC_READ
        0x00000007,  # FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE
        None,
        3,           # OPEN_EXISTING
        0x00200000 | 0x00000080,  # FILE_FLAG_OPEN_REPARSE_POINT | FILE_ATTRIBUTE_NORMAL
        None,
    )
    if handle == invalid_handle:
        raise ctypes.WinError(ctypes.get_last_error())

    fd = -1
    try:
        info = _BY_HANDLE_FILE_INFORMATION()
        if not get_info(handle, ctypes.byref(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        if info.dwFileAttributes & 0x0400:  # FILE_ATTRIBUTE_REPARSE_POINT
            raise ValueError(f"Refusing to read symlink or reparse point: {path.name}")
        if info.dwFileAttributes & 0x0010:  # FILE_ATTRIBUTE_DIRECTORY
            raise ValueError(f"Expected regular file, got directory: {path.name}")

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
            final_norm = "\\\\" + final_raw[8:]
        elif final_raw.startswith("\\\\?\\"):
            final_norm = final_raw[4:]
        else:
            final_norm = final_raw

        final_path = Path(final_norm)
        exp_parent = expected_parent.resolve()
        if os.path.normcase(str(final_path.parent)) != os.path.normcase(str(exp_parent)):
            raise ValueError(f"Opened handle resolves outside validated directory: {path.name}")
        if final_path.name.casefold() != path.name.casefold():
            raise ValueError(f"Opened handle filename mismatch: {path.name}")

        fd = msvcrt.open_osfhandle(int(handle), os.O_RDONLY | os.O_BINARY)
        handle = None  # ownership transferred to fd
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            return stream.read()
    finally:
        if fd >= 0:
            os.close(fd)
        elif handle is not None and handle != invalid_handle:
            close_handle(handle)


def _posix_read_regular_anchored(path: Path, expected_parent: Path) -> bytes:
    """Open `path` on POSIX by walking directory FDs with O_DIRECTORY | O_NOFOLLOW."""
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


def read_regular_file_anchored(path: Path, expected_parent: Path) -> bytes:
    """Handle-bound regular-file read rejecting symlinks, junctions, and directory swaps."""
    if is_reparse_point(path):
        raise ValueError(f"Refusing to read symlink or reparse point: {path.name}")
    if os.name == "nt":
        return _windows_read_regular_anchored(path, expected_parent)
    return _posix_read_regular_anchored(path, expected_parent)


def _acquire_exclusive_lockfile(lock_path: Path, timeout_s: float = 30.0) -> int:
    if is_reparse_point(lock_path):
        raise ValueError(f"Lock file cannot be a symlink or reparse point: {lock_path.name}")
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
                        raise TimeoutError(f"Timed out waiting for lock: {lock_path}")
                    time.sleep(0.02)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
        return fd
    except BaseException:
        os.close(fd)
        raise


def _release_exclusive_lockfile(fd: int) -> None:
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


def _safe_journal_relpath(root_dir: Path, relpath: str) -> Path:
    if not isinstance(relpath, str) or not relpath or "\\" in relpath or relpath.startswith("/"):
        raise ValueError(f"Invalid journal path: {relpath!r}")
    parts = relpath.split("/")
    if any(p in ("", ".", "..") for p in parts) or len(parts) > 2:
        raise ValueError(f"Invalid journal relative path: {relpath!r}")
    target = root_dir.joinpath(*parts)
    if is_reparse_point(target):
        raise ValueError(f"Journal target cannot be a symlink or reparse point: {relpath}")
    resolved = target.resolve()
    if resolved != root_dir and root_dir not in resolved.parents:
        raise ValueError(f"Journal target resolves outside catalog root: {relpath}")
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


def stage_journal_backups(root_dir: Path, target_relpaths: list[str]) -> dict[str, str | None]:
    """Persist pre-transaction copies of live target files on disk before mutating them."""
    txn_dir = root_dir / TXN_BACKUP_DIR
    if is_reparse_point(txn_dir):
        raise ValueError("Catalog transaction directory cannot be a symlink or reparse point")
    if txn_dir.exists():
        shutil.rmtree(txn_dir)
    txn_dir.mkdir(parents=True, exist_ok=True)

    backups: dict[str, str | None] = {}
    for idx, rel in enumerate(target_relpaths):
        live = _safe_journal_relpath(root_dir, rel)
        if live.exists():
            raw = read_regular_file_anchored(live, live.parent)
            bname = safe_filename(f"bak_{idx}.bin", ".bin")
            atomic_replace(txn_dir / bname, raw)
            backups[rel] = f"{TXN_BACKUP_DIR}/{bname}"
        else:
            backups[rel] = None
    return backups


def recover_journal_if_present(root_dir: Path, *, allow_write: bool) -> None:
    """Recover an interrupted write transaction before exposing catalog state."""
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
    data = json.loads(read_regular_file_anchored(jpath, root_dir).decode("utf-8"))
    if not isinstance(data, dict) or data.get("phase") not in ("writing", "committed"):
        raise ValueError("Corrupted catalog journal")
    phase = data["phase"]
    if phase == "writing":
        backups = data.get("backups") or {}
        for rel, bak_rel in reversed(list(backups.items())):
            live = _safe_journal_relpath(root_dir, rel)
            if bak_rel is None:
                live.unlink(missing_ok=True)
            else:
                bak = _safe_journal_relpath(root_dir, bak_rel)
                if not bak.exists():
                    raise RuntimeError(f"Missing journal backup for {rel}: {bak_rel}")
                live.parent.mkdir(parents=True, exist_ok=True)
                atomic_replace(live, read_regular_file_anchored(bak, bak.parent))
    elif phase == "committed":
        idx_path = root_dir / "catalog_index.json"
        still_ref: set[str] = set()
        if idx_path.exists():
            idx_data = json.loads(read_regular_file_anchored(idx_path, root_dir).decode("utf-8"))
            for entry in (idx_data.get("components") or {}).values():
                for rk in ("native_relpath", "provenance_relpath", "bess_spec_relpath"):
                    rv = entry.get(rk)
                    if isinstance(rv, str):
                        still_ref.add(rv.casefold())
        for rel in data.get("superseded") or []:
            if isinstance(rel, str) and rel.casefold() not in still_ref:
                old_p = _safe_journal_relpath(root_dir, rel)
                old_p.unlink(missing_ok=True)
    clear_journal(root_dir)


@contextmanager
def catalog_read_lock(root: Path, *, allowed_root: Path | None = None) -> Iterator[Path]:
    """Read-only lock that NEVER creates `.catalog.lock` or requires directory write access."""
    assert_no_reparse_ancestors(root, label="Catalog root")
    if root.exists() and not root.is_dir():
        raise ValueError(f"Catalog root is not a directory: {root}")
    resolved_root = root.resolve()
    assert_within_allowed_root(resolved_root, allowed_root)

    key = _lock_key(resolved_root)
    proc_lock = _get_process_lock(key)
    with proc_lock:
        sh_fd: int | None = None
        try:
            if resolved_root.exists():
                if os.name != "nt":
                    lock_p = resolved_root / LOCK_FILENAME
                    if lock_p.exists() and not is_reparse_point(lock_p):
                        import fcntl

                        sh_fd = os.open(os.fspath(lock_p), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
                        fcntl.flock(sh_fd, fcntl.LOCK_SH)
                jpath = resolved_root / JOURNAL_FILENAME
                if jpath.exists():
                    # Try recovering if writable; otherwise raise clear read-only recovery error.
                    writable = os.access(resolved_root, os.W_OK)
                    if writable:
                        with catalog_write_lock(resolved_root, create=False, allowed_root=allowed_root):
                            pass
                    else:
                        recover_journal_if_present(resolved_root, allow_write=False)
            yield resolved_root
        finally:
            if sh_fd is not None:
                try:
                    import fcntl

                    fcntl.flock(sh_fd, fcntl.LOCK_UN)
                finally:
                    os.close(sh_fd)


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

    key = _lock_key(resolved_root)
    proc_lock = _get_process_lock(key)
    depths: dict[str, int] = getattr(_THREAD_LOCK_DEPTH, "depths", None)
    if depths is None:
        depths = {}
        _THREAD_LOCK_DEPTH.depths = depths

    with proc_lock:
        depth = depths.get(key, 0)
        depths[key] = depth + 1
        os_fd: int | None = None
        try:
            if depth == 0 and resolved_root.exists():
                os_fd = _acquire_exclusive_lockfile(resolved_root / LOCK_FILENAME)
                recover_journal_if_present(resolved_root, allow_write=True)
            yield resolved_root
        finally:
            try:
                if os_fd is not None:
                    _release_exclusive_lockfile(os_fd)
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
        os_fd = _acquire_exclusive_lockfile(compos / SYNC_LOCK_FILENAME)
        try:
            yield
        finally:
            _release_exclusive_lockfile(os_fd)
