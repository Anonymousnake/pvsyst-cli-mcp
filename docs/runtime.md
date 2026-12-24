# Native execution and release verification

## Supported environments

Use Windows for PVsystCLI. Linux and macOS wheels support offline analysis where the required dependencies are available. Building a wheel on those platforms does not validate PVsyst interoperability. The historical CLI compatibility checks on 8.0.6 do not establish settings protection.

On Windows the builds 8.1.6.49278 and 8.1.7.49382 have verified profile paths. Other builds emit a RuntimeWarning before launch and report `unverified` through `pvsyst_capabilities`. Their selections may change. Use a verified build when automatic restoration is required. The mutex coordinates participating Windows PVsystCLI clients only. External processes can edit the profile independently.

The queue timeout defaults to 3600 seconds. Set `PVSYST_CLI_QUEUE_TIMEOUT` or pass `queue_timeout` in seconds from 0 to 86400 to `PVsystCLI`. Zero attempts immediate acquisition. The in-process workspace lock and the first Windows profile lock share one wait budget. Nested workspace operations reuse the lock. Each subsequent launch has its own profile wait budget. The CLI execution timeout starts separately. Observe `client.queue.status` and `client.queue.wait_seconds` or read `last_queue_wait_s` from capabilities. Pass a `threading.Event` as `cancel_event` and set it to stop waiting. A running simulation is left alone. Waiting, preflight and creation failures consume no simulation launches. Started children count even when they time out.

## Interrupted profile recovery

Under `%LOCALAPPDATA%/PVsystCLI/8.1/Admin`, a protected launch with an existing profile directory saves only the previous DataPath, recent workspaces, selected project and region in `PVsystCLI.workspace-recovery`. Normal exit and handled timeouts merge those fields back into `PVsystCLI.ini`, verify the write and remove the record. The GUI INI is never a restoration target.

If the host dies or restoration fails, a surviving record blocks subsequent protected execution. Close active CLI processes, back up both files, compare the saved fields to current selections and restore only those still needed. Preserve other settings. Move the record out of the profile directory after review. Automatic replay after a crash could overwrite newer user choices.

## Release checks

Install the versioned wheel into an isolated environment, then run the following from the repository with that environment active on a licensed Windows host.

```powershell
$env:PVSYST_TEST_INSTALLED = '1'
python scripts/ci_checks.py --workers auto --report ci.json
python scripts/run_tests.py --suite unit --exclude-ci-checks --workers auto
python -u scripts/live_smoke.py --report smoke.json
```

The smoke report includes the CLI SHA-256, matching runtime version, wheel mode, profile protection and queue policy. Check that workspace selections are unchanged, all smoke cases pass and no recovery record remains.

Each live case records native execution (`native_verified`), file and energy checks (`artifact_checks`, `artifacts_valid`), engineering findings (`review_reasons`) and the applicable `handoff_status`. A null check is listed under `unchecked_artifacts`. Comparison candidates carry individual results even when another candidate fails. A dry run leaves native artifacts unchecked.

`passed` means the fixture produced the expected outcome. For example, the tree-shaded roof must raise `ELECTRICAL_SHADING_HIGH` and the two-cycle storage fixture must withhold its recommendation. Inspect `review_required` before deciding whether to release. The suite leaves `release_decision` at `not_assessed`. For realistic replay compare only frozen prediction columns on identical weather, equipment and hours.


## Embedding separate servers

```python
from pvsyst_auto.api.context import ServerConfig, create_mcp_server

config = ServerConfig(cli_path=installed_cli, workspace=project_directory,
                      builtin_components=component_library, queue_timeout=600)
server = create_mcp_server("core", config=config)
```

`component_library` is the optional `ComposPV` directory. Build a separate server per workspace. Tool calls and resource reads use the same pinned paths. Omit `config` to capture the paths, queue timeout and transient retry limit (PVSYST_CLI_TRANSIENT_RETRIES, 0 to 3, default 1) when creating the server. The legacy `mcp` singleton follows current workspace paths for single-workspace Python callers. Its tool groups and advertised names are fixed at first access. Use a new factory instance to select other groups. In-process clients for one resolved workspace share one write lock. Do not run independent writers against the same files from multiple processes.

Engineering and workflow entry points load on first use. The native Rust library remains required for PVObject decoding, component scans and cached native CSV data. Optional analysis engines are not separate distributions. A physical split would require a separate extension and compatible release matrix for these shared paths.
