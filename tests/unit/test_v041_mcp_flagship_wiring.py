"""Unit & MCP integration tests for v0.41.0: Flagship MCP Tool Fusion (Pareto/TMY, Delivery Audits, O&M Bridge)."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import json
import math
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import zipfile

import openpyxl

from pvsyst_auto.api.context import create_mcp_server
from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.engineering._om_bridge import enrich_diagnostics_with_om
from pvsyst_auto.engineering.diagnostics import diagnose_simulation_csv
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.workflows.optimize import run_feasibility_study
from pvsyst_auto.workflows.revision import export_engineering_delivery


def _write_synthetic_sfi_csv(path: Path, *, peak_kw: float = 950.0, hours: int = 8760) -> None:
    """Write a clean PVsyst-format hourly SFI CSV with GlobHor, DiffHor, T_Amb, E_Grid, PR."""
    lines = [
        "PVsyst V8.1.7; Simulation results",
        "Project; SyntheticTest",
        "Variant; VC0",
        "date;GlobHor;DiffHor;GlobInc;T_Amb;WindVel;EArray;EOutInv;E_Grid;PR",
        ";W/m2;W/m2;W/m2;deg C;m/s;kW;kW;kW;ratio",
    ]
    start = datetime(2025, 1, 1, 0, 0)
    for h in range(hours):
        dt = start + timedelta(hours=h)
        hod = h % 24
        doy = h // 24
        season = 0.78 + 0.22 * math.sin(2.0 * math.pi * (doy - 80) / 365.0)
        if 6 <= hod <= 18:
            elev = math.sin(math.pi * (hod - 6) / 12.0)
            ghi = 900.0 * season * elev
            dhi = 0.22 * ghi
            poa = ghi * 1.06
            p_ac = peak_kw * (poa / 1000.0) * 0.84
            pr = 0.84
        else:
            ghi = dhi = poa = p_ac = pr = 0.0
        tamb = 18.0 + 10.0 * season + 5.0 * math.sin(2.0 * math.pi * (hod - 9) / 24.0)
        lines.append(
            f"{dt.strftime('%d/%m/%y %H:%M')};{ghi:.2f};{dhi:.2f};{poa:.2f};{tamb:.2f};3.20;{p_ac*1.02:.2f};{p_ac:.2f};{p_ac:.2f};{pr:.4f}"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_scada_csv(path: Path, *, days: int = 15) -> None:
    """Write a workspace-bounded 2-inverter SCADA CSV with a clear string derate on INV_B."""
    lines = ["Timestamp,POA,T_Amb,INV_A,INV_B"]
    start = datetime(2025, 6, 1, 0, 0)
    for h in range(days * 24):
        dt = start + timedelta(hours=h)
        hod = h % 24
        if 6 <= hod <= 18:
            poa = 850.0 * math.sin(math.pi * (hod - 6) / 12.0)
            tamb = 22.0 + 8.0 * math.sin(math.pi * (hod - 6) / 12.0)
            pa = min(100.0, 110.0 * (poa / 1000.0) * 0.86)
            pb = pa * 0.72  # 28% string fault derate
        else:
            poa, tamb, pa, pb = 0.0, 18.0, 0.0, 0.0
        lines.append(f"{dt.strftime('%Y-%m-%d %H:%M')},{poa:.2f},{tamb:.2f},{pa:.2f},{pb:.2f}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class _StubCli:
    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace


class TestV041McpFlagshipWiring(unittest.TestCase):
    def test_mcp_schema_budget_zero_new_default_tools(self) -> None:
        tools = asyncio.run(create_mcp_server().list_tools())
        self.assertEqual(len(tools), 39)
        raw = json.dumps([t.model_dump() for t in tools], ensure_ascii=False).encode("utf-8")
        self.assertLessEqual(len(raw), 410_000)
        by_name = {t.name: (getattr(t, "input_schema", None) or t.model_dump().get("inputSchema") or {}) for t in tools}
        # Verify new optional fields exist on the 3 flagship tools
        feas_schema = json.dumps(by_name["pvsyst_run_feasibility_study"])
        self.assertIn("pareto", feas_schema)
        self.assertIn("tmy_synthesis", feas_schema)
        deliv_props = by_name["pvsyst_export_engineering_delivery"]["properties"]
        self.assertIn("engineering_audits", deliv_props)
        diag_props = by_name["pvsyst_diagnose_results"]["properties"]
        self.assertIn("scada_audit", diag_props)
        self.assertIn("tx_thermal", diag_props)

    def test_diagnose_results_om_bridge_tx_and_scada_parity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            sfi = ws / "Results" / "plant_sfi.csv"
            scada = ws / "UserData" / "site_scada.csv"
            _write_synthetic_sfi_csv(sfi, peak_kw=950.0, hours=720)
            _write_scada_csv(scada, days=15)

            # Reject path traversal on scada_audit.csv_name
            base_diag = diagnose_simulation_csv(sfi)
            with self.assertRaises(ValueError):
                enrich_diagnostics_with_om(
                    dict(base_diag), csv_path=sfi, workspace=ws,
                    scada_audit={"csv_name": "../outside.csv", "inv_rated_dc_kw": 110.0, "inv_rated_ac_kw": 100.0},
                )

            out_by_mode: dict[str, dict] = {}
            for dis in ("0", "1"):
                with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": dis}):
                    d = diagnose_simulation_csv(sfi)
                    # Undersized 300 kVA transformer on ~474 kVA winter peak (>1.5 pu) triggers thermal/current non-compliance!
                    enriched = enrich_diagnostics_with_om(
                        d,
                        csv_path=sfi,
                        workspace=ws,
                        tx_thermal={"rated_kva": 300.0, "cooling_mode": "ONAN"},
                        scada_audit={"csv_name": "site_scada.csv", "inv_rated_dc_kw": 110.0, "inv_rated_ac_kw": 100.0},
                    )
                    out_by_mode[dis] = enriched

            self.assertEqual(out_by_mode["0"]["transformer_thermal"]["peak_hotspot_c"], out_by_mode["1"]["transformer_thermal"]["peak_hotspot_c"])
            self.assertEqual(out_by_mode["0"]["scada_diagnostics"]["fault_summary"], out_by_mode["1"]["scada_diagnostics"]["fault_summary"])
            self.assertFalse(out_by_mode["0"]["transformer_thermal"]["thermal_compliance"])
            codes = {f["code"] for f in out_by_mode["0"]["findings"]}
            self.assertIn("TRANSFORMER_THERMAL_NONCOMPLIANT", codes)
            self.assertIn("SCADA_FLEET_FAULTS_DETECTED", codes)
            self.assertTrue(out_by_mode["0"]["needs_review"])

    def test_feasibility_study_pareto_dry_run_and_execute_with_excel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            sfi = ws / "Results" / "base_plant.csv"
            _write_synthetic_sfi_csv(sfi, peak_kw=1000.0, hours=8760)
            cli = _StubCli(ws)
            store = VariantStore(ws, ComponentStore(ws))

            spec = {
                "study_name": "DemoPareto",
                "existing_csv": "base_plant.csv",
                "installed_dc_kw": 1200.0,
                "financial": {"capex_total": 650_000.0, "opex_annual": 12_000.0, "analysis_years": 25, "discount_rate_pct": 7.0},
                "tariff": {"mode": "feed_in", "feed_in_tariff": 0.11},
                "pareto": {
                    "latitude_deg": 35.0,
                    "usable_site_area_m2": 18_000.0,
                    "architectures": ["fixed_sheds", "tracker"],
                    "gcr_values": [0.35, 0.45],
                    "dc_ac_ratios": [1.20],
                    "bess_hours_values": [0.0, 2.0],
                },
                "report": {
                    "output_name": "pareto_feas.html",
                    "excel_output_name": "pareto_feas.xlsx",
                    "overwrite": True,
                },
            }

            # dry_run must plan without writing files
            plan = run_feasibility_study(cli, store, spec=spec, dry_run=True, confirm=False)
            self.assertEqual(plan["pareto_optimization"]["status"], "planned")
            self.assertEqual(plan["pareto_optimization"]["candidate_count"], 8)
            self.assertFalse((ws / "Results" / "pareto_feas.xlsx").exists())

            # Live execute computes Pareto front and injects Pareto_Front sheet into Excel
            res = run_feasibility_study(cli, store, spec=spec, dry_run=False, confirm=True)
            self.assertIn("pareto_optimization", res)
            self.assertEqual(res["pareto_optimization"]["evaluated_count"], 8)
            self.assertGreaterEqual(res["pareto_optimization"]["pareto_front_count"], 1)
            xlsx_p = ws / "Results" / "pareto_feas.xlsx"
            self.assertTrue(xlsx_p.is_file())
            wb = openpyxl.load_workbook(xlsx_p)
            self.assertIn("Pareto_Front", wb.sheetnames)
            wb.close()

    def test_export_engineering_delivery_with_preconstruction_audits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "Projects").mkdir(parents=True)
            (ws / "Results").mkdir(parents=True)
            prj = ws / "Projects" / "DemoProj.PRJ"
            vc0 = ws / "Projects" / "DemoProj.VC0"
            prj.write_text("PVObject_=pvProjet\n  Comment=Demo\nEnd of PVObject pvProjet\n", encoding="utf-8")
            vc0.write_text("PVObject_=pvCommercial\n  Comment=DemoVC0\nEnd of PVObject pvCommercial\n", encoding="utf-8")
            sfi = ws / "Results" / "DemoProj_VC0.csv"
            pdf = ws / "Results" / "DemoProj_VC0.pdf"
            _write_synthetic_sfi_csv(sfi, peak_kw=850.0, hours=168)
            pdf.write_bytes(b"%PDF-1.4\n")

            store = VariantStore(ws, ComponentStore(ws))
            saved_state = {"site": "Demo", "subarrays": []}
            manifest = {
                "operation": "engineering_run",
                "status": "completed",
                "stage": "completed",
                "working_project": "DemoProj.PRJ",
                "working_variant": "VC0",
                "native_consumption_verified": True,
                "artifacts": {"csv": str(sfi), "pdf": str(pdf)},
                "input_handoff": {
                    "status": "verified",
                    "project": "DemoProj.PRJ",
                    "variant": "VC0",
                    "declarations": {},
                    "saved": saved_state,
                    "external_dependencies": [],
                },
            }

            nx = ny = 20
            z_grid = [15.0 + 0.1 * y + 0.2 * abs(x - 10) for y in range(ny) for x in range(nx)]
            tables = [
                {"id": 1, "x": 50.0, "y": 50.0, "width_m": 12.0, "length_m": 4.2, "tilt_deg": 22.0, "azimuth_deg": 0.0, "n_piles": 4},
                {"id": 2, "x": 66.0, "y": 50.0, "width_m": 12.0, "length_m": 4.2, "tilt_deg": 22.0, "azimuth_deg": 0.0, "n_piles": 4},
            ]
            audits = {
                "tables": tables,
                "geotech_wind": {"v_design_ms": 42.0, "pile_yield_moment_knm": 65.0},
                "hydrology": {"z_grid": z_grid, "nx": nx, "ny": ny, "cell_size_m": 10.0, "asset_points": [((50.0, 50.0), 1)]},
                "clash_audit": {"table_quads": [((44.0, 48.0), (56.0, 48.0), (56.0, 52.0), (44.0, 52.0), 1), ((54.0, 48.0), (66.0, 48.0), (66.0, 52.0), (54.0, 52.0), 2)]},
                "mv_powerflow": {"edges": [(0, 1, 0.1, 0.1, 0.0, 300.0)], "bus_rated_kw": [0.0, 1000.0], "hourly_pu_p": [1.0]},
                "tx_thermal": {"rated_kva": 1250.0, "cooling_mode": "ONAN"},
            }

            with (
                mock.patch("pvsyst_auto.workflows.revision.load_engineering_run", return_value=manifest),
                mock.patch("pvsyst_auto.workflows.revision.build_project_handoff", return_value={"status": "verified", "saved": saved_state}),
            ):
                dry = export_engineering_delivery(
                    store, manifest_name="run_manifest.json", output_name="pkg_v041.zip",
                    dry_run=True, engineering_audits=audits,
                )
                self.assertEqual(dry["status"], "ready")
                self.assertEqual(dry["engineering_audits"]["status"], "planned")
                self.assertIn("audits/preconstruction_audits.xlsx", dry["included_files"])
                self.assertIn("audits/layout_with_audits.dxf", dry["included_files"])

                exp = export_engineering_delivery(
                    store, manifest_name="run_manifest.json", output_name="pkg_v041.zip",
                    dry_run=False, engineering_audits=audits,
                )
                self.assertEqual(exp["status"], "exported")
            zip_p = ws / "Results" / "pkg_v041.zip"
            self.assertTrue(zip_p.is_file())
            with zipfile.ZipFile(zip_p, "r") as zf:
                names = set(zf.namelist())
                self.assertIn("audits/audit_summary.json", names)
                self.assertIn("audits/preconstruction_audits.xlsx", names)
                self.assertIn("audits/layout_with_audits.dxf", names)
                summary_md = zf.read("summary.md").decode("utf-8")
                self.assertIn("Pre-Construction & O&M Audits", summary_md)
                dxf_txt = zf.read("audits/layout_with_audits.dxf").decode("ascii")
                self.assertIn("PV_CLASH", dxf_txt)
                self.assertIn("PV_WIND_ZONES", dxf_txt)
                # Inspect Excel sheets inside ZIP
                xlsx_out = ws / "Results" / "_check.xlsx"
                xlsx_out.write_bytes(zf.read("audits/preconstruction_audits.xlsx"))
                wb = openpyxl.load_workbook(xlsx_out)
                self.assertIn("MV_PowerFlow_SC", wb.sheetnames)
                self.assertIn("Civil_Hydro_Geotech", wb.sheetnames)
                self.assertIn("SCADA_TX_Audit", wb.sheetnames)
                wb.close()
            # P1 #5: Failed GA clash audit must propagate review_required=True on the exported package
            self.assertTrue(exp["review_required"])
            self.assertTrue(exp["engineering_audits"]["review_required"])
            self.assertTrue(any("clash" in r.lower() for r in exp["engineering_audits"]["review_reasons"]))

            # P2 #8: Incomplete precomputed audit payload must be rejected
            with mock.patch("pvsyst_auto.workflows.revision.load_engineering_run", return_value=manifest), mock.patch(
                "pvsyst_auto.workflows.revision.build_project_handoff", return_value={"status": "verified", "saved": saved_state}
            ):
                bad = export_engineering_delivery(
                    store, manifest_name="run_manifest.json", output_name="pkg_bad.zip",
                    dry_run=True, engineering_audits={"mv_powerflow": {"backend": "rust_mv"}},
                )
                self.assertEqual(bad["status"], "blocked")

    def test_r1_regressions_gate_subhourly_import_and_cadence(self) -> None:
        from pvsyst_auto.engineering._om_bridge import extract_hourly_load_and_tamb_from_sfi, run_scada_audit_from_config
        from pvsyst_auto.engineering.verification_gate import evaluate_verification_gate
        from pvsyst_auto.workflows._feasibility_advanced import extract_meteo_from_sfi_csv

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            # P1 #2: Overloaded transformer must trigger RED verification_gate
            sfi = ws / "Results" / "red_tx.csv"
            _write_synthetic_sfi_csv(sfi, peak_kw=950.0, hours=720)
            d_tx = enrich_diagnostics_with_om(
                diagnose_simulation_csv(sfi), csv_path=sfi, workspace=ws, tx_thermal={"rated_kva": 300.0, "cooling_mode": "ONAN"},
            )
            gate = evaluate_verification_gate(d_tx)
            self.assertEqual(gate["traffic_light"], "red")
            self.assertFalse(gate["allow_investment_conclusion"])

            # P1 #4 & P1 #3: 15-min SFI CSV with grid import (EFrGrid) extracts import load & resamples meteo to hourly
            sub_sfi = ws / "Results" / "sub15.csv"
            lines = [
                "PVsyst V8.1.7; Simulation results",
                "date;GlobHor;DiffHor;T_Amb;E_Grid;EFrGrid",
                ";W/m2;W/m2;deg C;kW;kW",
            ]
            t0 = datetime(2025, 6, 1, 0, 0)
            for k in range(96):  # 24 hours at 15-min cadence
                dt = t0 + timedelta(minutes=15 * k)
                imp = 100.0 if k < 16 else 0.0
                lines.append(f"{dt.strftime('%d/%m/%y %H:%M')};400.0;100.0;25.0;0.0;{imp:.1f}")
            sub_sfi.write_text("\n".join(lines) + "\n", encoding="utf-8")
            lk, _tb, dt_h = extract_hourly_load_and_tamb_from_sfi(sub_sfi, power_factor=1.0)
            self.assertAlmostEqual(dt_h, 0.25, places=6)
            self.assertAlmostEqual(lk[0], 100.0, places=2)
            met = extract_meteo_from_sfi_csv(sub_sfi)
            self.assertIsNotNone(met)
            self.assertEqual(len(met["ghi"]), 24)  # 96 x 15-min resampled cleanly to 24 hourly points

            # P2 #9: 15-min SCADA CSV infers dt_hours=0.25 (4 x 80 kW = 0.08 MWh, not 0.32 MWh)
            sc15 = ws / "UserData" / "scada_15m.csv"
            sc15.parent.mkdir(parents=True, exist_ok=True)
            sc15.write_text(
                "Timestamp,POA,T_Amb,INV_1\n"
                "2025-06-01 12:00,800,25,80\n"
                "2025-06-01 12:15,800,25,80\n"
                "2025-06-01 12:30,800,25,80\n"
                "2025-06-01 12:45,800,25,80\n",
                encoding="utf-8",
            )
            sc_res = run_scada_audit_from_config(
                {"csv_name": "scada_15m.csv", "inv_rated_dc_kw": 100.0, "inv_rated_ac_kw": 100.0},
                workspace=ws,
            )
            self.assertAlmostEqual(sc_res["dt_hours"], 0.25, places=4)
            self.assertAlmostEqual(sc_res["site_yield_mwh"], 0.08, places=4)
            # R2 P1 #5: Explicit dt_hours conflicting with validated timestamps must be rejected
            with self.assertRaises(ValueError):
                run_scada_audit_from_config(
                    {"csv_name": "scada_15m.csv", "dt_hours": 1.0, "inv_rated_dc_kw": 100.0, "inv_rated_ac_kw": 100.0},
                    workspace=ws,
                )

            # R2 P1 #2: self_consumption_flat with distinct import/export rates requires explicit Pareto tariff
            with self.assertRaises(ValueError):
                run_feasibility_study(
                    _StubCli(ws), VariantStore(ws, ComponentStore(ws)),
                    spec={
                        "study_name": "SelfConsTariffGuard",
                        "existing_csv": "red_tx.csv",
                        "installed_dc_kw": 1000.0,
                        "tariff": {"mode": "self_consumption_flat", "import_tariff": 0.30, "feed_in_tariff": 0.04, "self_consumption_fraction": 0.5},
                        "pareto": {"latitude_deg": 35.0, "usable_site_area_m2": 10_000.0, "architectures": ["fixed_sheds"], "gcr_values": [0.4], "dc_ac_ratios": [1.2], "bess_hours_values": [0.0]},
                    },
                    dry_run=False, confirm=True,
                )

            # P1 #1: Blocked verification gate suppresses Pareto champions & skips Pareto_Front Excel sheet
            bad_sfi = ws / "Results" / "overvolt_sfi.csv"
            ov_lines = [
                "PVsyst V8.1.7; Simulation results",
                "date;GlobHor;DiffHor;GlobInc;T_Amb;EArray;EOutInv;E_Grid;IL_Vmax;PR",
                ";W/m2;W/m2;W/m2;deg C;kW;kW;kW;kW;ratio",
            ]
            t1 = datetime(2025, 1, 1, 0, 0)
            for h in range(168):
                dt = t1 + timedelta(hours=h)
                g = 800.0 if 8 <= (h % 24) <= 16 else 0.0
                p = 500.0 if g > 0 else 0.0
                ov = 50.0 if g > 0 else 0.0
                ov_lines.append(f"{dt.strftime('%d/%m/%y %H:%M')};{g};{g*0.2};{g};20.0;{p+ov};{p};{p};{ov};0.75")
            bad_sfi.write_text("\n".join(ov_lines) + "\n", encoding="utf-8")
            res_blocked = run_feasibility_study(
                _StubCli(ws), VariantStore(ws, ComponentStore(ws)),
                spec={
                    "study_name": "BlockedPareto",
                    "existing_csv": "overvolt_sfi.csv",
                    "installed_dc_kw": 700.0,
                    "pareto": {"latitude_deg": 35.0, "usable_site_area_m2": 10_000.0, "architectures": ["fixed_sheds"], "gcr_values": [0.4], "dc_ac_ratios": [1.2], "bess_hours_values": [0.0]},
                    "report": {"output_name": "blk.html", "excel_output_name": "blk.xlsx", "overwrite": True},
                },
                dry_run=False, confirm=True,
            )
            self.assertEqual(res_blocked["pareto_optimization"]["status"], "suppressed_by_verification_gate")
            self.assertNotIn("pareto_champions", res_blocked["executive_summary"])
            wb_b = openpyxl.load_workbook(ws / "Results" / "blk.xlsx")
            self.assertNotIn("Pareto_Front", wb_b.sheetnames)
            wb_b.close()


if __name__ == "__main__":
    unittest.main()
