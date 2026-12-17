"""Contract & schema checks for v0.76.0 background/polling and nullable entrypoints."""
from __future__ import annotations

import asyncio
import json
import unittest

from pvsyst_auto.api.context import create_mcp_server
from pvsyst_auto.api.simulation import pvsyst_run_house_task, pvsyst_run_simulation


class V076McpContractsTests(unittest.TestCase):
    def test_house_and_simulation_schemas_keep_budget_and_structure(self):
        srv = create_mcp_server()
        tools = asyncio.run(srv.list_tools())
        by_name = {t.name: t for t in tools}
        self.assertEqual(len(tools), 24)
        total_bytes = len(json.dumps([t.model_dump() for t in tools], ensure_ascii=False).encode("utf-8"))
        self.assertLessEqual(total_bytes, 55_000, f"Default schema size {total_bytes} exceeded 55000")

        house_schema = by_name["pvsyst_run_house_task"].input_schema
        house_props = house_schema.get("properties", {})
        self.assertIn("background", house_props)
        self.assertIn("job_id", house_props)
        self.assertIn("spec", house_props)
        # Nullable spec must preserve HouseTaskRequest structure in schema or $defs.
        serialized_house = json.dumps(house_schema, ensure_ascii=False)
        self.assertIn("auto_layout", serialized_house)
        self.assertIn("new_project", serialized_house)

        sim_schema = by_name["pvsyst_run_simulation"].input_schema
        sim_props = sim_schema.get("properties", {})
        self.assertIn("background", sim_props)
        self.assertIn("job_id", sim_props)
        self.assertIn("project", sim_props)
        self.assertIn("variant", sim_props)

    def test_house_task_argument_mutual_exclusion(self):
        with self.assertRaisesRegex(ValueError, "job_id"):
            pvsyst_run_house_task(spec=None, job_id=None)
        with self.assertRaisesRegex(ValueError, "only job_id"):
            pvsyst_run_house_task(job_id="abc123", background=True)
        with self.assertRaisesRegex(ValueError, "only job_id"):
            pvsyst_run_house_task(job_id="abc123", confirm=True)
        with self.assertRaisesRegex(ValueError, "only job_id"):
            pvsyst_run_house_task(job_id="abc123", dry_run=False)

    def test_run_simulation_argument_mutual_exclusion(self):
        with self.assertRaisesRegex(ValueError, "project and variant"):
            pvsyst_run_simulation()
        with self.assertRaisesRegex(ValueError, "project and variant"):
            pvsyst_run_simulation(project="Demo.PRJ")
        with self.assertRaisesRegex(ValueError, "only job_id"):
            pvsyst_run_simulation(project="Demo.PRJ", variant="VC0", job_id="abc123")
        with self.assertRaisesRegex(ValueError, "only job_id"):
            pvsyst_run_simulation(job_id="abc123", background=True)
        with self.assertRaisesRegex(ValueError, "only job_id"):
            pvsyst_run_simulation(job_id="abc123", start_date="2021.01.01")


if __name__ == "__main__":
    unittest.main()
