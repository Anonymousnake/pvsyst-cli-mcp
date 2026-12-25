"""Thermal field persistence, hourly diagnostics and engineering boundaries."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pvsyst_auto.workflows._design_losses import build_loss_baseline_disclosure, normalize_design_losses
from pvsyst_auto.workflows._handover_constraints import physical_decision
from pvsyst_auto.workflows._loss_model import verify_loss_settings
from pvsyst_auto.workflows._pv_thermal import front_only_screen, hourly_profile, steady_state_screen
from pvsyst_auto.workflows._wind_native import write_native_thermal
from pvsyst_auto.workflows._wind_thermal import verify_wind_thermal
from tests.unit.workflows.test_v099_wind import VARIANT


def observation(incident=800, effective=750, rise=16, speed=2, dc=3):
    return {"GlobInc": incident, "GlobEff": effective, "T_Amb": 20, "TArray": 20 + rise,
            "WindVel": speed, "EArray": dc}


class ThermalFieldsTests(unittest.TestCase):
    def test_single_factor_cannot_be_silently_rounded(self):
        for value in (14.9, 25.125, 100.1, False):
            with self.subTest(value=value):
                self.assertTrue(normalize_design_losses({"UFactor": value})[1])
        self.assertFalse(normalize_design_losses({"UFactor": 25.125, "wind_factor": 0})[1])
        with self.assertRaisesRegex(ValueError, "UFactor"):
            build_loss_baseline_disclosure(vc0_text=VARIANT, explicit_losses={"UFactor": 25})

    def test_direct_readback_distinguishes_inherited_zero_from_missing(self):
        missing = build_loss_baseline_disclosure(vc0_text=VARIANT)["thermal"]
        self.assertNotIn("wind_factor", missing)
        self.assertEqual(missing["wind_source"], "not_explicit")
        text = write_native_thermal(VARIANT, u_factor=22.125, wind_factor=0)
        saved = build_loss_baseline_disclosure(vc0_text=text, origin="inherited")["thermal"]
        self.assertEqual(saved["native_fields"], {"UFactor": 22.125, "UVFactor": 0})
        self.assertEqual(saved["wind_source"], "inherited")
        self.assertFalse(saved["effect_verified"])
        self.assertEqual(saved["owner_temperature_law"], "unverified")
        with self.assertRaisesRegex(ValueError, "UVFactor"):
            verify_loss_settings(text, {"u_factor": 22.125, "wind_factor": 1})

    def test_no_source_manifest_still_reports_observations_not_proof(self):
        with TemporaryDirectory() as folder:
            variant = Path(folder) / "Plant.VC0"
            native = Path(folder) / "run.csv"
            native.write_text("placeholder", encoding="utf-8")
            variant.write_text(write_native_thermal(VARIANT, u_factor=26, wind_factor=0), encoding="utf-8")
            with patch("pvsyst_auto.workflows._wind_thermal._hourly", return_value=[observation()]):
                result = verify_wind_thermal(native, weather_path=None, year=2024, variant_path=variant,
                                             u_factor=26, wind_factor=0)
            self.assertEqual(result["native_fields"]["UVFactor"], 0)
            self.assertEqual(result["hourly_profile"]["bright_hours_with_effective_light"], 1)
            self.assertEqual(result["status"], "unverified")
            self.assertNotIn("native_inputs_bound", result)
            mismatch = verify_wind_thermal(native, weather_path=None, year=2024, variant_path=variant,
                                           u_factor=26, wind_factor=1)
            self.assertIn("requested pair", mismatch["issues"][0])

    def test_handover_matches_uppercase_nested_and_original_revised_readback(self):
        digest = "a" * 64
        schedule = {"source_sha256": digest, "year": 2024, "channels": {"TArray": {"unit": "degC"}}}
        check = {"status": "verified", "csv_sha256": digest, "owner_temperature_law": "unverified",
                 "native_fields": {"UFactor": 24, "UVFactor": 1.2},
                 "original_readback": {"thermal": {"Uc": 24, "Uv": 0}},
                 "revised_readback": {"thermal": {"Uc": 24, "Uv": 1.2}}, "issues": []}
        result = {"year": 2024, "native_consumption_verified": True, "wind_thermal_check": check}
        spec = {"losses": {"UFactor": 24, "wind_factor": 1.2},
                "original": {"losses": {"UFactor": 24, "wind_factor": 0}},
                "revised": {"loss_model": {"Uc": 24, "Uv": 1.2}}}
        decision = physical_decision(result, spec, schedule)
        self.assertEqual(decision["physical_checks"]["wind_thermal_check"]["status"], "unverified")
        self.assertEqual(decision["physical_checks"]["wind_thermal_check"]["thermal_scope"], "native_response_only")
        self.assertEqual(decision["physical_checks"]["wind_thermal_check"]["reported_status"], "verified")
        unsupported_check = {key: value for key, value in check.items() if key != "owner_temperature_law"}
        bad = {**result, "wind_thermal_check": {**unsupported_check,
                                                  "revised_readback": {"thermal": {"Uc": 25, "Uv": 1.2}}}}
        blocked = physical_decision(bad, spec, schedule)
        self.assertEqual(blocked["physical_checks"]["wind_thermal_check"]["status"], "unverified")
        self.assertEqual(blocked["physical_checks"]["wind_thermal_check"]["reported_status"], "verified")
        self.assertNotIn("thermal_scope", blocked["physical_checks"]["wind_thermal_check"])

    def test_handover_rejects_missing_or_flat_mismatched_thermal_readback(self):
        digest = "b" * 64
        schedule = {"source_sha256": digest, "year": 2024, "channels": {"TArray": {"unit": "degC"}}}
        base = {"year": 2024, "native_consumption_verified": True,
                "wind_thermal_check": {"status": "verified", "csv_sha256": digest, "issues": []}}
        valid = {**base["wind_thermal_check"], "u_factor": 24, "wind_factor": 1.2}
        self.assertEqual(physical_decision({**base, "wind_thermal_check": valid},
                                           {"losses": {"UFactor": 24, "wind_factor": 1.2}}, schedule)
                         ["physical_checks"]["wind_thermal_check"]["status"], "verified")
        for check in ({**base["wind_thermal_check"], "thermal": {"Uc": 24, "Uv": 1.1}},
                      {**base["wind_thermal_check"], "native_fields": {"UFactor": 24, "UVFactor": 1.2},
                       "original_readback": {"Uc": 24, "Uv": 0}}):
            with self.subTest(check=check):
                result = {**base, "wind_thermal_check": check}
                decision = physical_decision(result, {"losses": {"UFactor": 24, "wind_factor": 1.2}}, schedule)
                self.assertEqual(decision["physical_checks"]["wind_thermal_check"]["status"], "unverified")


class HourlyThermalTests(unittest.TestCase):
    def test_net_heat_law_uses_selected_plane_once_and_not_a_native_fit(self):
        rows = [observation(incident=900, effective=810, rise=24, speed=3)]
        incident = steady_state_screen(rows, (24, 2), irradiance="GlobInc", net_heat_fraction=0.8)
        effective = steady_state_screen(rows, (24, 2), irradiance="GlobEff", net_heat_fraction=0.8)
        self.assertEqual(incident["mean_residual_k"], 0)
        self.assertAlmostEqual(effective["mean_residual_k"], 2.4)
        self.assertEqual(incident["owner_temperature_law"], "unverified")
        fixed = steady_state_screen(rows, (37.5, 0), irradiance="GlobInc", net_heat_fraction=1)
        self.assertEqual(fixed["mean_absolute_residual_k"], 0)

    def test_conditional_bound_is_signed_and_retains_dark_and_transition_evidence(self):
        rows = [observation(0, 0, 0.7, dc=0), observation(rise=17), observation(700, 650, 16)]
        original = [row.copy() for row in rows]
        profile = hourly_profile(rows, (28, 1))
        self.assertAlmostEqual(profile["max_zero_globeff_rise_k"], 0.7)
        screen = steady_state_screen(rows, (28, 1), irradiance="GlobEff", absorptance=0.9, area_m2=20)
        self.assertEqual(screen["hours"], 2)
        self.assertEqual(screen["positive_residual_hours"], 1)
        self.assertAlmostEqual(screen["rising_mean_residual_k"], -1)
        self.assertAlmostEqual(screen["falling_mean_residual_k"], 1)
        self.assertEqual(rows, original)

    def test_front_only_pan_area_and_absorption_are_read_not_assumed(self):
        variant = VARIANT.replace("    UVFactor=9.5", "    NModSerie=5\n      NStringCh=2").replace(
            "  PVObject_System", "  PVObject_=pvOrient\n  End of PVObject pvOrient\n  PVObject_System")
        pan = "PVObject_=pvModule\n  LargApp=1\n  LongApp=2\n  Absorb=0.85\nEnd of PVObject pvModule\n"
        screen = front_only_screen([observation()], (28, 1), variant, pan)
        self.assertEqual(screen["area_m2"], 20)
        self.assertEqual(screen["absorptance"], 0.85)
        self.assertAlmostEqual(screen["mean_residual_k"], -1)
        for changed in (pan.replace("Absorb", "BifacialityFactor"), pan.replace("Absorb", "Other"),
                        pan.replace("Absorb", "Absorb=0.5\n  Absorb"), pan.replace("0.85", "85")):
            with self.assertRaises(ValueError):
                front_only_screen([observation()], (28, 1), variant, changed)

    def test_unsupported_assumptions_do_not_produce_equivalence(self):
        for settings in ({"net_heat_fraction": 0.8, "absorptance": 0.9}, {"net_heat_fraction": True},
                         {"net_heat_fraction": float("nan")}, {"absorptance": 0.9}, {"area_m2": 20}):
            with self.assertRaises(ValueError):
                steady_state_screen([observation()], (28, 1), irradiance="GlobInc", **settings)
        for row in (observation(speed=-1), observation(incident=0, effective=0), observation(dc=19),
                    observation(incident=float("nan")), observation(dc=True), observation(effective=-1)):
            with self.assertRaises(ValueError):
                steady_state_screen([row], (28, 1), irradiance="GlobEff", absorptance=0.9, area_m2=20)
        with self.assertRaises(ValueError):
            steady_state_screen([observation()], (28, 1), irradiance="GlobHor", net_heat_fraction=1)
