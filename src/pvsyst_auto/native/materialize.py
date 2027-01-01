"""Closed native inventory, including the exact bytes needed for isolated replay."""

from collections.abc import Iterator, Mapping
from hashlib import sha256
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import stat
import time
from unicodedata import normalize

from ..domain import Dependency, NativeExecutionPlan, fingerprint, require
from .outputs import emit_sfi


FOLDERS = {
    "PRJ": "Projects", "variant": "Projects", "parent_variant": "Projects", "SIT": "Sites", "MET": "Meteo",
    "scene": "Shadings", "SFI": "Models", "PAN": "ComposPV/PVmodules", "OND": "ComposPV/Inverters",
    "BTR": "ComposPV/Batteries",
}
EXTRA_FOLDERS = (
    "Results", "DataMeas", "Other", "Templates", "UserBatch", "UserData", "UserHourly",
    "UserHourlyParams", "UserOptimization", "UserRecycleBin", "UserImages", "UserReports",
    "ComposPV/Clients", "ComposPV/Gensets", "ComposPV/Pumps", "ComposPV/Regulators",
    "ComposPV/RegulPmp", "ComposPV/Sellers",
)
RESULT = "UserHourly/Intervals.csv"
PDF_REPORT = "UserReports/Report.pdf"
_EMPTY_FAVORITES = {
    "ComposPV/PVmodules/PVModule.Fav", "ComposPV/Inverters/Inverter.Fav", "ComposPV/Batteries/Battery.Fav",
}
_REFERENCE = re.compile(r"\.(?:pan|ond|sit|met|shd|sfi|prj|v[c-z][a-z0-9]|hor|btr|rvt|csv|pvc2?|dat|txt)$", re.I)
_AUXILIARY = {".hor", ".btr", ".rvt", ".csv", ".pvc", ".pvc2", ".dat", ".txt"}
_SETTLE_ATTEMPTS = 4
_SETTLE_DELAY_S = 0.12


def digest(data: bytes) -> str:
    require(type(data) is bytes and data, "missing dependency bytes")
    return sha256(data).hexdigest()


def safe_name(name: str) -> str:
    parts = name.split("/")
    for part in parts:
        require(part and part == part.strip(" .") and not PureWindowsPath(part).is_reserved()
                and not re.search(r'[\\:*?"<>|\x00-\x1f\x7f]', part), "unsafe native dependency path")
    return normalize("NFC", name).casefold()


def relative(item: Dependency) -> str:
    safe_name(item.name)
    name = PurePosixPath(item.name)
    if item.role == "transitive":
        folders = {folder.split("/")[0] for folder in (*FOLDERS.values(), *EXTRA_FOLDERS)}
        require(len(name.parts) >= 2 and name.parts[0] in folders - {"Results", "UserImages", "UserReports"},
                "invalid transitive directory")
        require(name.suffix.casefold() in _AUXILIARY, "unsupported or misclassified transitive format")
        return item.name
    suffix = {"variant": r"V[C-Z][0-9A-Z]", "parent_variant": r"V[C-Z][0-9A-Z]",
              "scene": "SHD|PVC2"}.get(item.role, item.role)
    require(re.fullmatch(suffix, name.suffix[1:], re.ASCII | re.I), "dependency role/extension mismatch")
    folder = "UserData" if name.suffix.casefold() == ".pvc2" else FOLDERS[item.role]
    target = folder + "/" + name.name
    require(item.name in (name.name, target), "wrong native dependency directory")
    return target


def materialization_digest(dependencies: tuple[Dependency, ...]) -> str:
    entries = tuple(sorted((relative(item), item.role, item.sha256) for item in dependencies))
    return fingerprint("native-materialization", entries)


def one(plan: NativeExecutionPlan, role: str) -> Dependency:
    matches = [item for item in plan.dependencies if item.role == role]
    require(len(matches) == 1, "ambiguous native dependency role")
    return matches[0]


def many(plan: NativeExecutionPlan, role: str) -> tuple[Dependency, ...]:
    """Return all dependencies for a repeatable component role in stable order."""
    return tuple(sorted((item for item in plan.dependencies if item.role == role), key=lambda item: item.name.casefold()))


def native_text(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252")


def _file_field(key: str) -> bool:
    return (key.endswith(("file", "filename")) or key.startswith("filename")
            or key in ("nomf", "pvmodule", "ginverter", "batteryfile"))


def _reference_fields(data: bytes, role: str) -> Iterator[tuple[str, str, str]]:
    hourly_load = False
    for line in native_text(data).splitlines():
        field, sep, raw = line.partition("=")
        field = field.strip()
        key = field.casefold()
        if not sep:
            if key == "end of thourlyparams":
                hourly_load = False
            continue
        value = raw.strip()
        if key == "batteryfile" and not value and role in ("variant", "parent_variant"):
            continue
        if key == "hourlyload" and value.casefold() == "thourlyparams" and role in ("variant", "parent_variant"):
            require(not hourly_load, "nested hourly load")
            hourly_load = True
        # The inline load records its source and hourly cadence here.
        if hourly_load and (key in ("filename", "pathname") or (key == "varaccfile" and value.casefold() == "hour")):
            continue
        yield field, key, value
    require(not hourly_load, "unterminated hourly load")


def _references(data: bytes, role: str) -> dict[str, tuple[str, str]]:
    if role == "BTR":
        return {}
    if role == "MET":
        data = data.partition(b"End of PVObject pvMeteo")[0]
        require(data.lstrip(b"\xef\xbb\xbf \n\r\t").startswith(b"PVObject_=pvMeteo"), "native MET required")
    names = {}
    for field, key, value in _reference_fields(data, role):
        if role == "MET" and key in ("nomfsource", "nomformat"):
            continue
        if key == "iamprofile" and value == "TCubicProfile":
            continue
        if key in ("comment", "subarrayname", "isfromfile") or role == "SFI" and key == "filenamewr":
            continue
        if value.startswith('"') and value.endswith('"'):
            value = value[1:-1]
        reference = _REFERENCE.search(value)
        if reference or _file_field(key):
            require(reference, "missing or unrecognized native file reference")
            names.setdefault(safe_name(value), (value, field))
    return names


def _reference_folder(name: str) -> str:
    path = PurePosixPath(name)
    extension = path.suffix[1:].upper()
    if extension.startswith("V"):
        return FOLDERS["variant"]
    if extension == "SHD":
        return FOLDERS["scene"]
    return FOLDERS.get(extension, path.parent.as_posix() if len(path.parts) > 1 else "UserData")


def check_inventory(plan: NativeExecutionPlan, inputs: Mapping[str, bytes]) -> None:
    require(materialization_digest(plan.dependencies) == plan.materialization_sha256,
            "materialization digest mismatch")
    require(set(inputs) == {item.name for item in plan.dependencies}, "missing or unbound dependency")
    names = {}
    links = {}
    for item in plan.dependencies:
        data = inputs[item.name]
        require(digest(data) == item.sha256, "stale native dependency")
        path = relative(item)
        base = safe_name(PurePosixPath(path).name)
        require(base not in names, "ambiguous native dependency basename")
        names[base] = names[safe_name(path)] = item
        links[item] = _references(data, item.role)
    pending = [item for item in plan.dependencies if item.role != "transitive"]
    seen = set()
    while pending:
        item = pending.pop()
        if item not in seen:
            seen.add(item)
            for key, (name, field) in links[item].items():
                if key not in names:
                    raise ValueError(f"unbound transitive dependency: {name} referenced by {item.name} ({field}); "
                                     f"expected in {_reference_folder(name)}")
                pending.append(names[key])
    require(len(seen) == len(plan.dependencies), "unreachable transitive dependency")
    project, variant = one(plan, "PRJ"), one(plan, "variant")
    require(Path(project.name).stem.casefold() == Path(variant.name).stem.casefold(), "project/variant mismatch")
    require(inputs[one(plan, "SFI").name] == emit_sfi(plan.output), "required_channel_missing: SFI mismatch")


def is_path_link(info: os.stat_result) -> bool:
    # Cloud placeholders can carry a reparse tag without redirecting the path.
    return stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) in (
        stat.IO_REPARSE_TAG_SYMLINK, stat.IO_REPARSE_TAG_MOUNT_POINT,
    )


def _check_entry(info, *, directory: bool) -> None:
    require(not is_path_link(info), "linked native path")
    require(stat.S_ISDIR(info.st_mode) or (not directory and stat.S_ISREG(info.st_mode)), "unsafe native file")


def guard_path(path: Path, *, within: Path | None = None) -> None:
    """Check the entry and, for workspace files, each directory from the given root."""
    part = path if within is None else within
    segments = path.relative_to(part).parts
    require(".." not in segments, "native path outside workspace")
    for name in ("", *segments):
        part /= name
        try:
            info = part.lstat()
        except FileNotFoundError:
            break
        _check_entry(info, directory=part != path)


def read_regular(path: Path, *, within: Path | None = None) -> bytes:
    guard_path(path, within=within)
    require(path.is_file(), "missing native file")
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        _check_entry(before, directory=False)
        data = stream.read()
        after = path.lstat()
    _check_entry(after, directory=False)
    require(before.st_dev == after.st_dev and before.st_ino == after.st_ino
            and before.st_mtime_ns == after.st_mtime_ns and before.st_size == len(data) == after.st_size,
            "native file changed during read")
    return data


def create_workspace(root: Path) -> None:
    guard_path(root)
    root.mkdir(parents=True, exist_ok=False)
    for folder in (*FOLDERS.values(), *EXTRA_FOLDERS):
        (root / folder).mkdir(parents=True, exist_ok=True)


def write_input(root: Path, item: Dependency, data: bytes) -> None:
    require(digest(data) == item.sha256, "stale native dependency")
    path = root / relative(item)
    guard_path(path, within=root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as stream:
        stream.write(data)


def _scan_workspace(root: Path, *, completed: bool) -> set[str]:
    guard_path(root)
    actual = set()
    require(root.is_dir(), "missing native workspace")
    pending = [root]
    while pending:
        directory = pending.pop()
        _check_entry(directory.lstat(), directory=True)
        with os.scandir(directory) as entries:
            for entry in entries:
                path = Path(entry.path)
                if entry.is_dir(follow_symlinks=False):
                    pending.append(path)
                else:
                    name = path.relative_to(root).as_posix()
                    try:
                        info = path.lstat()
                    except FileNotFoundError:
                        if completed and _is_transient_extra(name):
                            continue
                        raise
                    _check_entry(info, directory=False)
                    if not (completed and name in _EMPTY_FAVORITES and info.st_size == 0):
                        actual.add(name)
    return actual


def _is_transient_extra(name: str) -> bool:
    parts = name.split("/")
    base = parts[-1]
    suffix = "." + base.rsplit(".", 1)[-1].casefold() if "." in base else ""
    if suffix in (".pan", ".ond", ".btr", ".prj", ".shd", ".sit", ".met", ".sfi", ".csv", ".pdf") \
            or suffix.startswith(".vc"):
        return False
    probe_location = len(parts) == 1 or (len(parts) == 3 and parts[0] == "ComposPV"
                                         and parts[1] in ("PVmodules", "Inverters", "Batteries"))
    if probe_location and len(base) == 32 and all(ch in "0123456789abcdefABCDEF" for ch in base):
        return True
    return (base.startswith((".~", "~"))
            or base.casefold().endswith((".tmp", ".part", ".crdownload", ".downloading")))


def inventory(root: Path, plan: NativeExecutionPlan, *, completed: bool, expect_pdf: bool = False,
              phase: str = "") -> dict[str, bytes]:
    expected = {relative(item) for item in plan.dependencies}
    if completed:
        expected.add(RESULT)
    if completed and expect_pdf:
        expected.add(PDF_REPORT)
    actual = _scan_workspace(root, completed=completed)
    if completed and expect_pdf:
        require(PDF_REPORT in actual and read_regular(root / PDF_REPORT, within=root).startswith(b"%PDF-"),
                "invalid or missing official PDF report")
    missing = sorted(expected - actual)
    extra = sorted(actual - expected)
    if completed and not missing and extra and all(_is_transient_extra(name) for name in extra):
        for _ in range(_SETTLE_ATTEMPTS):
            time.sleep(_SETTLE_DELAY_S)
            actual = _scan_workspace(root, completed=completed)
            missing = sorted(expected - actual)
            extra = sorted(actual - expected)
            if not missing and not extra:
                break
    if actual != expected:
        stage = phase or ("readback" if completed else "pre_dispatch")
        detail = (f"missing, stale or unbound workspace files (phase={stage}, completed={completed}, "
                  f"expect_pdf={expect_pdf}, missing={missing[:8]}, extra={extra[:8]})")
        raise ValueError(detail)
    inputs = {item.name: read_regular(root / relative(item), within=root) for item in plan.dependencies}
    check_inventory(plan, inputs)
    return inputs
