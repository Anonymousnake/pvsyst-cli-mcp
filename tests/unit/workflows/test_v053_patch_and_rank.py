"""Offline contract tests for v0.53.0 stateless semantic edit patch and calibrated Top-K ranking."""
from __future__ import annotations

import math
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pvsyst_auto.api.schemas import SingleDesignRequest
from pvsyst_auto.api.schemas_design import DesignOptionsRequest
from pvsyst_auto.api.schemas_scene import HouseTaskRequest
from pvsyst_auto.components.single_diode import synthesize_ond_from_datasheet, synthesize_pan_from_datasheet
from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.modeling.patch import (
    apply_ops_to_ground_spec,
    apply_ops_to_house_request,
    diff_obstacles,
    validate_edit_payload,
)
from pvsyst_auto.modeling.rank import (
    _finalize_ranking,
    prepare_ranking,
    verified_grid_energy_kwh,
)
from pvsyst_auto.modeling.resolve import apply_ground_resolution
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.workflows.design_selector import compare_design_options
from pvsyst_auto.workflows.house import run_house_task
from tests._fixtures import FakeCliBase, init_workspace, write_utf8_crlf


def _seed_workspace() -> tuple[Path, VariantStore, ComponentStore, FakeCliBase]:
    root = Path(tempfile.mkdtemp(prefix="pvsyst_v053_"))
    ws = init_workspace(root / "PVsyst8.1_Data")
    pan_a = synthesize_pan_from_datasheet(
        manufacturer="LabPV", model="Mono440", pnom_w=440.0,
        isc_a=11.4, voc_v=49.2, imp_a=10.7, vmp_v=41.2,
        width_m=1.052, height_m=2.115,
    )[0]
    pan_b = synthesize_pan_from_datasheet(
        manufacturer="LabPV", model="Mono550", pnom_w=550.0,
        isc_a=13.9, voc_v=49.8, imp_a=13.1, vmp_v=42.0,
        width_m=1.134, height_m=2.278,
    )[0]
    ond_a = synthesize_ond_from_datasheet(
        manufacturer="LabInv", model="Inv50K", pnom_ac_kw=50.0, pmax_ac_kw=55.0,
        vmpp_min_v=250.0, vmpp_max_v=950.0, vabs_max_v=1100.0,
        nb_mppt=4, nb_inputs=8, idc_max_a=120.0, effic_max_pct=98.4, effic_euro_pct=98.0,
    )[0]
    ond_b = synthesize_ond_from_datasheet(
        manufacturer="LabInv", model="Inv100K", pnom_ac_kw=100.0, pmax_ac_kw=110.0,
        vmpp_min_v=250.0, vmpp_max_v=950.0, vabs_max_v=1100.0,
        nb_mppt=8, nb_inputs=16, idc_max_a=240.0, effic_max_pct=98.6, effic_euro_pct=98.2,
    )[0]
    write_utf8_crlf(ws / "ComposPV" / "PVmodules" / "LabPV_440W.PAN", pan_a)
    write_utf8_crlf(ws / "ComposPV" / "PVmodules" / "LabPV_550W.PAN", pan_b)
    write_utf8_crlf(ws / "ComposPV" / "Inverters" / "LabInv_50kW.OND", ond_a)
    write_utf8_crlf(ws / "ComposPV" / "Inverters" / "LabInv_100kW.OND", ond_b)
    write_utf8_crlf(
        ws / "Sites" / "Geneva.SIT",
        "PVObject_=pvSite\n  Version=8.1.7\n  Site=Geneva\n  Country=CH\n  Latitude=46.2\n  Longitude=6.15\n  Altitude=400.0\n  TimeZone=1.0\nEnd of PVObject pvSite\n",
    )
    write_utf8_crlf(
        ws / "Meteo" / "Geneva.MET",
        "PVObject_=pvMeteo\n  Version=8.1.7\n  Comment=Synthetic\n  Site=Geneva\n  Year=2024\n"
        + "\n".join(f"2024/{m:02d}/01 00:00,0,20" for m in range(1, 13))
        + "\nEnd of PVObject pvMeteo\n",
    )
    comps = ComponentStore(ws)
    store = VariantStore(ws, comps)
    cli = FakeCliBase(ws, version="8.1.7")
    return ws, store, comps, cli


def _house_request() -> dict:
    t = math.radians(25.0)
    down = 8.0 * math.cos(t)
    drop = 8.0 * math.sin(t)
    return {
        "site_name": "Geneva.SIT",
        "met_name": "Geneva.MET",
        "pan_name": "LabPV_440W.PAN",
        "ond_name": "LabInv_50kW.OND",
        "orientations": [{"id": 1, "tilt_deg": 25.0, "azimuth_deg": 0.0, "base_slope_deg": 0.0}],
        "subarrays": [
            {
                "subarray_id": 1,
                "orientation_id": 1,
                "n_mod_serie": 12,
                "n_string_ch": 2,
                "n_inverter": 1,
                "n_inv_mppt": 1,
            }
        ],
        "new_project": "HousePatch.PRJ",
        "variant_name": "PatchTest",
        "year": 2024,
        "house": {
            "kind": "mesh",
            "meshes": [
                {
                    "name": "SouthRoof",
                    "vertices": [
                        [0.0, 0.0, 4.0],
                        [18.0, 0.0, 4.0],
                        [18.0, down, 4.0 + drop],
                        [0.0, down, 4.0 + drop],
                    ],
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
        "obstacles": [
            {"kind": "wall", "name": "WestWall", "start_m": [-1.5, -4.0, 0.0], "end_m": [-1.5, 9.0, 0.0], "height_m": 12.0}
        ],
        "string_layout": {
            "tables": [
                {
                    "name": "SouthPortrait",
                    "subarray_id": 1,
                    "cells": [{"row": r, "col": c, "global_string": r} for r in (1, 2) for c in range(1, 13)],
                }
            ]
        },
        "shading_mode": "module_layout",
        "report_pdf": False,
    }


class SemanticPatchValidationTests(unittest.TestCase):
    def test_validate_rejects_conflicting_and_malformed_ops(self):
        _, _, d1 = validate_edit_payload({"expected_design_digest": "abc", "ops": []})
        self.assertTrue(d1)
        _, _, d2 = validate_edit_payload({
            "expected_design_digest": "abc",
            "ops": [
                {"op": "set_row_pitch", "pitch_m": 5.5},
                {"op": "set_gcr", "gcr": 0.45},
            ],
        })
        self.assertTrue(any("conflicting_ops" in d.message for d in d2))
        _, _, d3 = validate_edit_payload({
            "expected_design_digest": "abc",
            "ops": [
                {"op": "set_obstacle_height", "obstacle": "WestWall", "height_m": 10.0},
                {"op": "remove_obstacle", "obstacle": "WestWall"},
            ],
        })
        self.assertTrue(any("conflicting_ops" in d.message for d in d3))
        _, _, d4 = validate_edit_payload({
            "expected_design_digest": "abc",
            "ops": [{"op": "set_tilt", "tilt_deg": True}],
        })
        self.assertTrue(d4)

    def test_ground_ops_refuse_tracker_tilt_and_pvc_pitch(self):
        patched, diags = apply_ops_to_ground_spec(
            {"scope": "ground_tracker", "ground_layout": {"pitch_m": 6.0}},
            [{"op": "set_tilt", "tilt_deg": 20.0}],
        )
        self.assertIsNone(patched)
        self.assertIn("setting_not_editable", diags[0].message)

        patched2, diags2 = apply_ops_to_ground_spec(
            {"scope": "ground_sheds", "ground_layout": {"pvc_name": "Site.pvc"}},
            [{"op": "set_row_pitch", "pitch_m": 6.0}],
        )
        self.assertIsNone(patched2)
        self.assertIn("setting_not_editable", diags2[0].message)

        patched3, diags3 = apply_ops_to_ground_spec(
            {"scope": "ground_sheds", "ground_layout": {"pitch_m": 6.0}},
            [{"op": "set_gcr", "gcr": 0.45}],
        )
        self.assertIsNone(patched3)
        self.assertIn("setting_not_editable", diags3[0].message)

        patched4, diags4 = apply_ops_to_ground_spec(
            {"scope": "ground_sheds", "ground_layout": {"pvc_name": "Site.pvc"}},
            [{"op": "set_tilt", "tilt_deg": 25.0}],
        )
        self.assertIsNone(patched4)
        self.assertIn("setting_not_editable", diags4[0].message)

        patched5, diags5 = apply_ops_to_house_request(
            {**_house_request(), "auto_layout": {"mode": "roof_flush"}},
            [{"op": "set_azimuth", "azimuth_deg": 15.0}],
        )
        self.assertIsNone(patched5)
        self.assertIn("setting_not_editable", diags5[0].message)

    def test_house_ops_refuse_missing_obstacle(self):
        patched, diags = apply_ops_to_house_request(
            _house_request(),
            [{"op": "remove_obstacle", "obstacle": "NoSuchWall"}],
        )
        self.assertIsNone(patched)
        self.assertIn("target_not_found", diags[0].message)

    def test_diff_obstacles_reports_added_modified_removed(self):
        before = [{"name": "A", "height_m": 5.0}, {"name": "B", "height_m": 8.0}]
        after = [{"name": "A", "height_m": 10.0}, {"name": "C", "height_m": 4.0}]
        diff = diff_obstacles(before, after)
        by_name = {d["obstacle"]: d for d in diff}
        self.assertEqual(by_name["A"]["change"], "modified")
        self.assertEqual(by_name["B"]["change"], "removed")
        self.assertEqual(by_name["C"]["change"], "added")


class SemanticPatchWorkflowTests(unittest.TestCase):
    def test_ground_edit_matches_explicit_spec_and_rejects_stale_digest(self):
        _, store, _, _ = _seed_workspace()
        from pvsyst_auto.engineering.review import discover_design_inputs
        disc = discover_design_inputs(store, pan_name="LabPV_440W.PAN", ond_name="LabInv_50kW.OND")
        components = dict(disc["resolved_components"])
        base_spec = {
            "scope": "ground_sheds",
            "new_project": "GroundBase.PRJ",
            "year": 2024,
            "target_dc_kw": 200.0,
            "tilt": 20.0,
            "azimuth": 0.0,
            "sizing_mode": "auto_from_components",
            "module": {"file_name": "LabPV_440W.PAN"},
            "inverter": {"file_name": "LabInv_50kW.OND"},
            "ground_layout": {"pitch_m": 6.5, "module_rows": 2, "module_orientation": "portrait"},
            "weather": {"mode": "existing", "site_name": "Geneva.SIT", "met_name": "Geneva.MET", "latitude": 46.2, "longitude": 6.15},
        }
        res_base = {"issues": [], "warnings": [], "preview": {}}
        _, _, _, blocked = apply_ground_resolution(store, spec=base_spec, components=dict(components), result=res_base)
        self.assertFalse(blocked, res_base)
        base_digest = res_base["design_digest"]

        # Stale digest must block cleanly with actual digest
        res_stale = {"issues": [], "warnings": [], "preview": {}}
        stale_spec = {**base_spec, "edit": {"expected_design_digest": "0" * 64, "ops": [{"op": "set_tilt", "tilt_deg": 28.0}]}}
        _, _, _, blocked_stale = apply_ground_resolution(store, spec=stale_spec, components=dict(components), result=res_stale)
        self.assertTrue(blocked_stale)
        self.assertEqual(res_stale["design_digest"], base_digest)
        self.assertIn("stale_design_digest", res_stale["modeling_diagnostics"][0]["message"])

        # Valid edit changes tilt, target_dc_kw, and inverter -> matches explicit edited spec digest!
        edit_spec = {
            **base_spec,
            "edit": {
                "expected_design_digest": base_digest,
                "ops": [
                    {"op": "set_tilt", "tilt_deg": 28.0},
                    {"op": "set_target_dc_kw", "target_dc_kw": 320.0},
                    {"op": "set_inverter", "inverter_id": "LabInv_100kW.OND"},
                ],
            },
        }
        res_edited = {"issues": [], "warnings": [], "preview": {}}
        comps_edit = dict(components)
        _, _, _, blocked_edit = apply_ground_resolution(store, spec=edit_spec, components=comps_edit, result=res_edited)
        self.assertFalse(blocked_edit, res_edited)
        diff = res_edited["engineering_diff"]
        self.assertTrue(diff["changed"])
        self.assertEqual(diff["before"]["design_digest"], base_digest)
        self.assertEqual(diff["after"]["design_digest"], res_edited["design_digest"])
        self.assertEqual(diff["ops_applied"], [0, 1, 2])
        self.assertGreater(diff["after"]["dc_kw"], diff["before"]["dc_kw"])
        self.assertEqual(diff["orientation_changes"][0]["after"]["tilt_deg"], 28.0)

        # Direct explicit spec with same edits must produce the exact same design_digest!
        direct_spec = {
            **base_spec,
            "tilt": 28.0,
            "target_dc_kw": 320.0,
            "inverter": {"file_name": "LabInv_100kW.OND"},
        }
        disc2 = discover_design_inputs(store, pan_name="LabPV_440W.PAN", ond_name="LabInv_100kW.OND")
        res_direct = {"issues": [], "warnings": [], "preview": {}}
        _, _, _, blocked_dir = apply_ground_resolution(store, spec=direct_spec, components=dict(disc2["resolved_components"]), result=res_direct)
        self.assertFalse(blocked_dir, res_direct)
        self.assertEqual(res_edited["design_digest"], res_direct["design_digest"])

    def test_simulate_design_entrypoint_accepts_edit_and_emits_engineering_diff(self):
        from pvsyst_auto.workflows.design import simulate_design

        _, store, _, cli = _seed_workspace()
        base_spec = {
            "scope": "ground_sheds",
            "new_project": "SimEditBase.PRJ",
            "year": 2024,
            "target_dc_kw": 200.0,
            "tilt": 20.0,
            "azimuth": 0.0,
            "sizing_mode": "auto_from_components",
            "module": {"file_name": "LabPV_440W.PAN"},
            "inverter": {"file_name": "LabInv_50kW.OND"},
            "ground_layout": {"pitch_m": 6.5, "module_rows": 2, "module_orientation": "portrait"},
            "weather": {"mode": "existing", "sit_name": "Geneva.SIT", "met_name": "Geneva.MET"},
        }
        r0 = simulate_design(cli, store, spec=base_spec, dry_run=True)
        self.assertEqual(r0["status"], "ready", r0)
        r1 = simulate_design(
            cli, store,
            spec={
                **base_spec,
                "edit": {
                    "expected_design_digest": r0["design_digest"],
                    "ops": [{"op": "set_tilt", "tilt_deg": 25.0}, {"op": "set_row_pitch", "pitch_m": 7.5}],
                },
            },
            dry_run=True,
        )
        self.assertEqual(r1["status"], "ready", r1)
        self.assertTrue(r1["engineering_diff"]["changed"])
        self.assertEqual(r1["engineering_diff"]["orientation_changes"][0]["after"]["tilt_deg"], 25.0)

    def test_house_edit_modifies_obstacle_and_switches_wiring_mode(self):
        _, store, comps, _ = _seed_workspace()
        base_req = _house_request()
        base_res = run_house_task(store, comps, None, request=base_req, dry_run=True)
        self.assertEqual(base_res["status"], "ready", base_res)
        base_digest = base_res["design_digest"]

        # Stale digest blocks cleanly
        stale_res = run_house_task(
            store, comps, None,
            request={**base_req, "edit": {"expected_design_digest": "deadbeef", "ops": [{"op": "set_wiring_mode", "wiring_mode": "shade_aware_native"}]}},
            dry_run=True,
        )
        self.assertEqual(stale_res["status"], "blocked")
        self.assertEqual(stale_res["stage"], "patch")
        self.assertEqual(stale_res["design_digest"], base_digest)

        # Valid semantic edit raises obstacle height and enables shade_aware_native wiring
        edited_req = {
            **base_req,
            "edit": {
                "expected_design_digest": base_digest,
                "ops": [
                    {"op": "set_obstacle_height", "obstacle": "WestWall", "height_m": 15.0},
                    {"op": "set_wiring_mode", "wiring_mode": "shade_aware_native"},
                ],
            },
        }
        ed_res = run_house_task(store, comps, None, request=edited_req, dry_run=True)
        self.assertEqual(ed_res["status"], "ready", ed_res)
        self.assertEqual(ed_res["wiring_fidelity"], "exact_module_layout")
        diff = ed_res["engineering_diff"]
        self.assertTrue(diff["changed"])
        self.assertEqual(diff["before"]["wiring_mode"], "existing")
        self.assertEqual(diff["after"]["wiring_mode"], "shade_aware_native")
        self.assertEqual(diff["obstacle_changes"][0]["obstacle"], "WestWall")
        self.assertEqual(diff["obstacle_changes"][0]["before"], 12.0)
        self.assertEqual(diff["obstacle_changes"][0]["after"], 15.0)


class CalibratedRankingTests(unittest.TestCase):
    def test_verified_grid_energy_strict_validation(self):
        self.assertEqual(verified_grid_energy_kwh({"grid_energy_kwh": 0.0}), 0.0)
        self.assertEqual(verified_grid_energy_kwh({"grid_energy_kwh": 12345.6}), 12345.6)
        with self.assertRaises(ValueError):
            verified_grid_energy_kwh({})
        with self.assertRaises(ValueError):
            verified_grid_energy_kwh({"grid_energy_kwh": float("nan")})
        with self.assertRaises(ValueError):
            verified_grid_energy_kwh({"grid_energy_kwh": True})

    def test_prepare_ranking_selection_band_and_verify_top_k_filtering(self):
        ws, _, _, _ = _seed_workspace()
        spec = {
            "rank_by": "npv",
            "verify_top_k": 2,
            "site": {"latitude_deg": 35.0},
            "weather": {"mode": "existing"},
            "financial": {"project_life_years": 25, "discount_rate_pct": 6.0},
            "tariff": {"mode": "feed_in", "feed_in_tariff": 0.10, "currency": "USD"},
        }
        cands = [
            {"label": "Sheds_LowGCR", "architecture": "ground_sheds", "installed_dc_kw": 500.0, "installed_ac_kw": 400.0, "dc_ac_ratio": 1.25, "gcr": 0.35, "capex_total": 400000.0, "annual_opex": 6000.0},
            {"label": "Tracker_Std", "architecture": "ground_tracker", "installed_dc_kw": 480.0, "installed_ac_kw": 400.0, "dc_ac_ratio": 1.20, "gcr": 0.33, "capex_total": 495000.0, "annual_opex": 7500.0},
            {"label": "Dome_Dense", "architecture": "ground_dome", "installed_dc_kw": 520.0, "installed_ac_kw": 400.0, "dc_ac_ratio": 1.30, "gcr": 0.72, "capex_total": 560000.0, "annual_opex": 8000.0},
        ]
        res: dict = {}
        selected = prepare_ranking(res, cands, spec, workspace=ws)
        self.assertEqual(len(selected), 2)
        self.assertEqual(len(res["proxy_comparison_table"]), 3)
        self.assertTrue(all(r["metric_source"] == "estimated_proxy" for r in res["proxy_comparison_table"]))
        self.assertEqual(len(res["verification_labels"]), 2)
        self.assertEqual(len(res["unverified_labels"]), 1)
        self.assertIn("verify_both", res["selection_band"])
        self.assertTrue(res["selection_band"]["verify_both"])

        # verify_top_k must still select candidates even when proxy metric is undefined (e.g. payback > life)
        spec_undef = {
            **spec,
            "rank_by": "simple_payback_years",
            "tariff": {"mode": "feed_in", "feed_in_tariff": 0.001, "currency": "USD"},
        }
        res_u: dict = {}
        sel_u = prepare_ranking(res_u, cands, spec_undef, workspace=ws)
        self.assertEqual(len(sel_u), 2)
        with self.assertRaises(ValueError):
            prepare_ranking({}, cands, {**spec, "verify_top_k": True}, workspace=ws)

    def test_finalize_ranking_detects_rank_inversion_and_residuals(self):
        raw = {
            "rank_by": "npv",
            "verification_labels": ["A", "B"],
            "proxy_comparison_table": [
                {"label": "A", "metric_source": "estimated_proxy", "proxy_rank": 1, "year1_energy_kwh": 900000.0, "npv": 300000.0},
                {"label": "B", "metric_source": "estimated_proxy", "proxy_rank": 2, "year1_energy_kwh": 850000.0, "npv": 260000.0},
            ],
            "comparison_table": [
                {"label": "B", "rank": 1, "year1_energy_kwh": 920000.0, "npv": 320000.0},
                {"label": "A", "rank": 2, "year1_energy_kwh": 800000.0, "npv": 210000.0},
            ],
            "recommended_design": {"label": "B", "rank": 1, "npv": 320000.0},
        }
        out = _finalize_ranking(raw)
        self.assertTrue(all(r["metric_source"] == "verified_pvsyst" for r in out["comparison_table"]))
        self.assertEqual(out["recommended_design"]["metric_source"], "verified_pvsyst")
        cal = out["calibration_summary"]
        self.assertTrue(cal["rank_inversion"])
        self.assertEqual(cal["reversed_pairs"], [["B", "A"]])
        self.assertEqual(cal["verified_count"], 2)
        self.assertIsNotNone(cal["mean_abs_energy_error_pct"])

    def test_schemas_accept_edit_and_verify_top_k(self):
        req = DesignOptionsRequest.model_validate({
            "project_prefix": "Cmp",
            "year": 2024,
            "site": {"site_area_m2": 5000.0, "latitude_deg": 35.0},
            "module": {"file_name": "LabPV_440W.PAN"},
            "inverter": {"file_name": "LabInv_50kW.OND"},
            "weather": {"mode": "existing", "sit_name": "Geneva.SIT", "met_name": "Geneva.MET"},
            "financial": {"project_life_years": 25, "discount_rate_pct": 6.0},
            "tariff": {"mode": "feed_in", "feed_in_tariff": 0.10},
            "verify_top_k": 2,
        })
        self.assertEqual(req.verify_top_k, 2)
        s_req = SingleDesignRequest.model_validate({
            "scope": "ground_sheds",
            "new_project": "P.PRJ",
            "year": 2024,
            "edit": {"expected_design_digest": "abc", "ops": [{"op": "set_tilt", "tilt_deg": 20.0}]},
        })
        self.assertIsNotNone(s_req.edit)


if __name__ == "__main__":
    unittest.main()
