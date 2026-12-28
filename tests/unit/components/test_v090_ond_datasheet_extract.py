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
PROSE = """Manufacturer: Acme
Model: Arc-{power}K
Nominal AC power: {power} kW per inverter. Maximum active power: {power} kW continuous at unity PF. No overload.
Transformerless three-phase output at {hz} Hz. Nominal AC voltage: 400 V. MPPT voltage range: 285 to 985 V. Nominal DC: 665 V. Startup: 295 V. Absolute maximum DC voltage: 1150 V.
Independent MPPTs per inverter: {trackers}.
Each tracker accepts two parallel inputs, and each terminal carries one string with a 25 A fuse. Maximum operating current per MPPT: 36 A. Maximum short circuit current per MPPT: 46 A. Terminal rating: 26 A.
DC totals per inverter: {amps} A operating, {isc} A short circuit, maximum connected power {kwp} kWp. PowerSharing: enabled within each physical inverter only. No cross-unit pooling.
Efficiency test voltages 435, 665, 875 V. Peak efficiency 98.45%; European efficiency 97.65%; night draw 3 W. Continuous output through 46 C ambient."""
SMALL = PROSE.format(power=36, hz=60, trackers=3, amps=108, isc=138, kwp=52.2)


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

    def test_per_inverter_prose_ratings_and_bound_inputs(self):
        for power, hz, trackers, amps, isc, kwp in (
            (172, 60, 10, 360, 460, 249.4), (112, 50, 6, 216, 276, 162.4),
            (93, 60, 5, 180, 230, 134.85), (36, 60, 3, 108, 138, 52.2),
        ):
            with self.subTest(trackers=trackers):
                text = PROSE.format(power=power, hz=hz, trackers=trackers, amps=amps, isc=isc, kwp=kwp)
                model = f"Arc-{power}K"
                parsed = draft(text, model)
                self.assertEqual(parsed["status"], "ready", parsed["physics_issues"])
                expected = dict(PNomConv=power, PMaxOUT=power, VOutConv=400, VMppMin=285, VMPPMax=985,
                                VAbsMax=1150, NbMPPT=trackers, IDCMax=amps, EfficMax=98.45, EfficEuro=97.65,
                                Night_Loss=3)
                cited = {item["field"]: item for item in parsed["declarations"]}
                self.assertEqual({key: cited[key]["value"] for key in expected}, expected)
                self.assertEqual([cited[key]["unit"] for key in ("PNomConv", "VOutConv", "IDCMax", "Night_Loss")],
                                 ["kW", "V", "A", "W"])
                self.assertTrue(all(item["excerpt"] in text for item in cited.values()))
                meta = parsed["metadata"]
                physical = dict(frequency_hz=hz, inferred_phases=3, nominal_dc_voltage_v=665, start_voltage_v=295,
                                inputs_per_mppt=2, strings_per_terminal=1, string_fuse_a=25, terminal_rating_a=26,
                                max_input_current_per_mppt_a=36, max_isc_per_mppt_a=46, max_isc_total_a=isc,
                                max_connected_kwp=kwp, continuous_output_ambient_c=46, transformerless=True,
                                power_factor=1, overload_allowed=False, power_sharing_per_inverter=True, cross_unit_pooling=False,
                                efficiency_test_voltages_v=[435, 665, 875])
                self.assertEqual({key: meta[key] for key in physical}, physical)
                evidence = meta["metadata_only_fields"]
                self.assertTrue(all(item["excerpt"] in text for item in evidence.values()))
                self.assertEqual(evidence["max_connected_kwp"]["unit"], "kWp")
                vector = {"VNomEff1", "VNomEff2", "VNomEff3"}
                self.assertIn(vector.intersection(cited), (set(), vector))
                self.assertEqual(vector.difference(cited), vector.intersection(evidence))
                derived = meta["derived_fields"]["NbInputs"]
                self.assertEqual(derived["value"], trackers * 2)
                for position, excerpt in (("source_position", "excerpt"), ("socket_position", "socket_excerpt")):
                    self.assertIn(derived[excerpt], text.splitlines()[derived[position]["line"] - 1])
                self.assertNotIn("inferred_total_idc_max_a", meta)
                built = preview(text, "Acme", model)
                self.assertEqual(built["issues"], [])
                for key, value in dict(expected, NbInputs=trackers * 2).items():
                    self.assertEqual(float(built["requested_fields"][key]), value)
                    self.assertNotIn(key, built["defaulted_fields"])

    def test_conflicting_or_dimensionally_invalid_ratings_never_fall_back(self):
        for original, replacement, field in (
            ("400 V", "400 V or 480 V", "VOutConv"), ("400 V", "400 kV", "VOutConv"),
            ("108 A", "110 A", "IDCMax"), ("108 A", "108 mA", "IDCMax"),
            ("138 A", "180 A", "max_isc_total_a"), ("draw 3 W", "draw 3 kW", "Night_Loss"),
            ("inverter: 3.", "inverter: 3 or 5.", "NbMPPT"),
            ("two parallel inputs", "two or three parallel inputs", "NbInputs"),
            ("25 A fuse", "25 mA fuse", "string_fuse_a"), ("46 C ambient", "46 F ambient", "continuous_output_ambient_c"),
            ("No overload.", "Maximum active power: 39 kW.", "PMaxOUT"),
            ("60 Hz.", "60 Hz. Grid frequency: 50 Hz.", "frequency_hz"),
            ("875 V.", "875 V. Efficiency test voltages 430, 665, 875 V.", "VNomEff1"),
        ):
            with self.subTest(replacement=replacement):
                invalid = SMALL.replace(original, replacement)
                parsed = draft(invalid, "Arc-36K")
                self.assertNotEqual(parsed["status"], "ready")
                self.assertIn(field, parsed["metadata"]["ambiguous_fields"])
                self.assertNotIn(field, parsed["extracted_fields"])
                self.assertNotIn("inferred_total_idc_max_a", parsed["metadata"])
                if field in parsed["missing_required_fields"] or field == "NbInputs":
                    self.assertNotEqual(preview(invalid, "Acme", "Arc-36K").get("stage"), "preview")
                else:
                    self.assertEqual(parsed["status"], "incomplete_citations")
        single = SMALL.replace("three-phase", "single-phase")
        self.assertEqual(draft(single, "Arc-36K")["missing_required_fields"], ["phases"])
        self.assertEqual(preview(single, "Acme", "Arc-36K")["status"], "blocked")

    def test_selected_model_common_caps_and_complete_voltage_group(self):
        first = PROSE.format(power=2, hz=60, trackers=2, amps=72, isc=92, kwp=4)
        second = PROSE.format(power=12, hz=50, trackers=12, amps=420, isc=540, kwp=25)
        text = first + "\n" + second.replace("435, 665, 875 V", "450 V, 665 V, 880 V")
        text += "\nMaximum active power: 12 kW. Grid frequency: 50 Hz."
        parsed = draft(text, "Arc-12K")
        self.assertEqual(parsed["status"], "ready", parsed["physics_issues"])
        cited = {item["field"]: item["value"] for item in parsed["declarations"]}
        self.assertEqual([cited[f"VNomEff{index}"] for index in (1, 2, 3)], [450, 665, 880])
        self.assertEqual((cited["NbMPPT"], cited["IDCMax"], parsed["metadata"]["max_isc_total_a"]), (12, 420, 540))
        self.assertNotIn("inferred_total_idc_max_a", parsed["metadata"])
        self.assertEqual(parsed["metadata"]["derived_fields"]["NbInputs"]["value"], 24)
        missing = text.replace("Nominal AC voltage: 400 V.", "", 1)
        self.assertIn("VOutConv", draft(missing, "Arc-2K")["missing_required_fields"])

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
