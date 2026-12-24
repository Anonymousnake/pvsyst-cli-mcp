"""Literal dimensions, ratings and disclosed synthesis assumptions for legacy equipment."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from pvsyst_auto.components._pan_text import extract_pan
from pvsyst_auto.components.builder import build_sourced_component, _build_zero_template_candidate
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

    def test_module_string_limits_are_not_cell_counts(self):
        text = PAN.rstrip() + " (up to 24 in series)\nRecommended string: 20 in series, 2 in parallel"
        fields = {d["field"]: d for d in draft("PAN", text)["declarations"]}
        self.assertEqual(fields["NCelS"]["excerpt"], "60 cells")
        self.assertNotIn("NCelP", fields)
        self.assertNotIn("NCelS", draft("PAN", text.replace("60 cells", ""))["extracted_fields"])

    def test_dimensions_with_units_and_permutations(self):
        for dims, values, unit in [
                ("1640 mm x 994 mm x 46 mm", [1640, 994, 46], "mm"),
                ("994 * 46 * 1640 mm", [1640, 994, 46], "mm"),
                ("0.994 m × 1.640 m × 0.046 m", [1.64, .994, .046], "m")]:
            with self.subTest(dims=dims):
                result = draft("PAN", PAN.replace("1640 mm x 994 mm x 46 mm", dims))
                d = {i["field"]: i for i in result["declarations"]}
                for key, value in zip(("Height", "Width", "Depth"), values):
                    self.assertEqual((d[key]["value"], d[key]["unit"]), (value, unit))
                    self.assertIn(d[key]["excerpt"], dims)
        self.assertEqual(extract_pan(PAN + "Width: 1001 mm")[0]["Width"][0], 1001)
        for invalid in ("1640 x 994 x 900 mm", "1640 x 40 x 4 mm", "1 x 2 x 3", "-1640 x 994 x 46 mm"):
            self.assertFalse(set(("Height", "Width", "Depth")).intersection(extract_pan(invalid)[0]))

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

    def test_binding_tokens_and_counts(self):
        for sep in ("-", "–", "—", "~", "/"):
            self.assertFalse(bind("295" + sep + "500 V", "500", "V", "V")["issues"])
        for bad, val, u in (("-500 V", "500", "V"), ("−500 V", "500", "V"),
                             ("PVP260kW", "260", "kW"), ("NU-U235F2", "235", ""),
                             ("PVP260-500 V", "500", "V")):
            self.assertTrue(bind(bad, val, u, u or "count")["issues"])
        for tok in ("", "count", "MPPT", "mppts", "MPPT tracker", "MPPT trackers", "input", "Inputs",
                    "DC INPUT", "dc inputs", "string", "strings", "channel", "channels", "cell", "cells",
                    "diode", "diodes", "phase", "phases", "pcs", "unit", "units"):
            self.assertFalse(bind(("3 " + tok).strip(), "3", tok)["issues"], tok)
        for tok in ("kW", "V", "m", "mm", "A", "%"):
            self.assertTrue(bind("3 " + tok, "3", tok)["issues"])
            self.assertTrue(bind("3 " + tok, "3", "")["issues"])
        for suffix in ("ohms", "inches", "ft", "lbs", "in", "oz", "per MPPT", "per string"):
            self.assertTrue(bind("Inputs | 3", "3", "", text=f"PVP260kW Inputs | 3 {suffix} | 26 A")["issues"], suffix)
        self.assertTrue(bind("260kW", "260", "kW", "kW", text="Model PVP260kW")["issues"])

    def test_manual_declarations_with_grid_assumption(self):
        parsed = draft("OND", OND.replace("Model: PVP260kW", "AE PVP260kW"))
        self.assertEqual(parsed["sources"]["datasheet_extract"]["model"], "PVP260kW")
        parsed["declarations"] = [d for d in parsed["declarations"] if d["field"] != "VOutConv"]
        phrase = "Assumed 480 V 3-phase US grid connection"
        parsed["sources"]["grid"] = dict(kind="assumption", title="Grid basis", locator="memo",
                                         model="PVP260kW", text=phrase)
        for field, val, unit, token in [("VOutConv", 480, "V", "V"), ("phases", 3, "count", "")]:
            parsed["declarations"].append(dict(field=field, value=val, unit=unit, source_id="grid",
                excerpt=phrase, source_value_text=str(val), source_unit_text=token))
        result = preview("OND", parsed)
        self.assertEqual(result["issues"], [])
        self.assertEqual(result["source_evidence"]["field_status"]["phases"], "assumed")
        self.assertEqual(result["source_evidence"]["field_status"]["VOutConv"], "assumed")
        self.assertEqual(result["source_evidence"]["field_status"]["PNomConv"], "cited_exact_model")

    def test_model_scoped_assumption(self):
        text = "Assumed 480 V 3-phase US grid connection"
        for kind in ("manufacturer", "site"):
            self.assertTrue(bind(text, "480", "V", "V", kind=kind, text=text)["issues"])
        for bad in ("PVP261kW", "AE", None):
            self.assertTrue(bind(text, "480", "V", "V", kind="assumption", text=text, model=bad)["issues"])
        for raw, token, unit in (("3", "phase", "count"), ("480", "V", "V")):
            r = bind(text, raw, token, unit, kind="assumption", text=text)
            self.assertEqual(r["status"], "needs_review", r["issues"])
            self.assertEqual(r["provenance"][0]["kind"], "assumption")
