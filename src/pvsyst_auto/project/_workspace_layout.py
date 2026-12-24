"""Observed PVsyst 8.1 scaffold, not a universal loader contract."""
from __future__ import annotations

from pathlib import Path
import stat


SERVICE_FOLDERS = (
    "Shadings", "DataMeas", "ComposPV/Batteries", "ComposPV/Clients", "ComposPV/Gensets",
    "ComposPV/Pumps", "ComposPV/Regulators", "ComposPV/RegulPmp", "ComposPV/Sellers",
)
NATIVE_FOLDERS = (
    "Projects", "Sites", "Meteo", "Models", "Results", "ComposPV/Inverters", "ComposPV/PVmodules",
    *SERVICE_FOLDERS,
)
ISOLATED_FOLDERS = (
    *NATIVE_FOLDERS, "Other", "Templates", "UserBatch", "UserData", "UserHourly", "UserHourlyParams",
    "UserImages", "UserOptimization", "UserRecycleBin",
)


def _directory(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("workspace directories cannot be links or junctions")
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("expected a directory")
    return True


def validate_root(workspace: Path, *, allow_missing=False) -> None:
    root = workspace.absolute()
    for path in [*reversed(root.parents), root]:
        if not _directory(path) and not allow_missing:
            raise ValueError("workspace root is missing")


def inspect_layout(workspace: Path) -> dict:
    """Check parents before descending, including links whose targets are missing."""
    root = Path(workspace).absolute()
    missing = []
    path = root
    try:
        validate_root(root)
        root = root.resolve(strict=True)
        for label in ("ComposPV", *NATIVE_FOLDERS):
            path = root / label
            if not _directory(path):
                missing.append(label)
            else:
                if path.resolve(strict=True) != root / label:
                    raise ValueError("workspace directory escapes its expected parent")
                next(path.iterdir(), None)
    except (OSError, ValueError) as exc:
        raise ValueError(f"Workspace preflight failed at {path}: {exc}") from None
    return {"missing_markers": missing, "directory_name": root.name}


def provision_services(workspace: Path) -> list[str]:
    """Only for confirmed new-project execution, never a general library repair."""
    missing = inspect_layout(workspace)["missing_markers"]
    workspace = workspace.resolve(strict=True)
    if "Projects" in missing or any(path.suffix.casefold() == ".prj" for path in (workspace / "Projects").iterdir()):
        return []
    created = []
    for label in SERVICE_FOLDERS:
        if label not in missing or ("/" in label and "ComposPV" in missing):
            continue
        parent = (workspace / label).parent
        if not _directory(parent) or parent.resolve(strict=True) != parent.absolute():
            raise ValueError(f"Unsafe workspace parent for {label}")
        (workspace / label).mkdir()
        created.append(label)
    inspect_layout(workspace)
    return created
