"""Offline contract tests for v0.51.0 unified ground modeling, digest guard, and 3-way reconciliation."""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.engineering.pvc_sizing import suggest_pvc_sizing
from pvsyst_auto.modeling.diagnostics import PHYSICAL_INFEASIBLE
from pvsyst_auto.modeling.resolve import resolve_pvc_design, resolve_regular_fixed_design, verify_expected_design_digest
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.workflows.preview_html import maybe_write_design_preview_html
from tests.unit.core.test_bifacial_utility import UTILITY_OND, UTILITY_PAN
from tests.unit.workflows.test_v050_workflow_ergonomics import _make_multi_orient_pvc


class V051UnifiedModelingTests(unittest.TestCase):
    def _setup_ws(self, td: str) -> tuple[Path, VariantStore]:
        ws = Path(td)
        (ws / "ComposPV" / "PVmodules").mkdir(parents=True)
        (ws / "ComposPV" / "Inverters").mkdir(parents=True)
        (ws / "ComposPV" / "PVmodules" / "Lab440.PAN").write_text(UTILITY_PAN, encoding="utf-8")
        (ws / "ComposPV" / "Inverters" / "Lab50.OND").write_text(UTILITY_OND, encoding="utf-8")
        _make_multi_orient_pvc(ws / "UserData" / "MultiRoof.pvc")
        return ws, VariantStore(ws, ComponentStore(ws))

    def test_1_locked_regular_grid_slot_conservation_and_policy_guard(self):
        with tempfile.TemporaryDirectory() as td:
            _, store = self._setup_ws(td)
            # 10 x 2 x 21 = 420 slots; under default/allow_empty_slots leftover slots are reconciled cleanly
            solved, plan, diags, _ = resolve_regular_fixed_design(
                store,
                pan_name="Lab440.PAN",
                ond_name="Lab50.OND",
                target_dc_kw=None,
                tilt_deg=20.0,
                azimuth_deg=0.0,
                locked_shed_count=10,
                locked_rows=2,
                locked_cols=21,
                slot_policy="allow_empty_slots",
            )
            self.assertIsNotNone(solved, diags)
            assert solved is not None and plan is not None
            o = solved.orientations[0]
            self.assertEqual(o.available_slots, 420)
            self.assertEqual(o.installed_modules, o.wired_modules)
            self.assertEqual(o.available_slots, o.wired_modules + o.unwired_slots)
            self.assertEqual(solved.resolved_layout, {"shed_count": 10, "module_rows": 2, "module_columns": 21})
            self.assertEqual(solved.capacity_plan["reconciled_available_slots"], 420)

            # Locking BOTH shed_count and module_columns must preserve module_columns (never overwrite it!)
            from pvsyst_auto.modeling.electrical import build_physical_inverters, solve_regular_fixed_dimensions
            dims_sc, avail_sc, err_sc = solve_regular_fixed_dimensions(
                240, locked_shed_count=10, locked_rows=None, locked_cols=12, series_modules=20, slot_policy="auto"
            )
            self.assertIsNone(err_sc)
            self.assertEqual(dims_sc, {"shed_count": 10, "module_rows": 2, "module_columns": 12})
            self.assertEqual(avail_sc, 240)

            # Partial lock with non-divisible wired count under allow_empty_slots picks minimum-waste layout
            dims_sp, avail_sp, err_sp = solve_regular_fixed_dimensions(
                220, locked_shed_count=None, locked_rows=2, locked_cols=24, series_modules=20, slot_policy="allow_empty_slots"
            )
            self.assertIsNone(err_sp)
            self.assertEqual(dims_sp, {"shed_count": 5, "module_rows": 2, "module_columns": 24})
            self.assertEqual(avail_sp, 240)

            # Uneven MPPT totals across multi-unit inverters preserve exact used_mppt_total & nameplate available_mppt_total
            invs_uneven = build_physical_inverters(
                [{"orientation_id": 1, "n_mod_serie": 20, "n_string_ch": 4, "n_inverter": 2, "n_inv_mppt": 3, "power_sharing_inverter_id": -1}],
                ond_name="Lab50.OND", pnom_ac_kw=50.0, mppt_per_inv=2, pnom_w=440.0,
            )
            self.assertEqual(invs_uneven[0].available_mppt_total, 4)
            self.assertEqual(invs_uneven[0].used_mppt_total, 3)
            self.assertIsNone(invs_uneven[0].used_mppt_per_unit)
            # Nameplate MPPTs must not be reported as used when n_inv_mppt is unknown (None)
            invs_unk = build_physical_inverters(
                [{"orientation_id": 1, "n_mod_serie": 20, "n_string_ch": 4, "n_inverter": 1, "n_inv_mppt": None, "power_sharing_inverter_id": -1}],
                ond_name="Lab50.OND", pnom_ac_kw=50.0, mppt_per_inv=6, pnom_w=440.0,
            )
            self.assertEqual(invs_unk[0].available_mppt_total, 6)
            self.assertIsNone(invs_unk[0].used_mppt_total)
            # Odd wired count (95) with only module_rows=2 locked under allow_empty_slots -> 2x2x24=96 (1 spare slot)
            dims_odd, avail_odd, err_odd = solve_regular_fixed_dimensions(
                95, locked_shed_count=None, locked_rows=2, locked_cols=None, series_modules=19, slot_policy="allow_empty_slots"
            )
            self.assertIsNone(err_odd)
            self.assertEqual(avail_odd, 96)
            self.assertEqual(dims_odd["module_rows"], 2)

            # Force a non-divisible locked grid (421 slots = 1 x 1 x 421) -> slot_policy='locked' must block
            s_blk, p_blk, d_blk, _ = resolve_regular_fixed_design(
                store,
                pan_name="Lab440.PAN",
                ond_name="Lab50.OND",
                target_dc_kw=None,
                tilt_deg=20.0,
                azimuth_deg=0.0,
                locked_shed_count=1,
                locked_rows=1,
                locked_cols=421,
                slot_policy="locked",
            )
            self.assertIsNone(s_blk)
            self.assertIsNone(p_blk)
            self.assertTrue(any(d.category == PHYSICAL_INFEASIBLE and d.blocking for d in d_blk), d_blk)

    def test_2_partial_locked_and_auto_regular_grid_deterministic_exact_match(self):
        with tempfile.TemporaryDirectory() as td:
            _, store = self._setup_ws(td)
            s1, p1, d1, _ = resolve_regular_fixed_design(
                store,
                pan_name="Lab440.PAN",
                ond_name="Lab50.OND",
                target_dc_kw=100.0,
                tilt_deg=20.0,
                azimuth_deg=0.0,
                locked_rows=2,
            )
            s2, _, _, _ = resolve_regular_fixed_design(
                store,
                pan_name="Lab440.PAN",
                ond_name="Lab50.OND",
                target_dc_kw=100.0,
                tilt_deg=20.0,
                azimuth_deg=0.0,
                locked_rows=2,
            )
            self.assertIsNotNone(s1, d1)
            assert s1 is not None and p1 is not None and s2 is not None
            self.assertEqual(s1.resolved_layout["module_rows"], 2)
            dims = s1.resolved_layout
            self.assertEqual(dims["shed_count"] * dims["module_rows"] * dims["module_columns"], s1.total_wired_modules)
            self.assertEqual(s1.total_unwired_slots, 0)
            self.assertEqual(p1.fidelity, "exact")
            self.assertEqual(s1.design_digest, s2.design_digest)
            # Changing pitch_m must change design_digest, while int 8 vs float 8.0 must produce identical digest
            s3, _, _, _ = resolve_regular_fixed_design(
                store, pan_name="Lab440.PAN", ond_name="Lab50.OND", target_dc_kw=100.0,
                tilt_deg=20.0, azimuth_deg=0.0, locked_rows=2, layout_geometry={"pitch_m": 8},
            )
            s3f, _, _, _ = resolve_regular_fixed_design(
                store, pan_name="Lab440.PAN", ond_name="Lab50.OND", target_dc_kw=100.0,
                tilt_deg=20.0, azimuth_deg=0.0, locked_rows=2, layout_geometry={"pitch_m": 8.0},
            )
            s4, _, _, _ = resolve_regular_fixed_design(
                store, pan_name="Lab440.PAN", ond_name="Lab50.OND", target_dc_kw=100.0,
                tilt_deg=20.0, azimuth_deg=0.0, locked_rows=2, layout_geometry={"pitch_m": 12.0},
            )
            assert s3 is not None and s3f is not None and s4 is not None
            self.assertEqual(s3.design_digest, s3f.design_digest)
            self.assertNotEqual(s3.design_digest, s4.design_digest)

    def test_3_impossible_voltage_window_reports_physical_infeasible(self):
        with tempfile.TemporaryDirectory() as td:
            _, store = self._setup_ws(td)
            import re
            bad_ond = re.sub(r"VAbsMax=[0-9.]+", "VAbsMax=200.0", UTILITY_OND)
            bad_ond = re.sub(r"VMPPMax=[0-9.]+", "VMPPMax=190.0", bad_ond)
            bad_ond = re.sub(r"VMppMin=[0-9.]+", "VMppMin=185.0", bad_ond)
            (Path(td) / "ComposPV" / "Inverters" / "Tight.OND").write_text(bad_ond, encoding="utf-8")
            s_bad, p_bad, diags = resolve_pvc_design(
                store,
                pan_name="Lab440.PAN",
                ond_name="Tight.OND",
                pvc_name="MultiRoof.pvc",
                min_ambient_c=-40.0,
                max_operating_c=85.0,
            )
            self.assertIsNone(s_bad)
            self.assertIsNone(p_bad)
            self.assertTrue(any(d.category == PHYSICAL_INFEASIBLE and d.blocking for d in diags), diags)

    def test_4_pvc_shared_inverter_counts_ac_once_and_matches_suggest_sizing_digest(self):
        with tempfile.TemporaryDirectory() as td:
            _, store = self._setup_ws(td)
            sugg = suggest_pvc_sizing(
                store,
                pan_name="Lab440.PAN",
                ond_name="Lab50.OND",
                pvc_name="MultiRoof.pvc",
                pvc_orientation_tolerance_deg=3.0,
            )
            solved, plan, diags = resolve_pvc_design(
                store,
                pan_name="Lab440.PAN",
                ond_name="Lab50.OND",
                pvc_name="MultiRoof.pvc",
                pvc_orientation_tolerance_deg=3.0,
            )
            self.assertEqual(sugg["status"], "ready", sugg)
            self.assertIsNotNone(solved, diags)
            assert solved is not None and plan is not None
            self.assertEqual(sugg["design_digest"], solved.design_digest)
            # Shared inverters count AC power exactly once
            ac_sum = round(sum(inv.total_pnom_ac_kw for inv in solved.physical_inverters), 3)
            self.assertAlmostEqual(ac_sum, solved.capacity_plan["installed_ac_kw"], places=2)
            self.assertEqual(solved.total_physical_inverters, solved.capacity_plan["inverter_count"])
            # Per-orientation slot + area closure
            for o in solved.orientations:
                self.assertEqual(o.available_slots, o.wired_modules + o.unwired_slots)
                self.assertLessEqual(o.electrical_area_m2, o.collector_area_m2 * 1.005)
                if o.unwired_slots > 0:
                    self.assertTrue(o.unwired_reason)

    def test_5_digest_detects_component_byte_change_and_rejects_stale_digest(self):
        with tempfile.TemporaryDirectory() as td:
            ws, store = self._setup_ws(td)
            s1, _, _ = resolve_pvc_design(store, pan_name="Lab440.PAN", ond_name="Lab50.OND", pvc_name="MultiRoof.pvc")
            assert s1 is not None
            self.assertEqual(set(s1.file_hashes.keys()), {"pan", "ond", "pvc"})
            self.assertIsNone(verify_expected_design_digest(s1.design_digest, s1.design_digest))

            # Append a comment byte to Lab440.PAN -> file hash changes -> digest must change and reject old digest
            pan_file = ws / "ComposPV" / "PVmodules" / "Lab440.PAN"
            pan_file.write_text(pan_file.read_text(encoding="utf-8") + "\n", encoding="utf-8")
            s2, _, _ = resolve_pvc_design(store, pan_name="Lab440.PAN", ond_name="Lab50.OND", pvc_name="MultiRoof.pvc")
            assert s2 is not None
            self.assertNotEqual(s1.design_digest, s2.design_digest)
            mismatch = verify_expected_design_digest(s1.design_digest, s2.design_digest)
            self.assertIsNotNone(mismatch)
            assert mismatch is not None
            self.assertEqual(mismatch.category, PHYSICAL_INFEASIBLE)

            # Explicit subarrays on .pvc must also enforce slot_policy='locked'
            s_lck, p_lck, d_lck = resolve_pvc_design(
                store, pan_name="Lab440.PAN", ond_name="Lab50.OND", pvc_name="MultiRoof.pvc",
                slot_policy="locked",
                explicit_subarrays=[{"orientation_id": 1, "n_mod_serie": 20, "n_string_ch": 2, "n_inverter": 1, "n_inv_mppt": 2, "power_sharing_inverter_id": -1}],
            )
            self.assertIsNone(s_lck)
            self.assertIsNone(p_lck)
            self.assertTrue(any(d.category == PHYSICAL_INFEASIBLE and d.blocking for d in d_lck), d_lck)

            # expected_design_digest on unsupported fixed_unshaded_grid scope is blocked in _validate_spec
            from pvsyst_auto.workflows.design import _validate_spec
            spec_issues = _validate_spec({
                "scope": "fixed_unshaded_grid", "new_project": "BadDg.PRJ", "year": 2024, "target_dc_kw": 10.0,
                "tilt": 20.0, "azimuth": 0.0, "sizing_mode": "auto_from_components",
                "expected_design_digest": s1.design_digest,
                "module": {"file_name": "Lab440.PAN"}, "inverter": {"file_name": "Lab50.OND"},
                "weather": {"mode": "existing", "sit_name": "A.SIT", "met_name": "A.MET"},
            })
            self.assertTrue(any(i.get("field") == "expected_design_digest" for i in spec_issues), spec_issues)

    def test_6_three_way_reconciliation_solved_preview_and_vc0_subarrays(self):
        with tempfile.TemporaryDirectory() as td:
            ws, store = self._setup_ws(td)
            solved, plan, _ = resolve_pvc_design(store, pan_name="Lab440.PAN", ond_name="Lab50.OND", pvc_name="MultiRoof.pvc")
            assert solved is not None and plan is not None
            # Preview HTML consumes SolvedDesign.preview_scene directly (without re-parsing .pvc)
            res_prev = maybe_write_design_preview_html(
                preview_html_name="v051_reconciled.html",
                workspace=ws,
                spec={"new_project": "V051Rec", "ground_layout": solved.resolved_layout, "weather": {"latitude": 46.2}},
                prep_result={"design_summary": solved.summary_dict()},
                overwrite=True,
                solved_preview_scene=solved.preview_scene,
            )
            self.assertEqual(res_prev["preview_html_table_count"], len(solved.preview_scene["tables"]))
            doc = Path(res_prev["preview_html_path"]).read_text(encoding="utf-8")
            self.assertIn('"orientation_id":1', doc)
            self.assertIn('"series_modules":', doc)
            # Total wired modules across subarrays equals total across orientation reconciliation
            sub_mods = sum(s["n_mod_serie"] * s["n_string_ch"] for s in solved.subarrays)
            self.assertEqual(sub_mods, solved.total_wired_modules)
            self.assertEqual(sub_mods, solved.capacity_plan["module_count"])


if __name__ == "__main__":
    unittest.main()
