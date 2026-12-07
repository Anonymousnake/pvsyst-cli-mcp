# Repository Engineering & Testing Conventions

## Tiered Verification Workflow

Do not run the full test suite or live PVsyst smoke tests on every small edit. Use the zero-dependency tiered runner in `scripts/run_tests.py`:

1. **Everyday / review-fix iterations (target `<10s`)**:
   ```sh
   python scripts/run_tests.py --changed
   ```
   Or target the exact slice (`core`, `energy`, `weather`, `workflows`, `mcp`):
   ```sh
   python scripts/run_tests.py --suite workflows --workers auto
   ```
2. **Pre-PR / final sign-off offline gate (target `<30s`)**:
   ```sh
   python scripts/ci_checks.py --workers auto
   python scripts/run_tests.py --suite unit --exclude-ci-checks --workers auto --timings 10
   ```
   Or run everything offline in one command:
   ```sh
   python scripts/run_tests.py --suite all --workers auto --timings 10
   ```
3. **Real PVsystCLI smoke (release / PVsyst-interop gate only)**:
   Run `python -u scripts/live_smoke.py` only when changes touch PVsyst native formats, CLI execution, or right before a release.

## Hard Invariants

- Every `.py` file under `src/pvsyst_auto/` must stay `<= 900` lines (`tests/unit/core/test_architecture_guards.py`).
- Default MCP tool surface is `24` tools (`12` in `core` preset, `34` total across all groups); do not duplicate repo-wide line-count or MCP tool-budget checks in feature test files—keep them in `test_architecture_guards.py` and `test_mcp_schema_budget.py`.
- Keep tests zero-dependency (`unittest` stdlib only) and isolate filesystem state per test (`tempfile.TemporaryDirectory`) so parallel workers never collide.
