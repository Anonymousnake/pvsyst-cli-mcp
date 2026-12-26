import asyncio
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pvsyst_auto.api import simulation
from pvsyst_auto.api.context import create_mcp_server
from pvsyst_auto.workflows._design_facts_geo import compact_pdf_layout_text
from pvsyst_auto.workflows._input_resolution import resolve_project_inputs
from pvsyst_auto.workflows.design_facts import resolve_design_facts
from tests._pdf_stub import ensure_pypdf_or_stub
from tests.unit.workflows.test_v093_multisource_extraction import _minimal_pdf, _resolved_values


_BRIEF = "Parapet height: 0.0 m (parapet_height_m=0.0)\nMinimum design temperature: −10 °C (design_min_temp_c=-10)"
_STORE = SimpleNamespace(workspace=Path.cwd())


def config(text):
    return {"inspect_only": True, "sources": [{"id": "brief", "kind": "design", "text": text}]}


class DocumentIntakeTests(unittest.TestCase):
    def test_mixed_or_incomplete_assignments_cannot_bind_either_label(self):
        for line in (
            "Minimum design temperature: -10 °C (parapet_height_m=0)",
            "Grid export limit: 100 kW (ac_capacity_kw=110)",
            "Installed AC capacity: 110 kW (grid_export_limit_kw=100)",
            "Grid export limit: 100 kW (grid_export_limit_kw=TBD)",
            "Minimum design temperature: -10 °C (design_min_temp_c= )",
            "Minimum design temperature: -10 °C (design_min_temp_c=-10）",
        ):
            with self.subTest(line=line):
                spec, report = resolve_project_inputs(_STORE, {"design_sources": config("Tilt: 12 deg\n" + line)})
                self.assertTrue(report["issues"])
                self.assertEqual(_resolved_values(report), {"tilt": 12})
                self.assertNotIn("auto_sizing", spec)
                invalid = [fact for fact in report["facts"] if fact["status"] == "invalid"]
                self.assertEqual(len(invalid), 1)
                self.assertEqual(invalid[0]["source"]["line"], 2)
                self.assertEqual(invalid[0]["source"]["source_id"], "brief")
                self.assertEqual(invalid[0]["raw_value"], line.split(": ", 1)[1])

    def test_default_mcp_inspection_preserves_cold_and_zero_and_stops_on_conflict(self):
        server = create_mcp_server()
        for text, expected in ((_BRIEF, "inspected"), (_BRIEF.replace("c=-10", "c=-15"), "blocked")):
            with self.subTest(expected=expected), patch.object(simulation, "variant_store", return_value=_STORE):
                response = asyncio.run(server.call_tool("pvsyst_simulate_design", {"spec": {"design_sources": config(text)}}))
                content = response[0] if isinstance(response, tuple) else getattr(response, "content", response)
                result = json.loads("".join(getattr(block, "text", "") for block in content))
                self.assertEqual(result["status"], expected)
                report = result["design_facts"]
                self.assertEqual(_resolved_values(report)["parapet_height_m"], 0)
                facts = [fact for fact in report["facts"] if fact["field"] == "design_min_temp_c"]
                self.assertEqual(facts[0]["source"]["line"], 2)
                self.assertIn("design_min_temp_c=", facts[0]["source"]["text"])
                if expected == "inspected":
                    self.assertEqual(len(facts), 1)
                    self.assertEqual(report["resolved"]["design_min_temp_c"], facts[0]["id"])
                    self.assertEqual(report["project_input"]["auto_sizing"]["min_ambient_c"], -10)
                else:
                    self.assertEqual([fact["value"] for fact in facts], [-10, -15])
                    self.assertEqual(report["conflicts"][0]["facts"], [fact["id"] for fact in facts])
                    self.assertNotIn("design_min_temp_c", report["resolved"])

    def test_multicolumn_pdf_skips_only_ambiguous_section(self):
        stream = "\n".join([
            "BT /F1 10 Tf 50 750 Td (Tilt: 18 deg) Tj",
            "0 -24 Td (Model) Tj 160 0 Td (STC) Tj 100 0 Td (STC) Tj",
            "-260 -14 Td (Module STC power) Tj 160 0 Td (700 W) Tj 100 0 Td (710 W) Tj",
            "-260 -24 Td (Roof width: 25 m) Tj",
            "0 -24 Td (Model) Tj 160 0 Td (MOD-1) Tj 100 0 Td (MOD-2) Tj",
            "-260 -14 Td (Module STC power) Tj 160 0 Td (420 W) Tj 100 0 Td (430 W) Tj ET",
        ])
        raw = _minimal_pdf([stream])
        source = {"id": "sheet", "kind": "datasheet", "equipment": "module", "path": "sheet.pdf"}
        with ensure_pypdf_or_stub(), patch("pvsyst_auto.workflows._design_facts_extract.read_attachment",
                                            return_value=(Path("sheet.pdf"), raw)):
            spec, report = resolve_design_facts(Path.cwd(), {"design_sources": {"module_model": "MOD-2", "sources": [source]}})
            _, unbound = resolve_design_facts(Path.cwd(), {"design_sources": {"sources": [source]}})
        self.assertFalse(unbound["issues"])
        self.assertNotIn("module.pnom_wp", unbound["resolved"])
        self.assertEqual(_resolved_values(unbound)["roof_width_m"], 25)
        self.assertTrue(any("exact model" in warning["message"] for warning in unbound["warnings"]))
        self.assertEqual(report["issues"], [])
        self.assertEqual(spec["tilt"], 18)
        self.assertEqual(_resolved_values(report)["roof_width_m"], 25)
        power = [fact for fact in report["facts"] if fact["field"] == "module.pnom_wp"]
        self.assertEqual([fact["value"] for fact in power], [430])
        self.assertEqual(power[0]["source"]["column"], "MOD-2")
        self.assertEqual(report["warnings"][0]["field"], "design_sources.sources.sheet")
        self.assertRegex(report["warnings"][0]["message"], r"page 1, line \d+")
