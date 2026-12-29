# Migrate PVsyst CLI MCP from v0.109.0 to v0.200.0

V2 is a breaking change. The [V2 contract](v2-contracts.md) describes the target interface, not a claim that every operation has shipped. Check the [capability ledger](capability-ledger.json) before moving a production job. Keep the original project, evidence and V1 output together. Use a separate Windows x64 environment and a clean workspace for V2; do not overwrite the installed baseline.

V1 exposed **24 default tools** and 10 more through optional groups. V2 has **16 tools** in one registry shared by MCP and `pvsyst <cmd>`. Remove `PVSYST_TOOL_GROUPS` from client configuration, refresh `tools/list` and rebuild requests from the new schemas. There are no aliases. The default compact UTF-8 response targets 30,000 bytes (30 KB), with a 32,000-byte maximum and a schema depth limit of 10.

## The 24 default tools

The destination describes the engineering task to request, not a literal rename. Planning does **not** start a simulation. Preparing a new weather series may invoke the licensed site and weather converters. In this development build, status does not administer licenses, and component preparation qualifies existing PAN and OND files. Unsupported actions return a blocking explanation.

| v0.109.0 default | v0.200.0 destination | Migration action |
|---|---|---|
| `pvsyst_capabilities` | `pv_status` | Check runtime and native capabilities. |
| `pvsyst_license_info` | `pv_status` | Check the local license before scheduling work. |
| `pvsyst_list_projects` | `pv_catalog` | Find a project and its variants. |
| `pvsyst_get_variant_parameters` | `pv_inspect` | Cite the saved state and check conflicting evidence. |
| `pvsyst_list_components` | `pv_catalog` | Resolve equipment identities. |
| `pvsyst_build_sourced_component` | `pv_component` | Bind source revision, model column, units and conditions. |
| `pvsyst_resolve_location` | `pv_catalog` | Resolve the site before binding weather. |
| `pvsyst_acquire_weather` | `pv_weather` | Acquire and validate station data. |
| `pvsyst_create_grid_storage_system` | `pv_plan_design` | Request basic storage only with the maintenance extension enabled. |
| `pvsyst_optimize_bess_sizing` | `pv_plan_comparison` | Bound the optional storage sizing sweep and verification budget. |
| `pvsyst_build_sfi` | `pv_plan_design` | Specify required observations; the output contract drives SFI creation and readback. |
| `pvsyst_run_simulation` | `pv_run` | Only one explicitly authorized, unchanged, unbudgeted simulation. |
| `pvsyst_run_batch_sweep` | `pv_plan_comparison` | Freeze feasible candidates and a launch budget. |
| `pvsyst_simulate_design` | `pv_plan_design` | Distinguish reconstruction from a new proposal; preserve installed wiring. |
| `pvsyst_run_house_task` | Removed | For a conventional C&I roof, use `pv_plan_design` with documented roof sections. No residential adapter. |
| `pvsyst_read_results` | `pv_results` | Retrieve observations and coverage from the receipt. |
| `pvsyst_diagnose_results` | `pv_results` | Check loss channels, evidence gaps and restrictions. |
| `pvsyst_suggest_sizing` | `pv_plan_design` | Check physical strings, inverter limits and MPPT assignments. |
| `pvsyst_project_handoff` | `pv_export` | Export the sealed study rather than a separate project archive. |
| `pvsyst_run_engineering_task` | Split by intent | Use `pv_plan_design`, `pv_plan_revision` or `pv_plan_comparison`; do not pass a generic task envelope. |
| `pvsyst_evaluate_economics` | `pv_price` | Reprice verified intervals without rerunning the physical model. |
| `pvsyst_generate_report` | Removed | Use `pv_export` for decision documents and the evidence package, not a display report. |
| `pvsyst_export_engineering_delivery` | `pv_export` | Use the same ZIP for every supported study. |
| `pvsyst_run_feasibility_study` | Removed | Plan the physical design first; request a separate comparison if needed. |

## If you enabled the 10 optional tools

| v0.109.0 opt-in | v0.200.0 destination | Migration action |
|---|---|---|
| `pvsyst_license_activate` | `pv_status` | Request the authorized license action explicitly. |
| `pvsyst_license_deactivate` | `pv_status` | Do not infer deactivation from a status query. |
| `pvsyst_license_sync` | `pv_status` | Select license synchronization explicitly. |
| `pvsyst_export_logs` | `pv_export` | Request the permitted diagnostic attachments. |
| `pvsyst_update_variant_parameters` | `pv_plan_revision` | Cite authority for each change and create a child variant. |
| `pvsyst_update_component` | `pv_component` | Qualify the revised equipment data before planning a replacement. |
| `pvsyst_prepare_weather` | `pv_weather` | Bind site and meteorological inputs to one clock. |
| `pvsyst_prepare_load_profile` | `pv_load` | Align the demand cadence, units and time offset. |
| `pvsyst_optimize_variant` | `pv_plan_comparison` | Authorize the candidate set rather than delegating selection. |
| `pvsyst_compare_design_options` | `pv_plan_comparison` | State the evidence required to compare and recommend. |

## Approval and execution

Replace a V1 dry run and design digest with **`pv_plan_*` → review → `pv_execute`**. The three additional operations for execution, tracking and verification are part of the 16, not optional groups.

1. **Inspect the evidence.** Supply either original sources or an `evidence_id` that still validates in the authorized workspace. Resolve contradictions against the cited revisions. A missing grid approval is not a zero export limit. An installed MPPT connection cannot be optimized away.
2. **Choose the purpose.** Use `pv_plan_design` for as-built reconstruction or a new fixed-tilt ground or conventional C&I rooftop design. Use `pv_plan_revision` for authorized equipment, geometry, weather or loss changes. Only a revision may reuse a verified baseline for the same project, variant and year. A new design acquires its own baseline.
3. **Budget a Phase 3 comparison.** With `pv_plan_comparison`, freeze the authorized candidates, budget, mandatory observations and reasons for exclusion. Screening estimates order candidates only. For example, a verified zero inverter clipping loss is not missing data, but cannot justify a clipping-reduction claim. An independent basis must be documented before approval to compare regardless of clipping.
4. **Authorize the exact preview.** Return the unmodified `plan_sha256` to `pv_execute`. It binds the evidence, model, authority, changes, candidates, budget, build and output requirements. Replan if any change. Do not retry an uncertain launch until it is reconciled. `pv_job` reports attempts and budget used; a timeout after process start still costs a start.
5. **Read the conclusion.** `pv_results` distinguishes `Withheld`, `NeedsVerification`, `Tie` and `Recommended`. Only `Recommended` identifies a selection. A roof studied on sensitivity-only authority remains unsuitable for recommendation, construction and quotation, even after export or replay. A tariff-only change via `pv_price` changes the study identity, not the model or receipt.

An explicitly authorized unchanged single run (`pv_run`) and an explicitly authorized isolated single replay (`pv_verify`) may launch directly after internal planning and preflight only when unbudgeted. Budgeted work and multi-run replay always need preview and approval. Native work requires licensed PVsyst 8 and one running process per Windows profile. Inspection, pricing, export and integrity checks spend no starts.

### Original correspondence and document-only review

Pass the original correspondence, equipment certificates, circuit schedules, surveys and hourly series together. A document can serve more than one purpose. Cite the project in the instrument itself: the `project` request argument only selects a scope. The signed instruction must identify the authorized action, alternatives, objective and start allowance. An equipment model or a quote does not authorize a substitution. Explicitly identify the option and affected plane for a local pitch or tilt change; other planes and connections are retained.

`pv_inspect` reports cited facts, conflicts, prohibited uses and remedies. Review the `source_id` and `locator` of each disputed fact. A commissioned controller is evidence of an installed setting, not utility permission. Supply the dated approval and commissioning record for the same meter, direction and period. A correction must identify the earlier permit and revision; it does not replace unrelated obligations.

For a document-only comparison, submit the inspected option and policy identifiers with `budget: 0`. No simulation receipt is required and no executable approval is returned. Resolve each independent hold before seeking a new preview. A blank price is not zero: an authorized energy comparison can proceed without an investment quote. An investment decision requires firm, applicable costs and a signed reference for recurring and upfront differences. A sensitivity-only study can retain measured results but cannot select an option.

## One handover ZIP

`pv_export` reads the sealed study without a new simulation. Replace separate project and report archives with this layout:

```text
package.json                 Study, scope, candidates, run references and file digests
decision.json                Machine-readable adjudication
decision.md                  Engineering explanation
decision.csv                 Tabular decision data
evidence/                    Cited inputs and permitted supporting files
evidence/study.json          Sealed StudyArtifact
runs/<id>/receipt.json       NativeReceipt for this actual run
runs/<id>/native/            Permitted native inputs and outputs for this run
SHA256SUMS                   Checksums for the package contents
```

Preserve verified alternatives even when they lost. Screened-only options have no fabricated receipt. At the receiving end, use `pv_verify` to check the manifest, hashes, evidence bindings and permitted uses. Compare an independent reference or explicitly request replay in a clean workspace with matching native dependencies. If restricted files cannot be supplied, report the replay limitation. An integrity check is not a replay; a disagreement fails verification without rewriting the original conclusion.

## What stays in v0.109.0

The [frozen V1 tag](https://github.com/Anonymousnake/pvsyst-cli-mcp/tree/v0.109.0) preserves the old implementation. If a job depends on these features, keep it in a separate `pvsyst-cli-mcp==0.109.0` environment. Do not import V1 into V2 or relabel an unsupported plant as fixed tilt.

- **Plant and site design:** residential `house` adapter, trackers and terrain draping, ground domes, off-grid and genset design, civil and geotechnical calculations, DEM hydrology, grading and piles, roads and fences, wind stow, snow and multi-year TMY synthesis.
- **Electrical studies:** medium-voltage collection networks, load flow and short circuit, cable life-cycle cost optimization, transformer thermal ageing and IEC 61724 SCADA diagnostics. The optional basic BOM covers equipment and cable quantities only.
- **Commercial studies:** Monte Carlo financing, spot-price optimization, revenue stacking and advanced dispatch. Only basic AC/DC BESS, self-consumption, time-of-use peak shaving and sizing sweeps remain as maintenance options.
- **Alternative engines:** predesign Pareto search, competing iteration and ranking engines, and surrogate shading, bifacial, mismatch, MPPT and RBF models. Standalone repowering becomes an authorized revision; the old feasibility workflow is not retained.
- **Reports and interfaces:** Excel and bankability workbooks, HTML/WebGL previews, presentation reports and single-line diagram (SLD) export. SLD ingestion remains. Retired Rust serialization bridges, settlement, directory scanning and ranking exports have no compatibility layer. Cargo supplies the distribution version; a release number is not a kernel ABI check.

## Migrating Python integrations

Use the typed study service instead of importing legacy workflow helpers. `surface` exposes the CLI and MCP requests; `intake` extracts cited facts; `modeling` solves the physical design; `native` runs and reads back PVsyst; `decision` settles energy and issues the only conclusion; `delivery` packages it without recalculation. `domain` defines the shared values. Only `bootstrap.py` connects optional `extensions`.

Persist the seven immutable records with their schema versions: `EvidenceLedger`, `ProjectSpec`, `ConstraintPolicy`, `ModelPlan`, `NativeReceipt`, `Adjudication` and `StudyArtifact`. A saved V1 result dictionary is not a verified V2 receipt. Reconstruct the study from original evidence instead of copying status labels.

For contributions, the [code checks](guardrails-policy.json) use advisory file-length thresholds of 1,200 and 1,500 lines, not a file-size failure. Functions are limited to 100 lines and 25 AST decisions. The shrinking private-module allowlist permits at most 25 modules in total. See the [Windows quickstart](../../README.md) for the offline checks.
