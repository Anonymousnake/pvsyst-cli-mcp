"""Public previews must be justified before a licensed simulation can start."""

import asyncio
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mcp import Client

from pvsyst_auto.bootstrap import build_operations
from pvsyst_auto.surface.cli import main
from pvsyst_auto.surface.mcp_server import create_server
from tests.support.correspondence import project_files, review_files, write_sources
from tests.support.offline_engine import OfflineEngine


class CorrespondenceTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.engine = OfflineEngine(self.root)
        self.addCleanup(self.assertEqual, self.engine.starts, [])

    def cli(self, name, **arguments):
        operations = build_operations(root=self.root, provider=self.engine)
        output = StringIO()
        with redirect_stdout(output), patch("sys.stdin", StringIO(json.dumps(arguments))):
            code = main(operations, (name, "--json", "-"))
        self.assertIn(code, (0, 3), output.getvalue()[:500])
        return json.loads(output.getvalue())

    async def mcp(self, name, **arguments):
        operations = build_operations(root=self.root, provider=self.engine)
        async with Client(create_server(operations)) as client:
            result = await client.call_tool(name, arguments)
            self.assertFalse(result.is_error, result.structured_content)
            return result.structured_content

    def comparison(self, scope, packet, budget):
        owners = [fact for fact in packet["facts"] if fact["field"] == "authorization"]
        self.assertEqual(len(owners), 1, packet.get("remedy"))
        return dict(case_id=scope, authority_id=owners[0]["fact_id"], policy_id=packet["policy_id"],
                    candidate_ids=packet["candidate_ids"], evidence_id=packet["evidence_id"], budget=budget)

    def test_two_transports_and_reopened_evidence_preserve_local_geometry_and_restrictions(self):
        for seed, roof, delimiter in ((971, False, " | "), (537, True, " / "), (18761, False, " — ")):
            with self.subTest(seed=seed):
                scope = f"Basin-{seed}"
                files, names, section, tilt = project_files(scope, seed=seed, roof=roof, delimiter=delimiter)
                sources = write_sources(self.root, files, seed)
                packet = self.cli("inspect", project=scope, sources=sources)
                self.assertEqual(packet["status"], "ok", packet.get("remedy"))
                self.assertEqual(set(packet["candidate_ids"]), set(names))
                again = asyncio.run(self.mcp("pv_inspect", evidence_id=packet["evidence_id"]))
                self.assertEqual(again, packet)
                self.assertEqual(any(item["code"] == "sensitivity_only" for item in packet["holds"]), roof)
                request = self.comparison(scope, packet, 2)
                preview = asyncio.run(self.mcp("pv_plan_comparison", **request))
                self.assertEqual(preview["status"], "planned", preview.get("remedy"))
                self.assertEqual(preview["required_starts"], 2, preview.get("message"))
                self.assertEqual(preview["objective"], "E_Grid")
                self.assertEqual(preview["budget_used"], 0)
                operations = build_operations(root=self.root, provider=self.engine)
                plan = operations.workspace.plan(preview["plan_sha256"])
                for candidate in plan.candidates:
                    expected = tilt + (3 if candidate.candidate_id == names[1] else 0)
                    for plane in candidate.model.spec.planes:
                        self.assertEqual(plane.tilt_deg, expected if plane.plane_id == section else tilt)
                    self.assertEqual(candidate.model.holds.prohibits("recommend"), roof)

    def test_zero_starts_supersession_removes_only_the_matching_export_dispute(self):
        for corrected in (False, True):
            with self.subTest(corrected=corrected):
                scope = "TidalWorks"
                files = review_files(scope, seed=849, corrected=corrected)
                sources = write_sources(self.root, files, 122)
                packet = asyncio.run(self.mcp("pv_inspect", project=scope, sources=sources))
                request = self.comparison(scope, packet, 0)
                answer = self.cli("plan-comparison", **request)
                for response in (packet, answer):
                    codes = {item["code"] for item in response["holds"]}
                    self.assertIn("commercial_gap", codes, response.get("remedy"))
                    missing = {item["subject"] for item in response["holds"] if item["code"] == "commercial_gap"}
                    self.assertEqual(missing, {"Renew"}, response.get("remedy"))
                    self.assertEqual("grid_authority" in codes, not corrected, response.get("remedy"))
                    conflicts = [item for item in response["conflicts"] if item["conflict_code"] == "grid_authority"]
                    self.assertEqual(len(conflicts), int(not corrected))
                    self.assertNotIn("plan_sha256", response)
                    self.assertIn("quote", response["remedy"].lower())
                self.assertEqual(answer["required_starts"], 0)
                self.assertEqual(answer["budget_used"], 0)
                self.assertFalse(answer["permitted_uses"])
                self.assertEqual(self.engine.conversions, 0)
                self.assertEqual([fact["normalized"] for fact in packet["facts"] if fact["field"] == "approved_capacity"], [120])

    def test_certificate_and_component_are_joint_constraints_not_permission_to_select(self):
        scope = "Meridian"
        files, names, section, tilt = project_files(scope, seed=231)
        files["site.txt"] = files["site.txt"].replace(b"DST: excluded", b"no DST").replace(b"; Wind: measured", b"")
        files["instruction.txt"] = files["instruction.txt"].replace(b"changes tilt of ", b"set tilt of plane ")
        module = files["cell.PAN"].split(b"Model=")[1].splitlines()[0].decode()
        inverter = files["bridge.OND"].split(b"Model=")[1].splitlines()[0].decode()
        files.pop("supply.csv")
        for current in (12, 8):
            certificate = (f"Signed manufacturer certificate\nProject: {scope}\nSigned by: Elm Works\n"
                           f"Module model: {module}\nSTC Voc: 45 V\nSTC Imp: 9500 mA\n"
                           f"Cell temperature range: -11 to 61 °C\nInverter model: {inverter}\n"
                           f"Terminal operating current: {current} A\nMaximum operating current per MPPT: 30 A\n"
                           "MPPT voltage range: 200 V through 0.95 kV\nAbsolute DC voltage: 1.1 kV")
            files["limits.txt"] = certificate.encode()
            packet = self.cli("inspect", project=scope, sources=write_sources(self.root, files, current))
            self.assertEqual(packet["status"], "ok", packet.get("remedy"))
            claims = {item["field"]: item for item in packet["facts"] if item["source_id"] == "limits.txt"}
            self.assertNotIn("equipment", claims)
            self.assertNotIn("authorization", claims)
            self.assertEqual(claims["terminal_current"]["normalized"], current)
            preview = self.cli("plan-comparison", **self.comparison(scope, packet, 2))
            if current == 12:
                self.assertEqual(preview.get("required_starts"), 2, preview.get("remedy"))
                prepared = self.engine.conversions
            else:
                self.assertEqual(preview.get("required_starts", 0), 0)
                self.assertIn("terminal operating current", str(preview))
                self.assertEqual(self.engine.conversions, prepared)

    def test_safety_mutation_and_wrong_scope_do_not_become_authority(self):
        files, names, section, tilt = project_files("Depository", seed=865)
        files["instruction.txt"] += b"\nUnclassified interlock current shall not exceed 7.3 A."
        sources = write_sources(self.root, files, 732)
        result = self.cli("inspect", sources=sources, project="Depository")
        self.assertEqual(result["status"], "blocked")
        self.assertIn("instruction.txt", result["remedy"])
        self.assertIn("line:", result["remedy"])
        self.assertNotIn("plan_sha256", result)
        wrong = self.cli("inspect", sources=list(reversed(sources)), project="Not-Depository")
        self.assertFalse(any(fact["field"] == "authorization" for fact in wrong.get("facts", ())))
        self.assertEqual(self.engine.conversions, 0)
