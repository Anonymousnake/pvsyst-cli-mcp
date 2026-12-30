"""Licensed PVsystCLI 8.1.7.49382 acceptance: original documents to isolated receiver."""

from io import BytesIO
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

from pvsyst_auto import domain
from pvsyst_auto.bootstrap import build_service
from pvsyst_auto.decision import TariffSchedule
from pvsyst_auto.delivery.integrity import verify_archive
from pvsyst_auto.native.cli import PVsystCLI
from pvsyst_auto.native.engine import WindowsEngine
from tests.support import plant
from tests.support.plant import components, documents


class VerticalSliceTests(unittest.TestCase):
    def setUp(self):
        self.assert_no_process()
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.executable = Path(os.environ["ProgramFiles"]) / "PVsyst8.1.7" / "PVsystCLI.exe"
        self.scope = "campus-" + uuid4().hex
        engine = WindowsEngine(self.executable, self.root / "designer")
        self.service = build_service(engine)
        self.profile = engine.transport.profile
        self.original_profile = self.profile_settings()
        self.addCleanup(self.check_profile)
        self.addCleanup(self.assert_no_process)
        self.launched = []
        dispatch = PVsystCLI.dispatch

        def record(transport, simulation, resumed):
            self.launched.append(simulation.workspace)
            return dispatch(transport, simulation, resumed)

        dispatch_patch = patch.object(PVsystCLI, "dispatch", record)
        dispatch_patch.start()
        self.addCleanup(dispatch_patch.stop)

    def assert_no_process(self):
        listing = subprocess.check_output(["tasklist", "/FI", "IMAGENAME eq PVsystCLI.exe", "/FO", "CSV", "/NH"])
        self.assertNotIn(b'"pvsystcli.exe"', listing.lower())

    def profile_settings(self):
        return re.sub(r"(?m)^NRun=\d+\r?$", "NRun=", self.profile.read_text(encoding="utf-16"))

    def check_profile(self):
        self.assertFalse(self.profile.with_suffix(".ini.pending").exists())
        self.assertTrue(self.profile_settings() == self.original_profile, "Admin profile was not restored")

    def check_receipt(self, receipt, *, devices, tilt):
        model = receipt.execution.model
        self.assertEqual(receipt.saved_model.model_id, model.model_id)
        self.assertEqual(receipt.saved_model.topology, model.spec.wiring.topology)
        self.assertEqual(len(receipt.saved_model.inverters), devices)
        self.assertEqual(len(receipt.saved_model.topology.strings), devices * 3)
        self.assertEqual(receipt.saved_model.losses, model.losses)
        self.assertEqual(model.spec.planes[0].tilt_deg, tilt)
        self.assertEqual(model.spec.planes[0].azimuth_deg, 0)
        self.assertEqual(receipt.readback.sfi_variables.count("viWindVel"), 1)
        series = {channel.variable: channel for channel in receipt.readback.series}
        for variable, unit in (("E_Grid", "kWh"), ("EOutInv", "kWh"), ("WindVel", "m/s")):
            self.assertEqual(series[variable].unit, unit)
            self.assertEqual(len(series[variable].samples), 8760)
            self.assertEqual(series[variable].timestamps_utc, series["E_Grid"].timestamps_utc)
        self.assertEqual(series["WindVel"].samples, (2., 3., 4.) * 2920)
        grid = series["E_Grid"].samples
        excess = sum(export > output + 0.001 or output > 20 * devices + 0.001
                     for export, output in zip(grid, series["EOutInv"].samples, strict=True))
        self.assertEqual(excess, 0)
        self.assertGreater(math.fsum(grid), 0)
        print(f"{model.spec.family} {tilt} deg: {math.fsum(grid):.6f} kWh, AC excess {excess} h", flush=True)

    def export_and_replay(self, result):
        self.assertEqual(result.outcome, domain.Withheld(("independent_review_required",)))
        self.assertEqual(result.permitted_uses, ("compare",))
        original = tuple(self.launched)
        archive = self.service.export_study(result)
        self.assertEqual(tuple(self.launched), original)
        with ZipFile(BytesIO(archive)) as package:
            for receipt in self.service.get_results(result):
                prefix = f"runs/{receipt.run_id}/native/"
                self.assertEqual(package.read(prefix + "Field.SFI").count(b"viWindVel"), 1)
        receiver = self.root / "receiver"
        self.assertFalse(receiver.exists())
        independent = build_service(WindowsEngine(self.executable, receiver))
        report = independent.verify_study(archive, replay=True)
        self.assertTrue(report["verified"] and report["replayed"])
        self.assertEqual(report["verification"], dict(
            archive_integrity="passed", source_anchors="passed", machine_reconstruction="passed",
            documentary_review="unreviewed", engineering_recomputation="passed", native_replay="passed"))
        self.assertEqual(report["disclosure"]["review_status"], "unreviewed")
        self.assertEqual(report["disclosure"]["bundle_id"], result.plan.policy.ledger.bundle_id)
        self.assertEqual(report["replay_parity"], "0.0000%")
        self.assertEqual(set(report["holds"]), {hold.code for hold in result.holds.holds})
        self.assertIsNone(report["selected_id"])
        replays = self.launched[len(original):]
        self.assertEqual(len(replays), len(original))
        self.assertTrue(all(path.is_relative_to(receiver / "replay") for path in replays))
        self.assertEqual(len(set(self.launched)), len(self.launched))
        self.check_profile()
        print(f"{len(replays)} isolated native replay(s): {report['replay_parity']} hourly deviation", flush=True)
        return archive

    def test_as_built_ground_and_authorized_tilt_revision(self):
        authorization = ("Acquire the installed field. Retain wiring and revise South from 18 to 20 degrees. "
                         "Authorize launch, comparison, recommendation, construction and quotation for E_Grid.")
        originals = documents(authorization=authorization)
        packet = plant.bound_inspection(self.scope, originals)
        self.assertEqual(packet.assurance_level, "operator_interpreted")
        prepared = components(self.service, packet)
        plan = self.service.plan_design(packet, prepared, purpose="as_built", mapped_wind=True)
        base = self.service.execute_plan(plan, plan_sha256=plan.plan_sha256)
        parent, = self.service.get_results(base)
        self.assertIsInstance(parent.execution.model.spec.wiring, domain.InstalledWiring)
        self.check_receipt(parent, devices=54, tilt=18)
        spec = parent.execution.model.spec
        child = plant.bound_inspection(self.scope, originals, parent=parent, objective="E_Grid")
        self.assertEqual(child.deltas[0].base_ref, parent.run_id)
        revision = self.service.plan_revision(child, prepared, parent=parent, budget=2, mapped_wind=True)
        result = self.service.execute_plan(revision, plan_sha256=revision.plan_sha256)
        previous, revised = self.service.get_results(result)
        self.assertIs(previous, parent)
        self.assertEqual(revised.execution.model.spec.parent.spec_id, spec.spec_id)
        self.assertEqual(revised.saved_model.topology.strings, parent.saved_model.topology.strings)
        self.assertNotEqual(revised.execution.model.model_id, parent.execution.model.model_id)
        self.assertEqual((result.budget_used, len(self.launched)), (2, 2))
        self.check_receipt(revised, devices=54, tilt=20)
        self.export_and_replay(result)

    def test_new_commercial_roof_and_tariff_only_reprice(self):
        packet = plant.bound_inspection(self.scope, documents(roof=True), roof=True)
        self.assertEqual(packet.assurance_level, "operator_interpreted")
        plan = self.service.plan_design(packet, components(self.service, packet))
        result = self.service.execute_plan(plan, plan_sha256=plan.plan_sha256)
        receipt, = self.service.get_results(result)
        self.assertIsInstance(receipt.execution.model.spec.wiring, domain.ProposedWiring)
        self.assertEqual((result.budget_used, len(self.launched)), (1, 1))
        self.check_receipt(receipt, devices=2, tilt=10)
        archive = self.export_and_replay(result)
        with ZipFile(BytesIO(archive)) as package:
            prefix = f"runs/{receipt.run_id}/native/"
            scene = package.read(prefix + "Field.SHD").decode("utf-8-sig").strip()
            variant = package.read(prefix + "Field.VC0").decode("utf-8-sig")
            self.assertIn(scene, variant)
            self.assertIn("FieldTilt=10.00", variant)
            self.assertIn("FieldAzim=0.00", variant)
            for token in ("DInclin=10.000000", "DAzimut=0.000000", "NoOrient=1", "NModInHeight=6",
                          "NModInWidth=18", "DOrigine=0.000000,0.000000,8.000000"):
                self.assertIn(token, scene)
        study = verify_archive(archive)
        review = self.service.review_inspection(packet, plant.review_payload(packet), trusted=True,
                                                reviewer_id="roof-engineer")
        reviewed = self.service.re_adjudicate_after_review(study, review)
        self.assertEqual(reviewed.adjudication.receipts, result.receipts)
        self.assertEqual(reviewed.adjudication.outcome,
                         domain.Withheld(("comparison_reference_required: no verified margin",)))
        self.assertEqual(reviewed.adjudication.permitted_uses, ("compare",))
        audit = self.service.verify_study(self.service.export_study(reviewed), replay=False)
        self.assertEqual(audit["verification"], dict(
            archive_integrity="passed", source_anchors="passed", machine_reconstruction="passed",
            documentary_review="passed", engineering_recomputation="passed", native_replay="not_requested"))
        self.assertEqual(audit["disclosure"], review.disclosure_summary())
        with patch.object(WindowsEngine, "convert", side_effect=AssertionError("unexpected weather conversion")):
            repriced = self.service.reprice(study, TariffSchedule("USD", -420, 0.18, 0.12))
        self.assertEqual(len(self.launched), 2)
        self.assertNotEqual(study.study_id, repriced.study_id)
        self.assertEqual(self.service.get_results(repriced), (receipt,))
        self.assertEqual(repriced.adjudication.settlement[0].run_id, receipt.run_id)
