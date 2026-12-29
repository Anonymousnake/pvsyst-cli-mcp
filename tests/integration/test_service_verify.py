"""W3 service and receiver controls, with no licensed executable or user profile."""

from dataclasses import replace
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

from pvsyst_auto import domain
from pvsyst_auto.bootstrap import build_operations, build_service
from pvsyst_auto.decision import TariffSchedule
from pvsyst_auto.delivery.archive import build_archive
from pvsyst_auto.delivery.integrity import verify_archive
from pvsyst_auto.native.engine import WindowsEngine
from pvsyst_auto.surface import invoke
from pvsyst_auto.verify import verify_study
from tests.support.plant import components, documents


class OfflineEngine(WindowsEngine):
    def __init__(self, root):
        self.workspace = root / "work"
        self.profile = root / "profile" / "PVsystCLI.ini"
        self.transport = self
        self.runtime = domain.Runtime("a" * 64, 1)
        self.starts = []
        self.conversions = 0
        self.grid = 8

    def convert(self, station, weather):
        self.conversions += 1
        site = b"Site=Mesa\nTimeZone=-7\nEnd of PVObject pvSite\n"
        met = (b"PVObject_=pvMeteo\nNomF=Station.MET\nSiteM=Mesa\nTimeShiftTotalMin=0\nPasAccum=60\n"
               b"DateDebF=01/01/25 00:00\nDateFinF=31/12/25 23:00\nPVObject_SiteMet=pvSite\n"
               + site + b"End of PVObject pvMeteo\n")
        self.weather = weather
        return met, b"PVObject_=pvSite\n" + site

    def validate(self, runtime, *evidence):
        if evidence:
            return super().validate(runtime, *evidence)
        domain.require(runtime == self.runtime, "unexpected test runtime")

    def dispatch(self, simulation, resumed):
        resumed()
        self.starts.append(simulation.workspace)
        rows = ["date;E_Grid;EOutInv;EArray;IL_Imax;IL_Pmax;GlobInc;WindVel", ";kWh;kWh;kWh;kWh;kWh;W/m2;m/s"]
        for index, line in enumerate(self.weather.wind_m_s):
            stamp = self.stamps[index]
            rows.append(f"{stamp};{self.grid};9;10;0;0;500;{line}")
        simulation.result.write_bytes(("\n".join(rows) + "\n").encode())


def strip_recommendation_hold(artifact):
    decision = artifact.adjudication
    plan = decision.plan
    candidate, = plan.candidates
    binding, = decision.receipts
    holds = domain.HoldSet(tuple(hold for hold in decision.holds.holds if hold.code != "recommendation_restricted"))
    ledger = replace(plan.policy.ledger, holds=holds)
    spec = replace(candidate.model.spec, ledger=ledger, holds=holds)
    execution = replace(candidate.plan, model=replace(candidate.model, spec=spec, holds=holds))
    policy = replace(plan.policy, ledger=ledger, holds=holds)
    altered = replace(plan, policy=policy, candidates=(replace(candidate, plan=execution),))
    receipt = replace(binding.receipt, execution=execution, holds=holds)
    reasons = tuple(reason for reason in decision.outcome.required_evidence
                    if not reason.startswith("recommendation_restricted:"))
    changed = replace(decision, plan=altered, receipts=(replace(binding, receipt=receipt),),
                      holds=holds, outcome=domain.Withheld(reasons))
    return replace(artifact, adjudication=changed, plan_sha256=altered.plan_sha256)


class ServiceVerificationTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.engine = OfflineEngine(Path(temporary.name))
        self.service = build_service(self.engine)

    def inspect(self, **options):
        packet = self.service.inspect("campus", documents(**options))
        rows = packet.document("weather").data.decode().splitlines()[1:]
        self.engine.stamps = tuple(row.partition(",")[0] for row in rows)
        return packet

    def request(self, name, **parameters):
        operations = build_operations(root=self.engine.workspace.parent, provider=self.engine)
        result = invoke(operations, name, parameters)
        self.assertNotIn(result["status"], ("error", "invalid"), result.get("message"))
        return result

    def write_packet(self, packet):
        root = self.engine.workspace.parent
        entries = []
        for item in packet.documents:
            (root / item.name).write_bytes(item.data)
            entries.append(dict(path=item.name, kind=item.kind, revision=item.revision))
        manifest = dict(scope=packet.scope, documents=entries)
        (root / "study.packet.json").write_text(json.dumps(manifest), encoding="utf-8")
        return root

    def test_real_service_continues_across_independent_surface_instances(self):
        packet = self.inspect(roof=True, sensitivity=True)
        root = self.write_packet(packet)
        inspected = self.request("pv_inspect", sources=["study.packet.json"])
        self.assertEqual(inspected["evidence_id"], packet.evidence_id)
        authority, = [item["fact_id"] for item in inspected["facts"] if item["field"] == "authorization"]
        preview = self.request("pv_plan_design", case_id="campus", budget=1, purpose="design", family="ci_roof",
                               authority_id=authority, evidence_id=packet.evidence_id)
        self.assertEqual(preview["status"], "planned", preview.get("remedy"))
        approval = dict(plan_sha256=preview["plan_sha256"], request_id="job-123")
        self.assertEqual(self.request("pv_execute", plan_sha256="0" * 64)["status"], "blocked")
        rates = root / "Rates.txt"
        original = rates.read_bytes()
        rates.write_bytes(original.replace(b"0.08", b"0.09"))
        self.assertEqual(self.request("pv_execute", **approval)["status"], "blocked")
        rates.write_bytes(original)
        self.assertEqual(self.engine.starts, [])
        completed = self.request("pv_execute", **approval)
        self.assertEqual(completed["status"], "withheld", completed.get("remedy"))
        self.assertEqual(self.request("pv_execute", **approval), completed)
        self.assertEqual(self.request("pv_job", job_id="job-123"), completed)
        self.assertEqual(self.request("pv_results", run_id=completed["run_id"])["holds"], completed["holds"])
        self.check_handover(root, completed)
        self.assertEqual((len(self.engine.starts), self.engine.conversions), (1, 1))
        replay = dict(artifact="out.zip", mode="replay", run_id=completed["run_id"], request_id="receiver-1",
                      allow_single_launch=True)
        self.assertEqual(self.request("pv_verify", **dict(replay, run_id="0" * 64))["status"], "blocked")
        self.assertEqual(len(self.engine.starts), 1)
        verified = self.request("pv_verify", **replay)
        self.assertEqual(verified["status"], "withheld", verified.get("remedy"))
        self.assertEqual(verified["holds"], completed["holds"])
        self.assertEqual(self.request("pv_verify", **replay), verified)
        self.assertEqual((len(self.engine.starts), self.engine.conversions), (2, 1))

    def check_handover(self, root, completed):
        tariff = domain.canonical_bytes(TariffSchedule("USD", -420, 0.18, 0.12))
        identity = sha256(tariff).hexdigest()
        (root / "tariffs").mkdir()
        (root / "tariffs" / f"{identity}.json").write_bytes(tariff)
        priced = self.request("pv_price", run_id=completed["run_id"], tariff_id=identity)
        self.assertEqual(priced["status"], "withheld", priced.get("remedy"))
        self.assertNotEqual(priced["study_id"], completed["study_id"])
        self.assertEqual(priced["run_id"], completed["run_id"])
        exported = self.request("pv_export", study_id=priced["study_id"], destination="out.zip")
        self.assertEqual(exported["status"], "ok", exported.get("remedy"))
        audited = self.request("pv_verify", mode="audit", artifact="out.zip")
        self.assertEqual(audited["outcome"], completed["outcome"])
        self.assertEqual(audited["holds"], completed["holds"])
        self.assertNotIn("selected_id", audited["outcome"])

    def test_source_approval_idempotency_export_and_tariff_only_reuse(self):
        packet = self.inspect(roof=True)
        self.assertIs(self.service.inspect("campus", packet.documents, evidence_id=packet.evidence_id), packet)
        changed = tuple(replace(item, data=item.data.replace(b"0.08", b"0.10")) if item.kind == "commercial" else item
                        for item in packet.documents)
        with self.assertRaisesRegex(ValueError, "stale source evidence"):
            self.service.inspect("campus", changed, evidence_id=packet.evidence_id)
        plan = self.service.plan_design(packet.evidence_id, components(self.service, packet))
        for approval in (None, "0" * 64):
            with self.assertRaisesRegex(ValueError, "stale approval"):
                self.service.execute_plan(plan, plan_sha256=approval)
        self.assertEqual(self.engine.starts, [])
        result = self.service.execute_plan(plan, plan_sha256=plan.plan_sha256)
        again = self.service.execute_plan(plan, approved_plan_sha256=plan.plan_sha256)
        self.assertIs(result, again)
        receipt, = self.service.get_results(plan.plan_sha256)
        self.assertEqual(receipt.execution.execution_id, plan.candidates[0].plan.execution_id)
        self.assertEqual(result.budget_used, 1)
        archive = self.service.export_study(result)
        study = verify_archive(archive)
        priced = self.service.reprice(study, TariffSchedule("USD", -420, 0.18, 0.08))
        updated = self.service.reprice(priced, TariffSchedule("USD", -420, 0.18, 0.10))
        self.assertNotEqual(priced.study_id, updated.study_id)
        self.assertEqual(updated.adjudication.settlement[0].amount_minor, 8760 * 8 * 10)
        self.assertEqual(self.service.get_results(updated), (receipt,))
        sealed = self.service.export_study(updated)
        report = verify_study(sealed, provider=self.engine, replay=False)
        self.assertEqual(report["study_id"], updated.study_id)
        self.assertFalse(report["replayed"])
        self.assertIsNone(report["replay_parity"])
        self.assertEqual((len(self.engine.starts), self.engine.conversions), (1, 1))

    def test_d3_verified_zero_stops_before_challenger_unless_independently_authorized(self):
        packet = self.inspect()
        prepared = components(self.service, packet)
        plan = self.service.plan_design(packet, prepared, purpose="as_built")
        result = self.service.execute_plan(plan, plan_sha256=plan.plan_sha256)
        parent, = self.service.get_results(result)
        loss = parent.observed_loss("IL_Imax")
        self.assertEqual(loss.loss_kwh, 0.0)
        self.assertGreater(loss.denominator_kwh, 0)
        child = self.inspect(parent=parent.execution.model.spec)
        options = dict(parent=parent, budget=2, loss_channel="IL_Imax")
        blocked = self.service.plan_revision(child, prepared, **options)
        self.assertEqual(blocked, domain.Withheld(("baseline_loss_not_observed",)))
        self.assertEqual((len(self.engine.starts), self.engine.conversions), (1, 1))
        basis, = [item for item in child.batch.facts if item.field == "zero_loss_comparison_basis"]
        approved = self.service.plan_revision(child, prepared, zero_loss_comparison_basis=basis.fact_id, **options)
        self.assertEqual(approved.policy.zero_loss_comparison_basis.authority_id, basis.fact_id)
        with self.assertRaisesRegex(ValueError, "stale approval"):
            self.service.execute_plan(approved, plan_sha256=plan.plan_sha256)
        self.assertEqual(len(self.engine.starts), 1)
        revised = self.service.execute_plan(approved, plan_sha256=approved.plan_sha256)
        self.assertEqual(revised.budget_used, 2)
        self.assertEqual((len(self.engine.starts), self.engine.conversions), (2, 1))

    def test_d5_reconstructed_restrictions_reject_even_a_consistently_resealed_study(self):
        packet = self.inspect(roof=True, sensitivity=True)
        plan = self.service.plan_design(packet, components(self.service, packet))
        result = self.service.execute_plan(plan, plan_sha256=plan.plan_sha256)
        self.assertIsInstance(result.outcome, domain.Withheld)
        self.assertIsNone(getattr(result.outcome, "selected_id", None))
        expected = {"sensitivity_only", "recommendation_restricted", "construction_restricted", "quotation_restricted"}
        for record in (plan.policy, plan.candidates[0].model, result, result.receipts[0].receipt):
            self.assertEqual({hold.code for hold in record.holds.holds}, expected)
        archive = self.service.export_study(result)
        with ZipFile(BytesIO(archive)) as package:
            for name in ("package.json", "decision.json", "decision.md", "decision.csv"):
                text = package.read(name).decode()
                for restriction in expected:
                    self.assertIn(restriction, text, name)
                self.assertNotIn("selected_id", text, name)
            self.assertEqual(json.loads(package.read("decision.json"))["outcome"]["type"], "Withheld")
            study = verify_archive(archive)
            files = {asset.name: package.read(asset.name) for asset in study.assets}
        report = self.service.verify_study(archive, replay=False)
        self.assertTrue(report["verified"])
        self.assertIsNone(report["selected_id"])
        self.assertEqual(set(report["holds"]), expected)
        forged = strip_recommendation_hold(study)
        tampered = build_archive(forged, assets=files)
        with self.assertRaisesRegex(ValueError, "missing study-only claim restrictions"):
            verify_archive(tampered)
        with self.assertRaisesRegex(ValueError, "missing study-only claim restrictions"):
            self.service.verify_study(tampered)
        self.assertEqual(len(self.engine.starts), 1)
        self.engine.grid = 7
        with self.assertRaisesRegex(ValueError, "hourly replay mismatch"):
            self.service.verify_study(archive)
        self.assertEqual(len(self.engine.starts), 2)
