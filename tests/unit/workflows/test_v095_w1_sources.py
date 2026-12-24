"""Regression tests for source identity, drawing evidence, and feeder reconciliation."""
from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pvsyst_auto.workflows._design_facts_extract import _pdf_blocks, _read_source
from pvsyst_auto.workflows._design_facts_geo import parse_sld_line
from pvsyst_auto.workflows.design_facts import resolve_design_facts
from tests._pdf_stub import ensure_pypdf_or_stub
from tests.unit.workflows.test_v093_multisource_extraction import _ascii_dxf, _lwpoly, _minimal_pdf, _resolved_values


def _sld(source_id, text, **metadata):
    return {"id": source_id, "kind": "single_line", "text": text, **metadata}


class SourceTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.workspace = Path(workspace.name)

    def resolve(self, *sources):
        return resolve_design_facts(self.workspace, {"design_sources": {"sources": list(sources)}})

    def test_unbound_and_stale_pdf_rejected_before_any_extraction(self):
        raw = _minimal_pdf(["BT /F1 10 Tf 50 750 Td (Tilt: 18 deg) Tj ET"])
        (self.workspace / "plan.PDF").write_bytes(raw)
        excerpts = [{"page": 1, "region": "Schedule", "text": "DC capacity: 120 kWp"}]
        stale = hashlib.sha256(raw + b"previous").hexdigest()
        for options, error in (
            ({"excerpts": excerpts}, "sha256"),
            ({"excerpts": excerpts, "sha256": ""}, "sha256"),
            ({"excerpts": excerpts, "sha256": stale}, "SHA-256 mismatch"),
            ({"sha256": stale}, "SHA-256 mismatch"),
        ):
            with self.subTest(options=options), patch.dict("sys.modules", {"pypdf": None}):
                entry = {"id": "plan", "kind": "design", "path": "plan.PDF", **options}
                report = {"sources": []}
                with self.assertRaisesRegex(ValueError, error):
                    _pdf_blocks(raw, entry, report)
                with self.assertRaisesRegex(ValueError, error):
                    _read_source(self.workspace, entry, report)
                self.assertEqual(report, {"sources": []})
                spec, report = self.resolve(entry)
                self.assertEqual(spec, {})
                self.assertEqual(report["facts"], [])
                self.assertEqual(report["sources"], [])
                self.assertEqual(len(report["issues"]), 1)
                issue = report["issues"][0]
                self.assertEqual(issue["field"], "design_sources.sources.plan")
                self.assertIn(error, issue["message"])
                self.assertLess(len(issue["message"]), 160)

    def test_pdf_inspection_and_matched_transcription_keep_distinct_evidence(self):
        raw = _minimal_pdf(["BT /F1 10 Tf 50 750 Td (Tilt: 18 deg) Tj ET",
                            "BT /F1 10 Tf 50 750 Td (Feeder schedule) Tj ET"])
        (self.workspace / "plan.pdf").write_bytes(raw)
        metadata = {"revision": "Rev B", "stage": "as_built", "locator": "Schedule A", "path": "plan.pdf"}
        entry = {"id": "plan", "kind": "single_line", **metadata}
        excerpt = {"page": 2, "region": "Upper right", "text": "INV1/MPPT1: 2 x 20"}
        digest = hashlib.sha256(raw).hexdigest()
        with ensure_pypdf_or_stub():
            _, inspected = self.resolve(entry)
            self.assertEqual(inspected["issues"], [])
            self.assertEqual(inspected["sources"][0]["sha256"], digest)
            matched = dict(entry, sha256=inspected["sources"][0]["sha256"], excerpts=[excerpt])
            blocks = _pdf_blocks(raw, matched, {"warnings": [], "issues": [], "questions": []})
            self.assertEqual([block.text for block in blocks if block.region], [excerpt["text"]])
            _, report = self.resolve(matched)
        self.assertEqual(report["issues"], [])
        self.assertEqual(report["topology"]["module_count"], 40)
        for result in (inspected, report):
            evidence = [fact["source"] for fact in result["facts"] if fact["source"]]
            for record in [result["sources"][0], *evidence]:
                self.assertEqual(record["sha256"], digest)
                for key, value in metadata.items():
                    self.assertEqual(record[key], value)
            tilt = next(fact for fact in result["facts"] if fact["field"] == "tilt")
            self.assertEqual(tilt["status"], "single_line")
            self.assertEqual(tilt["source"]["page"], 1)
            self.assertNotIn("transcription_sha256", tilt["source"])
        for field in ("feeder_summary", "modules_per_string"):
            transcribed = next(fact for fact in report["facts"] if fact["field"] == field)
            self.assertEqual(transcribed["status"], "transcribed")
            source = transcribed["source"]
            self.assertEqual((source["page"], source["region"], source["line"]), (2, "Upper right", 1))
            self.assertEqual(source["transcription_sha256"], hashlib.sha256(excerpt["text"].encode()).hexdigest())

    def test_dxf_overrides_control_geometry_and_remain_in_evidence(self):
        drawing = _ascii_dxf([
            _lwpoly("A01", [(0, 0), (3000, 0), (3000, 2000), (0, 2000)]),
            _lwpoly("A02", [(100, 100), (600, 100), (600, 400), (100, 400)]),
        ], insunits=6)
        raw = drawing.encode("ascii")
        (self.workspace / "roof.dxf").write_bytes(raw)
        metadata = {"dxf_layers": {"boundary": "A01", "exclusions": ["A02"]}, "dxf_unit_scale": 0.01,
                    "revision": "R3", "stage": "design", "sha256": hashlib.sha256(raw).hexdigest()}
        _, report = self.resolve({"id": "roof", "kind": "layout", "path": "roof.dxf", **metadata})
        self.assertEqual(report["issues"], [])
        summary = report["sources"][0]
        self.assertEqual(summary["dxf_summary"]["unit_scale"], 0.01)
        self.assertEqual(set(summary["dxf_summary"]["layers"]), {"A01", "A02"})
        values = _resolved_values(report)
        self.assertEqual(values["gross_area_m2"], 600)
        self.assertEqual(values["exclusion_area_m2"], 15)
        self.assertEqual(values["available_area_m2"], 585)
        for fact in report["facts"]:
            self.assertEqual(fact["source"]["region"], "DXF geometry (roof.dxf)")
        for record in [summary, *(fact["source"] for fact in report["facts"])]:
            for key, value in metadata.items():
                self.assertEqual(record[key], value)

    def test_equivalent_feeders_have_no_invented_string_ids(self):
        for line in ("INV1/MPPT1: 2 x 20", "INV1-MPPT1: 2x20", "inv1/mppt1: 2 X 20",
                     "Inverter 1, MPPT #1 = 2 strings * 20 modules", "1#逆变器 MPPT1: 2串×20块",
                     "逆变器1，MPPT1路：2组串×20片组件"):
            with self.subTest(line=line):
                self.assertEqual(parse_sld_line(line), [("feeder_summary", "INV1/MPPT 1: 2"),
                                                        ("modules_per_string", "20")])
        self.assertEqual(parse_sld_line("INV1/MPPT1: 64 x 200"),
                         [("feeder_summary", "INV1/MPPT 1: 64"), ("modules_per_string", "200")])
        for invalid in ("0 x 20", "65 x 20", "2 x 0", "2 x 201", "2 x 20 m", "9" * 5000 + " x 20"):
            self.assertEqual(parse_sld_line(f"INV1/MPPT1: {invalid}"), [])

    def test_matching_links_and_summary_in_either_order_share_dependencies(self):
        summary = _sld("summary", "INV1/MPPT1: 2 x 20", stage="design", revision="R1")
        links = _sld("links", "String A -> inv1/MPPT 1\n组串 B → 1#逆变器 / MPPT 1")
        for sources in ((summary, links), (links, summary)):
            with self.subTest(first=sources[0]["id"]):
                spec, report = self.resolve(*sources)
                self.assertEqual(report["issues"], [])
                self.assertEqual(report["topology"]["mppt_allocation"], {"inv1/1": 2})
                self.assertEqual(report["topology"]["module_count"], 40)
                self.assertEqual(spec["subarrays"][0]["strings_per_mppt"], [2])
                by_id = {fact["id"]: fact for fact in report["facts"]}
                resolved = {key: by_id[ref] for key, ref in report["resolved"].items()}
                ports = [fact for fact in by_id.values() if fact["field"] in ("feeder_summary", "string_connection")]
                self.assertCountEqual([fact["field"] for fact in ports],
                                      ["string_connection", "string_connection", "feeder_summary"])
                for field in ("string_count", "inverter_count", "used_mppt_count", "strings_per_mppt", "mppt_allocation"):
                    self.assertCountEqual(resolved[field]["depends_on"], [fact["id"] for fact in ports])
                self.assertCountEqual(resolved["module_count"]["depends_on"],
                                      [resolved["modules_per_string"]["id"], resolved["string_count"]["id"]])
                for fact in ports:
                    source = fact["source"]
                    if fact["field"] == "feeder_summary":
                        self.assertEqual((source["source_id"], source["stage"], source["revision"]), ("summary", "design", "R1"))
                    else:
                        self.assertEqual(source["source_id"], "links")
                        self.assertNotIn("stage", source)
                        self.assertNotIn("revision", source)

    def test_duplicate_ports_and_links_are_counted_once_across_sources(self):
        _, report = self.resolve(
            _sld("first", "INV1/MPPT1: 2 x 20\nString S3 -> INV1/MPPT 2"),
            _sld("second", "1#逆变器 MPPT1: 2串×20块\nString s3 -> inv1/MPPT 2\nINV2/MPPT1: 3x20"),
        )
        self.assertEqual(report["issues"], [])
        topology = report["topology"]
        self.assertEqual(topology["mppt_allocation"], {"inv1/1": 2, "inv1/2": 1, "inv2/1": 3})
        self.assertEqual(topology["string_count"], 6)
        self.assertEqual(topology["module_count"], 120)
        self.assertEqual(topology["inverter_count"], 2)
        self.assertEqual(topology["used_mppt_count"], 3)
        self.assertNotIn("strings_per_mppt", topology)
        feeders = [fact["id"] for fact in report["facts"] if fact["field"] == "feeder_summary"]
        self.assertEqual(len(feeders), 3)
        count = next(fact for fact in report["facts"] if fact["id"] == report["resolved"]["string_count"])
        self.assertTrue(set(feeders).issubset(count["depends_on"]))

    def test_contradictory_feeders_or_links_cite_both_documents_without_allocating(self):
        for other in ("INV1/MPPT1: 3 x 20", "String A -> INV1/MPPT 1",
                      "String A -> INV1/MPPT 1\nString B -> INV1/MPPT 1\nString C -> INV1/MPPT 1"):
            with self.subTest(other=other):
                spec, report = self.resolve(_sld("summary", "INV1/MPPT1: 2 x 20"), _sld("other", other))
                self.assertNotIn("subarrays", spec)
                self.assertNotIn("string_count", report["resolved"])
                self.assertNotIn("mppt_allocation", report["topology"])
                self.assertEqual([issue["field"] for issue in report["issues"]], ["feeder_summary"])
                self.assertLess(len(report["issues"][0]["message"]), 160)
                conflict = report["conflicts"][0]
                self.assertEqual(conflict["field"], "feeder_summary")
                cited = [fact for fact in report["facts"] if fact["id"] in conflict["facts"]]
                self.assertEqual({fact["source"]["source_id"] for fact in cited}, {"summary", "other"})
                self.assertEqual(len(cited), len(other.splitlines()) + 1)

    def test_revisions_quantify_inventory_conflict_without_selecting_a_feeder(self):
        inventory = {"id": "list", "kind": "schedule", "stage": "as_built", "revision": "B",
                     "text": "Module model: Lab580\nModule STC power: 580 Wp\nModule count: 40"}
        spec, report = self.resolve(inventory, _sld("installed", "INV1/MPPT1: 2 x 20", stage="as_built", revision="B"),
                                    _sld("old", "Module count: 60\nINV1/MPPT1: 3 x 20", stage="design", revision="A"))
        self.assertNotIn("subarrays", spec)
        impacts = {row["field"]: row for row in report["conflict_impacts"]}
        self.assertNotIn("select_sources", impacts["feeder_summary"]["resolution"])
        choices = impacts["module_count"]["impact_scenarios"]
        self.assertEqual({row["source_id"]: row["installed_dc_kw"] for row in choices}, {"list": 23.2, "old": 34.8})
        self.assertEqual({row["rating_fact_id"] for row in choices}, {report["resolved"]["module.pnom_wp"]})

    def test_feeder_does_not_mask_a_string_connected_to_two_inputs(self):
        spec, report = self.resolve(
            _sld("summary", "INV1/MPPT1: 1 x 20\nINV1/MPPT2: 1 x 20"),
            _sld("first", "String A -> INV1/MPPT 1"),
            _sld("second", "String A -> INV1/MPPT 2"),
        )
        self.assertNotIn("subarrays", spec)
        self.assertNotIn("string_count", report["topology"])
        self.assertEqual([issue["field"] for issue in report["issues"]], ["string_connection"])
        links = [fact["id"] for fact in report["facts"] if fact["field"] == "string_connection"]
        self.assertEqual(len(links), 2)
        self.assertCountEqual(report["conflicts"][0]["facts"], links)

    def test_conflicting_string_length_or_declared_total_blocks_application(self):
        for field, other in (("modules_per_string", "INV1/MPPT1: 2 x 19"), ("string_count", "String count: 3")):
            with self.subTest(field=field):
                spec, report = self.resolve(_sld("summary", "INV1/MPPT1: 2 x 20"), _sld("other", other))
                self.assertNotIn("subarrays", spec)
                self.assertEqual([conflict["field"] for conflict in report["conflicts"]], [field])
                self.assertNotIn(field, report["resolved"])
                self.assertNotIn("module_count", report["resolved"])

    def test_large_counts_stay_compact_and_invalid_summary_has_a_bounded_issue(self):
        feeders = "\n".join(f"INV1/MPPT{port}: 64 x 20" for port in range(1, 21))
        _, report = self.resolve(_sld("feeders", feeders))
        self.assertEqual(report["issues"], [])
        self.assertEqual(report["topology"]["string_count"], 1280)
        self.assertEqual(len([fact for fact in report["facts"] if fact["source"]]), 40)
        _, report = self.resolve(_sld("bad", "feeder_summary: INV1/MPPT 1: " + "9" * 5000))
        self.assertEqual(report["topology"], {})
        self.assertEqual([issue["field"] for issue in report["issues"]], ["feeder_summary"])
        self.assertLess(len(report["issues"][0]["message"]), 160)
