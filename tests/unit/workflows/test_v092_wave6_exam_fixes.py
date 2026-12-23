"""Unit tests for Wave 6 (v0.92.0) fixes uncovered by the Round 1 8-case acceptance exam (BLIND-029..035)."""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from pvsyst_auto.components.builder import build_sourced_component
from pvsyst_auto.components.datasheet_extract import extract_datasheet_draft
from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.engineering._loss_provenance import build_loss_provenance
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.results import fingerprint
from pvsyst_auto.workflows._fixed_design import normalize_fixed
from pvsyst_auto.workflows._run_evidence import _PreliminaryTierError, evaluate_run_gate
from pvsyst_auto.workflows.house_auto import hydrate_house_auto_layout
from pvsyst_auto.workflows.report import generate_report


KD210_PAN_TEXT = """
Kyocera KD210GH-2PU
Technology: Polycrystalline Silicon (Poly-Si)
Pmax (STC): 210 W
Vmp: 26.6 V
Imp: 7.90 A
Voc: 33.2 V
Isc: 8.58 A
Cells: 54 in series (NCelS=54, full-cell, 3 bypass diodes)
Temp Coeff Isc (alpha): +0.06 %/°C
Temp Coeff Voc (beta): -0.36 %/°C
Temp Coeff Pmax (gamma): -0.45 %/°C
Max System Voltage (IEC): 1000 V
Dimensions: 1500 x 990 x 46 mm
Weight: 18.5 kg
"""

LONGI_580_PAN_TEXT = """
LONGi LR5-72HBD-580M
Technology: Monocrystalline Silicon (Mono-Si) Bifacial
Bifaciality: 0.70
Pmax (STC): 580 W
Vmp: 42.55 V
Imp: 13.64 A
Voc: 51.12 V
Isc: 14.42 A
Cells: 144 half-cut (72 in series, 2 in parallel, 3 bypass diodes)
Temp Coeff Isc (alpha): +0.045 %/°C
Temp Coeff Voc (beta): -0.25 %/°C
Temp Coeff Pmax (gamma): -0.30 %/°C
Max System Voltage (IEC): 1500 V
Dimensions: 2278 x 1134 x 30 mm
Weight: 31.8 kg
"""

STP20000_OND_TEXT = """
SMA Sunny Tripower STP 20000TL-30
Rated AC Power: 20 kW
Nominal AC Voltage: 400 V 3-phase
Max DC Voltage (VAbsMax): 1000 V
MPPT Voltage Range: 320 V - 800 V
Max Input Current (IDCMax): 66 A (33 A per MPPT)
Max Efficiency: 98.4 %
European Efficiency: 98.0 %
Number of MPPT: 2
DC Inputs: 6
Dimensions: 661 x 682 x 264 mm
Weight: 61 kg
"""


class Wave6ExamFixesTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name)
        for sub in ("ComposPV/PVmodules", "ComposPV/Inverters", "Results", "Projects", "Sites", "Meteo", "UserHourly"):
            (self.ws / sub).mkdir(parents=True, exist_ok=True)
        self.comp = ComponentStore(self.ws)
        self.store = VariantStore(self.ws, self.comp)

    def test_blind029_missing_voutconv_emits_explicit_warning_and_critical_fields(self) -> None:
        src = {"ds": {"kind": "manufacturer", "title": "XPower-100K", "locator": "p1",
                      "text": "XPower-100K Rated AC Power: 100 kW Max DC Voltage: 1100 V MPPT: 200 V - 1000 V"}}
        decls = [
            {"field": "PNomConv", "value": 100, "unit": "kW", "source_id": "ds", "excerpt": "100 kW", "source_value_text": "100", "source_unit_text": "kW"},
            {"field": "VAbsMax", "value": 1100, "unit": "V", "source_id": "ds", "excerpt": "1100 V", "source_value_text": "1100", "source_unit_text": "V"},
            {"field": "VMppMin", "value": 200, "unit": "V", "source_id": "ds", "excerpt": "200 V", "source_value_text": "200", "source_unit_text": "V"},
            {"field": "VMPPMax", "value": 1000, "unit": "V", "source_id": "ds", "excerpt": "1000 V", "source_value_text": "1000", "source_unit_text": "V"},
        ]
        res = build_sourced_component(
            self.comp, component_type="OND", new_name="XPower100K.OND",
            manufacturer="XPower", model="XPower-100K", sources=src, declarations=decls, dry_run=True,
        )
        self.assertEqual(res["status"], "needs_review")
        self.assertEqual(res.get("missing_critical_fields"), ["VOutConv", "IDCMax"])
        self.assertTrue(any(w.get("field") == "VOutConv" for w in res.get("warnings", [])))

    def _build_from_text(self, *, component_type: str, new_name: str, manufacturer: str, model: str,
                         datasheet_text: str, dry_run: bool = True, acknowledge: bool = False) -> dict:
        draft = extract_datasheet_draft(
            component_type=component_type, datasheet_text=datasheet_text,
            manufacturer=manufacturer, model=model,
        )
        self.assertEqual(draft["missing_required_fields"], [], draft)
        return build_sourced_component(
            self.comp, component_type=component_type, new_name=new_name,
            manufacturer=manufacturer, model=model,
            sources=draft["sources"], declarations=draft["declarations"],
            dry_run=dry_run, acknowledge_inherited_model=acknowledge, strict_lexer=False,
        )

    def test_blind030_and_031_pan_and_ond_datasheet_text_full_extraction_and_binding(self) -> None:
        # 1) Kyocera 54-cell Poly-Si PAN (abbreviated Temp Coeff + 54 in series + 3 bypass diodes)
        res_kd = self._build_from_text(
            component_type="PAN", new_name="KD210.PAN",
            manufacturer="Kyocera", model="KD210GH-2PU", datasheet_text=KD210_PAN_TEXT, dry_run=True,
        )
        self.assertEqual(res_kd["status"], "needs_review", res_kd.get("issues"))
        fs_kd = res_kd["source_evidence"]["field_status"]
        for fld in ("NCelS", "NDiode", "MuISC", "muVocSpec", "muPmpReq", "VMaxIEC", "Height", "Width", "Depth", "Weight"):
            self.assertEqual(fs_kd.get(fld), "cited_exact_model", f"KD210 {fld}: {fs_kd.get(fld)}")

        # 2) LONGi 580W Bifacial PAN (Bifaciality: 0.70 bare ratio + 72 in series + 2 in parallel + 3 bypass diodes)
        res_lg = self._build_from_text(
            component_type="PAN", new_name="LR580.PAN",
            manufacturer="LONGi", model="LR5-72HBD-580M", datasheet_text=LONGI_580_PAN_TEXT, dry_run=True,
        )
        self.assertEqual(res_lg["status"], "needs_review", res_lg.get("issues"))
        fs_lg = res_lg["source_evidence"]["field_status"]
        for fld in ("NCelS", "NCelP", "NDiode", "BifacialityFactor", "MuISC", "muVocSpec", "muPmpReq"):
            self.assertEqual(fs_lg.get(fld), "cited_exact_model", f"LR580 {fld}: {fs_lg.get(fld)}")
        self.assertTrue(res_lg["synthesized_metadata"]["bifacial"])

        # 3) SMA STP 20000TL-30 OND (IDCMax with parenthetical per-MPPT + Dimensions + Weight)
        res_ond = self._build_from_text(
            component_type="OND", new_name="STP20K.OND",
            manufacturer="SMA", model="Sunny Tripower STP 20000TL-30", datasheet_text=STP20000_OND_TEXT, dry_run=True,
        )
        self.assertEqual(res_ond["status"], "needs_review", res_ond.get("issues"))
        fs_ond = res_ond["source_evidence"]["field_status"]
        for fld in ("VOutConv", "phases", "IDCMax", "NbMPPT", "NbInputs", "Width", "Height", "Depth", "Weight"):
            self.assertEqual(fs_ond.get(fld), "cited_exact_model", f"STP20K {fld}: {fs_ond.get(fld)}")
        self.assertEqual(float(res_ond["requested_fields"]["IDCMax"]), 66.0)
        self.assertEqual(float(res_ond["requested_fields"]["Weight"]), 61.0)
        # Ensure per-MPPT-only row is still rejected as IDCMax
        per_only = extract_datasheet_draft(
            component_type="OND",
            datasheet_text="Inv-50K\nRated AC Power: 50 kW\nMax DC Voltage: 1100 V\nMPPT Voltage Range: 200 V - 1000 V\nNominal AC Voltage: 400 V 3-phase\nMax Efficiency: 98.5 %\nMax DC Current: 30 A per MPPT\n",
        )
        self.assertNotIn("IDCMax", per_only["extracted_fields"])

    def test_blind032_house_subarray_losses_reflected_in_loss_provenance(self) -> None:
        req = {
            "purpose": "as_built",
            "subarrays": [
                {"subarray_id": 1, "lid_loss": 1.5, "pmism_mpp": 1.0, "module_quality_loss": 0.0, "dc_wiring_loss_pct": 1.5}
            ],
        }
        ledger = build_loss_provenance(req, purpose="as_built", flow="rooftop", metrics={"pr_percent": 82.0})
        for key, expected in (("lid", 1.5), ("mismatch", 1.0), ("module_quality", 0.0), ("dc_cabling", 1.5)):
            self.assertEqual(ledger["items"][key]["status"], "declared", key)
            self.assertEqual(ledger["items"][key]["value"], expected, key)
        self.assertNotIn("lid", ledger["zero_unmodeled_losses"])
        self.assertNotIn("mismatch", ledger["defaulted_losses"])

    def test_blind033_report_scenario_summaries_disclose_net_grid_and_night_aux(self) -> None:
        csv_path = self.ws / "Results" / "night_standby.csv"
        t0 = datetime(2024, 1, 1, 0, 0)
        rows = ["date;GlobInc;E_Grid;PR", ";W/m2;kW;ratio"]
        for h in range(8760):
            dt = t0 + timedelta(hours=h)
            day = 8 <= dt.hour < 16
            rows.append(f"{dt.strftime('%d/%m/%y %H:%M')};{600.0 if day else 0.0};{50.0 if day else -0.05};{0.83 if day else 0.0}")
        csv_path.write_text("\n".join(rows) + "\n", encoding="utf-8")
        rep = generate_report(
            workspace=self.ws, store=None, title="Night Aux Summary", output_name="night_sum.html",
            scenarios=[{"label": "S1", "csv_name": "night_standby.csv", "installed_dc_kw": 60.0}],
            language="en", plotlyjs="cdn", overwrite=True,
        )
        s0 = rep["scenario_summaries"][0]
        self.assertAlmostEqual(s0["night_auxiliary_import_kwh"], 5840 * 0.05, delta=0.5)
        self.assertAlmostEqual(s0["annual_e_grid_kwh"] - s0["net_grid_energy_kwh"], s0["night_auxiliary_import_kwh"], delta=0.05)

    def test_blind034_ground_sheds_independent_mppt_clear_error_and_preliminary_revision_gate(self) -> None:
        spec = {
            "scope": "ground_sheds",
            "subarrays": [{"n_mod_serie": 18, "n_string_ch": 10, "n_inverter": 1, "n_inv_mppt": 2, "independent_mppt": True}],
        }
        with self.assertRaisesRegex(ValueError, "only accepted on scope='fixed_unshaded_grid'"):
            normalize_fixed(spec)

        # Cryptographically verified engineering_revision with synthesized components falls through to preliminary yellow gate
        csv_p = self.ws / "Results" / "RevTest_engineering_2023.csv"
        csv_p.write_text("Project;RevTest.PRJ\nSimulation variant;RevTest.VC2\ndate;E_Grid\n;kW\n01/01/23 00:00;1.0\n", encoding="utf-8")
        met_p = self.ws / "Meteo" / "RevTest.MET"
        met_p.write_text("PVObject_=pvMeteo\nSite=RevTest\nEnd of PVObject pvMeteo\n", encoding="utf-8")
        rec = {
            "operation": "engineering_revision", "status": "needs_review",
            "working_project": "RevTest.PRJ", "working_variant": "VC2",
            "artifacts": {"csv": str(csv_p)},
            "result_files": {"csv": fingerprint(csv_p)},
            "input_assets": {
                "meteo": {"folder": "Meteo", "name": "RevTest.MET", "library": "workspace", "sha256": fingerprint(met_p)},
                "PAN:Demo.PAN": {"folder": "ComposPV/PVmodules", "name": "Demo.PAN", "library": "workspace"},
                "OND:Demo.OND": {"folder": "ComposPV/Inverters", "name": "Demo.OND", "library": "workspace"},
            },
            "weather_provenance": {"provider": "open_meteo"},
        }
        (self.ws / "Results" / "RevTest_engineering_2023.json").write_text(json.dumps(rec), encoding="utf-8")
        diag = {"status": "ok", "findings": [], "evaluated_rule_count": 12, "rows": 8760, "step_minutes": 60}
        with patch("pvsyst_auto.workflows._run_evidence._resolve_inputs", side_effect=_PreliminaryTierError("needs_review")):
            gate = evaluate_run_gate(diag, store=self.store, csv_path=csv_p, project="RevTest.PRJ", variant="VC2")
        self.assertIsNotNone(gate["bound_inputs"])
        self.assertEqual(gate["traffic_light"], "yellow")
        self.assertEqual(gate["bound_inputs"]["weather_source"], "reanalysis_era5")
        self.assertEqual({c["role"] for c in gate["bound_inputs"]["components"]}, {"PAN", "OND"})

    def test_blind035_roof_auto_allocator_trims_prime_and_underloaded_strings(self) -> None:
        # Build 580W PAN and 100kW/10MPPT OND matching ACC-R2
        r_pan = self._build_from_text(
            component_type="PAN", new_name="R2_575.PAN",
            manufacturer="LONGi", model="LR5-72HBD-580M", datasheet_text=LONGI_580_PAN_TEXT,
            dry_run=False, acknowledge=True,
        )
        self.assertTrue(r_pan["component_created"])
        r_ond = self._build_from_text(
            component_type="OND", new_name="R2_100K.OND",
            manufacturer="Huawei", model="SUN2000-100KTL-M2",
            datasheet_text=(
                "Huawei SUN2000-100KTL-M2\nRated AC Power: 100 kW\nNominal AC Voltage: 400 V 3-phase\n"
                "Max DC Voltage (VAbsMax): 1100 V\nMPPT Voltage Range: 200 V - 1000 V\n"
                "Max DC Current (IDCMax): 300 A (30 A per MPPT)\nMax Efficiency: 98.8 %\n"
                "European Efficiency: 98.6 %\nNumber of MPPT: 10\nDC Inputs: 20\n"
            ),
            dry_run=False, acknowledge=True,
        )
        self.assertTrue(r_ond["component_created"])
        # 1) Exact 15-string roof (15 rows x 18 portrait modules; raw 3x100kW DC/AC=0.522) auto-trims to 14 strings on 2x100kW
        req_15 = {
            "pan_name": "R2_575.PAN",
            "ond_name": "R2_100K.OND",
            "electrical_basis": {"max_dc_ac_ratio": 1.25},
            "auto_layout": {
                "mode": "roof_flat_tilted",
                "roof": {"length_m": 25.0, "width_m": 38.0, "height_m": 10.0, "azimuth_deg": 0.0},
                "setback_m": 1.5, "tilt_deg": 10.0, "pitch_m": 2.5,
                "modules_per_string": 18,
            },
        }
        hydrated_15, summary_15 = hydrate_house_auto_layout(self.store, self.comp, req_15)
        sub_15 = hydrated_15["subarrays"][0]
        self.assertEqual(sub_15["n_inverter"], 2)
        self.assertEqual(sub_15["n_string_ch"], 14)
        self.assertEqual(summary_15.get("strings_trimmed_for_mppt_alignment"), 1)

        # 2) Free-sized exact 17-string prime roof (would deadlock 1x100kW at DC/AC=1.775) auto-trims to 16 strings on 2x100kW
        req_17 = {
            "pan_name": "R2_575.PAN",
            "ond_name": "R2_100K.OND",
            "electrical_basis": {"max_dc_ac_ratio": 1.25},
            "auto_layout": {
                "mode": "roof_flat_tilted",
                "roof": {"length_m": 25.0, "width_m": 43.0, "height_m": 10.0, "azimuth_deg": 0.0},
                "setback_m": 1.5, "tilt_deg": 10.0, "pitch_m": 2.5,
                "modules_per_string": 18,
            },
        }
        hydrated_17, summary_17 = hydrate_house_auto_layout(self.store, self.comp, req_17)
        sub_17 = hydrated_17["subarrays"][0]
        self.assertEqual(sub_17["n_inverter"], 2)
        self.assertEqual(sub_17["n_string_ch"], 16)
        self.assertEqual(summary_17.get("strings_trimmed_for_mppt_alignment"), 1)


if __name__ == "__main__":
    unittest.main()
