#!/usr/bin/env python3
"""Opt-in Windows PVsystCLI.exe empirical calibration benchmark for Rust engines (v0.43.0).

Clones a fresh isolated temporary workspace from ``DataRO\\PVsyst8.1_Data``, scopes
``PVSYST_STATE_DIR`` inside the temporary workspace, records the live CLI version and
exact per-engine backends, and compares 4 real full-year (8,760h) PVsyst simulations
against pvsyst-cli-mcp's native Rust engines on the exact meteorological series
simulated by PVsyst:

  1. 3D Roof + Obstacles (``module_layout``):
     - Rust 2D Shading Factor Table (``GlobInc`` & electrical shading loss)
     - Rust Pareto Fixed-Tilt surrogate (``Y1 E_Grid``, unshaded single-plane screening)
  2. Utility Ground Fixed-Tilt Bifacial (``ground_sheds``):
     - Rust 3D Bifacial View-Factor (``front_poa``, pre-mismatch ``rear_poa``, ``e_grid_bifacial``)
     - Rust Pareto Fixed-Tilt Bifacial surrogate (``Y1 E_Grid``)
  3. Utility Ground Single-Axis Tracker Bifacial (``ground_tracker``):
     - Rust Pareto 1-Axis Tracker surrogate (``Y1 E_Grid``)
     - Rust ASCE 7-22 wind zoning & Broms geotechnical pile audit
  4. Grid-Connected AC Storage (``PeakShaving``) + IEC 60076-7 TX Thermal:
     - PVsyst native ``PeakShaving`` (3.0 kW export cap, 2x 51.2V 180Ah = 18.432 kWh)
     - Rust Stage-1 TOU screening (separate policy, explicitly disclosed; no apples-to-oranges delta)
     - Rust IEC 60076-7 transformer thermal ageing via unit-aware ``run_tx_thermal_from_config``

Usage:
    python scripts/pvsyst_calibration_benchmark.py --out docs/calibration-benchmark.md --json docs/calibration-benchmark.json
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

DEFAULT_CLI_CANDIDATES = (
    Path(r"C:\Program Files\PVsyst8.1.7\PVsystCLI.exe"),
    Path(r"C:\Program Files\PVsyst8.1.6\PVsystCLI.exe"),
)

_LAB_BIFACIAL_PAN = """PVObject_=pvModule
  Comment=Lab 440Wp Bifacial Mono
  Version=8.1.7
  Flags=$00800000
  PVObject_Commercial=pvCommercial
    Flags=$0041
    Manufacturer=Lab
    Model=Mono 440W Bifacial
    Width=1.052
    Height=2.131
    Depth=0.035
    Weight=24.0
  End of PVObject pvCommercial
  Technol=mtSiMono
  NCelS=72
  NCelP=2
  NDiode=3
  SubModuleLayout=slTwinHalfCells
  PNom=440.0
  PNomTolLow=0.0
  PNomTolUp=3.0
  BifacialityFactor=0.800
  LargApp=1.052
  LongApp=2.131
  GRef=1000
  TRef=25
  Absorb=0.90
  ISC=11.400
  Voc=49.50
  Imp=10.760
  Vmp=40.90
  MuISC=5.50
  muVocSpec=-148.5
  muPmpReq=-0.350
  RShunt=400
  Rp_0=1600
  Rp_Exp=5.50
  RSerie=0.220
  Gamma=1.020
  muGamma=-0.0004
  VMaxIEC=1500
  VMaxUL=1500
End of PVObject pvModule
"""


def resolve_cli_path(explicit: str | None = None) -> Path | None:
    for raw in (explicit, os.environ.get("PVSYST_E2E_CLI"), os.environ.get("PVSYST_CLI")):
        if raw:
            p = Path(raw)
            if p.is_file():
                return p.resolve()
    for cand in DEFAULT_CLI_CANDIDATES:
        if cand.is_file():
            return cand.resolve()
    return None


def detect_cli_version(cli: Any) -> str:
    """Query the real PVsystCLI.exe executable via its official `version` command (raises on failure)."""
    raw = str(cli.version(allow_window_creation=False) or "").strip()
    m = re.search(r"(\d+\.\d+\.\d+(?:\s*\(?rev\.?\s*\d+\)?)?)", raw, flags=re.I)
    if not m:
        raise RuntimeError(f"Unexpected PVsystCLI version output: {raw!r}")
    return m.group(1).strip()


def _profile_ini_paths() -> list[Path]:
    paths: list[Path] = []
    try:
        from pvsyst_auto.native._winlaunch import _profile_ini

        cli_ini = _profile_ini()
        if cli_ini is not None:
            # _profile_ini() -> <LocalAppData>\PVsystCLI\8.1\Admin\PVsystCLI.ini
            ver_dir = cli_ini.parents[1].name
            local_app_data = cli_ini.parents[3]
            gui_ini = local_app_data / "PVsyst" / ver_dir / "Admin" / "PVsyst.ini"
            for p in (gui_ini, cli_ini):
                if p not in paths:
                    paths.append(p)
            return paths
    except Exception:
        pass
    local = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    return [
        local / "PVsyst" / "8.1" / "Admin" / "PVsyst.ini",
        local / "PVsystCLI" / "8.1" / "Admin" / "PVsystCLI.ini",
    ]


def _atomic_restore_bytes(path: Path, raw: bytes | None) -> None:
    """Restore an INI file atomically only if its bytes actually diverged from the snapshot."""
    current = path.read_bytes() if path.exists() else None
    if current == raw:
        return
    if raw is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".ini.restore.tmp", delete=False) as tf:
        tmp_p = Path(tf.name)
        tf.write(raw)
    try:
        os.replace(tmp_p, path)
    finally:
        tmp_p.unlink(missing_ok=True)


def _pct_delta(rust_val: float, pvsyst_val: float) -> float | None:
    if not (math.isfinite(rust_val) and math.isfinite(pvsyst_val)) or abs(pvsyst_val) < 1e-9:
        return None
    return round((rust_val - pvsyst_val) / pvsyst_val * 100.0, 2)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _setup_isolated_workspace(dataro: Path, dst_ws: Path) -> None:
    shutil.copytree(dataro, dst_ws)
    for sub in (
        "Other", "Results", "UserBatch", "UserData", "UserHourly",
        "UserHourlyParams", "UserImages", "UserOptimization", "UserRecycleBin",
        "ComposPV/Batteries", "ComposPV/Pumps", "ComposPV/PVModules",
    ):
        (dst_ws / sub).mkdir(parents=True, exist_ok=True)
    (dst_ws / "ComposPV" / "PVModules" / "Lab_440W_Bifi.PAN").write_text(_LAB_BIFACIAL_PAN, encoding="utf-8")
    for src_name, dst_name in (("_DEMO_Residential.PRJ", "DemoHouse.PRJ"), ("_DEMO_Residential.VC0", "DemoHouse.VC0")):
        txt = (dst_ws / "Projects" / src_name).read_text(encoding="utf-8-sig")
        txt = re.sub(r"NomF=Geneva/Cointrin", "NomF=Geneva_MN90.SIT", txt)
        txt = re.sub(r"Latitude=46\.2383", "Latitude=46.2400", txt)
        txt = re.sub(r"Longitude=6\.1094", "Longitude=6.1100", txt)
        txt = re.sub(r"Altitude=418\b", "Altitude=425", txt)
        if dst_name.endswith(".VC0"):
            txt = re.sub(r"FieldAzim=20\.0", "FieldAzim=0.0", txt, count=1)
            txt = re.sub(r"PVModule=Generic_Mono_300W\.PAN", "PVModule=Generic_Mono_440W_Half.PAN", txt)
            txt = re.sub(r"GInverter=Generic_7\.5kW\.OND", "GInverter=Generic_12kW_2MPPT.OND", txt)
            txt = re.sub(r"PNomAC_InMPPT=7\.50", "PNomAC_InMPPT=12.00", txt)
            txt = re.sub(r"NModSerie=15", "NModSerie=12", txt)
            txt = re.sub(r"RSCablageCh=378\.105", "RSCablageCh=0.0", txt)
            txt = re.sub(r"RSCablagePC=1\.50", "RSCablagePC=0.00", txt)
        (dst_ws / "Projects" / dst_name).write_bytes(txt.encode("utf-8-sig"))


def _read_csv_totals_strict(
    csv_path: Path,
    *,
    required_irrad: tuple[str, ...] = ("GlobInc",),
    required_energy: tuple[str, ...] = ("EArray", "E_Grid"),
    optional_energy: tuple[str, ...] = ("ShdElec", "EBatCh", "EBatDis", "EUnused"),
    optional_irrad: tuple[str, ...] = ("GlobHor", "GlobEff", "GlobBak"),
) -> dict[str, Any]:
    """Strictly validate full-year hourly coverage, declared units, and finite values before summing."""
    from pvsyst_auto.results import IRRAD_UNIT_KIND, POWER_UNIT_KIND, RegularResultCsv

    parsed = RegularResultCsv(csv_path)
    col_res = parsed.load_columnar()
    if col_res is None:
        raise RuntimeError(f"Failed to load columnar PVsyst result CSV: {csv_path}")
    tbl, dt_h = col_res
    if tbl.n_rows != 8760 or abs(dt_h - 1.0) > 1e-6 or tbl.regular_step_sec != 3600:
        raise RuntimeError(f"Expected exact 8,760-row hourly CSV (dt=1h), got rows={tbl.n_rows}, dt_h={dt_h} in {csv_path.name}")
    start_dt = datetime.fromtimestamp(int(tbl.start_sec), tz=timezone.utc)
    end_dt = datetime.fromtimestamp(int(tbl.start_sec) + (tbl.n_rows - 1) * 3600, tz=timezone.utc)
    if (start_dt.month, start_dt.day, start_dt.hour, start_dt.minute) != (1, 1, 0, 0) or (
        end_dt.month, end_dt.day, end_dt.hour, end_dt.minute
    ) != (12, 31, 23, 0):
        raise RuntimeError(
            f"Expected full calendar year Jan 01 00:00..Dec 31 23:00 in {csv_path.name}, "
            f"got {start_dt.isoformat()}..{end_dt.isoformat()}"
        )

    def _sum_col(name: str, unit_map: dict[str, tuple[float, bool]], *, required: bool) -> float | None:
        col = tbl.column(name)
        if col is None:
            if required:
                raise RuntimeError(f"Missing required column {name!r} in {csv_path.name}")
            return None
        unit = parsed.units.get(name, "")
        if unit not in unit_map:
            raise RuntimeError(f"Unrecognized unit {unit!r} for column {name!r} in {csv_path.name}")
        sc, is_p = unit_map[unit]
        tot = 0.0
        for idx, raw_v in enumerate(col):
            fv = float(raw_v)
            if not math.isfinite(fv):
                raise RuntimeError(f"Non-finite sample at row {idx} for {name!r} in {csv_path.name}")
            tot += fv
        return tot * sc * (dt_h if is_p else 1.0)

    out: dict[str, Any] = {
        "rows": int(tbl.n_rows),
        "dt_hours": float(dt_h),
        "csv_sha256": _sha256_file(csv_path),
    }
    for name in (*required_irrad, *optional_irrad):
        val = _sum_col(name, IRRAD_UNIT_KIND, required=name in required_irrad)
        if val is not None:
            out[f"{name.lower()}_kwh_m2"] = val
    for name in (*required_energy, *optional_energy):
        val = _sum_col(name, POWER_UNIT_KIND, required=name in required_energy)
        if val is not None:
            out[f"{name.lower()}_kwh"] = val
    return out


def _validate_baseline_meteo_csv(csv_path: Path) -> dict[str, Any]:
    """Validate baseline meteo CSV has exact Jan 01..Dec 31 8,760h coverage and finite weather columns."""
    from pvsyst_auto.results import RegularResultCsv

    parsed = RegularResultCsv(csv_path)
    col_res = parsed.load_columnar()
    if col_res is None:
        raise RuntimeError(f"Failed to load baseline meteo CSV: {csv_path}")
    tbl, dt_h = col_res
    if tbl.n_rows != 8760 or abs(dt_h - 1.0) > 1e-6 or tbl.regular_step_sec != 3600:
        raise RuntimeError(f"Baseline meteo CSV must have exact 8,760 hourly rows, got rows={tbl.n_rows}, dt_h={dt_h}")
    start_dt = datetime.fromtimestamp(int(tbl.start_sec), tz=timezone.utc)
    end_dt = datetime.fromtimestamp(int(tbl.start_sec) + 8759 * 3600, tz=timezone.utc)
    if (start_dt.month, start_dt.day, start_dt.hour, start_dt.minute) != (1, 1, 0, 0) or (
        end_dt.month, end_dt.day, end_dt.hour, end_dt.minute
    ) != (12, 31, 23, 0):
        raise RuntimeError(f"Baseline meteo CSV calendar bounds invalid: {start_dt.isoformat()}..{end_dt.isoformat()}")
    for col_name in ("GlobHor", "DiffHor", "T_Amb", "WindVel"):
        col = tbl.column(col_name)
        if col is None:
            raise RuntimeError(f"Baseline meteo CSV missing required column {col_name!r}")
        for idx, raw_v in enumerate(col):
            if not math.isfinite(float(raw_v)):
                raise RuntimeError(f"Non-finite meteo value at row {idx} for {col_name!r} in {csv_path.name}")
    return {"rows": int(tbl.n_rows), "csv_sha256": _sha256_file(csv_path)}


def run_calibration_benchmark(
    cli_path: Path,
    dataro_path: Path,
    *,
    allow_python_fallback: bool = False,
) -> dict[str, Any]:
    from pvsyst_auto._accel import rust_accelerator_info
    from pvsyst_auto.components.store import ComponentStore
    from pvsyst_auto.energy.system import create_grid_storage_system
    from pvsyst_auto.engineering._om_bridge import run_tx_thermal_from_config
    from pvsyst_auto.native.builtin_btr import BUILTIN_BTR_CATALOG
    from pvsyst_auto.native.cli import PVsystCLI, VAR_GROUPS, build_sfi
    from pvsyst_auto.project.variants import VariantStore
    from pvsyst_auto.scene._geotech_wind import audit_wind_foundation_geotech
    from pvsyst_auto.workflows._bifacial_vf import compute_bifacial_view_factor_3d
    from pvsyst_auto.workflows._feasibility_advanced import extract_meteo_from_sfi_csv
    from pvsyst_auto.workflows._pareto_opt import optimize_predesign_pareto
    from pvsyst_auto.workflows._preview_analytics import package_app_version
    from pvsyst_auto.workflows._shading_table import compute_shading_factor_table, evaluate_8760_from_shading_table
    from pvsyst_auto.workflows.bess_optimize import optimize_bess_sizing
    from pvsyst_auto.workflows.design import simulate_design
    from pvsyst_auto.workflows.house import run_house_task

    pkg_ver = package_app_version()
    rust_info = rust_accelerator_info()
    if not allow_python_fallback:
        if not rust_info.get("enabled"):
            raise RuntimeError("Native Rust accelerator (_core_rs) is not active; pass --allow-python-fallback to run pure-Python mode.")
        if str(rust_info.get("version") or "") != pkg_ver:
            raise RuntimeError(f"Rust extension version {rust_info.get('version')!r} does not match package version {pkg_ver!r}")

    prev_state_dir = os.environ.get("PVSYST_STATE_DIR")
    prev_builtin_env = os.environ.get("PVSYST_BUILTIN_COMPONENTS")
    snapshots: dict[Path, bytes | None] = {}
    cli_invoked = False
    cli_version = ""
    baseline_meta: dict[str, Any] = {}
    archetypes: list[dict[str, Any]] = []
    restore_errors: list[str] = []

    def _assert_rust_backends(stage: str, backends: list[str]) -> None:
        if allow_python_fallback:
            return
        for bk in backends:
            if not str(bk).startswith("rust"):
                raise RuntimeError(f"{stage} fell back to non-Rust backend {bk!r} while Rust enforcement is active")

    try:
        with tempfile.TemporaryDirectory(prefix="pvsyst_calib_") as td:
            td_path = Path(td)
            ws = td_path / "PVsyst8.1_Data"
            _setup_isolated_workspace(dataro_path, ws)
            os.environ["PVSYST_STATE_DIR"] = str(td_path / "state")
            os.environ["PVSYST_BUILTIN_COMPONENTS"] = str(dataro_path / "ComposPV")

            # Snapshot live INI files ONLY after isolated workspace setup succeeds and BEFORE any CLI execution
            snapshots = {p: (p.read_bytes() if p.exists() else None) for p in _profile_ini_paths()}
            cli = PVsystCLI(cli_path, ws)
            cli_invoked = True
            cli_version = detect_cli_version(cli)
            components = ComponentStore(ws)
            store = VariantStore(ws, components)

            # Shared baseline PV-only simulation with explicit meteo + grid_storage columns
            sfi_path = ws / "UserHourlyParams" / "calib_storage.SFI"
            met_path = ws / "Meteo" / "Geneva_MN90_SYN.MET"
            site_path = ws / "Sites" / "Geneva_MN90.SIT"
            base_csv = ws / "Results" / "calib_base_pv.csv"
            build_sfi(sfi_path, ["viGlobHor", "viDiffHor", "viT_Amb", "viWindVel", *VAR_GROUPS["grid_storage"]])
            cli.run_simulation(
                "DemoHouse.PRJ", "VC0", sfi=sfi_path, out_csv=base_csv,
                met=met_path, site=site_path,
                time_step="hour", allow_window_creation=False,
            )
            baseline_meta = _validate_baseline_meteo_csv(base_csv)
            meteo = extract_meteo_from_sfi_csv(base_csv)
            if meteo is None or len(meteo["ghi"]) != 8760:
                raise RuntimeError("Failed to extract full 8,760h meteo series from baseline PVsyst CSV")

            # ------------------------------------------------------------------
            # Archetype 1: 3D Roof + Obstacles (module_layout)
            # Separate apples-to-apples comparisons:
            #   (a) Rust 2D Shading Table GlobInc & electrical shading vs PVsyst GlobInc & ShdElec
            #   (b) Rust Pareto unshaded fixed-tilt screening Y1 E_Grid vs PVsyst E_Grid (disclosing 0.01 MWh rounding)
            # ------------------------------------------------------------------
            t_rad = math.radians(25.0)
            down, drop = 8.0 * math.cos(t_rad), 8.0 * math.sin(t_rad)
            house_spec = {
                "source_project": "DemoHouse.PRJ",
                "source_variant": "VC0",
                "new_project": "CalibRoof.PRJ",
                "variant_name": "Calib 3D Roof ML",
                "year": 1990,
                "house": {
                    "kind": "mesh",
                    "meshes": [{
                        "name": "SouthRoof",
                        "vertices": [[0.0, 0.0, 4.0], [18.0, 0.0, 4.0], [18.0, down, 4.0 + drop], [0.0, down, 4.0 + drop]],
                        "triangles": [[0, 1, 2], [0, 2, 3]],
                    }],
                },
                "layout": {
                    "tables": [{
                        "name": "SouthPortrait", "module_rows": 2, "module_columns": 12,
                        "orientation": "portrait", "row_spacing_m": 0.03, "column_spacing_m": 0.04,
                        "origin_m": [1.0, 0.5, 4.0 + 0.5 * math.tan(t_rad) + 0.15], "roof_mesh": "SouthRoof",
                    }],
                },
                "string_layout": {
                    "tables": [{
                        "name": "SouthPortrait", "subarray_id": 1,
                        "cells": [{"row": r, "col": c, "global_string": r} for r in (1, 2) for c in range(1, 13)],
                    }],
                },
                "obstacles": [
                    {"kind": "wall", "name": "FrontWall", "start_m": [0.0, -3.5, 0.0], "end_m": [16.0, -3.5, 0.0], "height_m": 2.0},
                ],
                "module_geometry": {
                    "model_name": "Mono 440 Wp Twin 144 half-cells", "nom_power_wp": 440.0,
                    "width_m": 1.052, "length_m": 2.115, "geometry_depth_m": 0.035,
                },
                "shading_mode": "module_layout",
                "report_pdf": False,
            }
            t0 = time.perf_counter()
            r1 = run_house_task(store, components, cli, request=house_spec, dry_run=False, confirm=True)
            t_pv1_ms = (time.perf_counter() - t0) * 1000.0
            csv1 = Path(r1["artifacts"]["csv"])
            tot1 = _read_csv_totals_strict(csv1, required_irrad=("GlobInc",), required_energy=("EArray", "E_Grid", "ShdElec"))
            dc1_kw = 24 * 0.440  # 10.56 kWp
            pv1_pr = (tot1["e_grid_kwh"] / (dc1_kw * tot1["globinc_kwh_m2"]) * 100.0)
            pv1_shd_elec_pct = (tot1["shdelec_kwh"] / max(1e-6, tot1["earray_kwh"] + tot1["shdelec_kwh"]) * 100.0)

            z_base = 4.0 + 0.5 * math.tan(t_rad) + 0.15
            w_arr = 12 * 1.052 + 11 * 0.04
            h_arr = 2 * 2.115 + 0.03
            quad1 = (
                (1.0, 0.5, z_base), (1.0 + w_arr, 0.5, z_base),
                (1.0 + w_arr, 0.5 + h_arr * math.cos(t_rad), z_base + h_arr * math.sin(t_rad)),
                (1.0, 0.5 + h_arr * math.cos(t_rad), z_base + h_arr * math.sin(t_rad)), 0,
            )
            wall_tris = [
                ((0.0, -3.5, 0.0), (16.0, -3.5, 0.0), (16.0, -3.5, 2.0)),
                ((0.0, -3.5, 0.0), (16.0, -3.5, 2.0), (0.0, -3.5, 2.0)),
            ]
            t_rs0 = time.perf_counter()
            shd_tbl = compute_shading_factor_table(table_quads=[quad1], obstacle_tris=wall_tris, cell_layout="half_cut", pvsyst_frame=True)
            shd_ev = evaluate_8760_from_shading_table(
                shading_table=shd_tbl, latitude_deg=46.24, tilt_deg=25.0, azimuth_deg=0.0, albedo=0.20,
                ghi_8760=meteo["ghi"], dhi_8760=meteo["dhi"],
            )
            t_shd_ms = (time.perf_counter() - t_rs0) * 1000.0

            t_par1_0 = time.perf_counter()
            par1 = optimize_predesign_pareto(
                candidates=[{"architecture": "fixed_sheds", "tilt_deg": 25.0, "gcr": 0.10, "dc_ac_ratio": dc1_kw / 12.0, "bess_hours": 0.0, "bess_power_ratio": 0.0, "capex_per_kw_dc": 900.0, "opex_per_kw_yr": 15.0}],
                latitude_deg=46.24, longitude_deg=6.11, time_zone_hours=1.0,
                usable_site_area_m2=dc1_kw / (0.20 * 0.10), module_eff=0.20, bifaciality=0.0, albedo=0.20,
                ghi=meteo["ghi"], dhi=meteo["dhi"], tamb=meteo["tamb"], wind_vel=meteo["wind_vel"],
                dc_loss_frac=0.055, inv_eff=0.975, gamma_p_per_c=-0.0035, max_dc_kw=dc1_kw,
            )
            t_par1_ms = (time.perf_counter() - t_par1_0) * 1000.0
            rs1_yield_kwh = float(par1["pareto_front"][0]["y1_export_mwh"]) * 1000.0
            rs1_glob = float(shd_ev["glob_inc_kwh_m2"])
            rs1_lin_pct = float(shd_ev["total_linear_loss_pct"])
            rs1_tot_el_pct = float(shd_ev["total_electrical_loss_pct"])
            rs1_inc_mismatch_pct = round(max(0.0, rs1_tot_el_pct - rs1_lin_pct), 2)
            rs1_backends = [shd_tbl["backend"], shd_ev["backend"], par1["backend"]]
            _assert_rust_backends("Archetype 1", rs1_backends)
            archetypes.append({
                "id": "archetype_1_roof_3d_ml",
                "name": "C&I/Residential 3D Roof + Obstacles (module_layout)",
                "dc_kwp": round(dc1_kw, 2),
                "comparison_scope": "Transposition & incremental electrical mismatch via rust_shading_table (with wall; reporting linear, incremental mismatch, and total shading separately); unshaded screening yield via rust_pareto_predesign (0.01 MWh / 10 kWh quantization)",
                "pvsyst": {
                    "rows": tot1["rows"], "csv_sha256": tot1["csv_sha256"],
                    "e_grid_kwh": round(tot1["e_grid_kwh"], 2),
                    "glob_inc_kwh_m2": round(tot1["globinc_kwh_m2"], 2),
                    "pr_pct": round(pv1_pr, 2),
                    "shd_elec_incremental_loss_pct": round(pv1_shd_elec_pct, 2),
                    "workflow_latency_ms": round(t_pv1_ms, 1),
                },
                "rust": {
                    "backends": rs1_backends,
                    "shading_glob_inc_kwh_m2": round(rs1_glob, 2),
                    "shading_linear_loss_pct": round(rs1_lin_pct, 2),
                    "shading_incremental_elec_mismatch_pct": rs1_inc_mismatch_pct,
                    "shading_total_elec_loss_pct": round(rs1_tot_el_pct, 2),
                    "pareto_e_grid_kwh": round(rs1_yield_kwh, 2),
                    "pareto_quantization_kwh": 10.0,
                    "kernel_latency_ms": round(t_shd_ms + t_par1_ms, 2),
                },
                "delta": {
                    "glob_inc_pct": _pct_delta(rs1_glob, tot1["globinc_kwh_m2"]),
                    "yield_pct": _pct_delta(rs1_yield_kwh, tot1["e_grid_kwh"]),
                    "yield_within_quantization": abs(rs1_yield_kwh - tot1["e_grid_kwh"]) <= 10.0,
                    "workflow_to_kernel_ratio_x": round(t_pv1_ms / max(0.05, t_shd_ms + t_par1_ms), 1),
                },
            })

            # ------------------------------------------------------------------
            # Archetype 2: Utility Ground Fixed-Tilt Bifacial (ground_sheds)
            # Compare rust_bifacial_vf's OWN front_poa, pre-mismatch rear_poa (ground+sky),
            # and e_grid_bifacial_kwh directly against PVsyst GlobInc, GlobBak, and E_Grid!
            # ------------------------------------------------------------------
            sheds_spec = {
                "scope": "ground_sheds",
                "new_project": "CalibShedsBifi.PRJ",
                "year": 1990, "tilt": 25.0, "azimuth": 0.0,
                "target_dc_kw": 110.0, "sizing_mode": "auto_from_components",
                "module": {"file_name": "Lab_440W_Bifi.PAN"},
                "inverter": {"file_name": "Generic_50kW.OND"},
                "weather": {"mode": "existing", "sit_name": "Geneva_MN90.SIT", "met_name": "Geneva_MN90_SYN.MET"},
                "ground_layout": {
                    "model_mode": "3d", "pitch_m": 6.5, "shed_count": 6,
                    "module_rows": 2, "module_columns": 21, "module_orientation": "portrait",
                },
                "bifacial": {
                    "enabled": True, "ground_albedo": 0.28, "height_above_ground_m": 1.8,
                    "rear_shading_factor": 0.05, "mismatch_loss_factor": 0.10,
                },
            }
            t0 = time.perf_counter()
            r2 = simulate_design(cli, store, spec=sheds_spec, dry_run=False)
            t_pv2_ms = (time.perf_counter() - t0) * 1000.0
            sim2 = (r2.get("artifacts") or {}).get("simulate") or {}
            if not sim2.get("csv"):
                raise RuntimeError(f"Archetype 2 simulate_design failed: {r2.get('status')} {r2.get('issues')}")
            csv2 = Path(sim2["csv"])
            tot2 = _read_csv_totals_strict(csv2, required_irrad=("GlobInc", "GlobBak"), required_energy=("EArray", "E_Grid"))
            dc2_kw = float((r2.get("sizing") or {}).get("installed_dc_kw") or (r2.get("preview") or {}).get("installed_dc_kw") or 110.88)
            ac2_kw = float((r2.get("sizing") or {}).get("installed_ac_kw") or 100.0)
            pv2_pr = (tot2["e_grid_kwh"] / (dc2_kw * tot2["globinc_kwh_m2"]) * 100.0)
            cw2 = 2 * 2.131 + 0.02
            gcr2 = cw2 / 6.5

            t_rs0 = time.perf_counter()
            bifi2, bifi2_bk = compute_bifacial_view_factor_3d(
                latitude_deg=46.24,
                candidates=[{
                    "tilt_deg": 25.0, "pitch_m": 6.5, "azimuth_deg": 0.0, "collector_width_m": cw2,
                    "hub_height_m": 1.8 + 0.5 * cw2 * math.sin(math.radians(25.0)),
                    "albedo": 0.28, "bifaciality": 0.80, "rear_structure_shading_frac": 0.05,
                    "rear_mismatch_frac": 0.10, "dc_kw": dc2_kw, "ac_kw": ac2_kw,
                }],
                ghi_8760=meteo["ghi"], dhi_8760=meteo["dhi"], tamb_8760=meteo["tamb"],
            )
            t_bifi2_ms = (time.perf_counter() - t_rs0) * 1000.0
            t_par2_0 = time.perf_counter()
            par2 = optimize_predesign_pareto(
                candidates=[{"architecture": "fixed_sheds", "tilt_deg": 25.0, "gcr": gcr2, "dc_ac_ratio": dc2_kw / ac2_kw, "bess_hours": 0.0, "bess_power_ratio": 0.0, "capex_per_kw_dc": 650.0, "opex_per_kw_yr": 12.0}],
                latitude_deg=46.24, longitude_deg=6.11, time_zone_hours=1.0,
                usable_site_area_m2=dc2_kw / (0.196 * gcr2), module_eff=0.196, bifaciality=0.80, albedo=0.28,
                ghi=meteo["ghi"], dhi=meteo["dhi"], tamb=meteo["tamb"], wind_vel=meteo["wind_vel"],
                dc_loss_frac=0.055, inv_eff=0.980, gamma_p_per_c=-0.0035, max_dc_kw=dc2_kw,
            )
            t_par2_ms = (time.perf_counter() - t_par2_0) * 1000.0

            b0 = bifi2[0]
            # In bifacial_mismatch.rs, rear_poa_kwh_m2 already includes (1 - struct_shd) * (1 - rear_mismatch).
            # Reversing only rear_mismatch (0.10) yields rear POA with structural shading (0.05) applied ONCE,
            # matching PVsyst GlobBak's pre-mismatch definition.
            rs2_rear_eff = float(b0["rear_eff_kwh_m2"])
            rs2_rear_pre_mism = rs2_rear_eff / (1.0 - 0.10)
            rs2_bifi_egrid = float(b0["e_grid_bifacial_kwh"])
            rs2_bifi_pr = rs2_bifi_egrid / (dc2_kw * float(b0["front_poa_kwh_m2"])) * 100.0
            rs2_par_egrid = float(par2["pareto_front"][0]["y1_export_mwh"]) * 1000.0
            rs2_backends = [bifi2_bk, par2["backend"]]
            _assert_rust_backends("Archetype 2", rs2_backends)
            archetypes.append({
                "id": "archetype_2_ground_fixed_bifacial",
                "name": "Utility Ground Fixed-Tilt Bifacial (ground_sheds)",
                "dc_kwp": round(dc2_kw, 2),
                "comparison_scope": "Direct self-consistent bifacial 3D view-factor (front POA, rear POA with 5% structural shading applied once / pre-mismatch matching GlobBak, E_Grid, PR) + separate Pareto fixed-tilt screening E_Grid",
                "pvsyst": {
                    "rows": tot2["rows"], "csv_sha256": tot2["csv_sha256"],
                    "e_grid_kwh": round(tot2["e_grid_kwh"], 2),
                    "glob_inc_kwh_m2": round(tot2["globinc_kwh_m2"], 2),
                    "glob_bak_kwh_m2": round(tot2["globbak_kwh_m2"], 2),
                    "pr_pct": round(pv2_pr, 2),
                    "workflow_latency_ms": round(t_pv2_ms, 1),
                },
                "rust": {
                    "backends": rs2_backends,
                    "bifacial_vf_e_grid_kwh": round(rs2_bifi_egrid, 2),
                    "bifacial_vf_front_poa_kwh_m2": round(float(b0["front_poa_kwh_m2"]), 2),
                    "bifacial_vf_rear_effective_kwh_m2": round(rs2_rear_eff, 2),
                    "bifacial_vf_rear_pre_mismatch_kwh_m2": round(rs2_rear_pre_mism, 2),
                    "bifacial_vf_pr_pct": round(rs2_bifi_pr, 2),
                    "pareto_e_grid_kwh": round(rs2_par_egrid, 2),
                    "kernel_latency_ms": round(t_bifi2_ms + t_par2_ms, 2),
                },
                "delta": {
                    "bifacial_vf_yield_pct": _pct_delta(rs2_bifi_egrid, tot2["e_grid_kwh"]),
                    "pareto_yield_pct": _pct_delta(rs2_par_egrid, tot2["e_grid_kwh"]),
                    "glob_inc_pct": _pct_delta(float(b0["front_poa_kwh_m2"]), tot2["globinc_kwh_m2"]),
                    "glob_bak_pre_mismatch_pct": _pct_delta(rs2_rear_pre_mism, tot2["globbak_kwh_m2"]),
                    "bifacial_vf_pr_pp": round(rs2_bifi_pr - pv2_pr, 2),
                    "workflow_to_kernel_ratio_x": round(t_pv2_ms / max(0.05, t_bifi2_ms + t_par2_ms), 1),
                },
            })

            # ------------------------------------------------------------------
            # Archetype 3: Utility Ground Single-Axis Tracker Bifacial + ASCE 7-22 Geotech
            # ------------------------------------------------------------------
            trk_spec = {
                "scope": "ground_tracker",
                "new_project": "CalibTrkBifi.PRJ",
                "year": 1990, "target_dc_kw": 110.0, "sizing_mode": "auto_from_components",
                "module": {"file_name": "Lab_440W_Bifi.PAN"},
                "inverter": {"file_name": "Generic_50kW.OND"},
                "weather": {"mode": "existing", "sit_name": "Geneva_MN90.SIT", "met_name": "Geneva_MN90_SYN.MET"},
                "ground_layout": {
                    "model_mode": "3d", "pitch_m": 6.5, "shed_count": 6,
                    "module_rows": 2, "module_columns": 21, "module_orientation": "portrait",
                    "axis_azimuth_deg": 0.0, "min_phi_deg": -55.0, "max_phi_deg": 55.0, "backtracking": True,
                },
                "bifacial": {
                    "enabled": True, "ground_albedo": 0.28, "height_above_ground_m": 1.8,
                    "rear_shading_factor": 0.05, "mismatch_loss_factor": 0.10,
                },
            }
            t0 = time.perf_counter()
            r3 = simulate_design(cli, store, spec=trk_spec, dry_run=False)
            t_pv3_ms = (time.perf_counter() - t0) * 1000.0
            sim3 = (r3.get("artifacts") or {}).get("simulate") or {}
            if not sim3.get("csv"):
                raise RuntimeError(f"Archetype 3 simulate_design failed: {r3.get('status')} {r3.get('issues')}")
            csv3 = Path(sim3["csv"])
            tot3 = _read_csv_totals_strict(csv3, required_irrad=("GlobInc", "GlobBak"), required_energy=("EArray", "E_Grid"))
            dc3_kw = float((r3.get("sizing") or {}).get("installed_dc_kw") or dc2_kw)
            ac3_kw = float((r3.get("sizing") or {}).get("installed_ac_kw") or ac2_kw)
            pv3_pr = (tot3["e_grid_kwh"] / (dc3_kw * tot3["globinc_kwh_m2"]) * 100.0)

            t_rs0 = time.perf_counter()
            par3 = optimize_predesign_pareto(
                candidates=[{"architecture": "single_axis_tracker", "tilt_deg": 0.0, "gcr": gcr2, "dc_ac_ratio": dc3_kw / ac3_kw, "bess_hours": 0.0, "bess_power_ratio": 0.0, "capex_per_kw_dc": 720.0, "opex_per_kw_yr": 14.0}],
                latitude_deg=46.24, longitude_deg=6.11, time_zone_hours=1.0,
                usable_site_area_m2=dc3_kw / (0.196 * gcr2), module_eff=0.196, bifaciality=0.80, albedo=0.28,
                ghi=meteo["ghi"], dhi=meteo["dhi"], tamb=meteo["tamb"], wind_vel=meteo["wind_vel"],
                dc_loss_frac=0.055, inv_eff=0.980, gamma_p_per_c=-0.0035, max_dc_kw=dc3_kw,
                v_stow_enter_ms=30.0, v_stow_exit_ms=25.0,
            )
            trk_tables = [
                {"x": float(i * 6.5), "y": 0.0, "z": 1.8, "width_m": 22.1, "height_m": cw2, "tilt_deg": 0.0, "azimuth_deg": 0.0, "is_tracker": True}
                for i in range(6)
            ]
            geo3 = audit_wind_foundation_geotech(
                tables=trk_tables, v_design_ms=36.0, exposure_category="C", soil_class="medium_sand",
                is_tracker=True, pile_yield_moment_knm=25.0,
            )
            t_rs3_ms = (time.perf_counter() - t_rs0) * 1000.0
            rs3_yield = float(par3["pareto_front"][0]["y1_export_mwh"]) * 1000.0
            rs3_backends = [par3["backend"], geo3["backend"]]
            _assert_rust_backends("Archetype 3", rs3_backends)
            archetypes.append({
                "id": "archetype_3_ground_tracker_bifacial_geotech",
                "name": "Utility Ground 1-Axis Tracker Bifacial + ASCE 7-22 Geotech",
                "dc_kwp": round(dc3_kw, 2),
                "comparison_scope": "Pareto 1-axis backtracking tracker screening yield vs PVsyst E_Grid; ASCE 7-22 pile audit reported independently",
                "pvsyst": {
                    "rows": tot3["rows"], "csv_sha256": tot3["csv_sha256"],
                    "e_grid_kwh": round(tot3["e_grid_kwh"], 2),
                    "glob_inc_kwh_m2": round(tot3["globinc_kwh_m2"], 2),
                    "glob_bak_kwh_m2": round(tot3["globbak_kwh_m2"], 2),
                    "pr_pct": round(pv3_pr, 2),
                    "workflow_latency_ms": round(t_pv3_ms, 1),
                },
                "rust": {
                    "backends": rs3_backends,
                    "pareto_e_grid_kwh": round(rs3_yield, 2),
                    "asce7_max_embed_m": geo3["max_embed_depth_m"],
                    "asce7_steel_tonnes": geo3["total_foundation_steel_tonnes"],
                    "asce7_section_feasible": geo3["foundation_section_feasible"],
                    "kernel_latency_ms": round(t_rs3_ms, 2),
                },
                "delta": {
                    "yield_pct": _pct_delta(rs3_yield, tot3["e_grid_kwh"]),
                    "workflow_to_kernel_ratio_x": round(t_pv3_ms / max(0.05, t_rs3_ms), 1),
                },
            })

            # ------------------------------------------------------------------
            # Archetype 4: Grid-Connected AC Storage (PeakShaving) + IEC 60076-7 TX Thermal
            # Exact BTR nominal capacity derived from Generic_LI_Module_180Ah.BTR (2 x 51.2V x 180Ah = 18.432 kWh).
            # Reported as separate dispatch policies (PVsyst PeakShaving 3 kW export cap vs Rust Stage-1 TOU screening)
            # + unit-aware IEC 60076-7 TX thermal ageing via run_tx_thermal_from_config on real csv4 (15 kVA).
            # ------------------------------------------------------------------
            btr_meta = BUILTIN_BTR_CATALOG["Generic_LI_Module_180Ah.BTR"]
            bess_nom_kwh = round(2 * float(btr_meta["energy_kwh"]), 3)  # 18.432 kWh (2 x 51.2V 180Ah)
            create_grid_storage_system(
                store, project="DemoHouse.PRJ", source_variant="VC0", new_variant="VC1",
                battery={
                    "file_name": "Generic_LI_Module_180Ah.BTR", "library": "builtin",
                    "series_count": 1, "parallel_count": 2,
                    "monthly_temperature_c": [20] * 12, "cycle_sow": 1.0, "static_sow": 1.0,
                },
                storage={
                    "strategy": "peak_shaving", "charging_strategy": "pv_above_thresh",
                    "discharging_strategy": "hour_window", "discharge_start_hour": 19, "discharge_end_hour": 6,
                    "grid_limit_kw": 3.0, "initial_soc": 0.5, "reserve_soc": 0.2,
                    "soc_min": 0.2, "soc_max": 0.95,
                    "max_charge_ac_kw": 5.0, "max_discharge_ac_kw": 5.0,
                    "charger_max_efficiency_pct": 97.0, "charger_euro_efficiency_pct": 95.0,
                    "battery_inverter_max_efficiency_pct": 97.0, "battery_inverter_euro_efficiency_pct": 95.0,
                },
                dry_run=False,
            )
            csv4 = ws / "Results" / "calib_pk_8760.csv"
            t0 = time.perf_counter()
            cli.run_simulation(
                "DemoHouse.PRJ", "VC1", sfi=sfi_path, out_csv=csv4,
                met=met_path, site=site_path,
                time_step="hour", allow_window_creation=False,
            )
            t_pv4_ms = (time.perf_counter() - t0) * 1000.0
            tot4 = _read_csv_totals_strict(
                csv4, required_irrad=("GlobInc",), required_energy=("EArray", "E_Grid", "EBatCh", "EBatDis", "EUnused"),
                optional_energy=(),
            )
            pv4_rte = (tot4["ebatdis_kwh"] / tot4["ebatch_kwh"] * 100.0) if tot4["ebatch_kwh"] > 0 else 0.0

            import pvsyst_auto.workflows.bess_optimize as _bess_opt_mod

            _orig_sweep = _bess_opt_mod.sweep_bess_batch_opt
            _observed_bess_bk: list[str] = []

            def _spy_sweep(*args: Any, **kwargs: Any):
                res = _orig_sweep(*args, **kwargs)
                _observed_bess_bk.append("rust_bess_stage1" if res is not None else "python_bess_stage1")
                return res

            t_rs0 = time.perf_counter()
            _bess_opt_mod.sweep_bess_batch_opt = _spy_sweep
            try:
                bess4 = optimize_bess_sizing(
                    workspace=ws, baseline_csv=base_csv, installed_dc_kw=dc1_kw,
                    bess_kwh_values=[bess_nom_kwh], pcs_kw_values=[5.0],
                    strategies=["tou_arbitrage"],
                    load_profile={"mode": "constant", "power_kw": 1.5},
                    tariff={
                        "mode": "tou", "currency": "USD",
                        "tou_schedule": [
                            {"name": "peak", "hours": [0, 1, 2, 3, 4, 5, 19, 20, 21, 22, 23], "import_rate": 0.22, "export_rate": 0.18},
                            {"name": "offpeak", "hours": [6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18], "import_rate": 0.08, "export_rate": 0.06},
                        ],
                    },
                    financial={"capex_per_kw": 900.0, "bess_capex_per_kwh": 220.0, "opex_per_kw_yr": 15.0, "discount_rate_pct": 7.0, "analysis_years": 20},
                    bess_params={
                        "soc_min": 0.2, "soc_max": 0.95, "initial_soc": 0.5,
                        "charge_eff": 0.95, "discharge_eff": 0.95,
                        "allow_grid_charging": False,
                    },
                    dry_run=False, confirm=True,
                )
            finally:
                _bess_opt_mod.sweep_bess_batch_opt = _orig_sweep
            tx4 = run_tx_thermal_from_config(
                {"rated_kva": 15.0, "cooling_mode": "ONAN", "power_factor": 0.95},
                sfi_csv_path=csv4,
            )
            t_rs4_ms = (time.perf_counter() - t_rs0) * 1000.0
            cand4 = next((c for c in bess4["candidates"] if float(c.get("bess_kwh", 0.0)) > 0.0), bess4["best"])
            if not _observed_bess_bk:
                raise RuntimeError("Stage-1 BESS sweep was not invoked during Archetype 4 benchmark")
            bess_bk = _observed_bess_bk[0]
            rs4_backends = [bess_bk, tx4["backend"]]
            _assert_rust_backends("Archetype 4", rs4_backends)
            archetypes.append({
                "id": "archetype_4_grid_storage_peak_shaving_and_tx",
                "name": "Grid-Connected AC Storage (PeakShaving 8760h) + IEC 60076-7 TX",
                "dc_kwp": round(dc1_kw, 2),
                "comparison_scope": "Separate dispatch policies (PVsyst PeakShaving 3 kW export cap vs Rust Stage-1 TOU 1.5 kW load screening; no apples-to-apples yield delta claimed) + unit-aware IEC 60076-7 15 kVA TX thermal on real PVsyst E_Grid",
                "pvsyst": {
                    "rows": tot4["rows"], "csv_sha256": tot4["csv_sha256"],
                    "policy": "native_peak_shaving_3kw_export_cap",
                    "bess_nominal_kwh": bess_nom_kwh,
                    "e_grid_kwh": round(tot4["e_grid_kwh"], 2),
                    "e_unused_curtailed_kwh": round(tot4["eunused_kwh"], 2),
                    "e_bat_ch_dc_kwh": round(tot4["ebatch_kwh"], 2),
                    "e_bat_dis_dc_kwh": round(tot4["ebatdis_kwh"], 2),
                    "effective_dc_rte_pct": round(pv4_rte, 2),
                    "workflow_latency_ms": round(t_pv4_ms, 1),
                },
                "rust": {
                    "backends": rs4_backends,
                    "policy": "stage1_tou_arbitrage_1p5kw_load",
                    "bess_nominal_kwh": bess_nom_kwh,
                    "bess_charge_ac_kwh": round(float(cand4.get("battery_charge_kwh", 0.0)), 2),
                    "bess_discharge_ac_kwh": round(float(cand4.get("battery_discharge_kwh", 0.0)), 2),
                    "self_consumption_pct": round(float(cand4.get("self_consumption_pct", 0.0)), 2),
                    "tx_rated_kva": 15.0,
                    "tx_power_factor": 0.95,
                    "tx_peak_hotspot_c": tx4["peak_hotspot_c"],
                    "tx_annual_ageing_days": tx4["annual_ageing_days"],
                    "tx_thermal_compliance": tx4["thermal_compliance"],
                    "kernel_latency_ms": round(t_rs4_ms, 2),
                },
                "delta": {
                    "yield_pct": None,
                    "note": "Distinct dispatch policies & metering boundaries (DC battery-side vs AC inverter-side); use verify_top_k Stage-2 PVsystCLI verification for exact PeakShaving bankability.",
                    "workflow_to_kernel_ratio_x": round(t_pv4_ms / max(0.05, t_rs4_ms), 1),
                },
            })
    finally:
        if prev_state_dir is None:
            os.environ.pop("PVSYST_STATE_DIR", None)
        else:
            os.environ["PVSYST_STATE_DIR"] = prev_state_dir
        if prev_builtin_env is None:
            os.environ.pop("PVSYST_BUILTIN_COMPONENTS", None)
        else:
            os.environ["PVSYST_BUILTIN_COMPONENTS"] = prev_builtin_env
        if cli_invoked:
            for p, raw in snapshots.items():
                try:
                    _atomic_restore_bytes(p, raw)
                except OSError as exc:
                    restore_errors.append(f"{p}: {exc}")

    if restore_errors:
        raise RuntimeError(f"Failed to restore PVsyst INI snapshot(s): {'; '.join(restore_errors)}")

    return {
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "package_version": pkg_ver,
        "rust_accelerator": rust_info,
        "pvsyst_cli_version": cli_version,
        "pvsyst_cli_name": cli_path.name,
        "python_version": platform.python_version(),
        "platform": platform.platform(),
        "weather_dataset": "Geneva_MN90.SIT / Geneva_MN90_SYN.MET (8,760h, 46.24N 6.11E)",
        "baseline_meteo": baseline_meta,
        "archetypes": archetypes,
    }


def render_calibration_markdown(report: dict[str, Any]) -> str:
    """Render deterministic Markdown calibration benchmark report from empirical JSON results."""
    pv_ver = str(report.get("pvsyst_cli_version") or "unknown")
    rs_info = report.get("rust_accelerator") or {}
    lines = [
        f"# PVsyst {pv_ver} Empirical Calibration Benchmark (`v{report['package_version']}`)",
        "",
        f"- **Generated (UTC)**: `{report['generated_at_utc']}`",
        f"- **Package / Rust Accelerator**: `pvsyst-cli-mcp {report['package_version']}` (`enabled={rs_info.get('enabled')}`, `rust_version={rs_info.get('version')}`)",
        f"- **PVsystCLI Version (detected)**: `{pv_ver}` (`{report.get('pvsyst_cli_name', 'PVsystCLI.exe')}`, isolated `DataRO\\PVsyst8.1_Data` temp clone + scoped `PVSYST_STATE_DIR`)",
        f"- **Platform / Python**: `{report['platform']}` / Python `{report['python_version']}`",
        f"- **Shared Meteo**: `{report['weather_dataset']}`",
        "- **Timing Basis**: Single-run workflow-to-kernel latency ratio (PVsyst column covers end-to-end workflow + CLI launch + simulation; Rust column covers in-process kernel execution).",
        "",
        f"## Summary Comparison (Real PVsyst {pv_ver} 8,760h vs Rust Engines)",
        "",
        f"| Archetype | DC (kWp) | PVsyst {pv_ver} `E_Grid` (kWh) | Rust Primary Output | Primary Delta | PVsyst Workflow | Rust Kernel | Workflow/Kernel Ratio |",
        "|---|---:|---:|---|---:|---:|---:|---:|",
    ]
    for a in report.get("archetypes") or []:
        pv = a["pvsyst"]
        rs = a["rust"]
        d = a["delta"]
        aid = a["id"]
        if aid == "archetype_1_roof_3d_ml":
            rs_lbl = f"GlobInc {rs['shading_glob_inc_kwh_m2']:,.1f} kWh/m²; Pareto {rs['pareto_e_grid_kwh']:,.1f} kWh (±10 kWh)"
            y_lbl = "Pareto within ±10 kWh res." if d.get("yield_within_quantization") else f"ΔYield {d['yield_pct']:+.2f}%"
            d_lbl = f"ΔGlobInc {d['glob_inc_pct']:+.2f}% / {y_lbl}"
        elif aid == "archetype_2_ground_fixed_bifacial":
            rs_lbl = f"BifiVF {rs['bifacial_vf_e_grid_kwh']:,.1f} kWh; Pareto {rs['pareto_e_grid_kwh']:,.1f} kWh"
            d_lbl = f"BifiVF {d['bifacial_vf_yield_pct']:+.2f}% / Pareto {d['pareto_yield_pct']:+.2f}%"
        elif aid == "archetype_3_ground_tracker_bifacial_geotech":
            rs_lbl = f"Pareto {rs['pareto_e_grid_kwh']:,.1f} kWh; ASCE7 embed {rs['asce7_max_embed_m']} m"
            d_lbl = f"ΔYield {d['yield_pct']:+.2f}%"
        else:
            rs_lbl = f"TOU dis {rs['bess_discharge_ac_kwh']:,.1f} kWh; TX hot-spot {rs['tx_peak_hotspot_c']} °C"
            d_lbl = "Separate policies (see note)"
        lines.append(
            f"| {a['name']} | {a['dc_kwp']} | {pv['e_grid_kwh']:,.1f} | {rs_lbl} | **{d_lbl}** | "
            f"{pv['workflow_latency_ms']:,.1f} ms | **{rs['kernel_latency_ms']:.2f} ms** | **{d['workflow_to_kernel_ratio_x']}×** |"
        )
    lines.extend([
        "",
        "## Per-Archetype Engineering & Physical Diagnostics",
        "",
    ])
    for a in report.get("archetypes") or []:
        pv, rs, d = a["pvsyst"], a["rust"], a["delta"]
        lines.append(f"### {a['name']}")
        lines.append(f"- **Scope**: {a.get('comparison_scope', '')}")
        lines.append(f"- **Rust Backend(s)**: `{', '.join(rs.get('backends') or [])}`")
        lines.append(f"- **PVsyst {pv_ver}**: `{json.dumps(pv, ensure_ascii=False)}`")
        lines.append(f"- **Rust Output**: `{json.dumps(rs, ensure_ascii=False)}`")
        lines.append(f"- **Comparison Delta**: `{json.dumps(d, ensure_ascii=False)}`")
        lines.append("")
    lines.extend([
        "## Methodology & Physical Modeling Boundaries",
        "",
        "- **Pre-Design / Fast Surrogate Role**: Rust engines (`pareto_opt`, `shading_table`, `bifacial_vf`, `bess_stage1`) screen dozens to hundreds of candidates in milliseconds before locking finalists into full `PVsystCLI.exe` bankable runs.",
        "- **Known Physical Differences**: PVsyst applies Perez anisotropic transposition, detailed IAM incidence losses, single-diode low-light/temperature curves, inverter DC-voltage efficiency curves, and electrochemical Li-ion thermal/voltage models; Rust pre-design surrogates use Hay/isotropic transposition and parametric DC-AC loss factors.",
        "- **Storage Policy & Metering Separation**: Archetype 4 runs PVsyst native `PeakShaving` (hard `3.0 kW` export cap with `EUnused` curtailment, battery-side DC `EBatCh`/`EBatDis`) alongside Rust Stage-1 `tou_arbitrage` (1.5 kW site load, AC-side `battery_charge_kwh`/`battery_discharge_kwh`, exact `18.432 kWh` BTR capacity) and unit-aware IEC 60076-7 transformer thermal ageing (`15 kVA`, `PF=0.95`) on the real simulated `E_Grid`. Because the dispatch policies and metering boundaries differ intentionally, no yield delta is claimed; use `verify_top_k > 0` Stage-2 PVsystCLI verification for bankable storage.",
        "- **Reproducibility & Provenance**: Machine-readable manifest with SHA-256 hashes of every PVsyst CSV is archived in `docs/calibration-benchmark.json`. Re-run on Windows via `python scripts/pvsyst_calibration_benchmark.py --out docs/calibration-benchmark.md --json docs/calibration-benchmark.json`.",
        "",
    ])
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run real Windows PVsystCLI empirical calibration benchmark against Rust engines.")
    parser.add_argument("--cli", help="Path to PVsystCLI.exe (auto-detected if omitted)")
    parser.add_argument("--dataro", help="Path to DataRO\\PVsyst8.1_Data (inferred from --cli if omitted)")
    parser.add_argument("--out", help="Write Markdown report to this path (e.g. docs/calibration-benchmark.md)")
    parser.add_argument("--json", dest="json_out", help="Write raw JSON manifest to this path (e.g. docs/calibration-benchmark.json)")
    parser.add_argument("--allow-python-fallback", action="store_true", help="Permit running when _core_rs is disabled")
    args = parser.parse_args(argv)

    if os.name != "nt":
        print("PVsystCLI calibration benchmark is Windows-only.", file=sys.stderr)
        return 2
    cli_path = resolve_cli_path(args.cli)
    if cli_path is None:
        print("PVsystCLI.exe not found. Pass --cli or set PVSYST_E2E_CLI.", file=sys.stderr)
        return 2
    dataro_path = Path(args.dataro) if args.dataro else (cli_path.parent / "DataRO" / "PVsyst8.1_Data")
    if not dataro_path.is_dir():
        print(f"DataRO workspace not found at {dataro_path}", file=sys.stderr)
        return 2

    report = run_calibration_benchmark(cli_path, dataro_path, allow_python_fallback=bool(args.allow_python_fallback))
    md = render_calibration_markdown(report)
    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(md, encoding="utf-8")
        print(f"Wrote Markdown calibration report to {out_p}")
    if args.json_out:
        jp = Path(args.json_out)
        jp.parent.mkdir(parents=True, exist_ok=True)
        jp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Wrote JSON calibration manifest to {jp}")
    if not args.out:
        print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
