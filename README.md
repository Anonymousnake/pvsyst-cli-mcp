# PVsyst CLI MCP

> **V2 development branch (0.200.0), not a release.** See the [V2 contracts](docs/v2/v2-contracts.md) for the breaking rewrite. The guide below describes the published V1 product, not the unfinished V2 runtime.

[![PyPI version](https://img.shields.io/pypi/v/pvsyst-cli-mcp.svg)](https://pypi.org/project/pvsyst-cli-mcp/)
[![Python versions](https://img.shields.io/pypi/pyversions/pvsyst-cli-mcp.svg)](https://pypi.org/project/pvsyst-cli-mcp/)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

**English** | [简体中文](README.zh-CN.md) | [Changelog](CHANGELOG.md)

Local **100% headless** MCP server and Python engineering adapter for driving an installed copy of PVsyst 8 on Windows (zero Win32 GUI automation). It wraps `PVsystCLI.exe` for simulations, weather conversion, and license checks, backed by a **required native Rust (`PyO3`/`abi3`/`rayon`) calculation core** (27 engines covering CSV parsing, 8,760h spot/TOU BESS DP/LP, Monte-Carlo finance, 3D SAH-BVH shading, DEM TIN/grading/hydrology, MV load-flow, AutoCAD R2000 `.DXF`/SLD, IEC 60076-7/61724-1/60287, and ASCE 7-22).

You need your own PVsyst installation and license on the host machine.

[Explore permitted design changes and package a verified run](docs/iteration.md) with `spec.iteration` and `spec.delivery_zip`.

[Plan roof and ground arrays, physical strings and cable losses](docs/physical-design.md) with `physical_layout`, `placement` and `routed_network`.

[Qualify an exact PAN/OND pair](docs/device-check.md) with an isolated native experiment and bind it to a design using `spec.device_check`.

[Model losses and check native responses](docs/physical-effects.md) with `spec.loss_model`, `roof_evidence.string_routes` and `pvsyst_read_results.physical_effects`. Inspect the source of a resistance estimate, verify saved module assignments and compare a feature with a matched control.

[Plan a physical network](docs/physical-network.md) with `spec.network` to connect multi-plane strings to physical inverters, inspect idle ports and check which meters cover an export.

[Inspect project bundles](docs/design-sources.md) with `design_sources.inspect_only=true`. Review grouped workbooks, drawings, existing projects, conflicts and required inputs before running PVsyst.

[Model evidence and controlled comparisons](docs/model-evidence.md) covers roof and ground readback, station CSV input, project and meter scope, AC reconciliation and optional sensitivity trials. For older low-voltage revisions, reapply the cable section to a new variant if the native loss was zero.

Use `pvsyst_simulate_design` with `purpose="as_built"` to reconstruct fixed arrays with locked MPPT wiring, monthly albedo, and measured or declared subarray resistance. Pass the preflight `design_digest` back as `expected_design_digest`. [Wiring example](docs/workflows-guide.md#明确接线的固定阵列).

[Reconstruct a design from labelled sources](docs/design-sources.md) or use `pvsyst_suggest_sizing(wiring=...)` to check constrained series, parallel and inverter counts.

## Common workflows

| What you want to do | Main entry point | Guide |
|---|---|---|
| Run zero-template fixed, ground sheds/tracker/dome (3D `site_polygon` / DXF / `.pvc` with explicit `subarrays` / KML·KMZ·GeoJSON `gis_name` / `auto_dem` / MV-HV `transformers`) or Stand-Alone off-grid PV+BESS+Genset (`scope="stand_alone"`), with optional WebGL2 3D preview (`preview_html_name`), AutoCAD `.DXF` GA (`dxf_output_name`), SVG/DXF SLD (`sld_output_name`), and closed-loop cabling backfill | `pvsyst_suggest_sizing`, `pvsyst_simulate_design` | [Single-design guide](docs/workflows-guide.md#1-单方案设计输入与全年流程) |
| Synthesize `.PAN`/`.OND`/`.BTR` components from cited datasheet values or raw `datasheet_text`/`datasheet_name` (optional `[pdf]` `pypdf` + scanned-PDF vision handoff) with `advanced_physics` calibration and `.sources.json` provenance | `pvsyst_list_components`, `pvsyst_build_sourced_component`, `pvsyst_update_component` | [Sourced components](docs/workflows-guide.md#2-基于规格书引用创建自定义-pan--ond--btr-组件) |
| Fetch hourly/TMY weather (`Open-Meteo ERA5`, `PVGIS v5.3 TMY`, `NASA POWER`) and prepare `.SIT`/`.MET` in one call (`prepare=true`) | `pvsyst_resolve_location`, `pvsyst_acquire_weather`, `pvsyst_prepare_weather` | [Weather preparation](docs/workflows-guide.md#3-站点与标准逐时亚小时气象制备pvsyst_prepare_weather) |
| Compare native grid AC, inverter AC or array DC against an interval meter CSV with explicit time and quality rules | `pvsyst_read_results(meter_comparison=...)` | [Meter comparison](docs/workflows-guide.md#计量对比) |
| Build a 3D house/C&I rooftop scene (`auto_layout` with parapets/obstacles & auto-stringing) and run annual `linear` or `module_layout` shading | `pvsyst_run_house_task` | [House task](docs/workflows-guide.md#4-住宅-3d-场景端到端任务pvsyst_run_house_task) |
| Run parametric sweeps (`use_cache=true`, `surrogate_top_k`), diagnose loss chains + IEC 60076-7/61724-1 with red/yellow Verification Gates, and run bounded Diagnose → Patch → Re-simulate remediation | `pvsyst_run_batch_sweep`, `pvsyst_diagnose_results`, `pvsyst_optimize_variant` | [Tool reference](docs/tool-reference.md) |
| Plan TOU `PowerShift` schedules, configure native AC-coupled storage (with explicit `battery_bank` pack voltage/kWh), optimize hybrid PV+BESS (`spot_dp`, `spot_rolling`, `analytical_dc_coupled`, discrete `.bess.json`), and evaluate composable project finance + Monte-Carlo + revenue stacking | `pvsyst_create_grid_storage_system`, `pvsyst_plan_tou_storage_schedule`, `pvsyst_optimize_bess_sizing`, `pvsyst_evaluate_economics` | [Storage & economics](docs/workflows-guide.md#5-ac-耦合光储工程pvsyst_run_engineering_task--engineering-storage) |
| Run one-shot PV/PV+BESS feasibility studies, generate interactive Plotly HTML + live-formula `.xlsx` + offline WebGL2 MCP App preview, compare architectures (`expert`), or run brownfield revisions & ZIP delivery | `pvsyst_run_feasibility_study`, `pvsyst_generate_report`, `pvsyst_export_engineering_delivery`, `pvsyst_project_handoff`, `pvsyst_run_engineering_task` | [Engineering delivery](docs/workflows-guide.md#6-多方案对比简报预审与工程交付打包) |

By default the server registers **24 core tools across 8 default groups** (~42 KB compact wire JSON Schema, `-89.3%` vs `v0.43`, backed by on-demand `pvsyst://schemas/index` & `pvsyst://schemas/{schema_name}` resources with 100% strict runtime Pydantic validation). Set `PVSYST_TOOL_GROUPS=core` for the ultra-lean 12-tool preset (~23 KB), `PVSYST_TOOL_GROUPS=all` for all **34 tools** (~60 KB), or an explicit comma-separated group list (`setup,projects,components,weather,storage,simulation,results,engineering,expert`). See [Tool reference](docs/tool-reference.md).

## Installation

Requirements: Windows with Python 3.10+, installed `PVsystCLI.exe` (tested on 8.0.6, 8.1.6, 8.1.7). Optional extras: `pip install "pvsyst-cli-mcp[geo]"` (GeoTIFF DEM via `rasterio`), `pip install "pvsyst-cli-mcp[pdf]"` (PDF datasheet extraction via `pypdf`).

```powershell
# Recommended: precompiled cp310-abi3 wheels bundle Rust _core_rs (no Rust toolchain needed)
pip install pvsyst-cli-mcp

# Or zero-install via uvx
uvx --from pvsyst-cli-mcp pvsyst-mcp
```

Building from source (`pip install -e .`) uses `maturin` and requires a stable Rust toolchain (`rustup`).

## MCP client configuration

```json
{
  "mcpServers": {
    "pvsyst": {
      "command": "uvx",
      "args": ["--from", "pvsyst-cli-mcp", "pvsyst-mcp"],
      "env": {
        "PVSYST_CLI": "C:/Program Files/PVsyst8.1.7/PVsystCLI.exe",
        "PVSYST_WORKSPACE": "C:/path/to/PVsyst8.1_Data"
      }
    }
  }
}
```

- **Tool group filtering**: default exposes **24 core tools**; set `"PVSYST_TOOL_GROUPS": "core"` (12 tools), `"all"` (**34 tools**), or a custom comma-separated list (`setup`, `projects`, `components`, `weather`, `storage`, `simulation`, `results`, `engineering`, `admin`, `expert`).
- **Workspace isolation**: optional `"PVSYST_STATE_DIR": "C:/path/to/pvsyst-mcp-state"` redirects internal indices, sweep caches, and backups outside `PVSYST_WORKSPACE`.
- **Protocol resources & prompts**: 6 built-in workflow prompts, on-demand schema/workspace resources, and MCP App `ui://pvsyst/preview/latest`. Run `pvsyst_capabilities` + `pvsyst_license_info` first.

See [workspace protection, platform support and release checks](docs/runtime.md).

## Native Rust performance highlights

Historical `v0.16`–`v0.44` legacy pure-Python vs native Rust speedups measured on Windows x64 / Python 3.12 (run `python scripts/benchmark.py` to benchmark the current Rust-required core; live `PVsystCLI.exe 8.1.7` calibration report in [docs/calibration-benchmark.md](docs/calibration-benchmark.md); full release history in [CHANGELOG.md](CHANGELOG.md)):

| Workload | Legacy Pure Python | Native Rust (`rayon`) | Speedup |
|---|---:|---:|---:|
| Bankable Monte-Carlo (5,000 trials × 20y + Tornado) | 16,872 ms | **10.9 ms** | **1,552×** |
| Real-scene 3D SAH-BVH shading + MPPT clustering (100t × 720h) | 24,128 ms | **15.8 ms** | **1,528×** |
| PVsyst-grade 2D Shading Factor Table (30t + 264 sky/gnd) | 25,312 ms | **18.4 ms** | **1,378×** |
| Pre-design PV+BESS Pareto (54 cands × 25y × 8,760h) | 7,773 ms | **10.8 ms** | **718×** |
| 8,760h IEC 60287 thermal cable power-flow & 25y TCO (400 feeders) | 50,187 ms | **104.0 ms** | **483×** |
| 3D TIN terrain grading & pile BOM (800 rows / 7,200 piles) | 1,933 ms | **7.5 ms** | **259×** |
| BESS Stage-1 36-cand sweep (15-min / 35,040 rows) | 16,115 ms | **66.4 ms** | **242×** |
| 100 MW MV load-flow + IEC 60909 SC (32 TX × 8,760h) | 1,021 ms | **6.3 ms** | **163×** |
| `ComposPV/` 500-component cold library scan | 2,603 ms | **50.4 ms** | **52×** |
| SFI CSV parse (8,760 × 25 cold) / columnar cache RAM | 1,374 ms / 7.5 MB | **126 ms / 1.7 MB** | **10.9× / -77%** |

## Task statuses

| Status / Flag | Meaning |
|---|---|
| `ready` | Dry-run preflight passed; no files written and PVsyst did not run |
| `prepared` | Project or input files written to disk; simulation not yet run |
| `completed` + `native_consumption_verified=true` | PVsystCLI ran and passed calendar, column, and unit verification |
| `needs_review` | Finished with caveats to check (e.g., sizing assumptions, weather shifts, or diagnostic warnings) |
| `blocked` / `failed` | Preconditions or CLI failed; inspect `issues` and retry under a new output name |
| `confidence_tier` | Post-simulation **Conclusion Confidence Gate** (`engineering_grade` / `preliminary_with_assumptions` / `blocked_diagnostic_only`) |

**Interpreting recommendations**　Storage `best` retains the screening result. Use `recommendation`, `verification_gate` and `executive_summary` for decisions. Check `results_complete` and `recommendation_scope` for batch sweeps. Structural checks on native outputs alone cannot prove individual parameter effects. See [decision evidence and recovery](docs/decision-evidence.md).

Check an engineering delivery with `python -m pvsyst_auto.replay delivery.zip`. Use `--cli` and `--workspace` for an isolated grid replay or `--reference-csv` and `--reference-build` for a same-build comparison.

For [meter settlement](docs/decision-evidence.md#逐月复算工商业电费), supply site load and PV data in `pvsyst_evaluate_economics` with `meter_settlement.dispatch`. Compare three monthly bills and reconcile itemized charges.

## Package layout

```text
src/pvsyst_auto/
├── api/          # MCP server setup, prompts/resources, schema compaction, 34 tool handlers
├── workflows/    # End-to-end pipelines (design, 3D utility, batch sweep, optimize, house, reports, delivery)
├── engineering/  # Workspace PV/OND/BESS selection, verification gate, sizing, diagnostics, economics
├── project/      # .PRJ/.VCx parsing, zero-template synthesizer, bifacial, circuits, orientations
├── components/   # .PAN/.OND/.BTR/.GEN store, datasheet PDF/text extractor, single-diode/Mode-1 synthesis
├── scene/        # .pvc/.pvc2/.dxf/GIS parsers, 3D DEM TIN draping, shading & AutoCAD DXF/SLD builders
├── energy/       # MV/HV transformers, loads, AC-coupled storage, spectral/outage models, grid limits
├── weather/      # Open-Meteo ERA5, PVGIS v5.3 TMY, NASA POWER, sub-hourly CSV & .SIT/.MET conversion
├── native/       # PVsystCLI.exe wrapper, private-desktop launcher, columnar CSV cache, builtin BTR specs
├── _accel.py     # Required native Rust `_core_rs` loader with exact version guard
└── results.py    # Result CSV parser and hourly/sub-hourly aggregation

rust/pvsyst_core_rs/  # Required PyO3/abi3/rayon Rust engine (27 native modules)
```

See [docs/architecture.md](docs/architecture.md), [docs/native-entry-map.md](docs/native-entry-map.md), and [docs/workflows-guide.md](docs/workflows-guide.md#7-测试ci-验证与发版) for architecture, feature coverage, and testing/release instructions.

## License

[MIT](LICENSE).
