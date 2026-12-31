"""Route checked requests to the study service without loading the native runtime."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from .registry import REGISTRY, issue
from .workspace import Workspace

if TYPE_CHECKING:
    from ..service import StudyService


def _failure(error: Exception, stage: str, field: str = "request") -> dict:
    retryable = isinstance(error, (TimeoutError, ConnectionError, BlockingIOError))
    invalid = isinstance(error, (ValueError, FileNotFoundError, FileExistsError, KeyError))
    # Use the OS reason without its machine-specific filename.
    reason = error.strerror if isinstance(error, OSError) and error.strerror else str(error)
    detail = issue(type(error).__name__, stage, field, reason or type(error).__name__, retryable)
    return {"status": "invalid" if invalid else "error", "errors": [detail]}


def _files(arguments):
    for key in ("artifact", "destination", "pricing"):
        if isinstance(arguments.get(key), str):
            yield key, arguments[key]
    for index, path in enumerate(arguments.get("paths", ())):
        yield f"paths.{index}", path
    for key in ("design", "base"):
        for index, path in enumerate(arguments.get(key, {}).get("documents", ())):
            yield f"{key}.documents.{index}", path
    for number, candidate in enumerate(arguments.get("candidates", ())):
        for index, path in enumerate(candidate.get("design", {}).get("documents", ())):
            yield f"candidates.{number}.design.documents.{index}", path


class StudyOperations:
    def __init__(self, service: StudyService, root: Path):
        self.service = service
        self.workspace = Workspace(root)

    def invoke(self, operation: str, /, **arguments) -> dict:
        method = REGISTRY[operation].method
        for field, name in _files(arguments):
            try:
                path = self.workspace.path(name)
                if field == "destination" and path.exists():
                    raise FileExistsError("Destination already exists")
            except (OSError, ValueError) as error:
                return _failure(error, "workspace", field)
        for key in ("paths", "candidates"):
            if key in arguments:
                arguments[key] = tuple(arguments[key])
        try:
            return getattr(self.service, method)(self.workspace.root, **arguments)
        except Exception as error:
            return _failure(error, method)
