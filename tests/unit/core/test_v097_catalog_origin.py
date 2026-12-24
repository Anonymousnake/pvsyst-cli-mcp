"""Library identity for catalog OND recommendations and opt-in fallbacks."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pvsyst_auto.api import engineering
from pvsyst_auto.components.single_diode import synthesize_ond_from_datasheet, synthesize_pan_from_datasheet
from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.engineering._workspace_catalog import parse_ond_entry
from pvsyst_auto.engineering.catalog_selection import select_pv_inverter_from_catalog
from pvsyst_auto.engineering.verification_gate import propose_bounded_ab_retry


class CatalogOriginTests(unittest.TestCase):
    filename = "Converter-A.OND"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.store = ComponentStore(root, builtin=root / "installed")
        self.store._folder("PAN").mkdir(parents=True)
        panel, _ = synthesize_pan_from_datasheet(
            manufacturer="Fixture", model="Cell-A", pnom_w=400, voc_v=48, vmp_v=40, isc_a=11, imp_a=10,
            width_m=1.1, height_m=1.95,
        )
        self.store._path("PAN", "Cell-A.PAN").write_text(panel, encoding="utf-8", newline="")

    def write_ond(self, library, voltage=400, filename=None):
        self.store._folder("OND", library).mkdir(parents=True, exist_ok=True)
        inverter, _ = synthesize_ond_from_datasheet(
            manufacturer="Fixture", model=f"{library}-model", pnom_ac_kw=16, vout_ac_v=voltage,
            vmpp_min_v=180, vmpp_max_v=800, vabs_max_v=950, nb_mppt=2, nb_inputs=4, idc_max_a=60,
        )
        self.store._path("OND", filename or self.filename, library).write_text(inverter, encoding="utf-8", newline="")

    def public_size(self, ond_name, catalog_selection=None):
        with patch.object(engineering, "cli", return_value=SimpleNamespace(workspace=self.store.workspace)), patch.object(
            engineering, "variant_store", return_value=SimpleNamespace(components=self.store),
        ):
            return engineering.pvsyst_suggest_sizing(
                pan_name="Cell-A.PAN", ond_name=ond_name, target_dc_kw=17.6, catalog_selection=catalog_selection,
            )

    def select(self, *, fallback=True, verified_only=True):
        return select_pv_inverter_from_catalog(
            self.store, pan_name="Cell-A.PAN", target_dc_kw=17.6, min_ambient_c=-5, ac_voltage_v=400,
            verified_only=verified_only, fallback_to_workspace_generic=fallback,
        )

    def assert_fallback(self, result, library):
        self.assertEqual(result["status"], "fallback_generic_warning")
        self.assertTrue(result["used_generic_fallback"])
        self.assertTrue(result["red_warnings"])
        candidate = result["recommended"]
        self.assertEqual(result["top_candidates"], [candidate])
        self.assertEqual(candidate["model"], f"{library}-model")
        self.assertEqual(candidate["native_filename"], self.filename)
        self.assertEqual(candidate["component_id"], f"{library}:{self.filename}")
        self.assertTrue(candidate["is_generic_fallback"])
        self.assertFalse(candidate["native_verified"])
        self.assertEqual(candidate["trust_tier"], "unverified_workspace_fallback")
        self.assertIn(f"{library}_generic_fallback", " ".join(candidate["assumptions"]))

    def test_builtin_only_requires_explicit_fallback(self):
        self.write_ond("builtin")
        blocked = self.select(fallback=False)
        self.assertEqual(blocked["status"], "blocked_no_match")
        self.assertIsNone(blocked["recommended"])
        self.assertEqual(blocked["top_candidates"], [])
        result = self.select()
        self.assert_fallback(result, "builtin")
        replay = self.public_size(result["recommended"]["native_filename"])
        self.assertEqual(replay["components"]["OND"]["library"], "builtin")

    def test_workspace_only_keeps_normal_and_fallback_filename_conventions(self):
        self.write_ond("workspace")
        selected = self.select(verified_only=False)
        self.assertEqual(selected["status"], "selected")
        self.assertEqual(selected["recommended"]["component_id"], self.filename)
        self.assertFalse(selected["used_generic_fallback"])
        self.assert_fallback(self.select(), "workspace")

    def test_same_name_prefers_eligible_workspace(self):
        self.write_ond("builtin")
        self.write_ond("workspace")
        self.assert_fallback(self.select(), "workspace")

    def test_shadowed_builtin_cannot_be_replayed_as_rejected_workspace_equipment(self):
        self.write_ond("workspace", voltage=600)
        self.write_ond("builtin")
        replay = self.public_size(self.filename)
        self.assertEqual(replay["components"]["OND"]["library"], "workspace")
        result = self.public_size("auto", {
            "min_ambient_c": -5, "ac_voltage_v": 400, "fallback_to_workspace_generic": True,
        })
        self.assertEqual(result["rejected_candidates"][0]["component_id"], self.filename)
        self.assertEqual(result["status"], "blocked_no_match")
        self.assertIsNone(result["recommended"])
        self.assertEqual(result["top_candidates"], [])
        self.assertFalse(result["used_generic_fallback"])
        self.assertEqual(result["gap_specification"]["shadowed_builtin_ids"], [f"builtin:{self.filename}"])
        retry = propose_bounded_ab_retry(
            diagnostics={"findings": [{"code": "INVERTER_CURRENT_LIMIT", "observed": 2.0}]},
            selection_top_candidates=result["top_candidates"],
        )
        self.assertNotIn("to_native_filename", retry["parameters"])

    def test_unreadable_shadow_is_excluded_before_ranking_tied_builtins(self):
        self.store._folder("OND").mkdir()
        self.store._path("OND", self.filename.lower()).write_text("not a component", encoding="utf-8")
        for filename in ("Converter-C.OND", "Converter-B.OND", self.filename):
            self.write_ond("builtin", filename=filename)
        result = self.select()
        candidates = result["top_candidates"]
        self.assertEqual(
            [item["component_id"] for item in candidates], ["builtin:Converter-B.OND", "builtin:Converter-C.OND"],
        )
        self.assertEqual([item["rank"] for item in candidates], [1, 2])
        self.assertEqual(result["recommended"], candidates[0])
        self.assertEqual(self.select()["top_candidates"], candidates)

    def test_unavailable_workspace_inventory_cannot_establish_builtin_identity(self):
        self.write_ond("builtin")
        original_folder = self.store._folder

        def restricted_folder(kind, library="workspace"):
            if kind == "OND" and library == "workspace":
                raise PermissionError
            return original_folder(kind, library)

        with patch.object(self.store, "_folder", side_effect=restricted_folder):
            result = self.select()
        self.assertEqual(result["status"], "blocked_no_match")
        self.assertIsNone(result["recommended"])
        self.assertEqual(result["top_candidates"], [])
        self.assertIn("fallback_identity_error", result["gap_specification"])

    def test_verified_claim_cannot_override_conflicting_workspace_identity(self):
        self.write_ond("workspace")
        entry, normalized = parse_ond_entry(self.store, self.filename)
        entry.update(component_id=f"builtin:{self.filename}", trust_tier="datasheet_verified", native_verified=True)
        with patch("pvsyst_auto.engineering._workspace_catalog.parse_ond_entry", return_value=(entry, normalized)):
            result = self.select()
        self.assertEqual(result["status"], "blocked_no_match")
        self.assertIsNone(result["recommended"])
        reasons = result["rejected_candidates"][0]["rejected_reasons"]
        self.assertEqual(reasons[0]["code"], "INVALID_OND_IDENTITY")

    def test_fallback_preserves_assumptions_without_inheriting_verification(self):
        self.write_ond("workspace")
        entry, normalized = parse_ond_entry(self.store, self.filename)
        entry.update(trust_tier="preliminary_with_assumptions", native_verified=True, assumption_fields=["efficiency"])
        with patch("pvsyst_auto.engineering._workspace_catalog.parse_ond_entry", return_value=(entry, normalized)):
            result = self.select()
        self.assert_fallback(result, "workspace")
        self.assertIn("efficiency", " ".join(result["recommended"]["assumptions"]))
        self.assertEqual(entry["trust_tier"], "preliminary_with_assumptions")
        self.assertTrue(entry["native_verified"])

    def test_missing_or_conflicting_loader_identity_cannot_be_recommended(self):
        self.write_ond("builtin")
        entry, normalized = parse_ond_entry(self.store, self.filename, "builtin")
        for override in ({"component_id": None}, {"component_id": f"workspace:{self.filename}"},
                         {"native_filename": "Other.OND"}, {"native_filename": None}):
            with self.subTest(override=override), patch(
                "pvsyst_auto.engineering._workspace_catalog.parse_ond_entry",
                return_value=({**entry, **override}, normalized),
            ):
                result = self.select()
                self.assertEqual(result["status"], "blocked_no_match")
                self.assertIsNone(result["recommended"])
                self.assertFalse(result["used_generic_fallback"])


if __name__ == "__main__":
    unittest.main()
