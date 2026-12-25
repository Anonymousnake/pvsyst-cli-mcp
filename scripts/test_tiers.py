"""Offline suite membership and change-impact selection for run_tests.py."""
from __future__ import annotations

from collections import deque
from collections.abc import Callable
from pathlib import Path


ACCEPTANCE = "tests/unit/acceptance"
REQUIRED_ACCEPTANCE = frozenset({"test_physics.py", "test_sources.py", "test_delivery.py"})
SUITES: dict[str, list[str]] = {
    "core": ["tests/unit/core"],
    "energy": ["tests/unit/energy"],
    "weather": ["tests/unit/weather"],
    "workflows": ["tests/unit/workflows"],
    "unit": ["tests/unit"],
    "numeric": [
        "tests/unit/core/test_v080_roof_gable_geom.py",
        "tests/unit/workflows/test_v087_calendar_economics_guards.py",
    ],
    "platform": [
        "tests/unit/core/test_native_profile.py",
        "tests/unit/core/test_rust_parity.py",
        "tests/unit/core/test_windows_shortpath.py",
        "tests/unit/workflows/test_v096_source_paths.py",
    ],
    "acceptance": [ACCEPTANCE],
    "fast": [
        ACCEPTANCE,
        "tests/unit/core/test_native_profile.py",
        "tests/unit/core/test_v077_voltage_catalog.py",
        "tests/unit/core/test_v0862_project_validation_guards.py",
    ],
    "related": [
        "tests/unit/energy/test_v096_meter_coverage.py",
        "tests/unit/workflows/test_v096_decision_consistency.py",
        "tests/unit/workflows/test_v096_grid_export.py",
        "tests/unit/workflows/test_v097_geometry_area.py",
        "tests/unit/workflows/test_v098_scope.py",
        "tests/unit/workflows/test_v098_handover.py",
        "tests/unit/workflows/test_v098_revision.py",
        "tests/unit/workflows/test_v098_tables.py",
    ],
    "mcp": [
        "tests/integration/test_mcp_tools.py",
        "tests/integration/test_meter_comparison.py",
        "tests/integration/test_native_outputs.py",
        "tests/integration/test_source_design.py",
    ],
    "integration": ["tests/integration"],
    "e2e": ["tests/e2e"],
    "all": ["tests/unit", "tests/integration"],
}

TIERS = {
    "small": ("fast",),
    "medium": ("fast", "related"),
    "offline": ("all",),
}

ALWAYS_GUARD_MODULES = (
    "tests.unit.core.test_architecture_guards",
    "tests.unit.core.test_mcp_schema_budget",
)
LIVE_MODULE = "tests.integration.test_live_btr_and_pan_cli"
DEPENDENCY_HUB_MODULES = frozenset({
    "pvsyst_auto",
    "pvsyst_auto.api",
    "pvsyst_auto.api.context",
    "pvsyst_auto.project.variants",
})

DependencyIndex = tuple[dict[str, set[str]], dict[str, set[str]]]


def suite_targets(suite: str, tier: str | None) -> list[str]:
    names = TIERS[tier] if tier else (suite,)
    return list(dict.fromkeys(target for name in names for target in SUITES[name]))


def discover_test_modules(repo: Path, targets: list[str]) -> list[str]:
    modules: dict[str, None] = {}
    for target in targets:
        path = repo / target
        if path.suffix == ".py":
            if not path.is_file():
                raise SystemExit(f"Missing test target: {target}")
            files = [path]
        else:
            files = sorted(path.rglob("test_*.py"))
            if target == ACCEPTANCE:
                missing = REQUIRED_ACCEPTANCE.difference(file.name for file in files if file.parent == path)
                if missing:
                    raise SystemExit(f"Missing engineering checks: {', '.join(sorted(missing))}")
        for file_path in files:
            module = ".".join(file_path.relative_to(repo).with_suffix("").parts)
            if module != LIVE_MODULE:
                modules[module] = None
    return list(modules)


def _impacted_tests(source: str, changed: set[str], index: DependencyIndex) -> set[str]:
    reverse_src, src_to_tests = index
    pending = deque([source])
    visited: set[str] = set()
    hits: set[str] = set()
    while pending:
        module = pending.popleft()
        if module in visited:
            continue
        visited.add(module)
        hits.update(src_to_tests.get(module, ()))
        for dependent in reverse_src.get(module, ()):
            hub = dependent in DEPENDENCY_HUB_MODULES or dependent.startswith("pvsyst_auto.api.")
            if not hub or dependent in changed:
                pending.append(dependent)
    hits.discard(LIVE_MODULE)
    return hits


def select_changed_modules(
    repo: Path, changed_paths: list[str], build_index: Callable[[], DependencyIndex],
) -> tuple[list[str], str]:
    mandatory = set(ALWAYS_GUARD_MODULES)
    mandatory.update(discover_test_modules(repo, SUITES["acceptance"]))
    selected = mandatory.copy()
    sources: set[str] = set()
    fallback = "no changed paths" if not changed_paths else ""
    for relative in changed_paths:
        path = relative.replace("\\", "/")
        file_path = repo / path
        if path in ("tests/_fixtures.py", "pyproject.toml"):
            fallback = f"shared file changed ({path})"
        elif path in ("scripts/run_tests.py", "scripts/test_tiers.py", "scripts/ci_checks.py"):
            selected.update((
                "tests.unit.core.test_test_runner",
                "tests.unit.core.test_test_tiers",
                "tests.integration.test_mcp_entrypoint",
            ))
        elif path.startswith("rust/pvsyst_core_rs/"):
            selected.update(discover_test_modules(repo, SUITES["core"]))
        elif path == "docs/tool-reference.md":
            selected.add("tests.integration.test_mcp_entrypoint")
        elif path.startswith("tests/evals/"):
            selected.add("tests.unit.core.test_tool_routing_eval")
        elif path.startswith(("tests/unit/", "tests/integration/")) and file_path.match("test_*.py"):
            if file_path.is_file():
                selected.update(discover_test_modules(repo, [path]))
            else:
                fallback = f"deleted test module ({path})"
        elif path.startswith("src/pvsyst_auto/") and path.endswith(".py"):
            if not file_path.is_file():
                fallback = f"deleted source module ({path})"
                continue
            parts = Path(path).relative_to("src").with_suffix("").parts
            module = ".".join(parts[:-1] if parts[-1] == "__init__" else parts)
            if parts[-1] == "__init__" or module in DEPENDENCY_HUB_MODULES:
                fallback = f"shared source module ({path})"
            sources.add(module)
        else:
            fallback = f"unmapped change ({path})"

    if sources:
        index = build_index()
        for source in sorted(sources):
            hits = _impacted_tests(source, sources, index)
            if hits <= mandatory and not fallback:
                fallback = f"{source} had no non-hub test edges beyond mandatory checks"
            selected.update(hits)

    if fallback:
        selected.update(discover_test_modules(repo, SUITES["unit"]))
        return sorted(selected), f"{fallback} -> unit suite plus impacted tests"
    return sorted(selected), f"{len(changed_paths)} changed path(s) -> {len(selected)} impacted module(s)"
