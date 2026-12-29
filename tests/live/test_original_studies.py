"""Licensed acceptance through original documents, public operations and a ZIP-only receiver."""

import asyncio
from contextlib import redirect_stdout
from io import BytesIO, StringIO
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

from mcp import Client

from pvsyst_auto.bootstrap import build_operations
from pvsyst_auto.delivery.integrity import verify_archive
from pvsyst_auto.native.cli import PVsystCLI
from pvsyst_auto.native.windows import profile_ini
from pvsyst_auto.surface.cli import main
from pvsyst_auto.surface.mcp_server import create_server
from tests.support.correspondence import project_files, write_sources
from tests.support.loose_plant import write_composite, write_originals


def _profile():
    return re.sub(r"(?m)^NRun=\d+\r?$", "NRun=", profile_ini().read_text(encoding="utf-16"))


async def _mcp(root, name, arguments):
    async with Client(create_server(build_operations(root=root))) as client:
        response = await client.call_tool(name, arguments)
        return response.structured_content


class OriginalStudyTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.assert_idle()
        self.profile = _profile()
        self.addCleanup(self.assert_restored)
        self.dispatches = []
        dispatch = PVsystCLI.dispatch

        def record(transport, simulation, resumed):
            self.dispatches.append(simulation.workspace)
            return dispatch(transport, simulation, resumed)

        tracker = patch.object(PVsystCLI, "dispatch", record)
        tracker.start()
        self.addCleanup(tracker.stop)

    def assert_idle(self):
        listing = subprocess.check_output(["tasklist", "/FI", "IMAGENAME eq PVsystCLI.exe", "/FO", "CSV", "/NH"])
        self.assertNotIn(b'"pvsystcli.exe"', listing.lower())

    def assert_restored(self):
        self.assert_idle()
        self.assertFalse(profile_ini().with_suffix(".ini.pending").exists())
        self.assertTrue(_profile() == self.profile, "Admin settings changed")

    def call(self, root, name, *, mcp=False, **arguments):
        if mcp:
            result = asyncio.run(_mcp(root, name, arguments))
        else:
            output = StringIO()
            with patch("sys.stdin", StringIO(json.dumps(arguments))), redirect_stdout(output):
                code = main(build_operations(root=root), (name[3:].replace("_", "-"), "--json", "-"))
            self.assertIn(code, (0, 3), output.getvalue()[:500])
            result = json.loads(output.getvalue())
        self.assertIn(result["status"], ("ok", "planned", "withheld"), result.get("remedy", result.get("message")))
        return result

    def inspect(self, root, scope, **inputs):
        sources = write_originals(root, scope, **inputs)
        packet = self.call(root, "pv_inspect", project=scope, sources=sources)
        owner, = [fact["fact_id"] for fact in packet["facts"] if fact["field"] == "authorization"]
        binding = dict(case_id=scope, authority_id=owner, evidence_id=packet["evidence_id"])
        return packet, binding

    def execute(self, root, plan, starts):
        self.assertEqual(plan["required_starts"], starts)
        count = len(self.dispatches)
        result = self.call(root, "pv_execute", plan_sha256=plan["plan_sha256"])
        self.assertEqual(len(self.dispatches) - count, starts)
        target = {"study_id": result["study_id"]}
        via_mcp = self.call(root, "pv_results", mcp=True, **target)
        process = subprocess.run([sys.executable, "-B", "-m", "pvsyst_auto", "results", "--json", "-"],
                                 env=dict(os.environ, PVSYST_WORKSPACE=str(root)), cwd=root,
                                 input=json.dumps(target).encode(), capture_output=True, timeout=60)
        self.assertIn(process.returncode, (0, 3), process.stderr[:500])
        self.assertEqual(json.loads(process.stdout), via_mcp)
        for key in ("outcome", "quantities", "settlement", "holds", "budget_used"):
            self.assertEqual(via_mcp[key], result[key])
        self.assertEqual(len(via_mcp["quantities"]), starts)
        name = result["study_id"] + ".zip"
        self.call(root, "pv_export", destination=name, **target)
        return result, (root / name).read_bytes()

    def replay(self, contents):
        study = verify_archive(contents)
        decision = study.adjudication
        runs = [decision.plan.baseline] if decision.plan.baseline else []
        runs.extend(item.receipt for item in decision.receipts)
        before = len(self.dispatches)
        with TemporaryDirectory() as temporary:
            receiver = Path(temporary)
            name = "sealed.zip"
            (receiver / name).write_bytes(contents)
            audit = self.call(receiver, "pv_verify", mode="audit", artifact=name)
            self.assertEqual(audit["scope"], decision.scope)
            self.assertEqual(audit["authority_id"], decision.plan.authority_id)
            self.assertEqual(audit["run_ids"], [item.run_id for item in runs])
            self.assertEqual(len(self.dispatches), before)
            if len(runs) == 1:
                checked = self.call(receiver, "pv_verify", mode="replay", artifact=name, run_id=runs[0].run_id,
                                    request_id=uuid4().hex, allow_single_launch=True, mcp=True)
            else:
                plan = self.call(receiver, "pv_verify", mode="plan_replay", artifact=name, mcp=True,
                                 case_id=audit["scope"], authority_id=audit["authority_id"],
                                 run_ids=audit["run_ids"], budget=len(runs))
                checked = self.call(receiver, "pv_execute", plan_sha256=plan["plan_sha256"])
        self.assertEqual(checked["study_id"], study.study_id)
        self.assertEqual(len(self.dispatches) - before, len(runs))
        self.assertIn("replay", checked["message"].lower())
        print(f"ZIP only: {len(runs)} exact interval replay(s), 0.0000% difference", flush=True)

    def check_native(self, archive, *, roof=False, revision=False, tilt=22, limit=27.5):
        study = verify_archive(archive)
        for binding in study.adjudication.receipts:
            receipt = binding.receipt
            prefix = f"runs/{receipt.run_id}/native/"
            with ZipFile(BytesIO(archive)) as package:
                text = package.read(prefix + ("Field.VC1" if revision else "Field.VC0")).decode("utf-8-sig")
                scene = package.read(prefix + "Field.SHD").decode("utf-8-sig").strip()
            self.assertIn(scene, text)
            model = receipt.execution.model
            self.assertEqual(receipt.saved_model.topology, model.spec.wiring.topology)
            if roof:
                self.assertEqual({plane.azimuth_deg for plane in model.spec.planes}, {-90, 90})
                self.assertEqual(len(receipt.saved_model.inverters), 1)
                self.assertEqual({item.mppt for item in receipt.saved_model.topology.strings}, {1, 2})
                self.assertEqual({item.module_count for item in receipt.saved_model.topology.strings}, {16, 18})
                for token in ("NoOrient=1", "NoOrient=2", "DAzimut=-90.000000", "DAzimut=90.000000"):
                    self.assertIn(token, scene)
                self.assertIn("SubArrayId=0", text)
                self.assertIn("MPPTNode Start;", text)
                self.assertNotIn("PLimGrid=", text)
            else:
                self.assertEqual(model.spec.planes[0].tilt_deg, 24 if revision else tilt)
                self.assertRegex(text, rf"(?m)^\s*PLimGrid={re.escape(str(float(limit)))}0*\s*$")
                self.assertIn("Flags=$05000000", text)
            readings = {item.variable: item.samples for item in receipt.readback.series}
            grid, ac = readings["E_Grid"], readings["EOutInv"]
            self.assertEqual(len(grid), 8760)
            self.assertGreater(math.fsum(grid), 0)
            excess = sum(export > output + .001 or output > (20 if roof else 40) + .001
                         for export, output in zip(grid, ac, strict=True))
            self.assertEqual(excess, 0)
            if not roof:
                self.assertLessEqual(max(grid), limit + .001)
                self.assertGreaterEqual(max(grid), limit - .01)
            print(f"{model.spec.family} {binding.candidate_id}: {math.fsum(grid):.6f} kWh, AC excess {excess} h, "
                  f"planes={len(model.spec.planes)}, PLimGrid={model.spec.intent.export_limit_kw}", flush=True)

    def test_restricted_one_section_change_with_blank_prices_retains_both_measured_runs(self):
        scope = "Quay-" + uuid4().hex
        files, names, section, tilt = project_files(scope, seed=1549, roof=True)
        sources = write_sources(self.root, files, 874)
        packet = self.call(self.root, "pv_inspect", project=scope, sources=sources, mcp=True)
        owner, = [item for item in packet["facts"] if item["field"] == "authorization"]
        self.assertIn("sensitivity_only", {item["code"] for item in packet["holds"]})
        plan = self.call(self.root, "pv_plan_comparison", case_id=scope, authority_id=owner["fact_id"],
                         evidence_id=packet["evidence_id"], policy_id=packet["policy_id"], budget=2,
                         candidate_ids=packet["candidate_ids"])
        self.assertEqual(self.dispatches, [])
        result, archive = self.execute(self.root, plan, 2)
        self.assertEqual(result["status"], "withheld")
        self.assertIsNone(result["outcome"].get("selected_id"))
        self.assertEqual(result["budget_used"], 2)
        self.assertEqual({item["candidate_id"] for item in result["quantities"]}, set(names))
        for binding in verify_archive(archive).adjudication.receipts:
            receipt = binding.receipt
            for plane in receipt.execution.model.spec.planes:
                changed = plane.plane_id == section and binding.candidate_id == names[1]
                self.assertEqual(plane.tilt_deg, tilt + 3 if changed else tilt)
            channels = {item.variable: item.samples for item in receipt.readback.series}
            self.assertEqual(len(channels["E_Grid"]), 8760)
            excess = sum(grid > output + .001 or output > 20.001 for grid, output in
                         zip(channels["E_Grid"], channels["EOutInv"], strict=True))
            self.assertEqual(excess, 0)
            self.assertGreater(math.fsum(channels["E_Grid"]), 0)
            print(f"{binding.candidate_id}: {math.fsum(channels['E_Grid']):.6f} kWh, AC excess {excess} h", flush=True)
        self.replay(archive)

    def test_composite_instruments_and_shuffled_registers_replay_from_audit(self):
        scope = "Alder-" + uuid4().hex
        sources = write_composite(self.root, scope, seed=7183)
        packet = self.call(self.root, "pv_inspect", project=scope, sources=sources, mcp=True)
        owner, = [item for item in packet["facts"] if item["field"] == "authorization"]
        self.assertEqual(owner["source_id"], "Mandate.txt")
        self.assertEqual(set(packet["candidate_ids"]), {"Reed", "Juniper"})
        plan = self.call(self.root, "pv_plan_comparison", case_id=scope, authority_id=owner["fact_id"],
                         evidence_id=packet["evidence_id"], policy_id=packet["policy_id"], budget=2,
                         candidate_ids=packet["candidate_ids"])
        result, archive = self.execute(self.root, plan, 2)
        self.assertEqual(result["outcome"].get("selected_id"), "Juniper", result["outcome"])
        self.assertEqual(len(result["settlement"]), 2)
        with ZipFile(BytesIO(archive)) as package:
            for source in sources:
                original = self.root / source
                self.assertEqual(package.read("evidence/source/" + original.name), original.read_bytes())
        self.check_native(archive, tilt=20, limit=26)
        self.replay(archive)

    def test_ground_export_control_and_child(self):
        scope = "Flint-" + uuid4().hex
        _, binding = self.inspect(self.root, scope)
        plan = self.call(self.root, "pv_plan_design", family="fixed_ground", purpose="design", budget=1,
                         mcp=True, **binding)
        result, archive = self.execute(self.root, plan, 1)
        self.check_native(archive)
        self.replay(archive)
        _, binding = self.inspect(self.root, scope, revision=True)
        change = self.call(self.root, "pv_plan_revision", baseline_run_id=result["run_id"], budget=2,
                           project="Field.PRJ", variant="Field.VC0", year=2023, **binding)
        self.assertTrue(change["changes"])
        child, archive = self.execute(self.root, change, 1)
        self.assertEqual(child["budget_used"], 2)
        self.check_native(archive, revision=True)
        self.replay(archive)

    def test_shared_inverter_on_opposed_roof_planes(self):
        _, binding = self.inspect(self.root, "Works-" + uuid4().hex, roof=True, installed=True)
        plan = self.call(self.root, "pv_plan_design", family="ci_roof", purpose="as_built", budget=1,
                         mcp=True, **binding)
        _, archive = self.execute(self.root, plan, 1)
        self.check_native(archive, roof=True)
        self.replay(archive)

    def test_incremental_npv_and_inclusive_tie_and_withholding(self):
        for case, expected in (("firm", "Recommended"), ("tie", "Tie"), ("withheld", "Withheld"),
                               ("restricted", "Withheld")):
            with self.subTest(case=case):
                root = self.root / case
                root.mkdir()
                restricted = case == "restricted"
                packet, binding = self.inspect(root, "Mill-" + uuid4().hex, economics=case, roof=restricted)
                self.assertEqual(set(packet["candidate_ids"]), {"Copper", "Willow"})
                plan = self.call(root, "pv_plan_comparison", policy_id=packet["policy_id"], budget=2,
                                 candidate_ids=["Willow", "Copper"], mcp=True, **binding)
                result, archive = self.execute(root, plan, 2)
                self.assertEqual(result["outcome"]["type"], expected, result["outcome"])
                self.assertEqual(result["outcome"].get("selected_id"), "Copper" if case == "firm" else None)
                self.assertEqual(len(result["settlement"]), 2)
                if case != "withheld":
                    values = {item["incremental_npv_minor"] for item in result["settlement"]}
                    self.assertEqual(values, {0, -125000})
                if restricted:
                    codes = {item["code"] for item in result["holds"]}
                    self.assertEqual(codes, {"quotation_restricted", "recommendation_restricted",
                                             "construction_restricted", "sensitivity_only"})
                    self.assertEqual(result["holds"], plan["holds"])
                print(f"{case}: {expected}; {result['settlement']}", flush=True)
                self.check_native(archive, roof=restricted)
                self.replay(archive)
