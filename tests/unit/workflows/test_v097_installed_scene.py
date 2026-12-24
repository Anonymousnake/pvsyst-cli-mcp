"""Installed fixed-tilt scene evidence from synthetic native variants."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.pvobject import objects, replace_value
from pvsyst_auto.workflows._spatial_evidence import ground_readback, spatial_coverage
from pvsyst_auto.workflows.utility import preflight_utility_synthesis
from tests._fixtures import init_full_workspace
from tests.unit.core.test_bifacial_utility import UTILITY_OND, UTILITY_PAN
from tests.unit.core.test_pvc_multi_orient_and_map import _wrap_pvc_xml
from tests.unit.core.test_v075_pvc_capacity import _horizontal


class InstalledSceneTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = init_full_workspace(Path(temporary.name))
        self.pan = self.workspace / "ComposPV/PVmodules/Panel.PAN"
        self.pan.write_text(UTILITY_PAN.replace("1.032", "1.134").replace("1.996", "1.722"), encoding="utf-8")
        (self.workspace / "ComposPV/Inverters/Unit.OND").write_text(UTILITY_OND, encoding="utf-8")
        self.store = VariantStore(self.workspace, ComponentStore(self.workspace))
        self.polygon = {"site_polygon": [[0, 0], [14, 0], [14, 16], [0, 16]], "pitch_m": 6, "module_rows": 1}

    def preflight(self, layout, strings=3, purpose="as_built", **extra):
        self.spec = {"new_project": "Array.PRJ", "scope": "ground_sheds", "year": 2023,
                     "purpose": purpose, "ground_layout": layout}
        self.plan = {"series_modules": 12, "string_count": strings, "module_count": 12 * strings,
                     "inverter_count": 1, "mppt_per_inverter": 1, "installed_dc_kw": 5.28 * strings, **extra}
        return preflight_utility_synthesis(
            self.store, spec=self.spec, capacity_plan=self.plan, pan_info={"name": "Panel.PAN"},
            ond_info={"name": "Unit.OND", "electrical": self.store.components.inspect("OND", "Unit.OND")["electrical"]},
            sit_name="Test.SIT", met_name="Test.MET", allow_missing_site=True, allow_missing_met=True, dry_run=True,
        )

    def test_boundary_fill_mismatch_does_not_prescribe_redesign(self):
        preview, issues, _ = self.preflight(self.polygon, strings=2)
        self.assertIsNone(preview)
        message = issues[0]["message"]
        self.assertRegex(message, r"scene module count \(36\).*electrical module count \(24\).*as_built")
        self.assertNotRegex(message, r"adjust|pitch_m|target capacity")

    def test_reconciled_regular_spares_only_for_new_design(self):
        layout = {"model_mode": "3d", "shed_count": 4, "module_rows": 1, "module_columns": 12}
        preview, issues, _ = self.preflight(layout, reconciled_available_slots=48)
        self.assertIsNone(preview)
        self.assertRegex(issues[0]["message"], "48.*36.*as_built")
        preview, issues, _ = self.preflight(layout, purpose="new_design", reconciled_available_slots=48)
        self.assertEqual(issues, [])
        coverage = spatial_coverage(preview["utility_summary"], self.plan, "ground_sheds")
        self.assertEqual((coverage["table_count"], coverage["unused_slots"]), (4, 12))

    def test_pvc_excess_and_exact_grid(self):
        frames, instances = zip(*(_horizontal(index, cols=12) for index in range(3)))
        body = _wrap_pvc_xml(list(frames), list(instances), include_obs_terrain=False)
        (self.workspace / "UserData/Rows.pvc").write_text(body, encoding="utf-8")
        layout = {"pvc_name": "Rows.pvc"}
        preview, issues, _ = self.preflight(layout, strings=2)
        self.assertIsNone(preview)
        self.assertRegex(issues[0]["message"], r"\.pvc.*36.*24.*as_built")
        preview, issues, _ = self.preflight(layout, strings=2, purpose="new_design")
        self.assertEqual(issues, [])
        coverage = spatial_coverage(preview["utility_summary"], self.plan, "ground_sheds")
        self.assertEqual((coverage["installed_modules"], coverage["available_slots"], coverage["unused_slots"]),
                         (24, 36, 12))
        preview, issues, warnings = self.preflight(layout)
        self.assertEqual(issues, [])
        self.assertEqual(preview["utility_summary"]["scene_inventory"]["module_slots"], 36)
        self.assertIn("do not verify surveyed row positions", " ".join(warnings))
        self.pan.write_text(UTILITY_PAN.replace("1.996", "1.400"), encoding="utf-8")
        preview, issues, warnings = self.preflight(layout)
        self.assertEqual(issues, [])
        self.assertEqual(preview["utility_summary"]["cad_import"]["slot_basis"], "area_cap_fallback")
        self.assertIn("physical grid capacity uncertain", " ".join(warnings))
        coverage = spatial_coverage(preview["utility_summary"], self.plan, "ground_sheds")
        self.assertIsNone(coverage["available_slots"])
        self.assertIsNone(coverage["unused_slots"])
        preview, issues, _ = self.preflight(layout, strings=4)
        self.assertIsNone(preview)
        self.assertRegex(issues[0]["message"], r"\.pvc.*36.*48.*as_built")

    def test_explicit_orientation_counts_cannot_be_repacked_to_match_wiring(self):
        groups = [dict(tilt=22, azimuth=angle, shed_count=2, module_rows=1, module_columns=columns)
                  for angle, columns in ((10, 15), (-10, 9))]
        layout = {"model_mode": "3d", "sub_orientations": groups}
        allocations = [dict(orientation_id=index, n_mod_serie=12, n_string_ch=2, n_inverter=1, n_inv_mppt=1)
                       for index in (1, 2)]
        options = dict(strings=4, inverter_count=2, explicit_subarrays=True, subarray_allocations=allocations)
        preview, issues, _ = self.preflight(layout, **options)
        self.assertIsNone(preview)
        self.assertRegex(issues[0]["message"], "Declared orientation 1.*30.*24")
        _, issues, _ = self.preflight(layout, purpose="new_design", **options)
        self.assertEqual(issues, [])
        for group in groups:
            group["module_columns"] = 12
        preview, issues, _ = self.preflight(layout, **options)
        self.assertEqual(issues, [])
        self.assertEqual(preview["utility_summary"]["scene_inventory"]["table_count"], 4)

    def test_unlimited_rows_do_not_claim_a_finite_scene(self):
        preview, issues, warnings = self.preflight({"model_mode": "unlimited"})
        self.assertEqual(issues, [])
        self.assertIn("Unlimited rows", " ".join(warnings))
        self.assertNotIn("scene_inventory", preview["utility_summary"])
        self.assertFalse(spatial_coverage(preview["utility_summary"], self.plan, "ground_sheds")["site_geometry_verified"])

    def test_saved_inventory_and_identity_are_not_a_site_survey(self):
        building = {"kind": "building", "name": "Cabin", "origin_m": [18, 4, 0],
                    "length_m": 3, "width_m": 2, "height_m": 4}
        preview, issues, warnings = self.preflight({**self.polygon, "obstacles": [building]})
        self.assertEqual(issues, [])
        self.assertIn("Automatic boundary fill", " ".join(warnings))
        project = self.spec["new_project"]
        variant = preview["vc0_text"]
        summary = preview["utility_summary"]
        self.assertEqual(summary["scene_inventory"]["table_count"], 3)
        self.assertEqual(summary["scene_inventory"]["obstacle_count"], 1)
        self.store.create_project(project, preview["prj_text"], {"VC0": variant})

        def readback():
            return ground_readback(self.store, project, "VC0", self.spec, self.plan, summary, "Panel.PAN", "Unit.OND")

        saved = readback()
        self.assertTrue(saved["scene_matches_preflight"])
        self.assertFalse(saved["site_geometry_verified"])
        self.assertFalse(saved["effect_verified"])
        path = self.workspace / "Projects/Array.VC0"
        blocks = objects(variant.lstrip("\ufeff"))
        for kind, reason in (("pvShdArrayTable", "table count"), ("pvShdGenObject", "obstacle count")):
            with self.subTest(kind=kind):
                block = next(item for item in blocks if item.object_type == kind)
                lines = variant.splitlines(keepends=True)
                del lines[block.line - 1:block.end_line]
                path.write_text("".join(lines), encoding="utf-8", newline="")
                with self.assertRaisesRegex(ValueError, reason):
                    readback()
        for kind, field, value, reason in (
            ("pvShdArrayTable", "DOrigine", "3.0,4.0,0.5", "differs from preflight"),
            ("pvShdGenObject", "DOrigine", "7.0,5.0,0.0", "differs from preflight"),
            ("pvOrient", "FieldTilt", "38.0", "differs from preflight"),
            ("pvShdArrayTable", "NoOrient", "2", "Orientation 1.*24.*36"),
        ):
            with self.subTest(kind=kind, field=field):
                block = next(item for item in blocks if item.object_type == kind)
                index, original = block.one(field)
                self.assertNotEqual(value, original)
                lines = variant.splitlines(keepends=True)
                lines[index] = replace_value(lines[index], value)
                path.write_text("".join(lines), encoding="utf-8", newline="")
                with self.assertRaisesRegex(ValueError, reason):
                    readback()
