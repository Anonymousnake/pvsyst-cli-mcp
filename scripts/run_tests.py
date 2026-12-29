"""Run unittest from a source checkout. Exit 1 for failures/skips, 2 for bad selection or discovery."""

from __future__ import annotations

import argparse
from collections.abc import Iterator
import os
from pathlib import Path
import sys
import traceback
import unittest


REPO = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(REPO))
    if os.environ.get("PVSYST_TEST_INSTALLED") != "1":
        sys.path.insert(1, str(REPO / "src"))

from scripts import test_tiers


class StrictResult(unittest.TextTestResult):
    def wasSuccessful(self) -> bool:
        return super().wasSuccessful() and not self.skipped

    def printErrors(self) -> None:
        super().printErrors()
        for case, reason in self.skipped:
            self.stream.writeln(f"SKIP: {case.id()}: {reason}")


def _cases(suite: unittest.TestSuite) -> Iterator[unittest.TestCase]:
    for member in suite:
        if isinstance(member, unittest.TestSuite):
            yield from _cases(member)
        else:
            yield member


def discover(modules: tuple[test_tiers.TestModule, ...], focus: str | None) -> unittest.TestSuite:
    loader = unittest.TestLoader()
    selected = unittest.TestSuite()
    seen = set()
    for entry in modules:
        suite = loader.loadTestsFromName(entry.name)
        if loader.errors:
            raise ValueError("\n".join(loader.errors))
        module = sys.modules[entry.name]
        if Path(module.__file__).resolve() != entry.path:
            raise ValueError(f"Wrong source for {entry.name}: {module.__file__}")
        if not suite.countTestCases():
            raise ValueError(f"No tests discovered in {entry.name}")
        for case in _cases(suite):
            identity = case.id()
            if identity in seen:
                raise ValueError(f"Duplicate test ID: {identity}")
            seen.add(identity)
            if not focus or (identity + ".").startswith(focus + "."):
                selected.addTest(case)
    if not selected.countTestCases():
        raise ValueError(f"No test cases selected ({focus=})")
    return selected


def _arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--suite", choices=tuple(test_tiers.SUITES), default="unit",
        help="Default: unit. all runs unit and integration only.",
    )
    parser.add_argument("--allow-live", action="store_true", help="Authorize --suite live only")
    parser.add_argument("--workers", type=int, choices=(1,), default=1, help="Single-process execution")
    parser.add_argument("--pattern", default="test_*.py", help="Case-sensitive module filename glob")
    parser.add_argument("--focus", help="Dotted package, module, class or method ID")
    parser.add_argument("--list", action="store_true", help="Discover and list case IDs without running")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    if (args.suite == "live") != args.allow_live:
        parser.error("--suite live and --allow-live must be specified together")
    return args


def main(argv: list[str] | None = None) -> int:
    args = _arguments(argv)
    try:
        ledger = test_tiers.inventory(REPO)
        modules = test_tiers.select_modules(ledger, args.suite, args.pattern, args.focus)
    except (OSError, ValueError) as error:
        print(f"Selection error: {error}", file=sys.stderr)
        return 2

    counts = []
    for tier in test_tiers.SUITES[args.suite]:
        count = sum(entry.tier == tier for entry in modules)
        counts.append(f"{tier}={count}")
    print("Selected modules: " + ", ".join(counts), file=sys.stderr, flush=True)
    try:
        suite = discover(modules, args.focus)
    except (Exception, SystemExit):
        print("Discovery error:", file=sys.stderr)
        traceback.print_exc()
        return 2
    if args.list:
        for case in suite:
            print(case.id())
        return 0

    expected = suite.countTestCases()
    runner = unittest.TextTestRunner(verbosity=2 if args.verbose else 1, resultclass=StrictResult)
    try:
        result = runner.run(suite)
    except SystemExit:
        print("Incomplete run: unexpected process exit during testing", file=sys.stderr)
        traceback.print_exc()
        return 1
    if result.testsRun != expected:
        print(f"Incomplete run: {result.testsRun} of {expected} cases started", file=sys.stderr)
        return 1
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    if os.environ.get("PVSYST_TEST_INSTALLED") != "1":
        os.environ["PYTHONPATH"] = os.pathsep.join(sys.path[:2])
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    raise SystemExit(main())
