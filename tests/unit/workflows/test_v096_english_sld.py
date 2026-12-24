import hashlib
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pvsyst_auto.workflows._design_facts_geo import parse_sld_line
from pvsyst_auto.workflows._input_resolution import resolve_project_inputs
from pvsyst_auto.workflows.design_facts import resolve_design_facts
from tests._pdf_stub import ensure_pypdf_or_stub
from tests.unit.workflows.test_v093_multisource_extraction import _minimal_pdf


def schedule(count, *, last_port=None, feeder="F01"):
    lines = [f"Feeder {feeder} total: {count} strings x 18 modules = {18 * count} modules"]
    for index in range(count, 0, -1):
        port = last_port if index == 9 and last_port else index
        lines.append(f"{feeder} S{index:02d} 1 string x 18 modules -> INV-01 MPPT{port}")
    return "\n".join(lines)


def drawing(revision, text):
    return {"id": f"E17-{revision}", "kind": "single_line", "revision": revision, "text": text}


def resolve(*sources, **options):
    return resolve_design_facts(Path.cwd(), {"design_sources": {"sources": list(sources), **options}})


class EnglishFeederTests(unittest.TestCase):
    def test_partial_or_duplicate_registers_never_certify_wiring(self):
        total, second, first = schedule(2).splitlines()
        for lines, expected in (([first, second], None), ([total, first], "string_count"),
                                ([total, first, first], "string_count"),
                                ([total, first, second, second], "string_connection"),
                                ([first, first], "string_connection")):
            with self.subTest(lines=lines):
                source = drawing("A", "\n".join(lines))
                config = {"inspect_only": True, "sources": [source]}
                spec, report = resolve_project_inputs(SimpleNamespace(workspace=Path.cwd()), {"design_sources": config})
                self.assertNotIn("subarrays", spec)
                self.assertNotIn("mppt_allocation", report["decisions"])
                self.assertNotIn("used_mppt_count", report["topology"])
                self.assertTrue(report["review_required"])
                links = [fact for fact in report["facts"] if fact["field"] == "string_connection"]
                self.assertEqual(len(links), len(lines) - int(total in lines))
                if expected:
                    self.assertIn(expected, {item["field"] for item in report["conflicts"]})
                    self.assertTrue(report["issues"])
                else:
                    self.assertFalse(report["issues"])
                    self.assertTrue(any("feeder total" in item["message"] for item in report["questions"]))

    def test_partial_revisions_cannot_complete_each_other(self):
        total, second, first = schedule(2).splitlines()
        spec, report = resolve(drawing("A", total + "\n" + first), drawing("B", total + "\n" + second))
        self.assertNotIn("subarrays", spec)
        self.assertNotIn("mppt_allocation", report["resolved"])
        self.assertEqual([item["field"] for item in report["conflicts"]], ["string_count", "string_count"])
        facts = {fact["id"]: fact for fact in report["facts"]}
        for conflict in report["conflicts"]:
            self.assertEqual(len({facts[ref]["source"]["source_id"] for ref in conflict["facts"]}), 1)

    def test_revisions_block_both_quantity_and_terminal_with_physical_citations(self):
        design = drawing("A", schedule(10))
        installed = drawing("B", schedule(9, last_port=10))
        for sources in ((design, installed), (installed, design)):
            spec, report = resolve(*sources)
            self.assertNotIn("subarrays", spec)
            self.assertNotIn("mppt_allocation", report["topology"])
            conflicts = {item["field"]: item for item in report["conflicts"]}
            self.assertEqual(set(conflicts), {"string_count", "module_count", "string_connection"})
            facts = {fact["id"]: fact for fact in report["facts"]}
            terminals = [facts[ref] for ref in conflicts["string_connection"]["facts"]]
            self.assertEqual({fact["value"] for fact in terminals},
                             {"String S09 -> INV-01/MPPT 9", "String S09 -> INV-01/MPPT 10"})
            self.assertEqual({(fact["source"]["source_id"], fact["source"]["line"]) for fact in terminals},
                             {("E17-A", 3), ("E17-B", 2)})
            self.assertTrue(all(fact["scope"]["feeder"] == "F01" for fact in terminals))
            self.assertEqual({facts[ref]["value"] for ref in conflicts["module_count"]["facts"]}, {180, 162})

    def test_corroboration_does_not_multiply_inventory_and_ports_sort_numerically(self):
        spec, report = resolve(drawing("A", schedule(10)), drawing("B", schedule(10).replace(" x ", " × ")))
        self.assertEqual(report["issues"], [])
        self.assertEqual(report["topology"]["module_count"], 180)
        self.assertEqual(spec["subarrays"][0]["strings_per_mppt"], [1] * 10)
        self.assertEqual(list(report["topology"]["mppt_allocation"]), [f"inv-01/{port}" for port in range(1, 11)])
        spec, report = resolve(drawing("A", schedule(10).splitlines()[0]))
        self.assertEqual(report["topology"], {"string_count": 10, "modules_per_string": 18, "module_count": 180})
        self.assertNotIn("subarrays", spec)
        self.assertFalse(any(fact["field"] == "string_connection" for fact in report["facts"]))

    def test_bounds_product_scope_and_english_chinese_parity(self):
        row = "F01 S09 1 string x 18 modules -> INV-01 MPPT9"
        for invalid in (row.replace("1 string", "2 strings"), row.replace("18", "201"), row + " notes",
                        row.replace("MPPT9", "MPPT0"), "Feeder F01 total: 9 strings x 18 modules = 180 modules"):
            with self.subTest(invalid=invalid):
                _, report = resolve(drawing("bad", invalid))
                self.assertTrue(report["issues"])
                self.assertFalse(report["topology"])
        _, mixed = resolve(drawing("mix", schedule(1) + "\n" + schedule(1, feeder="F02")))
        self.assertTrue(mixed["issues"])
        self.assertNotIn("string_count", mixed["resolved"])
        english = parse_sld_line(row)
        self.assertIn(parse_sld_line("组串 S09 → 逆变器 INV-01 / MPPT 9")[0], english)
        _, report = resolve(drawing("A", row), drawing("B", "组串 S09 → 逆变器 INV-01 / MPPT 10"))
        self.assertEqual(report["conflicts"][0]["field"], "string_connection")

    def test_pdf_page_and_hash_bound_transcription_are_distinct(self):
        raw = _minimal_pdf(["BT /F1 10 Tf 50 750 Td (F01 S01 1 string x 18 modules -> INV-01 MPPT1) Tj ET",
                            "BT /F1 10 Tf 50 750 Td (Detail B) Tj ET"])
        source = {"id": "E17", "kind": "single_line", "path": "plan.pdf",
                  "excerpts": [{"page": 2, "region": "B", "text": "F01 S02 1 string x 18 modules -> INV-01 MPPT2"}]}
        with ensure_pypdf_or_stub(), patch("pvsyst_auto.workflows._design_facts_extract.read_attachment",
                                            return_value=(Path("plan.pdf"), raw)):
            _, bad = resolve(dict(source, sha256="0" * 64))
            self.assertIn("SHA-256 mismatch", bad["issues"][0]["message"])
            self.assertFalse(bad["facts"])
            _, report = resolve(dict(source, sha256=hashlib.sha256(raw).hexdigest()))
        links = [fact for fact in report["facts"] if fact["field"] == "string_connection"]
        self.assertEqual([(fact["source"]["page"], fact["status"]) for fact in links], [(1, "single_line"), (2, "transcribed")])
        self.assertNotIn("transcription_sha256", links[0]["source"])
        self.assertIn("transcription_sha256", links[1]["source"])
        self.assertTrue(report["review_required"])
