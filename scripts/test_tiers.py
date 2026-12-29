"""Inventory test modules without importing them, including the licensed tier.

Each tests/<tier>/.../test_*.py belongs to exactly one tier. Use __init__.py
at every package level so stdlib discovery and the inventory agree. Put
reusable Python helpers in tests/support, not alongside test modules.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from fnmatch import fnmatchcase
import os
from pathlib import Path
import stat
import sys


TIERS = ("unit", "integration", "live")
SUITES = {tier: (tier,) for tier in TIERS}
SUITES["all"] = ("unit", "integration")


@dataclass(frozen=True, slots=True)
class TestModule:
    tier: str
    name: str
    path: Path


def _python_files(directory: Path) -> Iterator[Path]:
    with os.scandir(directory) as entries:
        children = sorted(entries, key=lambda child: child.name)
    for child in children:
        if child.name == "__pycache__":
            continue
        if child.is_symlink():
            raise ValueError(f"Linked path in test inventory: {child.path}")
        if os.name == "nt" and child.stat(follow_symlinks=False).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"Reparse point in test inventory: {child.path}")
        if child.is_dir(follow_symlinks=False):
            yield from _python_files(Path(child.path))
        elif child.name.lower().endswith(".py") and child.name != "__init__.py":
            yield Path(child.path)


def _check_packages(root: Path, modules: list[TestModule]) -> None:
    packages = {root, *(root / tier for tier in TIERS)}
    if (root / "support").is_dir():
        packages.add(root / "support")
    for module in modules:
        directory = module.path.parent
        while directory not in packages:
            packages.add(directory)
            directory = directory.parent
    for package in sorted(packages):
        marker = package / "__init__.py"
        if not marker.is_file():
            raise ValueError(f"Missing package marker: {marker.relative_to(root.parent).as_posix()}")


def inventory(repo: Path) -> tuple[TestModule, ...]:
    """Fail on orphan files, invalid module names and aliases before filtering."""
    root = repo.resolve() / "tests"
    if root.resolve(strict=True) != root:
        raise ValueError("Linked tests root")
    for tier in TIERS:
        if not (root / tier).is_dir():
            raise ValueError(f"Missing test tier: tests/{tier}")

    modules = []
    names = set()
    files = set()
    for path in _python_files(root):
        relative = path.relative_to(root)
        tier = relative.parts[0]
        if tier == "support" and not path.name.startswith("test"):
            continue
        if tier not in TIERS or not fnmatchcase(path.name, "test_?*.py"):
            raise ValueError(f"Unclassified test file: tests/{relative.as_posix()}")
        parts = relative.with_suffix("").parts
        if not all(part.isidentifier() for part in parts):
            raise ValueError(f"Invalid test module path: {relative}")
        name = ".".join(("tests", *parts))
        metadata = path.stat()
        identity = (metadata.st_dev, metadata.st_ino)
        if name.casefold() in names or identity in files:
            raise ValueError(f"Duplicate test module: {name}")
        names.add(name.casefold())
        files.add(identity)
        modules.append(TestModule(tier, name, path))
    _check_packages(root, modules)
    return tuple(sorted(modules, key=lambda module: (TIERS.index(module.tier), module.name)))


def select_modules(
    modules: tuple[TestModule, ...], suite: str, pattern: str = "test_*.py", focus: str | None = None
) -> tuple[TestModule, ...]:
    """Intersect filters with the suite; never import a user-supplied target."""
    if suite not in SUITES:
        raise ValueError(f"Unknown test suite: {suite!r}")
    if focus is not None and not focus.strip():
        raise ValueError("--focus must not be blank")
    tiers = SUITES[suite]
    selected = []
    for module in modules:
        if module.tier not in TIERS:
            raise ValueError(f"Unassigned test module: {module.name}")
        if module.tier not in tiers or not fnmatchcase(module.path.name, pattern):
            continue
        if focus and not (module.name + ".").startswith(focus + "."):
            if not focus.startswith(module.name + "."):
                continue
        selected.append(module)
    if not selected:
        raise ValueError(f"No test modules selected for {suite} ({pattern=}, {focus=})")
    return tuple(selected)


def main() -> int:
    try:
        modules = inventory(Path(__file__).resolve().parents[1])
    except (OSError, ValueError) as error:
        print(f"Inventory error: {error}", file=sys.stderr)
        return 2
    for tier in TIERS:
        names = [module.name for module in modules if module.tier == tier]
        print(f"{tier}: {len(names)} module(s)")
        for name in names:
            print(f"  {name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
