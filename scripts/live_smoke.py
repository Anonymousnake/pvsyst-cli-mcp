"""One-command isolated real PVsystCLI smoke suite covering the 4 core workflows."""
from __future__ import annotations

import argparse
import hashlib
from importlib.metadata import version
import json
import math
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import time
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CLI = Path(r"C:\Program Files\PVsyst8.1.7\PVsystCLI.exe")
EXPECTED_CASES = (
    "simulate_design.fixed", "simulate_design.ground_tracker", "simulate_design.ground_dome",
    "run_house_task", "run_engineering_task.repower", "compare_design_options",
    "run_house_task.auto_layout", "compare_design_options.roof",
    "optimize_bess_sizing.two_cycle", "zero_template_btr_240s.grid_storage",
)
GROUND_ARCHITECTURES = ("ground_sheds", "ground_tracker", "ground_dome")
ROOF_ARCHITECTURES = ("roof_flat_tilted", "roof_flat_dome")


def _valid_csv(path: Path | str | None) -> bool:
    """Consume the entire native export, including any malformed trailing row."""
    from pvsyst_auto.native.csv_reader import iter_result_csv, result_units

    if not path:
        return False
    try:
        units = result_units(path, strict=True)
        if units.get("E_Grid") not in ("W", "Wh", "kW", "kWh", "MW", "MWh"):
            return False
        # Storage can consume all exports, so allow positive PV array production too.
        column = "EArray" if "EArray" in units else "E_Grid"
        produced = False
        for headers, row in iter_result_csv(path, strict=True):
            value = float(row[headers.index(column)])
            if not math.isfinite(value) or not math.isfinite(float(row[headers.index("E_Grid")])):
                return False
            produced |= value > 0
        return produced
    except (OSError, ValueError, TypeError, IndexError):
        return False


def _valid_pdf(path: Path | str | None) -> bool:
    if not path:
        return False
    try:
        with Path(path).open("rb") as stream:
            return stream.read(5) == b"%PDF-"
    except OSError:
        return False


def _seed_workspace(tmp_root: Path, dataro: Path) -> Path:
    from pvsyst_auto.project.paths import create_isolated_workspace
    ws = create_isolated_workspace(tmp_root)
    shutil.copy2(dataro / "Sites" / "Geneva_MN90.SIT", ws / "Sites" / "Geneva_MN90.SIT")
    shutil.copy2(dataro / "Meteo" / "Geneva_MN90_SYN.MET", ws / "Meteo" / "Geneva_MN90_SYN.MET")

    from datetime import datetime, timedelta
    from pvsyst_auto.components.single_diode import (
        synthesize_ond_from_datasheet,
        synthesize_pan_from_datasheet,
    )

    pan_mono, _ = synthesize_pan_from_datasheet(
        manufacturer="SmokeLab",
        model="Mono440",
        pnom_w=440.0,
        isc_a=11.1,
        voc_v=49.5,
        imp_a=10.5,
        vmp_v=41.9,
        width_m=1.052,
        height_m=2.115,
        vmax_iec_v=1500.0,
    )
    pan_bifi, _ = synthesize_pan_from_datasheet(
        manufacturer="SmokeLab",
        model="Bifi580",
        pnom_w=580.0,
        isc_a=14.1,
        voc_v=51.5,
        imp_a=13.4,
        vmp_v=43.3,
        width_m=1.134,
        height_m=2.278,
        vmax_iec_v=1500.0,
        bifaciality_factor=0.75,
    )
    ond_50, _ = synthesize_ond_from_datasheet(
        manufacturer="SmokeLab",
        model="Inv50K",
        pnom_ac_kw=50.0,
        vmpp_min_v=200.0,
        vmpp_max_v=1000.0,
        vabs_max_v=1100.0,
        nb_mppt=4,
        idc_max_a=160.0,
    )
    ond_100, _ = synthesize_ond_from_datasheet(
        manufacturer="SmokeLab",
        model="Inv100K",
        pnom_ac_kw=100.0,
        vmpp_min_v=200.0,
        vmpp_max_v=1000.0,
        vabs_max_v=1100.0,
        nb_mppt=6,
        idc_max_a=260.0,
    )

    for rel, txt in (
        ("ComposPV/PVmodules/Smoke_440W.PAN", pan_mono),
        ("ComposPV/PVmodules/Smoke_580W_Bifi.PAN", pan_bifi),
        ("ComposPV/Inverters/Smoke_50kW.OND", ond_50),
        ("ComposPV/Inverters/Smoke_100kW.OND", ond_100),
    ):
        (ws / rel).write_text(txt, encoding="utf-8", newline="")

    # Full-year 1990 C&I load CSV (for two-cycle BESS dispatch + Stage 2 PVsystCLI verification)
    ld_lines = ["Date;P Load", ";kW"]
    t0 = datetime(1990, 1, 1, 0, 0)
    for step in range(365 * 24):
        dt = t0 + timedelta(hours=step)
        h = dt.hour
        ld_kw = 90.0 if 18 <= h <= 21 else (75.0 if 9 <= h <= 16 else 35.0)
        ld_lines.append(f"{dt.strftime('%Y-%m-%d %H:%M')};{ld_kw:.1f}")
    (ws / "UserData" / "smoke_ci_load_1990.csv").write_bytes(("\r\n".join(ld_lines) + "\r\n").encode("utf-8"))
    return ws


def _seed_demo_house(ws: Path, dataro: Path) -> None:
    for src_name, dst_name in (
        ("_DEMO_Residential.PRJ", "DemoHouse.PRJ"),
        ("_DEMO_Residential.VC0", "DemoHouse.VC0"),
    ):
        txt = (dataro / "Projects" / src_name).read_text(encoding="utf-8-sig")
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
        (ws / "Projects" / dst_name).write_bytes(txt.encode("utf-8-sig"))


def _comparison_ok(res: dict, ws: Path, *, roof: bool, dry_run: bool) -> bool:
    expected = ROOF_ARCHITECTURES if roof else GROUND_ARCHITECTURES
    rows = res.get("candidates" if dry_run else "comparison_table") or []
    if len(rows) != len(expected) or {r.get("architecture") for r in rows} != set(expected):
        return False
    if dry_run:
        return True
    # The public table includes project names, not paths. Each freshly seeded
    # project has one annual simulation or one first-attempt house run.
    projects = {Path(r.get("project") or "").stem.casefold() for r in rows}
    if not all(projects) or len(projects) != len(expected):
        return False
    for row in rows:
        if row.get("sim_status") != "completed" or not (row.get("year1_energy_kwh") or 0) > 0:
            return False
        suffix = "_house_run01" if roof else "_annual_1990"
        stem = Path(row["project"]).stem + suffix
        if not _valid_csv(ws / "Results" / f"{stem}.csv"):
            return False
        if not roof and not _valid_pdf(ws / "Results" / f"{stem}.pdf"):
            return False
    if roof:
        report = (res.get("report") or {}).get("excel_report_path")
        return bool(report and Path(report).is_file() and Path(report).stat().st_size)
    return True


def run_smoke(*, cli_path: Path, dataro_path: Path, dry_run_only: bool = False) -> dict[str, Any]:
    if not os.getenv("PVSYST_TEST_INSTALLED") and str(REPO_ROOT / "src") not in sys.path:
        sys.path.insert(0, str(REPO_ROOT / "src"))

    import pvsyst_auto
    from pvsyst_auto._accel import require_rust_core
    from pvsyst_auto.components.store import ComponentStore
    from pvsyst_auto.energy.profiles import prepare_load_profile
    from pvsyst_auto.native.cli import PVsystCLI
    from pvsyst_auto.project.variants import VariantStore
    from pvsyst_auto.workflows.bess_optimize import optimize_bess_sizing
    from pvsyst_auto.workflows.design import simulate_design
    from pvsyst_auto.workflows.design_selector import compare_design_options
    from pvsyst_auto.workflows.house import run_house_task
    from pvsyst_auto.workflows.revision import run_engineering_task

    core = require_rust_core()
    installed = bool(os.getenv("PVSYST_TEST_INSTALLED"))
    if installed and (Path(pvsyst_auto.__file__).resolve().is_relative_to(REPO_ROOT / "src")
                      or version("pvsyst-cli-mcp") != core.__version__):
        raise RuntimeError("Release verification requires the matching installed Python and Rust distributions")
    started = time.monotonic()
    cases: list[dict[str, Any]] = []
    ok_statuses = ("ready", "ready_for_weather") if dry_run_only else ("completed",)
    fatal_warning_re = re.compile(r"\b(aborted|crashed|unclosed|corrupt)\b", re.I)

    with tempfile.TemporaryDirectory(prefix="pvsyst-live-smoke-") as td:
        ws = _seed_workspace(Path(td), dataro_path)
        cli = PVsystCLI(cli_path, ws)
        builtin_compos = dataro_path / "ComposPV"
        comp_store = ComponentStore(ws, builtin=builtin_compos if builtin_compos.is_dir() else None, lock=cli._lock)
        store = VariantStore(ws, components=comp_store, lock=cli._lock)

        weather = {"mode": "existing", "sit_name": "Geneva_MN90.SIT", "met_name": "Geneva_MN90_SYN.MET"}

        def _record(name: str, res: dict[str, Any]) -> None:
            status = res.get("status")
            issues = res.get("issues") or []
            warnings = [str(w) for w in (res.get("warnings") or ())]
            has_fatal_warn = any(fatal_warning_re.search(w) for w in warnings)
            if name == "optimize_bess_sizing.two_cycle":
                acct_ok = bool((res.get("best") or {}).get("accounting_breakdown"))
                stage = res.get("stage2_verification") or {}
                rows = stage.get("verified_comparisons") or []
                decision = res.get("recommendation") or {}
                # Native PV charging cannot verify the grid-charged two-cycle strategy.
                verified = (
                    not dry_run_only and len(rows) == 1 and stage.get("executed_count") == 1
                    and _valid_csv(ws / "Results" / (rows[0].get("csv_name") or ""))
                    and (rows[0].get("pvsyst_exact") or {}).get("year1_energy_kwh", 0) > 0
                    and rows[0].get("annual_schedule_equivalence_verified") is False
                    and "different_dispatch" in rows[0].get("exclusion_reasons", [])
                )
                passed = acct_ok and not has_fatal_warn and (
                    status in ("completed", "ready") if dry_run_only else
                    verified and stage.get("status") == status == "needs_review"
                    and decision.get("scope") == "withheld" and decision.get("selected") is None)
                cases.append(
                    {
                        "name": name, "status": status, "passed": passed, "native_verified": verified,
                        "issue_count": len(issues), "warning_count": len(warnings),
                        "issues": issues[:3], "warnings": warnings[:5],
                    }
                )
                return
            if name in ("compare_design_options", "compare_design_options.roof"):
                evidence_ok = _comparison_ok(res, ws, roof=name.endswith(".roof"), dry_run=dry_run_only)
            elif dry_run_only:
                evidence_ok = True
            else:
                artifacts = res.get("artifacts") or {}
                if name.startswith("simulate_design."):
                    simulation = artifacts.get("simulate") or {}
                    # Some fixed-plane results omit the flag; the files are mandatory either way.
                    evidence_ok = (res.get("native_consumption_verified") is not False
                                   and _valid_csv(simulation.get("csv")) and _valid_pdf(simulation.get("pdf")))
                elif name == "zero_template_btr_240s.grid_storage":
                    evidence_ok = res.get("native_consumption_verified") is True
                else:
                    evidence_ok = (res.get("native_consumption_verified") is True and _valid_csv(artifacts.get("csv"))
                                   and (name != "run_engineering_task.repower" or _valid_pdf(artifacts.get("pdf"))))
            if name == "run_engineering_task.repower" and not dry_run_only:
                metrics = res.get("metrics") or {}
                evidence_ok = evidence_ok and all(metrics.get(key, 0) > 0 for key in (
                    "ac_cable_loss_kwh", "mv_transformer_loss_kwh", "inverter_minus_grid_kwh",
                ))
            passed = status in ok_statuses and evidence_ok and not has_fatal_warn
            cases.append(
                {
                    "name": name,
                    "status": status,
                    "passed": passed,
                    "native_verified": not dry_run_only and evidence_ok,
                    "issue_count": len(issues),
                    "warning_count": len(warnings),
                    "issues": issues[:3],
                    "warnings": warnings[:5],
                }
            )

        # 1a. simulate_design: fixed_unshaded_grid
        fixed_spec = {
            "scope": "fixed_unshaded_grid", "new_project": "SmokeFixed.PRJ", "year": 1990,
            "target_dc_kw": 100.0, "tilt": 25.0, "azimuth": 0.0, "sizing_mode": "auto_from_components",
            "module": {"file_name": "Smoke_440W.PAN"}, "inverter": {"file_name": "Smoke_50kW.OND"},
            "weather": weather,
        }
        preview = simulate_design(cli, store, spec=fixed_spec, dry_run=True)
        if not dry_run_only and preview.get("design_digest"):
            fixed_spec["expected_design_digest"] = preview["design_digest"]
            stale = simulate_design(cli, store, spec={**fixed_spec, "tilt": 26.0}, dry_run=False)
            if (stale.get("status") != "blocked" or not any(i.get("field") == "expected_design_digest" for i in stale.get("issues", []))
                    or list((ws / "Projects").glob("SmokeFixed*"))):
                raise RuntimeError("Changed fixed design was not rejected before writing project files")
            fixed_res = simulate_design(cli, store, spec=fixed_spec, dry_run=False)
        else:
            fixed_res = preview
        if not preview.get("design_digest"):
            fixed_res = {**fixed_res, "status": "failed", "issues": [*fixed_res.get("issues", []), "Missing fixed design digest"]}
        _record("simulate_design.fixed", fixed_res)

        # 1b. simulate_design: ground_tracker (1x6x2x16 = 192 modules matches auto_from_components)
        trk_res = simulate_design(
            cli,
            store,
            spec={
                "scope": "ground_tracker",
                "new_project": "SmokeTracker.PRJ",
                "year": 1990,
                "target_dc_kw": 110.0,
                "sizing_mode": "auto_from_components",
                "module": {"file_name": "Smoke_580W_Bifi.PAN"},
                "inverter": {"file_name": "Smoke_50kW.OND"},
                "weather": weather,
                "ground_layout": {
                    "model_mode": "3d",
                    "pitch_m": 6.5,
                    "shed_count": 6,
                    "module_rows": 2,
                    "module_columns": 16,
                    "module_orientation": "portrait",
                    "axis_azimuth_deg": 0.0,
                    "min_phi_deg": -55.0,
                    "max_phi_deg": 55.0,
                    "backtracking": True,
                },
                "bifacial": {"enabled": True, "ground_albedo": 0.25},
            },
            dry_run=dry_run_only,
        )
        _record("simulate_design.ground_tracker", trk_res)

        # 1c. simulate_design: ground_dome (2x5x2x12 = 240 modules matches auto_from_components)
        dome_res = simulate_design(
            cli,
            store,
            spec={
                "scope": "ground_dome",
                "new_project": "SmokeDome.PRJ",
                "year": 1990,
                "target_dc_kw": 105.0,
                "tilt": 10.0,
                "azimuth": 90.0,
                "sizing_mode": "auto_from_components",
                "module": {"file_name": "Smoke_440W.PAN"},
                "inverter": {"file_name": "Smoke_50kW.OND"},
                "weather": weather,
                "ground_layout": {
                    "model_mode": "3d",
                    "pitch_m": 10.5,
                    "shed_count": 5,
                    "module_rows": 2,
                    "module_columns": 12,
                    "module_orientation": "portrait",
                },
            },
            dry_run=dry_run_only,
        )
        _record("simulate_design.ground_dome", dome_res)

        # 2. run_house_task: stage DemoHouse after clean fixed seed check, then simulate 3D house + tree + module_layout
        _seed_demo_house(ws, dataro_path)
        t = math.radians(25.0)
        down = 8.0 * math.cos(t)
        drop = 8.0 * math.sin(t)
        house_res = run_house_task(
            store,
            comp_store,
            cli,
            request={
                "source_project": "DemoHouse.PRJ",
                "source_variant": "VC0",
                "new_project": "SmokeHouse.PRJ",
                "variant_name": "Smoke ML",
                "year": 1990,
                "house": {
                    "kind": "mesh",
                    "meshes": [
                        {
                            "name": "SouthRoof",
                            "vertices": [[0.0, 0.0, 4.0], [18.0, 0.0, 4.0], [18.0, down, 4.0 + drop], [0.0, down, 4.0 + drop]],
                            "triangles": [[0, 1, 2], [0, 2, 3]],
                        }
                    ],
                },
                "layout": {
                    "tables": [
                        {
                            "name": "SouthPortrait",
                            "module_rows": 2,
                            "module_columns": 12,
                            "orientation": "portrait",
                            "row_spacing_m": 0.03,
                            "column_spacing_m": 0.04,
                            "origin_m": [1.0, 0.5, 4.0 + 0.5 * math.tan(t) + 0.15],
                            "roof_mesh": "SouthRoof",
                        }
                    ]
                },
                "string_layout": {
                    "tables": [
                        {
                            "name": "SouthPortrait",
                            "subarray_id": 1,
                            "cells": [{"row": r, "col": c, "global_string": r} for r in (1, 2) for c in range(1, 13)],
                        }
                    ]
                },
                "obstacles": [
                    {
                        "kind": "tree",
                        "name": "FrontOak",
                        "origin_m": [5.0, -7.0, 0.0],
                        "top_height_m": 10.0,
                        "middle_height_m": 7.5,
                        "bottom_height_m": 3.0,
                        "trunk_height_m": 2.0,
                        "crown_diameter_m": 5.0,
                        "trunk_diameter_m": 0.5,
                    }
                ],
                "module_geometry": {
                    "model_name": "Mono 440 Wp Twin 144 half-cells",
                    "nom_power_wp": 440.0,
                    "width_m": 1.052,
                    "length_m": 2.115,
                    "geometry_depth_m": 0.035,
                },
                "shading_mode": "module_layout",
                "report_pdf": False,
            },
            dry_run=dry_run_only,
            confirm=True,
        )
        _record("run_house_task", house_res)

        # 3. run_engineering_task: brownfield repowering against SmokeFixed.PRJ (or DemoHouse fallback in dry-run)
        repower_source = "SmokeFixed.PRJ" if not dry_run_only else "DemoHouse.PRJ"
        eng_res = run_engineering_task(
            cli,
            store,
            source_project=repower_source,
            source_variant="VC0",
            new_project="SmokeRepower.PRJ",
            new_variant="VC1",
            objective="Repower to 580W bifacial module + 100kW inverter with MV transformer",
            year=1990,
            nominal_dc_power_kw=100.0,
            power_source="Declared smoke baseline",
            changes={
                "components": {"pan_name": "Smoke_580W_Bifi.PAN", "ond_name": "Smoke_100kW.OND"},
                "auto_resize": {"target_dc_kw": 120.0},
                "ac_cabling": {"length_m": 60.0, "metal": "Copper", "section": "ISO60228_50"},
                "transformers": {"mv": {"count": 1, "output_voltage_kv": 20.0, "iron_loss_frac": 0.001, "copper_loss_frac": 0.01}},
            },
            compare_with_baseline=not dry_run_only,
            dry_run=dry_run_only,
        )
        _record("run_engineering_task.repower", eng_res)

        # 4. compare_design_options: multi-architecture selector on site polygon
        cmp_res = compare_design_options(
            cli,
            store,
            spec={
                "project_prefix": "SmokeCmp",
                "site": {"site_polygon": [[0, 0], [120, 0], [120, 80], [0, 80]], "setback_m": 2.0, "latitude_deg": 46.2},
                "year": 1990,
                "module": {"file_name": "Smoke_440W.PAN"},
                "inverter": {"file_name": "Smoke_50kW.OND"},
                "weather": weather,
                "architectures": list(GROUND_ARCHITECTURES),
                "include_density_variants": False,
                "grid_ac_limit_kw": 1000.0,
                "financial": {"discount_rate_pct": 6.5, "project_life_years": 25},
                "tariff": {"mode": "feed_in", "feed_in_tariff": 0.12},
            },
            dry_run=dry_run_only,
            confirm=not dry_run_only,
        )
        _record("compare_design_options", cmp_res)

        # 5. run_house_task.auto_layout: parametric flat rooftop with parapet + obstacle avoidance
        auto_house_res = run_house_task(
            store,
            comp_store,
            cli,
            request={
                "site_name": "Geneva_MN90.SIT",
                "met_name": "Geneva_MN90_SYN.MET",
                "pan_name": "Smoke_440W.PAN",
                "ond_name": "Smoke_50kW.OND",
                "new_project": "SmokeAutoRoof.PRJ",
                "variant_name": "Auto Tilt",
                "year": 1990,
                "auto_layout": {
                    "mode": "roof_flat_tilted",
                    "roof": {
                        "length_m": 32.0,
                        "width_m": 22.0,
                        "eave_height_m": 6.0,
                        "parapet_height_m": 0.6,
                        "obstacles": [{"kind": "box", "center": [10.0, 8.0], "length_m": 2.5, "width_m": 2.0, "height_m": 1.2}],
                    },
                    "tilt_deg": 15.0,
                    "pitch_m": 2.6,
                    "modules_per_string": 12,
                },
                "report_pdf": False,
            },
            dry_run=dry_run_only,
            confirm=not dry_run_only,
        )
        _record("run_house_task.auto_layout", auto_house_res)

        # 6. compare_design_options.roof: tilted vs EW dome + live-formula Excel financial workbook
        roof_cmp_res = compare_design_options(
            cli,
            store,
            spec={
                "project_prefix": "SmokeRoofCmp",
                "site": {
                    "site_dimensions_m": {"length_m": 45.0, "width_m": 30.0},
                    "setback_m": 1.0,
                    "eave_height_m": 7.5,
                    "parapet_height_m": 0.7,
                    "latitude_deg": 46.2,
                },
                "year": 1990,
                "module": {"file_name": "Smoke_440W.PAN"},
                "inverter": {"file_name": "Smoke_50kW.OND"},
                "weather": weather,
                "architectures": list(ROOF_ARCHITECTURES),
                "include_density_variants": False,
                "financial": {"discount_rate_pct": 6.0, "project_life_years": 25},
                "tariff": {"mode": "feed_in", "feed_in_tariff": 0.45},
                "report": {
                    "output_name": "SmokeRoofCmp.html",
                    "excel_output_name": "SmokeRoofCmp.xlsx",
                    "language": "zh",
                },
            },
            dry_run=dry_run_only,
            confirm=not dry_run_only,
        )
        _record("compare_design_options.roof", roof_cmp_res)

        # 7. optimize_bess_sizing.two_cycle: 8760 load manifest + two-cycle TOU + Stage 2 PV-only CLI check
        sit_txt = (ws / "Sites" / "Geneva_MN90.SIT").read_text(encoding="utf-8", errors="ignore")
        tz_match = re.search(r"TimeZone=([+-]?\d+(?:\.\d+)?)", sit_txt)
        utc_off = int(round(float(tz_match.group(1)))) if tz_match else 1
        load_prep = prepare_load_profile(
            cli,
            csv_name="smoke_ci_load_1990.csv",
            year=1990,
            output_name="smoke_ci_load_1990.csv",
            utc_offset_hours=utc_off,
            time_basis="local_standard_interval_start",
            date_format="iso",
            date_column="Date",
            load_column="P Load",
            dry_run=False,
        )
        load_manifest = Path(load_prep["artifacts"]["manifest"]).name
        if not dry_run_only:
            fixed_csv_name = Path(fixed_res["artifacts"]["simulate"]["csv"]).name
        else:
            from datetime import datetime, timedelta
            dummy_lines = ["Project;SmokeFixed.PRJ", "Simulation variant;VC0", "date;E_Grid", ";kW"]
            d0 = datetime(1990, 1, 1, 0, 0)
            for s_i in range(365 * 24):
                dt = d0 + timedelta(hours=s_i)
                h = dt.hour
                pv = max(0.0, 80.0 * (1.0 - abs(h - 12.5) / 5.0)) if 8 <= h <= 17 else 0.0
                dummy_lines.append(f"{dt.strftime('%d/%m/%y %H:%M')};{pv:.3f}")
            (ws / "Results" / "SmokeFixed_VC0.csv").write_text("\n".join(dummy_lines) + "\n", encoding="utf-8")
            fixed_csv_name = "SmokeFixed_VC0.csv"
        bess_res = optimize_bess_sizing(
            workspace=ws,
            cli=cli,
            store=store,
            baseline_csv=fixed_csv_name,
            installed_dc_kw=100.0,
            bess_kwh_values=[120.0, 200.0],
            pcs_kw_values=[50.0],
            strategies=["tou_peak_shaving"],
            load_profile={"mode": "hourly_csv", "load_manifest_name": load_manifest},
            tariff={
                "mode": "tou",
                "import_tariff": 0.65,
                "feed_in_tariff": 0.25,
                "tou_schedule": [
                    {"name": "night_valley", "hours": [0, 1, 2, 3, 4, 5, 6], "import_rate": 0.25, "export_rate": 0.20},
                    {"name": "morning_peak", "hours": [9, 10, 11], "import_rate": 1.15, "export_rate": 0.20},
                    {"name": "midday_valley", "hours": [12, 13], "import_rate": 0.30, "export_rate": 0.20},
                    {"name": "evening_peak", "hours": [18, 19, 20, 21], "import_rate": 1.35, "export_rate": 0.20},
                ],
                "demand_charge": {"billing_mode": "demand", "demand_rate_per_kw_month": 38.0},
            },
            financial={"fixed_capex": 120000.0, "battery_capex_per_kwh": 900.0, "discount_rate_pct": 6.0},
            bess_params={"cycles_per_day": 2, "allow_grid_charging": True, "demand_reserve_soc": 0.25, "max_daily_cycles": 2.0},
            verify_top_k=0 if dry_run_only else 1,
            verify_config=None if dry_run_only else {
                "project": "SmokeFixed.PRJ",
                "source_variant": "VC0",
                "battery_file_name": "Generic_LI_Module_180Ah.BTR",
                "battery_library": "builtin",
                "battery_unit_kwh": 8.64,
                "load_manifest_name": load_manifest,
            },
            dry_run=dry_run_only,
            confirm=not dry_run_only,
        )
        _record("optimize_bess_sizing.two_cycle", bess_res)

        # Case 6: Zero-template HV 768V / 240S .BTR -> PVsystCLI grid storage e2e
        from pvsyst_auto.components.single_diode import synthesize_btr_from_datasheet
        from pvsyst_auto.energy.system import create_grid_storage_system

        btr_txt, _ = synthesize_btr_from_datasheet(
            manufacturer="SmokeLab", model="HV240S_150kWh", chemistry="LFP",
            nominal_voltage_v=768.0, n_cells_s=240, energy_kwh=150.0,
        )
        (ws / "ComposPV" / "Batteries" / "Smoke_LFP_240S.BTR").write_text(btr_txt, encoding="utf-8", newline="")
        btr_source = "SmokeFixed.PRJ" if not dry_run_only else "DemoHouse.PRJ"
        btr_sys = create_grid_storage_system(
            store, project=btr_source, source_variant="VC0", new_variant="VC9",
            battery={
                "file_name": "Smoke_LFP_240S.BTR", "library": "workspace",
                "series_count": 1, "parallel_count": 1, "monthly_temperature_c": [20.0] * 12,
                "cycle_sow": 0.8, "static_sow": 0.8,
            },
            storage={
                "strategy": "peak_shaving", "grid_limit_kw": 70.0,
                "soc_min": 0.2, "soc_max": 0.9, "initial_soc": 0.5, "reserve_soc": 0.2,
                "max_charge_ac_kw": 65.0, "max_discharge_ac_kw": 65.0,
                "charger_max_efficiency_pct": 96.0, "charger_euro_efficiency_pct": 95.0,
                "battery_inverter_max_efficiency_pct": 96.0, "battery_inverter_euro_efficiency_pct": 95.0,
            },
            dry_run=dry_run_only,
        )
        if not dry_run_only and btr_sys.get("status") == "created":
            pdf_out = ws / "Results" / "smoke_btr240s.pdf"
            try:
                sim_btr = cli.run_simulation(btr_source, "VC9", report_pdf=str(pdf_out), log_level=3)
                ok_sim = _valid_pdf(pdf_out) and not sim_btr.get("error")
                raw_diag = sim_btr.get("diagnostics")
                diag_list = [raw_diag[:400]] if isinstance(raw_diag, str) and raw_diag.strip() else [str(d) for d in (raw_diag or ())[:3]]
            except Exception as exc:
                ok_sim = False
                diag_list = [str(exc)[:400]]
            btr_sys = {
                **btr_sys,
                "status": "completed" if ok_sim else "failed",
                "native_consumption_verified": ok_sim,
                "issues": [] if ok_sim else diag_list,
            }
        _record("zero_template_btr_240s.grid_storage", btr_sys)

    failed = [c for c in cases if not c["passed"]]
    inventory_ok = sorted(c["name"] for c in cases) == sorted(EXPECTED_CASES)
    return {
        "cli": str(cli_path),
        "cli_sha256": hashlib.sha256(cli_path.read_bytes()).hexdigest(),
        "runtime_version": core.__version__,
        "installed_package": installed,
        "workspace_protection": cli.queue.protection,
        "queue_timeout_s": cli.queue.timeout,
        "dataro": str(dataro_path),
        "dry_run_only": dry_run_only,
        "elapsed_s": round(time.monotonic() - started, 2),
        "passed": inventory_ok and not failed,
        "inventory_ok": inventory_ok,
        "expected_cases": list(EXPECTED_CASES),
        "total": len(cases),
        "passed_count": len(cases) - len(failed),
        "cases": cases,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", type=Path, default=Path(os.environ.get("PVSYST_CLI") or os.environ.get("PVSYST_E2E_CLI") or DEFAULT_CLI))
    parser.add_argument("--dataro", type=Path, default=None)
    parser.add_argument("--dry-run-only", action="store_true")
    parser.add_argument("--report", type=Path, default=None)
    args = parser.parse_args(argv)

    cli_path = args.cli.resolve()
    if not cli_path.is_file():
        print(f"ERROR: PVsystCLI.exe not found at {cli_path}", file=sys.stderr)
        return 2
    dataro_path = (args.dataro or (cli_path.parent / "DataRO" / "PVsyst8.1_Data")).resolve()
    if not dataro_path.is_dir():
        print(f"ERROR: DataRO library not found at {dataro_path}", file=sys.stderr)
        return 2

    report = run_smoke(cli_path=cli_path, dataro_path=dataro_path, dry_run_only=args.dry_run_only)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(
        f"[live_smoke] dry_run_only={report['dry_run_only']} "
        f"passed={report['passed_count']}/{report['total']} elapsed={report['elapsed_s']}s"
    )
    if not report["inventory_ok"]:
        print("ERROR: smoke case inventory mismatch; expected exactly:", report["expected_cases"])
    for item in report["cases"]:
        print(f"  - {item['name']}: status={item['status']} passed={item['passed']} issues={item['issue_count']}")
        if not item["passed"] and item["issues"]:
            print(f"    details: {item['issues']}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
