"""Public job polling, house artifact roles, and unlimited ground scene geometry."""
from __future__ import annotations

import unittest
from unittest.mock import patch

from pvsyst_auto.modeling.scene import build_scene_from_ground, scene_summary
from pvsyst_auto.workflows import _sim_jobs, house
from pvsyst_auto.workflows.design import simulate_design
from tests.unit.workflows import test_v089_ground_rows_inference as ground


class PublicJobAndHouseTests(unittest.TestCase):
    def test_poll_hint_only_for_active_jobs(self):
        for status in ("queued", "running", "completed", "failed", "cancelled"):
            row = {"tool_name": "pvsyst_run_house_task", "job_id": "123", "job_status": status}
            with self.subTest(status=status):
                reply = _sim_jobs._public(row)
                if status in ("queued", "running"):
                    self.assertEqual(reply["poll_hint"], "Poll with pvsyst_run_house_task(job_id='123')")
                else:
                    self.assertNotIn("poll_hint", reply)

    def test_completed_public_variants_do_not_change_checkpoint(self):
        artifacts = {"working_variant": "Projects/Roof.VC0", "native_variant": "Projects/Roof.VC1"}
        record = {"variant": "VC1", "working_variant": "VC1", "artifacts": artifacts}
        for phase in ("project_created", "native_saved"):
            self.assertEqual(house._public({**record, "phase": phase})["artifacts"], artifacts)
        for status in ("completed", "needs_review"):
            reply = house._public({**record, "phase": "completed", "status": status})
            self.assertEqual(reply["artifacts"], {"native_variant": "Projects/Roof.VC1",
                                                  "draft_variant": "Projects/Roof.VC0"})
            self.assertTrue(reply["artifacts"]["native_variant"].endswith("." + reply["working_variant"]))
        self.assertEqual(record["artifacts"]["working_variant"], "Projects/Roof.VC0")
        self.assertNotIn("draft_variant", record["artifacts"])


class GroundSceneTests(unittest.TestCase):
    def test_single_orientation_is_bounded_and_geometry_sensitive(self):
        orient = {"tilt_deg": 20., "azimuth_deg": 0., "modules_assigned": 101, "module_rows": 2,
                  "pitch_m": 4.88, "collector_width_m": 4.85, "shed_count": 5}
        def scene(**changes):
            return build_scene_from_ground(orientations=[{**orient, **changes}])

        baseline = scene()
        for key, value in (("pitch_m", 9.44), ("tilt_deg", 21), ("azimuth_deg", 1),
                           ("shed_count", 6), ("collector_width_m", 4.90), ("module_rows", 3)):
            with self.subTest(key=key):
                self.assertNotEqual(scene(**{key: value}).scene_id, baseline.scene_id)
        huge = scene(shed_count=10**8)
        self.assertEqual(len(huge.tables), 1)
        self.assertEqual(scene_summary(huge)["table_count"], 10**8)
        self.assertEqual(huge.total_modules, 101)
        self.assertEqual(scene().scene_id, baseline.scene_id)

    def test_unlimited_public_design_preview_uses_resolved_layout(self):
        fixture = ground.WorkflowTests("test_explicit_rows_survive_with_specific_mismatch_warning")
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        cli = ground._FakeUtilityCLI(fixture.ws)
        for scope in ("ground_sheds", "ground_tracker"):
            ids = []
            for pitch in (4.88, 9.44, 4.88):
                spec = {**fixture.spec, "scope": scope,
                        "ground_layout": {**fixture.spec["ground_layout"], "pitch_m": pitch}}
                if scope == "ground_tracker":
                    spec.pop("tilt")  # HSAT forbids a fixed tilt.
                with patch("pvsyst_auto.workflows.utility.inspect_met_calendar",
                           return_value={"issues": [], "warnings": [], "year": 2024, "rows": 8784}):
                    result = simulate_design(cli, fixture.store, spec=spec, dry_run=True, verbose=True)
                with self.subTest(scope=scope, pitch=pitch):
                    self.assertEqual(result["status"], "ready", result.get("issues"))
                    scene = result["scene_summary"]
                    design = result["design_summary"]
                    self.assertEqual(scene["table_count"], 5)
                    self.assertEqual(scene["table_count"], design["orientations"][0]["table_count"])
                    self.assertEqual(scene["total_modules"], design["orientations"][0]["wired_modules"])
                    ids.append(scene["scene_id"])
            self.assertNotEqual(ids[0], ids[1])
            self.assertEqual(ids[0], ids[2])
