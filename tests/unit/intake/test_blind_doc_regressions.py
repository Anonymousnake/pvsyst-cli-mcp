"""Public synthetic document regressions, independent of files and the compiled kernel."""

from hashlib import sha256
import json
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from pvsyst_auto.domain import ExtractionBatch, Source, fingerprint
from pvsyst_auto.intake.extract import extract
from pvsyst_auto.intake.pdf import PositionedCell, extract_cells
from pvsyst_auto.modeling.reconcile import ReconciliationIntent, reconcile
from pvsyst_auto.native.codecs import decode_component


def document(text, *, kind="text", path="sheets/ratings.txt"):
    data = text.encode()
    source = Source(path, "issued", sha256(data).hexdigest(), fingerprint("settings", kind))
    return extract(data, source=source, kind=kind, scope="array")


class OperatingEvidenceTests(unittest.TestCase):
    def test_isolation_and_exclusive_contracts_preserve_opposing_citations(self):
        contract = "Signed owner settlement contract T. Exclusive account M, effective 2024-01-01, full calendar year.\n"
        sheets = (
            document("string_id,inverter_id,mppt,terminal,status\nA,I,1,1,energized\nB,I,1,2,energized",
                     kind="homeruns", path="runs.csv"),
            document("Disconnected strings: B. Other circuits remain active.", path="clearance.txt"),
            document(contract + "Settlement boundary: inverter output (EOutInv). Use EOutInv only. Do not use E_Grid.\n"
                     "Loss = P^2 / R. Service is external to the native model; deduct once each hour.",
                     path="invoice.txt"),
            document(contract + "Settlement boundary: grid injection (E_Grid). Use E_Grid only. EOutInv is prohibited. "
                     "Service and losses are already included; deduct nothing.", path="meter.txt"),
        )
        sources = tuple(sheet.sources[0] for sheet in sheets)
        facts = {fact.fact_id: fact for sheet in sheets for fact in sheet.facts}
        intent = ReconciliationIntent("as_built", "array", "fixed_ground",
                                      tuple((item.source_id, item.revision) for item in sources), 1, ("base",))
        ledger, _, _ = reconcile(ExtractionBatch(sources, tuple(facts.values()), ()), intent, ())
        self.assertCountEqual([item.code for item in ledger.conflicts],
                              ["installed_contradiction", "commercial_dispute", "commercial_dispute"])
        for conflict in ledger.conflicts:
            left, right = (facts[key] for key in conflict.candidate_ids)
            self.assertEqual(left.field, right.field)
            self.assertNotEqual(left.source_id, right.source_id)
            self.assertNotEqual(left.normalized, right.normalized)
            self.assertTrue(set(conflict.candidate_ids).isdisjoint(ledger.resolved_ids))
            if left.field == "string_state":
                self.assertEqual((left.applicability, right.applicability), ("B", "B"))

    def test_unscoped_or_contradictory_meter_label_is_not_authority(self):
        line = "Settlement boundary: inverter output (EOutInv). Use E_Grid only."
        header = "Signed owner settlement contract T. Exclusive account M, effective 2024-01-01, full calendar year.\n"
        for text in (header + line, line.replace("E_Grid", "EOutInv")):
            self.assertFalse(document(text).facts)


class DatasheetTests(unittest.TestCase):
    def test_sparse_pdf_keeps_the_model_condition_and_legend_on_each_cell(self):
        rows = (
            ((10, "Model"), (150, "LM-54B"), (350, "LM-54")),
            ((100, "STC"), (200, "NOCT"), (300, "STC"), (400, "NOCT")),
            ((10, "Pmax"), (200, "326"), (300, "415"), (400, "310")),
            ((10, "Voc"), (100, "47.2"), (200, "43"), (300, "46.1"), (400, "42.5")),
            ((10, "Unit legend: Pmax=W; Voc=V"),),
        )
        cells = tuple(PositionedCell(2, horizontal, 10 * vertical, text)
                      for vertical, row in enumerate(rows, 1) for horizontal, text in row)
        source = Source("sheets/ratings.pdf", "issued", fingerprint("cells", rows), fingerprint("settings", "pdf"))
        batch = extract_cells(cells[::-1], source=source, scope="array")
        self.assertCountEqual(
            [(fact.model_column, fact.condition, fact.field, fact.normalized, fact.unit) for fact in batch.facts],
            [("LM-54", "STC", "rated_power", 415, "W"), ("LM-54", "STC", "open_circuit_voltage", 46.1, "V"),
             ("LM-54B", "STC", "open_circuit_voltage", 47.2, "V")],
        )
        target, = (fact for fact in batch.facts if fact.applicability == "LM-54B")
        for citation in ("page:2:x:100:y:40", "x:150:y:10=LM-54B", "x:100:y:20=STC", "y:50=Unit legend"):
            self.assertIn(citation, target.locator)
        self.assertIn("missing_value", " ".join(batch.diagnostics))

    def test_delimited_matrix_preserves_an_interior_blank_between_noct_values(self):
        batch = document(
            "Parameter|Unit|LM-54 STC|LM-54 NOCT|LM-54B STC|LM-54B NOCT\n"
            "Pmax|W|415|310||326\nVoc|V|46.1|42.5|47.2|43.0", kind="csv",
        )
        self.assertCountEqual(
            [(fact.applicability, fact.condition, fact.field, fact.raw) for fact in batch.facts],
            [("LM-54", "STC", "rated_power", "415"), ("LM-54", "STC", "open_circuit_voltage", "46.1"),
             ("LM-54B", "STC", "open_circuit_voltage", "47.2")],
        )
        self.assertIn("missing_value at line:2:column:5", batch.diagnostics)
        target, = (fact for fact in batch.facts if fact.model_column == "LM-54B")
        self.assertIn("line:3:column:5", target.locator)
        self.assertIn("line:1:column:5=LM-54B", target.locator)

    def test_duplicate_stc_axis_is_not_resolved_by_taking_the_nonblank_cell(self):
        batch = document("Parameter,LM-54 STC,LM-54 STC,LM-54B STC,LM-54B NOCT\n"
                         "Pmax (W),415,,425,320", kind="csv")
        self.assertIn("ambiguous_model_condition", " ".join(batch.diagnostics))
        self.assertFalse(any(fact.model_column == "LM-54" for fact in batch.facts))

    def test_reordered_register_header_rebinds_columns_before_the_next_model(self):
        batch = document("Model,Condition,Vmp (V),Voc (V)\nLM-54,STC,40,46\n"
                         "Model,Condition,Voc (V),Vmp (V)\nLM-54B,STC,48,42", kind="csv")
        self.assertCountEqual(
            [(fact.model_column, fact.field, fact.normalized) for fact in batch.facts],
            [("LM-54", "operating_voltage", 40), ("LM-54", "open_circuit_voltage", 46),
             ("LM-54B", "open_circuit_voltage", 48), ("LM-54B", "operating_voltage", 42)],
        )
        for fact in batch.facts:
            if fact.model_column == "LM-54B":
                self.assertIn("line:3:column:", fact.locator)
                self.assertNotIn("line:1:column:", fact.locator)

    def test_labelled_text_does_not_fill_blank_from_previous_model_or_next_condition(self):
        batch = document(
            "Model: LM-54\n[STC]\nPmax=415 W\n[NOCT]\nPmax=310 W\n"
            "Model: LM-54B\n[STC]\nPmax=\nVoc=47.2 V\n[NOCT]\nPmax=326 W"
        )
        self.assertEqual([(fact.model_column, fact.condition, fact.field, fact.normalized) for fact in batch.facts],
                         [("LM-54", "STC", "rated_power", 415), ("LM-54B", "STC", "open_circuit_voltage", 47.2)])
        self.assertIn("missing_value at line:8:char:1", batch.diagnostics)

    def test_voltage_units_in_a_heading_prefix_legend_or_cell_agree(self):
        cases = (
            ("text", "Model: HV-8\n[STC]\nVmp (V)=400", "Vmp (V)"),
            ("text", "Model: HV-8\n[STC]\nVmp=400 V", "400 V"),
            ("text", "Model: HV-8\n[STC]\nVmp=0.4 kV", "0.4 kV"),
            ("text", "Model: HV-8\n[STC]\nVmp=0.4\nUnits: Vmp=kV", "Units: Vmp=kV"),
            ("csv", "Field | Unit | Value | Model | Condition\nVmp | V | 400 | HV-8 | STC", "Unit=V"),
        )
        for kind, text, citation in cases:
            with self.subTest(citation=citation):
                batch = document(text, kind=kind)
                self.assertFalse(batch.diagnostics)
                fact, = batch.facts
                self.assertEqual((fact.field, fact.model_column, fact.normalized, fact.unit),
                                 ("operating_voltage", "HV-8", 400, "V"))
                self.assertTrue(citation == fact.raw or citation in fact.locator, fact)

    def test_underscore_voltage_heading_is_a_unit_not_part_of_the_field_name(self):
        compact = document("Model: HV-8\n[STC]\nVmp_V=400")
        self.assertEqual([(fact.field, fact.normalized, fact.unit) for fact in compact.facts],
                         [("operating_voltage", 400, "V")], compact.diagnostics)

    def test_shared_units_apply_only_to_the_named_row(self):
        batch = document("Parameter|Unit|HV-8 STC|HV-8B STC\nVmp|kV|0.4|0.408\nVoc|V|468|475", kind="csv")
        self.assertFalse(batch.diagnostics)
        self.assertEqual([(fact.model_column, fact.raw, fact.normalized, fact.unit) for fact in batch.facts],
                         [("HV-8", "0.4", 400, "V"), ("HV-8B", "0.408", 408, "V"),
                          ("HV-8", "468", 468, "V"), ("HV-8B", "475", 475, "V")])

    def test_conflicting_units_do_not_get_a_precedence_rule(self):
        for declaration in ("Vmp (V)=0.4 kV", "Vmp (V)=400\nUnits: Vmp=kV",
                            "Vmp=400\nUnits: Vmp=V; Vmp=kV", "Vmp (V)=400 A"):
            with self.subTest(declaration=declaration):
                batch = document(f"Model: HV-8\n[STC]\n{declaration}\nVoc=468 V")
                self.assertEqual([(fact.field, fact.normalized) for fact in batch.facts],
                                 [("open_circuit_voltage", 468)])
                self.assertIn("incompatible_units at line:3", " ".join(batch.diagnostics))

    def test_matrix_legend_disagreement_quarantines_only_the_affected_rating(self):
        batch = document("Parameter|Unit|LM-54 STC|LM-54B STC\nVmp|V|40|42\n"
                         "Voc|V|46.1|47.2\nUnit legend: Vmp=kV", kind="csv")
        self.assertCountEqual([(fact.model_column, fact.field, fact.normalized) for fact in batch.facts],
                              [("LM-54", "open_circuit_voltage", 46.1), ("LM-54B", "open_circuit_voltage", 47.2)])
        for column in (3, 4):
            self.assertIn(f"incompatible_units at line:2:column:{column}", batch.diagnostics)

    def test_register_legend_cannot_contradict_a_voltage_heading_silently(self):
        batch = document("Model,Condition,Vmp (V),Voc (V)\nLM-54,STC,40,46\nUnit legend: Vmp=kV", kind="csv")
        self.assertEqual([(fact.field, fact.normalized) for fact in batch.facts], [("open_circuit_voltage", 46)])
        self.assertIn("incompatible_units", " ".join(batch.diagnostics))

    def test_width_heading_and_prefix_describe_the_same_module_dimension(self):
        labelled = document("Model: LM-54\nWidth_mm=1136")
        tabular = document("Field | Unit | Value | Model\nWidth | mm | 1136 | LM-54", kind="csv")
        self.assertEqual((labelled.diagnostics, tabular.diagnostics), ((), ()))
        first, = labelled.facts
        second, = tabular.facts
        self.assertEqual(first.field, second.field)
        self.assertIn("width", first.field)
        for fact in (first, second):
            self.assertEqual((fact.model_column, fact.raw.strip()), ("LM-54", "1136"))
            self.assertIn((fact.unit, fact.normalized), (("mm", 1136), ("m", 1.136)))


class RegisterTests(unittest.TestCase):
    def test_two_plane_home_runs_are_local_even_when_every_endpoint_is_listed(self):
        header = "HomeRun;Plane;Modules per string;Inverter;MPPT;Terminal;Total modules\n"
        rows = "E-01;East;19;INV-4;1;A;\nW-01;West;18;INV-4;2;B;"
        for total in ("", "74"):
            with self.subTest(total=total):
                batch = document(header + rows + total, kind="homeruns", path="as-built/HomeRuns.csv")
                self.assertFalse(batch.diagnostics)
                local = [fact for fact in batch.facts if fact.field == "local_quantity"]
                self.assertEqual([(fact.scope, fact.applicability, fact.normalized) for fact in local],
                                 [("string", "E-01", 19), ("string", "W-01", 18)])
                endpoints = [fact for fact in batch.facts if fact.field == "installed_wiring"]
                self.assertEqual([json.loads(fact.normalized) for fact in endpoints],
                                 [["E-01", "INV-4", "1", "A"], ["W-01", "INV-4", "2", "B"]])
                self.assertTrue(all(fact.condition == "installed" for fact in batch.facts))
                totals = [fact for fact in batch.facts if fact.field == "total_quantity"]
                self.assertEqual([(fact.scope, fact.normalized) for fact in totals], [("project", 74)] if total else [])
                if total:
                    self.assertIn("line:3:column:7", totals[0].locator)

    def test_dual_plane_row_totals_are_not_project_coverage(self):
        batch = document(
            "Line;West circuit;West frames;East circuit;East frames;Line total frames\n"
            "1;W-01;16;E-01;17;33\n2;W-02;15;E-02;19;34", kind="roof", path="setout/rows.csv",
        )
        self.assertEqual([(fact.applicability, fact.normalized) for fact in batch.facts],
                         [("W-01", 16), ("E-01", 17), ("W-02", 15), ("E-02", 19)])
        self.assertTrue(all((fact.field, fact.scope) == ("local_quantity", "string") for fact in batch.facts))
        self.assertEqual(sum("line_total_not_project_total" in issue for issue in batch.diagnostics), 2)

    def test_partial_home_run_rows_cannot_supply_one_anothers_missing_axes(self):
        batch = document(
            "HomeRun;Plane;Modules;Quantity scope;Inverter;MPPT;Terminal;State\n"
            "E-01;East;19;per string;INV-4;1;A;installed\n"
            "W-01;West;18;per string;INV-4;2;;installed\n"
            "E-02;East;20;;INV-4;1;B;installed\n"
            "W-02;West;17;per string;INV-4;2;B;proposed", kind="homeruns", path="as-built/HomeRuns.csv",
        )
        self.assertCountEqual([(fact.applicability, fact.normalized) for fact in batch.facts
                               if fact.field == "local_quantity"], [("E-01", 19), ("W-01", 18)])
        self.assertCountEqual([json.loads(fact.normalized) for fact in batch.facts if fact.field == "installed_wiring"],
                              [["E-01", "INV-4", "1", "A"], ["E-02", "INV-4", "1", "B"]])
        self.assertNotIn("total_quantity", {fact.field for fact in batch.facts})
        for issue in ("incomplete_termination at line:3", "ambiguous_quantity_scope at line:4",
                      "unconfirmed_register_state at line:5"):
            self.assertIn(issue, " ".join(batch.diagnostics))

    def test_missing_or_empty_model_neither_crashes_nor_inherits_a_neighbor(self):
        """BLIND-129: the optional model axis may be None, including between two valid offers."""
        absent = document("Item,Condition,Pmax (W)\nModule,STC,440", kind="offer")
        self.assertFalse(absent.facts)
        self.assertIn("missing_model", " ".join(absent.diagnostics))
        for blank in ("", '""', "   ", "N/A", "TBD", "unknown"):
            with self.subTest(blank=blank):
                batch = document(
                    "Item,Model,Condition,Pmax (W)\nModule,LM-54,STC,415\n"
                    f"Module,{blank},STC,440\nModule,LM-54B,STC,425", kind="offer",
                )
                self.assertEqual([(fact.model_column, fact.normalized) for fact in batch.facts],
                                 [("LM-54", "LM-54"), ("LM-54", 415), ("LM-54B", "LM-54B"), ("LM-54B", 425)])
                code = "ambiguous_model" if blank in ("N/A", "TBD", "unknown") else "missing_model"
                self.assertIn(f"{code} at line:3", " ".join(batch.diagnostics))

    def test_serialized_null_markers_do_not_create_equipment_or_ratings(self):
        batch = document("Item,Model,Condition,Pmax (W)\nModule,NULL,STC,440\n"
                         "Module,None,STC,455", kind="offer", path="offers/modules.csv")
        self.assertEqual([(fact.model_column, fact.field) for fact in batch.facts], [])
        for line in (2, 3):
            self.assertIn(f"at line:{line}:", " ".join(batch.diagnostics))

    def test_blank_model_line_clears_the_previous_text_binding(self):
        batch = document("Model: LM-54\n[STC]\nPmax=415 W\nModel:\n[STC]\nPmax=440 W")
        fact, = batch.facts
        self.assertEqual((fact.model_column, fact.normalized), ("LM-54", 415))
        self.assertIn("missing_model at line:6:char:1", batch.diagnostics)

    def test_relative_weather_reference_and_basename_are_equivalent_citations(self):
        batch = document("Weather file: climate/hourly.csv\nWeather file: hourly.csv", path="design/inputs.txt")
        self.assertCountEqual([fact.raw for fact in batch.facts], ["climate/hourly.csv", "hourly.csv"])
        intent = ReconciliationIntent("design", "array", "fixed_ground", (("design/inputs.txt", "issued"),),
                                      1, ("base",))
        ledger, _, _ = reconcile(batch, intent, ())
        self.assertCountEqual(ledger.resolved_ids, [fact.fact_id for fact in batch.facts])
        self.assertEqual([conflict.code for conflict in ledger.conflicts], ["equivalent"])

    def test_weather_basename_cannot_bridge_different_directories(self):
        batch = document("Weather file: north/hourly.csv\nWeather file: hourly.csv\nWeather file: south/hourly.csv",
                         path="design/inputs.txt")
        intent = ReconciliationIntent("design", "array", "fixed_ground", (("design/inputs.txt", "issued"),),
                                      1, ("base",))
        ledger, _, _ = reconcile(batch, intent, ())
        self.assertEqual(len(batch.facts), 3)
        self.assertFalse(ledger.resolved_ids)
        self.assertNotEqual(ledger.conflicts[0].code, "equivalent")


def inverter(**declarations):
    lines = [f"{key}={value}" for key, value in declarations.items()]
    text = "\n".join(("PVObject_=pvGInverter", *lines, "End of pvGInverter"))
    fields = {key: [(index, value)] for index, (key, value) in enumerate(declarations.items(), 1)}
    parser = Mock(return_value=[("", 1, "pvGInverter", len(lines) + 2, [], fields)])
    with patch.dict(sys.modules, {"pvsyst_auto.native.kernel": SimpleNamespace(parse_pvobjects_rs=parser)}):
        snapshot = decode_component(text.encode(), kind="OND")
    parser.assert_called_once_with(text, True)
    return snapshot


class InverterTests(unittest.TestCase):
    def test_inverter_sheet_keeps_per_tracker_ratings_separate_from_device_counts(self):
        batch = document("Inverter model: AC-7\nTrackers: 7\nInputs per MPPT: 2\n"
                         "Operating current per MPPT: 26.5 A\nSTC short circuit current per MPPT: 39 A")
        self.assertFalse(batch.diagnostics)
        self.assertTrue(all(fact.model_column == "AC-7" for fact in batch.facts))
        self.assertEqual([(fact.field, fact.scope, fact.condition, fact.normalized, fact.unit) for fact in batch.facts],
                         [("equipment", "inverter", "declared", "AC-7", "id"),
                          ("mppt_count", "inverter", "declared", 7, "count"),
                          ("terminal_count", "mppt", "declared", 2, "count"),
                          ("operating_current", "mppt", "operating", 26.5, "A"),
                          ("short_circuit_current", "mppt", "STC", 39, "A")])

    def test_tracker_terminal_and_current_limits_are_never_fallbacks_for_one_another(self):
        """BLIND-142: uniform terminals require both tracker and total socket counts."""
        fields = {"NbMPPT": "7", "NbInputs": "14", "IMaxDC": "26.5", "IscMax": "39"}
        for absent in (None, *fields):
            with self.subTest(absent=absent):
                snapshot = inverter(**{key: value for key, value in fields.items() if key != absent})
                self.assertIsNone(snapshot.model)
                self.assertEqual(snapshot.mppt_count, None if absent == "NbMPPT" else 7)
                self.assertEqual(snapshot.terminals_per_mppt, None if absent in ("NbMPPT", "NbInputs") else 2)
                self.assertEqual(snapshot.operating_current_a, None if absent == "IMaxDC" else 26.5)
                self.assertEqual(snapshot.short_circuit_current_a, None if absent == "IscMax" else 39)

    def test_ond_preserves_independent_operating_and_short_circuit_declarations(self):
        snapshot = inverter(Model="AC-7", NbMPPT="7", NbInputs="14", I_mp="26.5", I_sc="39")
        self.assertEqual([(field.key, field.raw) for field in snapshot.fields],
                         [("Model", "AC-7"), ("NbMPPT", "7"), ("NbInputs", "14"), ("I_mp", "26.5"), ("I_sc", "39")])
        self.assertEqual((snapshot.model, snapshot.mppt_count, snapshot.terminals_per_mppt), ("AC-7", 7, 2))

    def test_invalid_ond_declarations_cannot_be_replaced_by_valid_siblings(self):
        fields = {"NbMPPT": "7", "NbInputs": "14", "IMaxDC": "26.5", "IscMax": "39"}
        for key, raw, reason in (("NbMPPT", "0", "invalid_count"), ("NbInputs", "2.5", "invalid_count"),
                                 ("IMaxDC", "NaN", "invalid_current"), ("IscMax", "-1", "invalid_current")):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, reason):
                inverter(**{**fields, key: raw})

    def test_ond_projects_i_mp_and_i_sc_to_their_own_current_summaries(self):
        snapshot = inverter(NbMPPT="7", NbInputs="14", I_mp="26.5", I_sc="39")
        self.assertEqual((snapshot.operating_current_a, snapshot.short_circuit_current_a), (26.5, 39))
