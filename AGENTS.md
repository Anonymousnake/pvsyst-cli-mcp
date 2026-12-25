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

## MCP Feature & Release Workflow

1. **Contract & Schema Freeze First**:
   - Prefer extending existing MCP tool contracts with minimal optional fields (`0` new top-level tools unless explicitly approved) and keep default wire schema well within `MAX_TOOLS_LIST_BYTES` (`55 KB`) and `MAX_SCHEMA_DEPTH` (`10`).
   - Before modifying near-limit modules (e.g., `scene/cad_import.py`, `engineering/economics.py`, `weather/preparation.py`, `workflows/house.py`), extract pure helper modules (e.g., `_pvc_capacity.py`, `_economics_monthly.py`, `_monthly_bias.py`, `_house_preflight.py`) rather than compressing formatting.
   - Verify `tests/unit/core/test_mcp_schema_budget.py` and `tests/unit/core/test_architecture_guards.py` right after freezing public schemas.
2. **7-File Version Lockstep on Release**:
   Update the version string identically across all 7 locations before tagging:
   - `pyproject.toml`
   - `rust/pvsyst_core_rs/Cargo.toml`
   - `rust/pvsyst_core_rs/Cargo.lock` (`pvsyst_core_rs` entry)
   - `src/pvsyst_auto/_accel.py` (`EXPECTED_RUST_CORE_VERSION`)
   - `src/pvsyst_auto/modeling/contracts.py` (`SOLVER_VERSION`)
   - `docs/workflows-guide.md` (wheel install example)
   - `CHANGELOG.md`
3. **Release & Local Sync Gate (Autonomous Once Green)**:
   - Run `python scripts/run_tests.py --suite unit --workers auto`, `python scripts/run_tests.py --suite mcp --workers auto`, and real Windows `PVsystCLI` E2E verification when native formats/CLI paths change.
   - Follow [the release sequence](docs/runtime.md#publishing-from-main). Commit the versioned, verified tree and push **only** its exact SHA to `refs/heads/main`. Find the latest same-repository `ci.yml` push run on `main` for that SHA, without filtering for success. Wait for `gh run watch <run-id> --exit-status` to pass, including the base matrix and real `[pdf]` job. Missing, pending, failed or cancelled CI blocks tagging.
   - Recheck remote `main` against that SHA. Only then create and push an annotated `vX.Y.Z` tag at that commit. Verify the remote `refs/tags/vX.Y.Z^{}` resolves to the same SHA before `gh release create vX.Y.Z --verify-tag --generate-notes`. Stop if `main` moves; never move a published tag or use manual production dispatch to bypass CI.
   - Watch `publish-pypi.yml` for that SHA to successful completion. Verify the Windows x64 wheel and the sdist on the Release and PyPI. Install the exact wheel from `https://pypi.org/simple` without cache or source fallback, then verify `importlib.metadata.version('pvsyst-cli-mcp')`, the loaded `_core_rs.pyd` on Windows and the active Rust version.
