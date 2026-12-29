"""W4 live acceptance for comparison, holds, surfaces and maintenance extensions."""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timezone
from io import BytesIO, StringIO
import json
import math
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

from mcp import Client

from pvsyst_auto import domain
from pvsyst_auto.bootstrap import build_operations, build_service
from pvsyst_auto.decision import TariffSchedule, adjudicate, settle_columnar_year1
from pvsyst_auto.delivery.integrity import verify_archive
from pvsyst_auto.extensions.bess import BessInputs, settle_bess_year1, sweep_bess_batch
from pvsyst_auto.extensions.bom import ElectricalBom, RouteSegment
from pvsyst_auto.native.cli import PVsystCLI
from pvsyst_auto.native.engine import WindowsEngine
from pvsyst_auto.surface.cli import main
from pvsyst_auto.surface.mcp_server import create_server
from tests.support.plant import comparison_documents, components, documents


def record_dispatch(dispatch, launched):
    def record(transport, simulation, resumed):
        launched.append(simulation.workspace)
        return dispatch(transport, simulation, resumed)

    return record


async def mcp_result(server, study_id):
    async with Client(create_server(server)) as client:
        response = await client.call_tool("pv_results", {"study_id": study_id, "detail": "full"})
    return response.structured_content


def cli_result(server, study_id):
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        code = main(server, ("results", "--study-id", study_id, "--detail", "full"))
    if errors.getvalue():
        raise AssertionError(errors.getvalue())
    return code, json.loads(output.getvalue())


def hold_codes(record):
    return {hold.code for hold in record.holds.holds}


def grid_total(receipt):
    channel = next(item for item in receipt.readback.series if item.variable == "E_Grid")
    return math.fsum(channel.samples)


class W4LiveTests(unittest.TestCase):
    def setUp(self):
        self.assert_no_process()
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        executable = Path(os.environ["ProgramFiles"]) / "PVsyst8.1.7" / "PVsystCLI.exe"
        self.executable = executable
        self.scope = "w4-ground-" + uuid4().hex
        engine = WindowsEngine(executable, self.root / "designer")
        self.service = build_service(engine, extensions=("bess", "bom"))
        self.profile = engine.transport.profile
        self.original_profile = self.profile_settings()
        self.addCleanup(self.check_profile)
        self.addCleanup(self.assert_no_process)
        self.launched = []
        dispatch_patch = patch.object(PVsystCLI, "dispatch", record_dispatch(PVsystCLI.dispatch, self.launched))
        dispatch_patch.start()
        self.addCleanup(dispatch_patch.stop)

    def assert_no_process(self):
        listing = subprocess.check_output(["tasklist", "/FI", "IMAGENAME eq PVsystCLI.exe", "/FO", "CSV", "/NH"])
        self.assertNotIn(b'"pvsystcli.exe"', listing.lower())

    def profile_settings(self):
        return re.sub(r"(?m)^NRun=\d+\r?$", "NRun=", self.profile.read_text(encoding="utf-16"))

    def check_profile(self):
        self.assertFalse(self.profile.with_suffix(".ini.pending").exists())
        self.assertEqual(self.profile_settings(), self.original_profile)

    def check_receipt(self, receipt, *, devices, tilt):
        model = receipt.execution.model
        self.assertEqual(receipt.saved_model.model_id, model.model_id)
        self.assertEqual(receipt.saved_model.topology, model.spec.wiring.topology)
        self.assertEqual(len(receipt.saved_model.inverters), devices)
        self.assertEqual(len(receipt.saved_model.topology.strings), devices * 3)
        self.assertEqual(model.spec.planes[0].tilt_deg, tilt)
        self.assertEqual(model.spec.planes[0].azimuth_deg, 0)
        channels = {item.variable: item for item in receipt.readback.series}
        for variable, unit in (("E_Grid", "kWh"), ("EOutInv", "kWh"), ("WindVel", "m/s")):
            self.assertEqual(channels[variable].unit, unit)
            self.assertEqual(len(channels[variable].samples), 8760)
            self.assertEqual(channels[variable].timestamps_utc, channels["E_Grid"].timestamps_utc)
        excess = sum(export > output + 0.001 or output > 20 * devices + 0.001
                     for export, output in zip(channels["E_Grid"].samples,
                                               channels["EOutInv"].samples, strict=True))
        self.assertEqual(excess, 0)
        self.assertGreater(grid_total(receipt), 0)

    def comparison_plans(self, *, settlement=False):
        installed = self.service.inspect(self.scope, documents())
        installed_components = components(self.service, installed)
        parent = self.service.plan_design(installed, installed_components, purpose="as_built",
                                          mapped_wind=True)
        sources = comparison_documents(self.scope, parent.candidates[0].model.spec)
        if settlement:
            terms = (b"Signed owner settlement agreement\nAccount: Yard\nPeriod: 2025\n"
                     b"Settlement boundary: E_Grid\nSettlement deduction: included\n"
                     b"Import rate: 0.18 USD/kWh\nExport rate: 0.12 USD/kWh")
            sources = tuple(replace(item, kind="settlement", data=terms) if item.kind == "commercial" else item
                            for item in sources)
        proposal = self.service.inspect(self.scope, sources)
        weather = installed.weather()
        alternate = replace(weather, temperature_c=tuple(value + 8.0 for value in weather.temperature_c))
        with self.assertRaisesRegex(ValueError, "weather differs from source packet"):
            self.service.plan_design(installed, installed_components, purpose="as_built", weather=alternate)
        authority, = [fact.fact_id for fact in proposal.batch.facts if fact.field == "authorization"]
        plan = self.service.plan_evidence(proposal, authority_id=authority, purpose="design", budget=2, comparison=True)
        self.assertEqual([item.candidate_id for item in plan.candidates], ["candidate-1", "candidate-2"])
        geometry = [item.model.spec.ledger.cite(item.model.spec.planes[0].geometry_fact_id, "geometry")
                    for item in plan.candidates]
        self.assertEqual([json.loads(fact.normalized)["wiring_loss"] for fact in geometry], [0.015, 0.04])
        self.assertEqual([json.loads(fact.normalized)["tilt_deg"] for fact in geometry], [20, 8])
        self.assertEqual(self.launched, [])
        return plan

    def check_replay(self, result, selected_id):
        original = len(self.launched)
        archive = self.service.export_study(result)
        with ZipFile(BytesIO(archive)) as package:
            for name in ("package.json", "decision.json", "decision.md", "decision.csv"):
                self.assertIn(name, package.namelist())
        receiver = self.root / "receiver"
        independent = build_service(WindowsEngine(self.executable, receiver))
        report = independent.verify_study(archive, replay=True)
        self.assertTrue(report["verified"] and report["replayed"])
        self.assertEqual(report["replay_parity"], "0.0000%")
        self.assertEqual(report["selected_id"], selected_id)
        self.assertEqual(len(self.launched) - original, original)
        self.assertTrue(all(path.is_relative_to(receiver / "replay") for path in self.launched[original:]))
        sealed = verify_archive(archive)
        self.assertEqual(sealed.plan_sha256, result.plan.plan_sha256)
        return archive

    def test_phase3_recommended_delta_archive_and_clean_replay(self):
        plan = self.comparison_plans()
        result = self.service.execute_plan(plan, plan_sha256=plan.plan_sha256)
        self.assertIsInstance(result.outcome, domain.Recommended)
        self.assertEqual(result.outcome.selected_id, "candidate-1")
        self.assertEqual(result.budget_used, 2)
        receipts = self.service.get_results(result)
        self.assertEqual(len(receipts), 2)
        for receipt, tilt in zip(receipts, (20, 8), strict=True):
            self.check_receipt(receipt, devices=54, tilt=tilt)
            self.assertEqual(receipt.saved_model.losses, receipt.execution.model.losses)
        delta = grid_total(receipts[0]) - grid_total(receipts[1])
        self.assertAlmostEqual(result.outcome.margin, delta, places=6)
        archive = self.check_replay(result, "candidate-1")
        with ZipFile(BytesIO(archive)) as package:
            decision = json.loads(package.read("decision.json"))
            self.assertEqual(decision["outcome"]["type"], "Recommended")
            self.assertEqual(decision["outcome"]["selected_id"], "candidate-1")
            for name in ("decision.md", "decision.csv", "package.json"):
                self.assertIn("candidate-1", package.read(name).decode())

    def test_phase3_needs_verification_tie_and_budget_exhaustion_controls(self):
        plan = self.comparison_plans()
        result = self.service.execute_plan(plan, plan_sha256=plan.plan_sha256)
        partial = adjudicate(plan, result.receipts[:1], settlement=(), uncertainty=0.0)
        self.assertIsInstance(partial.outcome, domain.NeedsVerification)
        self.assertEqual(partial.outcome.missing, ("candidate-2",))
        self.assertEqual(partial.outcome.remaining_budget, 1)
        tied = adjudicate(plan, result.receipts, settlement=(), uncertainty=1_000_000_000.0)
        self.assertIsInstance(tied.outcome, domain.Tie)
        self.assertEqual(tied.outcome.candidate_ids, ("candidate-1", "candidate-2"))
        exhausted_policy = replace(plan.policy, budget=1)
        exhausted = domain.StudyPlan(plan.physical_request_sha256, exhausted_policy, plan.candidates,
                                     plan.authority_id, plan.baseline)
        blocked = adjudicate(exhausted, result.receipts[:1], settlement=(), uncertainty=0.0)
        self.assertIsInstance(blocked.outcome, domain.Withheld)
        self.assertIn("budget_exhausted", blocked.outcome.required_evidence)

    def test_d3_zero_loss_basis_blocks_then_authorizes_only_the_child(self):
        packet = self.service.inspect(self.scope, documents())
        prepared = components(self.service, packet)
        design = self.service.plan_design(packet, prepared, purpose="as_built", mapped_wind=True)
        parent_result = self.service.execute_plan(design, plan_sha256=design.plan_sha256)
        parent, = self.service.get_results(parent_result)
        self.assertEqual(parent.observed_loss("IL_Imax").loss_kwh, 0.0)
        child = self.service.inspect(self.scope, documents(parent=parent.execution.model.spec))
        options = dict(parent=parent, budget=2, loss_channel="IL_Imax", mapped_wind=True)
        blocked = self.service.plan_revision(child, prepared, **options)
        self.assertEqual(blocked, domain.Withheld(("baseline_loss_not_observed",)))
        self.assertEqual(len(self.launched), 1)
        basis, = [fact for fact in child.batch.facts if fact.field == "zero_loss_comparison_basis"]
        approved = self.service.plan_revision(child, prepared, zero_loss_comparison_basis=basis.fact_id, **options)
        self.assertEqual(approved.policy.zero_loss_comparison_basis.authority_id, basis.fact_id)
        result = self.service.execute_plan(approved, plan_sha256=approved.plan_sha256)
        self.assertEqual(len(self.launched), 2)
        self.assertNotIn("baseline_loss_not_observed", result.outcome.required_evidence)
        self.assertIsNone(getattr(result.outcome, "selected_id", None))

    def test_d5_roof_sensitivity_holds_survive_api_reports_zip_and_replay(self):
        packet = self.service.inspect(self.scope, documents(roof=True, sensitivity=True))
        plan = self.service.plan_design(packet, components(self.service, packet))
        result = self.service.execute_plan(plan, plan_sha256=plan.plan_sha256)
        expected = {"sensitivity_only", "recommendation_restricted", "construction_restricted",
                    "quotation_restricted"}
        self.assertIsInstance(result.outcome, domain.Withheld)
        self.assertIsNone(getattr(result.outcome, "selected_id", None))
        self.assertEqual(hold_codes(result), expected)
        archive = self.check_replay(result, None)
        with ZipFile(BytesIO(archive)) as package:
            for name in ("package.json", "decision.json", "decision.md", "decision.csv"):
                text = package.read(name).decode()
                self.assertNotIn("selected_id", text)
                for code in expected:
                    self.assertIn(code, text)

    def test_live_receipt_bess_settlement_sweep_and_bom_provenance(self):
        packet = self.service.inspect(self.scope, documents())
        plan = self.service.plan_design(packet, components(self.service, packet), purpose="as_built",
                                        mapped_wind=True)
        result = self.service.execute_plan(plan, plan_sha256=plan.plan_sha256)
        receipt, = self.service.get_results(result)
        grid = next(item for item in receipt.readback.series if item.variable == "E_Grid")
        pv = next(item for item in receipt.readback.series if item.variable == "EArray")
        stamps = tuple(datetime.fromtimestamp(stamp, timezone.utc) for stamp in grid.timestamps_utc)
        inputs = BessInputs(1.0, tuple(index // 24 for index in range(len(stamps))),
                            tuple(int(stamp.weekday() >= 5) for stamp in stamps),
                            tuple(stamp.month for stamp in stamps), tuple(stamp.hour for stamp in stamps),
                            pv.samples, (0.0,) * len(stamps), False)
        schedule = TariffSchedule("USD", -420, 0.18, 0.12)
        baseline = settle_columnar_year1(receipt, schedule=schedule, load=None)
        zero = settle_bess_year1(receipt, schedule=schedule, load=None)
        self.assertAlmostEqual(zero.amount_minor, baseline.amount_minor, places=2)
        sweep = sweep_bess_batch(inputs, ((5.0, 5.0, 3, False), (10.0, 5.0, 3, False)))
        self.assertTrue(sweep.screening and not sweep.verified)
        self.assertIsNone(sweep.selected_id)
        self.assertEqual(len(sweep.results), 2)
        self.assertTrue(all(len(item.energy) == 9 for item in sweep.results))
        model = receipt.execution.model
        strings = model.spec.wiring.topology.strings
        inverters = {item.inverter_id: index for index, item in enumerate(model.inverters)}
        segments = []
        for index, assignment in enumerate(strings):
            end = (float(inverters[assignment.inverter_id]), 10.0, 0.0)
            segments.append(RouteSegment("direct", assignment.string_id, assignment.inverter_id,
                                         (float(index), 0.0, 0.0), end))
        for index, inverter in enumerate(model.inverters):
            start = (float(index), 10.0, 0.0)
            segments.append(RouteSegment("ac", inverter.inverter_id, "main-board", start,
                                         (100.0, 100.0, 0.0)))
        bom = ElectricalBom(model, tuple(segments))
        reversed_bom = ElectricalBom(model, tuple(reversed(segments)))
        self.assertEqual(bom, reversed_bom)
        self.assertEqual(bom.model_id, model.model_id)
        self.assertIsNotNone(bom.dc_cable_m)
        self.assertIsNotNone(bom.ac_cable_m)
        self.assertEqual(len(bom.cable_runs), len(segments))

    def test_cli_and_mcp_return_identical_live_study_parity(self):
        plan = self.comparison_plans(settlement=True)
        priced = self.service.execute_plan(plan, plan_sha256=plan.plan_sha256)
        tariff = TariffSchedule("USD", -420, 0.18, 0.12)
        with self.assertRaisesRegex(ValueError, "single physical receipt"):
            self.service.reprice(priced, tariff)
        expected = tuple(settle_columnar_year1(receipt, schedule=tariff, load=None)
                         for receipt in self.service.get_results(priced))
        self.assertEqual(priced.settlement, expected)
        self.assertEqual(len(self.launched), 2)
        archive = self.service.export_study(priced)
        surface_root = self.root / "surface"
        surface_root.mkdir()
        operations = build_operations(root=surface_root,
                                      provider=WindowsEngine(self.executable, self.root / "surface-native"))
        study = operations.workspace.store(archive)
        code, cli = cli_result(operations, study.study_id)
        mcp = __import__("asyncio").run(mcp_result(operations, study.study_id))
        self.assertEqual(code, 0)
        self.assertEqual(cli, mcp)
        self.assertEqual((cli["status"], cli["scope"], cli["holds"]),
                         ("ok", plan.policy.scope, []))
        self.assertEqual(cli["outcome"]["selected_id"], "candidate-1")
        self.assertEqual(len(cli["settlement"]), 2)
        self.assertEqual(tuple(item["run_id"] for item in cli["settlement"]),
                         tuple(item.run_id for item in priced.settlement))
        self.assertEqual(tuple(item["amount_minor"] for item in cli["settlement"]),
                         tuple(item.amount_minor for item in priced.settlement))


if __name__ == "__main__":
    unittest.main()
