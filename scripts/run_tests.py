"""Split, parallel, and change-aware zero-dependency test runner."""
from __future__ import annotations

import argparse
import ast
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
import importlib.util
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import unittest

REPO = Path(__file__).resolve().parents[1]

SUITES: dict[str, list[str]] = {
    "core": ["tests/unit/core"],
    "energy": ["tests/unit/energy"],
    "weather": ["tests/unit/weather"],
    "workflows": ["tests/unit/workflows"],
    "unit": ["tests/unit"],
    "fast": ["tests/unit"],
    "mcp": [
        "tests/integration/test_mcp_tools.py",
        "tests/integration/test_meter_comparison.py",
        "tests/integration/test_native_outputs.py",
        "tests/integration/test_source_design.py",
    ],
    "integration": ["tests/integration"],
    "e2e": ["tests/e2e"],
}

ALWAYS_GUARD_MODULES: tuple[str, ...] = (
    "tests.unit.core.test_architecture_guards",
    "tests.unit.core.test_mcp_schema_budget",
)

# Modules that explicitly assert real os.fsync durability/ordering behavior.
REAL_FSYNC_MODULES: frozenset[str] = frozenset({
    "tests.unit.core.test_pvsyst",
})

# Hub modules that re-export or register wide surfaces; do not traverse through them in --changed unless directly edited.
DEPENDENCY_HUB_MODULES: frozenset[str] = frozenset({
    "pvsyst_auto",
    "pvsyst_auto.api",
    "pvsyst_auto.api.context",
    "pvsyst_auto.project.variants",
})

# Multi-class heavy modules sharded by TestCase class so they run across cores while keeping per-class cache locality.
SHARD_BY_CLASS_MODULES: frozenset[str] = frozenset({
    "tests.unit.weather.test_weather",
    "tests.integration.test_mcp_entrypoint",
    "tests.integration.test_mcp_tools",
    "tests.unit.core.test_variants",
})

# Only shard mega-case single-class modules whose individual methods exceed 20s.
SHARD_BY_METHOD_MODULES: frozenset[str] = frozenset({
    "tests.unit.workflows.test_design_selector",
})

# Schedule heavier modules first to minimize parallel tail latency.
HEAVY_MODULE_PRIORITY: dict[str, int] = {
    "tests.unit.weather.test_weather": 105,
    "tests.unit.workflows.test_design_selector": 102,
    "tests.integration.test_mcp_entrypoint": 100,
    "tests.integration.test_mcp_tools": 95,
    "tests.unit.workflows.test_excel_report": 90,
    "tests.unit.workflows.test_report": 85,
    "tests.unit.core.test_variants": 80,
    "tests.unit.core.test_pvsyst": 78,
    "tests.unit.workflows.test_simulation": 76,
    "tests.unit.workflows.test_optimize": 74,
    "tests.unit.workflows.test_design_flow": 72,
    "tests.unit.core.test_components": 70,
    "tests.unit.core.test_bifacial_utility": 68,
    "tests.unit.workflows.test_p50_and_horizon": 66,
    "tests.unit.workflows.test_repower": 62,
    "tests.unit.core.test_grid": 60,
}

_ORIG_DISCOVER = unittest.TestLoader.discover
_ORIG_RUNNER_RUN = unittest.TextTestRunner.run


def _configure_sys_path() -> None:
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    if os.environ.get("PVSYST_TEST_INSTALLED") != "1":
        src = str(REPO / "src")
        if src in sys.path:
            sys.path.remove(src)
        sys.path.insert(0, src)


def _path_to_module(path: Path) -> str:
    return ".".join(path.resolve().relative_to(REPO).with_suffix("").parts)


def discover_test_modules(targets: list[str]) -> list[str]:
    seen: set[str] = set()
    modules: list[str] = []
    for target in targets:
        path = REPO / target
        if path.is_file():
            mod = _path_to_module(path)
            if mod not in seen:
                seen.add(mod)
                modules.append(mod)
        elif path.is_dir():
            for py in sorted(path.rglob("test_*.py")):
                mod = _path_to_module(py)
                if mod not in seen:
                    seen.add(mod)
                    modules.append(mod)
    return modules


def load_ci_excluded_classes() -> dict[str, set[str]]:
    ci_path = REPO / "scripts" / "ci_checks.py"
    if not ci_path.is_file():
        return {}
    spec = importlib.util.spec_from_file_location("_ci_checks_meta", ci_path)
    if spec is None or spec.loader is None:
        return {}
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    excluded: dict[str, set[str]] = defaultdict(set)
    for entry in mod.discover_ci_suites():
        if "." in entry:
            mod_name, cls_name = entry.rsplit(".", 1)
            excluded[mod_name].add(cls_name)
    return dict(excluded)


def _module_test_layout(module_name: str) -> dict[str, list[str]] | None:
    rel = Path(*module_name.split(".")).with_suffix(".py")
    file_path = REPO / rel
    if not file_path.is_file():
        return None
    try:
        tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
    except (OSError, SyntaxError):
        return None
    layout: dict[str, list[str]] = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            methods = [
                item.name
                for item in node.body
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name.startswith("test_")
            ]
            if methods:
                layout[node.name] = methods
    return layout


def _module_test_classes(module_name: str) -> set[str] | None:
    layout = _module_test_layout(module_name)
    return set(layout) if layout is not None else None


def filter_suite_excluding_classes(suite: unittest.TestSuite, excluded_classes: set[str]) -> unittest.TestSuite:
    if not excluded_classes:
        return suite
    filtered = unittest.TestSuite()
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            sub = filter_suite_excluding_classes(item, excluded_classes)
            if sub.countTestCases() > 0:
                filtered.addTest(sub)
        elif item.__class__.__name__ not in excluded_classes:
            filtered.addTest(item)
    return filtered


def _iter_imported_modules(file_path: Path, pkg_name: str) -> set[str]:
    try:
        tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
    except (OSError, SyntaxError):
        return set()
    imports: set[str] = set()
    pkg_parts = pkg_name.split(".")
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level > 0:
                trim = node.level - 1
                if trim == 0:
                    prefix = pkg_parts
                elif trim <= len(pkg_parts):
                    prefix = pkg_parts[:-trim]
                else:
                    prefix = []
                full_base = ".".join([*prefix, *([base] if base else [])])
            else:
                full_base = base
            if full_base:
                imports.add(full_base)
                for alias in node.names:
                    if alias.name != "*":
                        imports.add(f"{full_base}.{alias.name}")
    return imports


@lru_cache(maxsize=1)
def _build_dependency_index() -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Return (src_reverse_deps, src_to_tests) mapping module -> dependent modules."""
    src_root = REPO / "src" / "pvsyst_auto"
    src_modules: dict[str, Path] = {}
    for py in src_root.rglob("*.py"):
        rel = py.relative_to(REPO / "src").with_suffix("")
        parts = list(rel.parts)
        if parts[-1] == "__init__":
            parts = parts[:-1]
        src_modules[".".join(parts)] = py

    reverse_src: dict[str, set[str]] = defaultdict(set)
    for mod, py in src_modules.items():
        pkg = mod if py.name == "__init__.py" else mod.rsplit(".", 1)[0]
        for target in _iter_imported_modules(py, pkg):
            cur = target
            while cur:
                if cur in src_modules:
                    reverse_src[cur].add(mod)
                    break
                if "." not in cur:
                    break
                cur = cur.rsplit(".", 1)[0]

    src_to_tests: dict[str, set[str]] = defaultdict(set)
    for base in ("tests/unit", "tests/integration"):
        base_dir = REPO / base
        if not base_dir.is_dir():
            continue
        for py in base_dir.rglob("test_*.py"):
            tmod = _path_to_module(py)
            pkg = tmod.rsplit(".", 1)[0]
            for target in _iter_imported_modules(py, pkg):
                cur = target
                while cur:
                    if cur in src_modules:
                        src_to_tests[cur].add(tmod)
                        break
                    if "." not in cur:
                        break
                    cur = cur.rsplit(".", 1)[0]
    return reverse_src, src_to_tests


def _parse_porcelain_z(raw: bytes) -> list[str]:
    """Parse `git status --porcelain=v1 -z -uall` output, retaining both rename/copy paths."""
    paths: list[str] = []
    tokens = raw.split(b"\0")
    i = 0
    while i < len(tokens):
        entry = tokens[i]
        i += 1
        if not entry or len(entry) < 4:
            continue
        status = entry[:2].decode("ascii", errors="replace")
        path_a = entry[3:].decode("utf-8", errors="surrogateescape").replace("\\", "/")
        if path_a:
            paths.append(path_a)
        if ("R" in status or "C" in status) and i < len(tokens):
            path_b = tokens[i].decode("utf-8", errors="surrogateescape").replace("\\", "/")
            i += 1
            if path_b:
                paths.append(path_b)
    return paths


def get_changed_files(base_ref: str | None) -> list[str]:
    changed: set[str] = set()

    def _git_bytes(*cmd: str, required: bool = False, label: str = "") -> bytes:
        proc = subprocess.run(
            ["git", *cmd],
            cwd=str(REPO),
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0:
            if required:
                err = proc.stderr.decode("utf-8", errors="replace").strip()
                raise SystemExit(f"git {' '.join(cmd)} failed{f' ({label})' if label else ''}: {err or proc.returncode}")
            return b""
        return proc.stdout

    def _nul_paths(raw: bytes) -> list[str]:
        return [
            tok.decode("utf-8", errors="surrogateescape").replace("\\", "/")
            for tok in raw.split(b"\0")
            if tok
        ]

    changed.update(_parse_porcelain_z(_git_bytes("status", "--porcelain=v1", "-z", "-uall", required=True)))
    changed.update(_nul_paths(_git_bytes("diff", "--name-only", "-z", "--cached", "--no-renames", required=True)))
    if base_ref and base_ref != "__AUTO__":
        changed.update(
            _nul_paths(
                _git_bytes(
                    "diff", "--name-only", "-z", "--no-renames", f"{base_ref}...HEAD",
                    required=True, label=f"base_ref={base_ref!r}",
                )
            )
        )
    elif not changed:
        changed.update(_nul_paths(_git_bytes("diff", "--name-only", "-z", "--no-renames", "HEAD~1..HEAD")))
    return sorted(changed)


def select_changed_modules(changed_paths: list[str]) -> tuple[list[str], str]:
    selected: set[str] = set(ALWAYS_GUARD_MODULES)
    changed_src_mods: set[str] = set()

    for rel in changed_paths:
        norm = rel.replace("\\", "/")
        if norm in ("tests/_fixtures.py", "pyproject.toml"):
            return discover_test_modules(SUITES["fast"]), f"shared file changed ({norm}) -> fast suite"
        if norm in ("scripts/run_tests.py", "scripts/ci_checks.py"):
            selected.add("tests.unit.core.test_test_runner")
            selected.add("tests.integration.test_mcp_entrypoint")
        elif norm.startswith("rust/pvsyst_core_rs/"):
            # The core suite includes test_rust_parity as well as the Python callers.
            selected.update(discover_test_modules(SUITES["core"]))
        elif norm == "docs/tool-reference.md":
            selected.add("tests.integration.test_mcp_entrypoint")
        elif norm.startswith("tests/evals/"):
            selected.add("tests.unit.core.test_tool_routing_eval")
        elif norm.startswith("tests/") and not norm.startswith("tests/e2e/") and norm.endswith(".py"):
            if Path(norm).name.startswith("test_") and (REPO / norm).is_file():
                selected.add(_path_to_module(REPO / norm))
        elif norm.startswith("src/pvsyst_auto/") and norm.endswith(".py"):
            if not (REPO / norm).is_file():
                return discover_test_modules(SUITES["fast"]), f"deleted source module ({norm}) -> fast suite"
            parts = list(Path(norm).relative_to("src").with_suffix("").parts)
            if parts[-1] == "__init__":
                parts = parts[:-1]
            changed_src_mods.add(".".join(parts))

    if changed_src_mods:
        reverse_src, src_to_tests = _build_dependency_index()
        impacted: set[str] = set()
        queue_bfs: deque[str] = deque(changed_src_mods)
        while queue_bfs:
            mod = queue_bfs.popleft()
            if mod in impacted:
                continue
            impacted.add(mod)
            for dep in reverse_src.get(mod, ()):
                if dep in impacted:
                    continue
                if (dep in DEPENDENCY_HUB_MODULES or dep.startswith("pvsyst_auto.api.")) and dep not in changed_src_mods:
                    continue
                queue_bfs.append(dep)
        src_hits: set[str] = set()
        for mod in impacted:
            src_hits.update(src_to_tests.get(mod, ()))
        if not src_hits:
            return discover_test_modules(SUITES["fast"]), (
                f"{len(changed_paths)} changed path(s) had no non-hub test edges -> fast suite"
            )
        selected.update(src_hits)

    ordered = sorted(selected)
    reason = f"{len(changed_paths)} changed path(s) -> {len(ordered)} impacted module(s)"
    return ordered, reason


def _parse_workers(raw: str, work_count: int) -> int:
    if raw == "auto":
        # Windows NTFS + Defender real-time scanning contends heavily above 6 concurrent writers.
        cap = 6 if os.name == "nt" else 8
        default = min(cap, max(1, os.cpu_count() or 1))
        return max(1, min(default, max(1, work_count)))
    try:
        n = int(raw)
    except ValueError as exc:
        raise SystemExit(f"Invalid --workers value: {raw!r}") from exc
    if n < 1:
        raise SystemExit("--workers must be >= 1 or 'auto'")
    return min(n, max(1, work_count))


class _CompletedResult(unittest.TestResult):
    # Fixture skips do not increment testsRun and one test can skip multiple
    # subtests. Count actual successful outcomes instead of subtracting skips.
    successes = 0

    def addSuccess(self, test: unittest.TestCase) -> None:
        super().addSuccess(test)
        self.successes += 1

    @property
    def completed(self) -> int:
        return self.successes + len(self.expectedFailures)


class _TextResult(_CompletedResult, unittest.TextTestResult):
    """Apply the same completion check to the serial text runner."""


class _TimedResult(_CompletedResult):
    def __init__(self) -> None:
        super().__init__()
        self.timings: list[tuple[float, str]] = []
        self._t0: float = 0.0

    def startTest(self, test: unittest.TestCase) -> None:
        super().startTest(test)
        self._t0 = time.perf_counter()

    def stopTest(self, test: unittest.TestCase) -> None:
        self.timings.append((time.perf_counter() - self._t0, test.id()))
        super().stopTest(test)


_REAL_FSYNC_ORIG = os.fsync


def _worker_init(real_fsync: bool) -> None:
    _configure_sys_path()
    if not real_fsync:
        os.fsync = lambda _fd: None  # type: ignore[assignment]


def _execute_target_in_worker(target_name: str, exclude_classes: tuple[str, ...], real_fsync: bool) -> dict:
    _configure_sys_path()
    is_real_fsync = real_fsync or any(
        target_name == m or target_name.startswith(m + ".") for m in REAL_FSYNC_MODULES
    )
    prev_fsync = os.fsync
    os.fsync = _REAL_FSYNC_ORIG if is_real_fsync else (lambda _fd: None)  # type: ignore[assignment]
    t0 = time.perf_counter()
    try:
        loader = unittest.TestLoader()
        suite = loader.loadTestsFromName(target_name)
        if exclude_classes:
            suite = filter_suite_excluding_classes(suite, set(exclude_classes))
        res = _TimedResult()
        suite.run(res)
        return {
            "module": target_name,
            "elapsed": round(time.perf_counter() - t0, 4),
            "tests_run": res.testsRun,
            "completed": res.completed,
            "failures": [(t.id(), tb) for t, tb in res.failures],
            "errors": [(t.id(), tb) for t, tb in res.errors],
            "unexpected_successes": [t.id() for t in res.unexpectedSuccesses],
            "skipped": [(t.id(), reason) for t, reason in res.skipped],
            "timings": [(round(dt, 4), tid) for dt, tid in res.timings],
        }
    except BaseException:
        return {
            "module": target_name,
            "elapsed": round(time.perf_counter() - t0, 4),
            "tests_run": 0,
            "failures": [],
            "errors": [(target_name, traceback.format_exc())],
            "unexpected_successes": [],
            "skipped": [],
            "timings": [],
        }
    finally:
        os.fsync = prev_fsync


def _run_worker_loop(real_fsync: bool) -> int:
    _configure_sys_path()
    # Detach JSON protocol stdin/stdout onto duplicated fds so tests keep real filenos and cannot read protocol stdin.
    sys.stdout.flush()
    proto_in_fd = os.dup(0)
    proto_out_fd = os.dup(1)
    devnull_r = os.open(os.devnull, os.O_RDONLY)
    devnull_w = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull_r, 0)
    os.dup2(devnull_w, 1)
    os.close(devnull_r)
    os.close(devnull_w)
    protocol_in = os.fdopen(proto_in_fd, "rb", buffering=0)
    protocol_out = os.fdopen(proto_out_fd, "w", encoding="utf-8")
    try:
        while True:
            raw_b = protocol_in.readline()
            if not raw_b:
                break
            line = raw_b.decode("utf-8").strip()
            if not line:
                continue
            req = json.loads(line)
            payload = _execute_target_in_worker(
                req["target"],
                tuple(req.get("exclude", ())),
                bool(req.get("real_fsync", real_fsync)),
            )
            protocol_out.write(json.dumps(payload, ensure_ascii=True) + "\n")
            protocol_out.flush()
    finally:
        for stream in (protocol_in, protocol_out):
            try:
                stream.close()
            except OSError:
                pass
    return 0


def _run_worker(target_name: str, out_path: Path, exclude_classes: set[str], real_fsync: bool) -> int:
    payload = _execute_target_in_worker(target_name, tuple(sorted(exclude_classes)), real_fsync)
    out_path.write_text(json.dumps(payload), encoding="utf-8")
    return 0


def _print_timings(rows: list[dict], top_n: int) -> None:
    if top_n <= 0:
        return
    print(f"\n--- Top {top_n} slowest modules ---")
    for r in sorted(rows, key=lambda x: x["elapsed"], reverse=True)[:top_n]:
        print(f"  {r['elapsed']:6.2f}s  ({r['tests_run']:2d} tests)  {r['module']}")
    cases = sorted(
        ((dt, tid) for r in rows for dt, tid in r.get("timings", ())),
        reverse=True,
    )
    print(f"\n--- Top {top_n} slowest test cases ---")
    for dt, tid in cases[:top_n]:
        print(f"  {dt:6.2f}s  {tid}")


DEFAULT_REQUEST_TIMEOUT_SEC = 300.0
_STDERR_TAIL_BYTES = 4096


def _read_stderr_tail(err_path: Path) -> str:
    try:
        with err_path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - _STDERR_TAIL_BYTES))
            data = fh.read(_STDERR_TAIL_BYTES)
        text = data.decode("utf-8", errors="replace").strip()
        return f"\nWorker stderr tail:\n{text}" if text else ""
    except OSError:
        return ""


def _run_parallel(
    modules: list[str],
    *,
    workers: int,
    excluded_map: dict[str, set[str]],
    verbose: bool,
    timings_n: int,
    real_fsync: bool,
    request_timeout: float = DEFAULT_REQUEST_TIMEOUT_SEC,
) -> int:
    # Skip modules whose every TestCase class is excluded, and shard heavy modules across workers.
    work_items: list[tuple[str, set[str], int]] = []
    skipped_modules = 0
    for mod in modules:
        excl = excluded_map.get(mod, set())
        layout = _module_test_layout(mod)
        if excl and layout is not None and set(layout).issubset(excl):
            skipped_modules += 1
            continue
        prio = HEAVY_MODULE_PRIORITY.get(mod, 0)
        if workers > 1 and layout and mod in SHARD_BY_METHOD_MODULES:
            for cls_name, methods in layout.items():
                if cls_name in excl:
                    continue
                for method in methods:
                    work_items.append((f"{mod}.{cls_name}.{method}", set(), prio))
        elif workers > 1 and layout and mod in SHARD_BY_CLASS_MODULES:
            for cls_name in layout:
                if cls_name in excl:
                    continue
                work_items.append((f"{mod}.{cls_name}", set(), prio))
        else:
            work_items.append((mod, excl, prio))

    if not work_items:
        print("No tests selected after filtering.")
        return 1

    work_items.sort(key=lambda item: (-item[2], item[0]))
    effective_workers = min(workers, len(work_items))
    t_wall = time.perf_counter()
    rows: list[dict] = []

    if effective_workers == 1:
        for target, excl, _prio in work_items:
            row = _execute_target_in_worker(target, tuple(sorted(excl)), real_fsync)
            rows.append(row)
            status = (
                "OK"
                if not row["failures"] and not row["errors"] and not row.get("unexpected_successes")
                else "FAIL"
            )
            if verbose or status != "OK":
                print(
                    f"[{status}] {row['elapsed']:5.2f}s  ({row['tests_run']:2d} tests)  {row['module']}",
                    flush=True,
                )
    else:
        task_q: queue.Queue[tuple[str, set[str]]] = queue.Queue()
        for target, excl, _prio in work_items:
            task_q.put((target, excl))
        print_lock = threading.Lock()
        script_path = str(Path(__file__).resolve())
        base_cmd = [sys.executable, script_path, "--_worker-loop"]
        if real_fsync:
            base_cmd.append("--real-fsync")
        worker_env = os.environ.copy()

        with tempfile.TemporaryDirectory(prefix="pvsyst_test_stderr_") as err_dir:
            err_root = Path(err_dir)

            def _worker_thread(worker_idx: int) -> list[dict]:
                local_rows: list[dict] = []
                err_path = err_root / f"worker_{worker_idx:02d}.stderr.log"
                err_fh = err_path.open("wb")
                proc = subprocess.Popen(
                    base_cmd,
                    cwd=str(REPO),
                    env=worker_env,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=err_fh,
                    text=True,
                    encoding="utf-8",
                )
                assert proc.stdin is not None and proc.stdout is not None
                protocol_failed = False
                try:
                    while True:
                        try:
                            target, excl = task_q.get_nowait()
                        except queue.Empty:
                            break
                        req = json.dumps(
                            {"target": target, "exclude": sorted(excl), "real_fsync": real_fsync},
                            ensure_ascii=True,
                        )
                        timed_out = threading.Event()

                        def _on_timeout() -> None:
                            timed_out.set()
                            try:
                                proc.kill()
                            except OSError:
                                pass

                        timer = threading.Timer(request_timeout, _on_timeout)
                        timer.daemon = True
                        timer.start()
                        try:
                            proc.stdin.write(req + "\n")
                            proc.stdin.flush()
                            resp_line = proc.stdout.readline()
                            timer.cancel()
                            if timed_out.is_set():
                                raise TimeoutError(f"Worker request timed out after {request_timeout:g}s")
                            if not resp_line:
                                raise RuntimeError(f"Worker exited unexpectedly (code={proc.poll()})")
                            row = json.loads(resp_line)
                        except BaseException as exc:
                            timer.cancel()
                            protocol_failed = True
                            err_fh.flush()
                            tail = _read_stderr_tail(err_path)
                            row = {
                                "module": target,
                                "elapsed": 0.0,
                                "tests_run": 0,
                                "failures": [],
                                "errors": [(target, f"Worker protocol error: {exc}\n{traceback.format_exc()}{tail}")],
                                "unexpected_successes": [],
                                "skipped": [],
                                "timings": [],
                            }
                            local_rows.append(row)
                            break
                        local_rows.append(row)
                        status = (
                            "OK"
                            if not row["failures"] and not row["errors"] and not row.get("unexpected_successes")
                            else "FAIL"
                        )
                        if verbose or status != "OK":
                            with print_lock:
                                print(
                                    f"[{status}] {row['elapsed']:5.2f}s  ({row['tests_run']:2d} tests)  {row['module']}",
                                    flush=True,
                                )
                finally:
                    for stream in (proc.stdin, proc.stdout):
                        try:
                            stream.close()
                        except OSError:
                            pass
                    shutdown_timed_out = False
                    try:
                        rc = proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        shutdown_timed_out = True
                        proc.kill()
                        rc = proc.wait()
                    try:
                        err_fh.close()
                    except OSError:
                        pass
                    if not protocol_failed and (shutdown_timed_out or rc != 0):
                        tail = _read_stderr_tail(err_path)
                        msg = (
                            f"Worker process #{worker_idx} shut down abnormally "
                            f"(returncode={rc}, shutdown_timeout={shutdown_timed_out}){tail}"
                        )
                        local_rows.append({
                            "module": f"<worker-{worker_idx}>",
                            "elapsed": 0.0,
                            "tests_run": 0,
                            "failures": [],
                            "errors": [(f"<worker-{worker_idx}>", msg)],
                            "unexpected_successes": [],
                            "skipped": [],
                            "timings": [],
                        })
                return local_rows

            with ThreadPoolExecutor(max_workers=effective_workers) as pool:
                futs = [pool.submit(_worker_thread, idx) for idx in range(effective_workers)]
                for fut in futs:
                    rows.extend(fut.result())

        while not task_q.empty():
            leftover, _ = task_q.get_nowait()
            rows.append({
                "module": leftover,
                "elapsed": 0.0,
                "tests_run": 0,
                "failures": [],
                "errors": [(leftover, "Task did not run because worker pool terminated early")],
                "unexpected_successes": [],
                "skipped": [],
                "timings": [],
            })

    wall = time.perf_counter() - t_wall
    total_tests = sum(r["tests_run"] for r in rows)
    total_failures = [item for r in rows for item in r["failures"]]
    total_errors = [item for r in rows for item in r["errors"]]
    total_unexpected = [tid for r in rows for tid in r.get("unexpected_successes", ())]
    total_skipped = [item for r in rows for item in r["skipped"]]

    for label, tb in total_errors:
        print(f"\n======================================================================\nERROR: {label}\n----------------------------------------------------------------------\n{tb}")
    for label, tb in total_failures:
        print(f"\n======================================================================\nFAIL: {label}\n----------------------------------------------------------------------\n{tb}")
    for tid in total_unexpected:
        print(f"\n======================================================================\nUNEXPECTED SUCCESS: {tid}\n----------------------------------------------------------------------")

    if timings_n > 0:
        _print_timings(rows, timings_n)

    extra = f" (skipped {skipped_modules} CI-covered modules)" if skipped_modules else ""
    skip_note = f", skipped={len(total_skipped)}" if total_skipped else ""
    print(
        f"\n----------------------------------------------------------------------\n"
        f"Ran {total_tests} tests across {len(rows)} modules in {wall:.2f}s "
        f"(workers={effective_workers}{skip_note}){extra}"
    )
    if total_failures or total_errors or total_unexpected:
        unexp_note = f", unexpected_successes={len(total_unexpected)}" if total_unexpected else ""
        print(f"FAILED (failures={len(total_failures)}, errors={len(total_errors)}{unexp_note})")
        return 1
    if not any(row["completed"] for row in rows):
        print("FAILED (no non-skipped tests ran)")
        return 1
    print("OK")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--suite",
        choices=(*SUITES, "all"),
        default="mcp",
        help="Test slice to execute (default: mcp fast in-process slice)",
    )
    parser.add_argument(
        "--workers",
        "-j",
        default="auto",
        help="Parallel worker processes ('auto' or positive integer; 1 = serial in-process)",
    )
    parser.add_argument(
        "--changed",
        nargs="?",
        const="__AUTO__",
        default=None,
        metavar="BASE_REF",
        help="Run only tests impacted by git changes (optional BASE_REF like main)",
    )
    parser.add_argument(
        "--exclude-ci-checks",
        action="store_true",
        help="Exclude TestCase classes already executed by scripts/ci_checks.py",
    )
    parser.add_argument(
        "--timings",
        nargs="?",
        const=10,
        default=0,
        type=int,
        metavar="N",
        help="Print the top N slowest modules and test cases (default 10 when flag is passed)",
    )
    parser.add_argument(
        "--real-fsync",
        action="store_true",
        help="Keep real os.fsync() calls inside worker processes",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Verbose test output")
    parser.add_argument("--_worker", dest="worker_module", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--_worker-out", dest="worker_out", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--_worker-loop", dest="worker_loop", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--_exclude-classes", dest="exclude_classes", default="", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.worker_loop:
        return _run_worker_loop(args.real_fsync)
    if args.worker_module:
        excl = {c for c in args.exclude_classes.split(",") if c}
        return _run_worker(args.worker_module, Path(args.worker_out), excl, args.real_fsync)

    _configure_sys_path()

    # Preserve classic in-process unittest contract when monkeypatched or explicitly serial without extra filters.
    is_mocked = (
        unittest.TestLoader.discover is not _ORIG_DISCOVER
        or unittest.TextTestRunner.run is not _ORIG_RUNNER_RUN
    )
    if is_mocked or (
        args.workers == "1"
        and args.changed is None
        and not args.exclude_ci_checks
        and args.timings == 0
    ):
        targets = ["tests/unit", "tests/integration"] if args.suite == "all" else SUITES[args.suite]
        loader = unittest.TestLoader()
        combined = unittest.TestSuite()
        for target in targets:
            path = REPO / target
            if path.is_file():
                module = ".".join(path.with_suffix("").relative_to(REPO).parts)
                combined.addTests(loader.loadTestsFromName(module))
            else:
                combined.addTests(loader.discover(str(path), top_level_dir=str(REPO)))
        result = unittest.TextTestRunner(verbosity=2 if args.verbose else 1, resultclass=_TextResult).run(combined)
        if not result.wasSuccessful():
            return 1
        if not result.completed:
            print("FAILED (no non-skipped tests ran)")
            return 1
        return 0

    if args.changed is not None:
        changed_paths = get_changed_files(args.changed)
        modules, reason = select_changed_modules(changed_paths)
        print(f"[--changed] {reason}", flush=True)
    else:
        targets = ["tests/unit", "tests/integration"] if args.suite == "all" else SUITES[args.suite]
        modules = discover_test_modules(targets)

    excluded_map = load_ci_excluded_classes() if args.exclude_ci_checks else {}
    workers = _parse_workers(args.workers, max(len(modules), 12))
    return _run_parallel(
        modules,
        workers=workers,
        excluded_map=excluded_map,
        verbose=args.verbose,
        timings_n=args.timings,
        real_fsync=args.real_fsync,
    )


if __name__ == "__main__":
    raise SystemExit(main())
