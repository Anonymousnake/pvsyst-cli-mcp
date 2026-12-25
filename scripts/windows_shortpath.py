"""Run offline native handover and path guards through a real Windows 8.3 alias."""

from __future__ import annotations

import ctypes
from importlib import metadata
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve()
GROUPS = {
    "tests.unit.workflows.test_v098_revision.NativeRevisionTests": (),
    "tests.unit.workflows.test_v098_handover.HandoverTests": (
        "test_single_ground_and_roof_archives_have_optional_hashed_scope",
        "test_revision_uses_actual_manifest_identity_and_leap_year_subhourly_data",
        "test_post_parse_change_blocks_instead_of_publishing",
    ),
    "tests.unit.workflows.test_v096_native_delivery": (),
    "tests.unit.workflows.test_v096_source_paths.SourcePathTests": (
        "test_workspace_relative_source_and_bare_meter_name_reach_the_same_file",
        "test_wrong_shapes_traversal_and_reparse_points_are_not_stripped",
    ),
    "tests.unit.core.test_v096_workspace_layout.NativeLayoutTests": (),
    "tests.unit.workflows.test_engineering.EngineeringTests": (
        "test_handoff_resolves_only_verifiable_workspace_path_aliases",
    ),
    "tests.unit.workflows.test_v088_auto_provenance_and_meter_tiering.CompanionEvidenceTests": (
        "test_unnormalized_or_short_path_alias_discovers_companion",
    ),
}


def _short_path(directory: Path) -> Path:
    lookup = ctypes.WinDLL("kernel32", use_last_error=True).GetShortPathNameW
    lookup.argtypes = (ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_wchar), ctypes.c_uint32)
    lookup.restype = ctypes.c_uint32
    buffer = ctypes.create_unicode_buffer(32768)
    length = lookup(str(directory), buffer, len(buffer))
    if not 0 < length < len(buffer):
        raise RuntimeError("GetShortPathNameW failed or returned a truncated path")
    alias = Path(buffer.value)
    if (not alias.is_absolute() or alias.name.casefold() == directory.name.casefold()
            or len(alias.name) > 8 or not re.fullmatch(r"[A-Za-z0-9]+~[0-9]+", alias.name)
            or not alias.samefile(directory) or alias.resolve(strict=True) != directory):
        raise RuntimeError("no genuine 8.3 alias for the new directory; filesystem may not support short names")
    return alias


def _run_group(name: str, alias: Path, methods: tuple[str, ...] = ()) -> int:
    loader = unittest.TestLoader()
    suite = loader.loadTestsFromNames([f"{name}.{method}" for method in methods] or [name])
    expected = suite.countTestCases()
    if loader.errors or not expected:
        raise RuntimeError(f"{name}: missing or empty test group")

    parents = set()
    create = tempfile.mkdtemp

    def observe(*args, **kwargs):
        directory = create(*args, **kwargs)
        parents.add(Path(directory).parent)
        return directory

    with patch.object(tempfile, "mkdtemp", observe):
        result = unittest.TextTestRunner(verbosity=2).run(suite)
    if (not result.wasSuccessful() or result.skipped or result.expectedFailures
            or result.testsRun != expected):
        raise RuntimeError(f"{name}: expected {expected} passing tests with zero skips")
    if alias not in parents:
        raise RuntimeError(f"{name}: no fixture created through the short alias")
    return result.testsRun


def _child(directory: Path) -> None:
    alias = _short_path(directory)
    if Path(tempfile.gettempdir()) != alias or Path.cwd() != alias:
        raise RuntimeError("child temp or working directory did not retain the short alias")

    import pvsyst_auto

    installed = metadata.distribution("pvsyst-cli-mcp")
    module = "pvsyst_auto/__init__.py"
    if (module not in map(str, installed.files or ())
            or not Path(installed.locate_file(module)).samefile(pvsyst_auto.__file__)):
        raise RuntimeError("expected pvsyst_auto from the installed wheel")
    sys.path.insert(0, str(SCRIPT.parents[1]))
    count = sum(_run_group(name, alias, methods) for name, methods in GROUPS.items())
    print(f"{alias.name}:{count}")


def _gate() -> None:
    with tempfile.TemporaryDirectory(prefix="PVsyst native été ") as temporary:
        directory = Path(temporary).resolve(strict=True)
        alias = _short_path(directory)
        env = dict(os.environ, TMPDIR=str(alias), TEMP=str(alias), TMP=str(alias),
                   PVSYST_TEST_INSTALLED="1", PYTHONDONTWRITEBYTECODE="1")
        child = subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", str(SCRIPT), "--child", str(directory)],
            cwd=alias, env=env, stdout=subprocess.PIPE, text=True, encoding="utf-8", timeout=300,
        )
        receipt = re.fullmatch(re.escape(alias.name) + r":([1-9][0-9]*)", child.stdout.strip())
        if child.returncode or not receipt:
            raise RuntimeError(f"child did not confirm a passing short-path run (exit {child.returncode})")
        print(f"Verified Windows 8.3 alias {alias.name}: {receipt[1]} tests passed, zero skips")


def main() -> int:
    try:
        if sys.platform != "win32":
            raise RuntimeError("requires Windows with real 8.3 aliases")
        if len(sys.argv) == 3 and sys.argv[1] == "--child":
            _child(Path(sys.argv[2]))
        elif len(sys.argv) == 1:
            _gate()
        else:
            raise RuntimeError("unexpected arguments")
    except (RuntimeError, OSError, ImportError, subprocess.TimeoutExpired) as error:
        print(f"Windows short-path gate failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
