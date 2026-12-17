"""MCP protocol schema budget and metadata guardrails for the default tool surface."""
from __future__ import annotations

import asyncio
import json
import re
import unittest

from pvsyst_auto.api.context import (
    DEFAULT_TOOL_GROUPS,
    TOOL_CATEGORY,
    TOOL_GROUPS,
    create_mcp_server,
    resolve_tool_groups,
    tool_names_for_groups,
)

MAX_DEFAULT_TOOLS = 28
EXPECTED_DEFAULT_TOOLS = 24
EXPECTED_CORE_TOOLS = 12
EXPECTED_ALL_TOOLS = 34
EXPECTED_ADMIN_TOOLS = 4
EXPECTED_EXPERT_TOOLS = 6
MAX_TOOLS_LIST_BYTES = 55_000
MAX_DESCRIPTION_CHARS = 1500
MAX_SCHEMA_DEPTH = 10
_CATEGORY_PREFIX_RE = re.compile(r"^\[([^\]]+)\]\s+\S")


def _schema_depth(node: object, depth: int = 0) -> int:
    if isinstance(node, dict):
        if not node:
            return depth
        return max(_schema_depth(v, depth + 1) for v in node.values())
    if isinstance(node, list):
        if not node:
            return depth
        return max(_schema_depth(v, depth + 1) for v in node)
    return depth


class McpSchemaBudgetTests(unittest.TestCase):
    def test_default_tools_schema_budget_and_category_disambiguation(self):
        server = create_mcp_server()
        tools = asyncio.run(server.list_tools())
        names = [tool.name for tool in tools]

        self.assertEqual(len(names), len(set(names)), "Duplicate tool names in tools/list")
        self.assertLessEqual(len(tools), MAX_DEFAULT_TOOLS)
        self.assertEqual(len(tools), EXPECTED_DEFAULT_TOOLS)

        dumped = [tool.model_dump(by_alias=True) for tool in tools]
        total_bytes = len(json.dumps(dumped, ensure_ascii=False).encode("utf-8"))
        self.assertLessEqual(
            total_bytes,
            MAX_TOOLS_LIST_BYTES,
            f"Default tools/list JSON size {total_bytes} exceeds budget {MAX_TOOLS_LIST_BYTES}",
        )

        # Every default category should stay populated after surface slimming.
        self.assertEqual(len(DEFAULT_TOOL_GROUPS), 8)
        self.assertEqual(len(TOOL_GROUPS["Admin & Diagnostics"]), EXPECTED_ADMIN_TOOLS)
        self.assertEqual(len(TOOL_GROUPS["Expert & Low-Level"]), EXPECTED_EXPERT_TOOLS)
        self.assertEqual(
            {grp: len(tool_names_for_groups(resolve_tool_groups(grp))) for grp in (None, "core", "all", "admin", "expert")},
            {
                None: EXPECTED_DEFAULT_TOOLS,
                "core": EXPECTED_CORE_TOOLS,
                "all": EXPECTED_ALL_TOOLS,
                "admin": EXPECTED_ADMIN_TOOLS,
                "expert": EXPECTED_EXPERT_TOOLS,
            },
        )
        all_tools = asyncio.run(create_mcp_server(tool_groups="all").list_tools())
        self.assertEqual(len(all_tools), EXPECTED_ALL_TOOLS)

        for tool in tools:
            desc = (tool.description or "").strip()
            self.assertTrue(desc, f"{tool.name} is missing a description")
            self.assertLessEqual(
                len(desc),
                MAX_DESCRIPTION_CHARS,
                f"{tool.name} description ({len(desc)} chars) exceeds {MAX_DESCRIPTION_CHARS}",
            )
            match = _CATEGORY_PREFIX_RE.match(desc)
            self.assertIsNotNone(match, f"{tool.name} description missing [Category] prefix: {desc[:80]!r}")
            self.assertEqual(
                match.group(1),
                TOOL_CATEGORY[tool.name],
                f"{tool.name} category tag mismatch",
            )

        for tool in [*tools, *all_tools]:
            schema = tool.model_dump(by_alias=True)["inputSchema"]
            self.assertIsInstance(schema, dict, tool.name)
            self.assertTrue(schema, f"{tool.name} has an empty inputSchema")
            depth = _schema_depth(schema)
            self.assertLessEqual(
                depth,
                MAX_SCHEMA_DEPTH,
                f"{tool.name} inputSchema nesting depth {depth} exceeds {MAX_SCHEMA_DEPTH}",
            )


MAX_COMPACT_RESPONSE_BYTES = 8_192


class ResponseCompactionBudgetTests(unittest.TestCase):
    def test_universal_key_ordering_surfaces_high_signal_keys_first(self):
        from pvsyst_auto._response_compact import order_response_keys

        scrambled = {
            "preview": {"a": 1},
            "diff": "big diff",
            "candidates": [{"label": "c1"}],
            "custom_mid": "keep",
            "artifacts": {"csv": "out.csv"},
            "metrics": {"e_grid": 100.0},
            "warnings": ["w1"],
            "issues": [],
            "status": "completed",
        }
        ordered = order_response_keys(scrambled)
        keys = list(ordered.keys())
        self.assertEqual(keys[:5], ["status", "issues", "warnings", "metrics", "artifacts"])
        self.assertEqual(keys[5], "custom_mid")
        self.assertEqual(keys[6:], ["preview", "diff", "candidates"])

        # Exercise real MCPServer.call_tool JSON wire serialization so neither decorator removal
        # nor SDK key-reordering can slip past this guardrail.
        import os
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as td:
            fake_cli = Path(td) / "PVsystCLI.exe"
            fake_cli.write_bytes(b"")
            with patch.dict(os.environ, {"PVSYST_WORKSPACE": td, "PVSYST_CLI": str(fake_cli)}):
                server = create_mcp_server(tool_groups="components")
                raw_res = asyncio.run(server.call_tool(
                    "pvsyst_build_sourced_component",
                    {
                        "component_type": "PAN",
                        "new_name": "BadName.PAN",
                        "manufacturer": "",
                        "model": "M",
                        "sources": {"s": {"kind": "manufacturer", "title": "T", "locator": "p1", "text": "PNom 500 W"}},
                        "declarations": [{
                            "field": "PNom", "value": 500, "unit": "W", "source_id": "s",
                            "excerpt": "PNom 500 W", "source_value_text": "500", "source_unit_text": "W",
                        }],
                    },
                ))
        content = raw_res[0] if isinstance(raw_res, tuple) else getattr(raw_res, "content", raw_res)
        wire_text = "".join(getattr(block, "text", "") for block in content)
        wire_obj = json.loads(wire_text)
        wire_keys = list(wire_obj.keys())
        self.assertEqual(wire_keys[:5], ["status", "stage", "dry_run", "component_created", "issues"])
        self.assertLess(wire_keys.index("artifacts"), wire_keys.index("provenance"))

    def test_design_response_compaction_and_horizon_budget(self):
        from pvsyst_auto.workflows.design_helpers import compact_design_response

        pts49 = [[round(-180.0 + i * 7.5, 1), round(3.0 + (i % 7) * 1.5, 1)] for i in range(49)]
        raw = {
            "preview": {
                "horizon": {"source": "pvgis_v5_3", "mode": "profile", "points": pts49},
                "simulation": {"status": "completed", "request": {"x": 1}, "capacity_plan": {"n": 10}},
                "project_preparation": {"status": "prepared", "capacity_plan": {"n": 10}},
                "utility_capacity": {"inverter_count": 2},
                "workspace": {"workspace": "ws", "created_directories": []},
                "native": {"version": "8.1.7"},
            },
            "horizon": {"source": "pvgis_v5_3", "mode": "profile", "points": pts49},
            "metrics": {"e_grid_kwh": 210_000.0, "pr": 0.83},
            "orientations": [{"id": 1, "tilt_deg": 12.0, "azimuth_deg": -45.0}],
            "utility_summary": {"inverter_count": 2, "module_count": 238},
            "artifacts": {"csv": "out.csv"},
            "warnings": [],
            "issues": [],
            "dry_run": False,
            "stage": "completed",
            "status": "completed",
        }
        comp = compact_design_response(dict(raw), verbose=False)
        wire = json.dumps(comp, ensure_ascii=False).encode("utf-8")
        self.assertLessEqual(len(wire), MAX_COMPACT_RESPONSE_BYTES)
        self.assertEqual(list(comp.keys())[:4], ["status", "stage", "dry_run", "issues"])
        self.assertNotIn("horizon", comp["preview"])
        self.assertNotIn("simulation", comp["preview"])
        self.assertIn("utility_capacity", comp["preview"])
        self.assertIn("workspace", comp["preview"])
        self.assertNotIn("points", comp["horizon"])
        self.assertEqual(comp["horizon"]["point_count"], 49)
        self.assertTrue(comp["horizon"]["points_omitted"])
        self.assertEqual(comp["horizon"]["source"], "pvgis_v5_3")

        verb = compact_design_response(dict(raw), verbose=True)
        self.assertEqual(len(verb["horizon"]["points"]), 49)
        self.assertIn("simulation", verb["preview"])
        self.assertEqual(list(verb.keys())[0], "status")

    def test_component_builder_compaction_budget_and_full_source_record(self):
        import tempfile
        from pathlib import Path
        from pvsyst_auto.components.builder import build_sourced_component
        from pvsyst_auto.components.store import ComponentStore

        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "ComposPV" / "PVmodules").mkdir(parents=True)
            store = ComponentStore(ws)
            long_body = (
                "LabSolar LS-650: PNom 650 W, Voc 46.5 V, Isc 17.85 A, Vmp 38.6 V, Imp 16.84 A, "
                "muVocSpec -0.25 %/degC, MuISC 0.045 %/degC, muPmpReq -0.30 %/degC, "
                "Width 1303 mm, Height 2384 mm, Weight 34.5 kg, VMaxIEC 1500 V, NCelS 66 cells. "
                + ("Additional datasheet certification notes and mechanical tolerances. " * 25)
            )
            sources = {"ds": {"kind": "manufacturer", "title": "Lab 650W Datasheet", "locator": "Lab650_rev1.pdf", "text": long_body}}

            def _decl(field, val, unit, excerpt, val_text=None):
                return {
                    "field": field, "value": val, "unit": unit, "source_id": "ds",
                    "excerpt": excerpt, "source_value_text": val_text or str(val), "source_unit_text": unit,
                }

            declarations = [
                _decl("PNom", 650, "W", "PNom 650 W"),
                _decl("Voc", 46.5, "V", "Voc 46.5 V"),
                _decl("ISC", 17.85, "A", "Isc 17.85 A"),
                _decl("Vmp", 38.6, "V", "Vmp 38.6 V"),
                _decl("Imp", 16.84, "A", "Imp 16.84 A"),
                _decl("muVocSpec", -0.25, "%/degC", "muVocSpec -0.25 %/degC"),
                _decl("MuISC", 0.045, "%/degC", "MuISC 0.045 %/degC"),
                _decl("muPmpReq", -0.30, "%/degC", "muPmpReq -0.30 %/degC", "-0.30"),
                _decl("Width", 1303, "mm", "Width 1303 mm"),
                _decl("Height", 2384, "mm", "Height 2384 mm"),
                _decl("Weight", 34.5, "kg", "Weight 34.5 kg"),
                _decl("VMaxIEC", 1500, "V", "VMaxIEC 1500 V"),
                _decl("NCelS", 66, "cells", "NCelS 66 cells"),
            ]
            dry = build_sourced_component(
                store, component_type="PAN", new_name="Budget650.PAN",
                manufacturer="LabSolar", model="LS-650", sources=sources, declarations=declarations,
                dry_run=True,
            )
            self.assertEqual(dry["status"], "needs_review", dry.get("issues"))
            dry_bytes = len(json.dumps(dry, ensure_ascii=False).encode("utf-8"))
            self.assertLessEqual(dry_bytes, MAX_COMPACT_RESPONSE_BYTES)
            self.assertEqual(list(dry.keys())[:3], ["status", "stage", "dry_run"])
            self.assertNotIn("inherited_fields", dry)
            self.assertIn("inherited_fields_summary", dry)
            self.assertNotIn("inherited_curves", dry)
            self.assertIn("inherited_curves_summary", dry)
            self.assertLessEqual(len(dry["diff"]), 1200)
            self.assertIsInstance(dry["provenance"], list)
            self.assertTrue(dry["provenance"])
            self.assertTrue(all("excerpt" not in p and "sourceID" in p for p in dry["provenance"]))

            created = build_sourced_component(
                store, component_type="PAN", new_name="Budget650.PAN",
                manufacturer="LabSolar", model="LS-650", sources=sources, declarations=declarations,
                dry_run=False, acknowledge_inherited_model=True,
            )
            self.assertTrue(created["component_created"], created.get("issues"))
            created_bytes = len(json.dumps(created, ensure_ascii=False).encode("utf-8"))
            self.assertLessEqual(created_bytes, MAX_COMPACT_RESPONSE_BYTES)
            self.assertNotIn("diff", created)
            self.assertGreater(created["diff_lines"], 10)
            # Persisted .sources.json retains exact SHA-256 and full excerpts for every declaration
            import hashlib
            saved_manifest = json.loads(Path(created["artifacts"]["source_record"]).read_text(encoding="utf-8"))
            actual_sha = hashlib.sha256(Path(created["artifacts"]["component"]).read_bytes()).hexdigest()
            self.assertEqual(saved_manifest["sha256"], actual_sha)
            self.assertEqual(len(saved_manifest["provenance"]), len(declarations))
            by_field = {p["field"]: p for p in saved_manifest["provenance"]}
            for d in declarations:
                self.assertEqual(by_field[d["field"]]["excerpt"], d["excerpt"])

            verb = build_sourced_component(
                store, component_type="PAN", new_name="Budget650V.PAN",
                manufacturer="LabSolar", model="LS-650V", sources=sources, declarations=declarations,
                dry_run=True, verbose=True,
            )
            self.assertIn("inherited_fields", verb)
            self.assertIn("inherited_curves", verb)
            self.assertTrue(any("excerpt" in p for p in verb["provenance"]))

    def test_bess_and_house_compaction_budget(self):
        from pvsyst_auto._response_compact import (
            bess_report_compaction_warnings,
            compact_bess_response,
            compact_house_response,
        )

        cands = [
            {"label": f"cand_{i}", "bess_kwh": float(i * 100), "pcs_kw": 200.0, "npv": 1000.0 - i * 10.0}
            for i in range(36)
        ]
        cands[-1] = {"label": "PV_Only_0kWh", "bess_kwh": 0.0, "pcs_kw": 0.0, "npv": 500.0}
        raw_bess = {
            "status": "completed",
            "best": cands[0],
            "pareto_frontier": [cands[0], cands[25]],
            "candidates": cands,
            "spot_dispatch_telemetry": {
                "label": "cand_0", "strategy": "spot_dp", "dt_hours": 1.0,
                "imp_rates": [0.4] * 8760, "exp_rates": [0.2] * 8760,
                "bess_power_kw": [100.0] * 4380 + [-100.0] * 4380,
                "soc_pct": [50.0] * 8760, "curtailed_kw": [0.0] * 8760,
            },
        }
        comp_bess = compact_bess_response(raw_bess, verbose=False)
        self.assertLessEqual(len(json.dumps(comp_bess).encode("utf-8")), MAX_COMPACT_RESPONSE_BYTES)
        self.assertEqual(comp_bess["candidates_total"], 36)
        self.assertTrue(comp_bess["candidates_truncated"])
        kept_labels = {c["label"] for c in comp_bess["candidates"]}
        self.assertIn("PV_Only_0kWh", kept_labels)
        self.assertIn("cand_25", kept_labels)
        self.assertEqual(len(comp_bess["candidates"]), 12)  # Top-10 + Pareto #25 + baseline
        self.assertNotIn("spot_dispatch_telemetry", comp_bess)
        self.assertEqual(comp_bess["spot_dispatch_telemetry_summary"]["steps"], 8760)
        rep_warns = bess_report_compaction_warnings(comp_bess)
        self.assertEqual(len(rep_warns), 2)
        self.assertTrue(any("spot_dispatch_telemetry" in w for w in rep_warns))
        # Raw series length counts time slots (including exp_rates / NaN slots), not only finite samples.
        nan_bess = compact_bess_response({
            "status": "completed",
            "spot_dispatch_telemetry": {"label": "x", "strategy": "spot_dp", "dt_hours": 1.0, "exp_rates": [0.1, float("nan"), 0.2]},
        })
        self.assertEqual(nan_bess["spot_dispatch_telemetry_summary"]["steps"], 3)

        raw_house = {
            "runs": [{"attempt": 1, "status": "returned", "native": {"seconds": 4.2, "transient_retries": 0, "warnings": [], "diagnostics": "X" * 5000}}],
            "scene_preflight": {"status": "ready", "issues": [], "table_count": 10, "tables": [{"pts": [1, 2, 3]}] * 100},
            "metrics": {"e_grid": 12000.0},
            "phase": "completed",
            "status": "completed",
        }
        comp_house = compact_house_response(raw_house, verbose=False)
        self.assertEqual(list(comp_house.keys())[:3], ["status", "phase", "metrics"])
        self.assertEqual(comp_house["runs"][0]["native"]["seconds"], 4.2)
        self.assertEqual(comp_house["runs"][0]["native"]["transient_retries"], 0)
        self.assertNotIn("diagnostics", comp_house["runs"][0]["native"])
        self.assertNotIn("tables", comp_house["scene_preflight"])

        from pvsyst_auto._response_compact import compact_feasibility_response
        pareto_cands = [{"candidate_index": i, "npv": 1000.0 - i} for i in range(30)]
        comp_feas = compact_feasibility_response({
            "pareto_optimization": {
                "all_candidates": pareto_cands,
                "pareto_front": [pareto_cands[0], pareto_cands[22]],
                "champions": {"best_lcoe": pareto_cands[28]},
            },
            "executive_summary": {"npv": 1000.0},
            "status": "completed",
        })
        self.assertEqual(list(comp_feas.keys())[:2], ["status", "executive_summary"])
        po = comp_feas["pareto_optimization"]
        self.assertEqual(po["candidates_total"], 30)
        self.assertTrue(po["candidates_truncated"])
        kept_idx = {c["candidate_index"] for c in po["all_candidates"]}
        self.assertEqual(kept_idx, set(range(10)) | {22, 28})


if __name__ == "__main__":
    unittest.main()
