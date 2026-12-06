# PVsyst CLI MCP

[![PyPI version](https://img.shields.io/pypi/v/pvsyst-cli-mcp.svg)](https://pypi.org/project/pvsyst-cli-mcp/)
[![Python versions](https://img.shields.io/pypi/pyversions/pvsyst-cli-mcp.svg)](https://pypi.org/project/pvsyst-cli-mcp/)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

**English** | [简体中文](README.zh-CN.md)

Local **100% headless** MCP server, standalone datasheet component catalog CLI (`pvsyst-catalog`), and Python adapter for driving an installed copy of PVsyst 8 on Windows (zero Win32 GUI automation). It wraps `PVsystCLI.exe` for simulations, weather conversion, and license checks, and provides native parsers, zero-template synthesizers (Grid-Connected including multi-orientation unlimited sheds + Stand-Alone off-grid PV+BESS+Genset), a verified datasheet-to-PVsyst component catalog (`.PAN`/`.OND`/`.BTR` + dual-layer `.bess.json`), catalog-driven PV/inverter/discrete-BESS selection with hard electrical gates, post-simulation red/yellow verification gates & Conclusion Confidence Gates, MV/HV multi-stage transformer networks with PVsyst 8.1.7 native preflight validation, 3D DEM terrain draping, in-place orientation conversion, spectral correction, native PDF `TEcoEvaluation` financials, TOU & composable project-finance economics, bounded auto-optimization, and interactive Plotly HTML + 5-sheet live-formula Excel reporting across `.PRJ`, `.VCx`, `.PAN`, `.OND`, `.BTR`, `.GEN`, `.SIT`, and 3D `.pvc2` shading scenes.

You need your own PVsyst installation and license on the host machine.

## Common workflows

| What you want to do | Main entry point | Guide |
|---|---|---|
| Build and manage a standalone datasheet-verified PVsyst component catalog (`.PAN`/`.OND`/`.BTR` + `.bess.json`) with **hybrid PDF/text datasheet extraction (`pvsyst-catalog extract`, optional `[pdf]` `pypdf` + scanned-PDF LLM vision handoff)**, 3-tier missing-field questioning, cross-field physics checks & typo correction suggestions, provenance SHA-256 auditing, and one-command workspace sync | `pvsyst-catalog` CLI (`extract` / `audit` / `build` / `list` / `sync`) | [Component catalog](docs/workflows-guide.md#7-测试ci-验证与发版) |
| Run catalog-driven PV/inverter selection under hard electrical gates or zero-template fixed-plane / utility ground sheds/tracker (mono/bifacial, multi-orientation `sub_orientations`, finite 3D `site_polygon` / DXF / **KML·KMZ·GeoJSON `gis_name`** / `obstacles` / 3D DEM `terrain` with **zero-key Open-Meteo `auto_dem` + offline disk cache**, MV/HV `transformers`) / **Stand-Alone off-grid PV+BESS+Genset** (`scope="stand_alone"`) design — with optional pre-sim standalone 3D HTML preview (`preview_html_name`), **native AutoCAD R2000 `.DXF` general arrangement (`dxf_output_name`), vector SVG/DXF Single-Line Diagram (`sld_output_name`), 3D Manhattan/IEC cable sizing BOM, and optional closed-loop PVsyst DC/AC cabling-loss backfill (`apply_cabling_feedback=true`)** | `pvsyst_suggest_sizing` (`catalog_selection`), `pvsyst_prepare_design_project`, `pvsyst_simulate_design` | [Single-design inputs](docs/workflows-guide.md#1-单方案设计输入与全年流程) |
| Configure multi-stage MV/HV transformers & ISO 60228 AC collection cables (enforcing PVsyst 8.1.7 `PNomInvAC` basis, 80%–200% rating bounds, ≤1% iron / ≤5% copper, and HV ≥ MV voltages), convert orientations in-place (`fixed`/`seasonal`/`sheds`/`tracker_ns`/`tracker_2axis`), or write spectral correction / random outages / native PDF `TEcoEvaluation` | `pvsyst_configure_transformers`, `pvsyst_convert_orientation`, `pvsyst_update_variant_parameters` | [Tool reference](docs/tool-reference.md) |
| Filter workspace/builtin components by electrical specs or synthesize custom `.PAN` (technology-calibrated `TOPCon`/`HJT`/`IBC`/`PERC` Gamma anchors, AR IAM presets or custom `IAMMode=UserProfile`, IEC 61853 200 W/m² low-light `RSerie`/`Gamma` fit & `muGamma` calibration) / `.OND` (single/3-voltage + thermal derating & overload `Flags` bits 18/19) / Li-ion `.BTR` (`NCellSerie <= 48` factoring + custom `CapaCourant`/`CapaTemper`/`NbCycleMax` curves & SOC/temp limits) directly from datasheets via `advanced_physics` | `pvsyst_list_components`, `pvsyst_build_sourced_component`, `pvsyst_update_component` | [Sourced components](docs/workflows-guide.md#2-基于规格书引用创建自定义-pan--ond--btr-组件) |
| Fetch hourly or TMY weather (`Open-Meteo ERA5`, `PVGIS v5.3 TMY`, `NASA POWER`) and optionally chain into `.SIT`/`.MET` preparation in one call (`prepare=true`) | `pvsyst_resolve_location`, `pvsyst_acquire_weather`, `pvsyst_prepare_weather` | [Weather preparation](docs/workflows-guide.md#3-站点与标准逐时亚小时气象制备pvsyst_prepare_weather) |
| Run a parametric sweep (tilt, pitch, albedo, soiling, grid limit, MPPT) in one CLI call with curve extraction, **isolated SHA-256 cross-run sweep caching (`use_cache=true`)**, **two-stage RBF surrogate coarse screening (`surrogate_top_k`)**, and ranked results | `pvsyst_run_batch_sweep` | [Tool reference](docs/tool-reference.md) |
| Audit completed simulation CSVs (+ optional `.VC0` attribution) with red/yellow **Verification Gate** & positive-evidence **Conclusion Confidence Gate** (`engineering_grade` requires verified `trust_tier`, non-synthetic `weather_source`, ≥3 rules, and ≥8736h proof; else `preliminary_with_assumptions` / `blocked_diagnostic_only`), and run bounded Diagnose → Patch → Re-simulate remediation (including bounded 1-round reversible A/B retry) | `pvsyst_diagnose_results`, `pvsyst_optimize_variant` | [Tool reference](docs/tool-reference.md) |
| Plan TOU 2-charge/2-discharge `PowerShift` 48-slot schedules & run two-stage hybrid PV+BESS sizing optimization (AC-coupled native + Stage-2 PVsystCLI verification, `coupling="analytical_dc_coupled"` hybrid DC-bus clipping recovery, **Rust deterministic DP 8760h spot-price dispatch `spot_dp` / `spot_rolling` with negative-price zero-export curtailment & cycling wear shadow cost**, discrete catalog BESS cabinets, 8760 load, dual accounting) | `pvsyst_plan_tou_storage_schedule`, `pvsyst_optimize_bess_sizing` (`catalog_bess`, `spot_dp`, `spot_rolling`) | [Tool reference](docs/tool-reference.md) |
| Evaluate fixed, TOU, **8760h/15-min spot-price (`mode="spot"`)**, and two-part demand-charge tariffs, **multi-layer `revenue_stacking` (capacity lease, ancillary power/SOC reserve, Fixed PPA / Two-Way CfD / Floor-Collar with exact hedge cancellation & merchant tail)**, 25-year BESS SOH fade/augmentation tranches & standalone LCOS (`bess_augmentation`), composable project finance (VAT/CIT/debt/DSCR/LLCR/equity IRR), Rust `rayon` Monte-Carlo & Tornado risk analysis, sensitivity, 25-year cashflows, LCOE, NPV, multi-root-safe IRR, and payback | `pvsyst_evaluate_economics` | [Tool reference](docs/tool-reference.md) |
| Run a one-shot end-to-end PV/PV+BESS feasibility study (synthesis → simulation/reuse → diagnostics → BESS sizing → economics → interactive Plotly HTML report + live-formula `.xlsx` workbook with optional `Bankable_DSCR`, `BESS_Augmentation_LCOS`, `Monte_Carlo_Risk`, `Spot_Revenue_Stacking`, and **`Electrical_BOM_Cables`** companion sheets + **zero-server offline 3D terrain/shadow, 8760h heatmap & Spot/BESS dispatch HTML preview** + **DXF/SLD** ZIP bundle) | `pvsyst_run_feasibility_study`, `pvsyst_generate_report`, `pvsyst_export_engineering_delivery` | [Engineering delivery](docs/workflows-guide.md#6-多方案对比简报预审与工程交付打包) |
| Build a 3D house + obstacles scene (explicit geometry or C&I rooftop `auto_layout` with parapets/obstacles & auto-stringing), bind roof orientations, and run annual shading (`linear` or `module_layout`) | `pvsyst_run_house_task` | [House task](docs/workflows-guide.md#4-住宅-3d-场景端到端任务pvsyst_run_house_task) |
| Prepare hourly or sub-hourly (`5/10/15/30 min`) weather, configure `household`/`probability` loads or deterministic `WeakGrid` outages, and evaluate AC-coupled storage | `pvsyst_prepare_weather`, `pvsyst_create_native_load_variant`, `pvsyst_create_grid_storage_system` | [Storage engineering](docs/workflows-guide.md#5-ac-耦合光储工程pvsyst_run_engineering_task--engineering-storage) |
| Compare greenfield ground (`ground_sheds`, `ground_tracker`, `ground_dome`) or C&I rooftop (`roof_flush`, `roof_flat_tilted`, `roof_flat_dome`) architectures under shared weather, grid AC cap, and budget constraints with differentiated economics & HTML/Excel reporting | `pvsyst_compare_design_options` | [Tool reference](docs/tool-reference.md) |
| Inspect an existing project, run isolated revisions / brownfield repowering (PAN/OND swap, resizing, DC/AC cabling, MV/HV transformers, bifacial, ageing, A/B baseline delta), or diff scenarios | `pvsyst_project_handoff`, `pvsyst_run_engineering_task`, `pvsyst_compare_engineering_scenarios` | [Scenario comparison](docs/workflows-guide.md#6-多方案对比简报预审与工程交付打包) |
| Check feasibility briefs or block assembly (requires `expert`) | `pvsyst_review_engineering_brief`, `pvsyst_prepare_block_project` | [Brief review](docs/workflows-guide.md#6-多方案对比简报预审与工程交付打包) |

By default the server registers **28 core tools across 8 default groups** (~41 KB compact wire JSON Schema, -89.5% vs pre-compaction, backed by on-demand `pvsyst://schemas/index` & `pvsyst://schemas/{schema_name}` resources while keeping 100% strict runtime Pydantic validation). `PVSYST_TOOL_GROUPS` accepts presets or an explicit group list: set `core` for the ultra-lean 12-tool profile (~21 KB), setting `admin` or `expert` alone replaces the defaults and exposes only that group, set `PVSYST_TOOL_GROUPS=all` to expose all **76 tools** (~87 KB wire); to keep the defaults and add `expert`, use `setup,projects,components,weather,storage,simulation,results,engineering,expert`. For migrating from `v0.1.0`, see [Upgrading from v0.1.0](docs/tool-reference.md#upgrading-from-v010).

## Installation

Requirements:
- Windows with Python 3.10+
- Installed `PVsystCLI.exe` (tested against 8.0.6, 8.1.6 rev49278, and 8.1.7 rev49382)
- 100% headless — no desktop GUI automation required; optional `pip install "pvsyst-cli-mcp[geo]"` adds GeoTIFF (`.tif`) terrain DEM loading via `rasterio`, and `pip install "pvsyst-cli-mcp[pdf]"` adds PDF datasheet text extraction via `pypdf` (plain text/Markdown datasheets and JSON/CSV XYZ DEMs work out of the box with pure Python)

### From PyPI (recommended)

Install the latest release directly from PyPI:

```powershell
pip install pvsyst-cli-mcp
```

Or run zero-install via [`uv`](https://docs.astral.sh/uv/):

```powershell
uvx --from pvsyst-cli-mcp pvsyst-mcp
```

### From source (development)

From the repository root:

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
$env:PVSYST_CLI = 'C:\Program Files\PVsyst8.1.7\PVsystCLI.exe'
$env:PVSYST_WORKSPACE = 'C:\path\to\PVsyst8.1_Data'
.\.venv\Scripts\python.exe -m pvsyst_auto
```

Dependencies (`mcp` 2.x, `pydantic` 2.x, `plotly` for interactive HTML reports, `openpyxl` 3.x for live-formula Excel workbooks, and `tzdata` for Windows IANA timezones) are declared in `pyproject.toml`. Precompiled `cp310-abi3` wheels on PyPI bundle the native Rust accelerator (`pvsyst_auto._core_rs`) for **Windows x64**, **Linux x64 (`manylinux`)**, and **macOS Apple Silicon (`arm64`)** so `pip install pvsyst-cli-mcp` / `uvx` requires **no Rust toolchain**. Building from source (`pip install -e .` or `pip install .`) uses `maturin` and requires a stable Rust toolchain (`rustup`). Set `PVSYST_DISABLE_RUST=1` to force the pure-Python fallback at any time.

## Performance & native Rust accelerator (`v0.16.0`–`v0.44.0`)

`v0.16.0`–`v0.44.0` pair an immutable columnar CSV cache (`bytes` + O(1) cadence timestamps, supporting full-year 5-minute 105k-row CSVs) and lazy MCP backend imports with an optional native Rust (`PyO3` / `abi3-py310` / `rayon`) accelerator (`rust/pvsyst_core_rs/`) featuring `< 1e-9` numerical parity against the pure-Python fallback. `v0.17.0` added Rust Year-1 TOU/demand settlement, multi-core `rayon` Monte-Carlo & Tornado risk analysis, and `PVSYST_STATE_DIR` isolation; `v0.18.0` added Rust analytical DC-coupled hybrid BESS clipping recovery (`coupling="analytical_dc_coupled"`), reverse-engineered `.PAN`/`.OND`/`.BTR` physics calibration (`advanced_physics`), 25-year BESS augmentation/LCOS modeling, and live-formula Bankable Excel companion sheets; `v0.19.0` added zero-dependency KML/KMZ/GeoJSON redline & exclusion import (`gis_name`), zero-key Open-Meteo Auto-DEM with `PVSYST_STATE_DIR` disk caching & offline fallback (`auto_dem`), and zero-server standalone single-file interactive 3D terrain/shadow & 8760h energy-flow HTML previews (`preview_html_name` / `interactive_3d_name`); `v0.20.0` added zero-C-dep Rust deterministic DP 8760h spot-price BESS dispatch (`spot_dp` / `spot_rolling`, ~27 ms/candidate across 100 `rayon` solves, AC & DC coupled, negative-price zero-export curtailment, cycling wear shadow cost), multi-layer `revenue_stacking` (capacity lease, ancillary reserve, Fixed PPA / Two-Way CfD / Floor-Collar), Bankable Excel Sheet 9, and offline HTML Spot/BESS viewer; `v0.21.0` added zero-dependency strict AutoCAD R2000 (`AC1015`) ASCII `.DXF` general arrangement export (`dxf_output_name`, 10 structured engineering layers + titleblock, lossless round-trip & `ezdxf` audit-clean), 3D Manhattan/row-trench cable routing & IEC 60364/60228 auto-sizing Electrical BOM (`Electrical_BOM_Cables` Excel sheet), optional closed-loop PVsyst DC/AC cabling-loss backfill (`apply_cabling_feedback=True`), and vector Single-Line Diagrams (`sld_output_name` in SVG & DXF); `v0.22.0` added hybrid PDF/text datasheet extraction (`pvsyst-catalog extract` & `datasheet_text`/`datasheet_name` on `pvsyst_build_sourced_component`, optional `[pdf]` `pypdf` + scanned-PDF LLM vision handoff), continuous 3D articulated terrain-following trackers (`articulated_segments`, `max_joint_angle_deg`, `avoid_exceeding_slope`, NREL cross-slope pitch audit & ground-clearance verification), isolated cross-run SHA-256 sweep caching (`use_cache=True`) + two-stage RBF surrogate coarse screening (`surrogate_top_k`), and zero-new-tool MCP App interactive 3D/8760h preview resources (`ui://pvsyst/preview/latest` & `ui://pvsyst/preview/{preview_name}`, SEP-1865); `v0.23.0` moved utility-scale 3D polygon layout, 3-segment articulated DEM tracker draping, NREL cross-slope auditing, and 3D Manhattan cable routing directly into `rayon`-parallel Rust (`layout3d.rs`, zero new crates) and upgraded standalone 3D HTML previews to a zero-CDN inline WebGL2 GPU instanced renderer (10,000+ PV tables with seamless Canvas 2D fallback); `v0.24.0` added zero-new-crate Rust streaming parsers for `PVObject`/`.VC0`/`.pvc`, ASCII `.DXF`, and `rayon`-parallel `ComposPV/` library scanning (`parser.rs`), plus a pure-Rust `rayon` multi-start damped Levenberg–Marquardt IEC 61853 full-matrix single-diode physics fitter (`physics_lm.rs`, `advanced_physics={"iec61853_matrix": [...]}`); `v0.25.0` added a pure-Rust 3D SAH-BVH ray-cast shading & 8760h Hay/Faiman physical pre-screening surrogate (`bvh_shadow.rs`, `surrogate_mode="physics_bvh"`) and zero-C-dep pure-Rust multi-constraint 8760h coupled BESS optimizer (`multi_bess.rs`, `strategies=["multi_constraint" | "spot_demand_coupled"]`); `v0.26.0` wired real `.VC0`/`.SHD` 3D obstacles and DEM terrain triangles directly into `bvh_shadow.rs` for per-table 8760h SAH-BVH shading & capacity-balanced **Shade-Aware MPPT/Subarray Clustering** (`shade_aware_mppt=True` writing native multi-subarray `.VC0` circuits) and upgraded the WebGL2 3D preview with per-table Annual Shadow Heatmap, 12-Color MPPT Cluster coloring, and a Day-of-Year + Solar Hour slider; `v0.27.0` accelerated complex irregular roof/dome/ground packing, `rayon`-parallel multi-azimuth & `(u, v)` grid-offset capacity maximization (`auto_optimize_azimuth=True`), exclusion-aware usable-rectangle solving, and zero-copy streaming AC1015 ASCII `.DXF` / PVsyst `.SHD` export in `roof_pack.rs`; `v0.28.0` added zero-new-crate Rust **offline DEM 360° far-horizon ray-marching**, `rayon`-parallel 15-min Erbs weather decomposition & Maximin/RBF surrogate solvers (`weather_opt.rs`), full-catalog combinatorial PV-inverter sizing search (`sizing_excel.rs`), and a pure-Rust OpenXML `<worksheet>` streaming Excel sheet accelerator (`_excel_fast.py`); `v0.29.0` added zero-new-crate Rust **3D multi-transformer MV subfield zoning** (capacity-balanced partitioning + Weiszfeld obstacle-free pad siting + exclusion-avoiding A* 10kV/35kV radial/daisy-chain collector routing in `mv_grading.rs`) and **3D per-row terrain grading & pile BOM** (dual-mode Zero-Grading vs Balanced Cut-and-Fill earthwork/steel comparison, Excel Sheet `Grading_Pile_BOM`, and WebGL2 red/blue Cut-Fill heatmap + MV routes); `v0.30.0` added zero-new-crate Rust **3D segmented ground-shadow bifacial view-factor irradiance** (`compute_bifacial_view_factor_3d_rs`) and **3-bypass-diode (full-cell & half-cut 2×3) string electrical mismatch & MPPT/MLPE architecture comparison** (`simulate_string_electrical_mismatch_rs`); `v0.31.0` adds zero-new-crate Rust **zero-copy 105k-row weather CSV QA with Shewchuk exact summation** (`weather_qa.rs`), **multi-sheet Bankable Excel OpenXML streaming injection** (`inject_fast_sheets_into_xlsx` / Sheet 12 `Hourly_Telemetry`), and **CAD `.DXF` loop stitching + WebGL2 GPU Float32 instance pre-packing with DEM burial culling** (`scene_prep.rs`); `v0.32.0` adds zero-new-crate Rust **8,760h IEC 60287 dynamic thermal cable power-flow & 25-year TCO economic cross-section optimization** (`optimize_cable_tco_8760_rs` wired into `electrical_bom.py`) and **DEM slope-constrained site access road network, turning pads, corridor exclusion merging & perimeter fence civil planning** (`plan_site_roads_and_fence_rs` wired into `PV_ROADS`/`PV_FENCE` DXF & WebGL2 3D previews); `v0.33.0` adds zero-new-crate Rust **PVsyst-grade full-sun-trajectory 2D Shading Factor Table (`altitude × azimuth`)** with linear + 3-bypass-diode electrical shading + hemisphere diffuse/albedo integration (`compute_shading_factor_table_rs`) and millisecond **8,760h bilinear interpolation shading evaluation** (`evaluate_8760_from_shading_table_rs`); `v0.34.0` adds zero-new-crate Rust **multi-year bankable TMY synthesis** (weighted daily Finkelstein–Schafer CDF matching + measured IAV/P50–P99 + 50-year Gumbel extreme wind pressure + PVsyst generic TMY CSV export) and **8,760h tracker wind-stow hysteresis + Marion tilt-driven snow-shedding** (`tmy_stow.rs`); `v0.35.0` adds zero-new-crate Rust **2D polygon inward/outward offset** (with concave boolean strip fallback), **exact 2D polygon Boolean clipping** (`intersection`/`difference`/`union`), and **spatial-grid `rayon`-parallel full-site General-Arrangement (GA) 6-rule clash & setback audit** (`geom_clash.rs`); `v0.36.0` adds zero-new-crate Rust **8,760h radial MV collector Backward-Forward Sweep load-flow, POI SVG reactive sizing & IEC 60909-0:2016 short-circuit audit** (`simulate_mv_loadflow_and_sc_rs`) and **DEM Priority-Flood + D8 hydrology flow accumulation, SCS-CN stormwater runoff, drainage gully tracing & asset flood/scour risk audit** (`analyze_dem_hydrology_rs` in `grid_hydro.rs`); `v0.37.0` adds zero-new-crate Rust **full-stack pre-design multi-objective Pareto optimization** (`optimize_predesign_pareto_rs` in `pareto_opt.rs`: `rayon`-parallel Fixed Sheds / Single-Axis Tracker with backtracking & enter-priority wind-stow / East-West Dome with inter-dome shading + 25-year pre-clipping PV degradation, inverter + grid clipping recovery, BESS fade & augmentation, TOU/flat-tariff dispatch, and exact multi-root IRR/LCOE/NPV Pareto Front extraction); `v0.38.0` moves the remaining pure-Python 3D scene, CAD `.PVC`, exclusion-polygon, and vector-layout hot loops into `rayon`-parallel Rust (`scene_geom.rs`: CCW ear-clipping triangulation, AABB-pruned Sutherland-Hodgman batch overlap & self-intersection validation, shared-template Collada `.PVC` top-quad pose extraction with strict convex-hull corner invariance, 3D table corner generation, and 2D convex hull); `v0.39.0` adds zero-new-crate Rust **single-diode STC MPP & `(G, T)` matrix evaluation** (with PVsyst `Rp(G)` shunt model, wired into `energy/dc.py` & `components/single_diode.py`), **IEC 60076-7:2018 transformer top-oil & hot-spot sub-stepped thermal ageing + Table 3 overload headroom** (`_tx_thermal.py`), and **IEC 61724-1:2021 `rayon`-parallel multi-inverter SCADA QA, fixed-reference PR, clipping-filtered soiling drift & peer-MAD fault diagnostics** (`_scada_diag.py` in `electrical_ops.rs`); `v0.40.0` adds zero-new-crate Rust **ASCE 7-22 structural wind-pressure zoning, Broms geotechnical pile embedment & steel yield-moment audit** (`civil_geotech.rs` / `_geotech_wind.py`) and completes end-to-end delivery wiring of all `v0.30.0`–`v0.40.0` Rust engines into AC1015 DXF layers (`PV_DRAINAGE`, `PV_CLASH`, `PV_WIND_ZONES`), Rust OpenXML Excel audit sheets (`_delivery_hooks.py`), and canonical package namespaces. `v0.41.0` wired all pre-construction & O&M Rust engines directly into the existing flagship MCP tools (`pvsyst_run_feasibility_study`, `pvsyst_diagnose_results`, `pvsyst_export_engineering_delivery`, `pvsyst_optimize_variant`) without adding any default MCP tool (preserving 39 default / 76 total tools) and added red-gate enforcement for transformer thermal compliance; `v0.42.0` upgraded the offline single-file HTML5 / MCP App preview (`ui://pvsyst/preview/...`) with 3D/2D site audit overlays (drainage/flood, GA clashes, ASCE 7-22 wind zones, roads/fence with spatial-grid DEM draping), an interactive Pareto Frontier scatter tab (strictly suppressed across JSON/MD/Excel/HTML under red verification gates), and an IEC 61724-1 SCADA fleet heatmap + IEC 60076-7 transformer thermal profile tab; `v0.43.0` benchmarked the Rust pre-design/audit engines against real Windows `PVsystCLI.exe 8.1.7` full-year (8,760h) simulations across 4 archetypes (full single-run calibration report & SHA-256 JSON manifest in [docs/calibration-benchmark.md](docs/calibration-benchmark.md) and [docs/calibration-benchmark.json](docs/calibration-benchmark.json)) and added a 5th full-stack real stdio MCP E2E regression covering real-weather Rust Pareto, live MCP App preview reads, IEC 60076-7 thermal diagnosis, and audited delivery ZIP packaging; `v0.44.0` slashed default MCP `tools/list` schema overhead by **-89.5%** (`395 KB -> 41 KB`, ~10.3k tokens; `all` 76 tools `581 KB -> 87 KB`, `-85%`) via lossless Pydantic JSON-Schema compaction, progressive `$defs` disclosure with on-demand `pvsyst://schemas/index` & `pvsyst://schemas/{schema_name}` resources (zero reduction in runtime Pydantic validation), slimmed 28-tool defaults (with an ultra-lean 12-tool `PVSYST_TOOL_GROUPS=core` preset at ~21 KB), and concise nested field descriptions. Measured with `python scripts/benchmark.py` (Windows x64, Python 3.12):

| Workload | Baseline (`v0.15.2` / Pure Python) | Hybrid Rust (`v0.17.0`–`v0.44.0`) | Speedup / Reduction |
|---|---:|---:|---:|
| ASCE 7-22 wind zoning & Broms pile foundation audit (3,000 tables) | 18.76 ms (Py) | **2.87 ms** (`rayon`) | **6.5×** (-84.7%) |
| Single-diode 8,760h matrix / IEC 61724 SCADA (64 inv × 8,760h) / IEC 60076-7 TX | 781.4 / 237.2 / 1,944.3 ms (Py) | **32.9 / 11.4 / 230.3 ms** (`rayon`) | **23.8× / 20.8× / 8.4×** |
| 5,000 rects × 40 exclusions overlap / 2,000 shared `.PVC` top-quads | 186.6 ms / 31.3 ms (Py) | **0.88 ms / 7.21 ms** (`rayon`) | **211.2× / 4.3×** |
| Pre-design PV+BESS Pareto (54 cands × 25y × 8,760h / 432-cand grid) | 7,772.8 ms (Py) | **10.82 ms / 117.21 ms** (`rayon`) | **718.4×** (-99.9%) |
| 100 MW MV load-flow+SC (32 TX × 8,760h) / 150×150 DEM hydrology | 1,020.7 ms / 95.5 ms (Py) | **6.26 ms / 8.64 ms** (`rayon`) | **163.0× / 11.1×** |
| 3,000-table full-site 6-rule GA clash audit / 100× 2D offset+clip | 326.3 ms / 43.8 ms (Py) | **4.37 ms / 3.77 ms** (`rayon`) | **74.7× / 11.6×** |
| Multi-year TMY synthesis (15y 131k rows) / 8,760h wind-stow + Marion snow | 319.8 ms / 66.5 ms (Py) | **40.95 ms / 8.02 ms** (`rayon`) | **7.8× / 8.3×** |
| PVsyst-grade 2D Shading Factor Table (30t 11×19 + 264 sky/gnd / 8,760h eval) | 25,312.2 ms / 258.2 ms (Py) | **18.37 ms / 17.16 ms** (`rayon`) | **1,377.6× / 15.0×** |
| 8,760h IEC 60287 thermal cable power-flow & 25y TCO sizing (400 feeders) | 50,186.9 ms (Python) | **104.02 ms** (`rayon`) | **482.5×** (-99.8%) |
| DEM slope-constrained site road network & fence civil plan (16 MV pads) | 242.54 ms (Python) | **16.86 ms** (`rayon`) | **14.4×** (-93.0%) |
| 3-bypass-diode SAH-BVH string mismatch + MPPT/MLPE (30t×720h) | 5,505.6 ms (Python) | **6.55 ms** (`rayon`) | **840.1×** (-99.9%) |
| 3D bifacial ground-shadow view-factor (24 cand × 720h / 8760h) | 3,578.1 ms (Py 720h) | **33.31 ms / 306.7 ms** (`rayon`) | **107.4×** (-99.1%) |
| 5-min 105,120-row weather CSV QA (zero-copy + Shewchuk `fsum`) | 1,617.3 ms (Python) | **83.06 ms** (Rust) | **19.5×** (-94.9%) |
| Bankable multi-sheet Excel 35,040-row telemetry OpenXML stream | 1,585.7 ms (`openpyxl`) | **284.63 ms** (Rust) | **5.6×** (-82.1%) |
| CAD `.DXF` 2,000-loop stitch / 10k-table WebGL2 GPU pre-pack | 33.28 ms / 101.6 ms (Py) | **8.68 ms / 60.11 ms** (`rayon`) | **3.8× / 1.7×** |
| 3D TIN terrain grading & pile BOM (800 rows / 7,200 piles, 3-pt cross-band) | 1,932.52 ms (Python) | **7.45 ms** (`rayon`) | **259.4×** (-99.6%) |
| 100 MW multi-TX MV subfield zoning & exclusion-avoiding A* (400 INV / 32 TX) | 41.67 ms (Python) | **5.01 ms** (`rayon`) | **8.3×** (-88.0%) |
| Bankable Monte-Carlo (5,000 trials × 20y, VAT/CIT/debt DSCR + Tornado) | 16,872.2 ms (Python) | **10.87 ms** (`rayon`) | **1,552×** (-99.9%) |
| Real-scene 3D BVH shading + MPPT clustering (100t×720h / 500t×8760h) | 24,127.6 ms (Py 100t) | **15.79 ms / 979.4 ms** (`rayon`) | **1,527.7×** (-99.9%) |
| Complex L-roof 99-cand azimuth & offset auto-packing (2,640 modules) | 19,844.9 ms (Python) | **47.19 ms** (`rayon`) | **420.5×** (-99.8%) |
| Full-catalog inverter combinatorial sizing search (500 ONDs, 5 MW) | 284.21 ms (Python) | **2.33 ms** (`rayon`) | **122.0×** (-99.2%) |
| 15-min Erbs weather decomposition (35,040 rows) / OpenXML Excel 280k cells | 46.9 ms / 2,525.4 ms (`openpyxl`) | **6.83 ms / 455.3 ms** (`rayon`) | **6.9× / 5.5×** |
| Multi-constraint coupled BESS (1-month parity / 6-cand 8760h `rayon`) | 55,324.5 ms (Py 1m) | **172.5 ms / 2.85 s** (`rayon`) | **320.7× / ~1,399×** |
| 100 MW 3-seg articulated DEM tracker draping (4,728 segs + 5-pt clearance) | 16,794.6 ms (Python) | **49.72 ms** (`rayon`) | **337.8×** (-99.7%) |
| BESS Stage-1 36-candidate sweep (15-min / 35,040 rows) | 16,115.0 ms (`v0.15.2`) | **66.4 ms** | **242×** (-99.6%) |
| 3D DEM Delaunay TIN (500 pts) | 263.5 ms (`v0.15.2`) | **1.55 ms** | **170×** (-99.4%) |
| 3D terrain sampling (1,000 queries) | 89.1 ms (`v0.15.2`) | **0.57 ms** | **156×** (-99.4%) |
| BESS Stage-1 36-candidate sweep (hourly / 8,760 rows) | 4,418.6 ms (`v0.15.2`) | **43.3 ms** | **102×** (-99.0%) |
| `ComposPV/` 500-component library cold scan | 2,602.8 ms (Python) | **50.43 ms** (`rayon`) | **51.6×** (-98.1%) |
| TOU + demand-charge economics (8,760h cold / 15-min warm) | 599.7 ms (`v0.15.2`) | **14.25 ms / 25.3 ms** | **42.1×** (-97.6%) |
| 3D SAH-BVH 8760h physics pre-screening (36 candidates, 1.01 ms/cand) | 1,425.0 ms (Python) | **36.37 ms** (`rayon`) | **39.2×** (-97.4%) |
| IEC 61853 19-pt single-diode Levenberg–Marquardt fit | 1,193.6 ms (Python) | **36.74 ms** (`rayon`) | **32.5×** (-96.9%) |
| 100 MW 3D Manhattan cable routing + IEC BOM (3,264 DC routes) | 3,628.3 ms (Python) | **164.91 ms** (`rayon`) | **22.0×** (-95.5%) |
| Fixed `.pvc` orientation clustering (3,000 tables) | 24,401.3 ms (`v0.15.2`) | **1,595 ms** | **15.3×** (-93.5%) |
| 100 MW tracker polygon layout (1,576 rows + 8 exclusions) | 196.95 ms (Python) | **14.95 ms** (`rayon`) | **13.2×** (-92.4%) |
| SFI CSV parse (8,760 × 25 cold) / cache RAM | 1,374 ms / 7.49 MB | **126 ms / 1.69 MB** | **10.9× / -77% RAM** |
| SFI CSV 5-min annual (105,120 × 25, 14.3 MB) | 13.85 s (cache miss) | **1.23 s (cached)** | **11.3×** |

## MCP client configuration

### Zero-clone launch with `uvx` (recommended)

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

### Installed via `pip` or local virtualenv

If you installed `pvsyst-cli-mcp` into a virtualenv (or globally via `pip install pvsyst-cli-mcp`), point your MCP client at the `pvsyst-mcp` console script or `-m pvsyst_auto` (neither depends on the working directory):

```json
{
  "mcpServers": {
    "pvsyst": {
      "command": "C:/path/to/pvsyst-cli-mcp/.venv/Scripts/python.exe",
      "args": ["-m", "pvsyst_auto"],
      "env": {
        "PVSYST_CLI": "C:/Program Files/PVsyst8.1.7/PVsystCLI.exe",
        "PVSYST_WORKSPACE": "C:/path/to/PVsyst8.1_Data"
      }
    }
  }
}
```

`pvsyst_mcp_server.py` at the repo root is kept as a thin wrapper so older client configs still boot. Restart your MCP client after changing environment variables or pulling code updates.

Once connected, the server exposes MCP protocol `instructions` (including proactive web datasheet lookup guidance whenever user specs are incomplete or `defaulted_fields` / `recommended_web_queries` are returned), 6 built-in workflow prompts (`design_fixed_or_utility_pv`, `design_rooftop_3d_pv`, `design_pv_with_storage`, `diagnose_and_optimize_simulation`, `ci_bess_feasibility_study`, `optimize_bess_sizing`), and on-demand resources (`pvsyst://schemas/index`, `pvsyst://schemas/{schema_name}`, `pvsyst://guide/workflows`, `pvsyst://guide/variables`, `pvsyst://workspace/projects`, `pvsyst://workspace/components`, `pvsyst://workspace/results`, plus MCP App `ui://pvsyst/preview/latest`). Run `pvsyst_capabilities` and `pvsyst_license_info` first to confirm CLI flags and remaining license quota (note that PVsyst tracks CLI and GUI licenses separately; license mutation commands remain opt-in under `admin`).

### Filtering exposed tool groups

By default (when `PVSYST_TOOL_GROUPS` is unset), the server exposes only the **28 core workflow tools** (`setup`, `projects`, `components`, `weather`, `storage`, `simulation`, `results`, `engineering`, ~41 KB compact wire JSON Schema) so LLM context stays lean. Set `PVSYST_TOOL_GROUPS` in `env` to customize; an explicit list replaces the defaults:

- `"PVSYST_TOOL_GROUPS": "core"` exposes the ultra-lean 12-tool flagship profile (~21 KB wire schema).
- `"PVSYST_TOOL_GROUPS": "all"` exposes all **76 tools** (the 8 default groups plus `admin` and `expert`, ~87 KB compact wire schema).
- `"PVSYST_TOOL_GROUPS": "setup,projects,components,weather,storage,simulation,results,engineering,expert"` keeps the defaults and adds `expert` (72 tools).
- `"PVSYST_TOOL_GROUPS": "setup,engineering,results"` exposes only those 12 tools.
- Valid group keys (case-sensitive): `setup`, `projects`, `components`, `weather`, `storage`, `simulation`, `results`, `engineering`, `admin`, `expert` (or presets `core` / `all`). Unknown, empty, or duplicate group names raise an error at startup so typos fail fast.
- Optional `"PVSYST_STATE_DIR": "C:/path/to/pvsyst-mcp-state"` redirects internal `.mcp-component-index.json`, component backups, and variant backups into a per-workspace hashed folder outside `PVSYST_WORKSPACE` (when unset, hidden metadata remains inside the workspace for full backward compatibility).

## Understanding task statuses

High-level workflow tools return structured status fields so callers can tell the difference between a dry-run check, a file edit, and an actual PVsyst simulation:

| Status / Flag | What it means |
|---|---|
| `ready` | Dry-run preflight passed; no files were written and PVsyst did not run |
| `prepared` | Project or input files were written to disk, but no simulation has run yet |
| `stage=completed` + `native_consumption_verified=true` | PVsyst ran the simulation and output checks (calendar, columns, units) passed |
| `needs_review` | Simulation or preparation finished, but there are caveats to check (e.g. template-inherited fields, weather time-shift warnings, or missing engineering citations) |
| `blocked` / `failed` | Preconditions or execution failed; check `issues` and any retained working files before retrying under a new output name |
| `confidence_tier` (`engineering_grade` / `preliminary_with_assumptions` / `blocked_diagnostic_only`) | Post-simulation **Conclusion Confidence Gate**: rolls up electrical/BESS diagnostics, component `trust_tier`, and weather/load provenance; red blockers or unverified Generic fallbacks suppress headline IRR/NPV recommendations in HTML, Excel, and feasibility outputs |

## Package layout

```text
src/pvsyst_auto/
├── api/          # MCP server setup, protocol guidance (prompts/resources), strict validation, tool handlers across 8 groups
├── catalog/      # Standalone datasheet-to-PVsyst component catalog (.PAN/.OND/.BTR + .bess.json), 3-tier questioning, physics validator & `pvsyst-catalog` CLI
├── workflows/    # End-to-end pipelines (design, utility 3D, batch sweep, optimize loop, closed-loop A/B verification, house tasks, Plotly HTML & Excel reports, ZIP delivery)
├── engineering/  # Catalog-driven PV/OND/BESS selection, post-sim verification gate, sizing assistant, physics diagnostics, financial/TOU economics, handoff & scenario comparison
├── project/      # .PRJ/.VCx parsing, zero-template synthesizer, pvBiFacial, circuits, templates, and orientations
├── components/   # .PAN/.OND/.BTR/.GEN store + mtime index cache, allowlisted editors, single-diode/Mode-1 datasheet synthesis
├── scene/        # PVCollada (.pvc2) 3D house mesh, 3D DEM terrain TIN draping & finite ground polygon shading builder
├── energy/       # MV/HV transformers, load profiles, AC-coupled storage, spectral/outage models, loss scalars & grid limits
├── weather/      # Open-Meteo ERA5, PVGIS v5.3 TMY & NASA POWER downloaders, sub-hourly CSV & .SIT/.MET conversion
├── native/       # Subprocess wrapper for PVsystCLI.exe, private-desktop process launcher, columnar CSV cache, and headless native writers
├── _accel.py     # Optional Rust `_core_rs` accelerator loader with transparent pure-Python fallback (`PVSYST_DISABLE_RUST=1`)
└── results.py    # Result CSV parser and hourly/sub-hourly aggregation

rust/pvsyst_core_rs/  # Optional PyO3/abi3/rayon Rust crate (byte-level CSV parser, parallel BESS sweep, Year-1 TOU settlement, Monte-Carlo + Tornado engine, 3D TIN/sampling, PVC clustering)
```

See [architecture.md](docs/architecture.md) for module responsibilities and old-to-new import paths, and [native-entry-map.md](docs/native-entry-map.md) for the support matrix across PVsyst features.

To use the CLI wrapper directly from Python:

```python
from pvsyst_auto import PVsystCLI, PVsystError
```

## Development & tests

Integration and unit test suites live under `tests/integration/` and `tests/unit/`. See the [testing and release guide](docs/workflows-guide.md#7-测试ci-验证与发版) for split test slices, CI verification, and release builds. Opt-in real-PVsyst tests live under `tests/e2e/` and `tests/integration/test_live_btr_and_pan_cli.py` (`PVSYST_LIVE_TESTS=1`).

## License

[MIT](LICENSE).
