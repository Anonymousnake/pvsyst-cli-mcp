"""Disposable test files and Python subprocesses with a private user profile."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


REPO = Path(__file__).resolve().parents[2]


def fixture_policy(policy: dict, root: Path | None = None) -> dict:
    """Pin synthetic trees to the running parser without changing the checkout's release policy."""
    scoped = dict(policy, python_ast=f"{sys.version_info.major}.{sys.version_info.minor}")
    if root is not None:
        target = root / "docs/v2/guardrails-policy.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(scoped), encoding="utf-8")
    return scoped


@dataclass(frozen=True, slots=True)
class Workspace:
    root: Path

    def write_text(self, relative: str | Path, text: str) -> Path:
        name = Path(relative)
        target = (self.root / name).resolve()
        if name.anchor or ".." in name.parts or not target.is_relative_to(self.root):
            raise ValueError(f"Expected a relative workspace path: {name}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")
        return target

    def environment(self) -> dict[str, str]:
        home = self.root / "profile"
        temporary = self.root / "temp"
        roaming = home / "AppData" / "Roaming"
        local = home / "AppData" / "Local"
        for directory in (temporary, roaming, local):
            directory.mkdir(parents=True, exist_ok=True)
        inherited = ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "LANG", "LC_ALL")
        return {
            **{key: os.environ[key] for key in inherited if key in os.environ},
            "PATH": str(Path(sys.executable).parent),
            "HOME": str(home),
            "USERPROFILE": str(home),
            "HOMEDRIVE": home.drive,
            "HOMEPATH": str(home)[len(home.drive):],
            "APPDATA": str(roaming),
            "LOCALAPPDATA": str(local),
            "TMP": str(temporary),
            "TEMP": str(temporary),
            "TMPDIR": str(temporary),
            "PYTHONPATH": os.pathsep.join((str(REPO), str(REPO / "src"))),
            "PYTHONNOUSERSITE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUTF8": "1",
        }

    def run_python(
        self, *args: str | Path, stdin: str = "", timeout: float = 10.0
    ) -> subprocess.CompletedProcess[str]:
        """Keep exit status, stdout and stderr separate, without a shell or console window."""
        return subprocess.run(
            [sys.executable, "-B", "-s", "-X", "utf8", *args],
            cwd=self.root,
            env=self.environment(),
            input=stdin,
            capture_output=True,
            encoding="utf-8",
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )


def seed_checkout(workspace: Workspace) -> Path:
    repo = workspace.root / "checkout"
    for package in ("tests", "tests/unit", "tests/integration", "tests/live"):
        directory = repo / package
        directory.mkdir(parents=True)
        (directory / "__init__.py").touch()
    return repo


@contextmanager
def temporary_workspace() -> Iterator[Workspace]:
    with tempfile.TemporaryDirectory(prefix="test workspace ") as directory:
        yield Workspace(Path(directory).resolve())
