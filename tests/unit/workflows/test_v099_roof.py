"""Synthetic roof cross-sections and offline revision preflight."""
import json
import math
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.engineering.comparison import build_project_handoff
from pvsyst_auto.project.synthesize import synthesize_project_and_variant
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.workflows._roof_section import check_roof_section
from pvsyst_auto.workflows.revision import export_engineering_delivery, load_engineering_run, run_engineering_task
from tests._fixtures import init_workspace, write_utf8_crlf
from tests.unit.workflows.test_v098_revision import _OfflineRevision


def section(**overrides):
    return {"source": "Section B, rev 6", "unit": "mm", "low_edge": 200, "slope_length": 2000,
            "max_high_edge": 1200, "pitch": 3100, "min_clearance": 1100, "tilt_deg": 20, **overrides}


class RoofSectionTests(unittest.TestCase):
    check = staticmethod(check_roof_section)

    def test_exact_normalization_and_projection(self):
        metric = section(unit="m", low_edge=0.2, slope_length=2, max_high_edge=1.2, pitch=3.1, min_clearance=1.1)
        for tilt in (0, 20, 30, 42, 90):
            with self.subTest(tilt=tilt):
                result = self.check(section(), tilt_deg=tilt, source_tilt_deg=20)
                metres = self.check(metric, tilt_deg=tilt, source_tilt_deg=20)
                for field in ("high_edge_m", "projection_m", "clearance_m", "status"):
                    self.assertEqual(result[field], metres[field])
                self.assertAlmostEqual(result["high_edge_m"], 0.2 + 2 * math.sin(math.radians(tilt)))
                self.assertAlmostEqual(result["projection_m"], 2 * math.cos(math.radians(tilt)))
                self.assertAlmostEqual(result["clearance_m"], 3.1 - result["projection_m"])
                self.assertEqual(result["status"], "compliant" if tilt <= 30 else "blocked")
                json.dumps(result, allow_nan=False)

    def test_inclusive_limits_without_rounding_away_real_excess(self):
        self.assertEqual(self.check(section(), tilt_deg=30)["high_edge_m"], 1.2)
        self.assertEqual(self.check(section(), tilt_deg=0)["clearance_m"], 1.1)
        self.assertEqual(self.check(section(max_high_edge=1199.999999), tilt_deg=30)["status"], "blocked")
        self.assertEqual(self.check(section(min_clearance=1100.000001), tilt_deg=0)["status"], "blocked")
        vertical = self.check(section(max_high_edge=2200, min_clearance=3100), tilt_deg=90)
        self.assertEqual((vertical["status"], vertical["projection_m"]), ("compliant", 0))
        self.assertEqual(self.check(section(max_high_edge=2200, min_clearance=2100), tilt_deg=60)["status"], "compliant")


    def test_height_and_clearance_failures_accumulate(self):
        geometry = section(max_high_edge=700, pitch=1500, min_clearance=0)
        result = self.check(geometry, tilt_deg=30)
        self.assertEqual(result["status"], "blocked")
        self.assertLess(result["clearance_m"], 0)
        self.assertIn("max_high_edge", str(result["issues"]))
        self.assertIn("min_clearance", str(result["issues"]))
        authorized = self.check(geometry, tilt_deg=30, sensitivity_authorization="Owner instruction 8")
        self.assertEqual(authorized["status"], "sensitivity_only")
        self.assertTrue(authorized["construction_withheld"])
        self.assertEqual(authorized["issues"], result["issues"])

    def test_each_missing_field_and_invalid_values_are_unverified(self):
        self.assertEqual(self.check(None, tilt_deg=20)["status"], "unverified")
        for field in section():
            with self.subTest(field=field):
                geometry = section()
                del geometry[field]
                result = self.check(geometry, tilt_deg=20, source_tilt_deg=20, sensitivity_authorization="Study")
                self.assertEqual(result["status"], "unverified")
                self.assertIn(field, str(result["issues"]))
        for overrides in ({"source": " "}, {"unit": "cm"}, {"pitch": True}, {"low_edge": -1},
                          {"min_clearance": "0"}, {"slope_length": 0}, {"max_high_edge": math.inf},
                          {"tilt_deg": math.nan}, {"tilt_deg": 91}):
            with self.subTest(overrides=overrides):
                result = self.check(section(**overrides), tilt_deg=20)
                self.assertEqual(result["status"], "unverified")
                json.dumps(result, allow_nan=False)
        for tilt in (None, False, -1, math.nan, 91):
            self.assertEqual(self.check(section(), tilt_deg=tilt)["status"], "unverified")
        incomplete = self.check(section(slope_length=None, pitch=None), tilt_deg=20)
        self.assertIn("slope_length", str(incomplete["issues"]))
        self.assertIn("pitch", str(incomplete["issues"]))

    def test_native_source_conflict_cannot_be_authorized(self):
        result = self.check(section(), tilt_deg=20, source_tilt_deg=20.001, sensitivity_authorization="Study")
        self.assertEqual(result["status"], "blocked")
        self.assertIn("source", str(result["issues"]))




class TiltRevisionFixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = init_workspace(Path(temporary.name) / "Workspace")
        self.store = VariantStore(root, components=ComponentStore(root))
        self.cli = _OfflineRevision(root)
        self.projects = root / "Projects"
        write_utf8_crlf(root / "Sites/Plain.SIT", "PVObject_=pvSite\n  Site=Office\n  TimeZone=1.0\n"
                        "  Latitude=40.2\n  Longitude=12.3\nEnd of PVObject pvSite\n")
        write_utf8_crlf(root / "Meteo/Station.MET", "PVObject_=pvMeteo\n  Site=Office\n  Year=2024\n"
                        + "\n".join(f"2024/{month:02d}/01 00:00,0,20" for month in range(1, 13))
                        + "\nEnd of PVObject pvMeteo\n")

    def synthesize(self, **geometry):
        return synthesize_project_and_variant(self.store, site_name="Plain.SIT", met_name="Station.MET", **geometry)


class RoofRevisionTests(TiltRevisionFixture):
    def setUp(self):
        super().setUp()
        project = self.synthesize(tilt_deg=20)
        (self.projects / "Office.PRJ").write_text(project["prj_text"], encoding="utf-8", newline="")
        (self.projects / "Office.VC0").write_text(project["vc0_text"], encoding="utf-8", newline="")
        self.original = self.store.inspect_project("Office.PRJ")["files"]

    def revise(self, **options):
        request = dict(source_project="Office.PRJ", source_variant="VC0", new_project="Copy.PRJ", new_variant="VC1",
                       objective="Check revised tilt", year=2024, nominal_dc_power_kw=18.0, power_source="Schedule",
                       changes={"tilt": 35}, roof_section=section())
        return run_engineering_task(self.cli, self.store, **{**request, **options})

    def test_new_name_alone_is_not_authority_in_either_pipeline(self):
        for changes in ({"tilt": 35}, {"tilt": 35, "scene_conflict_policy": "block"}):
            for authority in (None, " ", True):
                with self.subTest(changes=changes, authority=authority):
                    result = self.revise(changes=changes, sensitivity_authorization=authority, dry_run=False)
                    self.assertEqual(result["status"], "blocked", result["issues"])
                    self.assertIn("roof_section_check", result, result["issues"])
                    self.assertEqual(result["roof_section_check"]["status"], "blocked")
                    self.assertIn("max_high_edge", str(result["issues"]))
        self.assertFalse(self.cli.calls)
        self.assertFalse((self.projects / "Copy.PRJ").exists())
        self.assertFalse(list((self.store.workspace / "Results").iterdir()))
        self.assertEqual(self.original, self.store.inspect_project("Office.PRJ")["files"])

    def test_invalid_sections_stop_before_mutation_in_both_modes(self):
        with patch.object(self.store, "clone_project") as clone, patch.object(self.cli, "run_simulation") as run:
            for dry_run in (True, False):
                for geometry in (section(), section(tilt_deg=35), section(low_edge=None)):
                    with self.subTest(dry_run=dry_run, section=geometry):
                        result = self.revise(roof_section=geometry, dry_run=dry_run)
                        self.assertEqual((result["status"], result["stage"]), ("blocked", "preflight"))
            clone.assert_not_called()
            run.assert_not_called()
        self.assertFalse(list((self.store.workspace / "Results").iterdir()))
        self.assertEqual(self.original, self.store.inspect_project("Office.PRJ")["files"])




    def test_saved_tilt_drift_invalidates_preflight_before_simulation(self):
        update = self.store.update_parameters

        def drift(*args, **options):
            if not options.get("dry_run"):
                options["orientation_updates"] = {"FieldTilt": 35}
            return update(*args, **options)

        with patch.object(self.store, "update_parameters", side_effect=drift), \
                patch.object(self.cli, "run_simulation", wraps=self.cli.run_simulation) as run:
            result = self.revise(changes={"tilt": 25}, dry_run=False)
            run.assert_not_called()
        self.assertEqual(result["status"], "failed")
        self.assertIn("tilt", result["error"])
        check = result["roof_section_check"]
        self.assertEqual(check["native_tilt_deg"], 35)
        self.assertGreater(check["high_edge_m"], check["max_high_edge_m"])
        self.assertFalse(check["readback_verified"])
        self.assertTrue(check["construction_withheld"])
        self.assertTrue(result["source_preserved"])

    def test_native_change_during_simulation_invalidates_the_saved_pass(self):
        simulate = self.cli.run_simulation

        def change_during_run(project, variant, **options):
            output = simulate(project, variant, **options)
            saved = self.store.inspect_parameters(project, variant)
            self.store.update_parameters(project, variant, saved["sha256"], saved["subarrays"][0]["id"],
                                         saved["orientations"][0]["id"], orientation_updates={"FieldTilt": 40})
            return output

        with patch.object(self.cli, "run_simulation", side_effect=change_during_run):
            result = self.revise(changes={"tilt": 25}, dry_run=False)
        self.assertEqual((result["status"], result["stage"]), ("failed", "results"))
        self.assertFalse(result["native_consumption_verified"])
        self.assertTrue(result["source_preserved"])
        persisted = json.loads(Path(result["artifacts"]["manifest"]).read_text(encoding="utf-8"))
        check = persisted["roof_section_check"]
        self.assertEqual(check["status"], "blocked")
        self.assertEqual(check["native_tilt_deg"], 40)
        self.assertIn("max_high_edge", str(check["issues"]))

    def test_sensitive_run_load_and_delivery_never_upgrade_construction_status(self):
        limit = {"max_active_kw": 11.2, "source": "Technical schedule"}
        result = self.revise(sensitivity_authorization="Owner study", inverter_limit=limit, dry_run=False)
        self.assertEqual(result["status"], "needs_review", result.get("error", result["issues"]))
        self.assertTrue(result["source_preserved"])
        self.assertEqual(self.original, self.store.inspect_project("Office.PRJ")["files"])
        manifest = Path(result["artifacts"]["manifest"])
        loaded = load_engineering_run(self.store, manifest.name)
        check = loaded["roof_section_check"]
        self.assertEqual(loaded["inverter_limit"], limit)
        self.assertEqual(check["status"], "sensitivity_only")
        self.assertEqual(check["native_source_tilt_deg"], 20)
        self.assertEqual(check["native_tilt_deg"], 35)
        self.assertTrue(check["readback_verified"])
        self.assertEqual(check, result["roof_section_check"])
        for dry_run in (True, False):
            delivery = export_engineering_delivery(self.store, manifest_name=manifest.name,
                                                   output_name="Study.zip", dry_run=dry_run)
            self.assertEqual(delivery["status"], "ready" if dry_run else "exported", delivery["issues"])
            self.assertEqual(delivery["roof_section_check"], check)
            self.assertTrue(delivery["review_required"])
            self.assertIn("sensitivity_only", delivery["summary_markdown"])
            self.assertIn("不可施工", delivery["summary_markdown"])
            self.assertIn("Section B, rev 6", delivery["inputs_markdown"])
        with ZipFile(delivery["artifact"]["zip"]) as archive:
            replay = json.loads(archive.read("replay.json"))
            self.assertEqual(replay["runs"][0]["roof_section_check"], check)
            for document in ("summary.md", "inputs.md", "differences.md"):
                self.assertIn("sensitivity_only", archive.read(document).decode())
        for key, replacement in (("roof_section_check", {**check, "status": "compliant"}),
                                 ("roof_section", section(max_high_edge=3000)), ("sensitivity_authorization", None),
                                 ("requested_changes", {"tilt": 20}), ("status", "completed"),
                                 ("source_preserved", False), ("source_project", "copy.PRJ"), ("warnings", [])):
            with self.subTest(key=key):
                manifest.write_text(json.dumps({**loaded, key: replacement}), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "[Rr]oof"):
                    load_engineering_run(self.store, manifest.name)
        stale = {key: value for key, value in loaded.items()
                 if key not in ("roof_section_check", "roof_section", "sensitivity_authorization")}
        manifest.write_text(json.dumps(stale), encoding="utf-8")
        delivery = export_engineering_delivery(self.store, manifest_name=manifest.name, output_name="Stale.zip", dry_run=False)
        self.assertEqual(delivery["status"], "blocked")
        self.assertFalse((manifest.parent / "Stale.zip").exists())
        del stale["input_handoff"]["roof_section_check"]
        manifest.write_text(json.dumps(stale), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "[Rr]oof"):
            load_engineering_run(self.store, manifest.name)
