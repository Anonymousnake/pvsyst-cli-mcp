# Tool and capability reference

For setup instructions and package layout, see [README.md](../README.md) or [README.zh-CN.md](../README.zh-CN.md).

By default the MCP server exposes **24 core workflow tools across 8 default groups** (~50 KB compact wire JSON Schema with on-demand `pvsyst://schemas/index` & `pvsyst://schemas/{schema_name}` resources while keeping full runtime Pydantic validation). `PVSYST_TOOL_GROUPS` is an explicit group list or preset: use `core` for the 12-tool ultra-lean profile (~23 KB), setting `admin` or `expert` alone replaces the defaults and exposes only that group, set `PVSYST_TOOL_GROUPS=all` to expose all **34 tools** across 10 groups, or use a complete list such as `setup,projects,components,weather,storage,simulation,results,engineering,expert` to keep the defaults and add `expert`. Every tool description starts with its `[Category]` prefix so clients that flatten the catalog can still tell which workflow a tool belongs to. Restart the server after pulling code or schema updates.

## PVsystCLI version differences

`PVsystCLI.exe` runs simulations on existing projects and variants, converts weather files, and manages licenses. Because editing project parameters, component databases, DC/AC cabling, MV/HV transformers, 3D shading scenes/terrain DEMs, or Stand-Alone systems is not part of the official CLI, this package parses and writes PVsyst's text files directly and **100% headlessly** (PVsyst 8.1.6 rev49278 / 8.1.7 rev49382). Legacy Win32 GUI scene import has been completely removed.

Before running a CLI command, the adapter inspects `PVsystCLI.exe help` on the host machine so unsupported flags fail immediately without burning a simulation run:

| CLI capability | 8.0.6 | 8.1.6 / 8.1.7 |
|---|---|---|
| Simulate existing project/variant, export CSV/PDF, date range, language, report pages | Yes | Yes |
| Convert weather CSV to `.MET`, license commands, export diagnostic logs | Yes | Yes |
| Batch parameter CSV / `.RVT`, shading table recomputation (`-rst`) | No | Yes |
| Create `.SIT` site file, override project site, generate synthetic weather | No | Yes |
| Sub-hourly / hourly step selection | No | Yes |

Two CLI flags are intentionally omitted from the MCP surface: `-cof` (options file indirection, since all options are passed explicitly) and `-odc` (overwrite default CSV, since every run requires an explicit new output filename).

## Tools by workflow group

### Setup & License (`setup`, default: 2)

| Tool | What it does |
|---|---|
| `pvsyst_capabilities` | Inspect installed `PVsystCLI.exe` version and supported CLI commands/flags (optionally for one `command`) |
| `pvsyst_license_info` | Query CLI license status and remaining simulation quota (redacts key and Host ID) |

### Admin & Diagnostics (`admin`, opt-in: 4)

| Tool | What it does |
|---|---|
| `pvsyst_license_activate`, `pvsyst_license_deactivate`, `pvsyst_license_sync` | Activate, deactivate, or sync the CLI license (`confirm=true` required) |
| `pvsyst_export_logs` | Export PVsyst diagnostic logs to a new ZIP archive under `Results` |

### Engineering (`engineering`, default: 7)

| Tool | What it does |
|---|---|
| `pvsyst_suggest_sizing` | Read-only sizing assistant deriving recommended string/MPPT/inverter counts and a drop-in capacity envelope from readable `.PAN`/`.OND` files with explicit assumptions |
| `pvsyst_project_handoff` | Read saved equipment, counts, orientation/circuit relationships, weather, load, and storage settings alongside caller declarations and missing inputs |
| `pvsyst_run_engineering_task` | Apply an isolated revision (fixed angles/losses, `UnlimTracking` parameters, centralized AC storage with hourly load, or brownfield repowering with `.PAN`/`.OND` swap, string/MPPT sizing, DC/AC cabling, MV/HV transformers, bifacial, ageing, 3D Smart Guard, and baseline A/B comparison) in a new project and run a full-year simulation |
| `pvsyst_evaluate_economics` | Rust-accelerated PV and PV+BESS financial evaluator computing fixed, TOU, and two-part demand-charge tariff settlement, battery replacement cashflows, composable project finance (`debt`, `tax`, `depreciation`, `inflation`, `salvage`, `working_capital`, DSCR/LLCR, levered equity IRR), Monte-Carlo & Tornado risk analysis, 25-year degraded cashflows, LCOE, NPV, IRR, payback, and multi-scenario rankings over SFI or batch CSVs. Use `meter_settlement` and `tariff` alone for [three aligned import scenarios and invoice reconciliation](decision-evidence.md#逐月复算工商业电费). Supply `meter_settlement.dispatch` to derive all three from site load and aligned AC PV data. Supports block and rolling demand, contract floors, excess rates and line-item invoice checks |
| `pvsyst_generate_report` | Generate a single- or multi-scenario interactive Plotly HTML engineering report (plus optional live-formula `.xlsx` financial workbook via `excel_output_name` and interactive 3D WebGL preview) under `Results` |
| `pvsyst_export_engineering_delivery` | Export a completed `pvsyst_run_engineering_task` revision by `manifest_name` to a new ZIP under `Results`. Choose exact replay (default, optional comparison, Excel, 3D preview, DXF, SLD or audits) or `native_handover=true` (one bound grid revision, no attachments). |
| `pvsyst_run_feasibility_study` | One-shot end-to-end PV/PV+BESS feasibility study orchestrator chaining optional zero-template component synthesis, simulation (or `existing_csv` reuse), diagnostics, TOU 48-slot planning, two-stage BESS sizing, economics/sensitivity, and interactive Plotly HTML report generation (`dry_run=true` default; requires `confirm=true`) |

**Choose the handover route:** For a greenfield ground or C&I roof run, set a fresh bare `spec.delivery_zip` on the original `pvsyst_simulate_design` or `pvsyst_run_house_task` request. Check `delivery.status`, `delivery.package_complete` and `delivery.artifact`; `manifest.json` indexes the native PRJ/VCi, SIT/MET and CSV files. Open these in PVsyst; this ZIP has no `replay.json`.

For a completed revision, preview `pvsyst_export_engineering_delivery` with `dry_run=true`, then repeat with `dry_run=false` and the same options. Choose one route:

- **Exact revision replay** (default): `revision_replay_delivery` contains `replay.json` for [replay verification](decision-evidence.md#独立检查和复算交付包). Supply external dependencies as recorded. An absolute weather source that would require changing the original bytes blocks this route.
- **Open in PVsyst**: set `native_handover=true` in both calls. This requires a single verified fixed grid revision, bound local inputs and full-year outputs. No comparison, audits, additional attachments or house revisions. Expect `ready` then `created`; stop on `blocked`. Check `manifest.json` and `SHA256SUMS` before opening the named variant. Only the archived copies can reduce a verified absolute weather source to its filename. `native_revision_handover` has no `replay.json` and cannot be passed to the replay CLI.

For a single fixed ground or conventional roof design and for native revision handover, check `handover_scope` and `engineering/handover_scope.json` separately from `package_complete`. Native file coverage does not establish owner acceptance, surveyed geometry or terminal assignments. Where supported by the bound annual CSV, `engineering/monthly_ac.csv` gives inverter output, signed net injection and their difference in kWh. It does not change the native PDF or identify the difference as cable loss. An economics result or a `pvsyst_generate_report` HTML/Excel file alone is not a native handover.

Detailed guides: [engineering delivery & AC storage](workflows-guide.md#5-ac-耦合光储工程pvsyst_run_engineering_task--engineering-storage).

### Projects & Variants (`projects`, default: 2)

| Tool | What it does |
|---|---|
| `pvsyst_list_projects` | List workspace projects and their available variants |
| `pvsyst_get_variant_parameters` | Read stored variant state, electrical layout, losses, orientation, storage, and SHA-256 hash |

**Revise an existing variant with the default 24 tools.** `pvsyst_update_variant_parameters` belongs to the opt-in **Expert & Low-Level** group, not the default list. First call `pvsyst_get_variant_parameters` with `{"project":"Plant.PRJ","variant":"VC0"}`. Record the source hash, installed DC power and loss values. For an isolated thermal-loss revision, call `pvsyst_run_engineering_task` with a nested `spec`, for example:

```json
{
  "spec": {
    "source_project": "Plant.PRJ", "source_variant": "VC0",
    "new_project": "PlantThermal.PRJ", "new_variant": "VC1",
    "year": 2023, "nominal_dc_power_kw": 100,
    "power_source": "Source variant: 200 modules at 500 Wp each",
    "objective": "Check open-rack thermal losses against the surveyed mounting",
    "changes": {"losses": {"UFactor": 29}}
  },
  "dry_run": true
}
```

Substitute the actual names, simulation year and documented power basis. Review the preview and any blockers. Only after authorization, rerun the same request with `dry_run: false`. Read back `PlantThermal.PRJ` / `VC1` to check `UFactor` and reread `Plant.PRJ` / `VC0` to verify that the source hash is unchanged. A preview is not proof of a saved change. Do not pass `soiling_pct` as a revision loss key.

Detailed matrix: [feature entry map](native-entry-map.md).

### Components (`components`, default: 2)

| Tool | What it does |
|---|---|
| `pvsyst_list_components` | List workspace or builtin `.PAN`, `.OND`, `.BTR`, `.GEN`, and `.REV` components with electrical filters (power range, bifaciality, system voltage, MPPT count, manufacturer) |
| `pvsyst_build_sourced_component` | Build a new `.PAN`, `.OND` (single- or 3-voltage), or Li-ion `.BTR` (`LFP`/`NMC`) from cited datasheet values or raw `datasheet_text`/`datasheet_name` (omit `template_name` for zero-template synthesis) |

Detailed guide: [sourced components](workflows-guide.md#2-基于规格书引用创建自定义-pan--ond--btr-组件).

### Sites & Weather (`weather`, default: 2)

| Tool | What it does |
|---|---|
| `pvsyst_resolve_location` | Query Open-Meteo geocoding for a place name and return all candidates with `location_id`, coordinates, ISO country code, and IANA timezone |
| `pvsyst_acquire_weather` | Download full-year hourly or TMY weather from `open_meteo_era5`, `pvgis_tmy` (PVGIS v5.3 TMY), or `nasa_power`, with half-hour offset rebinning or a UTC clock for quarter-hour offsets, with optional one-step `prepare=true` chaining into `.SIT`/`.MET` |

Detailed guide: [weather preparation](workflows-guide.md#3-站点与标准逐时亚小时气象制备pvsyst_prepare_weather).

### Loads & Storage (`storage`, default: 2)

| Tool | What it does |
|---|---|
| `pvsyst_create_grid_storage_system` | Add workspace or built-in battery hardware and centralized AC-coupled `SelfConsumption`, `WeakGrid` (with explicit or deterministic `mode="generated"` outage schedules), `PeakShaving`, or `PowerShift` storage (plus optional hourly load and grid-availability bindings) to a PV-only grid variant |
| `pvsyst_optimize_bess_sizing` | Two-stage hybrid PV+BESS capacity optimizer: Stage 1 Rust-accelerated grid sweep (`bess_kwh × pcs_kw × strategy`, including C&I `tou_peak_shaving`, `spot_dp`, `multi_constraint`, `spot_demand_coupled`, and DC-coupled clipping recovery) with Pareto frontier & 2D heatmap; optional Stage 2 (`verify_top_k` 1..5, `dry_run=false`, `confirm=true`) compares native energy and calculated financials for eligible scenarios. `best` is the screening result. Check `recommendation.scope` and `recommendation.selected` before acting |

Detailed guide: [AC storage engineering](workflows-guide.md#5-ac-耦合光储工程pvsyst_run_engineering_task--engineering-storage) and [feature entry map](native-entry-map.md).

### Simulation (`simulation`, default: 5)

| Tool | What it does |
|---|---|
| `pvsyst_build_sfi` | Generate a `.SFI` export variable selection file under `Models` (presets include `all_common`, `shading`, `soiling`, `grid_limit`, `grid_storage`, `bifacial`, `transformers`, `stand_alone`, etc.; supports `time_step="hour" | "subhour" | "day" | "month"`) |
| `pvsyst_run_simulation` | Run a single or batch simulation via `PVsystCLI.exe` with optional dates such as `2025.01.01` and `2025.12.31`, `.SFI`, `.RVT`, `time_step="hour" | "subhour"`, report page selection (`-rp`), shading recomputation (`-rst`), and automatic transient-abort retry |
| `pvsyst_run_batch_sweep` | Generate `UserBatch/<name>_BatchParams.CSV` + `_BatchVariables.RVT` from a Cartesian grid or explicit scenario rows (<=100 scenarios; supports tilt, pitch, albedo, soiling, grid limit, and MPPT sweeps), run one `PVsystCLI` batch call, and return extracted curves and ranked scenario results with baseline deltas |
| `pvsyst_run_house_task` | End-to-end 3D house/C&I rooftop + obstacles workflow: accepts explicit geometry or `auto_layout` (`roof_flush`/`roof_flat_tilted`/`roof_flat_dome`, parapets, obstacle avoidance, integer stringing), generates `.pvc2`, builds headless native `.VCx` (`linear` or `module_layout`), and runs a full-year CLI simulation with checkpoint resume |
| `pvsyst_simulate_design` | Unified single-design workflow (`fixed_unshaded_grid`, `ground_sheds`, `ground_tracker`, `ground_dome`, or `stand_alone` off-grid PV+BESS+Genset) combining component lookup, zero-template synthesis, sizing, optional `sub_orientations`, `ground_layout` (3D `site_polygon`/`obstacles`/`base_slope_deg`/3D DEM `terrain`), `bifacial`, MV/HV `transformers`, weather acquisition/preparation, annual simulation, optional 3D WebGL preview (`preview_html_name`), AutoCAD DXF/SLD export, and 3D cabling-loss closed-loop re-simulation |

Detailed guides: [single-design inputs](workflows-guide.md#1-单方案设计输入与全年流程) and [native house task](workflows-guide.md#4-住宅-3d-场景端到端任务pvsyst_run_house_task).

### Results (`results`, default: 2)

| Tool | What it does |
|---|---|
| `pvsyst_read_results` | Read native CSV metadata, units and statistics, compare two runs with `compare_to`, or use [`meter_comparison`](workflows-guide.md#计量对比) to align `grid_ac`, `inverter_ac` or `array_dc` with a meter CSV |
| `pvsyst_diagnose_results` | Run deterministic physics loss-chain and time-series anomaly diagnostics on an SFI result CSV with optional `.VC0` root-cause attribution, IEC 61724-1 SCADA audit, and IEC 60076-7 transformer thermal check |

### Expert & Low-Level (`expert`, opt-in: 6)

Enable with `PVSYST_TOOL_GROUPS=expert` or `PVSYST_TOOL_GROUPS=all`:

| Tool | What it does |
|---|---|
| `pvsyst_update_variant_parameters` | Precisely edit existing `.VCx` scalars, losses, spectral correction, random unavailability, P50/P90, and native `TEcoEvaluation` PDF financials with SHA-256 optimistic locking |
| `pvsyst_update_component` | Precisely edit `.PAN`/`.OND`/`.BTR` fields, curves, remarks, and optional single-diode refit (`refit_single_diode=true`) |
| `pvsyst_prepare_weather` | Convert a validated 5/10/15/30/60-min CSV in `Meteo/` into new `.SIT`/`.MET` files. Check the country label, data declarations and any known load blockers before reuse |
| `pvsyst_prepare_load_profile` | Validate a complete 8760/8784h load CSV in `UserData/` and emit normalized `UserHourlyParams/` CSV + `load_manifest_name` |
| `pvsyst_optimize_variant` | Bounded Diagnose -> Clone -> Patch -> Re-simulate remediation loop (`dry_run=true` default; `confirm=true` iterates 1..5 rounds) |
| `pvsyst_compare_design_options` | Greenfield & rooftop multi-architecture auto-layout comparison (`ground_sheds`/`ground_tracker`/`ground_dome` or `roof_*`) under shared weather, grid AC limit, and budget |

## Workspace directories and conventions

For safety, file arguments only accept bare filenames (no path traversal or arbitrary filesystem paths). Every file type maps to its standard PVsyst workspace folder:

| File types | Workspace subfolder |
|---|---|
| `.PRJ`, `.VC0`..`.VCn` | `Projects` |
| `.SFI`, input `.RVT` | `Models` |
| `.PAN`, `.OND`, `.BTR`, `.GEN`, `.REV` | `ComposPV` subdirectories |
| Weather `.CSV`, `.MEF`, `.MET`, monthly weather `.CSV` | `Meteo` |
| `.SIT` | `Sites` |
| `Advanced.dat`, load CSVs, authored `.pvc2` scenes | `UserData` |
| Batch parameter `.CSV`, batch `.RVT`, batch summaries | `UserBatch` |
| Per-scenario batch hourly `.CSV` | `UserHourly` |
| Simulation `.CSV`/`.PDF`, interactive `.HTML` reports, delivery `.ZIP`, run manifests | `Results` |

General conventions across all tools:
- **Optimistic locking & backups**: Mutating tools verify `expected_sha256` (or current file tokens), write a backup snapshot before touching existing files, and refuse to overwrite existing target filenames when creating new variants/projects.
- **Date format**: PVsyst CLI dates use dots (`MM.DD`, `YY.MM.DD`, or `YYYY.MM.DD`, e.g. `2024.01.01`), never hyphens.
- **Strict arguments**: Every tool validates its top-level argument names and types before running; unknown keys return an immediate MCP `ToolError` listing the accepted parameter names.

## Consolidation history (`v0.46.0`)

In `v0.46.0`, 42 redundant low-level/single-step `expert` primitives were retired in favor of the flagship end-to-end workflows (`pvsyst_simulate_design`, `pvsyst_run_house_task`, `pvsyst_run_engineering_task`, `pvsyst_run_feasibility_study`, `pvsyst_optimize_bess_sizing`, `pvsyst_acquire_weather(prepare=true)`, and `pvsyst_build_sourced_component`), consolidating the MCP surface from **76 → 34 total tools** (**24 default** / **12 `core`** / **4 `admin`** / **6 `expert`**).
