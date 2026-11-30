"""One-command isolated real PVsystCLI smoke suite covering the 4 core workflows."""
from __future__ import annotations

import argparse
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


def _ini_paths() -> list[Path]:
    local = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    return [
        local / "PVsyst" / "8.1" / "Admin" / "PVsyst.ini",
        local / "PVsystCLI" / "8.1" / "Admin" / "PVsystCLI.ini",
    ]


def _seed_workspace(tmp_root: Path, dataro: Path) -> Path:
    ws = tmp_root / "PVsyst8.1_Data"
    for sub in (
        "ComposPV/Batteries",
        "ComposPV/Clients",
        "ComposPV/Gensets",
        "ComposPV/Inverters",
        "ComposPV/Pumps",
        "ComposPV/PVmodules",
        "ComposPV/Regulators",
        "ComposPV/RegulPmp",
        "ComposPV/Sellers",
        "DataMeas",
        "Meteo",
        "Models",
        "Other",
        "Projects",
        "Results",
        "Shadings",
        "Sites",
        "Templates",
        "UserBatch",
        "UserData",
        "UserHourly",
        "UserHourlyParams",
        "UserImages",
        "UserOptimization",
        "UserRecycleBin",
    ):
        (ws / sub).mkdir(parents=True, exist_ok=True)
    shutil.copy2(dataro / "Sites" / "Geneva_MN90.SIT", ws / "Sites" / "Geneva_MN90.SIT")
    shutil.copy2(dataro / "Meteo" / "Geneva_MN90_SYN.MET", ws / "Meteo" / "Geneva_MN90_SYN.MET")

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


def run_smoke(*, cli_path: Path, dataro_path: Path, dry_run_only: bool = False) -> dict[str, Any]:
    if str(REPO_ROOT / "src") not in sys.path:
        sys.path.insert(0, str(REPO_ROOT / "src"))

    from pvsyst_auto.components.store import ComponentStore
    from pvsyst_auto.native.cli import PVsystCLI
    from pvsyst_auto.project.variants import VariantStore
    from pvsyst_auto.workflows.design import simulate_design
    from pvsyst_auto.workflows.design_selector import compare_design_options
    from pvsyst_auto.workflows.house import run_house_task
    from pvsyst_auto.workflows.revision import run_engineering_task

    snapshots = {p: (p.read_bytes() if p.exists() else None) for p in _ini_paths()}
    started = time.monotonic()
    cases: list[dict[str, Any]] = []
    ok_statuses = ("ready", "ready_for_weather") if dry_run_only else ("completed", "needs_review")

    try:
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
                passed = status in ok_statuses and (dry_run_only or bool(res.get("native_consumption_verified", True)))
                if name == "compare_design_options" and not dry_run_only:
                    passed = status in ok_statuses and len(res.get("comparison_table") or []) >= 2
                cases.append(
                    {
                        "name": name,
                        "status": status,
                        "passed": passed,
                        "issue_count": len(issues),
                        "issues": issues[:3],
                    }
                )

            # 1a. simulate_design: fixed_unshaded_grid
            fixed_res = simulate_design(
                cli,
                store,
                spec={
                    "scope": "fixed_unshaded_grid",
                    "new_project": "SmokeFixed.PRJ",
                    "year": 1990,
                    "target_dc_kw": 100.0,
                    "tilt": 25.0,
                    "azimuth": 0.0,
                    "sizing_mode": "auto_from_components",
                    "module": {"file_name": "Smoke_440W.PAN"},
                    "inverter": {"file_name": "Smoke_50kW.OND"},
                    "weather": weather,
                },
                dry_run=dry_run_only,
            )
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
                    "architectures": ["ground_sheds", "ground_tracker", "ground_dome"],
                    "include_density_variants": False,
                    "grid_ac_limit_kw": 1000.0,
                    "financial": {"discount_rate_pct": 6.5, "project_life_years": 25},
                    "tariff": {"mode": "feed_in", "feed_in_tariff": 0.12},
                },
                dry_run=dry_run_only,
                confirm=not dry_run_only,
            )
            _record("compare_design_options", cmp_res)
    finally:
        for p, raw in snapshots.items():
            if raw is None:
                p.unlink(missing_ok=True)
            elif not p.exists() or p.read_bytes() != raw:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(raw)

    failed = [c for c in cases if not c["passed"]]
    return {
        "cli": str(cli_path),
        "dataro": str(dataro_path),
        "dry_run_only": dry_run_only,
        "elapsed_s": round(time.monotonic() - started, 2),
        "passed": not failed,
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
    for item in report["cases"]:
        print(f"  - {item['name']}: status={item['status']} passed={item['passed']} issues={item['issue_count']}")
        if not item["passed"] and item["issues"]:
            print(f"    details: {item['issues']}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
