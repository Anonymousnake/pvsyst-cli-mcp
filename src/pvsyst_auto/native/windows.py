"""Windows profile exclusion, recoverable selection changes and contained process launch."""

from contextlib import contextmanager, ExitStack, nullcontext
import codecs
import ctypes
from ctypes import wintypes
from hashlib import sha256
import logging
import os
from pathlib import Path
import re
import subprocess
import tempfile
from threading import local
import time
from uuid import uuid4

from ..domain import require
from .materialize import RESULT, guard_path, read_regular


class UncertainLaunch(ValueError):
    """Process resume or shutdown could not be confirmed."""


_profile = local()


def _api(dll, name, result, *arguments):
    function = getattr(dll, name)
    function.argtypes = arguments
    function.restype = result
    return function


def profile_ini() -> Path:
    require(os.name == "nt", "PVsystCLI requires Windows")
    folder = ctypes.create_unicode_buffer(260)
    locate = _api(ctypes.WinDLL("shell32"), "SHGetFolderPathW", ctypes.c_long, ctypes.c_void_p,
                  ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, wintypes.LPWSTR)
    require(locate(None, 0x1C, None, 0, folder) == 0 and Path(folder.value).is_absolute(),
            "cannot identify local Windows profile")
    return Path(folder.value) / "PVsystCLI" / "8.1" / "Admin" / "PVsystCLI.ini"


@contextmanager
def _profile_lock(path: Path, timeout: float):
    guard_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    identity = os.path.normcase(str(path.parent.resolve(strict=True) / path.name))
    if os.name != "nt":
        import fcntl

        lock = path.with_suffix(".lock")
        guard_path(lock)
        with lock.open("ab") as stream:
            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    require(time.monotonic() < deadline, "profile queue timeout")
                    time.sleep(0.01)
            yield
        return
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = _api(kernel, "CreateMutexW", wintypes.HANDLE, ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
    wait = _api(kernel, "WaitForSingleObject", wintypes.DWORD, wintypes.HANDLE, wintypes.DWORD)
    release = _api(kernel, "ReleaseMutex", wintypes.BOOL, wintypes.HANDLE)
    close = _api(kernel, "CloseHandle", wintypes.BOOL, wintypes.HANDLE)
    handle = create(None, False, "Global\\pvsyst_auto_workspace_" + sha256(identity.encode()).hexdigest())
    require(handle, "cannot acquire profile queue")
    try:
        require(wait(handle, int(timeout * 1000)) in (0, 0x80), "profile queue timeout")
        try:
            yield
        finally:
            release(handle)
    finally:
        close(handle)


class _ProcessEntry(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("usage", wintypes.DWORD), ("pid", wintypes.DWORD),
                ("heap", ctypes.c_size_t), ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
                ("parent", wintypes.DWORD), ("priority", wintypes.LONG), ("flags", wintypes.DWORD),
                ("executable", wintypes.WCHAR * 260)]


def _cli_running() -> bool:
    if os.name != "nt":
        return False
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    snapshot = _api(kernel, "CreateToolhelp32Snapshot", wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD)
    first = _api(kernel, "Process32FirstW", wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(_ProcessEntry))
    advance = _api(kernel, "Process32NextW", wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(_ProcessEntry))
    close = _api(kernel, "CloseHandle", wintypes.BOOL, wintypes.HANDLE)
    handle = snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    require(handle and handle != ctypes.c_void_p(-1).value, "cannot check for running PVsystCLI.exe")
    try:
        entry = _ProcessEntry(size=ctypes.sizeof(_ProcessEntry))
        require(first(handle, ctypes.byref(entry)), "cannot enumerate processes for PVsystCLI.exe")
        while True:
            if entry.executable.casefold() == "pvsystcli.exe":
                return True
            if not advance(handle, ctypes.byref(entry)):
                require(ctypes.get_last_error() == 18, "incomplete process check for PVsystCLI.exe")
                return False
    finally:
        close(handle)


def _require_idle():
    require(not _cli_running(), "PVsystCLI.exe is running. Close it before retrying")


@contextmanager
def profile_queue(path: Path, timeout: float):
    require(not hasattr(_profile, "path"), "nested native profile queue")
    with _profile_lock(path, timeout):
        _require_idle()
        _recover_profile(path)
        _profile.path = path.resolve()
        _profile.reservations = set()
        try:
            yield
        finally:
            del _profile.reservations, _profile.path


def track_reservation(launch_id: str) -> None:
    if hasattr(_profile, "reservations"):
        _profile.reservations.add(launch_id)


def check_recovery_lock(directory: Path, launch_id: str) -> None:
    path = getattr(_profile, "path", None)
    require(path is not None and path.name.casefold() == "pvsystcli.ini"
            and path.parent / "native-session" == directory.resolve(), "pending launch requires the matching profile queue")
    require(launch_id not in _profile.reservations, "active reservation in this profile queue")
    _require_idle()


_SELECTION = {"system": "datapath", "working": "project", "last used": "region", "database": "nb pvmodules|nb inverters",
              "recentworkspaces": r"workspace[0-9]+"}


def _settings(data, *, errors="surrogateescape"):
    formats = ((codecs.BOM_UTF16_LE, "utf-16-le"), (codecs.BOM_UTF16_BE, "utf-16-be"),
               (codecs.BOM_UTF8, "utf-8"), (b"", "utf-8"))
    bom, encoding = next(pair for pair in formats if data.startswith(pair[0]))
    text = data[len(bom):].decode(encoding, errors=errors)
    require("\0" not in text, "unsupported profile encoding")
    rows = text.splitlines(keepends=True)
    selected = {}
    section = None
    for index, line in enumerate(rows):
        header = re.match(r"\[([^\]]+)\]", line.strip())
        if header:
            section = header[1].strip().casefold()
            if section in _SELECTION:
                require(section not in selected, "ambiguous profile section")
                selected[section] = (index, {})
        elif section in _SELECTION and "=" in line:
            key = line.partition("=")[0].strip().casefold()
            if re.fullmatch(_SELECTION[section], key):
                fields = selected[section][1]
                require(key not in fields, "ambiguous profile selection")
                fields[key] = index
    return (bom, encoding), rows, selected


def _check_selection(previous, before, sections, rows, workspace):
    old = previous.get("system", (None, {}))[1].get("datapath")
    current = sections.get("system", (None, {}))[1].get("datapath")
    if current is None:
        require(old is None, "profile selection disappeared")
        return
    path = rows[current].partition("=")[2].strip().strip('"')
    unchanged = old is not None and rows[current].strip() == before[old].strip()
    require(unchanged or Path(path) == workspace, "foreign workspace selection; review pending backup")


def _restored(original, current, workspace):
    if current == original:
        return original
    require(current, "profile disappeared; review pending backup")
    (bom, encoding), rows, sections = _settings(current)
    _, before, previous = _settings(original or b"")
    _check_selection(previous, before, sections, rows, workspace)
    additions = {}
    for name, (index, fields) in sections.items():
        old = previous.pop(name, (None, {}))[1]
        for key, position in fields.items():
            rows[position] = before[old.pop(key)] if key in old else ""
        additions[index] = [before[pos] for pos in old.values()]
    rows = [item for index, row in enumerate(rows) for item in (row, *additions.get(index, ())) if item]
    for name, (index, fields) in previous.items():
        if fields:
            rows.extend([before[index], *(before[pos] for pos in fields.values())])
    if original is None and not any(row.strip() and not row.strip().startswith("[") for row in rows):
        return None
    newline = (re.search(r"\r\n|\r|\n", "".join(rows)) or ["\r\n"])[0]
    merged = "".join(line if index == len(rows) - 1 or line.endswith(("\r", "\n")) else line + newline
                     for index, line in enumerate(rows))
    return bom + merged.encode(encoding, errors="surrogateescape")


def _replace(path, data, expected):
    temporary = path.with_name(uuid4().hex + ".tmp")
    try:
        with temporary.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        _require_idle()
        guard_path(path)
        require((read_regular(path) if path.exists() else None) == expected, "profile changed during restore")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class ProcessNotStopped(UncertainLaunch):
    """Profile restoration must wait for proof of process-tree exit."""


def _profile_backup(original):
    if original is None:
        return b"absent\n"
    return b"present-sha256=" + sha256(original).hexdigest().encode("ascii") + b"\n" + original


def verify_profile(path: Path) -> None:
    guard_path(path)
    saved = read_regular(path.with_suffix(".ini.pending"))
    actual = _profile_backup(read_regular(path) if path.exists() else None)
    require(actual == saved, "profile changed before process resume")


def _restore_profile(path, pending, backup, current, restored):
    require(read_regular(pending) == backup, "profile backup changed during restore")
    if restored != current:
        if restored is None:
            _require_idle()
            require(read_regular(path) == current, "profile changed during restore")
            path.unlink()
        else:
            _replace(path, restored, current)
    require((read_regular(path) if path.exists() else None) == restored, "cannot verify restored profile")
    _require_idle()
    require(read_regular(pending) == backup, "profile backup changed during restore")
    pending.unlink()


def _backup_contents(backup):
    if backup == b"absent\n":
        return None
    marker, separator, original = backup.partition(b"\n")
    # Older releases wrote an unchecksummed "present" header.
    require(separator and (marker == b"present" or _profile_backup(original) == backup),
            "invalid profile backup marker or checksum")
    _, rows, _ = _settings(original, errors="strict")
    section = False
    has_setting = False
    for line in map(str.strip, rows):
        if not line or line.startswith((";", "#")):
            continue
        if line.startswith("["):
            require(line.endswith("]") and line[1:-1].strip() and "]" not in line[1:-1], "invalid profile section")
            section = True
        else:
            key, equals, _ = line.partition("=")
            require(section and equals and key.strip(), "invalid profile setting")
            has_setting = True
    require(has_setting, "empty profile backup")
    return original


def _recover_profile(path):
    pending = path.with_suffix(".ini.pending")
    guard_path(pending)
    if not pending.exists():
        return
    try:
        backup = read_regular(pending)
        original = _backup_contents(backup)
    except (OSError, ValueError) as error:
        raise ValueError("unreadable or damaged pending profile backup preserved for review") from error
    guard_path(path)
    current = read_regular(path) if path.exists() else None
    _restore_profile(path, pending, backup, current, original)
    logging.getLogger(__name__).warning("Restored interrupted PVsystCLI profile backup")


@contextmanager
def protect_profile(path: Path, workspace: Path):
    locked = getattr(_profile, "path", None) == path.resolve()
    with nullcontext() if locked else profile_queue(path, 60):
        with _protect_selection(path, workspace):
            yield


@contextmanager
def _protect_selection(path, workspace):
    guard_path(path)
    pending = path.with_suffix(".ini.pending")
    guard_path(pending)
    original = read_regular(path) if path.exists() else None
    _settings(original or b"")
    backup = _profile_backup(original)
    _replace(pending, backup, None)
    stopped = True
    try:
        yield
    except ProcessNotStopped:
        stopped = False
        raise
    finally:
        if stopped:
            guard_path(path)
            current = read_regular(path) if path.exists() else None
            _restore_profile(path, pending, backup, current, _restored(original, current, workspace))


def check_build(executable: Path, expected: str) -> None:
    require(os.name == "nt" and executable.is_absolute() and executable.name.casefold() == "pvsystcli.exe",
            "Windows PVsystCLI.exe required")
    guard_path(executable)
    version = ctypes.WinDLL("version", use_last_error=True)
    size = _api(version, "GetFileVersionInfoSizeW", wintypes.DWORD, wintypes.LPCWSTR, ctypes.c_void_p)
    read = _api(version, "GetFileVersionInfoW", wintypes.BOOL, wintypes.LPCWSTR, wintypes.DWORD,
                wintypes.DWORD, ctypes.c_void_p)
    query = _api(version, "VerQueryValueW", wintypes.BOOL, ctypes.c_void_p, wintypes.LPCWSTR,
                 ctypes.c_void_p, ctypes.c_void_p)
    length = size(str(executable), None)
    require(length, "missing CLI version resource")
    data = ctypes.create_string_buffer(length)
    pointer, count = ctypes.c_void_p(), wintypes.UINT()
    require(read(str(executable), 0, length, data) and query(data, "\\", ctypes.byref(pointer), ctypes.byref(count))
            and count.value >= 52, "cannot verify CLI version resource")
    numbers = ctypes.cast(pointer, ctypes.POINTER(wintypes.DWORD))
    require(numbers[0] == 0xFEEF04BD and numbers[2] == 8 << 16 | 1 and numbers[3] == 7 << 16 | 49382,
            "PVsystCLI 8.1.7 revision 49382 required")
    require(sha256(read_regular(executable)).hexdigest() == expected, "PVsystCLI build digest mismatch")


class Startup(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("reserved", wintypes.LPWSTR), ("desktop", wintypes.LPWSTR),
                ("title", wintypes.LPWSTR), ("dimensions", wintypes.DWORD * 7), ("flags", wintypes.DWORD),
                ("show", wintypes.WORD), ("reserved_size", wintypes.WORD), ("extra", ctypes.c_void_p),
                ("stdin", wintypes.HANDLE), ("stdout", wintypes.HANDLE), ("stderr", wintypes.HANDLE),
                ("attributes", ctypes.c_void_p)]


class Process(ctypes.Structure):
    _fields_ = [("process", wintypes.HANDLE), ("thread", wintypes.HANDLE),
                ("pid", wintypes.DWORD), ("tid", wintypes.DWORD)]


class Limits(ctypes.Structure):
    _fields_ = [("times", ctypes.c_longlong * 2), ("flags", wintypes.DWORD),
                ("working_set", ctypes.c_size_t * 2), ("active", wintypes.DWORD),
                ("affinity", ctypes.c_size_t), ("classes", wintypes.DWORD * 2),
                ("io", ctypes.c_ulonglong * 6), ("memory", ctypes.c_size_t * 4)]


def _job(kernel, stack, close):
    create = _api(kernel, "CreateJobObjectW", wintypes.HANDLE, ctypes.c_void_p, wintypes.LPCWSTR)
    configure = _api(kernel, "SetInformationJobObject", wintypes.BOOL, wintypes.HANDLE, ctypes.c_int,
                     ctypes.c_void_p, wintypes.DWORD)
    job = create(None, None)
    require(job, "cannot create process job")
    stack.callback(close, job)
    limits = Limits(flags=0x2000)
    require(configure(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)), "cannot bind kill-on-close")
    return job


def _desktop(stack):
    user = ctypes.WinDLL("user32", use_last_error=True)
    station = _api(user, "GetProcessWindowStation", wintypes.HANDLE)()
    info = _api(user, "GetUserObjectInformationW", wintypes.BOOL, wintypes.HANDLE, ctypes.c_int,
                ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p)
    required = wintypes.DWORD()
    info(station, 2, None, 0, ctypes.byref(required))
    require(station and required.value, "cannot identify current window station")
    name = ctypes.create_unicode_buffer(required.value // 2 + 1)
    require(info(station, 2, name, required.value, ctypes.byref(required)), "cannot read window station")
    create = _api(user, "CreateDesktopW", wintypes.HANDLE, wintypes.LPCWSTR, wintypes.LPCWSTR,
                  ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p)
    close = _api(user, "CloseDesktop", wintypes.BOOL, wintypes.HANDLE)
    desktop = "native-" + uuid4().hex
    handle = create(desktop, None, None, 0, 0xC3, None)
    require(handle, "cannot isolate native process desktop")
    stack.callback(close, handle)
    return name.value + "\\" + desktop


def _spawn(kernel, job, argv, directory, output, desktop):
    import msvcrt

    initialize = _api(kernel, "InitializeProcThreadAttributeList", wintypes.BOOL, ctypes.c_void_p,
                      wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p)
    update = _api(kernel, "UpdateProcThreadAttribute", wintypes.BOOL, ctypes.c_void_p, wintypes.DWORD,
                  ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p)
    delete = _api(kernel, "DeleteProcThreadAttributeList", None, ctypes.c_void_p)
    create = _api(kernel, "CreateProcessW", wintypes.BOOL, wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p,
                  ctypes.c_void_p, wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR,
                  ctypes.c_void_p, ctypes.c_void_p)
    size = ctypes.c_size_t()
    initialize(None, 2, 0, ctypes.byref(size))
    attributes = ctypes.create_string_buffer(size.value)
    with ExitStack() as stack:
        require(initialize(attributes, 2, 0, ctypes.byref(size)), "cannot initialize job attributes")
        stack.callback(delete, attributes)
        source = stack.enter_context(open(os.devnull, "rb"))
        handles = (wintypes.HANDLE * 2)(msvcrt.get_osfhandle(source.fileno()), msvcrt.get_osfhandle(output.fileno()))
        for handle in handles:
            os.set_handle_inheritable(handle, True)
            stack.callback(os.set_handle_inheritable, handle, False)
        jobs = (wintypes.HANDLE * 1)(job)
        for kind, values in ((0x20002, handles), (0x2000D, jobs)):
            require(update(attributes, 0, kind, values, ctypes.sizeof(values), None, None),
                    "Windows process isolation unavailable")
        startup = Startup(size=ctypes.sizeof(Startup), desktop=desktop, flags=0x101, stdin=handles[0], stdout=handles[1],
                          stderr=handles[1], attributes=ctypes.addressof(attributes))
        process = Process()
        command = ctypes.create_unicode_buffer(subprocess.list2cmdline(argv))
        require(create(argv[0], command, None, None, True, 0x08080004, None, str(directory),
                       ctypes.byref(startup), ctypes.byref(process)), "PVsystCLI process creation failed")
        return process


def _stop(kernel, job, process, wait):
    terminate = _api(kernel, "TerminateJobObject", wintypes.BOOL, wintypes.HANDLE, wintypes.UINT)
    query = _api(kernel, "QueryInformationJobObject", wintypes.BOOL, wintypes.HANDLE, ctypes.c_int,
                 ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p)
    if not terminate(job, 1) or wait(process, 5000) != 0:
        raise ProcessNotStopped("cannot confirm native process exit")
    accounting = (wintypes.DWORD * 12)()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if query(job, 1, accounting, ctypes.sizeof(accounting), None) and accounting[10] == 0:
            return
        time.sleep(0.02)
    raise ProcessNotStopped("cannot confirm empty process job")


def _sanitize_detail(reason):
    reason = re.sub(r"[0-9a-fA-F]{32,}", "[internal]", reason)
    reason = re.sub(r'(?:[a-zA-Z]:[\\/]|[\\/]{2}|(?<!\w)/)[^"]*', "[path]", reason)
    return " ".join(reason.split())[:240]


def _simulation_detail(data, directory):
    """Read structured Admin records only for the workspace named by this command."""
    matched = False
    preferred = ""
    component_details = []
    fallback_specific = ""
    fallback_err = ""
    fallback_warn = ""
    clues = ("grid storage:", "not well defined", "cannot be executed")
    for row in data.decode("utf-8-sig", errors="replace").splitlines():
        fields = row.split("|", 4)
        if len(fields) != 5:
            continue
        _, level, component, operation, detail = (field.strip() for field in fields)
        if component == "PVsystCLI" and operation == "CMD INPUT":
            if matched:
                break
            matched = detail.replace('"', "").startswith(f"run-simulation -w:{directory} ")
        elif matched:
            lowered = detail.casefold()
            if level == "Err":
                if component == "TSimulation":
                    preferred = detail
                    break
                if component in ("TSimulationHandl", "PVsystCLI") and detail and detail not in component_details:
                    component_details.append(detail)
                if any(clue in lowered for clue in clues):
                    fallback_specific = fallback_specific or detail
                fallback_err = fallback_err or detail
            elif level == "Warn" and any(clue in lowered for clue in clues):
                fallback_warn = fallback_warn or detail
    joined = " ".join(component_details)
    return _sanitize_detail(preferred or joined or fallback_specific or fallback_err or fallback_warn)


def _transcript_detail(transcript: bytes) -> str:
    clues = ("grid storage:", "error:", "not well defined", "cannot be executed")
    fallback = ""
    for line in transcript.decode("utf-8-sig", errors="replace").splitlines():
        detail = line.strip()
        lowered = detail.casefold()
        if detail and any(clue in lowered for clue in clues):
            if any(clue in lowered for clue in clues[:1] + clues[2:]):
                return _sanitize_detail(detail)
            fallback = fallback or detail
    return _sanitize_detail(fallback)


def _admin_error(directory, started):
    # The profile is serialized. A launch has its own workspace, even on replay.
    try:
        for path in profile_ini().parent.glob("*.log"):
            info = path.lstat()
            if info.st_mtime_ns >= started and info.st_size <= 2_000_000:
                detail = _simulation_detail(read_regular(path), directory)
                if detail:
                    return detail
    except (OSError, ValueError):
        pass
    return ""


def _check_exit(command, code, transcript, directory, started):
    if code:
        categories = (b"no license", b"license expired", b"unknown command", b"invalid command",
                      b"not found", b"cannot open", b"does not exist", b"invalid file", b"access violation")
        reason = next((item.decode() for item in categories if item in transcript.lower()), "check native log")
        message = f"PVsystCLI exit {code}: {reason}"
    elif command != "run-simulation":
        return
    elif b"Simulation done in " not in transcript:
        message = "missing native simulation completion diagnostic"
    elif (b"the simulation cannot be executed" in transcript.lower()
          or b"output csv file generation failed" in transcript.lower()
          or not (directory / RESULT).is_file()):
        message = "PVsystCLI rejected simulation inputs or failed to write results"
    else:
        return
    if command == "run-simulation":
        detail = _admin_error(directory, started) or _transcript_detail(transcript)
        if detail:
            message = f"{message}. {detail}"
    raise ValueError(message)


def run_contained(argv: list[str], directory: Path, timeout: float, resumed, *, before_resume=None) -> None:
    require(os.name == "nt" and all(not re.search(r'["\x00-\x1f\x7f]', arg) for arg in argv),
            "unsafe Windows launch arguments")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    wait = _api(kernel, "WaitForSingleObject", wintypes.DWORD, wintypes.HANDLE, wintypes.DWORD)
    resume = _api(kernel, "ResumeThread", wintypes.DWORD, wintypes.HANDLE)
    status = _api(kernel, "GetExitCodeProcess", wintypes.BOOL, wintypes.HANDLE, ctypes.c_void_p)
    close = _api(kernel, "CloseHandle", wintypes.BOOL, wintypes.HANDLE)
    with ExitStack() as stack:
        job = _job(kernel, stack, close)
        output = stack.enter_context(tempfile.TemporaryFile())
        started = time.time_ns()
        process = _spawn(kernel, job, argv, directory, output, _desktop(stack))
        stack.callback(close, process.thread)
        stack.callback(close, process.process)
        try:
            if before_resume is not None:
                before_resume()
            previous = resume(process.thread)
            require(previous != 0xFFFFFFFF, "cannot resume native process")
            if previous != 1:
                raise UncertainLaunch("unexpected suspend count. Retry after PVsystCLI.exe exits")
            resumed()
            result = wait(process.process, int(timeout * 1000))
            if result == 258:
                raise TimeoutError("native process timed out")
            code = wintypes.DWORD()
            require(result == 0 and status(process.process, ctypes.byref(code)), "PVsystCLI status unavailable")
        finally:
            _stop(kernel, job, process.process, wait)
        output.seek(0)
        _check_exit(argv[1], code.value, output.read(), directory, started)
