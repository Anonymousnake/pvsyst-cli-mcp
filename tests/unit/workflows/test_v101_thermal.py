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
