"""Regression tests for BLIND-025 (bare OND count binding & Max DC Current) and mixed dome orientations."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pvsyst_auto.components._ond_text import bindable, extract_ond
from pvsyst_auto.components.builder import build_sourced_component
from pvsyst_auto.components.datasheet_extract import extract_datasheet_draft
from pvsyst_auto.components.source_binding import _bare_count_end
from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.modeling.electrical import build_physical_inverters

BARE_PVP260 = """PV Powered PVP260kW Central Inverter
Nominal AC Power (Pnom AC): 260 kW
Max AC Output Power: 260 kW
Grid Voltage: 480 V 3-phase
MPPT Voltage Range: 295-500 V
Maximum DC Voltage (VabsMax): 600 V
Number of MPPT: 1
DC Inputs: 12
Max DC Current (IDCMax): 900 A
Max Efficiency: 97.0%
CEC / Euro Efficiency: 96.5%
"""

HUAWEI_TABLE = """Huawei
Model | SUN2000-30KTL-M3 | SUN2000-50KTL-M3
Rated AC Active Power | 30 kW | 50 kW
Max. AC Active Power | 33 kW | 55 kW
MPPT Operating Voltage Range | 200 V ~ 1000 V
Max. Input Voltage | 1100 V
Rated Output Voltage | 230 V / 400 V, 3W + N + PE
Max. Efficiency | 98.5% | 98.8%
European Weighted Efficiency | 98.1% | 98.4%
Number of MPPTs | 4
DC Inputs | 8
Max. Input Current per MPPT | 26 A
"""


class Blind025BareCountAndDomeTests(unittest.TestCase):
    def test_bare_mppt_inputs_and_max_dc_current_bind_without_silent_fallback(self):
        draft = extract_datasheet_draft(
            component_type="OND",
            datasheet_text=BARE_PVP260,
            manufacturer="PV Powered",
            model="PVP260kW",
        )
        self.assertEqual(draft["status"], "ready", draft)
        decl_map = {d["field"]: d for d in draft["declarations"]}
        self.assertEqual(decl_map["NbMPPT"]["value"], 1.0)
        self.assertEqual(decl_map["NbMPPT"]["source_unit_text"], "")
        self.assertEqual(decl_map["NbInputs"]["value"], 12.0)
        self.assertEqual(decl_map["NbInputs"]["source_unit_text"], "")
        self.assertEqual(decl_map["IDCMax"]["value"], 900.0)
        self.assertEqual(decl_map["phases"]["value"], 3.0)

        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "ComposPV" / "Inverters").mkdir(parents=True)
            (ws / "Results").mkdir()
            built = build_sourced_component(
                ComponentStore(ws),
                component_type="OND",
                new_name="pvp260_bare.OND",
                manufacturer="PV Powered",
                model="PVP260kW",
                sources=draft["sources"],
                declarations=draft["declarations"],
                dry_run=False,
                acknowledge_inherited_model=True,
                strict_lexer=False,
            )
            self.assertTrue(built["component_created"], built)
            self.assertNotIn("NbMPPT", built.get("defaulted_fields") or {})
            self.assertNotIn("NbInputs", built.get("defaulted_fields") or {})
            self.assertNotIn("IDCMax", built.get("defaulted_fields") or {})
            self.assertEqual(built["source_evidence"]["field_status"]["NbMPPT"], "cited_exact_model")
            self.assertEqual(built["source_evidence"]["field_status"]["NbInputs"], "cited_exact_model")
            self.assertEqual(built["source_evidence"]["field_status"]["IDCMax"], "cited_exact_model")
            ond_text = (ws / "ComposPV" / "Inverters" / "pvp260_bare.OND").read_text(encoding="utf-8")
            self.assertIn("NbMPPT=1", ond_text)
            self.assertIn("NbInputs=12", ond_text)
            self.assertIn("IDCMax=900", ond_text)

    def test_pipe_table_bare_counts_bind_under_strict_lexer(self):
        draft = extract_datasheet_draft(
            component_type="OND",
            datasheet_text=HUAWEI_TABLE,
            manufacturer="Huawei",
            model="SUN2000-50KTL-M3",
        )
        decl_map = {d["field"]: d for d in draft["declarations"]}
        self.assertEqual(decl_map["NbMPPT"]["value"], 4.0)
        self.assertEqual(decl_map["NbInputs"]["value"], 8.0)
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "ComposPV" / "Inverters").mkdir(parents=True)
            (ws / "Results").mkdir()
            preview = build_sourced_component(
                ComponentStore(ws),
                component_type="OND",
                new_name="sun50_bare.OND",
                manufacturer="Huawei",
                model="SUN2000-50KTL-M3",
                sources=draft["sources"],
                declarations=draft["declarations"],
                dry_run=True,
                strict_lexer=True,
            )
            self.assertEqual(preview["issues"], [])
            self.assertNotIn("NbMPPT", preview.get("defaulted_fields") or {})
            self.assertNotIn("NbInputs", preview.get("defaulted_fields") or {})

    def test_dimensional_and_per_mppt_guards_remain_strict(self):
        fields, meta = extract_ond("Max DC Current per MPPT: 30 A")
        self.assertNotIn("IDCMax", fields)
        self.assertEqual(meta["max_input_current_per_mppt_a"], 30.0)
        for row in ("Max DC Input Current (A): 270", "Max AC Output Power (kW): 75"):
            self.assertFalse(bindable(next(iter(extract_ond(row)[0].values()))))
        self.assertFalse(_bare_count_end(" kW | 5 kW"))
        self.assertFalse(_bare_count_end(" Vdc: 1000"))
        self.assertTrue(_bare_count_end(" Max. Input Current per MPPT | 26 A"))

    def test_mixed_dome_physical_inverter_lists_both_orientations(self):
        invs = build_physical_inverters(
            [{"n_mod_serie": 12, "n_string_ch": 86, "n_inverter": 1, "n_inv_mppt": 1, "orientation_id": 1, "orientation_ids": (1, 2)}],
            ond_name="PVP260.OND",
            pnom_ac_kw=260.0,
            mppt_per_inv=1,
            pnom_w=235.0,
        )
        self.assertEqual(invs[0].orientations, (1, 2))
        self.assertEqual(invs[0].to_dict()["orientations"], [1, 2])


if __name__ == "__main__":
    unittest.main()
