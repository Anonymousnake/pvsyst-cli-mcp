# PVsyst 8.1.7 (rev. 49382) Empirical Calibration Benchmark (`v0.43.0`)

- **Generated (UTC)**: `2026-12-06T15:18:21Z`
- **Package / Rust Accelerator**: `pvsyst-cli-mcp 0.43.0` (`enabled=True`, `rust_version=0.43.0`)
- **PVsystCLI Version (detected)**: `8.1.7 (rev. 49382)` (`PVsystCLI.exe`, isolated `DataRO\PVsyst8.1_Data` temp clone + scoped `PVSYST_STATE_DIR`)
- **Platform / Python**: `Windows-11-10.0.26300-SP0` / Python `3.12.10`
- **Shared Meteo**: `Geneva_MN90.SIT / Geneva_MN90_SYN.MET (8,760h, 46.24N 6.11E)`
- **Timing Basis**: Single-run workflow-to-kernel latency ratio (PVsyst column covers end-to-end workflow + CLI launch + simulation; Rust column covers in-process kernel execution).

## Summary Comparison (Real PVsyst 8.1.7 (rev. 49382) 8,760h vs Rust Engines)

| Archetype | DC (kWp) | PVsyst 8.1.7 (rev. 49382) `E_Grid` (kWh) | Rust Primary Output | Primary Delta | PVsyst Workflow | Rust Kernel | Workflow/Kernel Ratio |
|---|---:|---:|---|---:|---:|---:|---:|
| C&I/Residential 3D Roof + Obstacles (module_layout) | 10.56 | 14,218.4 | GlobInc 1,513.3 kWh/m²; Pareto 14,220.0 kWh (±10 kWh) | **ΔGlobInc -1.40% / Pareto within ±10 kWh res.** | 9,471.9 ms | **14.34 ms** | **660.5×** |
| Utility Ground Fixed-Tilt Bifacial (ground_sheds) | 110.88 | 152,293.5 | BifiVF 148,047.4 kWh; Pareto 154,520.0 kWh | **BifiVF -2.79% / Pareto +1.46%** | 42,384.4 ms | **44.31 ms** | **956.6×** |
| Utility Ground 1-Axis Tracker Bifacial + ASCE 7-22 Geotech | 110.88 | 159,143.3 | Pareto 163,400.0 kWh; ASCE7 embed 1.887 m | **ΔYield +2.67%** | 28,627.7 ms | **6.38 ms** | **4485.8×** |
| Grid-Connected AC Storage (PeakShaving 8760h) + IEC 60076-7 TX | 10.56 | 10,058.1 | TOU dis 2,478.1 kWh; TX hot-spot 50.16 °C | **Separate policies (see note)** | 17,497.1 ms | **44.89 ms** | **389.8×** |

## Per-Archetype Engineering & Physical Diagnostics

### C&I/Residential 3D Roof + Obstacles (module_layout)
- **Scope**: Transposition & incremental electrical mismatch via rust_shading_table (with wall; reporting linear, incremental mismatch, and total shading separately); unshaded screening yield via rust_pareto_predesign (0.01 MWh / 10 kWh quantization)
- **Rust Backend(s)**: `rust_shading_table, rust_shading_table_eval, rust_pareto_predesign`
- **PVsyst 8.1.7 (rev. 49382)**: `{"rows": 8760, "csv_sha256": "f05858353a3a65a9f3ad095a810f893487a63c894cb2a63608eb75a50cd0e9fe", "e_grid_kwh": 14218.38, "glob_inc_kwh_m2": 1534.89, "pr_pct": 87.72, "shd_elec_incremental_loss_pct": 0.0, "workflow_latency_ms": 9471.9}`
- **Rust Output**: `{"backends": ["rust_shading_table", "rust_shading_table_eval", "rust_pareto_predesign"], "shading_glob_inc_kwh_m2": 1513.35, "shading_linear_loss_pct": 8.27, "shading_incremental_elec_mismatch_pct": 0.0, "shading_total_elec_loss_pct": 8.27, "pareto_e_grid_kwh": 14220.0, "pareto_quantization_kwh": 10.0, "kernel_latency_ms": 14.34}`
- **Comparison Delta**: `{"glob_inc_pct": -1.4, "yield_pct": 0.01, "yield_within_quantization": true, "workflow_to_kernel_ratio_x": 660.5}`

### Utility Ground Fixed-Tilt Bifacial (ground_sheds)
- **Scope**: Direct self-consistent bifacial 3D view-factor (front POA, rear POA with 5% structural shading applied once / pre-mismatch matching GlobBak, E_Grid, PR) + separate Pareto fixed-tilt screening E_Grid
- **Rust Backend(s)**: `rust_bifacial_vf, rust_pareto_predesign`
- **PVsyst 8.1.7 (rev. 49382)**: `{"rows": 8760, "csv_sha256": "796e0d4e5afa28ed433a6f0601563634acbccdb93390094f713c0960c0f2e6a3", "e_grid_kwh": 152293.52, "glob_inc_kwh_m2": 1534.89, "glob_bak_kwh_m2": 92.95, "pr_pct": 89.49, "workflow_latency_ms": 42384.4}`
- **Rust Output**: `{"backends": ["rust_bifacial_vf", "rust_pareto_predesign"], "bifacial_vf_e_grid_kwh": 148047.43, "bifacial_vf_front_poa_kwh_m2": 1461.2, "bifacial_vf_rear_effective_kwh_m2": 100.4, "bifacial_vf_rear_pre_mismatch_kwh_m2": 111.56, "bifacial_vf_pr_pct": 91.38, "pareto_e_grid_kwh": 154520.0, "kernel_latency_ms": 44.31}`
- **Comparison Delta**: `{"bifacial_vf_yield_pct": -2.79, "pareto_yield_pct": 1.46, "glob_inc_pct": -4.8, "glob_bak_pre_mismatch_pct": 20.02, "bifacial_vf_pr_pp": 1.89, "workflow_to_kernel_ratio_x": 956.6}`

### Utility Ground 1-Axis Tracker Bifacial + ASCE 7-22 Geotech
- **Scope**: Pareto 1-axis backtracking tracker screening yield vs PVsyst E_Grid; ASCE 7-22 pile audit reported independently
- **Rust Backend(s)**: `rust_pareto_predesign, rust_geotech_wind`
- **PVsyst 8.1.7 (rev. 49382)**: `{"rows": 8760, "csv_sha256": "4f60e75e7ac8b3ea18be0093146c2b3a0666c193a24f8461b1efe7020c99095e", "e_grid_kwh": 159143.33, "glob_inc_kwh_m2": 1587.39, "glob_bak_kwh_m2": 68.28, "pr_pct": 90.42, "workflow_latency_ms": 28627.7}`
- **Rust Output**: `{"backends": ["rust_pareto_predesign", "rust_geotech_wind"], "pareto_e_grid_kwh": 163400.0, "asce7_max_embed_m": 1.887, "asce7_steel_tonnes": 1.234, "asce7_section_feasible": true, "kernel_latency_ms": 6.38}`
- **Comparison Delta**: `{"yield_pct": 2.67, "workflow_to_kernel_ratio_x": 4485.8}`

### Grid-Connected AC Storage (PeakShaving 8760h) + IEC 60076-7 TX
- **Scope**: Separate dispatch policies (PVsyst PeakShaving 3 kW export cap vs Rust Stage-1 TOU 1.5 kW load screening; no apples-to-apples yield delta claimed) + unit-aware IEC 60076-7 15 kVA TX thermal on real PVsyst E_Grid
- **Rust Backend(s)**: `rust_bess_stage1, rust_iec60076_7`
- **PVsyst 8.1.7 (rev. 49382)**: `{"rows": 8760, "csv_sha256": "9d5f4816c3e8f3e90c812a5b21e681b0eea0f3fa0905db7c58b38aed7f39a29a", "policy": "native_peak_shaving_3kw_export_cap", "bess_nominal_kwh": 18.432, "e_grid_kwh": 10058.08, "e_unused_curtailed_kwh": 3633.72, "e_bat_ch_dc_kwh": 1753.91, "e_bat_dis_dc_kwh": 1629.13, "effective_dc_rte_pct": 92.89, "workflow_latency_ms": 17497.1}`
- **Rust Output**: `{"backends": ["rust_bess_stage1", "rust_iec60076_7"], "policy": "stage1_tou_arbitrage_1p5kw_load", "bess_nominal_kwh": 18.432, "bess_charge_ac_kwh": 2810.07, "bess_discharge_ac_kwh": 2478.05, "self_consumption_pct": 54.34, "tx_rated_kva": 15.0, "tx_power_factor": 0.95, "tx_peak_hotspot_c": 50.16, "tx_annual_ageing_days": 0.013, "tx_thermal_compliance": true, "kernel_latency_ms": 44.89}`
- **Comparison Delta**: `{"yield_pct": null, "note": "Distinct dispatch policies & metering boundaries (DC battery-side vs AC inverter-side); use verify_top_k Stage-2 PVsystCLI verification for exact PeakShaving bankability.", "workflow_to_kernel_ratio_x": 389.8}`

## Methodology & Physical Modeling Boundaries

- **Pre-Design / Fast Surrogate Role**: Rust engines (`pareto_opt`, `shading_table`, `bifacial_vf`, `bess_stage1`) screen dozens to hundreds of candidates in milliseconds before locking finalists into full `PVsystCLI.exe` bankable runs.
- **Known Physical Differences**: PVsyst applies Perez anisotropic transposition, detailed IAM incidence losses, single-diode low-light/temperature curves, inverter DC-voltage efficiency curves, and electrochemical Li-ion thermal/voltage models; Rust pre-design surrogates use Hay/isotropic transposition and parametric DC-AC loss factors.
- **Storage Policy & Metering Separation**: Archetype 4 runs PVsyst native `PeakShaving` (hard `3.0 kW` export cap with `EUnused` curtailment, battery-side DC `EBatCh`/`EBatDis`) alongside Rust Stage-1 `tou_arbitrage` (1.5 kW site load, AC-side `battery_charge_kwh`/`battery_discharge_kwh`, exact `18.432 kWh` BTR capacity) and unit-aware IEC 60076-7 transformer thermal ageing (`15 kVA`, `PF=0.95`) on the real simulated `E_Grid`. Because the dispatch policies and metering boundaries differ intentionally, no yield delta is claimed; use `verify_top_k > 0` Stage-2 PVsystCLI verification for bankable storage.
- **Reproducibility & Provenance**: Machine-readable manifest with SHA-256 hashes of every PVsyst CSV is archived in `docs/calibration-benchmark.json`. Re-run on Windows via `python scripts/pvsyst_calibration_benchmark.py --out docs/calibration-benchmark.md --json docs/calibration-benchmark.json`.
