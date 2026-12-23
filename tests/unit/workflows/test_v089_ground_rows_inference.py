"""BLIND-012: unlimited electrical shading needs the module count across the shed."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pvsyst_auto.components.store import ComponentStore, electrical_inventory
from pvsyst_auto.modeling._ground_geometry import resolved_geometry
from pvsyst_auto.modeling.resolve import apply_ground_resolution
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.workflows.design import EXPECTED_WORKSPACE_BASENAME, simulate_design
from tests._fixtures import init_workspace, write_utf8_crlf
from tests.unit.core.test_bifacial_utility import (
    MET_TEXT, SITE_TEXT, UTILITY_OND, UTILITY_PAN, _FakeUtilityCLI, _capacity_spec,
)


NIST_LAYOUT = {"pitch_m": 4.88, "collector_width_m": 4.85, "shed_count": 5,
               "module_orientation": "landscape", "spacing_y_m": 0.02}


class GeometryTests(unittest.TestCase):
    def test_landscape_uses_pan_width_for_sheds_and_trackers(self):
        for scope in ("ground_sheds", "ground_tracker"):
            with self.subTest(scope=scope):
                g = resolved_geometry(scope, NIST_LAYOUT, 0.994, 1.640)
                self.assertIs(g["module_rows_inferred"], True)
                self.assertEqual((g["module_rows"], g["collector_width_m"]), (5, 4.85))

    def test_portrait_uses_pan_height_and_only_the_inter_module_gaps(self):
        g = resolved_geometry("ground_sheds", {"collector_width_m": 3.30}, 0.994, 1.640)
        self.assertEqual((g["module_rows"], g["module_rows_inferred"]), (2, True))
        gap_case = {"collector_width_m": 2.7, "spacing_y_m": 0.6}
        self.assertEqual(resolved_geometry("ground_sheds", gap_case, 0.994, 1)["module_rows"], 2)
        with self.assertRaisesRegex(ValueError, "chord"):
            resolved_geometry("ground_sheds", gap_case, 0.994, 0)

    def test_no_width_or_3d_geometry_does_not_trigger_inference(self):
        for scope, rows in (("ground_sheds", 2), ("ground_tracker", 2), ("ground_dome", 1)):
            for layout in ({}, {**NIST_LAYOUT, "model_mode": "3d"}):
                with self.subTest(scope=scope, layout=layout):
                    g = resolved_geometry(scope, layout, 0.994, 1.640)
                    self.assertEqual(g["module_rows"], rows)
                    self.assertNotIn("module_rows_inferred", g)
                    self.assertNotIn("module_rows_width_mismatch", g)

    def test_half_chord_difference_does_not_warn(self):
        layout = {"collector_width_m": 2.5, "module_rows": 2, "spacing_y_m": 0.0}
        self.assertNotIn("module_rows_width_mismatch",
                         resolved_geometry("ground_sheds", layout, 0.9, 1.0))


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = init_workspace(Path(tmp.name).resolve() / EXPECTED_WORKSPACE_BASENAME)
        # Reproduce the measured geometry with the existing lab electrical/weather fixtures.
        pan = UTILITY_PAN.replace("LargApp=1.032", "LargApp=0.994").replace("LongApp=1.996", "LongApp=1.640")
        for name, data in (("ComposPV/PVmodules/Lab440.PAN", pan), ("ComposPV/Inverters/Lab50.OND", UTILITY_OND),
                           ("Sites/Geneva_MN90.SIT", SITE_TEXT), ("Meteo/Geneva_MN90_SYN.MET", MET_TEXT)):
            write_utf8_crlf(self.ws / name, data)
        self.components = {"PAN": {"name": "Lab440.PAN", "electrical": electrical_inventory("PAN", pan)},
                           "OND": {"name": "Lab50.OND", "electrical": electrical_inventory("OND", UTILITY_OND)}}
        self.store = VariantStore(self.ws, ComponentStore(self.ws))
        self.spec = {"scope": "ground_sheds", "new_project": "GroundRows.PRJ", "year": 2024,
                     "target_dc_kw": 100.0, "tilt": 20.0, "azimuth": 0.0,
                     "module": {"file_name": "Lab440.PAN"}, "inverter": {"file_name": "Lab50.OND"},
                     "weather": {"mode": "existing", "sit_name": "Geneva_MN90.SIT", "met_name": "Geneva_MN90_SYN.MET"},
                     "capacity": _capacity_spec(), "ground_layout": dict(NIST_LAYOUT)}

    def resolve(self):
        result = {"warnings": [], "issues": [], "preview": {}}
        updated, _, _, blocked = apply_ground_resolution(
            self.store, spec=self.spec, components=self.components,
            result=result,
        )
        self.assertFalse(blocked, result["issues"])
        return updated, result

    def test_inference_is_applied_and_disclosed_for_manual_and_auto_sizing(self):
        for auto in (False, True):
            if auto:
                del self.spec["capacity"]
                self.spec["sizing_mode"] = "auto_from_components"
            with self.subTest(auto=auto):
                updated, result = self.resolve()
                self.assertEqual(updated["ground_layout"]["module_rows"], 5)
                self.assertNotIn("module_rows", self.spec["ground_layout"])
                summary = result["design_summary"]
                self.assertTrue(summary["resolved_layout"]["module_rows_inferred"])
                if auto:
                    layout = updated["ground_layout"]
                    self.assertEqual(layout["shed_count"] * layout["module_rows"] * layout["module_columns"],
                                     summary["available_slots"])
                warning = next(w for w in result["warnings"] if "NModInWidth" in w)
                for token in ("4.850", "landscape", "0.994", "module_rows=5", "override"):
                    self.assertIn(token, warning)

    def test_explicit_rows_survive_with_specific_mismatch_warning(self):
        self.spec["ground_layout"]["module_rows"] = 2
        updated, result = self.resolve()
        geom = result["design_summary"]["resolved_layout"]
        self.assertNotIn("module_rows_inferred", geom)
        self.assertEqual((updated["ground_layout"]["module_rows"], geom["collector_width_m"]), (2, 4.85))
        warning = geom["module_rows_width_mismatch"]
        self.assertIn(warning, result["warnings"])
        for token in ("module_rows=2", "2.008", "4.850", "landscape", "NModInWidth=2"):
            self.assertIn(token, warning)

    def test_dry_run_digest_replays_and_writes_five_rows_to_variant(self):
        cli = _FakeUtilityCLI(self.ws)
        calendar = {"issues": [], "warnings": [], "year": 2024, "rows": 8784}
        with patch("pvsyst_auto.workflows.utility.inspect_met_calendar", return_value=calendar):
            dry = simulate_design(cli, self.store, spec=self.spec, dry_run=True)
            self.assertEqual(dry["status"], "ready", dry["issues"])
            replay = dict(self.spec, expected_design_digest=dry["design_digest"])
            executed = simulate_design(cli, self.store, spec=replay, dry_run=False)
        self.assertEqual(executed["status"], "completed", executed["issues"])
        self.assertEqual(executed["design_digest"], dry["design_digest"])
        vc = (self.ws / "Projects/GroundRows.VC0").read_text(encoding="utf-8-sig")
        self.assertRegex(vc, r"(?m)^\s*NModInWidth=5\s*$")
