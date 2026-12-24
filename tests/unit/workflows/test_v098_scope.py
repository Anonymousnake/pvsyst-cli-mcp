import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from pvsyst_auto.workflows._handover_documents import engineering_documents
from pvsyst_auto.workflows._handover_inputs import Inventory
from pvsyst_auto.workflows._house_sources import resolve_house_design_sources
from pvsyst_auto.workflows._input_resolution import resolve_project_inputs, summarize_sources
from pvsyst_auto.workflows._network_design import _evidence
from pvsyst_auto.workflows.design_facts import revalidate_equipment


_RESOLVERS = (resolve_project_inputs, resolve_house_design_sources)
_PANEL = {"id": "panel", "kind": "datasheet", "equipment": "module",
          "text": "Model: PV-425\nModule STC power: 425 Wp"}
_TOTAL = {"id": "declaration", "kind": "design", "text": "Number of modules: 108"}
_LOCAL = "row_id,module_count\nK7,12\nK8,14\n"


def _handover(report):
    result = {"design_facts": summarize_sources(report), "design_evidence": {"source_report": report}}
    identity = {"project": "Canopy.PRJ", "variant": "VC1", "design_digest": "3" * 64}
    documents = engineering_documents(Inventory(None), identity, result, {}, [], {})
    ledger = json.loads(documents["engineering/assumptions.json"])["assumptions_and_gaps"]["design_facts"]
    summary = json.loads(documents["engineering/summary.json"])["engineering_summary"]["design_facts_summary"]
    return ledger, summary


class QuantityScopeTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = SimpleNamespace(workspace=self.root)
        self.table = self.root / "UserData" / "inventory.csv"
        self.table.parent.mkdir()

    def resolve(self, resolver, text, *sources, request=None, **options):
        self.table.write_bytes(text.encode())
        table = {"id": "inventory", "kind": "schedule", "path": "UserData/inventory.csv"}
        config = {"sources": [table, _PANEL, *sources], "inspect_only": True, **options}
        output = resolver(self.store, {**(request or {}), "design_sources": config})
        self.assertEqual(self.table.read_bytes(), text.encode())
        self.assertEqual(set(self.root.rglob("*")), {self.table.parent, self.table})
        return output

    def assert_scope_block(self, report):
        top = report["top_decision_question"]
        self.assertEqual((top["field"], top["priority"]), ("module_count", "blocker"))
        for term in ("coverage", "confirmed whole-project module count", "complete wiring"):
            self.assertIn(term, top["message"])
        self.assertEqual([item for item in report["questions"] if item["field"] == "module_count"], [top])
        self.assertEqual([item for item in report["questions"] if item["priority"] == "blocker"], [top])
        for field in ("module_count", "string_count", "target_dc_kw", "dc_ac_ratio", "auto_layout.target_dc_kw"):
            for key in ("resolved", "decisions", "topology", "applied"):
                self.assertNotIn(field, report[key])
        self.assertNotIn("wiring_search", report)
        self.assertNotIn("subarrays", report["applied"])
        self.assertEqual(summarize_sources(report)["top_decision_question"], top)

    def test_equal_reordered_single_and_selected_rows_keep_each_cell(self):
        for resolver in _RESOLVERS:
            for rows in ("K7,12\nK8,12", "K8,14\nK7,12", "K7,12"):
                for selectors in ({}, {"module_count": "inventory"}):
                    with self.subTest(route=resolver.__name__, rows=rows, selectors=selectors):
                        body = f"row_id,module_count\n{rows}\n"
                        spec, report = self.resolve(resolver, body, select_sources=selectors)
                        self.assert_scope_block(report)
                        self.assertFalse(report["conflicts"])
                        self.assertNotIn("target_dc_kw", spec)
                        self.assertNotIn("auto_layout", spec)
                        details = [fact for fact in report["facts"] if fact["field"] == "module_count"]
                        self.assertEqual(len(details), len(rows.splitlines()))
                        for number, fact in enumerate(details, 2):
                            name, count = body.splitlines()[number - 1].split(",")
                            self.assertEqual((fact["scope"], fact["value"], fact["raw_value"]),
                                             ({"row_id": name}, int(count), count))
                            source = fact["source"]
                            self.assertEqual((source["source_id"], source["line"], source["column"]),
                                             ("inventory", number, "module_count"))
                            self.assertEqual(source["sha256"], hashlib.sha256(body.encode()).hexdigest())

    def test_other_local_identifiers_cannot_form_a_project_or_a_recommendation(self):
        for header in ("zone_id", "equipment_id", "device_id", "feeder_id", "area", "block", "array", "feeder"):
            with self.subTest(header=header):
                body = f"{header},module_count,string_count,modules_per_string,inverter_count,target_dc_kw\nU2,24,2,12,1,10.2 kWp\n"
                with patch("pvsyst_auto.workflows._input_resolution._resolve_wiring") as search:
                    _, report = self.resolve(resolve_project_inputs, body, request={"wiring": {}}, inspect_only=False)
                    search.assert_not_called()
                self.assert_scope_block(report)
                self.assertEqual(report["topology"], {})
                self.assertEqual(report["facts"][0]["scope"], {header: "U2"})
        _, roof = self.resolve(resolve_house_design_sources, "row_id,field,value\n Q1 ,Modules,32\n",
                               request={"auto_layout": {}}, inspect_only=False)
        self.assert_scope_block(roof)
        self.assertEqual(roof["facts"][0]["scope"], {"row_id": "Q1"})
        self.assertEqual(roof["facts"][0]["source"]["column"], "value")

    def test_repeated_contradictory_and_blank_identifiers_are_not_silently_merged(self):
        for resolver in _RESOLVERS:
            for rows, term in (("P4,9\np4,9", "Duplicate"), ("P4,9\nP4,11", "Conflicting"), ("  ,9", "Empty")):
                with self.subTest(route=resolver.__name__, rows=rows):
                    _, report = self.resolve(resolver, f"row_id,module_count\n{rows}\n")
                    self.assert_scope_block(report)
                    self.assertIn(term, report["top_decision_question"]["message"])
                    detail = [fact for fact in report["facts"] if fact["field"] == "module_count"]
                    self.assertEqual(len(detail), len(rows.splitlines()))
                    if term == "Empty":
                        self.assertEqual(detail[0]["scope"]["row_id"], "")
                    if term == "Conflicting":
                        self.assertEqual(report["conflicts"][0]["facts"], [fact["id"] for fact in detail])
                        self.assertNotIn("installed_dc_kw", json.dumps(report["conflict_impacts"]))

    def test_groups_are_independent_and_explicit_selection_does_not_promote_a_row(self):
        body = "group,row_id,module_count\nDelta,S3,11\nEcho,S3,17\n"
        for resolver in _RESOLVERS:
            _, report = self.resolve(resolver, body)
            self.assertEqual(len(report["group_briefs"]), 2)
            self.assertEqual(summarize_sources(report)["local_quantity_groups"], [
                {"group": brief["group"], "local_quantity_count": 1} for brief in report["group_briefs"]
            ])
            ledger, summary = _handover(report)
            for brief, projection, compact in zip(report["group_briefs"], ledger["group_briefs"], summary["group_briefs"]):
                self.assert_scope_block(brief)
                self.assertEqual(compact["local_quantity_count"], 1)
                self.assertEqual(compact["top_decision_question"]["field"], "module_count")
                self.assertEqual(projection["fact_index"]["f1"]["scope"], {"group": brief["group"], "row_id": "S3"})
            _, chosen = self.resolve(resolver, body, group="Echo")
            self.assert_scope_block(chosen)
            self.assertEqual(summarize_sources(chosen)["local_quantity_count"], 1)
            self.assertEqual(chosen["facts"][0]["scope"], {"group": "Echo", "row_id": "S3"})

    def test_duplicate_scope_uses_the_group_and_revision_not_the_source_id(self):
        first = {"id": "area1", "kind": "schedule", "revision": "B", "text": "| row_id | module_count |\n| X9 | 27 |"}
        second = {**first, "id": "area2", "text": "| row_id | module_count |\n| X9 | 29 |"}
        _, report = self.resolve(resolve_project_inputs, _LOCAL, first, second, _TOTAL)
        self.assertIn("Conflicting", report["top_decision_question"]["message"])
        self.assertEqual(report["conflicts"][0]["field"], "scope.row_id")
        _, revised = self.resolve(resolve_project_inputs, _LOCAL, first, {**second, "revision": "C"}, _TOTAL)
        self.assertFalse(revised["issues"] or revised["conflicts"])
        self.assertEqual(revised["topology"]["module_count"], 108)

    def test_composite_identifier_collisions_do_not_depend_on_header_order_or_case(self):
        first = "area_id,row_id,module_count\nT1,Q,11\n"
        second = {"id": "annex", "kind": "schedule", "text": "| row_id | area_id | module_count |\n| q | t1 | 12 |"}
        for resolver in _RESOLVERS:
            _, collision = self.resolve(resolver, first, second, _TOTAL, inspect_only=False)
            self.assertEqual(collision["top_decision_question"]["field"], "module_count")
            self.assertEqual(collision["conflicts"][0]["field"], "scope.row_id")
            self.assertEqual(len(collision["conflicts"][0]["facts"]), 2)
            separate = {**second, "text": second["text"].replace("t1", "T2")}
            _, valid = self.resolve(resolver, first, separate, _TOTAL)
            self.assertFalse(valid["issues"] or valid["conflicts"])
            self.assertEqual(valid["topology"]["module_count"], 108)
            _, blank = self.resolve(resolver, first.replace("T1", " "), _TOTAL)
            self.assertIn("Empty local identifier (area_id", blank["top_decision_question"]["message"])

    def test_independent_total_controls_both_routes_and_redacted_handover(self):
        for resolver in _RESOLVERS:
            request = {"auto_layout": {}} if resolver is resolve_house_design_sources else {}
            spec, report = self.resolve(resolver, _LOCAL, _TOTAL, request=request)
            self.assertFalse(report["issues"] or report["conflicts"])
            self.assertTrue(report["review_required"])
            self.assertEqual(report["topology"], {"module_count": 108})
            self.assertEqual(report["applied"]["target_dc_kw"], 45.9)
            self.assertEqual(spec.get("auto_layout", spec)["target_dc_kw"], 45.9)
            ledger, summary = _handover(report)
            self.assertEqual(summary["local_quantity_count"], 2)
            index = ledger["fact_index"]
            self.assertEqual(index[ledger["decisions"]["module_count"]["fact"]]["source_id"], "declaration")
            local = [item for item in index.values() if item.get("scope")]
            self.assertEqual([(item["scope"]["row_id"], item["line"], item["value"]) for item in local],
                             [("K7", 2, 12), ("K8", 3, 14)])
            for item in local:
                self.assertEqual(item["sha256"], hashlib.sha256(_LOCAL.encode()).hexdigest())
                self.assertEqual((item["source_id"], item["column"]), ("inventory", "module_count"))
            self.assertNotIn("inventory.csv", json.dumps(ledger))
            self.assertNotIn("raw_value", json.dumps(ledger))

    def test_complete_wiring_can_derive_a_total_despite_local_counts(self):
        drawing = {"kind": "single_line", "id": "circuit", "text": "INV3/MPPT1: 3 x 18"}
        feeder = {"kind": "single_line", "id": "panelboard", "text": (
            "Feeder F03 total: 2 strings x 15 modules = 30 modules\n"
            "F03 S05 1 string x 15 modules -> INV-02 MPPT1\nF03 S07 1 string x 15 modules -> INV-02 MPPT2")}
        for source, count in ((drawing, 54), (feeder, 30)):
            for resolver in _RESOLVERS:
                with self.subTest(source=source["id"], route=resolver.__name__):
                    spec, report = self.resolve(resolver, _LOCAL, source)
                    self.assertFalse(report["issues"], report["issues"])
                    self.assertEqual(report["topology"]["module_count"], count)
                    self.assertEqual(report["applied"]["target_dc_kw"], count * 0.425)
                    self.assertNotIn(report["resolved"]["module_count"], {"f1", "f2"})
                    revalidate_equipment(spec, report)
                    self.assertFalse(report["issues"])

    def test_handover_does_not_publish_a_path_like_scope_label(self):
        _, report = self.resolve(resolve_project_inputs, "row_id,module_count\nbay/detail,15\n", _TOTAL)
        self.assertEqual(report["facts"][0]["scope"]["row_id"], "bay/detail")
        ledger, summary = _handover(report)
        self.assertNotIn("bay/detail", json.dumps([ledger, summary]))
        self.assertEqual(summary["local_quantity_count"], 1)
        self.assertEqual(ledger["fact_index"]["f1"]["scope"], {"row_id": None})

    def test_local_links_cannot_complete_partial_wiring_or_inflate_an_independent_sld(self):
        length = {"kind": "design", "id": "length", "text": "Modules per string: 15"}
        drawing = {"kind": "single_line", "id": "circuit", "text": "INV2/MPPT1: 3 x 15"}
        for body in (
            "row_id,module_count,string,inverter,mppt\nD4,15,S1,INV1,1\n",
            "row_id,field,value\nD4,Module count,15\nD4,string_connection,String S1 -> INV1/MPPT 1\n",
            "row_id,field,value\nD4,Module count,15\nD4,feeder_summary,INV1/MPPT 1: 2\n",
        ):
            for resolver in _RESOLVERS:
                with self.subTest(body=body, route=resolver.__name__):
                    _, partial = self.resolve(resolver, body, length, inspect_only=False)
                    self.assert_scope_block(partial)
                    self.assertEqual(partial["topology"], {"modules_per_string": 15})
                    details = [fact for fact in partial["facts"] if fact["source"]["source_id"] == "inventory"]
                    self.assertEqual(len(details), 2)
                    self.assertTrue(all(fact["scope"] == {"row_id": "D4"} for fact in details))
                    _, complete = self.resolve(resolver, body, drawing)
                    self.assertFalse(complete["issues"])
                    self.assertEqual(complete["topology"]["module_count"], 45)
                    self.assertEqual(complete["topology"]["mppt_allocation"], {"inv2/1": 3})
                    self.assertEqual(complete["applied"]["target_dc_kw"], 19.125)
                    local_ids = {fact["id"] for fact in complete["facts"] if fact["scope"].get("row_id")}
                    self.assertEqual(len(local_ids), 2)
                    self.assertFalse(any(local_ids.intersection(fact["depends_on"]) for fact in complete["facts"]))

    def test_local_connections_do_not_replace_independent_network_strings_on_matching_lines(self):
        body = "zone_id,string,inverter,mppt\nZ3,S1,INV1,1\nZ3,S4,INV1,2\n"
        wiring = {"id": "wiring", "kind": "single_line", "text": (
            "| string | inverter | mppt |\n| S2 | INV2 | 1 |\n| S3 | INV2 | 1 |\nModules per string: 15")}
        _, report = self.resolve(resolve_project_inputs, body, wiring)
        self.assertFalse(report["issues"] or report["conflicts"])
        self.assertEqual(report["topology"]["module_count"], 30)
        zones = [{"id": "main"}]
        _evidence(zones, [{"id": "inv2"}], report, {}, [])
        self.assertEqual([item["id"] for item in zones[0]["strings"]], ["S2", "S3"])

    def test_partial_feeder_register_cannot_use_local_counts_to_supply_the_missing_total(self):
        body = "feeder_id,module_count,string_count\nF03,15,1\n"
        part = {"kind": "single_line", "id": "circuit", "text": "F03 S05 1 string x 15 modules -> INV-02 MPPT1"}
        for resolver in _RESOLVERS:
            _, report = self.resolve(resolver, body, part, inspect_only=False)
            self.assert_scope_block(report)
            self.assertEqual(report["topology"], {"modules_per_string": 15})

    def test_partial_and_complete_project_counts_with_selected_detail(self):
        strings = {"id": "strings", "kind": "design", "text": "Total strings: 6"}
        length = {"id": "series", "kind": "design", "text": "Modules per string: 15"}
        body = "group,row_id,module_count,modules_per_string\nBlue,R1,12,12\nGold,R1,21,21\n"
        for resolver in _RESOLVERS:
            for group in ("Blue", "Gold"):
                with self.subTest(route=resolver.__name__, group=group):
                    _, partial = self.resolve(resolver, body, strings, group=group, inspect_only=False,
                                              select_sources={"module_count": "inventory"})
                    self.assertEqual(partial["top_decision_question"]["field"], "module_count")
                    self.assertEqual(partial["topology"], {"string_count": 6})
                    self.assertNotIn("target_dc_kw", partial["applied"])
                    _, full = self.resolve(resolver, body, length, strings, group=group)
                    self.assertFalse(full["issues"] or full["conflicts"])
                    self.assertEqual(full["topology"]["module_count"], 90)
                    self.assertEqual(full["applied"]["target_dc_kw"], 38.25)
                    _, disagreement = self.resolve(resolver, body, length, strings, _TOTAL, group=group,
                                                   select_sources={"module_count": "declaration"})
                    self.assertEqual(disagreement["top_decision_question"]["field"], "module_count")
                    self.assertNotIn("module_count", disagreement["resolved"])
                    self.assertNotIn("target_dc_kw", disagreement["applied"])
                    self.assertEqual(len(disagreement["conflicts"]), 1)
                    self.assertIn("Derived value", disagreement["conflicts"][0]["message"])

    def test_local_selection_cannot_resolve_contradictory_project_totals(self):
        conflicting = {"id": "revision", "kind": "design", "text": "Module count: 144"}
        _, report = self.resolve(resolve_project_inputs, _LOCAL, _TOTAL, conflicting,
                                 select_sources={"module_count": "inventory"})
        self.assertTrue(report["issues"])
        self.assertNotIn("module_count", report["resolved"])
        self.assertNotIn("target_dc_kw", report["applied"])
        conflict = next(item for item in report["conflicts"] if item["field"] == "module_count")
        self.assertEqual(len(conflict["facts"]), 2)
        self.assertFalse(set(conflict["facts"]) & {"f1", "f2"})
        self.assertNotIn("selected", conflict)

    def test_equipment_and_wiring_conflicts_keep_their_original_citations(self):
        rating = {**_PANEL, "id": "amendment", "text": "Model: PV-425\nModule STC power: 430 Wp"}
        wiring = {"id": "wiring", "kind": "single_line", "text": "Modules per string: 17"}
        for resolver in _RESOLVERS:
            _, report = self.resolve(resolver, _LOCAL, _TOTAL, rating, wiring)
            self.assertEqual({item["field"] for item in report["conflicts"]}, {"module.pnom_wp", "string_count"})
            self.assertEqual(report["top_decision_question"]["field"], "module.pnom_wp")
            self.assertNotIn("target_dc_kw", report["applied"])
            for conflict in report["conflicts"]:
                self.assertFalse({"f1", "f2"} & set(conflict["facts"]))
            count = {"kind": "design", "id": "estimate", "text": "String count: 7"}
            update = {**count, "id": "update", "text": "String count: 8"}
            _, report = self.resolve(resolver, _LOCAL, count, update)
            self.assertEqual(report["top_decision_question"]["field"], "string_count")
            self.assertNotIn("module_count", report["resolved"])
