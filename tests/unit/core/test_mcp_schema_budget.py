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

MAX_DEFAULT_TOOLS = 32
EXPECTED_DEFAULT_TOOLS = 28
EXPECTED_CORE_TOOLS = 12
EXPECTED_ALL_TOOLS = 76
EXPECTED_ADMIN_TOOLS = 4
EXPECTED_EXPERT_TOOLS = 44
MAX_TOOLS_LIST_BYTES = 80_000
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

        dumped = [tool.model_dump() for tool in tools]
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
            schema = getattr(tool, "input_schema", None) or tool.model_dump().get("inputSchema") or {}
            depth = _schema_depth(schema)
            self.assertLessEqual(
                depth,
                MAX_SCHEMA_DEPTH,
                f"{tool.name} inputSchema nesting depth {depth} exceeds {MAX_SCHEMA_DEPTH}",
            )


if __name__ == "__main__":
    unittest.main()
