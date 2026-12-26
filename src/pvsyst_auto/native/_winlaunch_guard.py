"""Pure Windows profile/recovery and process-guard helpers for the native launcher."""
from __future__ import annotations
import codecs
import ctypes
import hashlib
import math
import os
import re
import stat
import sys
import threading
import time
import uuid
import warnings
from contextlib import contextmanager
from pathlib import Path
from ctypes import wintypes
from contextvars import ContextVar
from types import MappingProxyType
from typing import NamedTuple
from pvsyst_auto.project.paths import publish_new, stage


def _wl(name: str, default):
    mod = sys.modules.get("pvsyst_auto.native._winlaunch")
    return getattr(mod, name, default) if mod is not None else default

_SUPPORTED = {(8, 1, 6, 49278), (8, 1, 7, 49382)}
_LOCK_TIMEOUT_MS = 3_600_000
_queue = ContextVar("native_launch_queue", default=None)


class _QueuePolicy(NamedTuple):
    timeout_s: float
    cancel_event: object
    poll_interval_s: float = 0.2


class LaunchQueue:
    """Shared policy; attempts own all mutable wait and cancellation state."""

    def __init__(self, timeout=None, cancel_event=None):
        if timeout is None:
            lock_ms = _wl("_LOCK_TIMEOUT_MS", _LOCK_TIMEOUT_MS)
            timeout = float(os.getenv("PVSYST_CLI_QUEUE_TIMEOUT", lock_ms / 1000))
        if isinstance(timeout, bool) or not math.isfinite(timeout) or not 0 <= timeout <= 86400:
            raise ValueError("queue_timeout must be finite seconds in 0..86400")
        self.policy = _QueuePolicy(timeout, cancel_event)
        self._local = threading.local()
        self._latest = self.new_attempt().snapshot()

    def new_attempt(self):
        return _LaunchAttempt(self)

    def publish(self, attempt):
        self._local.last = self._latest = attempt.snapshot()

    def snapshot(self):
        current = _queue.get()
        if current is not None and current.owner is self:
            return current.snapshot()
        return getattr(self._local, "last", self._latest)

    @property
    def timeout(self):
        return self.policy.timeout_s

    @property
    def status(self):
        return self.snapshot()["status"]

    @property
    def wait_seconds(self):
        return self.snapshot()["wait_seconds"]

    @property
    def protection(self):
        return self.snapshot()["protection"]

    @contextmanager
    def activate(self, attempt=None):
        attempt = attempt or self.new_attempt()
        token = _queue.set(attempt)
        attempt.status = "checking"
        try:
            attempt.check_cancel("workspace")
            yield attempt
        except BaseException:
            if attempt.status not in ("queue_timeout", "cancelled"):
                attempt.status = "failed"
            raise
        else:
            attempt.status = "finished"
        finally:
            _queue.reset(token)
            self.publish(attempt)


class _LaunchAttempt:
    def __init__(self, owner):
        self.owner = owner
        self.attempt_id = uuid.uuid4().hex
        self.selection = None
        self.status = "idle"
        self.wait_seconds = 0.0
        self.protection = "unchecked"

    def snapshot(self):
        return MappingProxyType(dict(attempt_id=self.attempt_id, timestamp_ns=time.time_ns(),
                                     status=self.status, wait_seconds=self.wait_seconds,
                                     protection=self.protection, timeout_s=self.owner.timeout))

    def check_cancel(self, name=None):
        cancel = self.owner.policy.cancel_event
        if cancel is not None and cancel.is_set():
            self.status = "cancelled"
            if name is None:
                raise WorkspaceSettingsError("Cancelled during PVsystCLI execution")
            raise WorkspaceSettingsError(f"Cancelled while waiting for the PVsystCLI {name} lock")

    def acquire(self, wait, handle):
        def attempt(seconds):
            result = wait(handle, math.ceil(seconds * 1000))
            if result not in (0, 0x80, 0x102):
                raise WorkspaceSettingsError("Could not acquire the PVsystCLI workspace settings lock")
            return result != 0x102

        self.wait_for(attempt, "workspace settings")

    def wait_for(self, attempt, name: str):
        """Share one wait budget. Caller rechecks cancellation inside its release guard."""
        started = time.monotonic()
        elapsed = self.wait_seconds
        policy = self.owner.policy
        self.status = "waiting"
        while True:
            self.check_cancel(name)
            remaining = policy.timeout_s - self.wait_seconds
            acquired = attempt(max(0.0, min(policy.poll_interval_s, remaining)))
            self.wait_seconds = elapsed + (time.monotonic() - started)
            if acquired:
                self.status = "acquired"
                return
            self.check_cancel(name)
            if self.wait_seconds >= policy.timeout_s:
                self.status = "queue_timeout"
                raise WorkspaceSettingsError(
                    f"Timed out waiting for the PVsystCLI {name} lock after {policy.timeout_s:g}s. No process started.")

_SECTIONS = {"system": "System", "recentworkspaces": "RecentWorkspaces", "working": "Working", "last used": "Last used"}
_FIELDS = {
    "system": re.compile(r"^[ \t]*DataPath[ \t]*=", re.ASCII | re.IGNORECASE),
    "working": re.compile(r"^[ \t]*Project[ \t]*=", re.ASCII | re.IGNORECASE),
    "last used": re.compile(r"^[ \t]*Region[ \t]*=", re.ASCII | re.IGNORECASE),
    "recentworkspaces": re.compile(r"^[ \t]*Workspace[0-9]+[ \t]*=", re.ASCII | re.IGNORECASE),
}
_HEADER = re.compile(r"^[ \t]*\[([^\]\r\n]+)\]")
_LINES = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+")
_EOL = re.compile(r"\r\n|\r|\n")


class WorkspaceSettingsError(OSError):
    """Could not safely guard or restore the native workspace settings."""


class NativeProcessNotStopped(WorkspaceSettingsError):
    """Native process exit could not be confirmed during cleanup."""


def _file_version(executable: Path) -> tuple[int, int, int, int] | None:
    version = ctypes.WinDLL("version", use_last_error=True)
    size_of, read, query = version.GetFileVersionInfoSizeW, version.GetFileVersionInfoW, version.VerQueryValueW
    size_of.argtypes, size_of.restype = (wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)), wintypes.DWORD
    read.argtypes, read.restype = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p), wintypes.BOOL
    query.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.UINT))
    query.restype = wintypes.BOOL
    path = str(executable)
    size = size_of(path, None)
    if not size:
        return None
    data, pointer, length = ctypes.create_string_buffer(size), ctypes.c_void_p(), wintypes.UINT()
    if not read(path, 0, size, data):
        raise WorkspaceSettingsError("Could not read the PVsystCLI file-version resource")
    if not query(data, "\\", ctypes.byref(pointer), ctypes.byref(length)) or length.value < 13 * ctypes.sizeof(wintypes.DWORD):
        return None
    fixed = ctypes.cast(pointer, ctypes.POINTER(wintypes.DWORD))
    if fixed[0] != 0xFEEF04BD:
        return None
    return fixed[2] >> 16, fixed[2] & 0xFFFF, fixed[3] >> 16, fixed[3] & 0xFFFF


def _is_supported(executable: Path) -> bool:
    return os.name == "nt" and executable.name.casefold() == "pvsystcli.exe" and _file_version(executable) in _SUPPORTED


def _profile_directory() -> Path:
    get_folder = ctypes.WinDLL("shell32").SHGetFolderPathW
    get_folder.argtypes = (wintypes.HWND, ctypes.c_int, wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR)
    get_folder.restype = ctypes.c_long
    folder = ctypes.create_unicode_buffer(260)
    if get_folder(None, 0x1C, None, 0, folder) != 0 or not Path(folder.value).is_absolute():
        raise WorkspaceSettingsError("Could not locate the current Windows user's Local AppData")
    return Path(folder.value) / "PVsystCLI" / "8.1" / "Admin"


def _profile_ini() -> Path:
    return _profile_directory() / "PVsystCLI.ini"


def _profile_key(path: Path) -> str:
    canonical = os.path.normcase(path.parent.resolve() / path.name)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@contextmanager
def _profile_lock(path: Path):
    identity = _profile_key(path)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create, wait = kernel.CreateMutexW, kernel.WaitForSingleObject
    create.argtypes, create.restype = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR), wintypes.HANDLE
    wait.argtypes, wait.restype = (wintypes.HANDLE, wintypes.DWORD), wintypes.DWORD
    release, close = kernel.ReleaseMutex, kernel.CloseHandle
    release.argtypes = close.argtypes = (wintypes.HANDLE,)
    release.restype = close.restype = wintypes.BOOL
    handle = create(None, False, f"Global\\pvsyst_auto_workspace_{identity}")
    if not handle:
        raise WorkspaceSettingsError("Could not open the PVsystCLI workspace settings lock")
    try:
        policy = _queue.get() or LaunchQueue().new_attempt()
        policy.acquire(wait, handle)
        try:
            policy.check_cancel("workspace settings")
            yield
        finally:
            release(handle)
    finally:
        close(handle)


def _read_ini(path: Path) -> bytes | None:
    try:
        for part in (*reversed(path.parents[:3]), path):
            if getattr(part.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise WorkspaceSettingsError("Refusing a linked PVsystCLI workspace settings path")
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _decode(raw: bytes) -> tuple[bytes, str, str, str]:
    for bom, encoding in ((codecs.BOM_UTF16_LE, "utf-16-le"), (codecs.BOM_UTF16_BE, "utf-16-be")):
        if raw.startswith(bom):
            errors = "surrogatepass"
            break
    else:
        bom = codecs.BOM_UTF8 if raw.startswith(codecs.BOM_UTF8) else b""
        encoding, errors = "utf-8", "surrogateescape"
    text = raw[len(bom):].decode(encoding, errors=errors)
    if "\0" in text:
        raise WorkspaceSettingsError("Unsupported PVsystCLI INI encoding")
    return bom, encoding, errors, text


def _sections(text: str):
    lines = _LINES.findall(text)
    start, name, seen = 0, "", set()
    for index, line in enumerate(lines):
        if header := _HEADER.match(line):
            yield name, lines[start:index]
            start, name = index, header[1].strip().lower()
            if name in _FIELDS:
                if name in seen:
                    raise WorkspaceSettingsError("Duplicate PVsystCLI workspace settings section")
                seen.add(name)
    yield name, lines[start:]


def _snapshot(raw: bytes | None):
    bom, encoding, errors, text = _decode(raw or b"")
    fields = {name: [line for line in lines[1:] if _FIELDS[name].match(line)]
              for name, lines in _sections(text) if name in _FIELDS}
    return (bom, encoding, errors), fields


def _merge(snapshot, current: bytes | None) -> bytes | None:
    original_format, original_fields = snapshot
    fields = original_fields.copy()
    if current is None:
        if not any(fields.values()):
            return None
        bom, encoding, errors = original_format
        text = ""
    else:
        bom, encoding, errors, text = _decode(current)
    newline = (_EOL.search(text) or ["\r\n"])[0]
    result: list[str] = []
    for name, lines in _sections(text):
        if name not in _FIELDS:
            result.extend(lines)
            continue
        saved, slots = fields.pop(name, []), [i for i, ln in enumerate(lines) if _FIELDS[name].match(ln)]
        if not slots:
            result.extend(lines[:1] + saved + lines[1:])
            continue
        start = 0
        for ordinal, index in enumerate(slots):
            result.extend(lines[start:index])
            result.extend(saved[ordinal:(ordinal + 1 if ordinal + 1 < len(slots) else len(saved))])
            start = index + 1
        result.extend(lines[start:])
    for name, saved in fields.items():
        if saved:
            result.extend([f"[{_SECTIONS[name]}]{newline}", *saved])
    return bom + "".join(line if i == len(result) - 1 or line.endswith(("\r", "\n")) else line + newline
                         for i, line in enumerate(result)).encode(encoding, errors=errors)


def _job_name(owner: str) -> str:
    return f"Global\\pvsyst_auto_launch_{owner}"


def _job_gone(owner: str) -> bool:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    query = kernel.OpenJobObjectW
    query.argtypes, query.restype = (wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR), wintypes.HANDLE
    handle = query(0x0004, False, _job_name(owner))
    if not handle:
        return ctypes.get_last_error() == 2
    kernel.CloseHandle(wintypes.HANDLE(handle))
    return False


def _digest(data: bytes | None) -> str:
    return hashlib.sha256(data).hexdigest() if data is not None else "missing"


def _selected_workspace(snapshot):
    paths = snapshot[1].get("system", ())
    if len(paths) > 1:
        raise WorkspaceSettingsError("Duplicate PVsystCLI DataPath settings")
    value = paths[0].partition("=")[2].strip().strip('"') if paths else ""
    return Path(value) if value else None


def _replace_once(path, data, verify):
    """Never retry a sharing violation using a pre-conflict verification."""
    temporary = stage(path, data)
    try:
        verify()
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class _Selection:
    """One mutex-held, selection-only transaction for a verified CLI profile."""

    def __init__(self, path, attempt):
        self.path = path
        self.journal = path.with_suffix(".workspace-recovery") if attempt and path.parent.is_dir() else None
        self.initial = _read_ini(path)
        if self.journal:
            self.record = _read_ini(self.journal)
            if self.record is not None:
                self.initial = self._recover(self.initial)
        self.snapshot = _snapshot(self.initial)
        self.workspace = _selected_workspace(self.snapshot)
        if self.journal:
            self.owner = attempt.attempt_id
            self.saved = _merge(self.snapshot, None) or b""
            self.record = self._entry(self.owner, _digest(self.initial), "running", self.saved)
            try:
                _wl("publish_new", publish_new)(self.journal, self.record)
            except FileExistsError:
                raise self._pending() from None

    def _entry(self, owner, source, target, saved):
        header = f"; pvsyst-auto-v1 {owner} {source} {target}".encode("ascii")
        checksum = _digest(_profile_key(self.path).encode("ascii") + header + b"\r\n" + saved)
        return header + b" " + checksum.encode("ascii") + b"\r\n" + saved

    def _pending(self):
        return WorkspaceSettingsError(f"Review pending PVsystCLI selection recovery before launch: {self.journal}")

    def _recover(self, current):
        header, _, saved = self.record.partition(b"\r\n")
        match = re.fullmatch(rb"; pvsyst-auto-v1 ([a-f0-9]{32}) ([a-f0-9]{64}|missing) "
                             rb"([a-f0-9]{64}|running) [a-f0-9]{64}", header)
        if not match:
            raise self._pending()
        owner, source, target = (field.decode("ascii") for field in match.groups())
        if self.record != self._entry(owner, source, target, saved):
            raise self._pending()
        restored = current
        if target == "running":
            if _digest(current) != source or not _job_gone(owner):
                raise self._pending()
        elif _digest(current) != target:
            if _digest(current) != source:
                raise self._pending()
            restored = _merge(_snapshot(saved), current)
            if _digest(restored) != target:
                raise self._pending()
        self._apply(current, restored)
        return restored

    def verify(self, expected):
        if self.journal and _read_ini(self.journal) != self.record:
            raise self._pending()
        if _read_ini(self.path) != expected:
            raise WorkspaceSettingsError("PVsystCLI INI changed during selection protection")

    def _apply(self, current, restored):
        if restored != current:
            _wl("atomic_replace", _replace_once)(self.path, restored, lambda: self.verify(current))
        self.verify(restored)
        if self.journal:
            self.journal.unlink()

    def restore(self, argv=None, *, launched=True):
        try:
            current = _read_ini(self.path) if launched else self.initial
            if current == self.initial:
                self._apply(current, current)
                return
            if self.initial is not None and not current:
                raise WorkspaceSettingsError("PVsystCLI INI disappeared or was emptied; review pending recovery")
            if argv:
                selected = _selected_workspace(_snapshot(current))
                workspace = next((Path(arg[3:]) for arg in argv[1:] if arg.startswith("-w:")), None)
                if selected != self.workspace and (selected is None or selected != workspace):
                    raise WorkspaceSettingsError("PVsystCLI selected a different workspace; review pending recovery")
            restored = _merge(self.snapshot, current)
            if self.journal and restored != current:
                ready = self._entry(self.owner, _digest(current), _digest(restored), self.saved)
                _replace_once(self.journal, ready, lambda: self.verify(current))
                self.record = ready
            self._apply(current, restored)
        except WorkspaceSettingsError:
            raise
        except (OSError, UnicodeError) as exc:
            raise WorkspaceSettingsError("Could not restore the PVsystCLI workspace settings") from exc


@contextmanager
def preserve_workspace_settings(executable: Path, *, restore: bool):
    """Serialize supported CLI launches and optionally restore workspace and selection fields."""
    policy = _queue.get()
    if not _is_supported(executable):
        if policy:
            policy.protection = "unverified"
        warnings.warn("Unverified PVsystCLI build. Workspace selection cannot be restored automatically. "
                      "Use a verified build for protected execution.", RuntimeWarning, stacklevel=2)
        if os.name == "nt" and executable.name.casefold() == "pvsystcli.exe":
            # Coordinate with verified clients without reading an unverified profile.
            with _profile_lock(_profile_directory() / "PVsystCLI.ini"):
                yield
        else:
            yield
        return
    if policy:
        policy.protection = "verified_build"
    path = _profile_ini()
    with _profile_lock(path):
        if not restore:
            yield
            return
        try:
            selection = _Selection(path, policy)
        except WorkspaceSettingsError:
            raise
        except (OSError, UnicodeError) as exc:
            raise WorkspaceSettingsError("Could not snapshot the PVsystCLI workspace settings") from exc
        if policy:
            policy.selection = selection
        stopped = True
        try:
            yield
        except NativeProcessNotStopped:
            stopped = False
            raise
        finally:
            if policy:
                selection, policy.selection = policy.selection, None
            if stopped and selection:
                selection.restore(launched=policy is None)
