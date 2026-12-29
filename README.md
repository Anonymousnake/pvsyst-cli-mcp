# PVsyst CLI MCP

**English** · [简体中文](README.zh-CN.md) · [Migration from v0.109.0](docs/v2/migration-guide.md) · [MIT license](LICENSE)

**V2 (0.200.2) is in development, not a published release.** The CLI and MCP server share one study service. The [V2 contract](docs/v2/v2-contracts.md) describes the target behavior; the [capability ledger](docs/v2/capability-ledger.json) distinguishes verified behavior from work still awaiting acceptance.

PVsyst CLI MCP connects project evidence to a PVsyst model, a checked simulation and a handover that another engineer can audit. It targets **fixed-tilt utility-scale ground arrays** and **conventional commercial and industrial (C&I) rooftops** on Windows x64. It uses the installed `PVsystCLI.exe`, not GUI automation. Native work requires your own licensed PVsyst 8 installation, explicit authorization and one running process per Windows profile.

## From drawings to a decision

1. **Reconstruct an as-built plant.** Cite the drawing revision, equipment schedule and inverter register. Keep installed strings and MPPT connections fixed. A missing connection is a question for the site team, not permission to optimize the wiring.
2. **Plan a new design.** Check row spacing and exclusions on the ground, or usable planes and obstructions on the roof. Check voltage, current and inverter assignments against the selected PAN and OND files. A study-only roof assumption cannot support a recommendation, construction or a quote.
3. **Revise only what was authorized.** For an inverter replacement, preserve the original variant and identify the child model. Recheck the equipment, wiring and losses affected by the change. A tariff change alone needs repricing, not a new physical run.
4. **Phase 3: compare within a launch budget.** Freeze the candidates, exclusions, evidence requirements and maximum native starts. Screening orders the work; it cannot pick a winner. Check the saved model, interval timestamps, units and coverage. Missing evidence, an exhausted budget or a tie may leave no recommendation.
5. **Hand over and replay.** Export the sealed study, decision, cited inputs, receipts and native files in one ZIP. Include verified alternatives, not invented runs for screened options. A receiver first checks hashes and restrictions, then uses a clean workspace for independent replay. Matching file hashes alone do not prove that a simulation was reproduced.

Optional maintenance extensions cover basic AC/DC battery energy storage (BESS), including self-consumption, time-of-use peak shaving and sizing sweeps, and a basic bill of materials (BOM) for equipment and cable quantities. They do not provide a trading strategy or medium-voltage network design.

## Windows quickstart

The distribution is a Windows x64 `cp310-abi3` wheel with the Rust kernel included. CI targets CPython 3.10 and 3.12. For a build with the V2 entry points enabled, open PowerShell in the directory containing the tested wheel:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install ".\pvsyst_cli_mcp-0.200.2-cp310-abi3-win_amd64.whl[pdf]"
pvsyst status
pvsyst catalog --kind components
pvsyst inspect --sources survey.txt --project campus
```

Omit `[pdf]` if you do not need `pypdf` for text-layer extraction. For MCP, configure the client to launch `pvsyst-mcp` from the same environment. Do not send an unchanged V1 request to V2.

`pvsyst-cli-mcp` also starts the same stdio server, not a second tool registry. Set `PVSYST_WORKSPACE` to a dedicated project directory (default: current directory). Keep the same workspace for CLI and MCP. Inputs and ZIP destinations are relative to it. The private `.pvsyst` subdirectory stores evidence bindings, native inputs and completed studies. Do not share it as a handover. Set `PVSYST_CLI` to the licensed 8.1.7.49382 executable if it is outside the default installation directory. Status does not test the license or launch PVsyst.

For a first inspection, create `survey.txt` containing `Site: Mesa` before the last command. For a study, pass each original file as a workspace-relative `sources` entry with the exact `project` scope. Provide the signed instructions, utility permit, dimensioned survey, circuit schedule, PAN/OND files, station metadata and hourly observations. Text sheets and delimited registers use their content, not their filenames. See `tests/support/loose_plant.py` for synthetic examples. Typed `*.packet.json` inputs remain supported; see `tests/support/plant.py`.

Use the returned `evidence_id`, project scope as `case_id`, and the applicable `authorization` fact ID as `authority_id`. For comparisons pass the signed `candidate_ids` and `policy_id` from inspection. Revision budgets include the verified parent; comparison budgets specify remaining new starts. Check the preview's changes, exclusions, costs, restrictions and required starts before approval. CLI `--json -` takes the same object as MCP. A withheld decision can still have verified quantities; CLI exit code 3 does not authorize a retry.

Approved AC capacity and metered export limits are separate. A shared inverter requires explicit tracker assignments, and multiple planes require origins in a common datum. For incremental NPV, identify the reference option and supply firm dated offers, annual operating costs, valuation date, discount rate, study years, degradation, and import/export rates for the signed net grid boundary. The comparison discounts year-end net flows relative to the reference. Reports distinguish kWh, first-year settlement and incremental NPV in currency minor units. A tie, missing terms or study-only restriction does not select a winner.

## One registry, 16 tools

MCP and the `pvsyst <cmd>` CLI use the same typed requests and study service. The complete default `tools/list` response targets **≤ 30 KB** (30,000 bytes of compact UTF-8 JSON); the hard limit is 32,000 bytes and schema depth is at most 10.

| MCP | CLI command | What to check or request |
|---|---|---|
| `pv_status` | `status` | Runtime, license and native capabilities |
| `pv_catalog` | `catalog` | Projects, variants, sites and components |
| `pv_inspect` | `inspect` | Source citations, conflicts, saved state and evidence IDs |
| `pv_component` | `component` | Prepare and qualify equipment data |
| `pv_weather` | `weather` | Acquire, bind and check site weather |
| `pv_load` | `load` | Align demand intervals with the study clock |
| `pv_plan_design` | `plan-design` | Preview reconstruction or new design and feasibility |
| `pv_plan_revision` | `plan-revision` | Preview authorized changes to a baseline |
| `pv_plan_comparison` | `plan-comparison` | Fix candidates, verification needs and launch budget |
| `pv_run` | `run` | Authorize one unchanged, unbudgeted simulation |
| `pv_execute` | `execute` | Approve the exact plan hash and start work |
| `pv_job` | `job` | Check progress, attempts and budget used |
| `pv_results` | `results` | Read observations, diagnostics, restrictions and decision |
| `pv_price` | `price` | Apply tariffs to verified intervals |
| `pv_export` | `export` | Package an existing study without rerunning it |
| `pv_verify` | `verify` | Audit, compare a reference or request isolated replay |

**Plan before spending a start.** Supply original sources or one validated `evidence_id`, not both. Review the `pv_plan_*` preview, then send its exact `plan_sha256` to `pv_execute`. Changes to inputs, authority or budget require a new preview. Only a single unchanged unbudgeted run or an explicitly authorized isolated single replay may launch directly after preflight. Budgeted work and multi-run replay always require approval of a plan.

## Engineering boundaries

| Package | Responsibility |
|---|---|
| `domain` | Immutable records, validation, identity and restrictions; standard library only |
| `intake` | Extract facts with source locations, revisions and units |
| `modeling` | Reconcile evidence and solve geometry, equipment and wiring |
| `native` | Compile inputs, run PVsyst and read back saved state and intervals; `native.kernel` binds Rust |
| `decision` | Screen candidates, settle verified energy in Python and issue one conclusion |
| `delivery` | Read-only views, rendering, manifests, archiving and integrity checks |
| `surface` | Typed MCP and CLI operations |
| `extensions` | Opt-in maintenance BESS and basic BOM, connected only by `bootstrap.py` |

`service.py` coordinates studies. `verify.py` reconstructs the evidence and restrictions independently. The seven immutable records are `EvidenceLedger` (facts and conflicts), `ProjectSpec` (physical intent), `ConstraintPolicy` (authority and budget), `ModelPlan` (solved design), `NativeReceipt` (what actually ran), `Adjudication` (the sole decision) and `StudyArtifact` (the sealed study). A receipt binds hashes; it is not a digital signature.

## Engineering checks

The [guardrails](docs/v2/guardrails-policy.json) make file length advisory only: up to 1,200 lines is normal, 1,201–1,500 prompts a notice and over 1,500 prompts review. Each function must stay within **100 lines and 25 AST decisions**. At most **25 private modules** are permitted, only on a shrinking allowlist, at most one per leaf and none in `domain` or `intake`. Cycles, cross-package private imports, packed statements and unexplained forwarding chains fail CI. Cargo owns the distribution version; the kernel ABI and engineering rules are versioned independently.

For offline checks from a checkout, use Python 3.12:

```powershell
python scripts/arch_report.py
python scripts/run_tests.py --suite unit --workers 1
```
