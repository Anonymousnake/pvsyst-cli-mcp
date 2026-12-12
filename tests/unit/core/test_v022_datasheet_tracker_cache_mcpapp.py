"""Unit & integration tests for v0.22.0: PDF/text datasheet extractor, 3D terrain-following trackers, sweep cache/surrogate, and MCP App ui:// resources."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pvsyst_auto.api.context import create_mcp_server
from pvsyst_auto.components.builder import build_sourced_component
from pvsyst_auto.components.datasheet_extract import extract_datasheet_draft
from pvsyst_auto.scene.terrain import build_terrain_mesh
from pvsyst_auto.scene.tracker_layout import (
    analyze_tracker_terrain_following,
    build_tracker_3d_shading,
    drape_tracker_tables_on_terrain,
)
from pvsyst_auto.workflows._sweep_cache import (
    _variant_fingerprint_context,
    compute_scenario_fingerprint,
    get_sweep_cache_dir,
    load_cached_scenario,
    persist_sweep_cache,
    run_surrogate_batch_sweep,
    select_surrogate_anchor_indices,
    store_cached_scenario,
    try_serve_cached_sweep,
)
from pvsyst_auto.workflows.batch import rank_batch_scenarios
from pvsyst_auto.workflows.preview_html import generate_interactive_preview_html

_SAMPLE_PAN_TEXT = """
LONGi Hi-MO 7 Bifacial Dual Glass Module
Model: LR7-72HGD-600M
Cell Technology: N-type TOPCon 144 half-cut cells
Maximum Power (Pmax): 600 W
Voltage at Maximum Power (Vmp): 44.12 V
Current at Maximum Power (Imp): 13.60 A
Open-Circuit Voltage (Voc): 52.45 V
Short-Circuit Current (Isc): 14.42 A
Maximum System Voltage: 1500 V
Bifaciality Factor: 80 %
Temperature Coefficient of Pmax: -0.28 %/C
Temperature Coefficient of Voc: -0.23 %/C
Temperature Coefficient of Isc: +0.045 %/C
Dimensions: 2382 x 1134 x 30 mm
Weight: 33.5 kg
"""

_SAMPLE_OND_TEXT = """
Sungrow String Inverter
Model: SG125HX-20
Rated AC Output Power: 125 kW
Maximum AC Output Power: 137.5 kW
Max. DC Input Voltage: 1500 V
MPPT Voltage Range: 500 - 1500 V
Rated AC Grid Voltage: 800 V
Max. Efficiency: 99.1 %
European Efficiency: 98.8 %
Number of MPPTs: 6
Max. Input Current per MPPT: 30 A
"""

_SAMPLE_BTR_TEXT = """
CATL LFP Energy Storage Rack
Model: EnerC-372kWh
Nominal Voltage: 1331.2 V
Nominal Capacity: 280 Ah
Nominal Energy: 372.7 kWh
Cell Internal Resistance: 0.25 mOhm
Round-Trip Efficiency: 94.5 %
Cycle Life: 8000 cycles
"""


class TestV022DatasheetTrackerCacheMcpApp(unittest.TestCase):
    def test_datasheet_extract_pan_ond_btr_physics_provenance_and_cli(self) -> None:
        pan = extract_datasheet_draft(component_type="PAN", datasheet_text=_SAMPLE_PAN_TEXT)
        self.assertEqual(pan["status"], "ready")
        self.assertEqual(pan["manufacturer"], "LONGi")
        self.assertEqual(pan["model"], "LR7-72HGD-600M")
        self.assertEqual(pan["metadata"]["cell_technology"], "topcon")
        self.assertAlmostEqual(pan["extracted_fields"]["PNom"]["value"], 600.0)
        self.assertAlmostEqual(pan["extracted_fields"]["Vmp"]["value"], 44.12)
        self.assertAlmostEqual(pan["extracted_fields"]["ISC"]["value"], 14.42)
        self.assertEqual(pan["metadata"]["inferred_half_cut_cells"]["NCelS"], 72)
        self.assertEqual(pan["metadata"]["inferred_half_cut_cells"]["NCelP"], 2)

        ond = extract_datasheet_draft(component_type="OND", datasheet_text=_SAMPLE_OND_TEXT)
        self.assertEqual(ond["status"], "ready")
        self.assertEqual(ond["manufacturer"], "Sungrow")
        self.assertAlmostEqual(ond["extracted_fields"]["PNomConv"]["value"], 125.0)
        self.assertAlmostEqual(ond["extracted_fields"]["VMppMin"]["value"], 500.0)
        self.assertAlmostEqual(ond["extracted_fields"]["VMPPMax"]["value"], 1500.0)
        self.assertEqual(ond["extracted_fields"]["NbMPPT"]["value"], 6.0)
        # Per-MPPT current must NOT be wrongly stored as inverter-wide IDCMax!
        self.assertNotIn("IDCMax", ond["extracted_fields"])
        self.assertAlmostEqual(ond["metadata"]["max_input_current_per_mppt_a"], 30.0)

        btr = extract_datasheet_draft(component_type="BTR", datasheet_text=_SAMPLE_BTR_TEXT)
        self.assertEqual(btr["status"], "ready")
        self.assertEqual(btr["manufacturer"], "CATL")
        self.assertEqual(btr["metadata"]["chemistry"], "LFP")
        self.assertAlmostEqual(btr["extracted_fields"]["EnergyKWh"]["value"], 372.7)
        # Round-trip energy efficiency must NOT be conflated with coulombic EfficI!
        self.assertNotIn("EfficI", btr["extracted_fields"])
        self.assertAlmostEqual(btr["metadata"]["round_trip_efficiency_pct"], 94.5)

        # End-to-end strict provenance verification through build_sourced_component(dry_run=True) for PAN/OND/BTR
        from pvsyst_auto.components.store import ComponentStore
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            for sub in ("PVmodules", "Inverters", "Batteries"):
                (ws / "ComposPV" / sub).mkdir(parents=True)
            (ws / "Results").mkdir(parents=True)
            store = ComponentStore(ws)
            for ctype, draft in (("PAN", pan), ("OND", ond), ("BTR", btr)):
                built = build_sourced_component(
                    store,
                    component_type=ctype,
                    new_name=f"test_{ctype.lower()}.{ctype}",
                    manufacturer=draft["manufacturer"],
                    model=draft["model"],
                    sources=draft["sources"],
                    declarations=draft["declarations"],
                    dry_run=True,
                )
                self.assertEqual(built["issues"], [], f"{ctype} had issues: {built['issues']}")
                self.assertEqual(built["stage"], "preview", f"{ctype} stage unexpected: {built}")
                self.assertIn(built["status"], ("preview", "ready", "needs_review"), f"{ctype} failed: {built}")

        # Physics mismatch detected (Vmp*Imp != PNom)
        bad_pan = extract_datasheet_draft(
            component_type="PAN",
            datasheet_text=_SAMPLE_PAN_TEXT.replace("600 W", "850 W"),
        )
        self.assertEqual(bad_pan["status"], "needs_review")
        self.assertTrue(any("differs from PNom" in msg for msg in bad_pan["physics_issues"]))

        # Scanned/empty PDF text triggers structured LLM vision gap handoff
        scanned = extract_datasheet_draft(component_type="PAN", datasheet_text="   [scan]   ")
        self.assertEqual(scanned["status"], "needs_ocr_or_vision")
        self.assertIn("llm_vision_handoff", scanned)
        self.assertEqual(scanned["missing_required_fields"], ["PNom", "Vmp", "Imp", "Voc", "ISC"])

        # File-based datasheet extraction works end-to-end
        with tempfile.TemporaryDirectory() as td:
            ds_file = Path(td) / "longi.md"
            ds_file.write_text(_SAMPLE_PAN_TEXT, encoding="utf-8")
            saved = extract_datasheet_draft(component_type="PAN", datasheet_path=ds_file)
            self.assertEqual(saved["status"], "ready")
            self.assertAlmostEqual(saved["extracted_fields"]["PNom"]["value"], 600.0)

    def test_3d_articulated_terrain_following_trackers_continuity_and_conservation(self) -> None:
        # Undulating terrain: ridge in Y + east-west cross slope in X
        pts = [
            [float(x), float(y), round(0.12 * x + 2.5 * (1.0 - ((y - 50.0) / 50.0) ** 2), 3)]
            for x in range(0, 101, 20)
            for y in range(0, 101, 20)
        ]
        mesh = build_terrain_mesh({"points": pts})
        # Use 28 modules (not divisible by 3!) to prove exact DC module conservation across 3 segments
        base_tables = [
            {"name": "TR_01", "origin_m": [30.0, 50.0, 0.0], "long_shed_m": 2.2, "larg_shed_m": 60.0, "axis_azimuth_deg": 0.0, "axis_tilt_deg": 0.0, "module_rows": 1, "module_columns": 28, "module_count": 28},
            {"name": "TR_02", "origin_m": [60.0, 50.0, 0.0], "long_shed_m": 2.2, "larg_shed_m": 60.0, "axis_azimuth_deg": 0.0, "axis_tilt_deg": 0.0, "module_rows": 1, "module_columns": 28, "module_count": 28},
        ]
        segs = drape_tracker_tables_on_terrain(
            base_tables, mesh, ground_clearance_m=1.5, follow_slope=True,
            max_axis_tilt_deg=15.0, articulated_segments=3, max_joint_angle_deg=2.5,
        )
        self.assertEqual(len(segs), 6)  # 2 trackers x 3 articulated segments
        self.assertTrue(all(s["joint_angle_deg"] <= 2.5 + 1e-6 for s in segs))
        # Exact DC module count conservation: 28 + 28 == 56 (10 + 9 + 9 per tracker)
        self.assertEqual(sum(s["module_count"] for s in segs[:3]), 28)
        self.assertEqual(sum(s["module_columns"] for s in segs[:3]), 28)
        self.assertEqual(sum(s["module_count"] for s in segs), 56)
        # Continuous endpoint-connected joints: zero vertical gap between consecutive segments!
        for k in (0, 1, 3, 4):
            self.assertAlmostEqual(segs[k]["joint_z_end_m"], segs[k + 1]["joint_z_start_m"], places=3)
        # Segments along the ridge have opposite tilt signs (upslope south half, downslope north half)
        self.assertGreater(segs[0]["axis_tilt_deg"], 0.0)
        self.assertLess(segs[2]["axis_tilt_deg"], 0.0)

        # Build 3D shading directly with articulated_segments=3 and confirm ListeObjets matches work_tables + terrain
        lines, summary = build_tracker_3d_shading(
            base_tables, module_name="Mod.PAN", module_width_m=1.1, module_length_m=2.2,
            terrain_mesh=mesh, terrain_opts={"articulated_segments": 3, "max_joint_angle_deg": 2.5, "pitch_m": 6.0},
        )
        self.assertTrue(any("ListeObjets, list of=7 TShdObject" in ln for ln in lines))  # 6 segments + 1 terrain
        self.assertEqual(summary["tracker_count"], 6)
        self.assertEqual(summary["input_tracker_count"], 2)
        audit = summary["terrain_following_audit"]
        self.assertGreater(audit["max_abs_cross_slope_deg"], 5.0)
        self.assertGreater(audit["slope_plane_pitch_m"], 6.0)  # pitch / cos(beta) > pitch
        self.assertGreater(audit["inter_row_vertical_step_m"], 0.5)  # pitch * tan(beta) > 0
        self.assertIn(audit["slope_shading_risk"], ("moderate", "high"))

        # Slope exceedance avoidance filters out trackers on steep 22 deg cliff
        cliff_pts = [[float(x), float(y), round(0.40 * y, 3)] for x in range(0, 81, 20) for y in range(0, 101, 20)]
        cliff_mesh = build_terrain_mesh({"points": cliff_pts})
        filtered = drape_tracker_tables_on_terrain(
            base_tables, cliff_mesh, max_axis_tilt_deg=10.0, avoid_exceeding_slope=True,
        )
        self.assertEqual(len(filtered), 0)

    def test_sweep_cache_isolation_invalidation_and_real_rank_surrogate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "ws"
            state_dir = Path(td) / "state"
            (ws / "Projects").mkdir(parents=True)
            (ws / "Meteo").mkdir(parents=True)
            (ws / "ComposPV" / "PVmodules").mkdir(parents=True)
            (ws / "Sites").mkdir(exist_ok=True)
            (ws / "Sites/Demo.SIT").write_text("SITE_V1")
            (ws / "ComposPV/Inverters").mkdir(exist_ok=True)
            (ws / "ComposPV/Inverters/Inv.OND").write_text("INV_V1")
            (ws / "Projects" / "Demo.PRJ").write_text("SiteFile=Demo.SIT\nMeteoFileName=Demo.MET\n", encoding="utf-8")
            (ws / "Projects" / "Demo.VC1").write_text("Version=8.1.7\nNomF=ModA.PAN\nGInverter=Inv.OND\n", encoding="utf-8")
            met_path = ws / "Meteo" / "Demo.MET"
            pan_path = ws / "ComposPV" / "PVmodules" / "ModA.PAN"
            met_path.write_text("MET_V1\n", encoding="utf-8")
            pan_path.write_text("PAN_V1\n", encoding="utf-8")

            class _FakeCli:
                workspace = ws
                def version(self) -> str:
                    return "PVsystCLI 8.1.7 (rev. 49382)"

            cli = _FakeCli()
            with patch.dict(os.environ, {"PVSYST_STATE_DIR": str(state_dir)}):
                cdir = get_sweep_cache_dir(ws)
                self.assertTrue(cdir.resolve().is_relative_to(state_dir.resolve()))
                self.assertFalse((ws / "sweep_cache").exists())

                # Real batch.py expanded schema (id / parameters / comment) + real rank_batch_scenarios!
                exp_rows = [
                    {"id": "SIM_1", "parameters": {"tilt": 20.0}, "comment": "t20"},
                    {"id": "SIM_2", "parameters": {"tilt": 30.0}, "comment": "t30"},
                ]
                cached_miss, fps_v1 = try_serve_cached_sweep(
                    cli, proj="Demo.PRJ", var="VC1", expanded=exp_rows, res_vars=["E_Grid", "PR"],
                    sort_metric="E_Grid", sort_descending=True, base_result={"status": "ready"},
                    preflight_warnings=[], rank_fn=rank_batch_scenarios,
                )
                self.assertIsNone(cached_miss)
                fake_final = {
                    "status": "completed",
                    "ranked_scenarios": [
                        {"id": "SIM_2", "values": {"E_Grid": 150000.0, "PR": 0.85}},
                        {"id": "SIM_1", "values": {"E_Grid": 140000.0, "PR": 0.83}},
                    ],
                }
                self.assertEqual(persist_sweep_cache(ws, fingerprints=fps_v1, final_result=fake_final, expanded=exp_rows), 2)

                cached_hit, _ = try_serve_cached_sweep(
                    cli, proj="Demo.PRJ", var="VC1", expanded=exp_rows, res_vars=["E_Grid", "PR"],
                    sort_metric="E_Grid", sort_descending=True, base_result={"status": "ready"},
                    preflight_warnings=[], rank_fn=rank_batch_scenarios,
                )
                self.assertIsNotNone(cached_hit)
                self.assertTrue(cached_hit["cache_used"])
                self.assertFalse(cached_hit["cli_invoked"])
                self.assertEqual(cached_hit["best_scenario"]["id"], "SIM_2")
                self.assertAlmostEqual(cached_hit["best_scenario"]["values"]["E_Grid"], 150000.0)

                # Mutating referenced .MET or .PAN MUST bust the cache fingerprint!
                _, deps_before, _ = _variant_fingerprint_context(cli, "Demo.PRJ", "VC1")
                self.assertIn("Meteo/Demo.MET", deps_before)
                self.assertIn("ComposPV/PVmodules/ModA.PAN", deps_before)
                pan_path.write_text("PAN_V2_CHANGED\n", encoding="utf-8")
                cached_after_pan, _ = try_serve_cached_sweep(
                    cli, proj="Demo.PRJ", var="VC1", expanded=exp_rows, res_vars=["E_Grid", "PR"],
                    sort_metric="E_Grid", sort_descending=True, base_result={"status": "ready"},
                    preflight_warnings=[], rank_fn=rank_batch_scenarios,
                )
                self.assertIsNone(cached_after_pan)

                # Test LRU eviction cap
                for i in range(5):
                    fp_i = compute_scenario_fingerprint(variant_bytes=b"V", scenario_params={"tilt": i}, result_variables=["E_Grid"])
                    store_cached_scenario(ws, fingerprint=fp_i, metrics={"E_Grid": float(i)}, scenario_params={"tilt": i}, max_entries=3)
                self.assertLessEqual(len(list(cdir.glob("*.json"))), 3)

        # Two-stage surrogate coarse screening using REAL batch.py row schema + REAL rank_batch_scenarios
        scenarios = [
            {"id": f"SIM_{i * 5 + j + 1}", "parameters": {"tilt": 10 + i * 5, "pitch": 4 + j * 1.5}, "comment": ""}
            for i in range(5)
            for j in range(5)
        ]

        def _true_yield(p: dict) -> float:
            return 100000.0 - 45.0 * ((p["tilt"] - 25.0) ** 2) - 800.0 * ((p["pitch"] - 8.5) ** 2)

        def _mock_run(sub_expanded: list[dict], _tag: str) -> list[dict]:
            return [{"id": sc["id"], "parameters": sc["parameters"], "values": {"E_Grid": _true_yield(sc["parameters"])}} for sc in sub_expanded]

        anchors = select_surrogate_anchor_indices([s["parameters"] for s in scenarios], n_anchors=6)
        self.assertEqual(len(anchors), 6)
        sr_res = run_surrogate_batch_sweep(
            run_subset_fn=_mock_run, expanded=scenarios, sort_metric="E_Grid", sort_descending=True,
            surrogate_top_k=3, base_result={"status": "blocked"}, preflight_warnings=[],
            rank_fn=rank_batch_scenarios,
        )
        self.assertEqual(sr_res["status"], "completed")
        self.assertGreater(sr_res["surrogate_screening"]["cli_calls_saved"], 12)
        self.assertGreaterEqual(sr_res["best_scenario"]["values"]["E_Grid"], 99000.0)

    def test_mcp_app_ui_resources_confinement_bridge_and_zero_new_tools(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "Results").mkdir()
            prev = generate_interactive_preview_html(
                workspace=ws, output_name="demo_app.html", title="MCP App Test",
                scene={"site_polygon": [[0, 0], [50, 0], [50, 40], [0, 40]]}, overwrite=True,
            )
            self.assertTrue(Path(prev["preview_html_path"]).is_file())
            # Place a newer arbitrary non-preview HTML file in Results/ to verify preview/latest ignores it!
            non_prev = ws / "Results" / "plain_report.html"
            non_prev.write_text("<html><body>plain bankable report</body></html>", encoding="utf-8")

            with patch.dict(os.environ, {"PVSYST_WORKSPACE": str(ws)}):
                server = create_mcp_server()

                async def _inspect() -> tuple[int, dict, list, str, str, bool]:
                    tools = await server.list_tools()
                    meta_map = {t.name: t.meta for t in tools}
                    resources = await server.list_resources()
                    res_list = [(str(r.uri), r.mime_type) for r in resources]
                    latest = await server.read_resource("ui://pvsyst/preview/latest")
                    named = await server.read_resource("ui://pvsyst/preview/demo_app.html")
                    latest_txt = latest[0].content if isinstance(latest, list) else str(latest)
                    named_txt = named[0].content if isinstance(named, list) else str(named)
                    plain = await server.read_resource("ui://pvsyst/preview/plain_report.html")
                    plain_txt = plain[0].content if isinstance(plain, list) else str(plain)
                    blocked_non_preview = "plain bankable report" not in plain_txt
                    return len(tools), meta_map, res_list, latest_txt, named_txt, blocked_non_preview

                n_tools, meta_map, res_list, latest_txt, named_txt, blocked_non_preview = asyncio.run(_inspect())
                self.assertEqual(n_tools, 24)  # Strict 24-tool default budget preserved!
                self.assertEqual((meta_map["pvsyst_generate_report"] or {}).get("ui", {}).get("resourceUri"), "ui://pvsyst/preview/latest")
                self.assertEqual((meta_map["pvsyst_simulate_design"] or {}).get("ui", {}).get("resourceUri"), "ui://pvsyst/preview/latest")
                self.assertIn(("ui://pvsyst/preview/latest", "text/html;profile=mcp-app"), res_list)
                self.assertIn("MCP App Test", latest_txt)
                self.assertIn("MCP App Test", named_txt)
                self.assertIn("ui/initialize", latest_txt)
                self.assertIn("ui/notifications/tool-result", latest_txt)
                self.assertTrue(blocked_non_preview)

                # Also verify full 34-tool server exposes pvsyst_simulate_design MCP App _meta
                all_srv = create_mcp_server("all")
                all_tools = asyncio.run(all_srv.list_tools())
                self.assertEqual(len(all_tools), 34)
                all_meta = {t.name: t.meta for t in all_tools}
                self.assertEqual((all_meta["pvsyst_simulate_design"] or {}).get("ui", {}).get("resourceUri"), "ui://pvsyst/preview/latest")

    def test_codex_r2_regressions(self) -> None:
        # 1. Datasheet model override mismatch MUST NOT certify wrong model as ready
        mismatch = extract_datasheet_draft(component_type="PAN", datasheet_text=_SAMPLE_PAN_TEXT, model="LR7-72HGD-625M")
        self.assertEqual(mismatch["status"], "needs_review")
        self.assertTrue(any("does not match detected datasheet model" in m for m in mismatch["physics_issues"]))
        self.assertEqual(mismatch["sources"]["datasheet_extract"].get("model"), "LR7-72HGD-600M")

        # 2. Battery 50% DoD cycle life MUST NOT be certified as CycleLife80DOD; NMC chemistry detected accurately
        nmc_text = _SAMPLE_BTR_TEXT.replace("CATL LFP", "LG NMC").replace("8000 cycles", "8000 cycles at 50% DoD")
        nmc = extract_datasheet_draft(component_type="BTR", datasheet_text=nmc_text)
        self.assertEqual(nmc["metadata"]["chemistry"], "NMC")
        self.assertNotIn("CycleLife80DOD", nmc["extracted_fields"])
        self.assertEqual(nmc["metadata"].get("cycle_life_cycles"), 8000)

        # 3. Joint clamping causing below-grade tracker collision MUST be caught and rejected under avoid_exceeding_slope
        # Flat south half (y <= 20: z = 0) transitioning to 10-deg upslope north half (y > 20: z = tan(10)*(y-20))
        import math
        slope_pts = [
            [float(x), float(y), round(0.0 if y <= 20 else math.tan(math.radians(10.0)) * (y - 20.0), 3)]
            for x in range(0, 61, 20)
            for y in range(0, 61, 10)
        ]
        slope_mesh = build_terrain_mesh({"points": slope_pts})
        tbl = [{"name": "T1", "origin_m": [30.0, 30.0, 0.0], "long_shed_m": 2.2, "larg_shed_m": 60.0, "axis_azimuth_deg": 0.0, "axis_tilt_deg": 0.0, "module_rows": 1, "module_columns": 30, "module_count": 30}]
        unfiltered = drape_tracker_tables_on_terrain(tbl, slope_mesh, ground_clearance_m=1.5, articulated_segments=3, max_joint_angle_deg=2.0, avoid_exceeding_slope=False)
        self.assertTrue(any(s["ground_collision"] for s in unfiltered))
        rejected = drape_tracker_tables_on_terrain(tbl, slope_mesh, ground_clearance_m=1.5, articulated_segments=3, max_joint_angle_deg=2.0, avoid_exceeding_slope=True)
        self.assertEqual(len(rejected), 0)

        # 4. get_sweep_cache_dir works cleanly when PVSYST_STATE_DIR is unset (no TypeError, zero workspace pollution)
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "ws"
            (ws / "Projects").mkdir(parents=True)
            (ws / "ComposPV" / "Batteries").mkdir(parents=True)
            (ws / "ComposPV" / "Gensets").mkdir(parents=True)
            (ws / "Sites").mkdir(exist_ok=True)
            (ws / "Sites/S.SIT").write_text("SITE_V1")
            (ws / "Projects" / "P.PRJ").write_text("SiteFile=S.SIT\n", encoding="utf-8")
            (ws / "Projects" / "P.VC1").write_text("BatteryFile=B1.BTR\nGensetFile=G1.GEN\n", encoding="utf-8")
            (ws / "ComposPV" / "Batteries" / "B1.BTR").write_text("BTR_V1\n", encoding="utf-8")
            (ws / "ComposPV" / "Gensets" / "G1.GEN").write_text("GEN_V1\n", encoding="utf-8")
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("PVSYST_STATE_DIR", None)
                cdir = get_sweep_cache_dir(ws)
                self.assertTrue(cdir.is_dir())
                self.assertFalse(cdir.is_relative_to(ws))
            class _Cli:
                workspace = ws
                def version(self) -> str:
                    return "8.1.7"
            _, deps, _ = _variant_fingerprint_context(_Cli(), "P.PRJ", "VC1")
            self.assertIn("ComposPV/Batteries/B1.BTR", deps)
            self.assertIn("ComposPV/Gensets/G1.GEN", deps)
            self.assertNotEqual(deps["ComposPV/Gensets/G1.GEN"], "missing")

        # 5. Surrogate screening surfaces failed Stage-2 Top-K verification instead of reporting completed
        cands = [{"id": f"SIM_{i + 1}", "parameters": {"tilt": 10.0 + i * 2.0}, "comment": ""} for i in range(12)]
        def _fail_topk(sub: list[dict], tag: str) -> list[dict]:
            if tag == "topk":
                return []
            return [{"id": s["id"], "parameters": s["parameters"], "values": {"E_Grid": 1000.0 - (s["parameters"]["tilt"] - 21.0) ** 2}} for s in sub]
        sr_fail = run_surrogate_batch_sweep(
            run_subset_fn=_fail_topk, expanded=cands, sort_metric="E_Grid", sort_descending=True,
            surrogate_top_k=3, base_result={"status": "blocked"}, preflight_warnings=[], rank_fn=rank_batch_scenarios,
        )
        self.assertIn(sr_fail["status"], ("failed", "needs_review"))
        self.assertTrue(sr_fail["failed_scenarios"])
        self.assertTrue(sr_fail["issues"])


if __name__ == "__main__":
    unittest.main()
