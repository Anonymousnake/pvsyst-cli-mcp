"""Unit tests for v0.44.0 4-tier MCP JSON-Schema compaction, progressive disclosure, and profiles."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import unittest

import jsonschema
from mcp.server.mcpserver.exceptions import ResourceNotFoundError, ToolError
from mcp.shared.exceptions import MCPError

from pvsyst_auto.api._schema_compact import (
    SchemaNotFoundError,
    _build_self_contained_schema,
    _catalog_lock,
    _SCHEMA_CATALOG,
    compact_tool_schema,
    get_schema_by_name_json,
    get_schema_index_json,
)
from pvsyst_auto.api.context import (
    CORE_TOOL_NAMES,
    create_mcp_server,
    resolve_tool_groups,
    tool_names_for_groups,
)


def _walk_schema_nodes(node: object, *, inside_map: bool = False):
    if isinstance(node, dict):
        for k, v in node.items():
            if not inside_map:
                if k in ("const", "default", "enum", "examples"):
                    continue
                yield k, v
                yield from _walk_schema_nodes(v, inside_map=(k in ("properties", "patternProperties", "dependentSchemas")))
            else:
                yield from _walk_schema_nodes(v, inside_map=False)
    elif isinstance(node, list):
        for item in node:
            yield from _walk_schema_nodes(item, inside_map=False)


class TestV044SchemaCompaction(unittest.TestCase):
    def test_lossless_compaction_preserves_nullability_literals_and_property_named_title(self) -> None:
        sample = {
            "type": "object",
            "title": "SampleRoot",
            "properties": {
                "title": {
                    "title": "Title",
                    "anyOf": [{"type": "string"}, {"type": "null"}],
                    "default": None,
                    "description": "Report title field must never be stripped.",
                },
                "mode": {
                    "title": "Mode",
                    "anyOf": [{"enum": ["a", "b"], "type": "string"}, {"type": "null"}],
                    "default": None,
                },
                "literal_cfg": {
                    "title": "LiteralCfg",
                    "type": "object",
                    "const": {"title": "keep_me", "default": None},
                    "default": {"title": "keep_me", "default": None},
                },
                "nested": {
                    "title": "Nested",
                    "anyOf": [{"$ref": "#/$defs/HeavySubModel"}, {"type": "null"}],
                    "default": None,
                    "description": "Heavy nested sub-model.",
                },
            },
            "$defs": {
                "HeavySubModel": {
                    "type": "object",
                    "title": "HeavySubModel",
                    "properties": {
                        f"field_{i}": {
                            "title": f"Field {i}",
                            "anyOf": [{"type": "number"}, {"type": "null"}],
                            "default": None,
                            "description": "A verbose engineering description " * 8,
                        }
                        for i in range(10)
                    },
                }
            },
        }
        out = compact_tool_schema(sample)
        self.assertNotIn("title", out)
        # Property literally named "title" is preserved AND accepts null under Draft 2020-12
        self.assertIn("title", out["properties"])
        self.assertEqual(out["properties"]["title"]["type"], ["string", "null"])
        self.assertNotIn("default", out["properties"]["title"])
        # Enum lifted directly out of nullable anyOf AND accepts None
        self.assertEqual(out["properties"]["mode"]["enum"], ["a", "b", None])
        self.assertEqual(out["properties"]["mode"]["type"], ["string", "null"])
        # Literal const/default dicts are NOT mutated by walker
        self.assertEqual(out["properties"]["literal_cfg"]["const"], {"title": "keep_me", "default": None})
        self.assertEqual(out["properties"]["literal_cfg"]["default"], {"title": "keep_me", "default": None})
        # Deferred nullable sub-model accepts BOTH object and null under Draft 2020-12
        nested = out["properties"]["nested"]
        self.assertEqual(nested["type"], ["object", "null"])
        self.assertIn("pvsyst://schemas/HeavySubModel", nested["description"])
        self.assertIn("field_0", nested["description"])
        self.assertNotIn("$defs", out)

        validator = jsonschema.Draft202012Validator(out)
        validator.validate({"title": None, "mode": None, "nested": None})
        validator.validate({"title": "ok", "mode": "a", "nested": {"field_0": 1.0}})
        with self.assertRaises(jsonschema.ValidationError):
            validator.validate({"mode": "invalid"})

    def test_draft202012_nullability_and_discriminated_unions_across_all_76_tools(self) -> None:
        all_srv = create_mcp_server("all")
        tools = {t.name: t.input_schema for t in asyncio.run(all_srv.list_tools())}

        # 1. Zero stray titles, zero dangling $ref, zero dangling discriminator.mapping across all 76 tools
        for name, schema in tools.items():
            jsonschema.Draft202012Validator.check_schema(schema)
            defs = schema.get("$defs") or {}
            for k, v in _walk_schema_nodes(schema):
                self.assertNotEqual(k, "title", f"Stray title in {name}")
                if k == "$ref":
                    self.assertTrue(str(v).startswith("#/$defs/"))
                    self.assertIn(str(v).split("/")[-1], defs, f"Dangling $ref {v} in {name}")
                elif k == "discriminator" and isinstance(v, dict):
                    for target in (v.get("mapping") or {}).values():
                        if isinstance(target, str) and target.startswith("#/$defs/"):
                            self.assertIn(target.split("/")[-1], defs, f"Dangling discriminator mapping {target} in {name}")

        # 2. Explicit null accepted on optional deferred sub-models (e.g. financial: null)
        jsonschema.Draft202012Validator(tools["pvsyst_evaluate_economics"]).validate({
            "scenarios": [{"label": "S1", "csv_name": "a.csv"}],
            "financial": None,
            "tariff": None,
            "p50_p90": None,
        })

        # 3. Discriminated unions (wall obstacle, household & probability loads) validate cleanly under Draft 2020-12
        jsonschema.Draft202012Validator(tools["pvsyst_run_house_task"]).validate({
            "spec": {
                "new_project": "House.PRJ",
                "variant_name": "V1",
                "year": 2024,
                "house": {"kind": "mesh", "meshes": []},
                "layout": {"tables": []},
                "obstacles": [{"kind": "wall", "name": "W1", "start_m": [0, 0, 0], "end_m": [5, 0, 0], "height_m": 2.0}],
            }
        })
        jsonschema.Draft202012Validator(tools["pvsyst_create_native_load_variant"]).validate({
            "project": "Demo.PRJ",
            "source_variant": "VC0",
            "new_variant": "VC1",
            "load": {"mode": "household", "appliances": []},
        })
        jsonschema.Draft202012Validator(tools["pvsyst_create_native_load_variant"]).validate({
            "project": "Demo.PRJ",
            "source_variant": "VC0",
            "new_variant": "VC1",
            "load": {"mode": "probability", "daily_energy_kwh": 12.0},
        })

    def test_recursive_root_and_self_referencing_defs_resolve_cleanly(self) -> None:
        # Root additionalProperties $ref and self/mutual recursion in resource builder
        root_addl = {
            "type": "object",
            "additionalProperties": {"$ref": "#/$defs/LeafObj"},
            "$defs": {
                "LeafObj": {
                    "type": "object",
                    "properties": {
                        f"k{i}": {"type": "string", "description": "Long engineering description " * 3}
                        for i in range(15)
                    },
                }
            },
        }
        out_addl = compact_tool_schema(root_addl)
        self.assertNotIn("$defs", out_addl)
        self.assertEqual(out_addl["additionalProperties"]["type"], "object")
        self.assertIn("pvsyst://schemas/LeafObj", out_addl["additionalProperties"]["description"])
        jsonschema.Draft202012Validator.check_schema(out_addl)

        with _catalog_lock:
            _SCHEMA_CATALOG["_TestRecA"] = {
                "type": "object",
                "properties": {"b": {"$ref": "#/$defs/_TestRecB"}},
            }
            _SCHEMA_CATALOG["_TestRecB"] = {
                "type": "object",
                "properties": {"a": {"$ref": "#/$defs/_TestRecA"}},
            }
        try:
            rec = _build_self_contained_schema("_TestRecA")
            self.assertIn("_TestRecA", rec["$defs"])
            self.assertIn("_TestRecB", rec["$defs"])
            jsonschema.Draft202012Validator.check_schema(rec)
        finally:
            with _catalog_lock:
                _SCHEMA_CATALOG.pop("_TestRecA", None)
                _SCHEMA_CATALOG.pop("_TestRecB", None)

    def test_profiles_resources_error_codes_determinism_and_prompt_awareness(self) -> None:
        self.assertEqual(len(CORE_TOOL_NAMES), 12)
        self.assertEqual(resolve_tool_groups("core"), ("core",))
        self.assertEqual(tool_names_for_groups(("core",)), CORE_TOOL_NAMES)
        with self.assertRaises(ValueError):
            resolve_tool_groups("core,admin")

        core_srv = create_mcp_server("core")
        def_srv = create_mcp_server()
        all_srv = create_mcp_server("all")

        async def _check() -> None:
            for srv, expected_count, max_wire_bytes in (
                (core_srv, 12, 32_000),
                (def_srv, 28, 65_000),
                (all_srv, 76, 130_000),
            ):
                tools = await srv.list_tools()
                self.assertEqual(len(tools), expected_count)
                wire = json.dumps(
                    [t.model_dump(by_alias=True, exclude_none=True) for t in tools],
                    ensure_ascii=False,
                ).encode("utf-8")
                self.assertLessEqual(len(wire), max_wire_bytes)

            # Deterministic identical index across core vs all server instances
            idx_core = json.loads((await core_srv.read_resource("pvsyst://schemas/index"))[0].content)
            idx_all = json.loads((await all_srv.read_resource("pvsyst://schemas/index"))[0].content)
            self.assertEqual(idx_core["count"], idx_all["count"])
            self.assertGreaterEqual(idx_core["count"], 120)

            # Full schema resource preserves Draft 2020-12 nullability (including const/Literal|None) & resolves all transitive $defs
            fin = json.loads((await def_srv.read_resource("pvsyst://schemas/EconomicsFinancialConfig"))[0].content)
            self.assertEqual(fin["schema"], "EconomicsFinancialConfig")
            jsonschema.Draft202012Validator.check_schema(fin["definition"])
            jsonschema.Draft202012Validator(fin["definition"]).validate({"currency": "USD", "financing": None, "vat": None})
            p50 = json.loads((await def_srv.read_resource("pvsyst://schemas/P50P90Spec"))[0].content)
            jsonschema.Draft202012Validator.check_schema(p50["definition"])
            jsonschema.Draft202012Validator(p50["definition"]).validate({"PlotKind": None})
            jsonschema.Draft202012Validator(p50["definition"]).validate({"PlotKind": 1})

            # Unknown well-formed schema raises SDK ResourceNotFoundError (-32602 on MCP 2026-07-28)
            with self.assertRaises(ResourceNotFoundError):
                await def_srv.read_resource("pvsyst://schemas/NonExistentModelXYZ")

            # Invalid schema name returns -32602 (Invalid Params)
            with self.assertRaises(MCPError) as bad_ctx:
                await def_srv.read_resource("pvsyst://schemas/bad$name!")
            self.assertEqual(bad_ctx.exception.error.code, -32602)

            # Runtime Pydantic v2 validation on deferred sub-model remains strictly enforced
            with self.assertRaises(ToolError) as err_ctx:
                await def_srv.call_tool(
                    "pvsyst_evaluate_economics",
                    {
                        "scenarios": [{"label": "S1", "csv_name": "a.csv", "capex_total": 1000.0}],
                        "financial": {"bogus_unknown_field_xyz": 999},
                    },
                )
            self.assertIn("bogus_unknown_field_xyz", str(err_ctx.exception))

            # Default prompts are profile-aware (explicitly qualify expert tools)
            storage_prompt = await def_srv.get_prompt(
                "design_pv_with_storage", {"project": "Demo.PRJ", "storage_strategy": "self_consumption"}
            )
            storage_txt = "\n".join(m.content.text for m in storage_prompt.messages if hasattr(m.content, "text"))
            self.assertIn("PVSYST_TOOL_GROUPS=all", storage_txt)
            self.assertNotIn("pvsyst_compare_engineering_scenarios", storage_txt)

            diag_prompt = await def_srv.get_prompt(
                "diagnose_and_optimize_simulation", {"project": "Demo.PRJ", "variant": "VC0", "csv_name": "a.csv"}
            )
            diag_txt = "\n".join(m.content.text for m in diag_prompt.messages if hasattr(m.content, "text"))
            self.assertNotIn("pvsyst_clone_variant", diag_txt)
            self.assertNotIn("pvsyst_update_variant_parameters", diag_txt)

        asyncio.run(_check())

        for bad in ("../etc/passwd", "foo/bar", "a" * 81, ""):
            with self.assertRaises(ValueError):
                get_schema_by_name_json(bad)
        with self.assertRaises(SchemaNotFoundError):
            get_schema_by_name_json("NonExistentModelXYZ")
        self.assertIn("EconomicsFinancialConfig", get_schema_index_json())

        # Standalone fresh-process cold read of get_schema_index_json() must never deadlock on import-time registration
        proc = subprocess.run(
            [sys.executable, "-c", "from pvsyst_auto.api._schema_compact import get_schema_index_json; print(len(get_schema_index_json()))"],
            capture_output=True, text=True, timeout=20, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertGreater(int(proc.stdout.strip()), 1000)


if __name__ == "__main__":
    unittest.main()
