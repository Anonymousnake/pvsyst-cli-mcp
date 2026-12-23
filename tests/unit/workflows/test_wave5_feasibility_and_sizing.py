"""Wave 5 (v0.91.0) unit tests for BLIND-024d inline synthesis validation and BLIND-024e alpha_isc attribution."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.engineering.sizing import inspect_pan_ond_envelope, suggest_sizing
from pvsyst_auto.native.cli import PVsystCLI
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.workflows.optimize import _synthesize_inline_component, run_feasibility_study
from tests._fixtures import init_full_workspace
from tests.unit.core.test_bifacial_utility import UTILITY_OND, UTILITY_PAN


def _make_lubi325_pan(*, mu_isc_line: str | None = "  MuISC=4.53\n") -> str:
    body = [
        "PVObject_=pvModule",
        "  Version=8.1.7",
        "  Flags=$00",
        "  PVObject_Commercial=pvCommercial",
        "    Manufacturer=Lubi",
        "    Model=Lubi-325P",
        "  End of PVObject pvCommercial",
        "  Technol=mtSiPoly",
        "  NCelS=72",
        "  NCelP=1",
        "  NDiode=3",
        "  PNom=325.0",
        "  LargApp=0.992",
        "  LongApp=1.956",
        "  GRef=1000",
        "  TRef=25",
        "  Absorb=0.90",
        "  ISC=9.06",
        "  Voc=45.60",
        "  Imp=8.55",
        "  Vmp=38.00",
    ]
    if mu_isc_line is not None:
        body.append(mu_isc_line.rstrip("\r\n"))
    body.extend([
        "  muVocSpec=-136.80",
        "  VMaxIEC=1000",
        "  VMaxUL=1000",
        "End of PVObject pvModule",
    ])
    return "\r\n".join(body) + "\r\n"


class InlineComponentSynthesisValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ws = init_full_workspace(Path(self._tmp.name))
        self.comp = ComponentStore(self.ws)
        self.store = VariantStore(self.ws, self.comp)
        self.fake_cli = Path(self._tmp.name) / "PVsystCLI.exe"
        self.fake_cli.write_bytes(b"stub")
        self.cli = PVsystCLI(self.fake_cli, self.ws)

    def test_unknown_params_keys_raise_descriptive_value_error(self) -> None:
        item = {
            "component_type": "PAN",
            "new_name": "UQ_Mod.PAN",
            "manufacturer": "FirstSolar",
            "model": "TestMod",
            "params": {
                "PNom": 440.0,
                "Voc": 49.6,
                "datasheet_text": "PNom 440 W Voc 49.6 V",
                "pnom_w": 440.0,
                "isc_a": 11.05,
                "voc_v": 49.6,
                "imp_a": 10.45,
                "vmp_v": 42.1,
                "width_m": 1.032,
                "height_m": 1.996,
            },
        }
        with self.assertRaises(ValueError) as ctx:
            _synthesize_inline_component(self.comp, item, dry_run=True)
        msg = str(ctx.exception)
        self.assertIn("PNom", msg)
        self.assertIn("Voc", msg)
        self.assertIn("datasheet_text", msg)
        self.assertIn("pnom_w", msg)
        self.assertIn("voc_v", msg)
        self.assertIn("pvsyst_build_sourced_component", msg)

    def test_missing_required_params_raise_descriptive_value_error(self) -> None:
        pan_item = {
            "component_type": "PAN",
            "new_name": "MissingReq.PAN",
            "manufacturer": "Lab",
            "model": "M500",
            "params": {"pnom_w": 500.0, "voc_v": 49.5},
        }
        with self.assertRaises(ValueError) as pan_ctx:
            _synthesize_inline_component(self.comp, pan_item, dry_run=True)
        pan_msg = str(pan_ctx.exception)
        for missing_key in ("height_m", "imp_a", "isc_a", "vmp_v", "width_m"):
            self.assertIn(missing_key, pan_msg)
        self.assertIn("Valid PAN params:", pan_msg)
        self.assertIn("pvsyst_build_sourced_component", pan_msg)

        ond_item = {
            "component_type": "OND",
            "new_name": "MissingReq.OND",
            "manufacturer": "Lab",
            "model": "Inv50",
            "params": {"pnom_ac_kw": 50.0},
        }
        with self.assertRaises(ValueError) as ond_ctx:
            _synthesize_inline_component(self.comp, ond_item, dry_run=True)
        ond_msg = str(ond_ctx.exception)
        for missing_key in ("vabs_max_v", "vmpp_max_v", "vmpp_min_v"):
            self.assertIn(missing_key, ond_msg)
        self.assertIn("Valid OND params:", ond_msg)

    def test_non_dict_params_and_type_error_wrapping(self) -> None:
        for bad_params in (None, ["pnom_w"], "datasheet_text", 42):
            with self.subTest(bad_params=bad_params):
                item = {
                    "component_type": "PAN",
                    "new_name": "BadParams.PAN",
                    "manufacturer": "Lab",
                    "model": "M500",
                    "params": bad_params,
                }
                with self.assertRaisesRegex(ValueError, "must be a dict"):
                    _synthesize_inline_component(self.comp, item, dry_run=True)

        valid_ond = {
            "component_type": "OND",
            "new_name": "TypeErr.OND",
            "manufacturer": "Lab",
            "model": "Inv50",
            "params": {"pnom_ac_kw": 50.0, "vmpp_min_v": 200.0, "vmpp_max_v": 1000.0, "vabs_max_v": 1500.0},
        }
        def _bad_ond(*, manufacturer: str, model: str, pnom_ac_kw: float, vmpp_min_v: float, vmpp_max_v: float, vabs_max_v: float):
            raise TypeError("bad numeric argument type")

        with patch("pvsyst_auto.workflows.optimize.synthesize_ond_from_datasheet", _bad_ond):
            with self.assertRaises(ValueError) as ctx:
                _synthesize_inline_component(self.comp, valid_ond, dry_run=True)
        msg = str(ctx.exception)
        self.assertIn("bad numeric argument type", msg)
        self.assertIn("Valid OND params:", msg)
        self.assertIn("pvsyst_build_sourced_component", msg)

    def test_feasibility_study_dry_run_surfaces_descriptive_error_for_bad_inline_params(self) -> None:
        csv_path = self.ws / "Results" / "base.csv"
        csv_path.write_text("PVSYST 8.1.7\ndate;GlobInc;E_Grid\n;W/m2;kW\n01/01/24 12:00;500;10\n", encoding="utf-8")
        spec = {
            "study_name": "UQ_Gatton_DryRun",
            "existing_csv": "base.csv",
            "installed_dc_kw": 100.0,
            "synthesize_components": [{
                "component_type": "PAN",
                "new_name": "UQ_Bad.PAN",
                "manufacturer": "Maker",
                "model": "Mod440",
                "params": {"PNom": 440.0, "datasheet_text": "raw datasheet"},
            }],
        }
        with self.assertRaises(ValueError) as ctx:
            run_feasibility_study(self.cli, self.store, spec=spec, dry_run=True)
        msg = str(ctx.exception)
        self.assertTrue(msg.strip())
        self.assertIn("PNom", msg)
        self.assertIn("datasheet_text", msg)
        self.assertIn("pvsyst_build_sourced_component", msg)


class SizingAlphaIscAttributionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ws = init_full_workspace(Path(self._tmp.name))
        (self.ws / "ComposPV" / "Inverters" / "Inv50.OND").write_text(UTILITY_OND, encoding="utf-8")
        self.comp = ComponentStore(self.ws)
        self.store = VariantStore(self.ws, self.comp)

    def _write_pan(self, name: str, text: str) -> None:
        (self.ws / "ComposPV" / "PVmodules" / name).write_text(text, encoding="utf-8")

    def test_explicit_mu_isc_ma_per_c_is_attributed_to_pan_and_drives_isc_adjustment(self) -> None:
        # Exact SRM Chennai Blind90_SRM104_Lubi325.PAN parameters: ISC=9.06 A, MuISC=4.53 mA/degC (+0.050 %/degC)
        self._write_pan("Blind90_SRM104_Lubi325.PAN", _make_lubi325_pan(mu_isc_line="  MuISC=4.53\n"))

        hot = suggest_sizing(
            self.store,
            pan_name="Blind90_SRM104_Lubi325.PAN",
            ond_name="Inv50.OND",
            target_dc_kw=52.0,
            min_ambient_c=10.0,
            min_operating_c=15.0,
            max_operating_c=65.0,
        )
        self.assertEqual(hot["status"], "ready", hot["issues"])
        sources = hot["temperature_coefficient_sources"]
        self.assertIn("PAN", sources["beta_voc"])
        self.assertNotEqual(sources["alpha_isc"], "standard_c_si_default")
        self.assertIn("PAN", sources["alpha_isc"])
        self.assertIn("MuISC=4.53", sources["alpha_isc"])
        self.assertIn("0.050 %/degC", sources["alpha_isc"])
        expected_hot_isc = round(9.06 * (1.0 + (4.53 / (1000.0 * 9.06)) * (65.0 - 25.0)), 3)
        expected_hot_imp = round(8.55 * (1.0 + (4.53 / (1000.0 * 9.06)) * (65.0 - 25.0)), 3)
        self.assertEqual(hot["capacity"]["module_max_short_circuit_current_a"], expected_hot_isc)
        self.assertEqual(hot["capacity"]["module_max_operating_current_a"], expected_hot_imp)

        # Cold max operating temperature <= 25 C clamps current envelope at STC ISC/Imp
        cold = suggest_sizing(
            self.store,
            pan_name="Blind90_SRM104_Lubi325.PAN",
            ond_name="Inv50.OND",
            target_dc_kw=52.0,
            min_ambient_c=-10.0,
            min_operating_c=0.0,
            max_operating_c=20.0,
        )
        self.assertEqual(cold["status"], "ready", cold["issues"])
        self.assertNotEqual(cold["temperature_coefficient_sources"]["alpha_isc"], "standard_c_si_default")
        self.assertEqual(cold["capacity"]["module_max_short_circuit_current_a"], 9.06)
        self.assertEqual(cold["capacity"]["module_max_operating_current_a"], 8.55)

        # inspect_pan_ond_envelope uses the same PAN alpha_isc attribution
        env = inspect_pan_ond_envelope(
            self.store,
            pan_name="Blind90_SRM104_Lubi325.PAN",
            ond_name="Inv50.OND",
            min_ambient_c=10.0,
            min_operating_c=15.0,
            max_operating_c=65.0,
        )
        self.assertEqual(env["status"], "ready", env["issues"])
        self.assertIn("MuISC=4.53", env["temperature_coefficient_sources"]["alpha_isc"])

    def test_non_default_mu_isc_and_lowercase_alias_change_hot_isc(self) -> None:
        # MuISC=9.06 mA/degC at ISC=9.06 A => alpha_isc = 0.100 %/degC (2x the 0.05 %/degC default)
        self._write_pan("HighAlpha.PAN", _make_lubi325_pan(mu_isc_line="  muISC=9.06\n"))
        res = suggest_sizing(
            self.store,
            pan_name="HighAlpha.PAN",
            ond_name="Inv50.OND",
            target_dc_kw=52.0,
            max_operating_c=75.0,
        )
        self.assertEqual(res["status"], "ready", res["issues"])
        self.assertIn("0.100 %/degC", res["temperature_coefficient_sources"]["alpha_isc"])
        self.assertIn("PAN", res["temperature_coefficient_sources"]["alpha_isc"])
        expected_isc = round(9.06 * (1.0 + 0.0010 * (75.0 - 25.0)), 3)
        default_isc = round(9.06 * (1.0 + 0.0005 * (75.0 - 25.0)), 3)
        self.assertNotEqual(expected_isc, default_isc)
        self.assertEqual(res["capacity"]["module_max_short_circuit_current_a"], expected_isc)

    def test_a_per_c_mu_isc_and_caller_override(self) -> None:
        # Legacy A/degC fixture format (UTILITY_PAN: ISC=11.05, MuISC=0.0055 A/degC => 0.0498 %/degC)
        self._write_pan("Utility.PAN", UTILITY_PAN)
        pan_res = suggest_sizing(self.store, pan_name="Utility.PAN", ond_name="Inv50.OND", target_dc_kw=56.32)
        self.assertEqual(pan_res["status"], "ready", pan_res["issues"])
        self.assertIn("PAN", pan_res["temperature_coefficient_sources"]["alpha_isc"])
        self.assertIn("A/degC", pan_res["temperature_coefficient_sources"]["alpha_isc"])

        caller_res = suggest_sizing(
            self.store,
            pan_name="Utility.PAN",
            ond_name="Inv50.OND",
            target_dc_kw=56.32,
            alpha_isc_pct_per_c=0.08,
            max_operating_c=65.0,
        )
        self.assertEqual(caller_res["status"], "ready", caller_res["issues"])
        self.assertEqual(caller_res["temperature_coefficient_sources"]["alpha_isc"], "caller")
        self.assertEqual(
            caller_res["capacity"]["module_max_short_circuit_current_a"],
            round(11.05 * (1.0 + 0.0008 * 40.0), 3),
        )

    def test_omitting_mu_isc_or_out_of_range_falls_back_to_standard_default(self) -> None:
        self._write_pan("NoMuIsc.PAN", _make_lubi325_pan(mu_isc_line=None))
        self._write_pan("ZeroMuIsc.PAN", _make_lubi325_pan(mu_isc_line="  MuISC=0\n"))
        self._write_pan("WildMuIsc.PAN", _make_lubi325_pan(mu_isc_line="  MuISC=999\n"))

        expected_default_isc = round(9.06 * (1.0 + 0.0005 * (65.0 - 25.0)), 3)
        for pan_name in ("NoMuIsc.PAN", "ZeroMuIsc.PAN", "WildMuIsc.PAN"):
            with self.subTest(pan_name=pan_name):
                res = suggest_sizing(
                    self.store,
                    pan_name=pan_name,
                    ond_name="Inv50.OND",
                    target_dc_kw=52.0,
                    max_operating_c=65.0,
                )
                self.assertEqual(res["status"], "ready", res["issues"])
                self.assertEqual(res["temperature_coefficient_sources"]["alpha_isc"], "standard_c_si_default")
                self.assertEqual(res["capacity"]["module_max_short_circuit_current_a"], expected_default_isc)


if __name__ == "__main__":
    unittest.main()
