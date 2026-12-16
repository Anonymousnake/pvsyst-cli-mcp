"""Model-specific OND evidence and literal binding regressions."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from pvsyst_auto.components.builder import build_sourced_component
from pvsyst_auto.components.datasheet_extract import extract_datasheet_draft
from pvsyst_auto.components.store import ComponentStore


MODELS = [f"SUN2000-{n}KTL-M3" for n in (30, 36, 40, 50)]
TABLE = """Huawei
Model | {}
Rated AC Active Power | 30 kW | 36 kW | 40 kW | 50 kW
Max. AC Active Power | 33 kW | 39.6 kW | 44 kW | 55 kW
Max. AC Apparent Power | 33 kVA | 40 kVA | 45 kVA | 56 kVA
MPPT Operating Voltage Range | 200 V ~ 1000 V
Max. Input Voltage | 1100 V
Rated Output Voltage | 230 V / 400 V, 3W + N + PE
Max. Efficiency | 98.5% | 98.6% | 98.7% | 98.8%
European Weighted Efficiency | 98.1% | 98.2% | 98.3% | 98.4%
Number of MPPTs | 4
Max. Input Current per MPPT | 26 A
""".format(" | ".join(MODELS))
SINGLE = """Huawei
Model: SUN2000-30KTL-M3
Nominal AC Active Power: 30 kW
Max. DC Input Voltage: 1100 V
MPPT Operating Voltage Range: 200 V to 1000 V
Rated AC Output Voltage: 400 V
Maximum Efficiency: 98.6%
Weighted Efficiency (Euro): 98.1%
Number of MPP Trackers: 4
"""


def draft(text, model=None):
    return extract_datasheet_draft(component_type="OND", datasheet_text=text, model=model)


class OndTextTests(unittest.TestCase):
    def test_model_specific_preview(self):
        for text, hint, power, peak in [(TABLE, MODELS[-1], 50, 98.8),
                                        (TABLE, MODELS[0], 30, 98.5), (SINGLE, None, 30, 98.6)]:
            with self.subTest(hint=hint), tempfile.TemporaryDirectory() as td:
                result = draft(text, hint)
                fields = result["extracted_fields"]
                for name, expected in dict(PNomConv=power, VMppMin=200, VMPPMax=1000,
                                           VAbsMax=1100, VOutConv=400, EfficMax=peak,
                                           EfficEuro=98.4 if power == 50 else 98.1, NbMPPT=4).items():
                    self.assertEqual(fields[name]["value"], expected)
                self.assertNotIn("IDCMax", fields)
                if hint:
                    self.assertEqual(fields["PMaxOUT"]["value"], 55 if power == 50 else 33)
                for d in result["declarations"]:
                    self.assertIn(d["excerpt"], text)
                    self.assertIn(d["source_value_text"], d["excerpt"])
                    self.assertIn(d["source_unit_text"], d["excerpt"])
                ws = Path(td)
                (ws / "ComposPV" / "Inverters").mkdir(parents=True)
                (ws / "Results").mkdir()
                preview = build_sourced_component(
                    ComponentStore(ws), component_type="OND", new_name="sample.OND",
                    manufacturer="Huawei", model=result["model"], sources=result["sources"],
                    declarations=result["declarations"], dry_run=True, strict_lexer=True)
                self.assertEqual(preview["issues"], [])
                self.assertEqual(preview["stage"], "preview")

    def test_no_first_column_fallback(self):
        for hint in (None, "SUN2000-60KTL-M3", "50KTL"):
            d = draft(TABLE, hint)
            self.assertEqual(d["metadata"]["detected_models"], MODELS)
            for name in ("PNomConv", "EfficMax", "PMaxOUT"):
                self.assertNotIn(name, d["extracted_fields"])
                self.assertIn(name, d["metadata"]["ambiguous_fields"])

    def test_conversions_preserve_raw_tokens_without_false_citations(self):
        text = """华为 SUN2000-50KTL-M3
额定交流有功功率 50,000 W
最大输入电压 1,100 V
MPPT工作电压范围 200 V – 1,000 V
额定输出电压 230 Vac / 400 Vac, 3W + N + PE
最大输入电流 30 A / MPPT
最高效率 98.8%
欧洲效率 98.4%
"""
        d = draft(text)
        for field, expected in dict(PNomConv=50, VAbsMax=1100, VMPPMax=1000, VOutConv=400).items():
            self.assertEqual(d["extracted_fields"][field]["value"], expected)
            self.assertIn(field, d["metadata"]["metadata_only_fields"])
        self.assertNotIn("IDCMax", d["extracted_fields"])
        self.assertEqual(d["metadata"]["metadata_only_fields"]["PNomConv"]["source_value_text"], "50,000")

    def test_ambiguous_voltage_and_no_nominal(self):
        text = SINGLE.replace("400 V", "380 / 400 / 480 V").replace("Nominal", "Maximum")
        fields = draft(text)["extracted_fields"]
        self.assertNotIn("PNomConv", fields)
        self.assertNotIn("VOutConv", fields)
        self.assertIn("PMaxOUT", fields)

    def test_manual_precedence_in_api(self):
        from pvsyst_auto.api import projects
        manual = Mock()
        manual.model_dump.return_value = {"field": "PNomConv", "value": 29}
        with patch.object(projects, "components"), patch(
                "pvsyst_auto.components.builder.build_sourced_component", return_value={}) as build:
            projects.pvsyst_build_sourced_component("OND", "test.OND", "Huawei", MODELS[-1],
                                                   declarations=[manual], datasheet_text=TABLE)
            decl = build.call_args.kwargs["declarations"]
            self.assertEqual([d["value"] for d in decl if d["field"] == "PNomConv"], [29])
            self.assertIn("PMaxOUT", {d["field"] for d in decl})
