"""The public loss receipt distinguishes omissions, explicit zeros and source-backed inputs."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pvsyst_auto.api.schemas import HouseTaskRequest
from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.engineering._loss_provenance import build_loss_provenance
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.workflows._fixed_design import disclose_design_losses
from pvsyst_auto.workflows.design import EXPECTED_WORKSPACE_BASENAME, simulate_design
from pvsyst_auto.workflows.house import run_house_task
from tests._fixtures import init_workspace, write_utf8_crlf
from tests.unit.core.test_bifacial_utility import UTILITY_OND, UTILITY_PAN, _FakeUtilityCLI
from tests.unit.core.test_components import OND, PAN
from tests.unit.core.test_synthesize import MET_TEXT, SITE_TEXT, FakeCLI, _south_roof_house_and_layout


class LossReceiptTests(unittest.TestCase):
    def test_default_values_and_high_pr(self):
        for metrics in ({"pr": 0.843}, {"pr_percent": 84.3}):
            ledger = build_loss_provenance({}, "as_built", metrics=metrics)
            items = ledger["items"]
            self.assertEqual([items[k]["value"] for k in ledger["defaulted_losses"]], [29, 1.5, 2, 3])
            self.assertEqual(items["dc_cabling"]["unit"], "%_stc")
            self.assertIn("module-tolerance", items["module_quality"]["basis"])
            self.assertEqual(set(ledger["zero_unmodeled_losses"]),
                             {"lid", "soiling", "ac_cabling", "transformer", "unavailability", "horizon", "snow"})
            self.assertTrue(ledger["as_built_loss_confirmation_required"])
            self.assertIn("soiling, ac_cabling, lid, unavailability", ledger["conservative_pr_advisory"])
            self.assertIn("5–10%", ledger["conservative_pr_advisory"])
            self.assertNotIn("snow", ledger["conservative_pr_advisory"])

    def test_declared_values_and_pr_threshold(self):
        spec = {"losses": {"soiling": 2, "LIDLoss": 1.5, "unavailability": {"mode": "none"}},
                "loss_model": {"ac_cabling": {"metal": "Copper", "length_m": 20}}}
        receipt = build_loss_provenance(spec, metrics={"pr_percent": 84.3})
        self.assertIsNone(receipt["conservative_pr_advisory"])
        for key in ("soiling", "ac_cabling", "lid", "unavailability"):
            self.assertEqual(receipt["items"][key]["status"], "declared")
        self.assertEqual(receipt["items"]["soiling"]["value"], 2)
        self.assertEqual(receipt["items"]["lid"]["value"], 1.5)
        self.assertFalse(receipt["as_built_loss_confirmation_required"])
        for metrics in (None, {"pr_percent": 80.99}, {"pr_percent": 79, "pr": .84}):
            self.assertIsNone(build_loss_provenance({}, metrics=metrics)["conservative_pr_advisory"])
        reduced = build_loss_provenance({"soiling": 0, "losses": {"LIDLoss": 0}}, metrics={"pr": .81})
        self.assertEqual(reduced["items"]["soiling"]["status"], "declared")
        self.assertIn("ac_cabling, unavailability are", reduced["conservative_pr_advisory"])

    def test_source_backed_precedence_and_review_only_on_completion(self):
        spec = {"purpose": "as_built", "losses": {"dc_wiring_loss_pct": 0}}
        for purpose, done, expected in (("as_built", False, "ready"), ("as_built", True, "needs_review"),
                                        ("new_design", True, "completed")):
            result = {"status": "completed" if done else "ready", "design_evidence": {}, "warnings": []}
            disclose_design_losses({**spec, "purpose": purpose}, result,
                                   {"applied": {"losses.dc_wiring_loss_pct": 0}}, completed=done)
            ledger = result["loss_provenance"]
            self.assertEqual(ledger, result["design_evidence"]["loss_provenance"])
            self.assertEqual(ledger["items"]["dc_cabling"], {"value": 0, "unit": "%_stc", "status": "source_backed"})
            self.assertEqual(result["status"], expected)
            self.assertEqual(bool(result["warnings"]), expected == "needs_review")
        routes = {"mode": "resistance", "by_subarray": [{"label": "A", "equivalent_mohm": 24}]}
        actual = build_loss_provenance({"losses": {"dc_wiring": routes}}, source_fields={"losses.dc_wiring"})
        self.assertEqual(actual["items"]["dc_cabling"]["status"], "source_backed")

    def workspace(self, pan, ond):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = init_workspace(Path(tmp.name).resolve() / EXPECTED_WORKSPACE_BASENAME)
        for name, data in (("Sites/Geneva_MN90.SIT", SITE_TEXT), ("Meteo/Geneva_MN90_SYN.MET", MET_TEXT),
                           ("ComposPV/PVmodules/Lab440.PAN", pan), ("ComposPV/Inverters/Lab50.OND", ond)):
            write_utf8_crlf(root / name, data)
        return root, VariantStore(root, ComponentStore(root))

    def test_ground_tracker_preview_and_completed_as_built(self):
        root, store = self.workspace(UTILITY_PAN, UTILITY_OND)
        spec = {"scope": "ground_tracker", "purpose": "as_built", "new_project": "LossTracker.PRJ",
                "year": 2024, "module": {"file_name": "Lab440.PAN"}, "inverter": {"file_name": "Lab50.OND"},
                "subarrays": [{"n_mod_serie": 16, "n_string_ch": 2, "n_inv_mppt": 2}],
                "weather": {"mode": "existing", "sit_name": "Geneva_MN90.SIT", "met_name": "Geneva_MN90_SYN.MET"},
                "ground_layout": {"pitch_m": 12.0, "shed_count": 2, "module_columns": 16}}
        cli = _FakeUtilityCLI(root, year=2024)
        for dry in (True, False):
            with patch("pvsyst_auto.workflows.design.run_utility_design", return_value={
                    "status": "ready" if dry else "completed", "metrics": None if dry else {"pr_percent": 84.3},
                    "artifacts": {}, "warnings": [], "issues": []}):
                result = simulate_design(cli, store, spec=spec, dry_run=dry)
            self.assertEqual(result["status"], "ready" if dry else "needs_review", result.get("issues"))
            ledger = result["loss_provenance"]
            self.assertEqual(result["design_evidence"]["loss_provenance"], ledger)
            self.assertEqual(ledger["items"]["thermal_u_factor"]["value"], 29)
            self.assertEqual(bool(ledger["conservative_pr_advisory"]), not dry)
            self.assertEqual(any("Confirm as-built loss" in w for w in result["warnings"]), not dry)

    def test_rooftop_preview_uses_roof_default_and_declared_zero(self):
        root, store = self.workspace(PAN, OND)
        house, layout = _south_roof_house_and_layout()
        request = HouseTaskRequest(site_name="Geneva_MN90.SIT", met_name="Geneva_MN90_SYN.MET",
            pan_name="Lab440.PAN", ond_name="Lab50.OND", new_project="LossRoof.PRJ", variant_name="Receipt",
            year=1990, house=house, layout=layout, report_pdf=False, shading_mode="linear", soiling=0)
        result = run_house_task(store, store.components, FakeCLI(root / "PVsystCLI.exe", root),
                                request=request.model_dump(exclude_none=True), dry_run=True)
        self.assertEqual(result["status"], "ready", result.get("issues"))
        receipt = result["loss_provenance"]
        self.assertEqual((receipt["purpose"], receipt["items"]["thermal_u_factor"]["value"]), ("new_design", 20))
        self.assertEqual(receipt["items"]["soiling"]["status"], "declared")
