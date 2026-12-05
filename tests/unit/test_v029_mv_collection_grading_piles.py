"""Unit & dual-backend parity tests for v0.29.0:
1. Rust 3D multi-transformer MV subfield zoning, Weiszfeld obstacle-free pad siting & exclusion-avoiding A* routing.
2. Rust 3D per-row terrain grading (Zero-Grading vs Balanced Cut-and-Fill) & pile length BOS BOM.
3. End-to-end integration with electrical_bom, DXF export/import round-trip, SVG/DXF SLD, Excel Grading_Pile_BOM, and WebGL2 HTML preview.
"""
from __future__ import annotations

import math
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from openpyxl import Workbook

from pvsyst_auto._accel import get_rust_core
from pvsyst_auto.engineering._mv_collection import _point_blocked_py, plan_mv_collection_network
from pvsyst_auto.engineering.electrical_bom import compute_electrical_bom_and_routing
from pvsyst_auto.scene._grading_piles import optimize_terrain_grading_and_piles
from pvsyst_auto.scene.dxf_export import export_pv_layout_dxf
from pvsyst_auto.scene.dxf_import import parse_ascii_dxf
from pvsyst_auto.scene.terrain import TerrainMesh, triangulate_2d
from pvsyst_auto.workflows._excel_bankable import append_bankable_sheets
from pvsyst_auto.workflows.preview_html import generate_interactive_preview_html
from pvsyst_auto.workflows.sld_export import render_sld_dxf, render_sld_svg


def _build_hilly_terrain() -> TerrainMesh:
    pts: list[tuple[float, float, float]] = []
    for iy in range(11):
        for ix in range(21):
            x, y = ix * 20.0, iy * 30.0
            z = 100.0 + 4.5 * math.sin(x / 18.0) + 2.0 * math.cos(y / 45.0)
            pts.append((x, y, z))
    tris = triangulate_2d(pts)
    return TerrainMesh(pts, tris)


def _sample_inverters(n_x: int = 8, n_y: int = 4) -> list[dict]:
    invs = []
    idx = 0
    for iy in range(n_y):
        for ix in range(n_x):
            idx += 1
            invs.append({
                "id": f"INV-{idx:02d}",
                "index": idx,
                "x": 40.0 + ix * 45.0,
                "y": 40.0 + iy * 60.0,
                "z": 100.0 + 1.5 * math.sin(ix * 0.6),
            })
    return invs


def _sample_tables(terrain: TerrainMesh) -> list[dict]:
    tbls = []
    for r in range(6):
        for c in range(4):
            ox, oy = 30.0 + c * 85.0, 25.0 + r * 42.0
            oz, _ = terrain.sample(ox, oy)
            tbls.append({
                "origin_m": [ox, oy, oz + 1.2],
                "long_shed_m": 60.0,
                "larg_shed_m": 4.4,
                "tilt_deg": 20.0,
                "azimuth_deg": 0.0,
                "module_rows": 2,
                "module_columns": 26,
            })
    return tbls


class TestV029MvCollectionAndGrading(unittest.TestCase):
    def test_mv_collection_daisy_and_radial_parity_and_exclusion_avoidance(self) -> None:
        invs = _sample_inverters(8, 4)  # 32 inverters x 250 kW = 8 MW AC
        excl = [[[150.0, 80.0], [230.0, 80.0], [230.0, 175.0], [150.0, 175.0]]]
        excl_tuples = [[(p[0], p[1]) for p in excl[0]]]
        excl_bbox = [(150.0, 230.0, 80.0, 175.0)]
        substation = (190.0, 10.0, 100.0)

        for mode in ("daisy_chain", "radial"):
            res_rs = plan_mv_collection_network(
                inverters=invs, inv_ac_kw=250.0, substation=substation,
                exclusions=excl, mv_voltage_kv=35.0, n_subfields=4,
                topology_mode=mode, max_tx_per_feeder=2, mv_metal="Aluminum",
            )
            with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
                res_py = plan_mv_collection_network(
                    inverters=invs, inv_ac_kw=250.0, substation=substation,
                    exclusions=excl, mv_voltage_kv=35.0, n_subfields=4,
                    topology_mode=mode, max_tx_per_feeder=2, mv_metal="Aluminum",
                )

            if get_rust_core() is not None:
                self.assertEqual(res_rs["backend"], "rust_mv_collection")
            self.assertEqual(res_py["backend"], "python_mv_collection")
            self.assertEqual(res_rs["subfield_count"], 4)
            self.assertEqual(res_rs["inverter_subfield_ids"], res_py["inverter_subfield_ids"])
            self.assertAlmostEqual(res_rs["total_mv_cable_m"], res_py["total_mv_cable_m"], places=1)
            self.assertAlmostEqual(res_rs["mv_loss_pct"], res_py["mv_loss_pct"], places=3)
            self.assertEqual(len(res_rs["mv_routes"]), len(res_py["mv_routes"]))

            # Balanced cardinality: 32 / 4 = 8 inverters per subfield
            counts = [tx["inverter_count"] for tx in res_rs["mv_transformers"]]
            self.assertEqual(sorted(counts), [8, 8, 8, 8])

            # Every transformer pad stays outside the exclusion zone
            for tx in res_rs["mv_transformers"]:
                self.assertFalse(
                    _point_blocked_py(tx["x"], tx["y"], excl_tuples, excl_bbox, 0.0),
                    f"Transformer {tx['id']} landed inside exclusion zone at ({tx['x']}, {tx['y']})",
                )

            # Every A* interior waypoint stays outside the exclusion zone
            for rt in res_rs["mv_routes"]:
                for px, py, _ in rt["points"][1:-1]:
                    self.assertFalse(
                        _point_blocked_py(px, py, excl_tuples, excl_bbox, 0.0),
                        f"MV route {rt['from']}->{rt['to']} waypoint ({px}, {py}) entered exclusion zone",
                    )

    def test_terrain_grading_and_piles_rust_python_parity(self) -> None:
        terrain = _build_hilly_terrain()
        tables = _sample_tables(terrain)

        res_rs = optimize_terrain_grading_and_piles(
            tables=tables, terrain=terrain, pile_spacing_m=6.0,
            min_reveal_m=0.8, max_reveal_m=2.0, embedment_m=1.8, max_slope_deg=6.0,
        )
        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
            res_py = optimize_terrain_grading_and_piles(
                tables=tables, terrain=terrain, pile_spacing_m=6.0,
                min_reveal_m=0.8, max_reveal_m=2.0, embedment_m=1.8, max_slope_deg=6.0,
            )

        if get_rust_core() is not None:
            self.assertEqual(res_rs["backend"], "rust_grading_piles")
        self.assertEqual(res_py["backend"], "python_grading_piles")
        self.assertTrue(res_rs["enabled"])
        self.assertEqual(res_rs["row_count"], len(tables))
        self.assertEqual(res_rs["total_piles"], res_py["total_piles"])
        self.assertEqual(res_rs["zero_grading"], res_py["zero_grading"])
        self.assertEqual(res_rs["balanced_cut_fill"], res_py["balanced_cut_fill"])
        self.assertEqual(res_rs["pile_reveal_histogram"], res_py["pile_reveal_histogram"])
        self.assertEqual(res_rs["table_grading_m"], res_py["table_grading_m"])
        self.assertGreater(res_rs["balanced_cut_fill"]["total_earthwork_m3"], 0.0)
        self.assertLessEqual(res_rs["balanced_cut_fill"]["max_reveal_m"], 2.001)
        self.assertGreater(res_rs["zero_grading"]["overlimit_piles"], 0)
        self.assertEqual(sum(res_rs["pile_reveal_histogram"].values()), res_rs["total_piles"])

    def test_end_to_end_bom_dxf_sld_excel_and_webgl_preview(self) -> None:
        terrain = _build_hilly_terrain()
        tables = _sample_tables(terrain)
        excl = [[[150.0, 90.0], [210.0, 90.0], [210.0, 150.0], [150.0, 150.0]]]
        bom = compute_electrical_bom_and_routing(
            electrical={
                "project": "Hilly_10MW_v029",
                "n_inverters": 12,
                "n_strings_total": 144,
                "modules_per_string": 26,
                "vmp_stc": 43.8,
                "imp_stc": 13.5,
                "inverter_ac_kw": 250.0,
                "mv_voltage_kv": 35.0,
            },
            tables=tables,
            terrain=terrain,
            options={
                "exclusion_zones": excl,
                "mv_collection": {"n_subfields": 3, "topology_mode": "daisy_chain", "max_tx_per_feeder": 2},
                "grading_piles": {"max_reveal_m": 2.0, "max_slope_deg": 6.0},
            },
        )
        self.assertIn("mv_collection", bom)
        self.assertIn("grading_piles", bom)
        self.assertEqual(bom["summary"]["mv_subfield_count"], 3)
        self.assertEqual(len(bom["routes"]["mv_transformers"]), 3)
        self.assertEqual(len(bom["routes"]["mv_routes"]), 3)
        self.assertTrue(any(it["category"] == "MV Cabling" for it in bom["bom_items"]))

        # SLD SVG & DXF
        svg = render_sld_svg(title="Hilly 10MW SLD", topology=bom["summary"], electrical_bom=bom)
        dxf_sld = render_sld_dxf(title="Hilly 10MW SLD", topology=bom["summary"], electrical_bom=bom)
        self.assertIn("MV TRANSFORMERS x3", svg)
        self.assertIn("MV TX x3 35kV", dxf_sld)

        # Excel Sheet 11 (Grading_Pile_BOM)
        wb = Workbook()
        added = append_bankable_sheets(
            wb, prim_econ={}, prim_fin={"currency": "USD"}, language="en", electrical_bom=bom,
        )
        self.assertIn("Electrical_BOM_Cables", added)
        self.assertIn("Grading_Pile_BOM", added)
        ws_gr = wb["Grading_Pile_BOM"]
        self.assertEqual(ws_gr["A5"].value, "Zero-Grading (Pile-Only)")
        self.assertEqual(ws_gr["A6"].value, "Balanced Cut-and-Fill")
        self.assertIn("SUM($B$10:$B$13)", str(ws_gr["C10"].value))

        # DXF export + lossless parse round-trip & WebGL2 HTML preview
        with tempfile.TemporaryDirectory(prefix="pvsyst_v029_") as td:
            ws_dir = Path(td)
            (ws_dir / "Results").mkdir()
            (ws_dir / "UserData").mkdir()
            dxf_res = export_pv_layout_dxf(
                workspace=ws_dir, output_name="layout_v029.dxf", tables=tables,
                exclusion_zones=excl, electrical_bom=bom, overwrite=True,
            )
            self.assertEqual(dxf_res["entity_counts"]["mv_transformers"], 3)
            self.assertEqual(dxf_res["entity_counts"]["mv_routes"], 3)
            # Round-trip via parse_ascii_dxf (reads workspace/UserData)
            rt_dxf = ws_dir / "UserData" / "layout_v029.dxf"
            rt_dxf.write_text(Path(dxf_res["dxf_path"]).read_text(encoding="ascii"), encoding="ascii")
            parsed = parse_ascii_dxf(ws_dir, "layout_v029.dxf")
            self.assertGreaterEqual(parsed["entity_counts"].get("LWPOLYLINE", 0), 3)

            prev_res = generate_interactive_preview_html(
                workspace=ws_dir, output_name="preview_v029.html", title="v0.29 Preview",
                scene={
                    "tables": tables,
                    "terrain_mesh": terrain,
                    "exclusion_zones": excl,
                    "table_grading_m": bom["grading_piles"]["table_grading_m"],
                    "mv_routes": bom["routes"]["mv_routes"],
                    "mv_transformers": bom["routes"]["mv_transformers"],
                },
                overwrite=True,
            )
            html_txt = Path(prev_res["preview_html_path"]).read_text(encoding="utf-8")
            self.assertIn("grading_cutfill", html_txt)
            self.assertIn("gradingHeatmapRgb", html_txt)
            self.assertIn("MV-TX-01", html_txt)
            self.assertEqual(bom["routes"]["transformer"]["id"], "MV-SUB-POI")

    def test_codex_r1_regressions_thin_barrier_cumulative_vdrop_tracker_and_validation(self) -> None:
        # 1. Thin 1m exclusion strip across full width must NEVER be crossed silently (must detour or mark unroutable)
        thin_barrier = [[[500.0, -500.0], [501.0, -500.0], [501.0, 500.0], [500.0, 500.0]]]
        for disable_rs in ("0", "1"):
            with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": disable_rs}):
                res_bar = plan_mv_collection_network(
                    inverters=[{"x": 0.0, "y": 0.0, "z": 0.0}],
                    inv_ac_kw=1000.0, substation=(1000.0, 0.0, 0.0),
                    exclusions=thin_barrier, mv_voltage_kv=35.0,
                )
                # Either detoured cleanly around y=+-500 or marked unroutable with empty points
                if res_bar["all_routable"]:
                    pts = res_bar["mv_routes"][0]["points"]
                    self.assertTrue(any(abs(p[1]) > 490.0 for p in pts))
                else:
                    self.assertFalse(res_bar["mv_vdrop_compliant"])
                    self.assertEqual(res_bar["mv_routes"][0]["points"], [])

        # 2. Completely encircled substation -> explicit unroutable + blocked DXF
        box_enc = [[[-5.0, -5.0], [5.0, -5.0], [5.0, 5.0], [-5.0, 5.0]]]
        res_unr = plan_mv_collection_network(
            inverters=[{"x": 100.0, "y": 0.0, "z": 0.0}], inv_ac_kw=1000.0,
            substation=(0.0, 0.0, 0.0), exclusions=box_enc, mv_voltage_kv=35.0,
        )
        self.assertFalse(res_unr["all_routable"])
        self.assertFalse(res_unr["mv_vdrop_compliant"])

        # 3. Daisy-chain cumulative feeder Vdrop compliance (not per-segment!)
        invs_dc = [
            {"x": 3000.0, "y": 0.0, "z": 0.0},
            {"x": 6000.0, "y": 0.0, "z": 0.0},
            {"x": 9000.0, "y": 0.0, "z": 0.0},
        ]
        res_dc = plan_mv_collection_network(
            inverters=invs_dc, inv_ac_kw=2600.0, substation=(0.0, 0.0, 0.0),
            mv_voltage_kv=10.0, n_subfields=3, topology_mode="daisy_chain",
            max_tx_per_feeder=4, max_mv_vdrop_pct=2.0,
        )
        sum_seg_vd = sum(r["vdrop_pct"] for r in res_dc["mv_routes"])
        self.assertAlmostEqual(res_dc["max_mv_vdrop_pct"], sum_seg_vd, places=2)
        if res_dc["max_mv_vdrop_pct"] > 2.0:
            self.assertFalse(res_dc["mv_vdrop_compliant"])
        else:
            self.assertTrue(res_dc["mv_vdrop_compliant"])

        # 4. Native 32.292 m tracker uses larg_shed_m as axis length (7 piles at 6m spacing, not 2!) & feasibility-first rec
        flat_pts = [(ix * 20.0, iy * 20.0, 100.0 + (10.0 if iy == 1 else 0.0)) for iy in range(4) for ix in range(4)]
        t_mesh = TerrainMesh(flat_pts, triangulate_2d(flat_pts))
        trk = {"origin_m": [20.0, 20.0, 101.5], "long_shed_m": 2.278, "larg_shed_m": 32.292, "axis_azimuth_deg": 0.0, "kind": "tracker"}
        gr_rs = optimize_terrain_grading_and_piles(tables=[trk], terrain=t_mesh, pile_spacing_m=6.0, max_reveal_m=2.2, max_slope_deg=0.0)
        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
            gr_py = optimize_terrain_grading_and_piles(tables=[trk], terrain=t_mesh, pile_spacing_m=6.0, max_reveal_m=2.2, max_slope_deg=0.0)
        self.assertEqual(gr_rs["total_piles"], 7)
        self.assertEqual(gr_rs["total_piles"], gr_py["total_piles"])
        self.assertEqual(gr_rs["pile_reveal_histogram"], gr_py["pile_reveal_histogram"])
        self.assertEqual(gr_rs["recommended_strategy"], "balanced_cut_fill")
        self.assertFalse(gr_rs["zero_grading"]["feasible"])
        self.assertTrue(gr_rs["balanced_cut_fill"]["feasible"])
        self.assertGreater(gr_rs["pile_reveal_histogram"]["<=1.5m"], 0)  # per-pile binning (not all in >3.0m!)

        # 5. Upfront validation rejects nonpositive voltage and zero feeder limit identically across backends
        for disable_rs in ("0", "1"):
            with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": disable_rs}):
                with self.assertRaises(ValueError):
                    plan_mv_collection_network(inverters=[{"x": 0, "y": 0}], inv_ac_kw=1000, substation=(20, 0, 0), mv_voltage_kv=-10.0)
                with self.assertRaises(ValueError):
                    plan_mv_collection_network(inverters=[{"x": 0, "y": 0}], inv_ac_kw=1000, substation=(20, 0, 0), max_tx_per_feeder=0)

        # 6. Half-grid tie Rust vs Python exact parity: (0,0) -> (100,1)
        p_rs = plan_mv_collection_network(inverters=[{"x": 0.0, "y": 0.0}], inv_ac_kw=1000.0, substation=(100.0, 1.0, 0.0))
        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
            p_py = plan_mv_collection_network(inverters=[{"x": 0.0, "y": 0.0}], inv_ac_kw=1000.0, substation=(100.0, 1.0, 0.0))
        self.assertEqual(p_rs["mv_routes"][0]["points"], p_py["mv_routes"][0]["points"])
        self.assertEqual(p_rs["total_mv_cable_m"], p_py["total_mv_cable_m"])

        # 7. _cabling_feedback propagates ground_layout exclusions into MV routing
        from types import SimpleNamespace
        from pvsyst_auto.workflows._cabling_feedback import maybe_run_design_cad_and_cabling
        ex = [[[45.0, -10.0], [55.0, -10.0], [55.0, 10.0], [45.0, 10.0]]]
        out_fb = maybe_run_design_cad_and_cabling(
            cli=SimpleNamespace(workspace=Path.cwd()), store=None,
            spec={"ground_layout": {"exclusion_zones": ex}}, result={},
            dxf_output_name="demo.dxf", dry_run=True,
            cabling_options={"inverter_positions": [[0, 0], [0, 2]], "transformer_position": [100, 0], "mv_collection": True},
        )
        pts_fb = out_fb["electrical_bom"]["mv_collection"]["mv_routes"][0]["points"]
        self.assertTrue(any(abs(p[1]) >= 10.0 for p in pts_fb))

        # 8. Full 2m segment-vs-polygon clearance guarantee & grading validation parity
        from pvsyst_auto.engineering._mv_collection import _segment_blocked_py
        near_excl = [[[35.0, -1.3], [39.0, -1.3], [39.0, 6.8], [35.0, 6.8]]]
        near_t = [[(p[0], p[1]) for p in near_excl[0]]]
        near_bb = [(35.0, 39.0, -1.3, 6.8)]
        for disable_rs in ("0", "1"):
            with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": disable_rs}):
                r_clr = plan_mv_collection_network(
                    inverters=[{"x": 0.0, "y": 0.0}], inv_ac_kw=1000.0,
                    substation=(100.0, 0.0, 0.0), exclusions=near_excl, mv_voltage_kv=35.0,
                )
                if r_clr["all_routable"]:
                    rpts = r_clr["mv_routes"][0]["points"]
                    for a, b in zip(rpts[:-1], rpts[1:]):
                        self.assertFalse(_segment_blocked_py((a[0], a[1]), (b[0], b[1]), near_t, near_bb, 1.99))
                with self.assertRaises(ValueError):
                    optimize_terrain_grading_and_piles(tables=[trk], terrain=t_mesh, pile_spacing_m=0.1)
                with self.assertRaises(ValueError):
                    optimize_terrain_grading_and_piles(tables=[trk], terrain=t_mesh, pile_steel_kg_per_m=-1.0)
                with self.assertRaises(ValueError):
                    optimize_terrain_grading_and_piles(tables=[trk], terrain=t_mesh, steel_unit_cost_usd_ton=-10.0)
                with self.assertRaises(ValueError):
                    optimize_terrain_grading_and_piles(tables=[trk], terrain=t_mesh, earthwork_unit_cost_usd_m3=-5.0)


if __name__ == "__main__":
    unittest.main()
