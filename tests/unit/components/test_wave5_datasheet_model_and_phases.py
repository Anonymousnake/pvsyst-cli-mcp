"""Wave 5 tests for verbatim single-model binding (BLIND-021) and OND phases extraction (BLIND-024a)."""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from pvsyst_auto.components._ond_text import bindable, extract_ond
from pvsyst_auto.components.builder import _binding_fields, build_sourced_component
from pvsyst_auto.components.datasheet_extract import extract_datasheet_draft
from pvsyst_auto.components.source_binding import bind_source_values
from pvsyst_auto.components.store import ComponentStore

LUBI_PAN = """Lubi Electronics LE24P325 Polycrystalline Silicon Module
Standards: IEC-61215, IEC-61730
Cells: 72 cells
Nominal Power (Pmax): 325 W
Voltage at Max Power (Vmp): 37.2 V
Current at Max Power (Imp): 8.74 A
Open Circuit Voltage (Voc): 45.6 V
Short Circuit Current (Isc): 9.21 A
Maximum System Voltage: 1000 V
Dimensions: 1956 x 992 x 40 mm
Weight: 22.5 kg
Temperature Coefficient of Pmax: -0.41 %/C
Temperature Coefficient of Voc: -0.32 %/C
Temperature Coefficient of Isc: +0.05 %/C
"""

SMA_720CP_OND = """SMA Sunny Central 720CP XT Central Inverter (630 kW site-capped block)
Nominal AC Power: 720 kW
Max AC Output Power: 720 kW
Grid Voltage: 400 V 3-phase
MPPT Voltage Range: 547-820 V
Maximum DC Input Voltage: 1000 V
Number of MPPT: 1 MPPT
DC Inputs: 9 DC inputs
Max DC Input Current (IDCMax): 1350 A
Max Efficiency: 98.6%
Euro Efficiency: 98.4%
"""

PVP260_OND = """PV Powered PVP260kW Central Inverter
Nominal AC Power (Pnom AC): 260 kW
Max AC Output Power: 260 kW
Grid Voltage: 480 V 3-phase
MPPT Voltage Range: 295-500 V
Maximum DC Voltage (VabsMax): 600 V
Number of MPPT: 1 MPPT
DC Inputs: 12 combiner inputs
Max DC Input Current (IDCMax): 900 A
Max Efficiency: 97.0%
CEC / Euro Efficiency: 96.5%
"""

DELTA_M50A_OND = """Delta RPI-M50A String Inverter
Rated AC Power: 50 kW
Max AC Output Power: 55 kW
Grid Voltage: 400 V 3-phase
MPPT Voltage Range: 200-1000 V
Maximum DC Input Voltage: 1100 V
Number of MPPT: 6 MPPT trackers
Max Efficiency: 98.7%
Euro Efficiency: 98.4%
"""

SINGLE_PHASE_OND = """Growatt MIN 5000TL-X Single Phase Inverter
Rated AC Power: 5 kW
Grid Voltage: 230 V 1-phase
MPPT Voltage Range: 80-550 V
Maximum DC Input Voltage: 550 V
Number of MPPT: 2 MPPT trackers
Max Efficiency: 98.4%
Euro Efficiency: 97.5%
"""

SG110CX_OND = """Sungrow SG110CX String Inverter
Rated AC Power: 110 kW
Grid Voltage: 400 V 3-phase
MPPT Voltage Range: 200-1000 V
Maximum DC Input Voltage: 1100 V
Number of MPPT: 9 MPPT trackers
Max Efficiency: 98.7%
Euro Efficiency: 98.5%
"""

TESLA_BTR = """Tesla Megapack 2 XL Battery Energy Storage System
Chemistry: LFP
Nominal Voltage: 1300 V
Nominal Capacity: 3012 Ah
Nominal Energy: 3916 kWh
Internal Resistance: 0.20 mOhm
"""


def _preview(comp_type: str, parsed: dict, **kwargs) -> dict:
    with TemporaryDirectory() as tmp:
        return build_sourced_component(
            ComponentStore(Path(tmp)),
            component_type=comp_type,
            new_name=f"wave5.{comp_type}",
            manufacturer=parsed["manufacturer"],
            model=parsed["model"],
            sources=parsed["sources"],
            declarations=parsed["declarations"],
            dry_run=True,
            verbose=True,
            **kwargs,
        )


class Wave5ModelBindingAndPhasesTests(unittest.TestCase):
    def test_lubi_pan_non_hyphenated_model_binds_exact_and_unblocks_technol(self) -> None:
        parsed = extract_datasheet_draft(
            component_type="PAN",
            datasheet_text=LUBI_PAN,
            manufacturer="Lubi Electronics",
            model="LE24P325",
        )
        self.assertEqual(parsed["status"], "ready", parsed)
        self.assertEqual(parsed["physics_issues"], [])
        self.assertEqual(parsed["missing_required_fields"], [])
        self.assertEqual(parsed["sources"]["datasheet_extract"].get("model"), "LE24P325")

        bound = bind_source_values(
            manufacturer_model="Lubi Electronics LE24P325",
            sources=parsed["sources"],
            declarations=parsed["declarations"],
            field_specs=_binding_fields("PAN"),
            strict_lexer=False,
            component_model="LE24P325",
        )
        self.assertEqual(bound["status"], "ready", bound)
        self.assertEqual(bound["issues"], [])
        self.assertEqual(bound["warnings"], [])

        built = _preview("PAN", parsed)
        self.assertEqual(built["issues"], [], built)
        self.assertEqual(built["stage"], "preview")
        self.assertFalse(any("declares no applicable model" in w["message"] for w in built["warnings"]))
        evidence = built["source_evidence"]
        self.assertEqual(evidence["classification"], "exact_model_reconstruction")
        self.assertEqual(evidence["field_status"]["Technol"], "cited_exact_model")
        self.assertIn("Technol=mtSiPoly", built["diff"])

    def test_sma_sunny_central_multi_word_model_and_phases_bind_cleanly(self) -> None:
        parsed = extract_datasheet_draft(
            component_type="OND",
            datasheet_text=SMA_720CP_OND,
            manufacturer="SMA",
            model="Sunny Central 720CP XT",
        )
        self.assertEqual(parsed["status"], "ready", parsed)
        self.assertEqual(parsed["physics_issues"], [])
        self.assertEqual(parsed["sources"]["datasheet_extract"].get("model"), "Sunny Central 720CP XT")
        decls = {d["field"]: d for d in parsed["declarations"]}
        self.assertEqual(decls["VOutConv"]["value"], 400.0)
        self.assertEqual(decls["VOutConv"]["unit"], "V")
        self.assertEqual(decls["phases"]["value"], 3.0)
        self.assertEqual(decls["phases"]["unit"], "count")
        self.assertEqual(decls["phases"]["source_value_text"], "3")
        self.assertEqual(decls["phases"]["source_unit_text"], "phase")

        bound = bind_source_values(
            manufacturer_model="SMA Sunny Central 720CP XT",
            sources=parsed["sources"],
            declarations=parsed["declarations"],
            field_specs=_binding_fields("OND"),
            strict_lexer=False,
            component_model="Sunny Central 720CP XT",
        )
        self.assertEqual(bound["status"], "ready", bound)
        self.assertEqual(bound["issues"], [])
        self.assertEqual(bound["warnings"], [])

        strict_phases = bind_source_values(
            manufacturer_model="SMA Sunny Central 720CP XT",
            sources=parsed["sources"],
            declarations=[decls["phases"]],
            field_specs=_binding_fields("OND"),
            strict_lexer=True,
            component_model="Sunny Central 720CP XT",
        )
        self.assertEqual(strict_phases["status"], "ready", strict_phases)
        self.assertEqual(strict_phases["warnings"], [])

        built = _preview("OND", parsed)
        self.assertEqual(built["issues"], [], built)
        self.assertNotIn("phases", built["defaulted_fields"])
        self.assertEqual(built["source_evidence"]["classification"], "exact_model_reconstruction")
        self.assertEqual(built["source_evidence"]["field_status"]["phases"], "cited_exact_model")
        self.assertEqual(built["source_evidence"]["field_status"]["VOutConv"], "cited_exact_model")

    def test_pvp260kw_and_delta_rpi_m50a_extract_vout_and_phases(self) -> None:
        cases = [
            ("PV Powered", "PVP260kW", PVP260_OND, 480.0),
            ("Delta", "RPI-M50A", DELTA_M50A_OND, 400.0),
            ("Delta", "Delta RPI-M50A", DELTA_M50A_OND, 400.0),
        ]
        for mfg, model, text, expected_vout in cases:
            with self.subTest(model=model):
                parsed = extract_datasheet_draft(
                    component_type="OND", datasheet_text=text, manufacturer=mfg, model=model,
                )
                self.assertEqual(parsed["status"], "ready", parsed)
                self.assertEqual(parsed["sources"]["datasheet_extract"].get("model"), model)
                decls = {d["field"]: d for d in parsed["declarations"]}
                self.assertEqual(decls["VOutConv"]["value"], expected_vout)
                self.assertEqual(decls["phases"]["value"], 3.0)
                self.assertEqual(decls["phases"]["unit"], "count")
                built = _preview("OND", parsed)
                self.assertEqual(built["issues"], [], built)
                self.assertNotIn("phases", built["defaulted_fields"])
                self.assertEqual(built["source_evidence"]["field_status"]["phases"], "cited_exact_model")

    def test_single_phase_and_phase_variants_bind_cleanly(self) -> None:
        parsed = extract_datasheet_draft(
            component_type="OND",
            datasheet_text=SINGLE_PHASE_OND,
            manufacturer="Growatt",
            model="MIN 5000TL-X",
        )
        self.assertEqual(parsed["status"], "ready", parsed)
        decls = {d["field"]: d for d in parsed["declarations"]}
        self.assertEqual(decls["VOutConv"]["value"], 230.0)
        self.assertEqual(decls["phases"]["value"], 1.0)
        self.assertEqual(decls["phases"]["source_value_text"], "1")
        self.assertEqual(decls["phases"]["source_unit_text"], "phase")
        built = _preview("OND", parsed)
        self.assertEqual(built["issues"], [], built)
        self.assertNotIn("phases", built["defaulted_fields"])
        self.assertIn("MonoTri=Mono", built["diff"])

        for line, expected_vout, expected_phases in [
            ("Grid Voltage: 230 V 1-phase", 230.0, 1.0),
            ("Grid Voltage: 230 V 1 phase", 230.0, 1.0),
            ("Grid Voltage: 400 V 3-Phase", 400.0, 3.0),
            ("Grid Voltage: 480 V 3 phase, 50/60 Hz", 480.0, 3.0),
            ("Grid Voltage: 480 V (3-phase)", 480.0, 3.0),
            ("Grid Voltage: 400 V 3\u2013phase", 400.0, 3.0),
            ("Grid Voltage: 230 V / 400 V, 3-phase", 400.0, 3.0),
        ]:
            with self.subTest(line=line):
                fields, _ = extract_ond(line)
                self.assertEqual(fields["VOutConv"][0], expected_vout)
                self.assertEqual(fields["phases"][0], expected_phases)
                self.assertTrue(bindable(fields["phases"]))

        # Dedicated Phase / Phases rows (both explicit '3-phase' and bare 'Phases: 3')
        for phase_line, expected_tok in [("Phase: 3-phase", "phase"), ("Phases: 3", "")]:
            with self.subTest(phase_line=phase_line):
                text = SMA_720CP_OND.replace("Grid Voltage: 400 V 3-phase", f"{phase_line}\nGrid Voltage: 400 V")
                p = extract_datasheet_draft(
                    component_type="OND", datasheet_text=text, manufacturer="SMA", model="Sunny Central 720CP XT",
                )
                decls = {d["field"]: d for d in p["declarations"]}
                self.assertEqual(decls["VOutConv"]["value"], 400.0)
                self.assertEqual(decls["phases"]["value"], 3.0)
                self.assertEqual(decls["phases"]["source_unit_text"], expected_tok)
                self.assertEqual(_preview("OND", p)["issues"], [])

    def test_btr_non_hyphenated_multi_word_model_binds(self) -> None:
        parsed = extract_datasheet_draft(
            component_type="BTR",
            datasheet_text=TESLA_BTR,
            manufacturer="Tesla",
            model="Megapack 2 XL",
        )
        self.assertEqual(parsed["status"], "ready", parsed)
        self.assertEqual(parsed["sources"]["datasheet_extract"].get("model"), "Megapack 2 XL")
        bound = bind_source_values(
            manufacturer_model="Tesla Megapack 2 XL",
            sources=parsed["sources"],
            declarations=parsed["declarations"],
            field_specs=_binding_fields("BTR"),
            strict_lexer=False,
            component_model="Megapack 2 XL",
        )
        self.assertEqual(bound["status"], "ready", bound)
        self.assertEqual(bound["warnings"], [])

    def test_multi_column_ond_phase_selection_and_ambiguity(self) -> None:
        table = (
            "Model | SG5K | SG10K\n"
            "Rated AC Power | 5 kW | 10 kW\n"
            "Grid Voltage | 230 V 1-phase | 400 V 3-phase\n"
        )
        f5, _ = extract_ond(table, "SG5K")
        self.assertEqual((f5["VOutConv"][0], f5["phases"][0]), (230.0, 1.0))
        f10, _ = extract_ond(table, "SG10K")
        self.assertEqual((f10["VOutConv"][0], f10["phases"][0]), (400.0, 3.0))
        f_none, meta_none = extract_ond(table)
        self.assertNotIn("phases", f_none)
        self.assertIn("phases", meta_none["ambiguous_fields"])

    def test_negative_no_fabricated_model_and_genuine_mismatch_preserved(self) -> None:
        for ctype, text in (("PAN", LUBI_PAN), ("OND", SMA_720CP_OND), ("BTR", TESLA_BTR)):
            with self.subTest(ctype=ctype):
                parsed = extract_datasheet_draft(
                    component_type=ctype, datasheet_text=text, model="WrongModel 999",
                )
                self.assertNotIn("model", parsed["sources"]["datasheet_extract"])

        # Partial prefix must NOT bind as exact model
        partial_pan = extract_datasheet_draft(component_type="PAN", datasheet_text=LUBI_PAN, model="LE24P32")
        self.assertNotIn("model", partial_pan["sources"]["datasheet_extract"])

        # Genuine OND mismatch: SG110CX datasheet vs requested SG50CX
        mismatch_ond = extract_datasheet_draft(
            component_type="OND", datasheet_text=SG110CX_OND, manufacturer="Sungrow", model="SG50CX",
        )
        self.assertEqual(mismatch_ond["status"], "needs_review")
        self.assertTrue(any("does not match" in msg for msg in mismatch_ond["physics_issues"]))
        self.assertEqual(mismatch_ond["sources"]["datasheet_extract"].get("model"), "SG110CX")

        # Genuine PAN mismatch when Model: header declares a different model
        pan_with_header = "Lubi Electronics\nModel: LE24P325\n" + "\n".join(LUBI_PAN.splitlines()[1:])
        mismatch_pan = extract_datasheet_draft(
            component_type="PAN", datasheet_text=pan_with_header, manufacturer="Lubi Electronics", model="LE24P330",
        )
        self.assertEqual(mismatch_pan["status"], "needs_review")
        self.assertTrue(any("does not match" in msg for msg in mismatch_pan["physics_issues"]))
        self.assertEqual(mismatch_pan["sources"]["datasheet_extract"].get("model"), "LE24P325")

    def test_negative_ambiguous_or_non_literal_phases_never_fabricated(self) -> None:
        for text in (
            "Grid Voltage: 230 V 1-phase / 400 V 3-phase",
            "AC Output: 1-phase / 3-phase",
            "Grid Voltage: 230 V 1-phase\nConnection: three-phase",
            "Model: SG110CX\nGrid Voltage: 400 V 3-phase\nNote: 1-phase variant also available",
        ):
            with self.subTest(text=text):
                fields, meta = extract_ond(text)
                self.assertNotIn("phases", fields)
                self.assertIn("phases", meta["ambiguous_fields"])

        # Word-only / wiring-only phase descriptions must not fabricate a literal numeric declaration
        for line, expected_inferred in [
            ("Grid Voltage: 480 V three-phase", 3),
            ("Grid Voltage: 230 V single-phase", 1),
            ("Grid Voltage: 400 V 3P+N+PE", 3),
            ("Grid Voltage: 400 V 3/N/PE", 3),
        ]:
            with self.subTest(line=line):
                fields, meta = extract_ond(line)
                self.assertNotIn("phases", fields)
                self.assertEqual(meta.get("inferred_phases"), expected_inferred)

    def test_source_binding_phase_boundary_hygiene(self) -> None:
        def _bind(text: str, excerpt: str, raw: str, token: str, strict: bool = True) -> dict:
            return bind_source_values(
                manufacturer_model="SMA Sunny Central 720CP XT",
                component_model="Sunny Central 720CP XT",
                sources={"s": {
                    "kind": "manufacturer",
                    "title": "Datasheet",
                    "locator": "p1",
                    "model": "Sunny Central 720CP XT",
                    "text": "Sunny Central 720CP XT " + text,
                }},
                declarations=[{
                    "field": "phases",
                    "value": float(raw),
                    "unit": "count",
                    "source_id": "s",
                    "excerpt": excerpt,
                    "source_value_text": raw,
                    "source_unit_text": token,
                }],
                field_specs={"phases": (("count",), ("scalar", "phases"))},
                strict_lexer=strict,
            )

        for good in ("Grid Voltage: 480 V 3-phase", "Grid Voltage: 480 V 3 phase", "Grid Voltage: 230 V 1-phase",
                     "Grid Voltage: 230 V 1 phase", "Grid Voltage: 400 V 3\u2013phase"):
            val = "1" if "1" in good else "3"
            res = _bind(good, good, val, "phase", strict=True)
            self.assertEqual(res["status"], "ready", (good, res))

        for bad_text, excerpt, raw, token in [
            ("Grid Voltage: 480 V -3-phase", "Grid Voltage: 480 V -3-phase", "3", "phase"),
            ("Grid Voltage: 480 V 13-phase", "Grid Voltage: 480 V 13-phase", "3", "phase"),
            ("Grid Voltage: 480 V 3-phaser", "Grid Voltage: 480 V 3-phase", "3", "phase"),
            ("Power: 3-kW", "Power: 3-kW", "3", "kW"),
            ("Power: 3 kW Rated: 10", "Power: 3", "3", ""),
            ("Dimensions: 3 x 10 mm Weight: 5 kg", "Dimensions: 3", "3", ""),
        ]:
            with self.subTest(bad_text=bad_text):
                res = _bind(bad_text, excerpt, raw, token, strict=True)
                self.assertEqual(res["status"], "blocked", (bad_text, res))


if __name__ == "__main__":
    unittest.main()
