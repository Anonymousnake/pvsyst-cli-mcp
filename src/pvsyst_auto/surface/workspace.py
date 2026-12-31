"""Workspace paths and write-once study files."""

from pathlib import Path, PureWindowsPath
from tempfile import NamedTemporaryFile

from ..service import checked_workspace_path, publish_new_file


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
        publish_new_file(temporary, path, data)
    finally:
        temporary.unlink(missing_ok=True)


class Workspace:
    def __init__(self, root: Path):
        self.root = Path(root).resolve(strict=True)
        if not self.root.is_dir():
            raise ValueError("Select a workspace directory")

    def _checked(self, parts: list[str], *, internal: bool = False) -> Path:
        return checked_workspace_path(self.root, parts, internal=internal)

    def path(self, name: str) -> Path:
        return self._checked(relative_parts(name))

    def study_path(self, study_id: str, name: str) -> Path:
        return self._checked([".pvsyst", "studies", short_name(study_id), *relative_parts(name)], internal=True)

    def output(self, name: str, data: bytes) -> None:
        _write_once(self.path(name), data)

    def write_study(self, study_id: str, name: str, data: bytes) -> None:
        _write_once(self.study_path(study_id, name), data)
