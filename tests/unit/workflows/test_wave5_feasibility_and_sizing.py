"""Wave 5 (v0.91.0) unit tests for BLIND-024d inline synthesis validation and BLIND-024e alpha_isc attribution."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.engineering.sizing import inspect_pan_ond_envelope, suggest_sizing
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.workflows.optimize import run_feasibility_study
from tests._fixtures import FakeCliBase, init_full_workspace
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
        self.store = VariantStore(self.ws, ComponentStore(self.ws))
        self.cli = FakeCliBase(self.ws)
        csv = self.ws / "Results" / "base.csv"
        csv.write_text("PVSYST 8.1.7\ndate;GlobInc;E_Grid\n;W/m2;kW\n01/01/24 12:00;500;10\n", encoding="utf-8")

    def _check_invalid_component(self, kind, params, *details):
        item = dict(component_type=kind, new_name=f"Test.{kind}", manufacturer="Lab", model="Test", params=params)
        spec = dict(study_name="Inline", existing_csv="base.csv", installed_dc_kw=100,
                    synthesize_components=[item])
        with self.assertRaises(ValueError) as raised:
            run_feasibility_study(self.cli, self.store, spec=spec, dry_run=True)
        for detail in (*details, "pvsyst_build_sourced_component"):
            self.assertIn(detail, str(raised.exception))

    def test_feasibility_study_dry_run_surfaces_descriptive_error_for_bad_inline_params(self) -> None:
        required = dict(pnom_w=440, voc_v=49.6, isc_a=11.05, imp_a=10.45, vmp_v=42.1,
                        width_m=1.032, height_m=1.996)
        for kind, params, details in (
            ("PAN", dict(required, PNom=440, Voc=49.6, datasheet_text="raw"),
             ("PNom", "Voc", "datasheet_text", "pnom_w", "voc_v")),
            ("PAN", {"PNom": 440, "datasheet_text": "raw"}, ("PNom", "datasheet_text", "missing required")),
            ("PAN", {"pnom_w": 500, "voc_v": 49.5}, ("height_m", "imp_a", "isc_a", "vmp_v", "width_m")),
            ("OND", {"pnom_ac_kw": 50}, ("vabs_max_v", "vmpp_max_v", "vmpp_min_v")),
        ):
            with self.subTest(kind=kind, params=params):
                self._check_invalid_component(kind, params, f"Valid {kind} params:", *details)

    def test_non_dict_params_and_type_error_wrapping(self) -> None:
        for params in (None, ["pnom_w"], "datasheet_text", 42):
            with self.subTest(params=params):
                self._check_invalid_component("PAN", params, "must be a dict")

        params = dict(pnom_ac_kw=50, vmpp_min_v=200, vmpp_max_v=1000, vabs_max_v=1500)
        with patch("pvsyst_auto.workflows.optimize.synthesize_ond_from_datasheet", autospec=True,
                   side_effect=TypeError("bad numeric argument type")):
            self._check_invalid_component("OND", params, "bad numeric argument type", "Valid OND params:")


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
        for name, coefficient, temperature, alpha, source in (
            ("Blind90_SRM104_Lubi325", "MuISC=4.53", 65, 0.0005, "0.050 %/degC"),
            ("Cold", "MuISC=4.53", 20, 0.0005, "0.050 %/degC"),
            ("HighAlpha", "muISC=9.06", 75, 0.001, "0.100 %/degC"),
            ("NoMuIsc", None, 65, 0.0005, None),
            ("ZeroMuIsc", "MuISC=0", 65, 0.0005, None),
            ("WildMuIsc", "MuISC=999", 65, 0.0005, None),
        ):
            with self.subTest(name=name):
                pan = f"{name}.PAN"
                self._write_pan(pan, _make_lubi325_pan(mu_isc_line=f"  {coefficient}" if coefficient else None))
                inputs = dict(pan_name=pan, ond_name="Inv50.OND", min_ambient_c=-10, min_operating_c=0,
                              max_operating_c=temperature)
                result = suggest_sizing(self.store, target_dc_kw=52, **inputs)
                self.assertEqual(result["status"], "ready", result["issues"])
                sources = result["temperature_coefficient_sources"]
                self.assertIn("PAN", sources["beta_voc"])
                if source is None:
                    self.assertEqual(sources["alpha_isc"], "standard_c_si_default")
                else:
                    self.assertIn("PAN", sources["alpha_isc"])
                    self.assertIn(source, sources["alpha_isc"])
                    if coefficient == "MuISC=4.53":
                        self.assertIn(coefficient, sources["alpha_isc"])
                factor = 1 + alpha * max(0, temperature - 25)
                capacity = result["capacity"]
                self.assertEqual(capacity["module_max_short_circuit_current_a"], round(9.06 * factor, 3))
                self.assertEqual(capacity["module_max_operating_current_a"], round(8.55 * factor, 3))

        envelope = inspect_pan_ond_envelope(self.store, pan_name="Blind90_SRM104_Lubi325.PAN",
                                            ond_name="Inv50.OND", min_ambient_c=10,
                                            min_operating_c=15, max_operating_c=65)
        self.assertEqual(envelope["status"], "ready", envelope["issues"])
        self.assertIn("MuISC=4.53", envelope["temperature_coefficient_sources"]["alpha_isc"])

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


if __name__ == "__main__":
    unittest.main()
