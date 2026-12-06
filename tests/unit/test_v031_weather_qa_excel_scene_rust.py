"""Dual-backend Rust vs pure-Python parity tests for v0.31.0:
1. Zero-copy Rust 105k/35k-row weather CSV QA kernel (`weather_qa.rs` / `_qa_rust.py`)
2. Multi-sheet Bankable Excel OpenXML streaming injection (`_excel_fast.py` / `_excel_bankable.py`)
3. Rust CAD DXF open-loop stitching & 10,000-table WebGL2 GPU instance pre-packing (`scene_prep.rs` / `_scene_prep_rust.py`)
"""
from __future__ import annotations

import base64
import datetime as dt
import os
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import openpyxl

from pvsyst_auto.scene._scene_prep_rust import pack_webgl_instances
from pvsyst_auto.scene.dxf_geometry import _stitch_open_loops
from pvsyst_auto.weather.preparation import inspect_weather_csv
from pvsyst_auto.workflows._excel_fast import inject_fast_sheets_into_xlsx, save_workbook_with_fast_sheets
from pvsyst_auto.workflows.preview_html import generate_interactive_preview_html


def _write_subhourly_weather_csv(path: Path, *, year: int = 2023, step_minutes: int = 15, corrupt: bool = False, quoted: bool = False) -> None:
    lines = [
        "#Weather data sub-hourly data",
        "#Site;TestSite",
        "#Country;TestCountry",
        "#Data Source;Synthetic",
        f"#Time step;{step_minutes} min",
        "#Latitude;35.0",
        "#Longitude;120.0",
        "#Altitude;50",
        "#Time Zone;8",
        "Year;Month;Day;Hour;Minute;GHI;DHI;Tamb;WindVel;RH",
        ";;;;;W/m2;W/m2;deg.C;m/s;%",
    ]
    start = dt.datetime(year, 1, 1, 0, 0)
    total = 365 * (1440 // step_minutes)
    q = '"' if quoted else ""
    for i in range(total):
        ts = start + dt.timedelta(minutes=step_minutes * i)
        ghi = 0.0 if (ts.hour < 6 or ts.hour > 18) else 450.5 + (i % 97) * 2.1
        dhi = ghi * 0.25
        tamb = 18.25 + (ts.month - 6) * 1.5
        if corrupt and i == 100:
            lines.append(f"{year};{ts.month};{ts.day};{ts.hour};{ts.minute};-5.0;{dhi:.2f};{tamb:.2f};3.1;55")
            continue
        if corrupt and i == 101:
            lines.append(f"{year};{ts.month};{ts.day};{ts.hour};{ts.minute};100.0;150.0;65.0;3.1;105.0")
            continue
        if corrupt and i == 102:
            # Duplicate previous timestamp + off-grid minute
            prev = start + dt.timedelta(minutes=step_minutes * 101)
            lines.append(f"{year};{prev.month};{prev.day};{prev.hour};{prev.minute};{ghi:.2f};{dhi:.2f};{tamb:.2f};3.1;50")
            continue
        if corrupt and i == 103:
            lines.append(f"{year};13;40;25;61;bad;0;nan;1;50")
            continue
        lines.append(
            f"{q}{ts.year}{q};{ts.month};{ts.day};{ts.hour};{ts.minute};"
            f"{ghi:.2f};{dhi:.2f};{tamb:.2f};2.5;48.0"
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class TestV031WeatherQaExcelSceneRust(unittest.TestCase):
    def test_weather_qa_15min_valid_corrupt_and_quoted_rust_python_parity(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pvsyst_v031_wqa_") as tmp:
            p_ok = Path(tmp) / "valid_15m.csv"
            _write_subhourly_weather_csv(p_ok, year=2023, step_minutes=15)
            r_rs = inspect_weather_csv(p_ok)
            with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
                r_py = inspect_weather_csv(p_ok)
            self.assertEqual(r_rs, r_py)
            self.assertTrue(r_rs["valid"])
            self.assertEqual(r_rs["rows"], 35040)
            self.assertEqual(r_rs["missing_hours"], 0)

            p_bad = Path(tmp) / "corrupt_15m.csv"
            _write_subhourly_weather_csv(p_bad, year=2023, step_minutes=15, corrupt=True)
            b_rs = inspect_weather_csv(p_bad)
            with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
                b_py = inspect_weather_csv(p_bad)
            self.assertEqual(b_rs, b_py)
            self.assertFalse(b_rs["valid"])
            self.assertGreater(b_rs["issue_count"], 5)

            # Quoted CSV auto-falls back cleanly and matches Python identically
            p_q = Path(tmp) / "quoted_60m.csv"
            _write_subhourly_weather_csv(p_q, year=2023, step_minutes=60, quoted=True)
            q_rs = inspect_weather_csv(p_q)
            with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
                q_py = inspect_weather_csv(p_q)
            self.assertEqual(q_rs, q_py)
            self.assertTrue(q_rs["valid"])

            # Localized non-ASCII digits (Arabic-Indic) fall back seamlessly and match Python 100%
            p_loc = Path(tmp) / "localized_60m.csv"
            _write_subhourly_weather_csv(p_loc, year=2023, step_minutes=60)
            loc_lines = p_loc.read_text(encoding="utf-8").splitlines()
            loc_lines[20] = "2023;1;1;9;0;٤٥٠.٥;١١٢.٥;٢٠.٠;2.5;48.0"
            p_loc.write_text("\n".join(loc_lines) + "\n", encoding="utf-8")
            l_rs = inspect_weather_csv(p_loc)
            with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
                l_py = inspect_weather_csv(p_loc)
            self.assertEqual(l_rs, l_py)
            self.assertTrue(l_rs["valid"])

    def test_bankable_multisheet_excel_openxml_streaming_preserves_formulas_and_parity(self) -> None:
        rows = [["Hour", "GHI_Wm2", "E_Grid_kW", "BESS_SOC_pct", "Note"]] + [
            [h, 500.0 + (h % 24) * 10.0, 210.5 + (h % 12), 45.0, f"hr_{h}&<ok>"]
            for h in range(1, 2001)
        ]
        with tempfile.TemporaryDirectory(prefix="pvsyst_v031_xlsx_") as tmp:
            p_rs = Path(tmp) / "bankable_rs.xlsx"
            p_py = Path(tmp) / "bankable_py.xlsx"
            for out_p, dis, exp_be in ((p_rs, "0", "rust_ooxml"), (p_py, "1", "python_ooxml")):
                wb = openpyxl.Workbook()
                ws_sum = wb.active
                assert ws_sum is not None
                ws_sum.title = "Executive_Summary"
                ws_sum["A1"] = "Total Energy"
                ws_sum["B1"] = "=SUM(Hourly_Telemetry!C2:C2001)"
                wb.create_sheet("Hourly_Telemetry")
                with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": dis}):
                    meta = save_workbook_with_fast_sheets(
                        wb, out_p, {"Hourly_Telemetry": {"rows": rows, "col_widths": [10, 14, 14, 14, 18], "freeze_row": 1}},
                    )
                self.assertEqual(meta["backend"], exp_be)
                self.assertEqual(meta["injected_sheets"], ["Hourly_Telemetry"])

            wb_r = openpyxl.load_workbook(p_rs, data_only=False)
            wb_p = openpyxl.load_workbook(p_py, data_only=False)
            try:
                self.assertEqual(wb_r.sheetnames, ["Executive_Summary", "Hourly_Telemetry"])
                self.assertEqual(wb_r["Executive_Summary"]["B1"].value, "=SUM(Hourly_Telemetry!C2:C2001)")
                self.assertEqual(wb_r["Hourly_Telemetry"].max_row, 2001)
                self.assertEqual(wb_r["Hourly_Telemetry"]["E2"].value, "hr_1&<ok>")
                self.assertEqual(wb_r["Hourly_Telemetry"]["C2001"].value, wb_p["Hourly_Telemetry"]["C2001"].value)
            finally:
                wb_r.close()
                wb_p.close()

            # Direct inject_fast_sheets_into_xlsx error guard
            with self.assertRaises(FileNotFoundError):
                inject_fast_sheets_into_xlsx(Path(tmp) / "missing.xlsx", {"Sheet": {"rows": [["a"]]}})

            # End-to-end generate_excel_workbook emitting Sheet 12 (Hourly_Telemetry) from spot_dispatch_telemetry
            from pvsyst_auto.workflows.excel_report import generate_excel_workbook
            p_full = Path(tmp) / "bankable_full_spot.xlsx"
            primary_sc = {
                "label": "Base", "capex_total": 500_000.0,
                "stats": {
                    "annual_e_grid_kwh": 1_500_000.0, "annual_pr_pct": 82.5, "has_load": False,
                    "monthly_kwh": [125_000.0] * 12, "monthly_pr_pct": [82.5] * 12,
                },
            }
            bess_opt = {
                "spot_dispatch_telemetry": {
                    "dt_hours": 1.0,
                    "exp_rates": [0.35 + (h % 24) * 0.01 for h in range(240)],
                    "bess_power_kw": [50.0 if 18 <= (h % 24) <= 21 else -25.0 for h in range(240)],
                    "soc_pct": [50.0] * 240,
                },
            }
            res_full = generate_excel_workbook(
                output_path=p_full, title="Spot Bankable", language="en",
                parsed_scenarios=[primary_sc], primary=primary_sc, econ_result=None, financial={"currency": "USD"},
                bess_optimization=bess_opt,
            )
            self.assertIn("Hourly_Telemetry", res_full["excel_sheets"])
            wb_f = openpyxl.load_workbook(p_full, data_only=False)
            try:
                self.assertIn("Hourly_Telemetry", wb_f.sheetnames)
                self.assertEqual(wb_f["Hourly_Telemetry"].max_row, 241)
            finally:
                wb_f.close()

    def test_dxf_stitch_loops_and_webgl2_instance_packing_rust_python_parity(self) -> None:
        # 1. DXF open-loop stitching (200 disconnected 4-segment rectangles -> 200 closed loops)
        chains = []
        for k in range(200):
            x0, y0, z0 = float((k % 20) * 15.0), float((k // 20) * 12.0), float(k % 5) * 0.5
            ext = (0.0, 0.0, 3.0)
            chains.append(([(x0, y0, z0), (x0 + 8.0, y0, z0)], ext))
            chains.append(([(x0 + 8.0, y0 + 5.0, z0), (x0 + 8.0, y0, z0)], (0.0, 0.0, 0.0)))  # reversed
            chains.append(([(x0 + 8.0, y0 + 5.0, z0), (x0, y0 + 5.0, z0)], (0.0, 0.0, 0.0)))
            chains.append(([(x0, y0 + 5.0, z0), (x0, y0, z0)], (0.0, 0.0, 0.0)))
        loops_rs = _stitch_open_loops(chains, tol=1e-3, match_3d=True)
        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
            loops_py = _stitch_open_loops(chains, tol=1e-3, match_3d=True)
        self.assertEqual(len(loops_rs), 200)
        self.assertEqual(loops_rs, loops_py)

        # 2. WebGL2 Float32 instance buffer pre-packing (quads + concave 6-vertex L-polygon + buried table below DEM)
        terrain_verts = [[0.0, 0.0, 5.0], [100.0, 0.0, 5.0], [100.0, 100.0, 5.0], [0.0, 100.0, 5.0]]
        terrain_tris = [[0, 1, 2], [0, 2, 3]]
        tables = []
        for i in range(250):
            x, y = float((i % 25) * 3.5 + 1.0), float((i // 25) * 6.0 + 1.0)
            z = 2.0 if i < 10 else 6.5  # first 10 buried below z=5.0 DEM terrace
            tables.append({
                "corners": [[x, y, z], [x + 2.5, y, z], [x + 2.5, y + 1.5, z + 0.5], [x, y + 1.5, z + 0.5]],
                "tracker": (i % 3 == 0),
                "shade": float(i % 25),
                "group": i % 6,
                "grading_m": 0.25 if i % 2 == 0 else -0.35,
            })
        # Add an L-shaped 6-vertex non-quad table above terrain
        tables.append({
            "corners": [[10.0, 10.0, 7.0], [14.0, 10.0, 7.0], [14.0, 12.0, 7.0], [12.0, 12.0, 7.0], [12.0, 14.0, 7.0], [10.0, 14.0, 7.0]],
            "shade": 4.2,
        })
        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "0"}):
            pk_rs = pack_webgl_instances(tables, terrain_verts, terrain_tris)
        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
            pk_py = pack_webgl_instances(tables, terrain_verts, terrain_tris)

        self.assertEqual(pk_rs["backend"], "rust_webgl_pack")
        self.assertEqual(pk_py["backend"], "python_webgl_pack")
        self.assertEqual(pk_rs["inst_count"], pk_py["inst_count"])
        self.assertEqual(pk_rs["shd_quad_count"], pk_py["shd_quad_count"])
        self.assertEqual(pk_rs["extra_shd_count"], pk_py["extra_shd_count"])
        self.assertEqual(pk_rs["buried_count"], 10)
        self.assertEqual(pk_rs["buried_count"], pk_py["buried_count"])
        self.assertEqual(pk_rs["inst_b64"], pk_py["inst_b64"])
        self.assertEqual(pk_rs["shd_quad_b64"], pk_py["shd_quad_b64"])
        self.assertEqual(pk_rs["extra_shd_b64"], pk_py["extra_shd_b64"])

        # Decode Float32 buffer and confirm first quad values
        raw_f = struct.unpack("<16f", base64.b64decode(pk_rs["inst_b64"])[:64])
        self.assertAlmostEqual(raw_f[0], 1.0, places=4)
        self.assertAlmostEqual(raw_f[12], 1.0, places=4)  # tracker=True

        # Confirm preview_html embeds pre-packed WebGL2 payload automatically for >=200 tables
        with tempfile.TemporaryDirectory(prefix="pvsyst_v031_html_") as tmp:
            html_out = Path(tmp) / "preview_251.html"
            scene_tables = [
                {"origin_m": [float((i % 25) * 4.0), float((i // 25) * 7.0), 1.2], "long_shed_m": 3.0, "larg_shed_m": 2.0, "tilt_deg": 20.0, "azimuth_deg": 0.0}
                for i in range(220)
            ]
            generate_interactive_preview_html(output_path=html_out, scene={"tables": scene_tables}, overwrite=True)
            txt = html_out.read_text(encoding="utf-8")
            self.assertIn("decodeF32B64", txt)
            self.assertIn('"webgl_packed"', txt)


if __name__ == "__main__":
    unittest.main()
