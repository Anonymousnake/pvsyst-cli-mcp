# Changelog

All notable changes to `pvsyst-cli-mcp` are documented here.

## v0.81.0 — Gable roof design selection, feasibility calendar/meter integration, monthly risk analysis, sharded report breakdown and hotspot slimming

- **Gable Roof Support in Design Option Comparison (`api/schemas_design.py`, `workflows/design_selector_roof.py`)**: Enabled `site.planes` opposite-slope gable roofs (with optional `gable_ridge_axis="x"|"y"`) inside `pvsyst_compare_design_options`, splitting whole strings across both slopes proportionally for symmetric and asymmetric gables, supporting dual-MPPT shared or dedicated inverters, and exposing `gable`, `gable_ridge`, and `orientations` on selected candidates.
- **One-Shot Feasibility Study Calendar & Meter Validation (`api/engineering.py`, `workflows/{_optimize_helpers,optimize,_study_jobs}.py`)**: Threaded optional `calendar`, `meter_comparison`, and `meter_settlement` through `pvsyst_run_feasibility_study` (sync and background jobs) into `evaluate_economics` and `generate_report`, with fail-closed preflight rejection of unsupported `calendar` + positive `bess_sizing` combinations.
- **Monthly Calendar Sensitivity Tornado & P50/P90 Risk (`contracts/reporting.py`, `engineering/{_economics_monthly_risk,_economics_monthly,economics}.py`, `workflows/{_report_finance,_excel_monthly}.py`)**: Enabled single-factor sensitivity (`capex`, `yield`, `tariff`, `degradation`) and P50/P75/P90/P99 exceedance projections inside monthly calendar mode (including phased FiT → TOU timelines) with bilingual HTML risk tables, static formula-injection-safe `Sensitivity` / `P50_P90` Excel worksheets, and strict red-gate suppression.
- **Multi-Zone / Sharded `Zone_Breakdown` in HTML & Excel Reports (`contracts/requests.py`, `api/engineering.py`, `workflows/{_report_shards,report,excel_report}.py`)**: Added optional `sharding_summary` support to `pvsyst_generate_report`, rendering bilingual multi-zone tables in HTML, appending a static `Zone_Breakdown` Excel sheet, and surfacing capacity/energy reconciliation warnings.
- **Core Module Slimming (`engineering/{_diagnostics_checks,diagnostics,_economics_monthly_risk,economics}.py`, `workflows/{_repower_helpers,repower,_optimize_helpers,optimize}.py`)**: Extracted cohesive pure helpers from four 886–900 LOC hotspot modules with zero breaking changes to public APIs.

## v0.80.0 — Two-face gable roof auto-layout, phased monthly TOU tariffs, sharded delivery reconciliation and Python 3.10 AST guard

- **Two-Face Gable Roof Geometry, Auto-Layout & Dual-MPPT Allocation (`api/schemas_scene.py`, `scene/{_roof_gable,_roof_planes}.py`, `workflows/{_roof_multiplane,house_auto}.py`)**: Added bounded 2-face opposite-slope gable roof support (`mode="roof_flush"`, optional `gable_ridge_axis="x"|"y"` or auto-detected shared ridge) with collinear shared-ridge validation, ridge height continuity checks (`<= 0.05 m`), outward slope normal / valley rejection, watertight extruded roof solids, single-scene dual-orientation (`orientation_id=1/2`) contiguous string packing, and asymmetric dual-MPPT shared-inverter or dedicated-inverter circuit allocation.
- **Phased Monthly Calendar Pure-PV TOU Settlement & Reporting (`api/schemas_economics.py`, `engineering/{_economics_monthly_tou,_economics_monthly,economics}.py`, `workflows/{_report_finance,_excel_monthly}.py`)**: Enabled `mode="tou"` with `tou_periods` inside `calendar.phases` (hourly CSV parity `< 1e-6` with the hourly engine, exact affine break-even CAPEX/yield/PR, strict rejection of annual-scalar approximation or unverified monthly BESS+TOU mixing) and surfaced effective tariff rates plus per-period TOU breakdowns across bilingual HTML reports and a static, formula-injection-safe `TOU_Periods` Excel worksheet.
- **Multi-Zone / Sharded Delivery Package Index & Capacity Reconciliation (`contracts/sharded_delivery.py`, `workflows/{_shard_delivery,engineering_delivery,_handover_inputs}.py`)**: Added checksummed `shards/index.json` and `shards/OVERVIEW.md` linking per-shard projects, zones, variants, capacity, yield and relative artifact paths, backed by a strict total module/kWp/E_Grid reconciliation gate that blocks publication on mismatches.
- **Python 3.10 Compatibility Fix & Static AST Guard (`workflows/engineering_delivery.py`, `tests/unit/core/{test_v080_py310_guard,test_architecture_guards}.py`, `scripts/ci_checks.py`)**: Replaced Python 3.11+ `hashlib.file_digest` with a Python 3.10-compatible streaming SHA-256 loop, added a repository-wide Python 3.10 AST guard in CI blocking 3.11+ syntax/stdlib regressions, and enforced `contracts/` layer purity.

## v0.79.0 — Evidence-gated design selection, background option comparisons, multi-plane roof selection, meter validation reports and house-run feasibility binding

- **Evidence-Gated Design Selection (`contracts/selector.py`, `workflows/_selector_gate.py`, `workflows/design_selector.py`)**: Separated numeric ranking (`numeric_top_design` and full `comparison_table`) from gate-approved recommendations (`recommended_design`, `evidence_gate`, `diagnostic_only`); red-gated top scorers stay visible as diagnostic-only with explicit blockers while promoting the best eligible candidate (or returning `recommended_design=None` when none qualifies).
- **Durable Background Comparisons & Multi-Plane Roof Selection (`api/engineering.py`, `api/schemas_design.py`, `workflows/_selector_jobs.py`, `workflows/design_selector_roof.py`, `workflows/_design_plan.py`)**: Added `background=true` / `job_id` polling with candidate family/weather/report target locks and atomic reconnect progress to `pvsyst_compare_design_options`; enabled `site.planes` (2–8 named planes) for unified single-scene multi-elevation rooftop comparisons.
- **Measured Meter Validation in HTML/Excel Reports & Handovers (`contracts/meter_report.py`, `contracts/requests.py`, `workflows/_report_meter.py`, `workflows/_report_i18n.py`, `workflows/report.py`, `workflows/excel_report.py`, `workflows/_handover_documents.py`)**: Connected `meter_comparison` and `meter_settlement` into `pvsyst_generate_report`, rendering bilingual HTML validation panels, an Excel `Meter_Validation` sheet, and redacted handover summaries while enforcing strict meter-boundary checks and explicit `not_assessed` reporting; slimmed `report.py` to 839 LOC.
- **Direct House-Run Feasibility Binding & Atomic Shared-Power Circuit Resizing (`workflows/_feasibility_house.py`, `workflows/optimize.py`, `workflows/_study_jobs.py`, `project/circuit.py`, `project/circuit_branches.py`)**: Added mutually exclusive `house_run_manifest` support to `pvsyst_run_feasibility_study` (sync and background) so verified roof runs chain straight into BESS sizing, economics, and reports; enabled atomic complete-group resizing of verified shared-inverter multi-MPPT circuits (`PowerSharingInverterId >= 0`).

## v0.78.0 — Unified background jobs, multi-elevation roof auto-layout, high-fidelity 3D previews and design-flow monthly GHI calibration

- **Unified Background Execution Across Design, Batch, Feasibility & BESS (`contracts/jobs.py`, `api/{simulation,engineering,storage}.py`, `workflows/{_sim_jobs,_sim_job_store,_job_targets,_design_outputs,_design_jobs,_batch_jobs,batch,_study_jobs}.py`)**: Extended the durable workspace-scoped job registry (`background=true` / `job_id` polling, deduplication, family/file output target conflict locking, secret redaction, and restart-safe stale detection) to `pvsyst_simulate_design`, `pvsyst_run_batch_sweep` (preserving legacy `sweep_name` polling alongside UUID `job_id`), `pvsyst_run_feasibility_study`, and `pvsyst_optimize_bess_sizing`; fail-closed `BackgroundJobUnsupportedError` rejects non-statically-enumerable dynamic combinations before launch.
- **Multi-Elevation Roof Auto-Layout & Net Hole-Subtracted Area (`api/schemas_scene.py`, `scene/{roof_geometry,roof_layout,_roof_planes}.py`, `workflows/{house_auto,_roof_multiplane}.py`)**: Added bounded 2–8 plane `auto_layout.planes` support (same-orientation stepped/multi-elevation roofs) with a shared rotation pivot, per-plane slabs/parapets merged into ONE native 3D shading scene, higher-plane XY footprint exclusion on overlapping lower planes, continuous cross-plane string numbering, and non-double-counted courtyard/skylight hole subtraction for net `roof_area_m2` and GCR.
- **High-Fidelity 3D Preview & Direct House-Run Report Binding (`contracts/preview.py`, `contracts/requests.py`, `api/{schemas_economics,engineering}.py`, `workflows/{_report_run,report,report_layout,preview_html,_preview_scene,_preview_webgl,_preview_interact,_handover_documents}.py`)**: Modularized `preview_html.py` (627 LOC), preserved real 3D obstacle mesh triangles instead of collapsing to boxes or defaulting missing coordinates to `(0, 0, 0)`, added True-North compass, `coordinate_audit`, collision/contact highlights and verified string membership across Canvas/WebGL2 and Plotly layouts, enabled direct `house_run_manifest` binding in `pvsyst_generate_report`, and included `coordinate_frame`/`geometry_audit` in redacted handover summaries.
- **Monthly GHI Calibration Through Design & Shared Weather Pipelines (`api/schemas.py`, `workflows/{design,_design_weather}.py`, `weather/shared.py`)**: Threaded `weather.monthly_ghi_target` through `pvsyst_simulate_design` and `prepare_shared_weather` for `csv`, `open_meteo`, `pvgis_tmy`, and `nasa_power` weather preparation with explicit fail-closed rejection on already-bound `existing` `.MET` or `synthetic_from_site` weather.

## v0.77.0 — CAD coverage ledger, heterogeneous house asset & MET preflight, unified electrical basis, multi-column PAN extraction and HTML/Excel financial parity

- **CAD Coverage Ledger & Zero Silent Truncation (`scene/_cad_coverage.py`, `cad_import.py`, `dxf_import.py`)**: Added structured response-only `cad_coverage` accounting (candidate/accepted/rejected/simplified/assumed-height obstacles, units, coordinate transform, per-layer/per-object counts, deliberate exclusions vs parse failures, and fidelity status); blocked silent truncation past `MAX_OBSTACLES = 64` across CAD and inline merges; required explicit `dxf_layers.boundary` disambiguation when multiple non-nested building footprints exist while preserving single-building and nested-courtyard behavior.
- **Heterogeneous House Asset Inventory & Pre-Write MET Calendar Guard (`contracts/house_assets.py`, `workflows/_house_assets.py`, `_house_preflight.py`, `house.py`, `revision.py`, `_handover_inputs.py`)**: Tracked and fingerprinted every resolved PAN/OND across all house subarrays separately from genuine database dependencies, verified the full inventory on resume and handover without fabricating retrospective hashes for legacy heterogeneous runs, and enforced `inspect_met_calendar()` + `reject_known_bad_met()` before the first house project or checkpoint write.
- **Unified Electrical Sizing Basis (`api/schemas_scene.py`, `engineering/_sizing_basis.py`, `sizing.py`, `workflows/house_auto.py`, `design_selector_roof.py`, `design_helpers.py`, `project/synthesize.py`)**: Resolved one checked electrical basis (strict IEC/UL voltage standard without cross-standard fallback, whole-degree design temperatures via `project/temperatures.py`, and explicit provisional tagging for estimated converter MPPT limits) across sizing, roof auto-layout, roof selection and house PRJ synthesis.
- **Multi-Column PAN Datasheet Extraction & IEC/UL Catalog Separation (`components/_pan_text.py`, `datasheet_extract.py`, `store.py`, `api/projects.py`, `rust/pvsyst_core_rs/src/parser.rs`)**: Upgraded PAN extraction to model-first multi-column power-bin selection isolating STC from NMOT/NOCT and rear-gain tables with fail-closed `ambiguous_model`/`incomplete_citations` handling; separated `v_max_iec` and `v_max_ul` in both single-file Python and Rust bulk catalog parsers and added optional `voltage_standard` filtering to `pvsyst_list_components`.
- **Unified Financial Report Model & HTML/Excel/BESS Parity (`contracts/reporting.py`, `contracts/requests.py`, `api/schemas_economics.py`, `api/engineering.py`, `workflows/_report_finance.py`, `report.py`, `_excel_monthly.py`, `excel_report.py`)**: Connected `calendar`, `compare_to` and `reference_ghi_kwh_m2` to `pvsyst_generate_report`; unified HTML and Excel around one immutable `ReportFinancialModel` with per-scenario red-gate masking, named baseline ΔNPV references, Year-0 cumulative cashflow including `upfront_opex`, verified `recommendation.selected` BESS accounting (suppressing screening breakdowns when withheld), and labeled evaluator-derived monthly phased Excel schedules alongside unchanged annual live-formula workbooks.

## v0.76.1 — Engineering correctness hardening, concurrency boundaries and CI/test coverage fixes

- **Unified Ground/Tracker Geometry, Digest & GCR (`modeling/_ground_geometry.py`, `_ground_design.py`, `resolve.py`, `scene.py`, `regular.py`, `workflows/utility*.py`, `project/template.py`)**: Normalized flat and nested single-axis tracker fields (`axis_azimuth_deg`, `min_phi_deg`/`max_phi_deg`, rotation bounds and azimuth fallback) in one shared helper so solver, scene summary and native compiler agree; included `wind_stow`, `wind_stow_speed_ms`, `wind_stow_position_deg`, `central_gap_m`, `pitch_slope_deg` and `irrad_optimiz` in `design_digest`; unified GCR collector-width/gap and default row counts across solver and compiler; stopped silently zeroing missing required inputs in `modeling/intent.py`.
- **Variant Cache, Ageing & Schema Hygiene (`project/variant_updates.py`, `synthesize.py`, `bifacial.py`, `api/_schema_base.py`, `api/projects.py`, `api/simulation.py`)**: Fixed rename-only variant edits stripping cached simulation results, removed unreachable ageing checks while preserving active main-flag/horizon/P50 guards, eliminated redundant double normalizations, rejected explicit cost fields in economics `mode="none"`, echoed normalized written currency, and consolidated the repeated strict schema base without altering the 24-tool / 48.5 KB wire schema.
- **Fail-Closed Workflow & Domain Physics Fixes (`workflows/bess_optimize.py`, `_cabling_feedback.py`, `_shade_mppt.py`, `report.py`, `revision.py`, `repower.py`, `_bvh_surrogate.py`, `_pareto_opt.py`, `engineering/*`, `energy/storage.py`, `components/*`, `weather/*`, `rust/pvsyst_core_rs`)**: Blocked raw path fallback in `bess_optimize.py`, stopped silent default fabrication in `_cabling_feedback.py` and `_shade_mppt.py`, preserved empty `utility_summary` warnings, aligned scalar vs list strict diagnostics in `report.py`, deduplicated `revision -> repower` preflight, aligned clear-sky solar clock with longitude/EoT, fixed large-plant inverter count window truncation (`catalog_selection.py`, `sizing_excel.rs`), gated invalid negative battery discharge before PR attribution, fixed double soil-resistivity scaling in buried-cable thermal calculations (`powerflow_civil.rs`), added weekday/weekend split handling for TOU `day_type="all"`, aligned `store.py` refit qualification and PAN/BTR bindable readiness, narrowed `builder.py` lock scope, and hardened PVGIS timestamp and horizon cache site checks.
- **Concurrency & State-Transition Hardening (`workflows/batch.py`, `_sim_job_store.py`, `_sim_jobs.py`, `excel_report.py`, `native/_winlaunch.py`, `native/cli.py`, `_accel.py`, `api/context.py`)**: Eliminated `batch.py` pre-start polling crashes and unhandled worker exceptions, isolated corrupt sibling records and guarded against Windows PID reuse (`started_by_instance` + process creation time) in `_sim_job_store.py`, added post-lock cancellation cutoff and request-local queue snapshots in `_winlaunch.py`/`cli.py`, serialized fallback Rust loading in `_accel.py`, bucketed `excel_report.py` publish locks by target directory, and made `Results`/preview resource listing tolerant of concurrent cleanup.
- **CI Discovery & False-Green Test Remediation (`scripts/ci_checks.py`, `scripts/run_tests.py`, `scripts/live_smoke.py`, unit/integration/E2E tests)**: Switched `ci_checks.py` to automatic discovery of all offline integration suites (closing the 7-test CI omission gap), made `--changed` recognize Rust changes and rejected all-skipped runs, repaired the cache-race bypass and wrong-reason CSV failure tests, added independent numerical oracles and native execution checks to `test_rust_parity.py`, eliminated conditional/empty-collection false greens across workflow tests, and tightened `live_smoke.py` and E2E artifact verification.

## v0.76.0 — Roof coordinate audit, pre-write topology diagnostics, direct MET date preflight and durable background jobs

- Expose top-level `coordinate_frame` and `geometry_audit` on `pvsyst_run_house_task(dry_run=true)` (`scene/_roof_audit.py`), reporting input/scene/ENU frames, rotation centers, applied/optimized angles, forward/inverse 2D transforms, ENU bounding boxes and outer-edge true-north headings while keeping compact previews within budget (`_response_compact.py`).
- Validate house and mesh obstacle surfaces before any `.pvc2`, project, checkpoint or CLI write (`scene/_surface_topology.py`, `workflows/_house_preflight.py`) across both new and resumed runs, raising structured `SceneValidationError` diagnostics with the exact object name, source path, face index and original 0-based bad edge vertices and coordinates.
- Preflight explicit year-bearing `start_date`/`end_date` arguments against declared `.MET` calendar spans in `pvsyst_run_simulation` (`weather/_met_calendar.py`, `workflows/_simulation_weather.py`) before license or CLI calls, handling generic 1990 references, partial/cross-year files, leap days and 2-digit years without blocking unreadable headers.
- Add shared workspace-isolated background execution (`background=true` / `job_id` polling) to `pvsyst_run_simulation` and `pvsyst_run_house_task` (`workflows/_sim_jobs.py`, `workflows/_sim_job_store.py`) with cross-process registration locks, request deduplication, output-target conflict rejection, non-blocking polling, runtime re-binding and restart-safe terminal readback.

## v0.75.0 — Physical PVC slot capacity, monthly phased economics, monthly GHI calibration and OND table extraction

- Unify `.pvc` slot capacity accounting across parsing, clustering, sizing and simulation (`scene/_pvc_capacity.py`): use verified per-table integer module grids bounded by collector area rather than converting gap-inclusive outer table area back into slots, while reporting `module_face_area_m2` and `slot_basis`.
- Add optional monthly calendar projection (`calendar`: `commissioning_month`, ordered `phases` with inclusive `through`, optional `end_month`, month-end discounting `(1+r)^(-m/12)`, and explicit rejection of unsupported combinations), same-model break-even thresholds (`break_even_capex`, `break_even_yield_kwh`, `break_even_pr_pct`), and explicit `compare_to` marginal deltas in `pvsyst_evaluate_economics`.
- Add optional `monthly_ghi_target` proportional GHI/DHI calibration in `pvsyst_prepare_weather` (`weather/_monthly_bias.py`), preserving immutable source files while keeping normalized hourly CSVs, monthly tables, `.SIT`/`.MET`, manifests and readback verification consistent.
- Upgrade OND datasheet text extraction (`components/_ond_text.py`) with model-first multi-column table selection, common manufacturer label/unit/range variants, and strict fail-closed ambiguity handling without forging bindable citations.

## v0.74.0 — Workspace-bound MCP servers and lazy engineering operations

- Build all tool groups through one factory and use public SDK methods for registration and schema presentation. Retain the default, core and full tool surfaces.
- Pin CLI, workspace, component paths and retry limits per server. Keep legacy tool group declarations in sync with registration. Isolate concurrent tool calls and resource reads while retaining shared locks for clients editing the same workspace.
- Apply cancellation and one wait budget across in-process workspace and Windows profile contention.
- Load engineering and workflow exports on demand. Keep the Rust core required for native formats. See [embedding and release checks](docs/runtime.md).

## v0.73.0 — Typed project requests and explicit evidence

- Separate electrical, geometry, module, site and file options in utility compilation. Introduce typed standalone, simulation and report requests with keyword-compatible entry points.
- Move shared models out of workflow internals. Separate native CSV reading, variant cleanup, publication, coordinates and shared weather preparation. House and load creation run in workflows.
- Label derived iteration metrics and report native input verification, engineering review, field accuracy and delivery coverage independently.

## v0.72.0 — Guard native execution and account for actual launches

- Bound shared Windows profile waits independently of simulation time. Expose wait time and protection through capabilities and allow cancellation from Python.
- Warn on unverified builds. Persist only the original selection during protected launches, verify restoration and stop on unresolved recovery records.
- Charge simulation budgets only after a successful start. Package checks can exercise an installed wheel via `PVSYST_TEST_INSTALLED=1`. See [operations](docs/runtime.md).

## v0.71.0 — Bounded native design iteration and handover

- Screen a user-bounded candidate grid with Rust and charge each actual native simulation launch, including retries and device checks. Preserve the baseline and independent project outputs.
- Verify complete annual hourly runs against the same devices and weather. Prioritize permitted corrections for shading or clipping, enforce the original limits and rank evidence gaps with controlled single-variable comparisons.
- Package the selected project or roof run in a new local ZIP with native inputs, output evidence, physical schedules, assumptions, comparison tables, checksums and explicit coverage. See [iteration and handover](docs/iteration.md).

## v0.70.0 — Connected layouts and cable models

- Pack fixed and tracking tables within surveyed ground boundaries, terrain and exclusions. Reconcile modules, strings, inverter ports and native subarrays.
- Plan multiple roof meshes with stable module IDs, shading samples, locked cross-table wiring, equipment locations and both terminal paths. Apply direct string resistance from a documented conductor and verify the native circuit.
- Account for shared DC feeders, LV, transformers and MV at a stated operating point. Export a BOM and keep incompatible segments separate from native loss inputs. See [physical design examples](docs/physical-design.md).

## v0.69.0 — Native device qualification

- Rank loose PAN/OND files with source digests and explicit identity locks. Keep proxies, reconstructions and unverified equipment visible.
- Run a 480-hour isolated PVsyst experiment and check the nameplate, irradiance, temperature, operating voltage/current, inverter conversion and limiting losses. Reuse successful evidence only for the same device and runtime.
- Require passing evidence before a design run or probe a separate silicon fit against its original source data. See [device qualification](docs/device-check.md).

## v0.68.0 — Routed losses, roof strings and native response checks

- Derive subarray resistance from documented string routes, material, cross section and temperature. Resolve mounting assumptions, IAM, AC cable settings and bounded single-variable trials before simulation.
- Check module and obstacle contact in three dimensions, trace strings across roof tables and verify saved cell assignments. Reconcile multi-orientation ground layouts against each zone's capacity and table plan.
- Audit native response signals and matched controls through `pvsyst_read_results`. Separate missing evidence from passive periods and unexpected responses. Flag material differences between a single-plane monofacial nameplate and native energy references for review.
- Check aggregate string counts across subarrays and report DC, inverter AC and grid samples independently. See [loss models and native evidence](docs/physical-effects.md).

## v0.67.0 — Physical wiring and meter boundaries

- Plan nonuniform MPPT loads from zone inventories, labelled strings, per-port constraints, combiner ratings and physical inverters. Withhold ambiguous as-built designs and disclose bounded search results.
- Generate multi-plane fixed projects with distinct equipment circuits. Verify native subarray counts, angles, device names, power sharing and approved equivalents for unused inputs.
- Bind comparable local meter IDs to complete native exports and require independent exports for partial branches. See [physical network design](docs/physical-network.md).

## v0.66.0 — Project document intake and revision control

- Inspect multiple schedules and drawings together. Bind supplementary evidence, exact component matches, existing project metadata and selected revisions to a design preflight.
- Preserve per-group wiring, trace derived quantities to their inputs and prioritize outstanding questions. Check vision transcriptions against image hashes, ratings and counts.
- Load bounded, literal Excel data and existing single-plane variants. See [project intake](docs/design-sources.md).

## v0.65.0 — Spatial evidence, station weather and bounded sensitivity

- Check saved project albedo, tracker settings, bifacial fields and orientation wiring. Report roof zones, unused positions, missing geometry, per-cell string checks and native shading observations.
- Accept station CSV dictionaries, explicit time shifts, right-end labels, quality flags and supplied leap-day records. Preserve original and imported data for comparison.
- Reject incompatible physical meter scopes. Reconcile declared hourly AC losses at printed precision. Repair the low-voltage cable section written to each subarray and export its actual loss.
- Compare one parameter per trial against the same native baseline, with up to four additional runs on request. See [model evidence and examples](docs/model-evidence.md).

## v0.64.0 — Source-bound design and constrained electrical sizing

- Resolve labelled plans, model-specific tables and located drawing transcriptions. Expose missing data, conflicting ratings and dependencies before writing a project.
- Search uniform string and inverter counts against locked equipment, per-port ratings, available slots and combiner constraints. Withhold ambiguous as-built selections.
- Support existing CIS modules with explicit operating envelopes and ordinary single-port wiring. Expose the stored DC wiring mode and diagnostic-only low-light residuals. See [design sources](docs/design-sources.md).

## v0.63.0 — Fixed-array reconstruction and metering boundaries

- Build fixed planes from locked, uniform MPPT groups and monthly albedo. Check physical inverter counts, operating limits, the selected standard, the design digest and saved values before simulation.
- Specify equivalent DC resistance in milliohms per subarray. Preserve the native resistance mode and verify the saved wiring. Keep generated fixed-plane captions synchronized with their angles.
- Integrate inverter AC in regular summaries and distinguish missing observations. Detect conflicting PDF launch policies and report workspace and export failures.

- Use the checked whole-degree temperature envelope for new fixed, shed, tracker and dome projects. Verify the saved PRJ before simulation and allow read-only planning in a workspace without `Projects`.
- Report equipment origin, weather, geometry and outage assumptions. Reject known native weather load failures and expose timestamped source-to-SFI differences.
- Export inverter AC in `all_common`. Compare native grid AC, inverter AC or array DC with interval meter data using explicit time, unit and quality rules. See [meter comparison](docs/workflows-guide.md#计量对比).

## v0.62.0 — Meter-based storage dispatch and invoice reconciliation

- Generate no-storage, solar-charge and grid-enabled scenarios from the same load and PV series. Read interval AC power or align a native PV-only SFI CSV without resampling. Track usable stored energy across billing periods and expose losses and charging sources.
- Add fixed and rolling demand windows, monthly billing anchors through day 31, contracted minimum demand, excess multipliers, monthly fees and configurable tax. Reconcile invoice lines and period totals. See [meter examples](docs/decision-evidence.md#逐月复算工商业电费).
- Use the actual contract mode for invoice reconciliation. Annual capacity-versus-demand comparisons remain available for hypothetical scenarios. Customer-specific contract and bill acceptance requires the original data.

## v0.61.0 — Independent engineering replay and field evidence

- Bind native output definitions and both baseline and revised reports to the project. Check the complete delivery and all generated attachments before returning a ZIP.
- Add `python -m pvsyst_auto.replay` to check package integrity, compare a separately exported same-build reference, or replay grid revisions using an installed CLI and a new temporary workspace. Compare interval values as well as annual energy, PR and losses.
- Expand per-orientation and per-subarray readback. Document the measured two-build results for multiple module models, tree shading and thermal losses along with the limits of these fixtures.

## v0.60.0 — Verified recommendations and reliable batch recovery

- Separate the storage screening winner from the comparable, re-ranked recommendation. Apply the same diagnostic gate to study summaries and reports. Require run-bound source evidence for engineering-grade conclusions.
- Reject ambiguous parameter columns and bypass sweep caching if input hashes or the native CLI build cannot be established.
- Validate batch identities, echoed settings and requested metrics before ranking or resuming. Keep ageing sweeps on isolated variants and check the requested year set. Bind cached results to the CLI build and actual input files.
- Add `differences.md` and `replay.json` to engineering deliveries, including paired native baselines when available. Report measured transformer losses only when present in the native output.
- Reconcile aligned no-storage, solar-charge and grid-enabled billing periods through `pvsyst_evaluate_economics`. Distinguish contracted capacity charges from potential demand savings. See [evidence and settlement examples](docs/decision-evidence.md).
- Reuse the Windows and Linux offline test matrix for production publishing and verify package and release versions.

## v0.59.0 — Native Design Losses & Baseline Disclosure, Zero-Second Load Timestamps, CSV Storage PR Attribution & Roof Combiner Allocation

- **Native Design Losses & `loss_baseline_disclosure` (`workflows/_design_losses.py`, `api/schemas.py`, `api/simulation.py`, `workflows/design.py`, `workflows/simulation.py`, `workflows/utility.py`)**: Extended `DesignLossRequest` on `pvsyst_simulate_design` (without affecting non-design `LossRequest`) to accept native `soiling` (scalar `%` or 12 monthly values), `unavailability` (`none` / `periods` / seeded `random`), and `dc_wiring_loss_pct` (`[0, 99)` STC ohmic loss, computing exact per-subarray `RSCablageCh` from final PAN STC and string counts). Added top-level `loss_baseline_disclosure` reporting effective soiling, outages, ageing, and DC wiring provenance (`explicit`/`inherited`/`synthesized`/`unknown`) and disclosing `"Soiling is 0% and no system outages are scheduled."` on zero-baseline runs. Rejected conflicting `dc_wiring_loss_pct` + `apply_cabling_feedback=true` and unsupported `stand_alone` extended losses at preflight.
- **Strict Zero-Second Load & Availability Timestamps (`energy/profiles.py`, `energy/unavailability.py`, `workflows/bess_dispatch.py`)**: Added strict `parse_load_timestamp` accepting optional `:00` seconds across `iso`, `pvsyst_dot`, and `pvsyst_slash` plus ISO `T` separators (`YYYY-MM-DDTHH:MM:00`) while still rejecting non-zero seconds, fractional seconds, and timezone offsets across `_inspect_load`, `prepare_load_profile`, `load_snapshot`, `native_availability`, and `bess_dispatch`. Normalized load CSVs remain minute-only `pvsyst_dot` with tamper detection preserved.
- **CSV-Only Storage PR Attribution & Battery Coverage Consistency (`engineering/_storage_pr.py`, `engineering/diagnostics.py`)**: When `project`/`variant` is omitted on a storage CSV with valid nonnegative overlapping battery discharge (`> 1 kWh` and `>= 3%` of reference energy), `PR_TOO_LOW` reports `medium` (with `evidence_source="csv_battery_discharge"` and undetermined DC-array PR) for `0.50 <= PR < pr_min` while preserving `critical` for `PR < 0.50` so genuine PV faults are never masked. Unified `E_GRID_EXCEEDS_EARRAY` and `NIGHTTIME_EXPORT` coverage to report `missing_column`, `unrecognized_unit`, or `incomplete_column` whenever battery-column CSVs lack complete valid `EBatDis` values.
- **Roof Central/Combiner Inverter Allocation & Bounded Trimming (`workflows/house_auto.py`, `workflows/house.py`, `workflows/design_selector_roof.py`)**: Tracked explicit `NbMPPT`, `NbInputs`, and `IDCMax` declarations in `read_ond_electrical_limits` (rejecting invalid non-positive/inconsistent counts) so declared single-MPPT/single-input central inverters (`NbMPPT=1, NbInputs=1` with positive `IDCMax`, e.g., Satcon 75 kW) use their validated current-based parallel limit and emit an `"External DC combiner required"` warning across both `run_house_task` and `design_selector_roof`. Replaced unbounded silent string trimming with zero trimming when `target_dc_kw` is set and a strictly bounded (`<= 15%`), explicitly disclosed MPPT-alignment trim for free-sized roofs, while enforcing `[0.50, 2.20]` DC/AC bounds on `d >= 1` and physical inverter AC counting on shared E-W domes.

## v0.58.0 — SFI Deduplication, Verified BTR Block Limits, Central-Inverter Splitting & Storage-Aware PR Diagnostics

- **SFI Variable Deduplication (`native/cli.py`)**: Deduplicate `vi*` variable lists (preserving order) inside `build_sfi()` so `weather_manifest_name` simulations never emit duplicate `GlobHor` CSV columns that previously caused `failed/results`.
- **Verified PVsystCLI 8.1.7 `.BTR` Single-Block Topology (`components/single_diode.py`, `native/builtin_btr.py`, `native/error_diagnosis.py`, `energy/system.py`)**: Enforced empirically verified `2 <= NCellSerie <= 21(NMC)/25(LFP)` (`<= 80 V` nominal / `<= 92 V` max charge per block) when factoring into `NBlockSerie` (e.g., `40S -> 20x2`, `203S -> 7x29`, `200S -> 20x10`), with automatic nearest-composite voltage snapping for voltage-only requests, shared workspace `.BTR` preflight compatibility checks, and SOC window advisory warnings.
- **Single-MPPT Multi-Inverter Uneven String Splitting (`modeling/_mppt_allocation.py`, `workflows/design_helpers.py`)**: Extended automatic uneven string splitting to central multi-inverter designs (`NbMPPT=1`, `n_inverter >= 2`, e.g., `1852 strings / 16 inverters -> 4x115 + 12x116`) while rejecting zero-quotient (`strings < total_mppt`) allocations.
- **Voltage-First Explicit BESS Auto `S x P` Sizing (`energy/_bess_auto_sp.py`, `energy/system.py`)**: Prioritized caller-supplied `target_pack_voltage_v` (e.g., `742.4 V -> 29S x 458P`), tightened default-anchor voltage band to `+/-15%`, and added signed `voltage_deviation_pct` + `>15%` deviation warning.
- **Storage-Aware Time-Shifting PR Diagnostics (`engineering/_storage_pr.py`, `engineering/diagnostics.py`)**: Separated `annual_grid_export_pr` and `array_dc_pr` for active grid-storage shifting runs (`EBatDis > 1 kWh`), eliminating false `critical PR_TOO_LOW` alarms on healthy evening-shift BESS while still catching genuine PV DC underproduction.
- **Explicit `subarrays` + Temperature-Only `auto_sizing` & Zero-CLI Stale Digest Guard (`api/simulation.py`, `modeling/_ground_design.py`, `workflows/design.py`)**: Exported nested `auto_sizing` with `exclude_unset=True` when `spec.subarrays` is set; checked `expected_design_digest` / `edit.expected_design_digest` purely locally before `_native_preflight` so stale digests block with **0 CLI launches**.

## v0.57.0 — Half-Hour/Quarter-Hour Timezone Weather, Automatic Uneven MPPT Splitting & String-Aligned Roof Layout

- **Fractional-Timezone Weather Acquisition (`weather/_hourly_clock.py`, `weather/acquisition.py`)**: Full support across `pvgis_tmy`, `open_meteo_era5`, and `nasa_power` for half-hour timezones (`Asia/Kabul` +4.5, `Asia/Kolkata` +5.5, `Asia/Tehran` +3.5, `Asia/Yangon` +6.5, `Australia/Darwin` +9.5, `America/St_Johns` -3.5) via exact 50%/50% energy-preserving overlap rebinning onto native PVsyst `TimeZone=±X.5`, plus lossless `UTC+0.0` clock mode with civil timezone metadata for quarter-hour zones (`Asia/Kathmandu` +5.75) where PVsyst `.SIT` 1-decimal storage would otherwise round by 3 minutes.
- **Automatic Uneven MPPT Subarray Allocator (`modeling/_mppt_allocation.py`, `workflows/design_helpers.py`)**: Non-divisible string counts (e.g., Ejea 388 strings across 16 inverters / 96 MPPTs) automatically split into uniform dedicated inverters + at most one `power_sharing_inverter_id` shared inverter after strictly checking input-count, operating current, and `IscMax` limits.
- **String-Aligned Roof Auto-Layout (`scene/roof_layout.py`, `api/schemas_scene.py`)**: Opt-in `auto_layout.string_aligned_tables=true` aligns every rooftop table to an exact multiple of `modules_per_string` for seamless `wiring_mode="shade_aware_native"` integration, reporting exact modules and kWp trimmed for alignment.

## v0.56.0 — Zero-CLI Intent Gate, Ground Tracker Patching & Field-Test Hardening

- **Zero-CLI Pre-Simulation Intent Gate (`workflows/_design_plan.py`, `modeling/rank.py`)**: Extracted CLI-free candidate sizing and proxy ranking so unconfirmed `intent_assumptions` block `dry_run=false` in `< 0.5s` with **zero `PVsystCLI.exe` launches** (previously triggered 5 read-only CLI probes).
- **Ground Tracker / Dome / Strict `design_digest` & Semantic `edit` (`modeling/_ground_design.py`, `modeling/resolve.py`, `modeling/patch.py`)**: All ground architectures (including `ground_tracker`, `ground_dome`, and explicit `subarrays` / `strict` specs) now emit deterministic `design_digest` fingerprints and support stateless `edit` operations (`set_row_pitch`, `set_azimuth` -> `axis_azimuth_deg` on trackers, etc.) with before/after `pitch_m` & `gcr` in `engineering_diff`.
- **Explicit Shading Outcomes & Roof Wiring Pre-Check (`workflows/_shade_mppt.py`, `workflows/utility.py`, `modeling/wiring.py`, `workflows/house.py`)**: Surface top-level `shading_outcome` (`requested_mode`, `applied_mode`, `fallback_reason`) and explicit warning whenever `shade_aware_mppt=true` falls back to linear shading; report exact incompatible roof table names and `NModSerie` counts before writing a variant.
- **Launch-Boundary CLI Failure Diagnostics (`native/_cli_diagnostics.py`, `native/cli.py`)**: Capture structured, redacted first-attempt launch diagnostics (args, path lengths, workspace markers, exit code, elapsed time) before transient retry.
- **Observability & Constraint Sensitivity (`modeling/intent.py`, `native/cli.py`, `modeling/aggregate.py`, `api/context.py`)**: Re-size candidates across `site_area_m2` / `grid_ac_limit_kw` / `max_budget` ranges; include `viGlobHor` in `all_common`/`shading` SFIs and sharded merged CSVs; support `PVSYST_MCP_TOOL_GROUPS` as fallback alias for `PVSYST_TOOL_GROUPS`.

## v0.55.0 — Low-Information Ranged DesignIntent & Decision-Flipping Questions
- **Ranged Preliminary Option Screening (`src/pvsyst_auto/modeling/intent.py`)**: Added optional `intent_assumptions` (`DesignIntentAssumption`: `field`, `low`, `high`, `base`, `unit`, `impact`, `confirmed`, `question`) to `pvsyst_compare_design_options` (`DesignOptionsRequest`), supporting `tariff_rate`, `capex_per_kw_dc`, `architecture_capex.<architecture>`, `opex_per_kw_year`, `discount_rate`, `yield_uncertainty_pct`, `grid_ac_limit_kw`, `site_area_m2`, and `max_budget`.
- **One-at-a-Time Sensitivity & `decision_flipping_questions`**: Evaluates all candidates together across `[low, base, high]` bounds without mutating caller inputs, returning `ranged_options` (`[low_value, base_value, high_value]`, `rank_range`, `can_win`) and prioritized `decision_flipping_questions` sorted by winner-flipping and unconfirmed high-impact status first.
- **Formal Simulation Confirmation Gate**: Running `pvsyst_compare_design_options(dry_run=false)` with any unconfirmed high-impact or winner-flipping assumption strictly blocks at `stage="intent_gate"` before any weather download or `PVsystCLI` run, ensuring unconfirmed assumptions never enter formal simulations silently.
- **Zero New MCP Tools & Guardrails Intact**: Completes the full `v0.51.0`–`v0.55.0` 5-phase modeling upgrade while keeping **24 default / 34 all MCP tools**, default wire schema well under 55 KB, and every `.py` module <= 900 LOC (`design_selector.py` stayed at 898 LOC with 0 added lines).

## v0.54.0 — Coupling-Aware Multi-Variant Auto-Sharding & Time-Aligned Aggregation
- **Coupling-Aware Multi-Variant Partitioner (`src/pvsyst_auto/modeling/partition.py`)**: Added optional `variant_policy` (`"single"` | `"independent"`) and `zones` on `pvsyst_simulate_design`. Automatically splits independent multi-zone plants (including mixed fixed-tilt + single-axis tracker zones) and `>8`-orientation ground layouts into PVsyst-compliant independent sub-variants sharing one prepared weather asset.
- **Strict Coupling Refusal**: Refuses to split designs with shared DC/inverter buses (`power_sharing_inverter_id >= 0`, `shared_inverter`, `inverter_group_id`), overlapping zone polygons or declared cross-zone shading, shared plant MV/HV transformers, standalone dispatch, or shared AC BESS / grid export limits (`backend_unsupported`).
- **Time-Aligned Hourly Aggregation & Plant PR Recomputation (`src/pvsyst_auto/modeling/aggregate.py`)**: Lockstep-aligns shard hourly CSVs by timestamp via `iter_aligned_result_rows`, sums extensive energy flows (`EArray`, `E_Grid`, `IL_Pmax`), computes capacity- and area-weighted `GlobInc`/`GlobEff`, recomputes exact plant-level hourly/annual PR, and validates the merged CSV through `annual_summary`.
- **8th Live `PVsystCLI.exe 8.1.7` E2E Guardrail**: Added `test_mcp_v054_sharded_split_equivalence_and_mixed_zones_e2e` proving split-vs-single annual yield/PR equivalence and mixed fixed-tilt + tracker sharded aggregation on real PVsystCLI.

## v0.53.0 — Stateless Semantic Model Patching & Calibrated Top-K Ranking
- **Stateless Semantic Model Patch (`src/pvsyst_auto/modeling/patch.py`)**: Added optional `edit` (`expected_design_digest` + typed `ops`) to `pvsyst_simulate_design` and `pvsyst_run_house_task`, supporting deterministic re-solving of `set_module`, `set_inverter`, `set_target_dc_kw`, `set_tilt`, `set_azimuth`, `set_row_pitch`, `set_gcr`, `set_slot_policy`, `set_wiring_mode`, `set_obstacle_height`, `remove_obstacle`, and `add_obstacle` with compact `engineering_diff` summaries.
- **Strict Digest, Target & Conflict Guardrails**: Refuses stale `expected_design_digest`, missing/ambiguous obstacle names, unsupported settings (e.g., tilting a tracker or editing `.pvc` row pitch), and conflicting ops with structured `ModelingDiagnostic` before any file write or simulation. Also emits deterministic `design_digest` on `pvsyst_run_house_task`.
- **Calibrated Proxy Ranking & `verify_top_k` (`src/pvsyst_auto/modeling/rank.py`)**: Wired analytical Year-1 proxy pre-screening, explicit `metric_source` provenance (`"estimated_proxy"` vs `"verified_pvsyst"`), +/-8% uncertainty `selection_band` (`verify_both`), optional `verify_top_k` CLI filtering, and post-simulation `calibration_summary` (`proxy_vs_verified_pct`, `rank_inversion`, `reversed_pairs`) into `pvsyst_compare_design_options` while keeping zero new MCP tools.

## v0.52.0 — Unified 3D Scene Model & Shade-Aware Native ModuleLayout Wiring
- **Unified Internal 3D Scene Model (`src/pvsyst_auto/modeling/scene.py`)**: Added frozen `SceneSurface`, `SceneTable`, `SceneObstacle`, and `UnifiedScene` contracts with deterministic stable IDs (`surface/...`, `table/...`, `obstacle/...`), preserving raw triangle mesh vertex/face order and separating fixed tilt from single-axis tracker motion bounds across both rooftop (`run_house_task`) and ground (`simulate_design`) flows.
- **Explicit Backend Projection Reports (`src/pvsyst_auto/modeling/projectors.py`)**: Every resolved rooftop and ground design now emits `scene_summary` and `projection_reports` declaring exact, approximate, or unsupported fidelity across `pvsyst_vc0`, `pvsyst_module_layout`, `webgl_preview`, and `dxf_bom`.
- **Shade-Aware Native `pvModuleLayout` Wiring (`src/pvsyst_auto/modeling/wiring.py`)**: Added `wiring_mode="shade_aware_native"` on `pvsyst_run_house_task`. Performs per-cell 3D solar ray-casting against all house and obstacle meshes, generates 4-connected contiguous string candidates (row/column serpentine, rectangular blocks, and shadow-clustered contiguous growth), scores candidates by irradiance-weighted electrical mismatch, and compiles exact per-cell bindings into PVsyst 8.1 `$20100900` `pvModuleLayout`.
- **Strict Fidelity Refusal + Standalone Advisory Wiring**: Requesting `wiring_mode="shade_aware_native"` with `shading_mode="linear"`, conflicting explicit `string_layout`, or unsupported table geometry strictly blocks with `backend_unsupported` plus standalone `advisory_wiring` recommendations instead of silently degrading.
- **7th Live `PVsystCLI.exe 8.1.7` Effect Gate**: Added `test_mcp_house_shade_aware_wiring_reduces_shdelec_e2e` proving on identical 3D rooftop geometry + tall west obstacle that `wiring_mode="shade_aware_native"` writes left/right `2×6` strings into `pvModuleLayout` and measurably cuts annual `|ShdElec|` while raising annual `grid_energy_kwh`.

## v0.51.0 — Unified Single-Call Ground Modeling & 3-Way Reconciliation
- **Unified Ground Modeling Engine (`src/pvsyst_auto/modeling/`)**: Added internal `DesignIntent`, `SolvedDesign`, and `BackendPlan` contracts (`contracts.py`, `diagnostics.py`, `electrical.py`, `resolve.py`) so `pvsyst_suggest_sizing`, `pvsyst_simulate_design`, 3D WebGL preview, BOM, and `.VC0` synthesis share one resolved electrical/3D model.
- **Single-Call `.pvc` & Regular Fixed-Array Design (`pvsyst_simulate_design`)**: Pass `ground_layout.pvc_name` with `sizing_mode="auto_from_components"` (and optional `target_dc_kw=None` for full-fill) directly to `pvsyst_simulate_design` without manually copying `recommended_subarrays` between tools; regular fixed 3D arrays automatically solve unlocked `shed_count`/`module_rows`/`module_columns` to match electrical string counts while preserving caller-locked dimensions.
- **Per-Orientation Slot Reconciliation & Physical Inverter Ledger**: Every resolved design reports `available_slots`, `installed_modules`, `wired_modules`, `unwired_slots`, `unwired_reason`, `collector_area_m2`, and `electrical_area_m2` per orientation, plus `physical_inverters` (counting shared inverter AC capacity exactly once) and `auto_sizing.slot_policy` (`auto` / `locked` / `allow_empty_slots`).
- **SHA-256 `design_digest` Drift Guard**: Both `pvsyst_suggest_sizing` and `pvsyst_simulate_design(dry_run=true)` emit a deterministic `design_digest` covering geometry, component file bytes, and sizing limits; pass `expected_design_digest` on `dry_run=false` to block execution if any asset changed.
- **Structured 3-Tier Pre-Sim Diagnostics**: Classifies pre-simulation findings into `physical_infeasible`, `backend_unsupported`, and `cli_unverified_warning` with plain PV engineering explanations.

## v0.50.0 — Engineering Ergonomics, MCP Progress & Interactive 3D Inspector
- **`.pvc` 3D Scene Sizing (`pvsyst_suggest_sizing`)**: Added `pvc_name`, `pvc_orientation_tolerance_deg`, and `pvc_subset` support (`src/pvsyst_auto/engineering/pvc_sizing.py`) to inspect multi-orientation `.pvc` clusters (`max_modules`, collector area) and emit self-validated drop-in `spec.subarrays` (with automatic short-string sizing & `power_sharing_inverter_id` packing).
- **Auto BESS `S × P` Sizing (`pvsyst_create_grid_storage_system`)**: Extended `BatteryPackDesign` (`src/pvsyst_auto/energy/_bess_auto_sp.py`) with `target_usable_kwh` / `target_nominal_kwh` and optional `target_pack_voltage_v` (defaulting to ~400 V for `<= 50 kWh` and ~750 V for C&I `> 50 kWh`), automatically solving power-compliant `NBattSerie × NBattParall` with exact `battery_auto_sizing` deviation reporting.
- **MCP Native Progress & Auto Resumable Checkpoints**: Wired `Context.report_progress` (`notifications/progress`, zero schema overhead) across 5 long-running MCP tools (`pvsyst_simulate_design`, `pvsyst_run_batch_sweep`, `pvsyst_optimize_bess_sizing`, `pvsyst_run_feasibility_study`, `pvsyst_compare_design_options`) and added isolated SHA-256 content-hashed checkpoints under `PVSYST_STATE_DIR/checkpoints` with `force_rerun=true` override (`src/pvsyst_auto/workflows/_progress_checkpoint.py`).
- **PVsystCLI 8.1.7 Error Fingerprint Diagnostics**: Added deterministic error classifier (`src/pvsyst_auto/native/error_diagnosis.py`) covering 9 PVsystCLI failure classes, surfaced both via `PVsystError.diagnosis` / `ToolError` suffix and top-priority `cli_error_diagnosis` in `simulate_design` / `run_house_task`.
- **Interactive MCP App 3D Preview (`ui://pvsyst/preview/...`)**: Added solstice/equinox quick buttons, Play/Pause solar shadow animation, orientation/MPPT highlight filter, and click-to-inspect 3D table picking with floating property card across both WebGL2 GPU and Canvas 2D engines (`src/pvsyst_auto/workflows/_preview_interact.py`).
- **6th Live `PVsystCLI.exe 8.1.7` E2E Guardrail**: Added `test_mcp_v050_multi_orient_pvc_explicit_subarrays_and_auto_btr_e2e` verifying the full multi-orientation `.pvc` + concave terrain + zero-template LFP `.BTR` + explicit `subarrays` + auto-sized storage pipeline on real PVsystCLI.

## v0.49.0 — Universal Response Key Ordering & Default Payload Compaction
- Added `src/pvsyst_auto/_response_compact.py` and wired universal high-signal key ordering (`status`, `phase`, `stage`, `issues`, `warnings`, `metrics`, `battery_bank`, `orientations`, `artifacts` first; bulky details last) across all 34 MCP tools via `categorized_tool()`.
- Added default `verbose=False` compaction (with `verbose=True` opt-in expansion) across `build_sourced_component` (folds `inherited_fields`/`inherited_curves` to summaries, strips `excerpt` from returned `provenance` while persisting full excerpts & SHA-256 to `.sources.json`, caps `dry_run` `diff` to 1,200 chars, omits `diff` after creation), `simulate_design` (folds 49-point `horizon` arrays into `point_count`/`min_elev_deg`/`max_elev_deg` summaries and prunes redundant executed `preview` mirrors), `optimize_bess_sizing` & `run_feasibility_study` (keeps Top-10 + baseline + Pareto `candidates` and folds 8,760-step `spot_dispatch_telemetry` into summary statistics after internal report rendering), and `run_house_task` (trims verbose `runs[].native` stdout and completed `scene_preflight` geometry mirrors).
- Added CI `ResponseCompactionBudgetTests` (`<= 8 KB` compact wire budget & key-order guardrails) in `tests/unit/core/test_mcp_schema_budget.py`.

## v0.48.0 — Docs, Test Suite & Package Hygiene + Live E2E Verification
- Extracted full `v0.16.0`–`v0.48.0` release history into `CHANGELOG.md` and slimmed `README.md` / `README.zh-CN.md` to ~10 KB.
- Removed obsolete `docs/architecture-roadmap.md` and slimmed `scripts/benchmark.py` (`1,298 → ~240 LOC`) to a clean Rust-required benchmark runner.
- Consolidated all 25 root-level `tests/unit/test_v0*.py` suites into domain packages (`core/`, `energy/`, `weather/`, `workflows/`).
- Updated and verified live Windows `PVsystCLI.exe 8.1.7` E2E regression suite against the consolidated 34-tool MCP surface.

## v0.47.0 — Catalog Consolidation & Real-Project Production Fixes
- Consolidated `src/pvsyst_auto/catalog/` (~4,470 LOC) into `components/datasheet_extract.py` and workspace `ComponentStore` selection (`engineering/_workspace_catalog.py`), removing the redundant `pvsyst-catalog` CLI and `CatalogStore` mirror layer (`-5,029` net LOC).
- Enabled explicit `spec.subarrays` on multi-orientation `.pvc` 3D scenes with per-orientation 3D collector-area validation and per-orientation string-length electrical shading partitions.
- Fixed verified `Generic_LI_Module_180Ah.BTR` specs (`25.6 V / 8S / 4.608 kWh`) and added explicit `module_voltage_v`, `pack_voltage_v`, `nominal_energy_kwh`, and `usable_energy_kwh` outputs in BTR listings and `pvsyst_create_grid_storage_system`.
- Enforced `Category=BatteryModule` single-block voltage `<= 160 V` guardrail in `.BTR` synthesis & validation.
- Made `.pvc` multi-orientation clustering 100% invariant to XML table order with detailed per-cluster diagnostics in errors, preserved native `.pvc` terrain `<triangles>` to prevent convex-hull boundary spikes, deduplicated `preview.horizon`, prioritized high-signal keys in `pvsyst_simulate_design`, and added PVsyst GUI restart notes on new `ComposPV/` writes.

## v0.46.0 — MCP Tool Surface Consolidation (`76 → 34` Tools)
- Consolidated the MCP surface from 76 to **34 tools** (**24 default** across 8 groups / **12 `core`** / 4 `admin` / 6 `expert`; ~42 KB default wire schema, `-89.3%` vs `v0.43`) while keeping 100% of underlying Python/Rust engines intact (`-3,439` net LOC).
- Retired 42 low-level/single-step wrapper tools, deleted `weather/review.py`, and pruned orphaned wrapper paths while routing 3D WebGL preview (`preview_html_name`) & BOM overlays directly onto `pvsyst_simulate_design`.

## v0.45.0 — Rust-Required Core
- Promoted the compiled PyO3/abi3/rayon Rust engine (`pvsyst_auto._core_rs`, 27 native modules) to required, deleting ~10,531 LOC of duplicated pure-Python fallback loops (`-10,531` net LOC) while publishing precompiled wheels on PyPI for Windows x64, Linux `manylinux` x64, and macOS `arm64`.
- Added cross-`sys.path` wheel loader and exact `EXPECTED_RUST_CORE_VERSION` mismatch guard in `_accel.py`.

## v0.44.0 — MCP Schema Compaction & Progressive `$defs` Disclosure
- Cut default MCP `tools/list` JSON Schema wire size by **-89.5%** via lossless compaction and on-demand `pvsyst://schemas/index` & `pvsyst://schemas/{schema_name}` resources while preserving 100% strict runtime Pydantic validation.

## v0.43.0 — Real `PVsystCLI.exe 8.1.7` Calibration Benchmark & Full-Stack E2E
- Benchmarked Rust pre-design & audit engines against live Windows `PVsystCLI.exe 8.1.7` 8,760h simulations across 4 archetypes ([docs/calibration-benchmark.md](docs/calibration-benchmark.md)) and added the 5th real stdio MCP full-stack E2E test.

## v0.41.0–v0.42.0 — Flagship MCP Wiring & Upgraded MCP App Preview
- Wired pre-construction, MV load-flow, hydrology, GA clash, ASCE 7-22 wind/geotech, IEC 60076-7 thermal, and IEC 61724-1 SCADA Rust engines into existing flagship MCP tools with red-gate enforcement.
- Upgraded the zero-server HTML5 / MCP App (`ui://pvsyst/preview/...`) with 3D/2D site audit overlays, interactive Pareto Frontier scatter tab, and SCADA/TX thermal analytics.

## v0.30.0–v0.40.0 — Full-Stack Native Rust Engineering Engines
- **v0.40.0**: ASCE 7-22 wind-pressure zoning, Broms pile foundation audit (`civil_geotech.rs`), and end-to-end AC1015 DXF / Excel OpenXML delivery hooks.
- **v0.39.0**: Single-diode `(G, T)` matrix with PVsyst `Rp(G)`, IEC 60076-7:2018 transformer thermal ageing, and IEC 61724-1:2021 multi-inverter SCADA diagnostics (`electrical_ops.rs`).
- **v0.38.0**: Rust 3D scene geometry, ear-clipping triangulation, Sutherland-Hodgman overlap/self-intersection, and shared `.PVC` top-quad pose extraction (`scene_geom.rs`).
- **v0.37.0**: Multi-objective pre-design PV+BESS Pareto optimization across Fixed/Tracker/Dome (`pareto_opt.rs`).
- **v0.36.0**: 8,760h radial MV Backward-Forward Sweep load-flow + IEC 60909-0 short-circuit & DEM Priority-Flood/D8/SCS-CN hydrology (`grid_hydro.rs`).
- **v0.35.0**: 2D polygon offset, Boolean clipping, and 6-rule GA clash & setback audit (`geom_clash.rs`).
- **v0.34.0**: Multi-year bankable TMY synthesis (Finkelstein–Schafer + Gumbel wind) and 8,760h tracker wind-stow hysteresis + Marion snow-shedding (`tmy_stow.rs`).
- **v0.33.0**: PVsyst-grade 2D Shading Factor Table (`altitude × azimuth`) + 8,760h bilinear interpolation shading evaluation.
- **v0.32.0**: 8,760h IEC 60287 dynamic thermal cable power-flow & 25-year TCO cross-section optimization + DEM slope-constrained access roads & fence planning.
- **v0.31.0**: Zero-copy 105k-row weather CSV QA (Shewchuk `fsum`), multi-sheet OpenXML Excel streaming injection, and DXF loop stitching + WebGL2 GPU instance pre-packing.
- **v0.30.0**: 3D segmented ground-shadow bifacial view-factor irradiance and 3-bypass-diode string electrical mismatch & MPPT/MLPE comparison.

## v0.20.0–v0.29.0 — 3D WebGL2, AutoCAD DXF/SLD, Spot DP & SAH-BVH
- **v0.29.0**: 3D multi-transformer MV subfield zoning + exclusion-avoiding A* routing and 3D per-row terrain grading & pile BOM (`mv_grading.rs`).
- **v0.28.0**: Offline DEM 360° far-horizon ray-marching, 15-min Erbs decomposition, full-library combinatorial sizing, and OpenXML Excel streaming (`weather_opt.rs`, `sizing_excel.rs`).
- **v0.27.0**: Complex irregular roof/dome/ground packing with `rayon` multi-azimuth/offset optimization (`roof_pack.rs`).
- **v0.26.0**: Real-scene `.VC0`/`.SHD` 3D obstacles/DEM SAH-BVH shading & Shade-Aware MPPT clustering (`shade_aware_mppt=True`).
- **v0.25.0**: 3D SAH-BVH shading pre-screening surrogate (`bvh_shadow.rs`) and multi-constraint coupled BESS optimizer (`multi_bess.rs`).
- **v0.24.0**: Rust streaming `PVObject`/`.VC0`/`.pvc`/`.DXF` parser, parallel `ComposPV/` library scan (`parser.rs`), and IEC 61853 Levenberg–Marquardt single-diode fitter (`physics_lm.rs`).
- **v0.23.0**: `rayon`-parallel 100 MW 3D layout, articulated DEM tracker draping, and inline WebGL2 GPU instanced 3D HTML preview (`layout3d.rs`).
- **v0.22.0**: Hybrid PDF/text datasheet extractor (`[pdf]` optional extra + vision handoff), continuous articulated terrain-following trackers, SHA-256 sweep cache + RBF surrogate, and MCP App `ui://pvsyst/preview/...` resources.
- **v0.21.0**: AutoCAD R2000 (`AC1015`) `.DXF` general arrangement export, 3D Manhattan cable routing & IEC Electrical BOM, closed-loop cabling backfill, and SVG/DXF Single-Line Diagrams.
- **v0.20.0**: Deterministic DP 8,760h spot-price BESS dispatch (`spot_dp` / `spot_rolling`) and multi-layer `revenue_stacking` (PPA / CfD / Floor-Collar / capacity / ancillary).

## v0.16.0–v0.19.0 — Columnar Cache, Hybrid Rust Foundation & Bankable Finance
- **v0.19.0**: Zero-dependency KML/KMZ/GeoJSON import (`gis_name`), zero-key Open-Meteo Auto-DEM (`auto_dem`), and standalone offline 3D terrain/8,760h HTML previews.
- **v0.18.0**: Analytical DC-coupled hybrid BESS clipping recovery, reverse-engineered `.PAN`/`.OND`/`.BTR` `advanced_physics` calibration, 25-year BESS augmentation/LCOS, and bankable Excel companion sheets.
- **v0.17.0**: Rust Year-1 TOU/demand settlement, `rayon` Monte-Carlo & Tornado risk analysis, and `PVSYST_STATE_DIR` workspace isolation.
- **v0.16.0**: Immutable columnar SFI CSV cache, lazy MCP backend loading, and initial PyO3/abi3 Rust accelerator foundation.
