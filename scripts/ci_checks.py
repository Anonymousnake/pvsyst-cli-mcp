"""Run the offline integration suite against the installed package, without PVsyst."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import sysconfig
import threading
import time
import traceback
import unittest


INTEGRATION_SUITES = (
    "tests.integration.test_mcp_entrypoint.PackageEntrypointTests",
    "tests.integration.test_mcp_entrypoint.ToolGroupsTests",
    "tests.integration.test_mcp_entrypoint.SimulationPreflightNoLaunchTests",
    "tests.integration.test_mcp_tools.McpToolIntegrationTests",
    "tests.integration.test_mcp_tools.VariantIOTests",
    "tests.integration.test_mcp_tools.SceneComponentTests",
    "tests.unit.core.test_architecture_guards.ArchitectureGuardTests",
    "tests.unit.core.test_native_profile.NativeProfileTests",
    "tests.unit.core.test_mcp_schema_budget.McpSchemaBudgetTests",
    "tests.unit.core.test_tool_routing_eval.ToolRoutingEvalTests",
    "tests.unit.core.test_state_dir.StateDirIsolationTests",
    "tests.unit.workflows.test_roof_auto_layout.RoofAutoLayoutTests",
    "tests.unit.workflows.test_bess_two_cycle.BessTwoCycleDispatchTests",
    "tests.unit.workflows.test_excel_report.ExcelReportTests",
)

HEAVY_SUITE_PRIORITY: dict[str, int] = {
    "tests.integration.test_mcp_entrypoint.PackageEntrypointTests": 100,
    "tests.unit.workflows.test_excel_report.ExcelReportTests": 95,
    "tests.integration.test_mcp_tools.McpToolIntegrationTests": 90,
    "tests.unit.workflows.test_bess_two_cycle.BessTwoCycleDispatchTests": 85,
    "tests.unit.workflows.test_roof_auto_layout.RoofAutoLayoutTests": 80,
    "tests.integration.test_mcp_entrypoint.ToolGroupsTests": 75,
}


def _parse_workers(raw: str, suite_count: int) -> int:
    if raw == "auto":
        return max(1, min(6, os.cpu_count() or 1, suite_count))
    try:
        n = int(raw)
    except ValueError as exc:
        raise SystemExit(f"Invalid --workers value: {raw!r}") from exc
    if n < 1:
        raise SystemExit("--workers must be >= 1 or 'auto'")
    return min(n, max(1, suite_count))


def _exec_suite(suite_name: str, real_fsync: bool) -> dict:
    if not real_fsync:
        os.fsync = lambda _fd: None  # type: ignore[assignment]
    repo_root = str(Path(__file__).resolve().parents[1])
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    t0 = time.perf_counter()
    try:
        suite = unittest.defaultTestLoader.loadTestsFromName(suite_name)
        res = unittest.TestResult()
        suite.run(res)
        return {
            "suite": suite_name,
            "elapsed": round(time.perf_counter() - t0, 4),
            "tests_run": res.testsRun,
            "failures": [(t.id(), tb) for t, tb in res.failures],
            "errors": [(t.id(), tb) for t, tb in res.errors],
            "skipped": [(t.id(), reason) for t, reason in res.skipped],
        }
    except BaseException:
        return {
            "suite": suite_name,
            "elapsed": round(time.perf_counter() - t0, 4),
            "tests_run": 0,
            "failures": [],
            "errors": [(suite_name, traceback.format_exc())],
            "skipped": [],
        }


def _run_worker_loop(real_fsync: bool) -> int:
    sys.stdout.flush()
    proto_fd = os.dup(1)
    devnull_fd = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull_fd, 1)
    os.close(devnull_fd)
    protocol_out = os.fdopen(proto_fd, "w", encoding="utf-8")
    try:
        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            req = json.loads(line)
            payload = _exec_suite(req["suite"], bool(req.get("real_fsync", real_fsync)))
            protocol_out.write(json.dumps(payload, ensure_ascii=True) + "\n")
            protocol_out.flush()
    finally:
        protocol_out.close()
    return 0


def _run_worker(suite_name: str, out_path: Path, real_fsync: bool) -> int:
    payload = _exec_suite(suite_name, real_fsync)
    out_path.write_text(json.dumps(payload), encoding="utf-8")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, help="Write the unittest summary as JSON")
    parser.add_argument(
        "--workers",
        "-j",
        default="auto",
        help="Parallel worker processes ('auto' or positive integer; 1 = serial in-process)",
    )
    parser.add_argument(
        "--real-fsync",
        action="store_true",
        help="Keep real os.fsync() calls inside worker processes",
    )
    parser.add_argument("--_worker", dest="worker_suite", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--_worker-out", dest="worker_out", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--_worker-loop", dest="worker_loop", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.worker_loop:
        return _run_worker_loop(args.real_fsync)
    if args.worker_suite:
        return _run_worker(args.worker_suite, Path(args.worker_out), args.real_fsync)

    for name in tuple(os.environ):
        if name.startswith("PVSYST_"):
            del os.environ[name]
    os.environ.pop("PYTHONPATH", None)
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    console = Path(sysconfig.get_path("scripts")) / (
        "pvsyst-mcp.exe" if os.name == "nt" else "pvsyst-mcp")
    if not console.is_file():
        parser.error("Install the built wheel in this Python environment before running CI checks")
    os.environ["PVSYST_PACKAGE_INSTALLED_PYTHON"] = sys.executable
    os.environ["PVSYST_PACKAGE_INSTALLED_CONSOLE"] = str(console)

    repo_root = Path(__file__).resolve().parents[1]
    workers = _parse_workers(args.workers, len(INTEGRATION_SUITES))

    if workers == 1:
        sys.path.insert(0, str(repo_root))
        suite = unittest.defaultTestLoader.loadTestsFromNames(INTEGRATION_SUITES)
        result = unittest.TextTestRunner(verbosity=2).run(suite)
        tests_run = result.testsRun
        failures_count = len(result.failures)
        errors_count = len(result.errors)
        skipped_count = len(result.skipped)
        passed = result.wasSuccessful() and tests_run > 0 and not result.skipped
    else:
        ordered = sorted(
            INTEGRATION_SUITES,
            key=lambda s: (-HEAVY_SUITE_PRIORITY.get(s, 0), s),
        )
        t_wall = time.perf_counter()
        rows: list[dict] = []
        task_q: queue.Queue[str] = queue.Queue()
        for suite_name in ordered:
            task_q.put(suite_name)
        print_lock = threading.Lock()
        base_cmd = [sys.executable, str(Path(__file__).resolve()), "--_worker-loop"]
        if args.real_fsync:
            base_cmd.append("--real-fsync")
        worker_env = os.environ.copy()

        def _worker_thread() -> list[dict]:
            local_rows: list[dict] = []
            proc = subprocess.Popen(
                base_cmd,
                cwd=str(repo_root),
                env=worker_env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
            )
            assert proc.stdin is not None and proc.stdout is not None
            try:
                while True:
                    try:
                        suite_name = task_q.get_nowait()
                    except queue.Empty:
                        break
                    try:
                        proc.stdin.write(json.dumps({"suite": suite_name, "real_fsync": args.real_fsync}) + "\n")
                        proc.stdin.flush()
                        resp_line = proc.stdout.readline()
                        if not resp_line:
                            raise RuntimeError(f"Worker exited unexpectedly (code={proc.poll()})")
                        row = json.loads(resp_line)
                    except BaseException as exc:
                        row = {
                            "suite": suite_name,
                            "elapsed": 0.0,
                            "tests_run": 0,
                            "failures": [],
                            "errors": [(suite_name, f"Worker protocol error: {exc}\n{traceback.format_exc()}")],
                            "skipped": [],
                        }
                        local_rows.append(row)
                        break
                    local_rows.append(row)
                    status = "OK" if not row["failures"] and not row["errors"] and not row["skipped"] else "FAIL"
                    with print_lock:
                        print(
                            f"[{status}] {row['elapsed']:5.2f}s  ({row['tests_run']:2d} tests)  {row['suite']}",
                            flush=True,
                        )
            finally:
                for stream in (proc.stdin, proc.stdout):
                    try:
                        stream.close()
                    except OSError:
                        pass
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            return local_rows

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(_worker_thread) for _ in range(workers)]
            for fut in futs:
                rows.extend(fut.result())

        wall = time.perf_counter() - t_wall
        tests_run = sum(r["tests_run"] for r in rows)
        all_failures = [item for r in rows for item in r["failures"]]
        all_errors = [item for r in rows for item in r["errors"]]
        all_skipped = [item for r in rows for item in r["skipped"]]
        failures_count = len(all_failures)
        errors_count = len(all_errors)
        skipped_count = len(all_skipped)
        for label, tb in all_errors:
            print(f"\n======================================================================\nERROR: {label}\n----------------------------------------------------------------------\n{tb}")
        for label, tb in all_failures:
            print(f"\n======================================================================\nFAIL: {label}\n----------------------------------------------------------------------\n{tb}")
        for label, reason in all_skipped:
            print(f"\nSKIPPED (disallowed in CI): {label}: {reason}")
        passed = tests_run > 0 and failures_count == 0 and errors_count == 0 and skipped_count == 0
        print(
            f"\n----------------------------------------------------------------------\n"
            f"Ran {tests_run} tests across {len(rows)} CI suites in {wall:.2f}s (workers={workers})\n"
            f"{'OK' if passed else 'FAILED'}"
        )

    report = {
        "schema_version": 1,
        "status": "passed" if passed else "failed",
        "suite": "integration",
        "python": sys.version,
        "tests_run": tests_run,
        "failures": failures_count,
        "errors": errors_count,
        "skipped": skipped_count,
        "selected_suites": INTEGRATION_SUITES,
    }
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
