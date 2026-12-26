"""Original table coordinates and exact model scopes survive equipment intake."""
import hashlib
import tempfile
import unittest
from pathlib import Path

from pvsyst_auto.workflows.design_facts import _collect, resolve_design_facts


class CatalogTests(unittest.TestCase):
    def resolve(self, *documents, **selectors):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "UserData").mkdir()
            sources = []
            for index, (extension, text) in enumerate(documents):
                path = f"UserData/other-{index}.{extension}"
                (root / path).write_bytes(text.encode())
                sources.append({"id": f"doc{index}", "kind": "datasheet", "path": path, "revision": "issue B"})
            _, report = resolve_design_facts(root, {"design_sources": {"sources": sources, **selectors}})
        facts = {item["id"]: item for item in report["facts"]}
        return report, {field: facts[ref] for field, ref in report["resolved"].items()}

    def test_transpose_never_selects_a_suffix_or_a_unit_column(self):
        table = "Property;Unit;LX80;LX80-2B\nNameplate;W;380;415\nOpen circuit;V;39;44.1\n"
        report, facts = self.resolve(("csv", table))
        self.assertNotIn("module.model", facts)
        options = {item["model"]: item for item in report["equipment_options"]}
        self.assertEqual(set(options), {"LX80", "LX80-2B"})
        rating = options["LX80-2B"]["ratings"]["module.voc_v"]
        self.assertEqual((rating["value"], rating["unit"]), (44.1, "V"))
        source = rating["source"]
        self.assertEqual((source["line"], source["column"], source["unit"]), (3, "LX80-2B", "V"))
        self.assertEqual((source["source_id"], source["revision"]), ("doc0", "issue B"))
        self.assertEqual(source["sha256"], hashlib.sha256(table.encode()).hexdigest())
        report, facts = self.resolve(("csv", table), module_model="LX80-2B")
        self.assertFalse(report["issues"], report["issues"])
        self.assertEqual(facts["module.voc_v"]["value"], 44.1)
        self.assertEqual(facts["module.voc_v"]["scope"]["model"], "LX80-2B")
        self.assertEqual(facts["module.voc_v"]["source"]["column"], "LX80-2B")
        self.assertEqual([item["model"] for item in report["equipment_options"]], ["LX80"])

    def test_multi_section_reordered_codes_with_compound_limits(self):
        text = """Published data
Type     kW rated/max    kVA max    MPPT x ports
XX-2A    22/23           24         3 x 2
XX-2B    24/25           26         4 x 2

Type     running MPPT V    wake W DC    DC absolute V
XX-2B    320-880           145          1080
XX-2A    290-810           125          1020

DC input amperes, continuous / permissible short-circuit
Type     socket      tracker     complete unit
XX-2A    10 / 15     20 / 30     60 / 90
XX-2B    12 / 18     24 / 36     96 / 144
"""
        report, facts = self.resolve(("txt", text), inverter_model="XX-2B")
        self.assertFalse(report["issues"], report["issues"])
        for key, value in {"nominal_ac_kw": 24, "max_ac_kw": 25, "max_apparent_kva": 26,
                           "mppt_count": 4, "ports_per_mppt": 2, "mppt_min_v": 320, "mppt_max_v": 880,
                           "start_power_w": 145, "max_dc_voltage_v": 1080,
                           "mppt_max_operating_current_a": 24, "mppt_max_short_circuit_current_a": 36}.items():
            self.assertEqual(facts["inverter." + key]["value"], value, key)
        source = facts["inverter.start_power_w"]["source"]
        self.assertEqual((source["line"], source["column"]), (7, "wake W DC"))

    def test_fixed_width_status_and_curve_do_not_imply_selection(self):
        text = """Range catalogue   Small family      PX-11          PX-11S
Status                              delivered      stock only
AC rated = maximum active, kW        11             12
MPPT range, V                       240-790        260-810
Net efficiency, % at nominal DC:
   4% rated AC load                  89.1           90.2
  12%                               94.5           93.9
"""
        report, facts = self.resolve(("txt", text))
        self.assertNotIn("inverter.model", facts)
        options = {item["model"]: item for item in report["equipment_options"]}
        self.assertEqual(options["PX-11"]["status"], "delivered")
        self.assertEqual(options["PX-11S"]["status"], "stock only")
        self.assertEqual(options["PX-11S"]["ratings"]["inverter.efficiency_at_4_pct"]["value"], 90.2)
        report, facts = self.resolve(("txt", text), inverter_model="PX-11")
        self.assertEqual(facts["inverter.efficiency_at_12_pct"]["value"], 94.5)
        self.assertEqual(facts["inverter.max_ac_kw"]["value"], 11)

    def test_join_curve_points_by_model_not_position_or_filename(self):
        main = "Model,AC_cont_kW,AC_max_kVA,MPPTs,Wake_DC_W\nBX-7,7,9,2,75\nBX-7X,8,11,3,85\n"
        curve = "Model,DC_load_pct,Net_efficiency_pct\nBX-7X,3,89.4\nBX-7,3,83.1\nBX-7X,99,97.7\n"
        report, facts = self.resolve(("csv", main), ("csv", curve), inverter_model="BX-7X")
        self.assertFalse(report["issues"], report["issues"])
        self.assertNotIn("inverter.max_ac_kw", facts)
        self.assertEqual(facts["inverter.nominal_ac_kw"]["value"], 8)
        self.assertEqual(facts["inverter.max_apparent_kva"]["value"], 11)
        self.assertEqual(facts["inverter.efficiency_at_3_pct"]["value"], 89.4)
        self.assertEqual(facts["inverter.efficiency_at_99_pct"]["source"]["source_id"], "doc1")
        self.assertFalse(any(item["field"] == "inverter.nominal_ac_kw" for item in report["questions"]))

    def test_missing_and_conflicting_options_never_use_a_neighbour(self):
        body = "Grade,Status,Pmax_W,Voc_V\nMX70,OPEN,370,\nMX70-S,OPEN,385,43.5\n"
        other = "Grade\tPmax_W\tIsc_A\nMX70\t375\t11.3\n"
        report, facts = self.resolve(("csv", body), ("txt", other), module_model="MX70")
        self.assertNotIn("module.pnom_wp", facts)
        self.assertNotIn("module.voc_v", facts)
        self.assertIn("module.pnom_wp", {item["field"] for item in report["conflicts"]})
        self.assertEqual(facts["module.isc_a"]["value"], 11.3)
        report, facts = self.resolve(("csv", body), module_model="MX7")
        self.assertNotIn("module.model", facts)
        self.assertTrue(report["issues"])

    def test_bad_alignment_or_unit_cannot_become_a_rating(self):
        for body in ("Property,Unit,TY-1,TY-2\nNameplate,W,385\n",
                     "Property,Unit,TY-1,TY-1\nNameplate,W,385,390\n",
                     "Property,Unit,TY-1,TY-2\nNameplate,kVA,385,390\n"):
            with self.subTest(body=body):
                report, facts = self.resolve(("csv", body), module_model="TY-1")
                self.assertTrue(report["issues"])
                self.assertNotIn("module.pnom_wp", facts)

    def test_unscaled_efficiency_needs_its_separate_definition(self):
        sheet = "Type,Rated_kW,eta07,eta90\nAZ-2,32,93.4,97.8\nAZ-3,33,94.2,97.9\n"
        terms = "The eta fields are net percent efficiency at nominal DC and the indicated\npercent of rated active AC load."
        _, facts = self.resolve(("csv", sheet), inverter_model="AZ-2")
        self.assertNotIn("inverter.efficiency_at_7_pct", facts)
        report, facts = self.resolve(("txt", terms), ("csv", sheet), inverter_model="AZ-2")
        point = facts["inverter.efficiency_at_7_pct"]
        self.assertEqual((point["value"], point["unit"]), (93.4, "%"))
        self.assertEqual(point["source"]["unit_source"]["source_id"], "doc0")
        self.assertEqual(point["source"]["column"], "eta07")
        self.assertEqual(report["equipment_options"][0]["ratings"]["inverter.efficiency_at_90_pct"]["value"], 97.9)

    def test_receipt_kept_as_independent_identity_evidence_not_a_selector(self):
        sheet = "Model,STC_W,Voc_V\nK1,393,44\nK1-A,405,46\n"
        receipt = "Service        Device as received      Quantity basis\nUpper deck     North Star K1-A         per seat\n"
        documents = (("csv", sheet), ("txt", receipt))
        report, facts = self.resolve(*documents)
        self.assertNotIn("module.model", facts)
        options = {item["model"]: item for item in report["equipment_options"]}
        self.assertNotIn("identity_sources", options["K1"])
        self.assertEqual(options["K1-A"]["identity_sources"][0]["line"], 2)
        report, facts = self.resolve(*documents, module_model="K1-A")
        identities = [fact for fact in report["facts"] if fact["field"] == "module.model"]
        self.assertEqual({fact["source"]["source_id"] for fact in identities}, {"doc0", "doc1"})
        self.assertEqual(facts["module.pnom_wp"]["value"], 405)

    def test_ragged_prose_titles_are_not_equipment_table_headers(self):
        text = "Trade desk | issue 12 | for review\nElectrical works | lower building | AC yard | west\n\n"
        text += "Parameter   RW-4A   RW-4B\nSTC nameplate W   407   417\n"
        report, facts = self.resolve(("txt", text), module_model="RW-4B")
        self.assertFalse(report["issues"], report["issues"])
        self.assertEqual(facts["module.pnom_wp"]["value"], 417)

    def test_project_control_letterhead_retains_original_document_not_bad_tables(self):
        metadata = ("Owner project controls | estimate issue D | 17 May 2025\n"
                    "Valley | latitude 21 N | longitude 69 E | elevation 30 m\n\n"
                    "Thermal loss coefficient 21 W/(m2 K), wind coefficient zero.\n")
        dated = "XY-7 | electrical specification | 19 January 2022\nLower depot | utility records office\n"
        for text, accepted in ((metadata, True), (dated, True), ("Code | Revision | Price\nA7 | C | 120 | 240\n", False),
                               ("AR34 | Eastern Field | Park Electric\nSurvey | issued\n", True),
                               ("AR34 | Eastern Field | Park Electric\nSolar panel | 120\n", False),
                               ("Model | Pmax_W | Voc_V\nB9 | 410\n", False),
                               ("|Title | First | Last|\n|Data | 14 | 21 | 23|\n", False)):
            with self.subTest(text=text), tempfile.TemporaryDirectory() as directory:
                report = {key: [] for key in ("sources", "warnings", "issues", "questions")}
                config = {"sources": [{"id": "basis", "kind": "assumption", "text": text, "revision": "D"}]}
                documents = []
                _collect(Path(directory), config, report, document_blocks=documents)
                self.assertEqual(len(documents), int(accepted), report)
                self.assertEqual(bool(report["issues"]), not accepted)
                if accepted:
                    source, block = documents[0]
                    self.assertEqual(block.text, text)
                    self.assertEqual(source.metadata()["revision"], "D")
                    self.assertEqual(source.sha256, hashlib.sha256(text.encode()).hexdigest())

    def test_pipe_note_ends_a_document_table_but_cannot_excuse_a_short_csv_row(self):
        text = "Field | Value | Unit\nTilt | 19 | deg\nNote: preliminary | do not use for construction\n"
        report, facts = self.resolve(("txt", text))
        self.assertFalse(report["issues"], report["issues"])
        self.assertEqual(facts["tilt"]["value"], 19)
        report, facts = self.resolve(("csv", text.replace(" | ", ",")))
        self.assertIn("width mismatch", report["issues"][0]["message"])
        self.assertNotIn("tilt", facts)

    def test_single_line_agrees_with_physical_tracker_register_and_exact_ratings(self):
        topology = "Inverter count: 12. MPPT per inverter: 7. Parallel strings per MPPT: 2. Modules per string: 17."
        ratings = "Nominal AC power: 100000 W per inverter. Maximum active power: 100.5 kW continuous, no overload. Unity power factor."
        text = ("AR34 | Eastern Field | Park Electric\nnew_design | ground PV | 2023 | Use the reserved equipment and circuits.\n"
                f"Module model: Sun-4.8. Inverter model: Grid-100.\n{topology}\nModule STC power: 480 W.\n{ratings}\n")
        wiring = "inverter,mppt,strings,modules_per_string\n" + "".join(
            f"INV-{unit},{tracker},2,17\n" for unit in range(12) for tracker in range(1, 8))
        report, facts = self.resolve(("txt", text), ("csv", wiring))
        self.assertFalse(report["issues"], report["issues"])
        for name, expected in {"module.model": "Sun-4.8", "inverter.model": "Grid-100", "used_mppt_count": 84,
                               "string_count": 168, "module_count": 2856, "target_dc_kw": 1370.88,
                               "inverter.total_nominal_ac_kw": 1200, "inverter.max_ac_kw": 100.5}.items():
            self.assertEqual(facts[name]["value"], expected, name)
        self.assertEqual(facts["inverter.nominal_ac_kw"]["raw_unit"], "W")
        for name, number, original in (("used_mppts_per_inverter", 4, topology), ("inverter.max_ac_kw", 6, ratings)):
            source = facts[name]["source"]
            self.assertEqual((source["line"], source["text"]), (number, original))
        mismatched = wiring.replace("INV-0,7,", "INV-1,8,")
        report, _ = self.resolve(("txt", text), ("csv", mismatched))
        self.assertTrue(report["conflicts"], report["issues"])
        report, facts = self.resolve(("txt", text + "Maximum active power: 106 kW.\n"))
        self.assertIn("inverter.max_ac_kw", {item["field"] for item in report["conflicts"]})
        self.assertNotIn("inverter.max_ac_kw", facts)

    def test_compound_lines_do_not_hide_invalid_or_conflicting_counts(self):
        for value in ("12.5", "12 or 13", "12. Inverter count: 13"):
            with self.subTest(value=value):
                report, facts = self.resolve(("txt", f"Inverter count: {value}. Modules per string: 17."))
                self.assertTrue(report["issues"])
                self.assertNotIn("inverter_count", facts)
                self.assertEqual(facts["modules_per_string"]["value"], 17)

    def test_shared_module_limits_have_their_own_lines_and_no_implicit_broadcast(self):
        text = """Parameter               ND-1A    ND-1B
STC nameplate W         416      423
Open circuit V          48.7     48.9

Both: single-sided glass modules. Maximum system voltage 1200 V DC;
maximum series fuse 23 A.

Rating                  FX-2A    FX-2B
Continuous AC kW        45       55
Maximum apparent kVA    49       60
"""
        report, facts = self.resolve(("txt", text), module_model="ND-1B", inverter_model="FX-2A")
        self.assertFalse(report["issues"], report["issues"])
        self.assertEqual(facts["module.max_system_voltage_v"]["value"], 1200)
        self.assertEqual(facts["module.max_system_voltage_v"]["raw_unit"], "V DC")
        self.assertEqual(facts["module.max_series_fuse_a"]["source"]["line"], 6)
        options = {item["model"]: item["ratings"] for item in report["equipment_options"]}
        self.assertEqual(options["ND-1A"]["module.max_series_fuse_a"]["value"], 23)
        self.assertNotIn("module.max_series_fuse_a", options["FX-2B"])
        plain = text.replace("Both:", "Note:")
        _, facts = self.resolve(("txt", plain), module_model="ND-1A", inverter_model="FX-2A")
        self.assertNotIn("module.max_series_fuse_a", facts)

    def test_system_ceiling_is_role_specific_and_compound_currents_stay_scoped(self):
        panels = "Model,STC_W,DC_max_V,Fuse_max_A\nNZ9,417,1250,27\nNZ9-S,421,1090,24\n"
        drives = "Model,AC_cont_kW,DC_max_V,Run_port_A,Run_MPPT_A,Isc_unit_A\nVX3,27,1020,18,35,175\n"
        report, facts = self.resolve(("csv", panels), ("csv", drives), module_model="NZ9-S", inverter_model="VX3")
        self.assertFalse(report["issues"], report["issues"])
        for field, value in {"module.max_system_voltage_v": 1090, "module.max_series_fuse_a": 24,
                             "inverter.max_dc_voltage_v": 1020, "inverter.port_max_operating_current_a": 18,
                             "inverter.mppt_max_operating_current_a": 35,
                             "inverter.unit_max_short_circuit_current_a": 175}.items():
            self.assertEqual(facts[field]["value"], value)
        self.assertEqual(facts["module.max_series_fuse_a"]["source"]["column"], "Fuse_max_A")

    def test_explicit_active_equivalence_needs_matching_models_and_both_citations(self):
        sheet = "Model,AC_cont_kW,AC_max_kVA\nZN7,34,38\nZN8,39,42\n"
        note = "Qualified offers    ZN7 or ZN8\nContinuous AC is also maximum active power; no overload.\n"
        report, facts = self.resolve(("csv", sheet), ("txt", note), inverter_model="ZN8")
        rating = facts["inverter.max_ac_kw"]
        self.assertEqual((rating["value"], rating["status"]), (39, "derived"))
        self.assertEqual(rating["depends_on"], [facts["inverter.nominal_ac_kw"]["id"]])
        self.assertEqual(rating["source"]["basis_source"]["line"], 2)
        self.assertEqual(rating["source"]["column"], "AC_cont_kW")
        self.assertEqual(report["equipment_options"][0]["ratings"]["inverter.max_ac_kw"]["value"], 34)
        _, facts = self.resolve(("csv", sheet), ("txt", note.replace("ZN8", "ZN8-L")), inverter_model="ZN8")
        self.assertNotIn("inverter.max_ac_kw", facts)

    def test_held_rows_and_receipt_disagreement_cannot_pass_silently(self):
        sheet = "Grade,Status,Pmax_W\nPC5,OPEN,411\nPC5-R,HELD,413\n"
        receipt = "Service    Installed model\nDeck       PC5\n"
        report, facts = self.resolve(("csv", sheet), ("txt", receipt), module_model="PC5-R")
        self.assertTrue(any("held" in item["message"].casefold() for item in report["issues"]))
        self.assertIn("module.model", {item["field"] for item in report["conflicts"]})
        self.assertNotIn("module.model", facts)
        self.assertEqual({fact["value"] for fact in report["facts"] if fact["field"] == "module.model"},
                         {"PC5", "PC5-R"})

    def test_no_power_rating_from_generic_plan_columns(self):
        for text in ("Type,Start,Nominal,Status\nB4,Monday,12,OPEN\n", "Grade,Status,Start\nR7,OK,8\n"):
            with self.subTest(text=text):
                report, facts = self.resolve(("csv", text))
                self.assertNotIn("equipment_options", report)
                self.assertFalse(report["issues"])
                self.assertNotIn("inverter.model", facts)

    def test_multiple_unselected_revisions_retain_the_conflicting_cells(self):
        first = "Type,MPPTcount,Rated_kW\nNZ5,3,41\nNZ6,4,43\n"
        second = "Type,MPPTcount,Rated_kW\nNZ5,4,41\nNZ6,4,43\n"
        report, _ = self.resolve(("csv", first), ("csv", second))
        options = {item["model"]: item["ratings"] for item in report["equipment_options"]}
        field = options["NZ5"]["inverter.mppt_count"]
        self.assertIsNone(field["value"])
        self.assertEqual({candidate["value"] for candidate in field["candidates"]}, {3, 4})
        report, facts = self.resolve(("csv", first), ("csv", second), inverter_model="NZ5")
        self.assertNotIn("inverter.mppt_count", facts)
        self.assertIn("inverter.mppt_count", {item["field"] for item in report["conflicts"]})

    def test_explicit_shared_cells_keep_the_actual_column_and_conflicts(self):
        body = ("Rating,Unit,BX4,BX4-S,All models\nContinuous AC,kW,52,55,\n"
                "MPPTs,count,4,5,\nTracking range,V,,,240-880\nStart voltage,V,,370,350\n")
        report, facts = self.resolve(("csv", body), inverter_model="BX4-S")
        self.assertIn("inverter.start_voltage_v", {item["field"] for item in report["conflicts"]})
        rating = facts["inverter.mppt_min_v"]
        self.assertEqual((rating["value"], rating["scope"]["model"]), (240, "BX4-S"))
        self.assertEqual((rating["source"]["column"], rating["source"]["column_index"]), ("All models", 5))
        self.assertEqual(report["equipment_options"][0]["ratings"]["inverter.start_voltage_v"]["value"], 350)

    def test_conditions_do_not_turn_a_non_stc_column_into_stc(self):
        text = ("Property,Unit,NY5,NY5-L\nCondition,,STC front,NMOT\nPmax,W,409,341\nVoc,V,47,44\n")
        report, facts = self.resolve(("csv", text), module_model="NY5-L")
        self.assertNotIn("module.pnom_wp", facts)
        self.assertNotIn("module.voc_v", facts)
        self.assertEqual(report["equipment_options"][0]["ratings"]["module.pnom_wp"]["value"], 409)

    def test_ambiguous_role_and_curve_basis_are_not_inferred(self):
        text = "Type,Status,Max_kW\nQ4,open,43\nQ5,open,54\n"
        report, facts = self.resolve(("csv", text))
        self.assertNotIn("equipment_options", report)
        self.assertNotIn("inverter.max_ac_kw", facts)
        curve = "Model,DC_load_pct,Net_efficiency_pct\nNN1,8,94.5\nNN1,8,94.9\n"
        report, facts = self.resolve(("csv", curve), inverter_model="NN1")
        self.assertNotIn("inverter.efficiency_at_8_pct", facts)
        self.assertIn("inverter.efficiency_at_8_pct", {item["field"] for item in report["conflicts"]})

    def test_aliases_preserve_symbols_and_inline_units(self):
        text = ("Parameter          TP-4A     TP-4B\nMaximum power (Pmax/W)   407       408\n"
                "Open circuit voltage (Voc/V)   48.1      48.8\nMPP current        10.1 A    10.2 A\n")
        report, facts = self.resolve(("txt", text), module_model="TP-4B")
        self.assertFalse(report["issues"], report["issues"])
        self.assertEqual(facts["module.pnom_wp"]["value"], 408)
        self.assertEqual(facts["module.voc_v"]["value"], 48.8)
        self.assertEqual(facts["module.imp_a"]["raw_unit"], "A")
        self.assertEqual(report["equipment_options"][0]["ratings"]["module.imp_a"]["raw_unit"], "A")
        report, facts = self.resolve(("txt", text.replace("Voc/V", "Isc/V")), module_model="TP-4B")
        self.assertTrue(report["issues"])
        self.assertNotIn("module.voc_v", facts)

    def test_impossible_bounds_are_reported_without_replacing_the_source_values(self):
        sheet = ("Model,AC_cont_kW,AC_max_kVA,Start_V,DC_max_V,PortRun_A,PortSC_A\n"
                 "NY-47,42,39,880,850,16,13\n")
        report, facts = self.resolve(("csv", sheet), inverter_model="NY-47")
        self.assertEqual(facts["inverter.max_apparent_kva"]["value"], 39)
        self.assertNotIn("inverter.max_ac_kw", facts)
        self.assertEqual({item["field"] for item in report["conflicts"]}, {
            "inverter.max_apparent_kva", "inverter.max_dc_voltage_v", "inverter.port_max_short_circuit_current_a"})

    def test_load_definition_has_an_independent_model_scope(self):
        sheet = "Rating,Unit,SY-30,SY-33\nContinuous AC,kW,30,33\nEfficiency at 7% load,%,93.1,94.2\n"
        terms = "Approved models    SY-30\nLoad is DC input as percent of continuous AC rating.\n"
        report, facts = self.resolve(("csv", sheet), ("txt", terms), inverter_model="SY-30")
        field = "inverter.efficiency_at_7_pct"
        self.assertEqual(facts[field]["source"]["load_basis_source"]["source_id"], "doc1")
        self.assertNotIn("load_basis_source", report["equipment_options"][0]["ratings"][field]["source"])

    def test_sparse_rows_blank_lines_and_partial_model_are_not_discarded(self):
        sheet = "Grade,Status,Pmax_W,Vmpp_V\nXA1,OPEN,389,\n\nXA1-UK,OPEN,,42.5\n"
        report, facts = self.resolve(("csv", sheet), module_model="XA1-UK")
        self.assertNotIn("module.pnom_wp", facts)
        self.assertEqual(facts["module.vmp_v"]["source"]["line"], 4)
        self.assertTrue(any(row["field"] == "module.pnom_wp" for row in report["questions"]))
        option = report["equipment_options"][0]
        self.assertEqual(option["model"], "XA1")
        self.assertEqual(option["ratings"]["module.vmp_v"]["status"], "unknown")
        report, facts = self.resolve(("csv", "Model,Voc_V\nXA1-EU,45.7\n"), module_model="XA1-EU")
        self.assertEqual(facts["module.voc_v"]["value"], 45.7)
        self.assertTrue(any(row["field"] == "module.pnom_wp" for row in report["questions"]))

    def test_missing_exact_suffix_cannot_recover_an_identity_from_a_receipt(self):
        sheet = "Model,STC_W\nUL-7-R1,472\nUL-7-R2,474\n"
        receipt = "Service    Device as received\nRack       UL-7-R1\n"
        for selector in ("UL-7", "UL-7-R", "UL-7-R3"):
            with self.subTest(selector=selector):
                report, facts = self.resolve(("txt", receipt), ("csv", sheet), module_model=selector)
                self.assertTrue(report["issues"])
                self.assertFalse(any(field.startswith("module.") for field in facts))
                self.assertEqual({item["model"] for item in report["equipment_options"]}, {"UL-7-R1", "UL-7-R2"})

    def test_superseded_ratings_are_reviewable_but_not_live_or_selectable(self):
        sheet = "Type,Status,Revision,Rated_kW,Max_kVA\nPB-8,SUPERSEDED,A,18,19\nPB-8N,OPEN,C,21,23\n"
        report, facts = self.resolve(("csv", sheet), inverter_model="PB-8", inverter_rating_source="doc0")
        self.assertTrue(report["issues"])
        self.assertNotIn("inverter.nominal_ac_kw", facts)
        history = [fact for fact in report["facts"] if fact["field"] == "inverter.nominal_ac_kw"]
        self.assertEqual(history[0]["status"], "superseded")
        self.assertEqual(history[0]["source"]["table_revision"], "A")
        self.assertEqual(history[0]["source"]["revision"], "issue B")
        report, facts = self.resolve(("csv", sheet), inverter_model="PB-8N")
        self.assertFalse(report["issues"])
        self.assertEqual(facts["inverter.nominal_ac_kw"]["value"], 21)
        retired = report["equipment_options"][0]
        self.assertEqual(retired["status"], "SUPERSEDED")
        self.assertEqual(retired["ratings"]["inverter.nominal_ac_kw"]["source"]["revision_column"], "Revision")

    def test_superseded_version_never_fills_a_newer_versions_blank(self):
        sheet = ("Model,Revision,Status,STC_W,Voc_V\n"
                 "ZC8,V2,OPEN,418,\nZC8,V1,Superseded,409,47.6\n")
        report, facts = self.resolve(("csv", sheet), module_model="ZC8")
        self.assertNotIn("module.voc_v", facts)
        self.assertIn("module.pnom_wp", {item["field"] for item in report["conflicts"]})
        self.assertEqual({fact["value"] for fact in report["facts"] if fact["field"] == "module.pnom_wp"}, {409, 418})

    def test_disjoint_variants_or_makers_cannot_pool_sparse_fields(self):
        for column in ("Manufacturer", "Variant", "Region", "Suffix"):
            with self.subTest(column=column):
                sheet = f"Model,{column},Pmax_W,Voc_V\nNE60,East,403,\nNE60,West,,51.2\n"
                report, facts = self.resolve(("csv", sheet), module_model="NE60")
                self.assertTrue(report["issues"])
                self.assertFalse({"module.pnom_wp", "module.voc_v"} <= set(facts))

    def test_incompatible_units_and_equivalent_dash_columns_do_not_bind(self):
        for label, unit in (("Continuous AC (MW)", "mW"), ("Maximum apparent (MVA)", "mVA"),
                            ("Continuous AC", "kVA"), ("Start voltage", "A")):
            with self.subTest(label=label, unit=unit):
                table = f"Rating,Unit,VX1,VX2\n{label},{unit},0.042,0.046\n"
                report, facts = self.resolve(("csv", table), inverter_model="VX2")
                self.assertTrue(report["issues"])
                self.assertNotIn("inverter.nominal_ac_kw", facts)
                self.assertNotIn("inverter.max_apparent_kva", facts)
        table = "Property,Unit,KG-4,KG–4\nNameplate,W,402,402\n"
        report, facts = self.resolve(("csv", table), module_model="KG-4")
        self.assertTrue(report["issues"])
        self.assertNotIn("module.pnom_wp", facts)

    def test_group_and_selector_do_not_leak_between_calls(self):
        sheet = ("Model,Group,STC_W,Voc_V\nDT1,West,404,45.2\nDT1,East,411,46.7\nDT1-X,East,417,47.2\n")
        for group, model, power in (("East", "DT1-X", 417), ("West", "DT1", 404), ("East", "DT1", 411)):
            with self.subTest(group=group, model=model):
                report, facts = self.resolve(("csv", sheet), group=group, module_model=model)
                self.assertEqual(facts["module.pnom_wp"]["value"], power)
                self.assertEqual(facts["module.pnom_wp"]["scope"]["group"], group)
                self.assertTrue(all(item["group"] == group for item in report.get("equipment_options", [])))
        report, facts = self.resolve(("csv", sheet), group="East")
        self.assertNotIn("module.model", facts)
        self.assertEqual(len(report["equipment_options"]), 2)

    def test_document_retirement_overrides_open_rows_and_cannot_supply_current_terms(self):
        notice = ("Document status: SUPERSEDED by issue D\nApproved models    NY21\n"
                  "Continuous AC is also maximum active power.\n\n"
                  "Model,Status,AC_cont_kW,MPPTcount\nNY20,OPEN,21,4\n")
        active = "Model,Status,AC_cont_kW,MPPTcount\nNY21,OPEN,22,5\n"
        report, facts = self.resolve(("txt", notice), ("csv", active), inverter_model="NY21")
        self.assertNotIn("inverter.max_ac_kw", facts)
        self.assertFalse(report["issues"])
        option = report["equipment_options"][0]
        self.assertEqual(option["ratings"]["inverter.mppt_count"]["status"], "superseded")
        self.assertEqual(option["source"]["document_status_line"], 1)
        report, facts = self.resolve(("txt", notice), ("csv", active), inverter_model="NY20")
        self.assertTrue(report["issues"])
        self.assertNotIn("inverter.nominal_ac_kw", facts)

    def test_a_separately_printed_suffix_is_not_a_complete_order_code(self):
        report, facts = self.resolve(("csv", "Model,Suffix,STC_W\nXR12,-60H,473\n"), module_model="XR12")
        self.assertTrue(report["issues"])
        self.assertNotIn("module.pnom_wp", facts)
        self.assertEqual(report["facts"][0]["source"]["suffix"], "-60H")

    def test_sparse_options_keep_the_real_source_not_a_blank_from_another_section(self):
        sheet = ("Grade,STC_W,Voc_V\nNZ7,412,\nNZ7-L,415,\n\n"
                 "Grade,STC_W,Voc_V\nNZ7-L,,47.3\nNZ7,,46.5\n")
        report, _ = self.resolve(("csv", sheet))
        options = {item["model"]: item["ratings"] for item in report["equipment_options"]}
        self.assertEqual(options["NZ7"]["module.voc_v"]["value"], 46.5)
        self.assertEqual(options["NZ7"]["module.voc_v"]["source"]["line"], 7)
        self.assertEqual(options["NZ7-L"]["module.pnom_wp"]["value"], 415)
        self.assertEqual(len(options["NZ7-L"]["module.pnom_wp"]["candidates"]), 2)

    def test_shared_footnotes_cannot_revive_a_retired_variant(self):
        sheet = ("Property,Unit,ZP7,ZP9\nStatus,,Superseded,OPEN\nNameplate,W,433,440\n\n"
                 "Both: maximum system voltage 1350 V DC; maximum series fuse 21 A.\n")
        report, facts = self.resolve(("txt", sheet), module_model="ZP7")
        self.assertTrue(report["issues"])
        self.assertNotIn("module.max_system_voltage_v", facts)
        option = report["equipment_options"][0]
        self.assertEqual(option["model"], "ZP9")
        self.assertEqual(option["ratings"]["module.max_system_voltage_v"]["value"], 1350)
