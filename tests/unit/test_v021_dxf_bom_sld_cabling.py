"""Unit & integration tests for v0.21.0: Native ASCII DXF exporter, 3D Electrical BOM, SLD SVG/DXF, and Cabling Feedback."""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
import xml.etree.ElementTree as ET

import openpyxl

from pvsyst_auto.engineering.electrical_bom import compute_electrical_bom_and_routing
from pvsyst_auto.scene.dxf_export import export_pv_layout_dxf
from pvsyst_auto.scene.dxf_import import parse_ascii_dxf
from pvsyst_auto.scene.exclusions import polygon_area
from pvsyst_auto.scene.terrain import build_terrain_mesh
from pvsyst_auto.workflows.report import generate_report
from pvsyst_auto.workflows.sld_export import export_sld


def _sample_tables(n_rows: int = 4, n_cols: int = 4, *, slope_x: float = 0.0, slope_y: float = 0.0) -> list[dict]:
    out = []
    for r in range(n_rows):
        for c in range(n_cols):
            x = 15.0 + c * 18.0
            y = 15.0 + r * 12.0
            z = slope_x * x + slope_y * y
            out.append({
                "x": x, "y": y, "z": z,
                "width_m": 14.0, "length_m": 4.2,
                "tilt_deg": 22.0, "azimuth_deg": 0.0,
                "n_strings": 2,
            })
    return out


class TestV021DxfBomSldAndCabling(unittest.TestCase):
    def test_dxf_export_round_trip_and_layers(self) -> None:
        boundary = [[0.0, 0.0], [120.0, 0.0], [120.0, 90.0], [0.0, 90.0]]
        excl = [[[45.0, 30.0], [60.0, 30.0], [60.0, 45.0], [45.0, 45.0]]]
        terrain_pts = [[float(x), float(y), round(0.08 * x + 0.05 * y, 3)] for x in range(0, 121, 30) for y in range(0, 91, 30)]
        tables = _sample_tables(4, 4, slope_x=0.08, slope_y=0.05)
        mesh = build_terrain_mesh({"points": terrain_pts})
        electrical = {
            "project": "Demo_1MW", "module_name": "TOPCon 580W", "inverter_name": "SG125HX",
            "n_strings_total": 32, "modules_per_string": 24, "n_inverters": 4,
            "vmp_stc": 43.2, "imp_stc": 13.43, "isc_stc": 14.1, "voc_stc": 51.8,
            "inverter_ac_kw": 100.0, "has_mv_transformer": True, "mv_voltage_kv": 10.0,
        }
        bom = compute_electrical_bom_and_routing(electrical=electrical, tables=tables, terrain=mesh)

        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "Results").mkdir()
            res = export_pv_layout_dxf(
                workspace=ws, output_name="site_ga.dxf", title="Demo 1MW GA\nLine2",
                site_polygon=boundary, exclusion_zones=excl, terrain_points=terrain_pts,
                tables=tables, electrical_bom=bom, overwrite=False,
            )
            dxf_path = Path(res["dxf_path"])
            self.assertTrue(dxf_path.exists())
            self.assertEqual(res["dxf_version"], "AC1015")
            self.assertEqual(res["entity_counts"]["tables"], 16)
            self.assertEqual(res["entity_counts"]["inverters"], 4)
            self.assertEqual(res["entity_counts"]["dc_routes"], 32)
            self.assertEqual(res["entity_counts"]["ac_routes"], 4)

            # No-clobber check
            with self.assertRaises(FileExistsError):
                export_pv_layout_dxf(workspace=ws, output_name="site_ga.dxf", site_polygon=boundary, overwrite=False)

            # Lossless round-trip parse with existing dxf_import.parse_ascii_dxf!
            raw = dxf_path.read_bytes()
            text = raw.decode("ascii")
            self.assertIn("AC1015", text)
            self.assertIn("PV_BOUNDARY", text)
            self.assertIn("PV_TABLES", text)
            self.assertIn("PV_CABLES_DC", text)
            self.assertIn("PV_CABLES_AC", text)
            self.assertIn("PV_TITLEBLOCK", text)
            (ws / "UserData").mkdir(exist_ok=True)
            (ws / "UserData" / "site_ga.dxf").write_bytes(raw)
            parsed = parse_ascii_dxf(ws, "site_ga.dxf")
            self.assertIsNotNone(parsed["site_polygon"])
            self.assertAlmostEqual(polygon_area(parsed["site_polygon"]), polygon_area(boundary), delta=1.0)
            self.assertEqual(len(parsed["exclusion_zones"]), 1)
            self.assertAlmostEqual(polygon_area(parsed["exclusion_zones"][0]), 225.0, delta=0.5)
            self.assertGreaterEqual(len(parsed["terrain_points"]), 16)

    def test_3d_slope_routing_iec_sizing_and_combiner_modes(self) -> None:
        electrical = {
            "n_strings_total": 40, "modules_per_string": 22, "n_inverters": 2,
            "vmp_stc": 41.5, "imp_stc": 13.8, "isc_stc": 14.5, "voc_stc": 50.0,
            "inverter_ac_kw": 225.0, "inverter_v_ac": 800.0, "has_mv_transformer": True, "mv_voltage_kv": 35.0,
        }
        flat_tables = _sample_tables(5, 4, slope_x=0.0, slope_y=0.0)
        steep_tables = _sample_tables(5, 4, slope_x=0.30, slope_y=0.20)
        steep_pts = [[float(x), float(y), 0.30 * x + 0.20 * y] for x in range(-20, 121, 20) for y in range(-20, 101, 20)]
        steep_mesh = build_terrain_mesh({"points": steep_pts})

        bom_flat = compute_electrical_bom_and_routing(electrical=electrical, tables=flat_tables, options={"use_combiners": False})
        bom_steep = compute_electrical_bom_and_routing(electrical=electrical, tables=steep_tables, terrain=steep_mesh, options={"use_combiners": False})
        bom_comb = compute_electrical_bom_and_routing(
            electrical=electrical, tables=flat_tables,
            options={"use_combiners": True, "strings_per_combiner": 10, "ac_metal": "Aluminum", "dc_max_vdrop_pct": 1.0},
        )
        # 3D sloped terrain strictly increases cable length and ohmic resistance vs flat ground
        self.assertGreater(bom_steep["summary"]["total_dc_cable_m"], bom_flat["summary"]["total_dc_cable_m"])
        self.assertGreater(bom_steep["summary"]["total_ac_cable_m"], bom_flat["summary"]["total_ac_cable_m"])
        self.assertGreater(bom_steep["summary"]["r_dc_array_mohm"], bom_flat["summary"]["r_dc_array_mohm"])
        self.assertLessEqual(bom_flat["summary"]["max_dc_vdrop_pct"], 1.5 + 1e-3)
        self.assertLessEqual(bom_flat["summary"]["max_ac_vdrop_pct"], 2.0 + 1e-3)
        self.assertGreater(bom_comb["summary"]["n_combiners"], 0)
        self.assertEqual(bom_comb["summary"]["pvsyst_ac_cabling"]["metal"], "Aluminium")
        self.assertTrue(bom_comb["summary"]["pvsyst_ac_cabling"]["section"].startswith("ISO60228_"))
        self.assertEqual(bom_flat["summary"]["pvsyst_dc_cabling"]["mode"], "resistance")

        # Invalid option guards
        with self.assertRaises(ValueError):
            compute_electrical_bom_and_routing(electrical=electrical, options={"cable_slack_factor": 2.0})
        with self.assertRaises(ValueError):
            compute_electrical_bom_and_routing(electrical=electrical, options={"ac_metal": "Gold"})
        with self.assertRaises(ValueError):
            compute_electrical_bom_and_routing(electrical=electrical, options={"ambient_temp_c": 95.0})

    def test_sld_svg_dxf_and_excel_bom_sheet(self) -> None:
        electrical = {
            "project": "Site <A&B>", "module_name": "BiHiKu 600W", "inverter_name": "SUN2000-100KTL",
            "n_strings_total": 24, "modules_per_string": 20, "n_inverters": 2,
            "vmp_stc": 42.0, "imp_stc": 14.2, "isc_stc": 15.0, "voc_stc": 50.5,
            "inverter_ac_kw": 100.0, "has_mv_transformer": True, "mv_voltage_kv": 10.0,
            "bess_kwh": 400.0, "bess_pcs_kw": 200.0,
        }
        bom = compute_electrical_bom_and_routing(electrical=electrical, tables=_sample_tables(3, 4))

        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "Results").mkdir()

            # 1) Vector SVG SLD (strict valid XML)
            svg_res = export_sld(workspace=ws, output_name="plant_sld.svg", title="Plant <SLD> & Notes", topology=electrical, electrical_bom=bom)
            svg_text = Path(svg_res["sld_path"]).read_text(encoding="utf-8")
            root = ET.fromstring(svg_text)
            self.assertTrue(root.tag.endswith("svg"))
            self.assertIn("INVERTERS x2", svg_text)
            self.assertIn("BESS + PCS", svg_text)
            self.assertIn("MV TRANSFORMER", svg_text)

            # 2) Vector DXF SLD (AC1015 valid pairs)
            dxf_res = export_sld(workspace=ws, output_name="plant_sld.dxf", title="Plant SLD DXF", topology=electrical, electrical_bom=bom)
            dxf_text = Path(dxf_res["sld_path"]).read_text(encoding="ascii")
            self.assertIn("AC1015", dxf_text)
            self.assertIn("SLD_INVERTER", dxf_text)
            self.assertIn("SLD_BESS", dxf_text)
            self.assertEqual(dxf_res["format"], "dxf")

            # 3) generate_report -> Excel Sheet 10 (Electrical_BOM_Cables) + SLD export
            csv_p = ws / "Results" / "s1.csv"
            lines = ["PVsyst Simulated Data", "Project;BOMTest", "", "date;E_Grid;GlobInc", ";kW;W/m2"]
            for h in range(24):
                lines.append(f"01/01/25 {h:02d}:00;{50.0 if 7 <= h <= 17 else 0.0:.2f};{400.0 if 7 <= h <= 17 else 0.0:.1f}")
            csv_p.write_text("\n".join(lines) + "\n", encoding="utf-8")

            rep = generate_report(
                workspace=ws, title="BOM Report", output_name="bom_rep.html",
                scenarios=[{"label": "Base", "csv_name": "s1.csv", "installed_dc_kw": bom["summary"]["installed_dc_kw"]}],
                financial={"capex_per_kw": 3000.0, "project_life_years": 25},
                tariff={"mode": "feed_in", "feed_in_tariff": 0.40},
                excel_output_name="bom_rep.xlsx",
                electrical_bom=bom, sld_output_name="rep_sld.svg",
                language="en", overwrite=True,
            )
            self.assertTrue(rep["has_sld"])
            self.assertTrue(Path(rep["sld_path"]).exists())
            wb = openpyxl.load_workbook(rep["excel_report_path"], data_only=False)
            self.assertIn("Electrical_BOM_Cables", wb.sheetnames)
            ws_bom = wb["Electrical_BOM_Cables"]
            formulas = [c.value for row in ws_bom.iter_rows() for c in row if isinstance(c.value, str) and c.value.startswith("=")]
            self.assertTrue(any("SUMIF(" in f for f in formulas))
            self.assertTrue(any("COUNTA(" in f for f in formulas))

            # Path traversal rejected
            with self.assertRaises(ValueError):
                export_pv_layout_dxf(workspace=ws, output_name="../escape.dxf", site_polygon=[[0, 0], [10, 0], [10, 10]])

    def test_r1_native_tables_ac_resistance_vdrop_r2000_and_report_sld(self) -> None:
        # R1 P1-3: Native PVsyst ground/tracker table schema (origin_m, long_shed_m, larg_shed_m)
        native_tables = [
            {"name": "Row1_T1", "origin_m": [300.0, 240.0, 2.0], "long_shed_m": 20.0, "larg_shed_m": 4.0, "tilt_deg": 20.0, "azimuth_deg": 0.0, "module_count": 40},
            {"name": "Row1_T2", "origin_m": [325.0, 240.0, 2.5], "long_shed_m": 20.0, "larg_shed_m": 4.0, "tilt_deg": 20.0, "azimuth_deg": 0.0, "module_count": 40},
        ]
        el_small_mv = {
            "project": "Sub500kW_MV_BESS", "module_name": "TOPCon 550W", "inverter_name": "SG110CX",
            "n_strings_total": 24, "modules_per_string": 20, "n_inverters": 1, "n_mppt": 12,
            "vmp_stc": 41.5, "imp_stc": 13.3, "isc_stc": 14.0, "voc_stc": 50.0,
            "inverter_ac_kw": 110.0, "inverter_v_ac": 400.0,
            "has_mv_transformer": True, "mv_voltage_kv": 22.0, "bess_kwh": 400.0, "bess_pcs_kw": 200.0,
        }
        bom_nat = compute_electrical_bom_and_routing(electrical=el_small_mv, tables=native_tables)
        # P1-3: Anchors placed at real coordinates (~300, ~240), NOT synthetic (7, 4)!
        self.assertGreater(bom_nat["routes"]["strings"][0]["x"], 280.0)
        self.assertGreater(bom_nat["routes"]["strings"][0]["y"], 220.0)
        # P1-7: Multi-MPPT string inverter (12 MPPTs, 24 strings) does NOT auto-insert overloaded combiners
        self.assertEqual(bom_nat["summary"]["n_combiners"], 0)

        # R1 P1-6: Non-compliant voltage drop flagged honestly (no false 'max Vdrop <= 0.5%' claim!)
        bom_fail_vd = compute_electrical_bom_and_routing(
            electrical={
                "n_strings_total": 20, "modules_per_string": 20, "n_inverters": 1,
                "vmp_stc": 41.5, "imp_stc": 13.5, "inverter_ac_kw": 225.0, "inverter_v_ac": 400.0,
            },
            options={
                "inverter_positions": [[0.0, 0.0, 0.0]],
                "transformer_position": [1000.0, 0.0, 0.0],
                "ac_max_vdrop_pct": 0.5,
                "cable_slack_factor": 1.0,
            },
        )
        self.assertFalse(bom_fail_vd["summary"]["ac_vdrop_compliant"])
        self.assertTrue(bom_fail_vd.get("warnings"))
        ac_notes = [it["note"] for it in bom_fail_vd["bom_items"] if it["category"] == "AC Cabling"]
        self.assertTrue(any("EXCEEDS" in n for n in ac_notes))

        # R1 P1-5: Resistance-preserving AC equivalent length check (asymmetric inverter distances)
        bom_asym = compute_electrical_bom_and_routing(
            electrical={
                "n_strings_total": 40, "modules_per_string": 20, "n_inverters": 2,
                "vmp_stc": 41.5, "imp_stc": 13.5, "inverter_ac_kw": 125.0, "inverter_v_ac": 800.0,
            },
            options={
                "inverter_positions": [[0.0, 0.0, 0.0], [1200.0, 0.0, 0.0]],
                "transformer_position": [500.0, 0.0, 0.0],
                "ac_max_vdrop_pct": 1.5,
                "cable_slack_factor": 1.1,
            },
        )
        # Verify sum(L_i / (mm2_i * par_i)) == n_inv * (L_eq / rep_mm2)
        pvs_ac = bom_asym["summary"]["pvsyst_ac_cabling"]
        rep_mm2 = float(pvs_ac["section"].split("_")[1])
        routes_ac = bom_asym["routes"]["ac_routes"]
        lhs = sum(r["length_1way_m"] / (r["section_mm2"] * r["parallel"]) for r in routes_ac)
        rhs = len(routes_ac) * (pvs_ac["length_m"] / rep_mm2)
        self.assertAlmostEqual(lhs, rhs, delta=0.05)

        # R1 P1-9 & P1-10: Strict R2000 BLOCK_RECORD + 330 owner handles + Report SLD preserves sub-500kW MV & BESS
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "Results").mkdir()
            dxf_out = export_pv_layout_dxf(
                workspace=ws, output_name="r2000_check.dxf",
                site_polygon=[[280.0, 220.0], [350.0, 220.0], [350.0, 260.0], [280.0, 260.0]],
                tables=native_tables, electrical_bom=bom_nat,
            )
            self.assertEqual(dxf_out["entity_counts"]["tables"], 2)
            dxf_txt = Path(dxf_out["dxf_path"]).read_text(encoding="ascii")
            self.assertIn("BLOCK_RECORD", dxf_txt)
            self.assertIn("*Model_Space", dxf_txt)
            self.assertIn("*Paper_Space", dxf_txt)
            self.assertIn("\n330\n1F\n", dxf_txt)
            self.assertIn("OBJECTS", dxf_txt)

            # Report SLD via BOM summary only (sub-500 kWp with 22 kV MV TX + 400 kWh BESS)
            from pvsyst_auto.workflows.sld_export import maybe_export_report_sld
            rep_sld = maybe_export_report_sld(
                workspace=ws, sld_output_name="sub500_mv_bess.svg",
                title="Sub500 SLD", electrical_bom=bom_nat, overwrite=True,
            )
            svg_txt = Path(rep_sld["sld_path"]).read_text(encoding="utf-8")
            self.assertIn("MV TRANSFORMER", svg_txt)
            self.assertIn("22 kV", svg_txt)
            self.assertIn("BESS + PCS", svg_txt)
            self.assertIn("400 kWh", svg_txt)

            # R2 P1-5: Native tracker midpoint preserved (no fixed-shed shift or 20 deg tilt distortion!)
            tr_tbl = {"name": "TR_01", "origin_m": [100.0, 200.0, 1.5], "long_shed_m": 2.2, "larg_shed_m": 107.5, "axis_azimuth_deg": 0.0, "axis_tilt_deg": 0.0, "module_count": 56}
            from pvsyst_auto.engineering.electrical_bom import normalize_table_geom
            ng = normalize_table_geom(tr_tbl)
            self.assertAlmostEqual(ng["x"], 100.0, places=4)
            self.assertAlmostEqual(ng["y"], 200.0, places=4)
            self.assertAlmostEqual(ng["z"], 1.5, places=4)
            self.assertAlmostEqual(ng["tilt_deg"], 0.0, places=4)

            # R2 P1-7: High-power multi-MPPT string inverter (465 kW, 6 MPPTs) does NOT auto-combine
            bom_465 = compute_electrical_bom_and_routing(
                electrical={"n_strings_total": 36, "modules_per_string": 26, "n_inverters": 1, "n_mppt": 6, "inverter_ac_kw": 465.0, "inverter_v_ac": 800.0},
            )
            self.assertEqual(bom_465["summary"]["n_combiners"], 0)

            # R2 P1-6: 8 parallel inverter feeders in shared trench apply IEC multi-circuit grouping (not undersized 1x95mm2!)
            bom_8 = compute_electrical_bom_and_routing(
                electrical={"n_strings_total": 80, "modules_per_string": 20, "n_inverters": 8, "inverter_ac_kw": 100.0, "inverter_v_ac": 400.0},
            )
            r0 = bom_8["routes"]["ac_routes"][0]
            self.assertGreaterEqual(r0["section_mm2"] * r0["parallel"], 190.0)

            # R2 P1-8: MV/HV 22/110 kV & DC-Coupled BESS rendered on DC bus in SVG & DXF SLD
            bom_dc_hv = compute_electrical_bom_and_routing(
                electrical={
                    "project": "HV_DC_BESS", "n_strings_total": 40, "modules_per_string": 24, "n_inverters": 2,
                    "inverter_ac_kw": 250.0, "inverter_v_ac": 800.0, "has_mv_transformer": True,
                    "mv_voltage_kv": 22.0, "hv_voltage_kv": 110.0, "bess_kwh": 1000.0, "bess_pcs_kw": 500.0,
                    "bess_coupling": "DC-Coupled",
                },
            )
            sld_dc_svg = export_sld(workspace=ws, output_name="hv_dc_bess.svg", topology={}, electrical_bom=bom_dc_hv)
            sld_dc_dxf = export_sld(workspace=ws, output_name="hv_dc_bess.dxf", topology={}, electrical_bom=bom_dc_hv)
            txt_svg = Path(sld_dc_svg["sld_path"]).read_text(encoding="utf-8")
            txt_dxf = Path(sld_dc_dxf["sld_path"]).read_text(encoding="ascii")
            self.assertIn("22 / 110 kV", txt_svg)
            self.assertIn("BESS + DC/DC", txt_svg)
            self.assertIn("TX 22/110kV", txt_dxf)
            self.assertIn("BESS+DCDC", txt_dxf)


if __name__ == "__main__":
    unittest.main()
