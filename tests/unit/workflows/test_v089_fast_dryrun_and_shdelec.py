"""Component-only utility preflight and SFI coverage of native unlimited shed orientations."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.engineering.review import discover_design_inputs
from pvsyst_auto.modeling._ground_design import fast_lookup_explicit_components
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.workflows.design import EXPECTED_WORKSPACE_BASENAME, simulate_design
from tests._fixtures import init_workspace, write_utf8_crlf
from tests.unit.core.test_bifacial_utility import UTILITY_OND, UTILITY_PAN, _capacity_spec, _FakeUtilityCLI
from tests.unit.core.test_synthesize import MET_TEXT, SITE_TEXT

DISCOVERY = "pvsyst_auto.workflows.design.discover_design_inputs"


class UtilityPreflightAndSfiTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = init_workspace(Path(tmp.name).resolve() / EXPECTED_WORKSPACE_BASENAME)
        for path, fixture in (("Sites/Weather.SIT", SITE_TEXT), ("Meteo/Weather.MET", MET_TEXT),
                              ("ComposPV/PVmodules/Lab440.PAN", UTILITY_PAN),
                              ("ComposPV/Inverters/Lab50.OND", UTILITY_OND)):
            write_utf8_crlf(self.root / path, fixture)
        self.store = VariantStore(self.root, ComponentStore(self.root))
        self.cli = _FakeUtilityCLI(self.root, site="Weather.SIT", met="Weather.MET")
        self.spec = dict(scope="ground_sheds", new_project="Shed.PRJ", year=2024, target_dc_kw=100.0,
                         tilt=20.0, azimuth=0.0, module={"file_name": "Lab440.PAN"},
                         inverter={"file_name": "Lab50.OND"}, capacity=_capacity_spec(),
                         weather=dict(mode="existing", sit_name="Weather.SIT", met_name="Weather.MET"))
        calendar = patch("pvsyst_auto.workflows.utility.inspect_met_calendar",
                         return_value={"issues": [], "warnings": [], "year": 2024, "rows": 8784})
        calendar.start()
        self.addCleanup(calendar.stop)

    def test_explicit_dry_run_skips_discovery_without_digest(self):
        self.spec["module"]["manufacturer"] = "lAb"
        self.spec["inverter"]["model"] = "50KW"
        with patch(DISCOVERY, side_effect=AssertionError("unexpected template scan")) as scan:
            for verbose in (False, True):
                result = simulate_design(self.cli, self.store, spec=self.spec, dry_run=True, verbose=verbose)
                self.assertEqual((result["status"], result["stage"]), ("ready", "preflight"), result["issues"])
                preview = result["preview"]["discovery"]
                if verbose:
                    self.assertTrue(preview["fast_direct_lookup"])
                    self.assertEqual(preview["candidates"]["templates"], [])
                    self.assertEqual(result["selected"], preview["resolved_components"])
                else:
                    self.assertEqual(preview["candidates"]["templates"]["summary"]["scanned_count"], 0)
                self.assertEqual(result["selected"]["PAN"]["name"], "Lab440.PAN")
                self.assertEqual(result["selected"]["OND"]["model"], "50kW")
            scan.assert_not_called()
        self.assertFalse(list((self.root / "Projects").glob("*.PRJ")))

    def test_ineligible_selectors_use_full_discovery(self):
        cases = (("module", {"file_name": "missing.PAN"}, "blocked"),
                 ("module", {"file_name": "Lab440.PAN", "manufacturer": "other"}, "blocked"),
                 ("inverter", {"file_name": "Lab50.OND", "model": "other"}, "blocked"),
                 ("module", {"manufacturer": "Lab", "model": "440W"}, "ready"))
        for key, selector, status in cases:
            with self.subTest(selector=selector), patch(DISCOVERY, wraps=discover_design_inputs) as scan:
                result = simulate_design(self.cli, self.store, spec={**self.spec, key: selector}, dry_run=True)
                scan.assert_called_once()
                self.assertIsNone(scan.call_args.kwargs["capacity"])
                self.assertEqual(result["status"], status, result["issues"])
                if status == "blocked":
                    self.assertEqual(result["stage"], "discovery")
                    self.assertTrue(result["issues"])

    def test_fallback_still_reports_actual_template_rejections(self):
        for i in range(5):
            (self.root / "Projects" / f"Broken{i}.PRJ").write_text("invalid project", encoding="utf8")
        spec = {**self.spec, "module": {"manufacturer": "Lab", "model": "440W"}}
        for verbose in (False, True):
            result = simulate_design(self.cli, self.store, spec=spec, dry_run=True, verbose=verbose)
            self.assertEqual(result["status"], "ready", result["issues"])
            preview = result["preview"]["discovery"]
            templates = preview["candidates"]["templates"]
            if verbose:
                self.assertEqual(len(templates), 5)
                self.assertFalse(any(candidate["valid"] for candidate in templates))
                self.assertIn("selection_rule", preview)
            else:
                self.assertEqual(templates["summary"]["rejected_count"], 5)
                self.assertTrue(templates["summary"]["truncated"])

    def test_template_selectors_never_use_fast_lookup(self):
        for key, value in (("template_project", "Seed.PRJ"), ("variant", "VC1")):
            self.assertIsNone(fast_lookup_explicit_components(self.store, {**self.spec, key: value}))

    def test_actual_sfi_follows_unlimited_sheds_saved_flag(self):
        for label, layout, enabled in (("Default", {}, True), ("On", {"electrical_effect": True}, True),
                                       ("Off", {"electrical_effect": False}, False)):
            with self.subTest(label=label):
                spec = {**self.spec, "new_project": label + ".PRJ", "ground_layout": layout}
                result = simulate_design(self.cli, self.store, spec=spec, dry_run=False)
                self.assertIn(result["status"], ("completed", "needs_review"), result["issues"])
                native = self.store.inspect_parameters(spec["new_project"], "VC0")["orientations"][0]["values"]
                self.assertEqual((native["FieldType"], native["UsesElectricalEffect"]), ("Sheds", str(enabled)))
                sfi = Path(self.cli.runs[-1]["sfi"]).read_text(encoding="utf8")
                self.assertEqual(sfi.count("viShdElec"), int(enabled))
                self.assertIn("viGlobShd", sfi)
                # Mock native output omits ShdElec even when requested: retain observed headers, not the SFI list.
                self.assertNotIn("ShdElec", result["metrics"]["exported_columns"])
                self.assertIn("physical_effects", result)
