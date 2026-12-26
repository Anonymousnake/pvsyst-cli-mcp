"""Offline contract tests for v0.51.0 unified ground modeling, digest guard, and 3-way reconciliation."""
from __future__ import annotations

from pathlib import Path
import re
import tempfile
import unittest

from pvsyst_auto.engineering.pvc_sizing import suggest_pvc_sizing
from pvsyst_auto.modeling.diagnostics import PHYSICAL_INFEASIBLE
from pvsyst_auto.modeling.electrical import build_physical_inverters, solve_regular_fixed_dimensions
from pvsyst_auto.modeling.resolve import resolve_pvc_design, resolve_regular_fixed_design, verify_expected_design_digest
from pvsyst_auto.workflows.preview_html import maybe_write_design_preview_html
from tests.unit.core.test_bifacial_utility import UTILITY_OND
from tests.unit.workflows.test_v050_workflow_ergonomics import _pvc_store


class V051UnifiedModelingTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.ws = Path(folder.name)
        self.store = _pvc_store(self.ws)
        self.components = {"pan_name": "Lab440.PAN", "ond_name": "Lab50.OND"}
        self.pvc = {**self.components, "pvc_name": "MultiRoof.pvc"}

    def regular(self, target=None, **layout):
        return resolve_regular_fixed_design(
            self.store, **self.components, target_dc_kw=target, tilt_deg=20.0, azimuth_deg=0.0, **layout,
        )

    def test_grid_slot_conservation(self):
        solved, plan, diagnostics, _ = self.regular(
            locked_shed_count=10, locked_rows=2, locked_cols=21, slot_policy="allow_empty_slots",
        )
        self.assertIsNotNone(solved, diagnostics)
        self.assertIsNotNone(plan)
        orientation = solved.orientations[0]
        self.assertEqual(orientation.available_slots, 420)
        self.assertEqual(orientation.installed_modules, orientation.wired_modules)
        self.assertEqual(orientation.available_slots, orientation.wired_modules + orientation.unwired_slots)
        self.assertEqual(solved.resolved_layout, {"shed_count": 10, "module_rows": 2, "module_columns": 21})
        self.assertEqual(solved.capacity_plan["reconciled_available_slots"], 420)

        for wired, series, locks, policy, slots, expected in (
            (240, 20, (10, None, 12), "auto", 240, {"shed_count": 10, "module_rows": 2, "module_columns": 12}),
            (220, 20, (None, 2, 24), "allow_empty_slots", 240, {"shed_count": 5, "module_rows": 2, "module_columns": 24}),
            (95, 19, (None, 2, None), "allow_empty_slots", 96, {"module_rows": 2}),
        ):
            with self.subTest(wired=wired):
                sheds, rows, columns = locks
                dimensions, available, error = solve_regular_fixed_dimensions(
                    wired, locked_shed_count=sheds, locked_rows=rows, locked_cols=columns,
                    series_modules=series, slot_policy=policy,
                )
                self.assertIsNone(error)
                self.assertEqual(available, slots)
                if wired == 95:
                    self.assertEqual(dimensions["module_rows"], expected["module_rows"])
                else:
                    self.assertEqual(dimensions, expected)

    def test_physical_mppt_capacity_is_not_usage(self):
        for count, rating, used, available in ((2, 2, 3, 4), (1, 6, None, 6)):
            with self.subTest(used=used):
                inverter = build_physical_inverters(
                    [{"orientation_id": 1, "n_mod_serie": 20, "n_string_ch": 4, "n_inverter": count,
                      "n_inv_mppt": used, "power_sharing_inverter_id": -1}],
                    ond_name="Lab50.OND", pnom_ac_kw=50.0, mppt_per_inv=rating, pnom_w=440.0,
                )[0]
                self.assertEqual(inverter.available_mppt_total, available)
                self.assertEqual(inverter.used_mppt_total, used)
                self.assertIsNone(inverter.used_mppt_per_unit)

    def test_physical_infeasibility_blocks_both_design_and_plan(self):
        bad_ond = re.sub(r"VAbsMax=[0-9.]+", "VAbsMax=200.0", UTILITY_OND)
        bad_ond = re.sub(r"VMPPMax=[0-9.]+", "VMPPMax=190.0", bad_ond)
        bad_ond = re.sub(r"VMppMin=[0-9.]+", "VMppMin=185.0", bad_ond)
        (self.ws / "ComposPV" / "Inverters" / "Tight.OND").write_text(bad_ond, encoding="utf-8")
        explicit = [{"orientation_id": 1, "n_mod_serie": 20, "n_string_ch": 2, "n_inverter": 1,
                     "n_inv_mppt": 2, "power_sharing_inverter_id": -1}]
        for reason, solve in (
            ("prime grid", lambda: self.regular(locked_shed_count=1, locked_rows=1, locked_cols=421,
                                               slot_policy="locked")),
            ("voltage window", lambda: resolve_pvc_design(
                self.store, **{**self.pvc, "ond_name": "Tight.OND"}, min_ambient_c=-40.0, max_operating_c=85.0)),
            ("explicit subarray", lambda: resolve_pvc_design(
                self.store, **self.pvc, slot_policy="locked", explicit_subarrays=explicit)),
        ):
            with self.subTest(reason=reason):
                solved, plan, diagnostics = solve()[:3]
                self.assertIsNone(solved)
                self.assertIsNone(plan)
                self.assertTrue(any(item.category == PHYSICAL_INFEASIBLE and item.blocking
                                    for item in diagnostics), diagnostics)

    def test_2_partial_locked_and_auto_regular_grid_deterministic_exact_match(self):
        solved, plan, diagnostics, _ = self.regular(100.0, locked_rows=2)
        self.assertIsNotNone(solved, diagnostics)
        dims = solved.resolved_layout
        self.assertEqual(dims["module_rows"], 2)
        self.assertEqual(dims["shed_count"] * dims["module_rows"] * dims["module_columns"], solved.total_wired_modules)
        self.assertEqual(solved.total_unwired_slots, 0)
        self.assertEqual(plan.fidelity, "exact")
        self.assertEqual(solved.design_digest, self.regular(100.0, locked_rows=2)[0].design_digest)
        integer, decimal, wider = [
            self.regular(100.0, locked_rows=2, layout_geometry={"pitch_m": pitch})[0].design_digest
            for pitch in (8, 8.0, 12.0)
        ]
        self.assertEqual(integer, decimal)
        self.assertNotEqual(integer, wider)

    def test_4_pvc_shared_inverter_counts_ac_once_and_matches_suggest_sizing_digest(self):
        options = {**self.pvc, "pvc_orientation_tolerance_deg": 3.0}
        suggestion = suggest_pvc_sizing(self.store, **options)
        solved, plan, diagnostics = resolve_pvc_design(self.store, **options)
        self.assertEqual(suggestion["status"], "ready", suggestion)
        self.assertIsNotNone(solved, diagnostics)
        self.assertIsNotNone(plan)
        self.assertEqual(suggestion["design_digest"], solved.design_digest)
        ac_sum = round(sum(inverter.total_pnom_ac_kw for inverter in solved.physical_inverters), 3)
        self.assertAlmostEqual(ac_sum, solved.capacity_plan["installed_ac_kw"], places=2)
        self.assertEqual(solved.total_physical_inverters, solved.capacity_plan["inverter_count"])
        for orientation in solved.orientations:
            self.assertEqual(orientation.available_slots, orientation.wired_modules + orientation.unwired_slots)
            self.assertLessEqual(orientation.electrical_area_m2, orientation.collector_area_m2 * 1.005)
            if orientation.unwired_slots > 0:
                self.assertTrue(orientation.unwired_reason)

    def test_5_digest_detects_component_byte_change_and_rejects_stale_digest(self):
        first, _, _ = resolve_pvc_design(self.store, **self.pvc)
        self.assertEqual(set(first.file_hashes), {"pan", "ond", "pvc"})
        self.assertIsNone(verify_expected_design_digest(first.design_digest, first.design_digest))
        pan_file = self.ws / "ComposPV" / "PVmodules" / "Lab440.PAN"
        pan_file.write_text(pan_file.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        second, _, _ = resolve_pvc_design(self.store, **self.pvc)
        self.assertNotEqual(first.design_digest, second.design_digest)
        mismatch = verify_expected_design_digest(first.design_digest, second.design_digest)
        self.assertIsNotNone(mismatch)
        self.assertEqual(mismatch.category, PHYSICAL_INFEASIBLE)

    def test_6_three_way_reconciliation_solved_preview_and_vc0_subarrays(self):
        solved, plan, diagnostics = resolve_pvc_design(self.store, **self.pvc)
        self.assertIsNotNone(solved, diagnostics)
        self.assertIsNotNone(plan)
        preview = maybe_write_design_preview_html(
            preview_html_name="v051_reconciled.html", workspace=self.ws,
            spec={"new_project": "V051Rec", "ground_layout": solved.resolved_layout, "weather": {"latitude": 46.2}},
            prep_result={"design_summary": solved.summary_dict()}, overwrite=True,
            solved_preview_scene=solved.preview_scene,
        )
        self.assertEqual(preview["preview_html_table_count"], len(solved.preview_scene["tables"]))
        doc = Path(preview["preview_html_path"]).read_text(encoding="utf-8")
        self.assertIn('"orientation_id":1', doc)
        self.assertIn('"series_modules":', doc)
        sub_mods = sum(row["n_mod_serie"] * row["n_string_ch"] for row in solved.subarrays)
        self.assertEqual(sub_mods, solved.total_wired_modules)
        self.assertEqual(sub_mods, solved.capacity_plan["module_count"])


if __name__ == "__main__":
    unittest.main()
