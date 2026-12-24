"""Regressions for literal OND evidence from central inverter datasheets (BLIND-016)."""
from pathlib import Path
import unittest
from unittest.mock import patch

from pvsyst_auto.api import projects
from pvsyst_auto.components._ond_text import bindable, extract_ond
from pvsyst_auto.components.datasheet_extract import extract_datasheet_draft
from pvsyst_auto.components.store import ComponentStore

SATCON = """Satcon PowerGate Plus PVS-75 Central Inverter
Nominal AC Power (Pnom AC): 75 kW
Max AC Output Power: 75 kW
Grid Voltage: 480 V 3-phase
MPPT Voltage Range: 295-500 V
Maximum DC Voltage (VabsMax): 600 V
Number of MPPT: 1 MPPT
DC Inputs: 4 combiner inputs
Max DC Input Current (IDCMax): 270 A
Max Efficiency: 97.0%
CEC / Euro Efficiency: 96.5%"""
PVP = (SATCON.replace("Satcon PowerGate Plus PVS-75", "PV Powered PVP260kW")
       .replace("75 kW", "260 kW").replace("4 combiner", "12 combiner").replace("270 A", "900 A"))
MODEL = "PowerGate Plus PVS-75"


def draft(text, model=MODEL):
    return extract_datasheet_draft(component_type="OND", datasheet_text=text, model=model)


def preview(text, mfg="Satcon", model=MODEL, **kwargs):
    # A dry run only resolves candidate paths; it validates the synthesized bytes in memory.
    store = ComponentStore(Path(__file__).parent)
    with patch.object(projects, "components", return_value=store):
        return projects.pvsyst_build_sourced_component(
            "OND", "v090-preview.OND", mfg, model, datasheet_text=text, verbose=True, **kwargs)


class OndDatasheetTests(unittest.TestCase):
    def test_first_attempt_drafts_and_public_previews(self):
        for text, mfg, model, power, inputs, amps in [
                (SATCON, "Satcon", MODEL, 75, 4, 270),
                (PVP, "PV Powered", "PVP260kW", 260, 12, 900)]:
            with self.subTest(model=model):
                expected = dict(PNomConv=power, PMaxOUT=power, VOutConv=480, VMppMin=295,
                                VMPPMax=500, VAbsMax=600, NbMPPT=1, NbInputs=inputs,
                                IDCMax=amps, EfficMax=97, EfficEuro=96.5, phases=3)
                parsed = draft(text, model)
                self.assertEqual(parsed["status"], "ready", parsed)
                self.assertEqual(parsed["missing_required_fields"], [])
                self.assertEqual(parsed["physics_issues"], [])
                self.assertEqual(parsed["sources"]["datasheet_extract"]["model"], model)
                declarations = {d["field"]: d for d in parsed["declarations"]}
                self.assertEqual({k: d["value"] for k, d in declarations.items()}, expected)
                for k, row, raw, unit in [
                        ("VOutConv", "Grid Voltage: 480 V 3-phase", "480", "V"),
                        ("NbInputs", f"DC Inputs: {inputs} combiner inputs", str(inputs), "combiner inputs"),
                        ("IDCMax", f"Max DC Input Current (IDCMax): {amps} A", str(amps), "A"),
                        ("EfficEuro", "CEC / Euro Efficiency: 96.5%", "96.5", "%")]:
                    d = declarations[k]
                    self.assertEqual((d["excerpt"], d["source_value_text"], d["source_unit_text"]),
                                     (row, raw, unit))
                built = preview(text, mfg, model)
                self.assertEqual(built["datasheet_extraction"]["status"], "ready")
                self.assertEqual(built["issues"], [])
                self.assertEqual(built["stage"], "preview")
                self.assertFalse(built["component_created"])
                evidence = built["source_evidence"]
                self.assertEqual(evidence["classification"], "exact_model_reconstruction")
                for field in expected:
                    self.assertEqual(evidence["field_status"][field], "cited_exact_model", field)

    def test_semicolon_grid_frequency_keeps_literal_phase_and_voltage(self):
        for row, unit in (("Grid Voltage: 480 V 3-phase; 50/60 Hz", "phase"),
                          ("Grid Voltage；480 V 3-phase；50/60 Hz", "phase"),
                          ("Phases: 3-phase; 50/60 Hz", "phase"), ("Phases: 3；60 Hz", ""),
                          ("Phases; 3-phase; 50 Hz", "phase"), ("AC Phase；3；50/60 Hz", "")):
            with self.subTest(row=row):
                grid = row if row.startswith("Grid") else "Grid Voltage: 480 V\n" + row
                parsed = draft(SATCON.replace("Grid Voltage: 480 V 3-phase", grid))
                self.assertEqual(parsed["status"], "ready", parsed)
                fields = {d["field"]: d for d in parsed["declarations"]}
                self.assertEqual(fields["VOutConv"]["value"], 480)
                phase = fields["phases"]
                self.assertEqual((phase["excerpt"], phase["source_value_text"], phase["source_unit_text"]),
                                 (row, "3", unit))
        table = ("Model | SG5K | SG10K\nGrid Voltage: 230 V；50 Hz；400 V；60 Hz\n"
                 "Phases: 1-phase；50 Hz；3-phase；60 Hz")
        for model, voltage, phases in (("SG5K", 230, 1), ("SG10K", 400, 3)):
            fields = {d["field"]: d["value"] for d in draft(table, model)["declarations"]}
            self.assertEqual((fields["VOutConv"], fields["phases"]), (voltage, phases))

    def test_sparse_frequency_rows_keep_only_the_populated_cells_citations(self):
        table = "Model | SG5K | SG10K\nRated AC power | 5 kW | 10 kW\n"
        for phases, voltage in (("| Phases | 1；50 Hz |  |", "| Grid Voltage |  | 400 V；60 Hz |"),
                                ("Grid Phases；1；50 Hz；", "Grid Voltage；；400 V；60 Hz"),
                                ("Phases;1;50 Hz;60 Hz", "Grid Voltage;50 Hz;400 V;60 Hz")):
            with self.subTest(phases=phases, voltage=voltage):
                text = table + phases + "\n" + voltage
                first, last = draft(text, "SG5K"), draft(text, "SG10K")
                self.assertNotIn("VOutConv", first["extracted_fields"])
                self.assertNotIn("phases", last["extracted_fields"])
                for parsed, key, row, raw, unit in ((first, "phases", phases, "1", ""),
                                                   (last, "VOutConv", voltage, "400", "V")):
                    citation = next(d for d in parsed["declarations"] if d["field"] == key)
                    self.assertEqual((citation["excerpt"], citation["source_value_text"],
                                      citation["source_unit_text"]), (row, raw, unit))

    def test_frequency_only_first_model_cannot_borrow_the_second_models_ratings(self):
        table = ("Model；SG5K；SG10K\nRated AC power；5 kW；10 kW\n"
                 "MPPT Voltage Range: 295-500 V\nMaximum DC Voltage: 600 V\nMax Efficiency: 97%\n")
        grid = "Grid Voltage；50/60 Hz；400 V；60 Hz"
        phases = "Phases；50 Hz；3-phase；60 Hz"
        text = table + grid + "\n" + phases
        missing = preview(text, "Sungrow", "SG5K")
        self.assertEqual(missing["status"], "blocked")
        self.assertEqual(missing["missing_required_fields"], ["VOutConv"])
        self.assertNotIn("phases", missing["extracted_fields"])
        valid = draft(text, "SG10K")
        self.assertEqual(valid["status"], "ready", valid)
        fields = {d["field"]: (d["value"], d["excerpt"]) for d in valid["declarations"]}
        self.assertEqual(fields["VOutConv"], (400, grid))
        self.assertEqual(fields["phases"], (3, phases))

    def test_sparse_grid_and_wiring_rows_only_cite_the_selected_model(self):
        table = ("Model\tSG5K\tSG10K\nRated AC power\t5 kW\t10 kW\n"
                 "MPPT Voltage Range: 295-500 V\nMaximum DC Voltage: 600 V\nMax Efficiency: 97%\n")
        grid = "Grid Voltage\t\t400 V 3-phase; 60 Hz"
        first = draft(table + grid, "SG5K")
        self.assertEqual(first["missing_required_fields"], ["VOutConv"])
        self.assertNotIn("phases", first["extracted_fields"])
        last = draft(table + grid, "SG10K")
        evidence = {d["field"]: (d["value"], d["excerpt"]) for d in last["declarations"]}
        self.assertEqual(evidence["VOutConv"], (400, grid))
        self.assertEqual(evidence["phases"], (3, grid))
        for row in ("Grid Voltage\t230 V 1-phase\t400 V", "Grid Voltage | 230 V | 400 V\n| Wiring | 1-phase |  |"):
            self.assertNotIn("phases", draft(table + row, "SG10K")["extracted_fields"])
        ambiguous = draft(table + "Grid Voltage: 400 V\nPhases: 1 or 3-phase; 50 Hz", "SG5K")
        self.assertNotIn("phases", ambiguous["extracted_fields"])

    def test_empty_power_cell_blocks_preview_without_borrowing_another_models_rating(self):
        table = ("Model\tSG5K\tSG10K\nRated AC power\t\t10 kW\nGrid Voltage\t230 V\t400 V\n"
                 "MPPT Voltage Range: 295-500 V\nMaximum DC Voltage: 600 V\nMax Efficiency: 97%")
        missing = preview(table, "Sungrow", "SG5K")
        self.assertEqual(missing["status"], "blocked")
        self.assertEqual(missing["missing_required_fields"], ["PNomConv"])
        rated = draft(table, "SG10K")
        self.assertEqual(rated["status"], "ready")
        self.assertEqual(rated["extracted_fields"]["PNomConv"]["value"], 10)

    def test_voltage_choices_inside_a_cell_are_not_model_columns(self):
        table = ("Model | SG5K | SG10K\nRated AC power | 5 kW | 10 kW\n"
                 "MPPT Voltage Range: 295-500 V\nMaximum DC Voltage: 600 V\nMax Efficiency: 97%\n")
        for row, model in (("| Grid Voltage |  | 230 V；400 V |", "SG10K"),
                           ("Grid Voltage | 230 V; 50 Hz; 400 V; 60 Hz", "SG5K"),
                           ("Grid Voltage | 230 V; 50 Hz; 400 V; 60 Hz |", "SG5K")):
            with self.subTest(row=row):
                parsed = draft(table + row, model)
                self.assertEqual(parsed["missing_required_fields"], ["VOutConv"])
                self.assertNotIn("VOutConv", parsed["extracted_fields"])
                self.assertNotEqual(parsed["status"], "ready")

    def test_device_current_requires_a_total_in_the_selected_column(self):
        equal = draft(SATCON.replace("270 A", "270 A (270 A per MPPT)"))
        total = next(d for d in equal["declarations"] if d["field"] == "IDCMax")
        self.assertEqual((total["value"], total["source_value_text"], total["source_unit_text"]), (270, "270", "A"))
        self.assertEqual(total["excerpt"], "Max DC Input Current (IDCMax): 270 A (270 A per MPPT)")
        for note in ("per MPPT", "per input", "每路", "40 A per MPPT"):
            text = SATCON.replace("270 A", f"33 A ({note})")
            self.assertNotIn("IDCMax", draft(text)["extracted_fields"], note)
        row = "Max DC Input Current | 33 A (per MPPT) | 66 A (33 A per MPPT)"
        text = "Model | PVS-75 | PVS-100\nRated AC power | 75 kW | 100 kW\n" + row
        self.assertNotIn("IDCMax", draft(text, "PVS-75")["extracted_fields"])
        fields = {d["field"]: d for d in draft(text, "PVS-100")["declarations"]}
        self.assertEqual((fields["IDCMax"]["source_value_text"], fields["IDCMax"]["excerpt"]), ("66", row))

    def test_only_recognized_trailing_grid_notation(self):
        for suffix in ("3-phase", "3 phase", "three-phase", "1-phase", "single-phase", "3P+N+PE",
                       "3/N/PE", "L1/L2/L3", "50/60 Hz", "3W + N + PE", "3 phase, 50/60 Hz"):
            row = "Grid Voltage: 480 V " + suffix
            fields, _ = extract_ond(row)
            self.assertEqual(fields["VOutConv"], (480.0, "V", row, "480", "V"), suffix)
            self.assertTrue(bindable(fields["VOutConv"]))
        table = "Model | PVS-75 | PVS-100\nGrid Voltage | 480 V 3-phase | 600 V 3W+N+PE"
        for model, volts in (("PVS-75", 480), ("PVS-100", 600)):
            hit = extract_ond(table, model)[0]["VOutConv"]
            self.assertEqual(hit[0], volts)
            self.assertTrue(bindable(hit))
        self.assertNotIn("VOutConv", extract_ond(table)[0])
        for tail in ("480 V / 600 V", "480 V / 600 V 3-phase", "3-phase 480 V", "480 V 3-phase 600 V"):
            self.assertNotIn("VOutConv", extract_ond("Grid Voltage: " + tail)[0], tail)

    def test_counts_euro_labels_and_separate_quantities(self):
        for tok in ("combiner inputs", "dc inputs", "external combiner inputs", "pv inputs", "string inputs"):
            hit = extract_ond("DC Inputs: 4 " + tok)[0]["NbInputs"]
            self.assertTrue(bindable(hit))
            self.assertEqual(hit[-1], tok)
        for tok in ("independent mppt", "central mppt", "MPPT tracker", "independent MPPT trackers"):
            self.assertTrue(bindable(extract_ond("Number of MPPT: 1 " + tok)[0]["NbMPPT"]))
        for tok in ("V inputs", "AC kW inputs", "mW inputs", "kW-rated inputs", "a b c inputs"):
            self.assertNotIn("NbInputs", extract_ond("DC Inputs: 4 " + tok)[0], tok)
        for label in ("Euro / CEC Efficiency", "CEC/Euro Efficiency", "CEC / European Weighted Efficiency"):
            self.assertTrue(bindable(extract_ond(label + " (EfficEuro): 96.5%")[0]["EfficEuro"]))
        for field, row in [("EfficEuro", "CEC Efficiency: 96.5%"),
                           ("PMaxOUT", "Max AC Output Power (PMaxOUT): 75 kVA"),
                           ("PMaxOUT", "Max AC Output Power (kVA): 75 kW"),
                           ("IDCMax", "Max DC Input Current (each tracker): 270 A"),
                           ("IDCMax", "Max DC Input Current per MPPT: 270 A")]:
            self.assertNotIn(field, extract_ond(row)[0])
        for row in ("Max DC Input Current (A): 270", "Max AC Output Power (kW): 75"):
            self.assertFalse(bindable(next(iter(extract_ond(row)[0].values()))))

    def test_model_boundaries_and_sibling_columns(self):
        for wrong in ("PVS-100", "SG250HX", "New PowerGate Plus PVS-75", "PVS-7"):
            d = draft(SATCON, wrong)
            self.assertTrue(any("does not match" in issue for issue in d["physics_issues"]))
            self.assertNotEqual(d["sources"]["datasheet_extract"]["model"], wrong)
        table = ("Satcon POWERGATE   PLUS PVS-75 | PowerGate Plus PVS-100\n"
                 "Rated AC power | 75 kW | 100 kW\n")
        for model, power in [(MODEL, 75), ("PowerGate Plus PVS-100", 100)]:
            fields, meta = extract_ond(table, model)
            self.assertEqual(fields["PNomConv"][0], power)
            self.assertEqual(meta["selected_model"], model.split()[-1])
        fields, meta = extract_ond("Model: PVS-75 PVS-100\nRated AC power | 75 kW | 100 kW",
                                   "PVS-75 PVS-100")
        self.assertIsNone(meta["selected_model"])
        self.assertNotIn("PNomConv", fields)

    def test_incomplete_blocks_even_acknowledged_create_and_allows_cited_override(self):
        text = SATCON.replace("Grid Voltage: 480 V 3-phase\n", "")
        with patch.object(projects, "components", side_effect=AssertionError("builder invoked")):
            for dry in (True, False):
                blocked = projects.pvsyst_build_sourced_component(
                    "OND", "blocked.OND", "Satcon", MODEL, datasheet_text=text, dry_run=dry,
                    acknowledge_inherited_model=True)
                self.assertEqual(blocked["status"], "blocked")
                self.assertFalse(blocked["component_created"])
                self.assertEqual(blocked["dry_run"], dry)
                self.assertEqual(blocked["missing_required_fields"], ["VOutConv"])
                self.assertIn("VOutConv", blocked["issues"][0])
                self.assertIn("declarations", blocked["next_step"])
                self.assertIn("PNomConv", blocked["extracted_fields"])
        excerpt = MODEL + " grid rating 480 V"
        src = projects.SourceTextRequest(kind="manufacturer", model=MODEL, text=excerpt,
                                         title="Grid rating", locator="Plate")
        declaration = projects.SourceDeclarationRequest(
            field="VOutConv", value=480, unit="V", source_id="plate", excerpt=excerpt,
            source_value_text="480", source_unit_text="V")
        result = preview(text, sources={"plate": src}, declarations=[declaration])
        self.assertEqual(result["stage"], "preview", result)
        self.assertEqual(result["issues"], [])
        self.assertEqual(result["source_evidence"]["field_status"]["VOutConv"], "cited_exact_model")
