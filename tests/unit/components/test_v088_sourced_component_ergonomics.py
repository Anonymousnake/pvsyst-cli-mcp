"""Literal dimensions, ratings and disclosed synthesis assumptions for legacy equipment."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pvsyst_auto.api import projects
from pvsyst_auto.components._pan_text import PanSelection, extract_pan
from pvsyst_auto.components.builder import _binding_fields, build_sourced_component, _build_zero_template_candidate
from pvsyst_auto.components.datasheet_extract import extract_datasheet_draft
from pvsyst_auto.components.source_binding import bind_source_values
from pvsyst_auto.components.store import ComponentStore


PAN = """Manufacturer: Sharp
Model: NU-U235F2
Monocrystalline silicon, 60 cells
PNom: 235 Wp
Voc: 37.0 V
Isc: 8.60 A
Vmp: 30.0 V
Imp: 7.84 A
Dimensions: 1640 mm x 994 mm x 46 mm
Maximum system voltage: 1000 V
"""

OND = """Manufacturer: AE
Model: PVP260kW
Rated AC power: 260 kW
MPPT voltage window: 295-500 V
Maximum DC input voltage: 600 V
AC output voltage: 480 V
IDCMax: 900 A
NbMPPT: 1 MPPT tracker
NbInputs: 12 DC inputs
Max eff: 97%
Euro eff: 96.5%
"""


def draft(kind, text):
    return extract_datasheet_draft(component_type=kind, datasheet_text=text)


def preview(kind, parsed, **kwargs):
    with TemporaryDirectory() as tmp:
        return build_sourced_component(
            ComponentStore(Path(tmp)), component_type=kind, new_name="test." + kind,
            manufacturer=parsed["manufacturer"], model=parsed["model"], sources=parsed["sources"],
            declarations=parsed["declarations"], dry_run=True, verbose=True, **kwargs)


def bind(excerpt, raw, token, unit="count", kind="manufacturer", model="PVP260kW",
         text=None, component_model="PVP260kW"):
    if text is None:
        text = "PVP260kW: " + excerpt
    src = dict(kind=kind, title="Fixture", locator="test", text=text)
    if model is not None:
        src["model"] = model
    return bind_source_values(
        manufacturer_model="AE " + component_model, component_model=component_model, sources={"s": src},
        declarations=[dict(field="f", value=float(raw), unit=unit, source_id="s", excerpt=excerpt,
                           source_value_text=raw, source_unit_text=token)], field_specs={"f": ((unit,), ("", "f"))})


class SourcedErgonomics(unittest.TestCase):
    def test_sentence_ending_is_not_a_fractional_tracker_count(self):
        excerpt = "Independent MPPTs per inverter: 6"
        for suffix in (".", ". Each tracker has two sockets.", ".\nInputs: 12"):
            result = bind(excerpt, "6", "", text="PVP260kW\n" + excerpt + suffix)
            self.assertEqual(result["issues"], [])
            self.assertEqual(result["provenance"][0]["unit_binding"], "bare")
        for suffix in (".0", ".75", ",25", "e2", ".e1", "0", " A", " kW"):
            with self.subTest(suffix=suffix):
                result = bind(excerpt, "6", "", text="PVP260kW\n" + excerpt + suffix)
                self.assertEqual(result["status"], "blocked")

    def test_selected_column_uses_the_literal_legend_not_later_letters(self):
        heading = "Model | PV-430 | PV-445"
        legend = "Units: Pmax in W; Vmp and Voc in V; Imp and Isc in A; dimensions in mm."
        rows = [heading, "Vmp | 40 | 40", "Imp | 10 | 11", "Voc | 49 | 50", legend, "Voltage and Area details."]
        for field, raw, token, line in (("Vmp", "40", "V", 2), ("Imp", "11", "A", 3)):
            excerpt = "\n".join(rows[line - 1:])
            selection = PanSelection({field: (float(raw), token, excerpt, raw, token)}, {
                "context_unit_fields": {field: "legend"}, "field_lines": {field: line},
                "selected_model": "PV-445", "selected_model_column": 1,
            }, "")
            with patch("pvsyst_auto.components._pan_text.select_pan", return_value=selection):
                result = self.cite(field, raw, token, "\n".join(rows), excerpt=excerpt)
                self.assertFalse(result["issues"], result)
                record = result["provenance"][0]
                self.assertEqual(record["value_span"]["column"], rows[line - 1].rindex(raw) + 1)
                self.assertEqual(record["unit_span"]["line"], 5)
                self.assertEqual(record["unit_span"]["column"], legend.index("in " + token) + 4)
                self.assertEqual(record["model_column"], 1)
                for wrong in ("Model | PV-430 | PV-450", "Model: Other PV-450"):
                    changed = "PV-445 listed separately\n" + "\n".join([wrong, *rows[1:]])
                    selection.metadata["field_lines"][field] = line + 1
                    self.assertEqual(self.cite(field, raw, token, changed, excerpt=excerpt)["status"], "blocked")

    def test_unit_key_and_header_survive_auto_extraction_and_compaction(self):
        text = PAN.replace("Dimensions: 1640 mm x 994 mm x 46 mm", "Height_mm=1640\r\n  Width_mm=994\r\nDepth_mm=46")
        with TemporaryDirectory() as tmp, patch.object(projects, "components", return_value=ComponentStore(Path(tmp))):
            result = projects.pvsyst_build_sourced_component("PAN", "unit.PAN", "Sharp", "NU-U235F2", datasheet_text=text)
        self.assertEqual(result["issues"], [])
        width = next(item for item in result["provenance"] if item["field"] == "Width")
        self.assertEqual(width["model"], "NU-U235F2")
        self.assertEqual(width["unit_binding"], "key")
        self.assertEqual(width["value_span"], {"line": 10, "column": 12, "end_column": 15})
        self.assertEqual(width["unit_span"], {"line": 10, "column": 9, "end_column": 11})
        table = "Model | Unit | PV-430 | PV-445\nVmp | V | 40.5 | 40.5"
        result = self.cite("Vmp", "40.5", "V", table)
        self.assertEqual(result["issues"], [])
        record = result["provenance"][0]
        self.assertEqual(record["model_column"], 1)
        self.assertEqual(record["value_span"]["column"], 18)
        self.assertEqual(record["unit_span"]["column"], 7)
        self.assertEqual(record["unit_binding"], "header")

    def cite(self, field, raw, unit, text, *, token=None, excerpt=None):
        kind = "OND" if field in ("VAbsMax", "IDCMax") or field.startswith("VNomEff") else "PAN"
        source = dict(kind="manufacturer", title="Series", locator="plate", text=text, model="PV-445")
        item = dict(field=field, unit=unit, value=float(raw), source_value_text=raw,
                    source_id="doc", source_unit_text=unit if token is None else token,
                    excerpt=excerpt or text.splitlines()[-1])
        return bind_source_values(manufacturer_model="Lab PV-445", component_model="PV-445",
                                  sources={"doc": source}, declarations=[item],
                                  field_specs=_binding_fields(kind), strict_lexer=False)

    def test_shared_suffix_and_signed_unit_keys_bind_to_printed_tokens(self):
        text = "Model: PV-445\nEfficiency test voltages 410, 660, 870 V."
        for index, raw in enumerate(("410", "660", "870"), 1):
            result = self.cite(f"VNomEff{index}", raw, "V", text)
            self.assertEqual(result["issues"], [])
            record = result["provenance"][0]
            self.assertEqual(record["unit_binding"], "shared_suffix")
            self.assertEqual(record["unit_span"]["column"], text.splitlines()[1].index("V") + 1)
        signed = "Model: PV-445\nMuVoc_pct_C=-0.24"
        self.assertFalse(self.cite("muVocSpec", "-0.24", "pct_per_degC", signed, token="pct_C")["issues"])
        self.assertTrue(self.cite("muVocSpec", "0.24", "pct_per_degC", signed, token="pct_C")["issues"])

    def test_context_must_be_verbatim_unmixed_and_for_the_selected_model(self):
        for field, raw, unit, row, excerpt in (
            ("Width", "994", "mm", "Width_mm=994", "Width=994 mm"),
            ("Width", "994", "mm", "Width_mm=994", "mm=994"),
            ("Width", "994", "mm", "Height_mm=994", None),
            ("Width", "994", "mm", "Width_mm=994 m", "Width_mm=994"),
            ("Width", "994", "mm", "Width [m]: 994 mm", None),
            ("Width", "994", "mm", "Width | mm | 994 | 995", None),
            ("Width", "994", "mm", "Model: PV-430\nWidth_mm=994", None),
            ("VAbsMax", "910", "V", "Model: Different Series 440; maximum 910 V", "910 V"),
            ("VAbsMax", "910", "V", "Model | PV-430 | PV-445\nVAbsMax | V | 910 | 940", None),
            ("VAbsMax", "910", "V", "Model | PV-445 | PV-445\nVAbsMax | V | 910 | 940", None),
            ("VAbsMax", "910", "V", "Model | Unit | PV-430 | PV-445\nVAbsMax | V | 910", None),
            ("VAbsMax", "910", "V", "VAbsMax: 910 V/A", "910 V"),
            ("VNomEff1", "410", "V", "Test: 410, 660 A, 870 V", None),
            ("VNomEff3", "870", "V", "Test: 410, 660 A, 870 V", None),
            ("VNomEff1", "410", "V", "Test: 360, 410, 660, 870 V", None),
            ("VNomEff1", "410", "V", "Test: 410, 660, 870 kV", None),
            ("VNomEff2", "410", "V", "Test: 410, 660, 870 V", None),
            ("IDCMax", "85", "A", "IMaxDC: 85 A", "85 A"),
        ):
            with self.subTest(row=row):
                result = self.cite(field, raw, unit, "Model: PV-445\n" + row, excerpt=excerpt)
                self.assertEqual(result["status"], "blocked")
                self.assertNotIn(field, result["values"])

    def test_extraction_preflight_reports_all_errors_before_acknowledged_creation(self):
        declarations = [projects.SourceDeclarationRequest(
            field=field, unit="V", value=480, source_id="unknown", excerpt="480 V",
            source_value_text="480", source_unit_text="V") for field in ("VNomDC", "IMaxDC", "VOutConv")]
        with patch.object(projects, "components", side_effect=AssertionError("must not open store")):
            result = projects.pvsyst_build_sourced_component(
                "OND", "test.OND", "AE", "PVP260kW", datasheet_text=OND.replace("AC output voltage: 480 V", ""),
                declarations=declarations, dry_run=False, acknowledge_inherited_model=True,
                advanced_physics={"thermal_derating": {"TPNom": 45, "overload_enabled": True}})
        self.assertFalse(result["component_created"])
        self.assertEqual(result["registered_source_ids"], ["datasheet_extract"])
        self.assertEqual(result["unknown_source_ids"], ["unknown"])
        self.assertEqual(result["unsupported_fields"], ["IMaxDC", "VNomDC"])
        self.assertEqual(result["missing_required_fields"], ["VOutConv"])
        self.assertEqual(result["unsupported_derating_keys"], ["TPNom", "overload_enabled"])
        self.assertIn("tp_nom_c", result["allowed_derating_keys"])
        self.assertNotIn("IMaxDC", result["allowed_fields"])
        self.assertNotIn("did_you_mean", result["issues"][1])
        sample = projects.SourceDeclarationRequest(**result["declaration_template"])
        self.assertEqual(sample.source_id, "datasheet_extract")
        self.assertIn(sample.excerpt, OND)

    def test_preflight_example_repairs_only_the_registered_id_without_applying_it(self):
        entry = dict(field="VOutConv", value=480, unit="V", source_id="missing", excerpt="480 V",
                     source_value_text="480", source_unit_text="V")
        source = dict(kind="manufacturer", title="Plate", locator="p1", text=OND, model="PVP260kW")
        result = build_sourced_component(None, component_type="OND", new_name="bad.OND", manufacturer="AE",
                                         model="PVP260kW", sources={"plate": source}, declarations=[entry])
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["declaration_template"], {**entry, "source_id": "plate"})
        self.assertEqual(result["missing_required_fields"], ["PNomConv", "VMppMin", "VMPPMax", "VAbsMax"])
        self.assertEqual(entry["source_id"], "missing")
        result = build_sourced_component(None, component_type="OND", new_name="bad.OND", manufacturer="AE",
                                         model="PVP260kW", sources={"plate": source},
                                         declarations=[{**entry, "field": "IMaxDC"}])
        self.assertEqual(result["declaration_template"]["source_id"], "plate")
        self.assertEqual(result["declaration_template"]["excerpt"], "Rated AC power: 260 kW")
        result = build_sourced_component(None, component_type="OND", new_name="bad.OND", manufacturer="AE",
                                         model="PVP260kW", sources={"plate": source},
                                         declarations=[entry, {**entry, "source_id": "plate"}])
        self.assertEqual(result["declaration_template"], {**entry, "source_id": "plate"})

    def test_invalid_override_cannot_shadow_a_valid_extraction_or_its_source(self):
        plate = projects.SourceTextRequest(kind="site", title="Signed", locator="sheet", model="PVP260kW",
                                          text="PVP260kW\nOutput: -480 V")
        with patch.object(projects, "components", side_effect=AssertionError("must not open store")):
            for source_id in ("signed", "datasheet_extract"):
                override = projects.SourceDeclarationRequest(field="VOutConv", unit="V", value=480, source_id=source_id,
                                                             excerpt="480 V", source_value_text="480", source_unit_text="V")
                result = projects.pvsyst_build_sourced_component(
                    "OND", "test.OND", "AE", "PVP260kW", datasheet_text=OND, sources={source_id: plate},
                    declarations=[override], dry_run=False, acknowledge_inherited_model=True)
                self.assertFalse(result["component_created"])
                if source_id == "signed":
                    self.assertEqual(result["missing_required_fields"], ["VOutConv"])
                else:
                    self.assertIn("sources.datasheet_extract", [issue["field"] for issue in result["issues"]])

    def test_signed_same_model_citation_cannot_resolve_competing_ratings(self):
        plate = projects.SourceTextRequest(kind="site", title="Signed plate", locator="sheet", model="PVP260kW",
                                          text="Model: PVP260kW\nOutput: 400 V")
        override = projects.SourceDeclarationRequest(field="VOutConv", unit="V", value=400, source_id="signed",
                                                     excerpt="Output: 400 V", source_value_text="400", source_unit_text="V")
        with patch.object(projects, "components", side_effect=AssertionError("must not open store")):
            for text in (OND, OND + "Grid voltage: 400 V\n"):
                result = projects.pvsyst_build_sourced_component(
                    "OND", "test.OND", "AE", "PVP260kW", datasheet_text=text, sources={"signed": plate},
                    declarations=[override], dry_run=False, acknowledge_inherited_model=True)
                self.assertFalse(result["component_created"])
                self.assertTrue(result["provenance"][0]["reference_match"])
                self.assertIn("VOutConv", [issue["field"] for issue in result["issues"]])

    def test_battery_template_creates_a_separate_cited_capacity(self):
        with TemporaryDirectory() as tmp:
            store = ComponentStore(Path(tmp))
            store.create("BTR", "base.BTR", (
                "PVObject_=pvBattery\n  Version=8.1.7\n  Flags=$00\n  BattTechnol=Pb_Sealed_AGM\n"
                "  CapNomC10=160\n  AlphaSOC=0.2\n  PVObject_Commercial=pvCommercial\n"
                "    Manufacturer=Lab\n    Model=Base\n  End of PVObject pvCommercial\nEnd of PVObject pvBattery\n"))
            result = build_sourced_component(
                store, component_type="BTR", template_name="base.BTR", new_name="new.BTR",
                manufacturer="Lab", model="B180", dry_run=False, acknowledge_inherited_model=True,
                sources={"s": dict(kind="manufacturer", title="Battery", locator="p1", model="B180",
                                   text="Lab B180 C10 capacity 180 Ah")},
                declarations=[dict(field="CapNomC10", value=180, unit="Ah", source_id="s",
                                   excerpt="180 Ah", source_value_text="180", source_unit_text="Ah")])
            self.assertTrue(result["component_created"], result)
            self.assertEqual(store.inspect("BTR", "new.BTR")["fields"]["CapNomC10"], ["180"])
            self.assertEqual(store.inspect("BTR", "base.BTR")["fields"]["CapNomC10"], ["160"])


    def test_sharp_extracted_and_synthesized(self):
        parsed = draft("PAN", PAN)
        self.assertEqual(parsed["status"], "ready", parsed)
        result = preview("PAN", parsed)
        self.assertEqual(result["issues"], [])
        self.assertTrue(result["synthesized"])
        d = result["defaulted_fields"]
        for key, value in dict(NCelP=1, VMaxUL=1000, muPmpReq=-.42, muVocSpec=-118.4).items():
            self.assertAlmostEqual(d[key]["value"], value)
        self.assertIn("legacy full-cell", d["muVocSpec"]["reason"])
        self.assertIn("mirrored", d["VMaxUL"]["reason"])
        self.assertTrue(any("legacy full-cell" in w["message"] for w in result["warnings"]))
        self.assertNotIn("VMaxIEC", d)
        self.assertEqual(float(result["requested_fields"]["NCelS"]), 60)

    def test_voltage_symmetry_legacy_overrides_and_modern_control(self):
        parsed = draft("PAN", PAN)
        fields = {d["field"]: [dict(value=d["value"], unit=d["unit"])] for d in parsed["declarations"]}
        def make(tech="auto", **updates):
            inputs = dict(fields)
            for k, v in updates.items():
                if v is None:
                    inputs.pop(k, None)
                else:
                    inputs[k] = [dict(value=v[0], unit=v[1])]
            text, _, _, _, defaults = _build_zero_template_candidate(
                "PAN", manufacturer="Sharp", model="NU-U235F2", values=inputs, source_note="fixture",
                cell_technology=tech)
            return text, defaults
        for tech in (None, "", "al_bsf", "mono_full", "poly_full"):
            self.assertEqual(make(tech)[1]["NCelP"]["value"], 1)
        text, d = make(VMaxIEC=None, VMaxUL=(600, "V"), NCelP=(2, "count"),
                       muPmpReq=(-.4, "pct_per_degC"), muVocSpec=(-100, "mV/degC"))
        self.assertIn("VMaxIEC=600", text)
        self.assertFalse({"NCelP", "muPmpReq", "muVocSpec"}.intersection(d))
        self.assertEqual(make(VMaxIEC=None)[1]["VMaxUL"]["value"], 1500)
        self.assertIn("VMaxIEC=1000", make(VMaxUL=(600, "V"))[0])
        for tech in ("perc", "topcon"):
            defaults = make(tech)[1]
            self.assertEqual(defaults["NCelP"]["value"], 2)
            self.assertEqual(defaults["muPmpReq"]["value"], -.32)

    def test_ond_labels_limits_and_synthesis(self):
        for p, v, out, sep in [
                ("Rated AC power", "Maximum DC input voltage", "AC output voltage", "-"),
                ("PNomConv", "VabsMax", "VOutConv", "–"),
                ("Pnom AC", "Max DC voltage", "Grid voltage", " to "),
                ("Nominal AC output power", "Maximum DC input voltage", "Nominal AC voltage", "-")]:
            text = OND.replace("Rated AC power", p).replace("Maximum DC input voltage", v).replace(
                "AC output voltage", out).replace("295-500", "295" + sep + "500")
            result = draft("OND", text)
            self.assertEqual(result["status"], "ready", result)
            fields = {d["field"]: d["value"] for d in result["declarations"]}
            self.assertEqual(fields, dict(PNomConv=260, VMppMin=295, VMPPMax=500, VAbsMax=600,
                                          VOutConv=480, IDCMax=900, NbMPPT=1, NbInputs=12,
                                          EfficMax=97, EfficEuro=96.5))
            self.assertEqual(preview("OND", result)["issues"], [])
        text = OND.replace("Rated AC power: 260 kW", "No active power stated")
        self.assertIn("PNomConv", draft("OND", text)["missing_required_fields"])
        text = OND.replace("295-500 V", "295-500 A")
        self.assertIn("VMppMin", draft("OND", text)["missing_required_fields"])
