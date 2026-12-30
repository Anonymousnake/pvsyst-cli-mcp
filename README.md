# PVsyst CLI MCP

**English** · [简体中文](README.zh-CN.md) · [Migration from v0.109.0](docs/v2/migration-guide.md) · [MIT license](LICENSE)

**V2 (0.211.1)**

The CLI and MCP server share one study service for structured intake, simulation and review. The [V2 contract](docs/v2/v2-contracts.md) defines the release architecture. The [capability ledger](docs/v2/capability-ledger.json) tracks verification.

PVsyst CLI MCP turns project evidence into an editable PVsyst model, checked results and an auditable handover. It supports **fixed-tilt utility-scale ground arrays** and **conventional commercial and industrial (C&I) rooftops** on Windows x64. Native simulations use `PVsystCLI.exe` and require a licensed PVsyst 8 installation, explicit approval and only one running process per Windows profile.

## From drawings to a decision

1. **Reconstruct an as-built plant.** Cite the drawing revision, equipment schedule and inverter register. Keep installed strings and MPPT connections fixed. Ask the site team to confirm missing connections.
2. **Plan a new design.** Check row spacing and exclusions on the ground, or usable planes and obstructions on the roof. Check voltage, current and inverter assignments against the selected PAN and OND files. A study-only roof assumption cannot support a recommendation, construction or a quote.
3. **Revise only what was authorized.** For an inverter replacement, preserve the original variant and identify the child model. Recheck affected equipment, wiring and losses. For a tariff change alone, reprice the verified intervals.
4. **Compare within a launch budget.** Freeze the candidates, exclusions, required evidence and maximum starts. Screening sets the verification order. Check the saved model, timestamps, units and coverage. Missing evidence, an exhausted budget or a tie may leave no recommendation.
5. **Hand over the study.** Export the sealed study, decision, cited inputs, receipts and native files in one ZIP. Include verified alternatives. Never assign runs to options that were only screened. A receiver can audit the package and request a separate replay in a clean workspace.

Optional maintenance extensions cover basic AC/DC battery energy storage (BESS), including self-consumption, time-of-use peak shaving and sizing sweeps, and a basic bill of materials (BOM) for equipment and cable quantities. They do not provide a trading strategy or medium-voltage network design.

## Windows quickstart

The Windows x64 `cp310-abi3` wheel includes the Rust kernel. CI tests CPython 3.10 and 3.12. Open PowerShell in the directory containing the tested wheel. For the last command, create `survey.txt` with the single line `Site: Mesa` in your workspace.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install ".\pvsyst_cli_mcp-0.211.1-cp310-abi3-win_amd64.whl[pdf]"
pvsyst status
pvsyst catalog --kind components
pvsyst inspect --action read --sources survey.txt --project campus
```

Omit `[pdf]` if you do not need `pypdf` for PDF text extraction. Configure your MCP client to launch `pvsyst-mcp` or `pvsyst-cli-mcp` from the same environment. Both start the same stdio server. CLI `--json -` reads the same request object as MCP.

Set `PVSYST_WORKSPACE` to a dedicated project directory (defaulting to the current directory). Use the same workspace for CLI and MCP. Inputs and ZIP destinations are relative to it. Keep `.pvsyst` private. It stores evidence bindings, native inputs and completed studies. Set `PVSYST_CLI` if the licensed 8.1.7.49382 executable is outside the default installation directory. Status checks neither launch PVsyst nor test the license.

## Read sources and bind claims

1. **Read.** Call `pv_inspect(action="read")` with the project scope and workspace-relative `sources`. The service uses deterministic decoders for `Station.json`, `Tariff.json`, `*.spec.json`, `.PAN`, `.OND`, supported `.DXF` geometry, weather and load CSV files and circuit registers. A `machine_structured` bundle needs no manual binding. For `.pdf`, `.xlsx`, `.txt`, `.md`, `.eml` and general tables, it returns `SourceBlock` records with UTF-8 byte ranges in the extracted text.
2. **Bind documentary evidence.** When `intake_state` is `needs_binding`, an operator or AI reader calls `pv_inspect(action="bind")` with the returned `evidence_id` and a `bind.v1` object, either inline as `submission` or in a workspace-relative `submission_file`. Use typed claims for grants, restrictions, grid limits, tariff bands, option deltas and data values. [Cite a whole block or an exact quote](docs/v2/v2-contracts.md#anchors-and-coverage), such as `{"block": 1, "quote": "Site: Mesa"}`. Account for every passage in every documentary block as `claimed`, `background` or `unresolved`. Check `coverage` and resolve outstanding passages before launch.

Use the latest `evidence_id`, the project scope as `case_id` and the cited authorization fact as `authority_id`. For comparisons include the authorized `candidate_ids` and `policy_id`. Revision budgets include the verified parent. Comparison budgets count remaining new starts. CLI exit code 3 gives no permission to retry.

Approved AC capacity and metered export limits are separate. Shared inverters need explicit MPPT assignments and multiple planes need a common origin reference. For incremental NPV, supply the reference option, firm dated offers, annual operating costs, valuation date, discount rate, study years, degradation and import/export rates at the signed grid boundary. Reports separate energy in kWh, first-year settlement and discounted year-end differences from the reference in currency minor units.

## What independent review changes

Before independent review, a documentary binding has `operator_interpreted` assurance. An approved study can run `PVsystCLI` simulations (`launch`), produce editable native projects and make exact comparisons of verified results (`compare`). Each action must stay within its authorization, restrictions and budget. The decision stays `Withheld(independent_review_required)`. Formal selection (`Recommended`), construction (`construct`) and quotation (`quote`) remain unavailable.

Use `pv_inspect(action="review")` to record independent agreement on the exact source bundle, claim set and block dispositions. The host verifies the reviewer and proof. If only the review changes, re-adjudication reuses verified `NativeReceipt` records with **zero additional PVsystCLI launches**. For `independently_reviewed` evidence, `recommend`, `construct` and `quote` each need a [grant and review covering that use](docs/v2/v2-contracts.md#permitted-uses). Construction and quotation also require accountable authority. All holds remain in force.

## What `pv_verify` checks

Matching file hashes establish agreement with the manifest. Independent review and live replay each have their own result. Read each of the six results separately.

| Dimension | Question |
|---|---|
| `archive_integrity` | Do the files and hashes match the manifest? |
| `source_anchors` | Do the citations match the source revisions, byte ranges and quotes? |
| `machine_reconstruction` | Can the structured observations and source blocks be reproduced? |
| `documentary_review` | Did an independent reviewer confirm the claims and block dispositions? |
| `engineering_recomputation` | Do the recalculated results, restrictions and decision agree? |
| `native_replay` | Did an authorized, isolated PVsystCLI replay reproduce the observations? |

## One registry, 16 tools

MCP and `pvsyst <cmd>` use the same typed requests. The V2 contract targets 25,500 bytes for the complete default `tools/list` response in compact UTF-8 JSON and a schema depth of 8. The limits are 30,000 bytes and 10 levels.

| MCP | CLI command | What to check or request |
|---|---|---|
| `pv_status` | `status` | Runtime, license and native capabilities |
| `pv_catalog` | `catalog` | Projects, variants, components and sites |
| `pv_inspect` | `inspect` | Read sources and blocks, bind cited claims or record a review against a fixed target |
| `pv_component` | `component` | Prepare and qualify components |
| `pv_weather` | `weather` | Acquire, bind and validate weather |
| `pv_load` | `load` | Prepare aligned demand |
| `pv_plan_design` | `plan-design` | Ground or roof reconstruction, proposal, sizing and feasibility |
| `pv_plan_revision` | `plan-revision` | Authorized model changes including equipment swaps |
| `pv_plan_comparison` | `plan-comparison` | Freeze candidates, screening, evidence and budget |
| `pv_run` | `run` | One unchanged explicitly authorized simulation |
| `pv_execute` | `execute` | Approve exact plan hash and execute |
| `pv_job` | `job` | Execution progress and accounting |
| `pv_results` | `results` | Retrieve observations, diagnostics and conclusions |
| `pv_price` | `price` | Reprice verified physical results |
| `pv_export` | `export` | Package without another simulation |
| `pv_verify` | `verify` | Audit, integrity, independent reference comparison or isolated replay |

**Check the plan before launch.** Supply either original sources or one validated `evidence_id`. Review the changes, exclusions, costs, restrictions and required starts in the preview. Send its exact `plan_sha256` to `pv_execute`. Changes to inputs, authority or budget require a new preview. Only a single unchanged unbudgeted run or an explicitly authorized isolated single replay may launch directly after preflight. Budgeted work and multi-run replay always require an approved plan.

## Engineering boundaries

| Package | Responsibility |
|---|---|
| `domain` | Immutable records, validation, identity and restrictions using only the standard library |
| `intake` | Decode machine formats, extract source blocks and validate cited claims |
| `modeling` | Reconcile evidence and solve geometry, equipment and wiring |
| `native` | Compile inputs, run PVsyst and read back saved state and intervals. `native.kernel` binds Rust |
| `decision` | Screen candidates, settle verified energy in Python and issue one conclusion |
| `delivery` | Read-only views, rendering, manifests, archiving and integrity checks |
| `surface` | Typed MCP and CLI operations |
| `extensions` | Opt-in maintenance BESS and basic BOM, connected only by `bootstrap.py` |

`service.py` coordinates studies. `verify.py` reconstructs the evidence and restrictions independently. The seven immutable records are `EvidenceLedger` (sources, claims, conflicts and reviews), `ProjectSpec` (physical intent), `ConstraintPolicy` (authority and budget), `ModelPlan` (solved design), `NativeReceipt` (what actually ran), `Adjudication` (the sole decision) and `StudyArtifact` (the sealed study). Receipts bind content by hash and carry no digital signature.

## Engineering checks

The [guardrails](docs/v2/guardrails-policy.json) flag files above 1,200 lines for notice and above 1,500 for review. Each function is limited to **100 lines and 25 AST decisions**. The private module allowlist can only shrink. It permits at most 25 modules total, one per leaf package and none in `domain` or `intake`. Cycles, cross-package private imports, packed statements and unexplained forwarding chains fail CI. Cargo owns the distribution version. The kernel ABI and engineering rules are versioned independently.

The permanent AST check in `arch_report.py --strict-prose` rejects natural-language regexes, keyword classifiers and downstream parsing of raw prose, quotes or diagnostic messages in production. Engineering decisions use typed claims and diagnostic codes. Run the offline checks from the checkout with Python 3.12.

```powershell
python scripts/arch_report.py --strict-prose
python scripts/run_tests.py --suite unit --workers 1
```
