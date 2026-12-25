# Native execution and release verification

## Supported environments

Use Windows for PVsystCLI. Linux and macOS wheels support offline analysis where the required dependencies are available. Building a wheel on those platforms does not validate PVsyst interoperability. The historical CLI compatibility checks on 8.0.6 do not establish settings protection.

On Windows the builds 8.1.6.49278 and 8.1.7.49382 have verified profile paths. Other builds emit a RuntimeWarning before launch and report `unverified` through `pvsyst_capabilities`. Their selections may change. Use a verified build when automatic restoration is required. The mutex coordinates participating Windows PVsystCLI clients only. External processes can edit the profile independently.

The queue timeout defaults to 3600 seconds. Set `PVSYST_CLI_QUEUE_TIMEOUT` or pass `queue_timeout` in seconds from 0 to 86400 to `PVsystCLI`. Zero attempts immediate acquisition. The in-process workspace lock and the first Windows profile lock share one wait budget. Nested workspace operations reuse the lock. Each subsequent launch has its own profile wait budget. The CLI execution timeout starts separately. Observe `client.queue.status` and `client.queue.wait_seconds` or read `last_queue_wait_s` from capabilities. Pass a `threading.Event` as `cancel_event` and set it to stop waiting. A running simulation is left alone. Waiting, preflight and creation failures consume no simulation launches. Started children count even when they time out.

## Interrupted profile recovery

Under `%LOCALAPPDATA%/PVsystCLI/8.1/Admin`, a protected launch with an existing profile directory saves only the previous DataPath, recent workspaces, selected project and region in `PVsystCLI.workspace-recovery`. Normal exit and handled timeouts merge those fields back into `PVsystCLI.ini`, verify the write and remove the record. The GUI INI is never a restoration target.

If the host dies or restoration fails, a surviving record blocks subsequent protected execution. Close active CLI processes, back up both files, compare the saved fields to current selections and restore only those still needed. Preserve other settings. Move the record out of the profile directory after review. Automatic replay after a crash could overwrite newer user choices.

## Choosing the test scope

| When | Command | Evidence |
| --- | --- | --- |
| Editing | `python scripts/run_tests.py --tier small` | Synthetic acceptance cases and a few smoke modules. `--suite fast` is equivalent; `--suite acceptance` selects only the engineering cases. |
| Reviewing a feature | `python scripts/run_tests.py --tier medium --changed` | Adds engineering regressions, impacted tests and repository guards. Unknown dependencies may expand to the unit suite. For a committed range pass `--changed <base-ref>`. |
| Before merge | `python scripts/run_tests.py --tier offline` | Local unit and integration coverage, excluding the licensed CLI. For installed-package sign-off use the two complementary commands below instead. |
| Native format, CLI or release | Licensed smoke, independent handover replay and fresh document cases | A release smoke pass alone does not establish engineering acceptance. |

Do not run the MCP slice again after `ci_checks.py`: it is already included. The matching `--exclude-ci-checks` unit pass removes the classes that also ran in integration. Do not use that flag in isolation. Keep platform-sensitive installed-wheel, Rust, real PDF and Windows short-path checks separate from the inexpensive numerical counterexamples. Both OSes and Python versions still run the full offline checks once per CI attempt.

The acceptance suite checks synthetic inverter hours against independently verified caps, controlled heat balance, roof geometry after modification, document selection and unit conflicts, staged cashflows, zero storage and handover privacy. It compares parsed or calculated product evidence to independent expectations. A rejected manipulated fixture demonstrates that the checker catches the defect; it does **not** show that a live simulator selected a wind model, a roof is buildable, or an unseen document was understood.

Use `--suite numeric` for in-memory roof geometry and calendar arithmetic, or `--suite platform` for native profiles, source paths, Rust parity and short-path gate logic. These are diagnostic slices, not extra CI passes. The real Windows alias probe is a separate installed-wheel check.

## Release checks

Install the versioned wheel into an isolated environment, then run the following from the repository with that environment active on a licensed Windows host.

```powershell
$env:PYTHONUTF8 = '1'
$env:PVSYST_TEST_INSTALLED = '1'
python scripts/ci_checks.py --workers auto --report ci.json
python scripts/run_tests.py --suite unit --exclude-ci-checks --workers auto
python scripts/windows_shortpath.py
python -u scripts/live_smoke.py --report smoke.json
```

The smoke report includes the CLI SHA-256, matching runtime version, wheel mode, profile protection and queue policy. Check that workspace selections are unchanged, all smoke cases pass and no recovery record remains.

Each live case records native execution (`native_verified`), file and energy checks (`artifact_checks`, `artifacts_valid`), engineering findings (`review_reasons`) and the applicable `handoff_status`. A null check is listed under `unchecked_artifacts`. Comparison candidates carry individual results even when another candidate fails. A dry run leaves native artifacts unchecked.

`passed` means the fixture produced the expected outcome. For example, the tree-shaded roof must raise `ELECTRICAL_SHADING_HIGH` and the two-cycle storage fixture must withhold its recommendation. Inspect `review_required` before deciding whether to release. The suite leaves `release_decision` at `not_assessed`. For realistic replay compare only frozen prediction columns on identical weather, equipment and hours.


## Publishing from main

Run the release checks on the versioned commit first. CI tests the base wheels without `pypdf` on Windows and Ubuntu. A separate Ubuntu job installs the same wheel with `[pdf]` and requires real `pypdf.PdfReader` coverage of datasheets, design sources and inverter model selection, with zero skips.

Use Bash with a clean `main` checkout. Confirm `origin` and `gh` refer to the same repository and replace `X.Y.Z` with the release version. Push the commit alone, not the tag. Use the **latest** `push` run for that SHA, not the latest successful run, a PR run or a manual run. If a run has not appeared yet, wait and repeat the lookup; never proceed with an empty run ID.

```bash
set -euo pipefail
version=X.Y.Z
tag="v$version"
[[ $(git branch --show-current) == main && -z $(git status --porcelain) ]]
sha=$(git rev-parse --verify 'HEAD^{commit}')
git push --no-follow-tags origin "$sha:refs/heads/main"

latest_ci() {
  gh run list --workflow ci.yml --event push --branch main --commit "$sha" --limit 1 \
    --json databaseId --jq '.[0].databaseId // empty'
}
ci_run=$(latest_ci)
[[ -n "$ci_run" ]]
gh run watch "$ci_run" --exit-status
[[ $(latest_ci) == "$ci_run" ]]
```

Stop on any error or if `main` moved. Recheck the remote branch immediately before tagging, then verify the remote annotated tag's **commit**, not its tag object ID. Do not force-update tags. `--verify-tag` prevents GitHub from implicitly creating a tag at a different commit.

```bash
remote_sha() { git ls-remote --exit-code origin "$1" | cut -f1; }
[[ $(remote_sha refs/heads/main) == "$sha" ]]
git tag -a "$tag" -m "Release $tag" "$sha"
git push origin "refs/tags/$tag"
[[ $(remote_sha "refs/tags/$tag^{}") == "$sha" ]]
[[ $(remote_sha refs/heads/main) == "$sha" ]]
gh release create "$tag" --verify-tag --generate-notes
```

Both Release publication and manual production dispatch require the annotated version tag to point to the checkout and current `main`. The latest same-repository `ci.yml` push must have a complete successful attempt, including both builds, source rebuild, assembly, four offline jobs and real PDF. The CI run builds the core distributions once. Its candidate includes their SHA-256 values, project version, commit, run ID and attempt. A read-only job downloads only that candidate, checks the archive digest, verifies the three files and rechecks the tag, branch and CI identity. The publishing and Release jobs consume the same verified artifact ID; neither rebuilds or runs a replacement matrix. TestPyPI uses a separate build. The optional manual macOS backfill still requires the core production gate.

Missing, expired or mismatched candidates, partial reruns, skipped checks and stale commits block promotion. Rerun **all** jobs of the exact current main push before retrying publication; never substitute a different run or rebuild in the publishing job. Windows runners need genuine NTFS 8.3 aliases. An unsupported temporary volume is a failed check, not a skip.

```bash
publish_run=$(gh run list --workflow publish-pypi.yml --event release --commit "$sha" --limit 1 \
  --json databaseId --jq '.[0].databaseId // empty')
[[ -n "$publish_run" ]]
gh run watch "$publish_run" --exit-status
gh release view "$tag" --json assets --jq '.assets[].name'
```

Check that the Linux and Windows wheels and the source archive for this version appear on both the Release and PyPI. Compare their SHA-256 digests with the publish run summary. Once PyPI has indexed the files, verify the installed wheel in a fresh supported Windows or Linux environment, without a source checkout on the import path. Confirm the extension path points to the installed `_core_rs.pyd` on Windows or `.so` on Linux.

```bash
python -I -m pip install --no-cache-dir --upgrade --only-binary=pvsyst-cli-mcp \
  --index-url https://pypi.org/simple "pvsyst-cli-mcp==$version"
python -I - "$version" <<'PY'
import sys
from importlib.metadata import version
from pvsyst_auto import _core_rs
from pvsyst_auto._accel import rust_accelerator_info

assert version('pvsyst-cli-mcp') == _core_rs.__version__ == sys.argv[1]
assert rust_accelerator_info()['enabled']
print(_core_rs.__version__, _core_rs.__file__)
PY
```

## Embedding separate servers

```python
from pvsyst_auto.api.context import ServerConfig, create_mcp_server

config = ServerConfig(cli_path=installed_cli, workspace=project_directory,
                      builtin_components=component_library, queue_timeout=600)
server = create_mcp_server("core", config=config)
```

`component_library` is the optional `ComposPV` directory. Build a separate server per workspace. Tool calls and resource reads use the same pinned paths. Omit `config` to capture the paths, queue timeout and transient retry limit (PVSYST_CLI_TRANSIENT_RETRIES, 0 to 3, default 1) when creating the server. The legacy `mcp` singleton follows current workspace paths for single-workspace Python callers. Its tool groups and advertised names are fixed at first access. Use a new factory instance to select other groups. In-process clients for one resolved workspace share one write lock. Do not run independent writers against the same files from multiple processes.

Engineering and workflow entry points load on first use. The native Rust library remains required for PVObject decoding, component scans and cached native CSV data. Optional analysis engines are not separate distributions. A physical split would require a separate extension and compatible release matrix for these shared paths.
