"""Run the offline integration suite against the installed package, without PVsyst."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from importlib import import_module
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
import traceback
import unittest


REPO = Path(__file__).resolve().parents[1]
# Requires a real PVsyst installation and license. Never import it during offline discovery.
LIVE_CLI_TEST = REPO / "tests/integration/test_live_btr_and_pan_cli.py"

CI_UNIT_SUITES = (
    "tests.unit.core.test_architecture_guards.ArchitectureGuardTests",
    "tests.unit.core.test_v080_py310_guard.Python310CompatibilityGuardTests",
    "tests.unit.core.test_native_profile.NativeProfileTests",
    "tests.unit.core.test_mcp_schema_budget.McpSchemaBudgetTests",
    "tests.unit.core.test_tool_routing_eval.ToolRoutingEvalTests",
    "tests.unit.core.test_state_dir.StateDirIsolationTests",
    "tests.unit.workflows.test_roof_auto_layout.RoofAutoLayoutTests",
    "tests.unit.workflows.test_bess_two_cycle.BessTwoCycleDispatchTests",
    "tests.unit.workflows.test_excel_report.ExcelReportTests",
)


def discover_ci_suites() -> tuple[str, ...]:
    """Share the same class-level selection with run_tests.py --exclude-ci-checks."""
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    suites = []
    for path in sorted((REPO / "tests/integration").rglob("test_*.py")):
        if path == LIVE_CLI_TEST:
            continue
        name = ".".join(path.relative_to(REPO).with_suffix("").parts)
        module = import_module(name)
        classes = {
            cls.__name__ for cls in vars(module).values()
            if isinstance(cls, type) and issubclass(cls, unittest.TestCase) and cls.__module__ == name
        }
        suites.extend(f"{name}.{cls}" for cls in sorted(classes))
    return (*suites, *CI_UNIT_SUITES)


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


_ORIG_FSYNC = os.fsync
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


def _exec_suite(suite_name: str, real_fsync: bool) -> dict:
    prev_fsync = os.fsync
    os.fsync = _ORIG_FSYNC if real_fsync else (lambda _fd: None)  # type: ignore[assignment]
    repo_root = str(REPO)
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
            "unexpected_successes": [t.id() for t in res.unexpectedSuccesses],
            "skipped": [(t.id(), reason) for t, reason in res.skipped],
        }
    except BaseException:
        return {
            "suite": suite_name,
            "elapsed": round(time.perf_counter() - t0, 4),
            "tests_run": 0,
            "failures": [],
            "errors": [(suite_name, traceback.format_exc())],
            "unexpected_successes": [],
            "skipped": [],
        }
    finally:
        os.fsync = prev_fsync


def _run_worker_loop(real_fsync: bool) -> int:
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
            payload = _exec_suite(req["suite"], bool(req.get("real_fsync", real_fsync)))
            protocol_out.write(json.dumps(payload, ensure_ascii=True) + "\n")
            protocol_out.flush()
    finally:
        for stream in (protocol_in, protocol_out):
            try:
                stream.close()
            except OSError:
                pass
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

    # Discover only after setting up the installed-package environment, not in each worker.
    suites = discover_ci_suites()
    workers = _parse_workers(args.workers, len(suites))

    if workers == 1:
        suite = unittest.defaultTestLoader.loadTestsFromNames(suites)
        result = unittest.TextTestRunner(verbosity=2).run(suite)
        tests_run = result.testsRun
        failures_count = len(result.failures)
        errors_count = len(result.errors)
        skipped_count = len(result.skipped)
        passed = result.wasSuccessful() and tests_run > 0 and not result.skipped
    else:
        ordered = sorted(
            suites,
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

        with tempfile.TemporaryDirectory(prefix="pvsyst_ci_stderr_") as err_dir:
            err_root = Path(err_dir)

            def _worker_thread(worker_idx: int) -> list[dict]:
                local_rows: list[dict] = []
                err_path = err_root / f"ci_worker_{worker_idx:02d}.stderr.log"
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
                            suite_name = task_q.get_nowait()
                        except queue.Empty:
                            break
                        timed_out = threading.Event()

                        def _on_timeout() -> None:
                            timed_out.set()
                            try:
                                proc.kill()
                            except OSError:
                                pass

                        timer = threading.Timer(DEFAULT_REQUEST_TIMEOUT_SEC, _on_timeout)
                        timer.daemon = True
                        timer.start()
                        try:
                            proc.stdin.write(json.dumps({"suite": suite_name, "real_fsync": args.real_fsync}) + "\n")
                            proc.stdin.flush()
                            resp_line = proc.stdout.readline()
                            timer.cancel()
                            if timed_out.is_set():
                                raise TimeoutError(f"CI worker timed out after {DEFAULT_REQUEST_TIMEOUT_SEC:g}s")
                            if not resp_line:
                                raise RuntimeError(f"Worker exited unexpectedly (code={proc.poll()})")
                            row = json.loads(resp_line)
                        except BaseException as exc:
                            timer.cancel()
                            protocol_failed = True
                            err_fh.flush()
                            tail = _read_stderr_tail(err_path)
                            row = {
                                "suite": suite_name,
                                "elapsed": 0.0,
                                "tests_run": 0,
                                "failures": [],
                                "errors": [(suite_name, f"Worker protocol error: {exc}\n{traceback.format_exc()}{tail}")],
                                "unexpected_successes": [],
                                "skipped": [],
                            }
                            local_rows.append(row)
                            break
                        local_rows.append(row)
                        status = (
                            "OK"
                            if not row["failures"]
                            and not row["errors"]
                            and not row.get("unexpected_successes")
                            and not row["skipped"]
                            else "FAIL"
                        )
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
                            f"CI worker #{worker_idx} shut down abnormally "
                            f"(returncode={rc}, shutdown_timeout={shutdown_timed_out}){tail}"
                        )
                        local_rows.append({
                            "suite": f"<ci-worker-{worker_idx}>",
                            "elapsed": 0.0,
                            "tests_run": 0,
                            "failures": [],
                            "errors": [(f"<ci-worker-{worker_idx}>", msg)],
                            "unexpected_successes": [],
                            "skipped": [],
                        })
                return local_rows

            with ThreadPoolExecutor(max_workers=workers) as pool:
                futs = [pool.submit(_worker_thread, idx) for idx in range(workers)]
                for fut in futs:
                    rows.extend(fut.result())

        while not task_q.empty():
            leftover = task_q.get_nowait()
            rows.append({
                "suite": leftover,
                "elapsed": 0.0,
                "tests_run": 0,
                "failures": [],
                "errors": [(leftover, "CI suite did not run because worker pool terminated early")],
                "unexpected_successes": [],
                "skipped": [],
            })

        wall = time.perf_counter() - t_wall
        tests_run = sum(r["tests_run"] for r in rows)
        all_failures = [item for r in rows for item in r["failures"]]
        all_errors = [item for r in rows for item in r["errors"]]
        all_unexpected = [tid for r in rows for tid in r.get("unexpected_successes", ())]
        all_skipped = [item for r in rows for item in r["skipped"]]
        failures_count = len(all_failures) + len(all_unexpected)
        errors_count = len(all_errors)
        skipped_count = len(all_skipped)
        for label, tb in all_errors:
            print(f"\n======================================================================\nERROR: {label}\n----------------------------------------------------------------------\n{tb}")
        for label, tb in all_failures:
            print(f"\n======================================================================\nFAIL: {label}\n----------------------------------------------------------------------\n{tb}")
        for tid in all_unexpected:
            print(f"\n======================================================================\nUNEXPECTED SUCCESS: {tid}\n----------------------------------------------------------------------")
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
        "selected_suites": suites,
    }
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
