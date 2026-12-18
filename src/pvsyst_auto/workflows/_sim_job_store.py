"""Workspace-local registration, active ownership and atomic simulation job records.

Only registry metadata is protected by this lock. Neither the caller's business
lock nor a native launch/profile lock may be held on behalf of a worker here.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import errno
import json
import logging
import os
from pathlib import Path
import re
import stat
import threading
import time
from uuid import uuid4

from pvsyst_auto.contracts.jobs import ACTIVE_JOB_STATUSES, TERMINAL_JOB_STATUSES
from pvsyst_auto.project.paths import atomic_replace, is_reparse_point, safe_filename


ACTIVE = ACTIVE_JOB_STATUSES
_TERMINAL = TERMINAL_JOB_STATUSES
_INSTANCE = uuid4().hex
_LIVE: dict[tuple[Path, str], threading.Thread] = {}
_JOB_DIR = ".pvsyst_mcp_jobs"


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def workspace_root(workspace: Path) -> Path:
    root = Path(workspace).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Expected a workspace directory")
    return root


def validate_id(job_id: str) -> None:
    if not isinstance(job_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", job_id):
        raise ValueError("Invalid job_id; use only ASCII letters, digits, '-' and '_'")
    try:
        safe_filename(job_id, "")
    except ValueError:
        raise ValueError("Invalid job_id") from None


def _direct(parent: Path, name: str, *, file: bool = False) -> Path:
    """Registry entries must never redirect a reader or an atomic writer."""
    path = parent / name
    if is_reparse_point(path) or path.resolve() != path:
        raise ValueError("Unsafe background job storage path")
    if file:
        try:
            info = path.lstat()
        except FileNotFoundError:
            return path
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Unsafe background job storage file")
    return path


@contextmanager
def _registration_lock(folder: Path):
    # A permanent inode + kernel-owned lock avoids stale-file deletion races.
    # Locking one byte beyond EOF is supported by Windows. Closing releases
    # the lock on either platform, including when the owning process exits.
    path = _direct(folder, ".registry.lock", file=True)
    with path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt

            deadline = time.monotonic() + 10
            while True:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Background job registry is busy") from exc
                    time.sleep(0.005)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _pid_start_ns(pid: int) -> int | None:
    """Best-effort process birth time, independent of this server instance."""
    if os.name != "nt":
        try:
            # comm may contain spaces or ')' characters. Field 22 is starttime.
            ticks = int(Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[1].split()[19])
            boot = next(int(line.split()[1]) for line in Path("/proc/stat").read_bytes().splitlines()
                        if line.startswith(b"btime "))
            return boot * 10**9 + ticks * 10**9 // os.sysconf("SC_CLK_TCK")
        except (OSError, ValueError, IndexError, StopIteration, AttributeError, ZeroDivisionError):
            return None

    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetProcessTimes.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(wintypes.FILETIME),) * 4
    kernel.GetProcessTimes.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        if not kernel.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            return None
        start = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
        return (start - 116444736000000000) * 100  # FILETIME to Unix nanoseconds
    finally:
        kernel.CloseHandle(handle)


def _pid_alive(pid: int, expected_start: int | None = None) -> bool:
    """Only declare an owner dead on positive evidence; never signal Windows."""
    if type(pid) is not int or pid < 1 or pid > 0xFFFFFFFF:
        return False
    if expected_start is not None:
        actual = _pid_start_ns(pid)
        if actual is not None and actual != expected_start:
            return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except (ProcessLookupError, OverflowError):
            return False
        except PermissionError:
            pass
        return True

    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER: no such PID
    try:
        return kernel.WaitForSingleObject(handle, 0) != 0  # WAIT_OBJECT_0: exited
    finally:
        kernel.CloseHandle(handle)


class JobStore:
    """Call the record methods inside locked(); run business code outside it."""

    def __init__(self, workspace: Path):
        self.workspace = workspace_root(workspace)
        self.folder = self.workspace / _JOB_DIR

    @contextmanager
    def locked(self, *, create: bool = False):
        _direct(self.workspace, _JOB_DIR)
        if create:
            self.folder.mkdir(mode=0o700, exist_ok=True)
        if not self.folder.is_dir():
            raise ValueError("Unknown job_id in this workspace")
        with _registration_lock(_direct(self.workspace, _JOB_DIR)):
            yield

    def _path(self, job_id: str) -> Path:
        validate_id(job_id)
        directory = _direct(_direct(self.workspace, _JOB_DIR), job_id)
        return _direct(directory, "job.json", file=True)

    def save(self, record: dict) -> None:
        path = self._path(record["job_id"])
        data = json.dumps(record, allow_nan=False, ensure_ascii=True, separators=(",", ":"))
        atomic_replace(path, (data + "\n").encode("ascii"))

    def register(self, *, job_id: str, tool_name: str, key: str, targets: list[str],
                 worker: threading.Thread, family_prefixes: tuple[str, ...] | list[str] = ()) -> dict:
        record = {
            "job_id": job_id, "tool_name": tool_name, "job_status": "queued",
            "pid": os.getpid(), "started_by_instance": _INSTANCE,
            "pid_start_ns": _pid_start_ns(os.getpid()),
            "dedup_key": key, "output_targets": targets, "created_at": now(),
        }
        if family_prefixes:
            record["family_prefixes"] = list(family_prefixes)
        self._path(job_id).parent.mkdir(mode=0o700)
        self.save(record)
        owner = (self.workspace, job_id)
        _LIVE[owner] = worker
        try:
            worker.start()
        except BaseException:
            _LIVE.pop(owner, None)
            self.save({**record, "job_status": "failed", "finished_at": now(),
                       "error": "Unable to start background worker"})
            raise
        return record

    def read(self, job_id: str, *, tool_name: str | None = None) -> dict:
        try:
            record = json.loads(self._path(job_id).read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise ValueError(f"Unknown job_id {job_id} in this workspace") from None
        except (json.JSONDecodeError, UnicodeError, RecursionError):
            raise ValueError(f"Unreadable background job {job_id}; inspect its record") from None
        if (not isinstance(record, dict) or record.get("job_id") != job_id
                or not isinstance(record.get("job_status"), str)
                or record["job_status"] not in ACTIVE | _TERMINAL
                or not isinstance(record.get("tool_name"), str)):
            raise ValueError(f"Invalid background job record for {job_id}")
        if tool_name is not None and record.get("tool_name") != tool_name:
            raise ValueError(f"job_id {job_id} belongs to a different tool")
        if record["job_status"] in ACTIVE:
            pid = record.get("pid")
            alive = _pid_alive(pid, record.get("pid_start_ns"))
            if alive and pid == os.getpid():
                worker = _LIVE.get((self.workspace, job_id))
                alive = (record.get("started_by_instance") == _INSTANCE
                         and worker is not None and worker.is_alive())
            if not alive:
                record.update(job_status="needs_attention", finished_at=now(),
                              error="Worker no longer running. Inspect outputs and checkpoints "
                                    "before an explicit retry. This job will not auto-resume.")
                self.save(record)
        if record["job_status"] in ACTIVE and (
                not isinstance(record.get("output_targets"), list)
                or not all(isinstance(path, str) for path in record["output_targets"])
                or ("family_prefixes" in record and (
                    not isinstance(record["family_prefixes"], list)
                    or not all(isinstance(path, str) and path for path in record["family_prefixes"])))):
            raise ValueError(f"Invalid background job targets for {job_id}")
        return record

    def active(self) -> list[dict]:
        records = []
        for entry in self.folder.iterdir():
            if entry.name == ".registry.lock":
                continue
            try:
                record = self.read(entry.name)
            except (OSError, ValueError, RuntimeError):
                # Do not discard known live reservations when storage fails.
                worker = _LIVE.get((self.workspace, entry.name))
                if worker is not None and worker.is_alive():
                    raise
                logging.getLogger(__name__).warning("Skipping unreadable job entry %r", entry.name)
                continue
            if record["job_status"] in ACTIVE:
                records.append(record)
        return records

    def start(self, job_id: str) -> bool:
        with self.locked():
            record = self.read(job_id)
            if record["job_status"] != "queued":
                return False
            self.save({**record, "job_status": "running", "started_at": now()})
            return True

    def finish(self, job_id: str, outcome: dict) -> None:
        with self.locked():
            record = self.read(job_id)
            if record["job_status"] in ACTIVE:
                self.save({**record, **outcome, "finished_at": now()})

    def detach(self, job_id: str) -> None:
        _LIVE.pop((self.workspace, job_id), None)
