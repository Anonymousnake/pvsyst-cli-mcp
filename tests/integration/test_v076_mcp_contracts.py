"""Published workflow inputs and direct API polling contracts."""
from __future__ import annotations

import asyncio
import unittest

from pvsyst_auto.api.context import create_mcp_server
from pvsyst_auto.api.simulation import pvsyst_run_house_task, pvsyst_run_simulation


class V076McpContractsTests(unittest.TestCase):
    def test_default_workflow_inputs_and_polling_fields(self):
        tools = asyncio.run(create_mcp_server().list_tools())
        schemas = {tool.name: tool.input_schema for tool in tools}
        house = schemas["pvsyst_run_house_task"]
        self.assertLessEqual({"background", "job_id", "spec"}, house["properties"].keys())
        self.assertLessEqual({"auto_layout", "new_project"}, house["$defs"]["HouseTaskRequest"]["properties"].keys())
        simulation = schemas["pvsyst_run_simulation"]["properties"]
        self.assertLessEqual({"background", "job_id", "project", "variant"}, simulation.keys())
        study = schemas["pvsyst_run_feasibility_study"]["$defs"]["FeasibilityStudyRequest"]
        self.assertLessEqual({"pareto", "tmy_synthesis"}, study["properties"].keys())
        self.assertIn("engineering_audits", schemas["pvsyst_export_engineering_delivery"]["properties"])
        self.assertLessEqual({"scada_audit", "tx_thermal"}, schemas["pvsyst_diagnose_results"]["properties"].keys())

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
