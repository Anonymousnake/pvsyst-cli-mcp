"""Unit & dual-backend parity tests for v0.26.0:
  1. Real-scene 3D SAH-BVH per-table annual shading in PVsyst native frame (+X West, +Y South) Rust vs Python parity.
  2. Deterministic capacity-balanced shade-aware MPPT clustering Rust vs Python parity & variance reduction.
  3. Native .VC0/.SHD obstacle & DEM mesh extraction via report_layout feeding run_physics_bvh_batch_sweep.
  4. Native PVsyst obstacle specs (building origin_m, wall, tree, indexed mesh), dome two-face & tracker rotation.
  5. Divisibility-exact subarray_allocations + real multi-subarray .VC0 synthesis + WebGL2 non-quad & 12-color heatmap.
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from pvsyst_auto.workflows._bvh_surrogate import generate_clear_sky_meteo, run_physics_bvh_batch_sweep
from pvsyst_auto.workflows._shade_mppt import (
    analyze_scene_annual_shading,
    build_shade_aware_explicit_subarrays,
    extract_spec_3d_scene_geometry,
    extract_variant_3d_obstacles,
    plan_shade_aware_mppt_grouping,
)
from pvsyst_auto.workflows.preview_html import generate_interactive_preview_html


def _make_sample_scene_with_south_east_building() -> tuple[list[dict], list[dict]]:
    """4x4 grid of south-facing PV tables in PVsyst native frame (+X West, +Y South) with an east (-X) building."""
    tables: list[dict] = []
    for row in range(4):
        for col in range(4):
            tables.append({
                "x": col * 8.0,
                "y": row * 7.0,
                "z": 1.0,
                "width_m": 6.0,
                "depth_m": 2.3,
                "tilt_deg": 25.0,
                "azimuth_deg": 0.0,
            })
    # Tall east-side building at x=-6m (-X is East in PVsyst native frame) shading col 0 & col 1 in morning
    obstacles = [
        {"kind": "building", "name": "EastBldg", "origin_m": [-10.0, -2.0, 0.0], "length_m": 6.0, "width_m": 32.0, "height_m": 18.0},
    ]
    return tables, obstacles


class TestV026SceneBvhShadeMppt(unittest.TestCase):
    def _run_with_backend(self, disable_rust: bool, fn):
        prev = os.environ.get("PVSYST_DISABLE_RUST")
        try:
            os.environ["PVSYST_DISABLE_RUST"] = "1" if disable_rust else "0"
            return fn()
        finally:
            if prev is None:
                os.environ.pop("PVSYST_DISABLE_RUST", None)
            else:
                os.environ["PVSYST_DISABLE_RUST"] = prev

    def test_pvsyst_native_frame_south_wall_vs_north_wall_and_parity(self) -> None:
        # Codex R1 #4 regression: PVsyst native frame (+X West, +Y South) -> wall at y=+10 (South) blocks sun heavily;
        # wall at y=-10 (North) barely blocks sun!
        quads, _, _, trk_m, _ = extract_spec_3d_scene_geometry(
            [{"origin_m": [0.0, 0.0, 1.0], "long_shed_m": 4.0, "larg_shed_m": 3.0, "tilt_deg": 30.0, "azimuth_deg": 0.0}]
        )
        ghi, dhi, _ = generate_clear_sky_meteo(35.0, n_hours=168)
        _, _, obs_south, _, _ = extract_spec_3d_scene_geometry([], [{"x": 0.0, "y": 10.0, "w": 60.0, "d": 2.0, "h": 40.0}])
        _, _, obs_north, _, _ = extract_spec_3d_scene_geometry([], [{"x": 0.0, "y": -10.0, "w": 60.0, "d": 2.0, "h": 40.0}])

        for disable_rust in (False, True):
            s_loss, _, _, _ = self._run_with_backend(
                disable_rust,
                lambda: analyze_scene_annual_shading(
                    latitude_deg=35.0, table_quads=quads, obstacle_tris=obs_south,
                    ghi=ghi, dhi=dhi, pvsyst_frame=True, tracker_meta=trk_m,
                ),
            )
            n_loss, _, _, _ = self._run_with_backend(
                disable_rust,
                lambda: analyze_scene_annual_shading(
                    latitude_deg=35.0, table_quads=quads, obstacle_tris=obs_north,
                    ghi=ghi, dhi=dhi, pvsyst_frame=True, tracker_meta=trk_m,
                ),
            )
            self.assertGreater(s_loss[0], 70.0)
            self.assertLess(n_loss[0], 5.0)

    def test_real_scene_bvh_shading_and_mppt_clustering_exact_parity(self) -> None:
        tables, obstacles = _make_sample_scene_with_south_east_building()
        ghi, dhi, _ = generate_clear_sky_meteo(35.0, n_hours=120)
        terrain_mesh = {
            "vertices": [(-15.0, -10.0, 0.0), (50.0, -10.0, 0.0), (50.0, 40.0, 0.0), (-15.0, 40.0, 0.0)],
            "triangles": [(0, 1, 2), (0, 2, 3)],
        }

        rs_plan = self._run_with_backend(
            False,
            lambda: plan_shade_aware_mppt_grouping(
                tables=tables, obstacles=obstacles, terrain_mesh=terrain_mesh,
                latitude_deg=35.0, n_groups=2, ghi=ghi, dhi=dhi, samples_per_table=5,
            ),
        )
        py_plan = self._run_with_backend(
            True,
            lambda: plan_shade_aware_mppt_grouping(
                tables=tables, obstacles=obstacles, terrain_mesh=terrain_mesh,
                latitude_deg=35.0, n_groups=2, ghi=ghi, dhi=dhi, samples_per_table=5,
            ),
        )
        self.assertEqual(py_plan["backend"], "python_bvh")
        self.assertTrue(rs_plan["enabled"])
        self.assertEqual(rs_plan["table_count"], 16)
        self.assertGreater(rs_plan["obstacle_triangles"], 10)
        self.assertEqual(rs_plan["table_mppt_group"], py_plan["table_mppt_group"])
        self.assertAlmostEqual(rs_plan["overall_beam_loss_pct"], py_plan["overall_beam_loss_pct"], delta=1e-2)
        self.assertAlmostEqual(rs_plan["variance_reduction_pct"], py_plan["variance_reduction_pct"], delta=1e-1)
        for rl, pl in zip(rs_plan["table_shading_pct"], py_plan["table_shading_pct"]):
            self.assertAlmostEqual(rl, pl, delta=1e-2)

        # Easternmost column (col=0, indices 0,4,8,12 nearest EastBldg at x=-10..-4) must be shaded much more than west col=3
        east_avg = sum(rs_plan["table_shading_pct"][i] for i in (0, 4, 8, 12)) / 4.0
        west_avg = sum(rs_plan["table_shading_pct"][i] for i in (3, 7, 11, 15)) / 4.0
        self.assertGreater(east_avg, west_avg + 5.0)
        self.assertLess(
            rs_plan["group_summary"][0]["mean_annual_shading_pct"],
            rs_plan["group_summary"][1]["mean_annual_shading_pct"],
        )
        self.assertGreater(rs_plan["variance_reduction_pct"], 40.0)

    def test_native_vc0_genobject_obstacles_and_indexed_mesh_specs(self) -> None:
        # Codex R1 #5 regression: native pvShdGenObject with DOrigine + -1-delimited Faces + indexed mesh spec
        indexed_obs = {
            "kind": "mesh",
            "name": "SouthTower",
            "vertices": [[-20.0, 12.0, 0.0], [20.0, 12.0, 0.0], [20.0, 12.0, 30.0], [-20.0, 12.0, 30.0]],
            "triangles": [[0, 1, 2], [0, 2, 3]],
        }
        _, _, tris_m, _, _ = extract_spec_3d_scene_geometry([], [indexed_obs])
        self.assertEqual(len(tris_m), 2)

        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            proj_dir = ws / "Projects"
            proj_dir.mkdir(parents=True)
            (proj_dir / "ObsSite.PRJ").write_text("Latitude=35.0\n", encoding="utf-8")
            # Native PVsyst pvShdGenObject on South (+Y = +15m) with -1-delimited Faces
            (proj_dir / "ObsSite.VC0").write_text(
                "PVObject_=pvCommercial\n"
                "  PlaneTilt=25.0\n"
                "  PlaneAzimut=0.0\n"
                "  PVObject_Ombrage=pvShading\n"
                "    ListeObjets=Start\n"
                "      PVObject_1=pvShdGenObject\n"
                "        Comment=SouthWall\n"
                "        DOrigine=0.0,15.0,0.0\n"
                "        Point_0=-40.0,0.0,0.0\n"
                "        Point_1=40.0,0.0,0.0\n"
                "        Point_2=40.0,0.0,30.0\n"
                "        Point_3=-40.0,0.0,30.0\n"
                "        Faces=0,1,2,3,-1\n"
                "      End of PVObject pvShdGenObject\n"
                "    End of ListeObjets\n"
                "  End of PVObject pvShading\n"
                "End of PVObject pvCommercial\n",
                encoding="utf-8",
            )
            tris = extract_variant_3d_obstacles(ws, "ObsSite.PRJ", "VC0")
            self.assertEqual(len(tris), 2)

            class _FakeCli:
                workspace = ws

            out = run_physics_bvh_batch_sweep(
                cli=_FakeCli(), proj="ObsSite.PRJ", var="VC0",
                run_subset_fn=lambda s, t: [{"id": x["id"], "values": {"E_Grid": 1000.0}} for x in s],
                expanded=[
                    {"id": "SIM_1", "parameters": {"plane_tilt": 20.0}},
                    {"id": "SIM_2", "parameters": {"plane_tilt": 35.0}},
                ],
                sort_metric="E_Grid", sort_descending=True, surrogate_top_k=1,
                base_result={"status": "ready", "issues": []}, preflight_warnings=[],
                rank_fn=lambda p, e, sort_by, sort_descending: {
                    "ranked_scenarios": p["scenarios"], "best_scenario": p["scenarios"][0], "failed_scenarios": [],
                },
            )
            scr = out["surrogate_screening"]
            self.assertEqual(scr["scene_obstacle_triangles"], 2)
            # Native south wall (+Y=15m) transformed to ENU (-Y=-15m) blocks low winter/midday sun
            self.assertGreater(scr["surrogate_predictions"][0]["ShdBeamLoss_pred_pct"], 25.0)

    def test_divisibility_allocator_dome_tracker_and_webgl2_nonquad_12colors(self) -> None:
        # Codex R1 #2 regression: 16 strings / 4 inverters / 2 MPPTs -> EVERY subarray satisfies n_string_ch % n_inv_mppt == 0
        g_60_40 = [
            {"label": "MPPT_1_Unshaded", "table_share": 0.6},
            {"label": "MPPT_2_Shaded", "table_share": 0.4},
        ]
        subs_ded, err_ded = build_shade_aware_explicit_subarrays(
            group_summary=g_60_40, n_mod_serie=20, total_strings=16, total_inverters=4, mppt_per_inverter=2,
        )
        self.assertIsNone(err_ded)
        self.assertIsNotNone(subs_ded)
        self.assertEqual(sum(s["n_string_ch"] for s in subs_ded), 16)
        self.assertEqual(sum(s["n_inverter"] for s in subs_ded), 4)
        for s in subs_ded:
            self.assertEqual(s["n_inv_mppt"] % s["n_inverter"], 0)
            self.assertEqual(s["n_string_ch"] % s["n_inv_mppt"], 0)
            self.assertIn("comment", s)

        # Shared multi-MPPT inverter: 2 inverters x 4 MPPTs = 8 MPPTs, 16 strings -> 3 groups
        g3 = [{"label": f"MPPT_{i}", "table_share": 1 / 3} for i in range(1, 4)]
        subs_sh, err_sh = build_shade_aware_explicit_subarrays(
            group_summary=g3, n_mod_serie=20, total_strings=16, total_inverters=2, mppt_per_inverter=4,
        )
        self.assertIsNone(err_sh)
        self.assertEqual(sum(s["n_inv_mppt"] for s in subs_sh), 8)
        for s in subs_sh:
            self.assertEqual(s["n_inv_mppt"] % s["n_inverter"], 0)
            self.assertEqual(s["n_string_ch"] % s["n_inv_mppt"], 0)
            self.assertEqual(s["power_sharing_inverter_id"], 0)

        # Indivisible string count returns None with clear infeasibility reason
        subs_bad, err_bad = build_shade_aware_explicit_subarrays(
            group_summary=g_60_40, n_mod_serie=20, total_strings=15, total_inverters=4, mppt_per_inverter=2,
        )
        self.assertIsNone(subs_bad)
        self.assertIsNotNone(err_bad)
        self.assertIn("not divisible", err_bad)

        # Codex R1 #6: Dome pair expands to 2 collector quads (front + back), and tracker runs dynamic backtracking
        dome_tbls = [
            {"kind": "dome", "origin_m": [0.0, 0.0, 0.5], "long_shed_m": 10.0, "larg_shed_m": 2.3, "tilt_deg": 10.0, "azimuth_deg": 90.0},
            {"kind": "dome", "origin_m": [6.0, 0.0, 0.5], "long_shed_m": 10.0, "larg_shed_m": 2.3, "tilt_deg": 10.0, "azimuth_deg": 90.0},
        ]
        ghi, dhi, _ = generate_clear_sky_meteo(35.0, n_hours=48)
        d_plan = plan_shade_aware_mppt_grouping(tables=dome_tbls, latitude_deg=35.0, n_groups=2, ghi=ghi, dhi=dhi, samples_per_table=1)
        self.assertEqual(d_plan["collector_quad_count"], 4)
        self.assertEqual(d_plan["table_count"], 2)

        trk_tbls = [
            {"kind": "tracker", "origin_m": [0.0, 0.0, 1.6], "long_shed_m": 20.0, "larg_shed_m": 2.3, "axis_azimuth_deg": 0.0, "axis_tilt_deg": 0.0, "gcr": 0.45, "backtracking": False},
            {"kind": "tracker", "origin_m": [6.0, 0.0, 1.6], "long_shed_m": 20.0, "larg_shed_m": 2.3, "axis_azimuth_deg": 0.0, "axis_tilt_deg": 0.0, "gcr": 0.45, "backtracking": True},
        ]
        t_rs = self._run_with_backend(False, lambda: plan_shade_aware_mppt_grouping(tables=trk_tbls, latitude_deg=35.0, n_groups=2, ghi=ghi, dhi=dhi, samples_per_table=1))
        t_py = self._run_with_backend(True, lambda: plan_shade_aware_mppt_grouping(tables=trk_tbls, latitude_deg=35.0, n_groups=2, ghi=ghi, dhi=dhi, samples_per_table=1))
        self.assertAlmostEqual(t_rs["table_shading_pct"][0], t_py["table_shading_pct"][0], delta=1e-2)
        self.assertGreater(t_rs["table_shading_pct"][0], t_rs["table_shading_pct"][1])

        # Codex R1 #7: WebGL2 non-quad table instancing + 12-color MPPT palette
        with tempfile.TemporaryDirectory() as td:
            out_p = Path(td) / "shade_nonquad.html"
            tri_tbl = {"footprint": [[0.0, 0.0], [5.0, 0.0], [2.5, 4.0]], "z": 1.0, "shade": 22.5, "mppt_group": 11}
            res = generate_interactive_preview_html(
                output_path=out_p, title="NonQuad 12-Color Test",
                scene={"tables": [tri_tbl], "latitude_deg": 35.0},
            )
            html_txt = out_p.read_text(encoding="utf-8")
            self.assertEqual(res["table_count"], 1)
            self.assertIn("pushQuadInst(instRaw, p0, p1, p2, p2", html_txt)
            self.assertIn("12.0", html_txt)
            self.assertIn("t.group % 12", html_txt)

    def test_r2_isolated_tracker_tree_origin_shift_sit_lat_and_regular_preview(self) -> None:
        from pvsyst_auto.workflows._shade_mppt import _resolve_site_latitude
        from pvsyst_auto.workflows.preview_html import maybe_write_design_preview_html

        # 1. Single isolated tracker (n_trackers == 1) must NOT self-shade via inter-row formula
        ghi, dhi, _ = generate_clear_sky_meteo(35.0, n_hours=48)
        solo_trk = [{"kind": "tracker", "origin_m": [0.0, 0.0, 1.6], "long_shed_m": 20.0, "larg_shed_m": 2.3, "axis_azimuth_deg": 0.0, "gcr": 0.55, "backtracking": False}]
        for dis in (False, True):
            res = self._run_with_backend(dis, lambda: plan_shade_aware_mppt_grouping(tables=solo_trk, latitude_deg=35.0, n_groups=1, ghi=ghi, dhi=dhi, samples_per_table=1))
            self.assertEqual(res["table_shading_pct"][0], 0.0)

        # 2. Scene-origin translation invariance + oeTree extraction
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "Projects").mkdir()
            (ws / "Sites").mkdir()
            (ws / "Sites" / "Geneva.SIT").write_text("PVObject_=pvSite\n  Latitude=46.24\n  Longitude=6.15\nEnd of PVObject pvSite\n", encoding="utf-8")
            (ws / "Projects" / "Shifted.VC0").write_text(
                "PVObject_=pvCommercial\n  PVObject_Ombrage=pvShading\n    ListeObjets=Start\n"
                "      PVObject_1=pvShdArrayTable\n        DOrigine=500.0,300.0,10.0\n        LongShed=10.0\n        LargShed=2.3\n        NElemChamps=2\n        PitchNS=6.0\n        DInclin=25.0\n        DAzimut=0.0\n      End of PVObject pvShdArrayTable\n"
                "      PVObject_2=pvShdElemObject\n        ObjetElemType=oeTree\n        Comment=SouthOak\n        DOrigine=500.0,312.0,10.0\n        Params=12.0,0,0,0,6.0\n      End of PVObject pvShdElemObject\n"
                "    End of ListeObjets\n  End of PVObject pvShading\nEnd of PVObject pvCommercial\n",
                encoding="utf-8",
            )
            tris_centered = extract_variant_3d_obstacles(ws, "Shifted.PRJ", "VC0", center_on_array=True)
            self.assertGreater(len(tris_centered), 10)
            xs = [v[0] for tri in tris_centered for v in tri]
            self.assertLess(abs(sum(xs) / len(xs)), 25.0)

            class _FakeStore:
                workspace = ws

            self.assertAlmostEqual(_resolve_site_latitude(_FakeStore(), {"site_name": "Geneva.SIT"}, {}), 46.24, places=2)

            # 3. Regular shed preview fallback populates scene["tables"] from shade_aware_mppt["analyzed_tables"]
            pv_res = maybe_write_design_preview_html(
                preview_html_name="reg_shed_preview.html",
                workspace=ws,
                spec={"new_project": "RegShed"},
                prep_result={"utility_summary": {"shade_aware_mppt": {
                    "enabled": True, "overall_beam_loss_pct": 8.5, "group_count": 2, "variance_reduction_pct": 60.0,
                    "table_shading_pct": [2.0, 15.0], "table_mppt_group": [0, 1],
                    "analyzed_tables": [
                        {"origin_m": [0.0, 0.0, 1.0], "long_shed_m": 10.0, "larg_shed_m": 2.3, "tilt_deg": 25.0, "azimuth_deg": 0.0},
                        {"origin_m": [0.0, 6.0, 1.0], "long_shed_m": 10.0, "larg_shed_m": 2.3, "tilt_deg": 25.0, "azimuth_deg": 0.0},
                    ],
                }}},
                overwrite=True,
            )
            self.assertEqual(pv_res["preview_html_table_count"], 2)


if __name__ == "__main__":
    unittest.main()
