"""Structured rating evidence must stay with its exact equipment identity and basis."""
import hashlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from pvsyst_auto.workflows._design_facts_extract import _Block, _PdfPage, _records, _table_records
from pvsyst_auto.workflows._house_sources import resolve_house_design_sources
from pvsyst_auto.workflows._input_resolution import resolve_project_inputs


_MODULE = """Condition,Quantity,Unit,Orchid QP-612,Orchid QP-618
NMOT,Front peak,W,471,478
STC front,Front peak,W,612,618
STC rear gain,Open circuit,V,63,64
STC front,Open circuit,V,51.1,51.7
STC front,Vmp,V,43.2,43.8
STC front,Isc,A,15.7,15.8
STC front,Imp,A,14.2,14.1
"""
_CONVERTER = """Section,Duty,Unit,Elm YR-42,Elm YR-49,Basis
Output,Maximum apparent,kVA,53,55,converter
Input,Operating ceiling,A,13,15,per input
Input,Short circuit ceiling,A,22,23,per connector
Input,Absolute ceiling,V DC,1050,1120,all ports
Input,Operating ceiling,A,26,30,per MPPT
Input,Short circuit ceiling,A,44,46,per MPPT
Output,Nominal active,kW,42,49,rated nameplate
Output,Maximum active,kW,47,52,unity PF
"""
_LONG_HEADER = "item,manufacturer,model,field,value,unit,notes\n"
_REGISTER = _LONG_HEADER + """module,Birch,HL-391,Maximum power (Pmax/W),391,W,STC
module,Birch,HL-391,Open-circuit voltage (Voc/V),41.9,V,STC
module,Birch,HL-391,Short circuit current (Isc/A),12.3,A,STC
inverter,Birch,HL-391,Nominal AC Active Power,18500,W,AC
module,Birch,HL-391,Maximum power (Pmax/W),302,W,NMOT
rack,Forge,F-2,Tilt angle,29,deg,optional
module,Birch,HL-391,Total modules,245,,stock
note,Birch,HL-391,Rated AC power,105,kW,alternative
"""


class EquipmentTableTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.store = SimpleNamespace(workspace=Path(workspace.name))
        self.path = self.store.workspace / "UserData" / "ratings.csv"
        self.path.parent.mkdir()

    def reports(self, body, equipment=None, **choices):
        self.path.write_bytes(body.encode())
        entry = {"id": "sheet", "kind": "datasheet", "path": "UserData/ratings.csv"}
        if equipment:
            entry["equipment"] = equipment
        results = []
        for resolve in (resolve_project_inputs, resolve_house_design_sources):
            with self.subTest(workflow=resolve.__name__):
                config = {"sources": [entry], "inspect_only": True, **choices}
                _, report = resolve(self.store, {"design_sources": config})
                facts = {fact["id"]: fact for fact in report["facts"]}
                resolved = {field: facts[ref] for field, ref in report["resolved"].items()}
                self.assertNotIn("_model_selectors", str(report))
                results.append((report, resolved))
        return results

    def assert_bound(self, body, resolved, expected):
        self.assertEqual({field: fact["value"] for field, fact in resolved.items()}, expected)
        for field, fact in resolved.items():
            role = field.split(".")[0]
            self.assertEqual(fact["scope"]["equipment"], role)
            self.assertEqual(fact["scope"]["model"], expected[role + ".model"])
            source = fact["source"]
            self.assertEqual(source["sha256"], hashlib.sha256(body.encode()).hexdigest())
            self.assertEqual(source["source_id"], "sheet")
            self.assertGreater(source["line"], 0)
            self.assertIn(source["column"], body.splitlines()[0].split(","))
            self.assertTrue(source["original_label"])

    def test_only_selected_front_stc_column_binds_all_five_ratings(self):
        for report, resolved in self.reports(_MODULE, "module", module_model="QP-618"):
            self.assertFalse(report["issues"], report["issues"])
            self.assert_bound(_MODULE, resolved, {
                "module.model": "QP-618", "module.pnom_wp": 618, "module.voc_v": 51.7,
                "module.vmp_v": 43.8, "module.isc_a": 15.8, "module.imp_a": 14.1,
            })
            for fact in resolved.values():
                self.assertEqual(fact["source"]["column"], "Orchid QP-618")
            self.assertEqual(resolved["module.model"]["source"]["line"], 1)
            self.assertEqual(resolved["module.pnom_wp"]["source"]["line"], 3)
            self.assertEqual(resolved["module.voc_v"]["source"]["condition"], "STC front")
            self.assertEqual(resolved["module.voc_v"]["source"]["original_label"], "Open circuit")
            self.assertEqual(len(report["facts"]), 6)

    def test_unselected_inexact_or_duplicate_candidates_are_blocked(self):
        for body, model in (
            (_MODULE, None), (_MODULE, "QP-61"), (_MODULE, "QP-618X"), (_MODULE, "618"),
            (_MODULE.replace("Orchid QP-618", "Orchid Plus QP-618"), "QP-618"),
            (_MODULE.replace("Orchid QP-618", "QP-20 QP-618"), "QP-618"),
            (_MODULE.replace("Orchid QP-612", "QP-618"), "QP-618"),
            (_MODULE.replace("Orchid QP-612", "Elm QP-618"), "QP-618"),
            (_MODULE.replace("Orchid QP-612", "orchid qp-618"), None),
        ):
            with self.subTest(header=body.splitlines()[0], model=model):
                for report, resolved in self.reports(body, "module", module_model=model):
                    self.assertTrue(report["issues"])
                    self.assertFalse(resolved)
                    self.assertTrue(any(question["field"] == "module.model" for question in report["questions"]))
                    self.assertFalse(any(field.startswith("module.") for field in report["applied"]))

    def test_full_heading_is_exact_and_empty_cell_never_borrows_another_bin(self):
        body = _MODULE.replace("612,618", "612,")
        for report, resolved in self.reports(body, "module", module_model="Orchid QP-618"):
            self.assertEqual(resolved["module.model"]["value"], "Orchid QP-618")
            self.assertNotIn("module.pnom_wp", resolved)
            self.assertIn("module.pnom_wp", {question["field"] for question in report["questions"]})

    def test_no_front_nameplate_means_a_question_not_a_rear_or_nmot_rating(self):
        body = _MODULE.replace("STC front,Front peak", "Rear gain,Front peak")
        for report, resolved in self.reports(body, "module", module_model="QP-612"):
            self.assertNotIn("module.pnom_wp", resolved)
            self.assertIn("module.pnom_wp", {question["field"] for question in report["questions"]})
            self.assertEqual(resolved["module.voc_v"]["value"], 51.1)

    def test_inverter_duty_and_basis_are_joint_requirements(self):
        for report, resolved in self.reports(_CONVERTER, "inverter", inverter_model="YR-42"):
            self.assertFalse(report["issues"], report["issues"])
            self.assert_bound(_CONVERTER, resolved, {
                "inverter.model": "YR-42", "inverter.nominal_ac_kw": 42, "inverter.max_ac_kw": 47,
                "inverter.max_dc_voltage_v": 1050, "inverter.mppt_max_operating_current_a": 26,
                "inverter.mppt_max_short_circuit_current_a": 44,
            })
            self.assertEqual(resolved["inverter.max_dc_voltage_v"]["source"]["unit"], "V DC")
            source = resolved["inverter.mppt_max_operating_current_a"]["source"]
            self.assertEqual((source["line"], source["section"], source["basis"]), (6, "Input", "per MPPT"))
            self.assertEqual(len(report["facts"]), 6)

    def test_wrong_sections_and_non_mppt_bases_do_not_supply_current(self):
        body = _CONVERTER.replace("per MPPT", "per input").replace("Output,Maximum active", "Input,Maximum active")
        for report, resolved in self.reports(body, "inverter", inverter_model="YR-49"):
            self.assertFalse(report["issues"], report["issues"])
            self.assertEqual(set(resolved), {"inverter.model", "inverter.max_dc_voltage_v", "inverter.nominal_ac_kw"})

    def test_basis_cannot_be_selected_and_wide_role_cannot_be_overridden(self):
        for equipment, choices in (("inverter", {"inverter_model": "Basis"}), ("module", {})):
            for report, resolved in self.reports(_CONVERTER, equipment, **choices):
                self.assertTrue(report["issues"])
                self.assertFalse(resolved)

    def test_no_apparent_power_ranges_or_malformed_headers(self):
        for body in (
            _CONVERTER.replace("kW,42", "kVA,42"), _CONVERTER.replace("1050", "300-1050"),
            _CONVERTER.replace("Elm YR-49", ""), _CONVERTER.replace(",Basis", ",Details"),
            _CONVERTER.replace("13,15", "13"), _CONVERTER.replace("53,55", "53,55,57"),
        ):
            with self.subTest(body=body):
                for report, resolved in self.reports(body, "inverter", inverter_model="YR-42"):
                    self.assertTrue(report["issues"])
                    self.assertFalse({"inverter.nominal_ac_kw", "inverter.max_dc_voltage_v"} <= resolved.keys())

    def test_long_roles_share_model_text_but_not_electrical_ratings(self):
        for report, resolved in self.reports(_REGISTER, module_model="HL-391", inverter_model="HL-391"):
            self.assertFalse(report["issues"], report["issues"])
            self.assert_bound(_REGISTER, resolved, {
                "module.model": "HL-391", "module.manufacturer": "Birch", "module.pnom_wp": 391,
                "module.voc_v": 41.9, "module.isc_a": 12.3, "inverter.model": "HL-391",
                "inverter.manufacturer": "Birch", "inverter.nominal_ac_kw": 18.5,
            })
            self.assertEqual(resolved["module.model"]["source"]["column"], "model")
            self.assertEqual(resolved["inverter.model"]["source"]["line"], 5)
            self.assertEqual(resolved["module.voc_v"]["source"]["original_label"], "Open-circuit voltage (Voc/V)")
            self.assertEqual(resolved["module.pnom_wp"]["source"]["condition"], "STC")
            nominal = resolved["inverter.nominal_ac_kw"]
            self.assertEqual((nominal["raw_value"], nominal["raw_unit"], nominal["unit"]), ("18500", "W", "kW"))
            self.assertEqual(nominal["source"]["column"], "value")
            self.assertNotIn("tilt", report["applied"])

    def test_long_conflicts_are_not_resolved_by_row_order_or_source_selection(self):
        body = _REGISTER + "module,Birch,HL-391,Pmax,392,W,STC\n"
        for report, resolved in self.reports(body, select_sources={"module.pnom_wp": "sheet"}):
            self.assertNotIn("module.pnom_wp", resolved)
            self.assertEqual([conflict["field"] for conflict in report["conflicts"]], ["module.pnom_wp"])
            self.assertTrue(report["issues"])

    def test_long_unselected_nameplate_is_not_a_substitute_for_the_selected_model(self):
        body = (_LONG_HEADER + "module,Oak,W-202,Pmax,202,W,STC\n"
                "module,Oak,W-207,Voc,31.2,V,STC\n"
                "inverter,Maple,MX-6,Nominal AC active power,6200,W,AC\n")
        for report, resolved in self.reports(body, module_model="W-207", inverter_model="MX-6"):
            self.assertFalse(report["issues"], report["issues"])
            self.assertEqual(resolved["module.model"]["value"], "W-207")
            self.assertEqual(resolved["inverter.model"]["value"], "MX-6")
            self.assertEqual(resolved["module.voc_v"]["value"], 31.2)
            self.assertNotIn("module.pnom_wp", resolved)
            self.assertIn("module.pnom_wp", {question["field"] for question in report["questions"]})

    def test_long_bad_units_symbols_models_and_declared_roles_stop(self):
        for body, role in (
            (_REGISTER.replace("Pmax/W", "Pmax/kW"), None), (_REGISTER.replace("Voc/V", "Isc/V"), None),
            (_REGISTER.replace("391,W,STC", "391 kW,W,STC"), None), (_REGISTER, "inverter"),
            (_REGISTER.replace("HL-391,Maximum", ",Maximum"), None),
            (_REGISTER.replace("Nominal AC Active Power", "Voc"), None),
        ):
            with self.subTest(body=body, role=role):
                for report, _ in self.reports(body, role):
                    self.assertTrue(report["issues"])

    def test_long_group_selection_keeps_role_and_model_local(self):
        body = (_LONG_HEADER.rstrip() + ",group\n"
                "module,Oak,TP-8,Voltage at maximum power (Vmp/V),33,V,STC,West\n"
                "module,Oak,TP-8,Voltage at maximum power (Vmp/V),34,V,STC,East\n"
                "module,Oak,TP-8,Current at maximum power (Imp/A),9,A,STC,East\n")
        for report, resolved in self.reports(body, group="East"):
            self.assertFalse(report["issues"], report["issues"])
            self.assertEqual(resolved["module.vmp_v"]["value"], 34)
            self.assertEqual(resolved["module.imp_a"]["value"], 9)
            self.assertTrue(all(fact["scope"]["group"] == "East" for fact in resolved.values()))

    def test_pipe_table_keeps_its_header_location_and_does_not_persist_between_calls(self):
        text = ("| Section | Duty | Unit | Pine L-17 | Basis |\n"
                "| --- | --- | --- | --- | --- |\n"
                "| Output | Nominal active | W | 17000 | nameplate |")
        source = {"id": "card", "kind": "datasheet", "equipment": "inverter", "text": text}
        for resolve in (resolve_project_inputs, resolve_house_design_sources):
            with self.subTest(workflow=resolve.__name__):
                config = {"sources": [source], "inspect_only": True, "inverter_model": "L-17"}
                _, report = resolve(self.store, {"design_sources": config})
                self.assertFalse(report["issues"], report["issues"])
                facts = {fact["field"]: fact for fact in report["facts"]}
                self.assertEqual(facts["inverter.model"]["source"]["column"], "Pine L-17")
                self.assertEqual(facts["inverter.nominal_ac_kw"]["source"]["line"], 3)
                self.assertEqual(facts["inverter.nominal_ac_kw"]["value"], 17)
                request, next_report = resolve(self.store, {})
                self.assertNotIn("inverter", request)
                self.assertFalse(next_report)

    def test_generic_item_schedule_retains_quantity_scope_without_role_inference(self):
        rows = [(1, ["item", "row_id", "module_count"]), (2, ["module", "Rack-7", "16"])]
        records = list(_table_records(rows, {}, _Block("")))
        count = next(record for record in records if record.label == "module_count")
        self.assertEqual(count.quantity_scope, (("row_id", "Rack-7"),))
        self.assertIsNone(count.equipment)

    def test_equipment_records_still_obey_source_limits(self):
        body = "Condition,Quantity,Unit,BT-7\n" + "STC front,Voc,V,37\n" * 6001
        for report, resolved in self.reports(body, "module"):
            self.assertFalse(resolved)
            self.assertTrue(any("6,000-record" in issue["message"] for issue in report["issues"]))

    def test_blank_and_non_front_conditions_do_not_fill_gaps(self):
        body = ("Condition,Quantity,Unit,ZH-33\n"
                ",Front peak,W,330\nNOCT,Voc,V,38\nSTC rear,Imp,A,5\n"
                "STC + 10% gain,Isc,A,12\nSTC front,Vmp,V,31\n")
        for report, resolved in self.reports(body, "module"):
            self.assertFalse(report["issues"], report["issues"])
            self.assertEqual(set(resolved), {"module.model", "module.vmp_v"})

    def test_inverter_duplicate_suffix_and_non_model_columns_cannot_select_ratings(self):
        for other, selector in (("Elm YR-42B", "YR-42C"), ("elm  yr-42", "YR-42"),
                                ("Maple YR-42", "YR-42"), ("Notes", "Notes"), ("Notes (W)", "Notes (W)")):
            with self.subTest(other=other, selector=selector):
                body = _CONVERTER.replace("Elm YR-49", other)
                for report, resolved in self.reports(body, "inverter", inverter_model=selector):
                    self.assertTrue(report["issues"])
                    self.assertFalse(resolved)
                    self.assertIn("inverter.model", {item["field"] for item in report["questions"]})

    def test_wrong_width_in_even_an_ignored_row_blocks_the_whole_table(self):
        for body in (_REGISTER.replace("29,deg,optional", "29,deg"),
                     _MODULE.replace("471,478", "471,478,502"),
                     _CONVERTER.replace("53,55,converter", "53,55")):
            with self.subTest(header=body.splitlines()[0]):
                for report, resolved in self.reports(body):
                    self.assertTrue(any("width" in issue["message"] for issue in report["issues"]))
                    self.assertFalse(resolved)

    def test_normalization_cannot_hide_a_multiline_model_or_oversized_heading(self):
        for heading in ('"Orchid\nQP-618"', "Orchid" + " " * 160 + "QP-618"):
            for report, resolved in self.reports(_MODULE.replace("Orchid QP-618", heading), "module", module_model="QP-618"):
                self.assertTrue(report["issues"])
                self.assertFalse(resolved)
        body = _LONG_HEADER + 'module,Pine,"VR\n20",Voc,37,V,STC\n'
        for report, resolved in self.reports(body):
            self.assertTrue(report["issues"])
            self.assertFalse(resolved)

    def test_structured_conditions_and_bases_cannot_be_repaired_by_notes(self):
        body = ("item,manufacturer,model,field,value,unit,condition,basis,notes\n"
                "module,Willow,P-9,Pmax,340,W,,STC,STC\n"
                "module,Willow,P-9,Voc,45,V,NMOT,STC,STC\n"
                "module,Willow,P-9,Imp,9,A,STC,STC,backside gain\n"
                "module,Willow,P-9,Vmp,33,V,STC,STC,see revision B\n"
                "inverter,Cedar,K-7,Max operating current per MPPT,14,A,DC,per input,per MPPT\n"
                "inverter,Cedar,K-7,Nominal AC Active Power,7100,W,AC,per dc input,AC\n"
                "inverter,Cedar,K-7,Maximum AC power,7700,W,AC,unity PF,refer to schedule\n")
        for report, resolved in self.reports(body):
            self.assertFalse(report["issues"], report["issues"])
            self.assertEqual({key for key in resolved if not key.endswith((".model", ".manufacturer"))},
                             {"module.vmp_v", "inverter.max_ac_kw"})

    def test_notes_and_unrelated_columns_are_never_interpreted_as_values(self):
        body = (_LONG_HEADER.rstrip() + ",tilt,module_count\n"
                "module,Larch,C-8,Voc,38,V,Total modules: 77,22,17\n"
                "rack,Larch,C-8,Tilt,23,deg,STC,23,99\n"
                "note,Larch,C-8,Pmax,300,W,STC,20,12\n")
        for report, resolved in self.reports(body):
            self.assertFalse(report["issues"], report["issues"])
            self.assertEqual(set(resolved), {"module.model", "module.manufacturer", "module.voc_v"})
            self.assertNotIn("condition", resolved["module.voc_v"]["source"])

    def test_ambiguous_symbols_unit_scales_and_duplicate_unit_headers_stop(self):
        for row in ("module,Pine,R-2,Maximum power (Pmax/),320,W,STC",
                    "module,Pine,R-2,Voc (/V),37,V,STC",
                    "inverter,Pine,R-2,Nominal AC Active Power,20,mW,AC",
                    "inverter,Pine,R-2,Nominal AC Active Power (mW),20,MW,AC",
                    "inverter,Pine,R-2,Nominal AC Active Power,20 mW,MW,AC"):
            with self.subTest(row=row):
                for report, resolved in self.reports(_LONG_HEADER + row):
                    self.assertTrue(report["issues"])
                    self.assertFalse({"module.pnom_wp", "module.voc_v", "inverter.nominal_ac_kw"} & resolved.keys())
        body = _LONG_HEADER.rstrip() + ",unit [V]\nmodule,Pine,R-2,Voc,37,V,STC,A\n"
        for report, resolved in self.reports(body):
            self.assertTrue(report["issues"])
            self.assertFalse(resolved)

    def test_conflicting_identity_cannot_pool_two_manufacturers_ratings(self):
        body = (_LONG_HEADER + "module,Alder,U-6,Pmax,360,W,STC\n"
                "module,Willow,U-6,Voc,47,V,STC\n")
        for report, resolved in self.reports(body, module_model="U-6"):
            self.assertTrue(report["issues"])
            self.assertFalse({"module.pnom_wp", "module.voc_v"} & resolved.keys())
            self.assertEqual([item["field"] for item in report["conflicts"]], ["module.manufacturer"])
            makers = [fact for fact in report["facts"] if fact["field"] == "module.manufacturer"]
            self.assertEqual([(fact["value"], fact["source"]["line"]) for fact in makers],
                             [("Alder", 2), ("Willow", 3)])
        body += "module,Oak,UX-7,Pmax,375,W,STC\n"
        for report, resolved in self.reports(body, module_model="UX-7"):
            self.assertFalse(report["issues"], report["issues"])
            self.assertEqual(resolved["module.pnom_wp"]["value"], 375)
        for role_header in ("equipment", "role"):
            body = _LONG_HEADER.rstrip() + f",{role_header}\nmodule,Alder,U-6,Voc,47,V,STC,inverter\n"
            for report, resolved in self.reports(body):
                self.assertTrue(report["issues"])
                self.assertFalse(resolved)

    def test_repeated_dc_unit_and_megawatts_keep_their_published_scale(self):
        body = ("Section,Duty,Unit,CX-65,Basis\n"
                "Input,Absolute ceiling,V DC,1060 V DC,all inputs\n"
                "Output,Nominal active,MW,0.65,rated\n")
        for report, resolved in self.reports(body, "inverter"):
            self.assertFalse(report["issues"], report["issues"])
            self.assertEqual(resolved["inverter.nominal_ac_kw"]["value"], 650)
            self.assertEqual(resolved["inverter.max_dc_voltage_v"]["value"], 1060)
            self.assertEqual(resolved["inverter.max_dc_voltage_v"]["source"]["unit"], "V DC")

    def test_pdf_text_projection_rejects_condition_in_unselected_model_cells(self):
        text = ("| Condition | Quantity | Unit | UA-91 | UA-95 |\n"
                "| STC front | Voc | V | 41 | 43 |\n"
                "| STC front | Front peak | W | 391 | NMOT |\nTilt: 11 deg")
        page = _PdfPage(text, page=2, line_numbers=[10, 11, 12, 13])
        source = {"id": "print", "equipment": "module", "_model_selectors": {"module": "UA-91"}}
        report = {"warnings": [], "questions": [], "issues": []}
        records = list(_records(page, source, "pdf", report))
        self.assertEqual([(record.label, record.line) for record in records], [("Tilt", 13)])
        self.assertEqual(len(report["warnings"]), 1)
        self.assertIn("line 12", report["warnings"][0]["message"])

    def test_original_pdf_matrix_guard_still_skips_only_the_ambiguous_section(self):
        text = ("| Parameter | STC | NOCT |\n| Voc | 41 V | 35 V |\n"
                "| Parameter | T-11 | T-13 |\n| Voc | 40 V | 43 V |")
        page = _PdfPage(text, page=4, line_numbers=[21, 22, 23, 24])
        report = {"warnings": [], "questions": [], "issues": []}
        records = list(_records(page, {"id": "list", "equipment": "module"}, "pdf", report))
        self.assertEqual([(record.column, record.value, record.line) for record in records],
                         [("T-11", "40 V", 24), ("T-13", "43 V", 24)])
        self.assertEqual(len(report["warnings"]), 1)
        self.assertIn("page 4, line 21", report["warnings"][0]["message"])
