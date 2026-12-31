"""Workspace paths and atomic, write-once study files."""

import os
from pathlib import Path, PureWindowsPath
import stat
from tempfile import NamedTemporaryFile


def relative_parts(name: str) -> list[str]:
    if not name or PureWindowsPath(name).anchor:
        raise ValueError("Use a workspace-relative path")
    parts = name.replace("\\", "/").split("/")
    for part in parts:
        if (not part or part != part.rstrip(" .") or PureWindowsPath(part).is_reserved()
                or any(not c.isprintable() or c in ':<>"|?*' for c in part)):
            raise ValueError("Invalid workspace path segment")
    if parts[0].casefold() == ".pvsyst":
        raise ValueError("Reserved workspace directory")
    return parts


def short_name(value: str) -> str:
    if len(value) > 63 or len(relative_parts(value)) != 1 or value != value.strip():
        raise ValueError("Use a short name of at most 63 characters without directories")
    return value


def _write_once(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = NamedTemporaryFile(dir=path.parent, delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            stream.write(data)
        # Publish only the complete file. A concurrent writer cannot replace an existing name.
        os.link(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class Workspace:
    def __init__(self, root: Path):
        self.root = Path(root).resolve(strict=True)
        if not self.root.is_dir():
            raise ValueError("Select a workspace directory")

    def _checked(self, parts: list[str]) -> Path:
        path = self.root
        for part in parts:
            path /= part
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode) and info.st_nlink == 1)):
                raise ValueError("Linked or special workspace file")
        resolved = path.resolve()
        if not resolved.is_relative_to(self.root):
            raise ValueError("Path outside workspace")
        if parts[0] != ".pvsyst" and resolved.is_relative_to(self.root / ".pvsyst"):
            raise ValueError("Reserved workspace directory")
        return path

    def path(self, name: str) -> Path:
        return self._checked(relative_parts(name))

    def study_path(self, study_id: str, name: str) -> Path:
        return self._checked([".pvsyst", "studies", short_name(study_id), *relative_parts(name)])

    def output(self, name: str, data: bytes) -> None:
        _write_once(self.path(name), data)

    def write_study(self, study_id: str, name: str, data: bytes) -> None:
        _write_once(self.study_path(study_id, name), data)
