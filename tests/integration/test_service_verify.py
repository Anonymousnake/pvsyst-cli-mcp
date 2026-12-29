"""W3 service and receiver controls, with no licensed executable or user profile."""

import asyncio
from contextlib import redirect_stdout
from dataclasses import replace
from hashlib import sha256
from io import BytesIO, StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from mcp import Client

from pvsyst_auto import decision, domain
from pvsyst_auto.bootstrap import build_operations, build_service
from pvsyst_auto.decision import TariffSchedule
from pvsyst_auto.delivery.archive import build_archive
from pvsyst_auto.delivery.integrity import verify_archive
from pvsyst_auto.intake.packet import Document
from pvsyst_auto.intake.tokens import Evidence, Token
from pvsyst_auto.native.engine import WindowsEngine
from pvsyst_auto.service import evidence_policy
from pvsyst_auto.surface import REGISTRY, invoke
from pvsyst_auto.surface.cli import main
from pvsyst_auto.surface.mcp_server import create_server
from pvsyst_auto.verify import check_budget, combined_policy, grid_energy, loss_terms, validate_option_set, verify_study
from tests.support.loose_plant import write_originals
from tests.support.plant import components, documents, station


class OfflineEngine(WindowsEngine):
    def __init__(self, root):
        self.workspace = root / "work"
        self.profile = root / "profile" / "PVsystCLI.ini"
        self.transport = self
        self.runtime = domain.Runtime("a" * 64, 1)
        self.starts = []
        self.conversions = 0
        self.grid = 8
        self.omit_loss = False
        self.import_kwh = None

    def convert(self, station, weather):
        self.conversions += 1
        site = f"Site={station.site}\nTimeZone=-7\nEnd of PVObject pvSite\n".encode()
        met = (b"PVObject_=pvMeteo\nNomF=Station.MET\nSiteM=Mesa\nTimeShiftTotalMin=0\nPasAccum=60\n"
               b"DateDebF=01/01/25 00:00\nDateFinF=31/12/25 23:00\nPVObject_SiteMet=pvSite\n"
               + site + b"End of PVObject pvMeteo\n")
        self.weather = weather
        return met.replace(b"SiteM=Mesa", f"SiteM={station.site}".encode()), b"PVObject_=pvSite\n" + site

    def validate(self, runtime, *evidence):
        if evidence:
            return super().validate(runtime, *evidence)
        domain.require(runtime == self.runtime, "unexpected test runtime")

    def dispatch(self, simulation, resumed):
        resumed()
        self.starts.append(simulation.workspace)
        rows = ["date;E_Grid;EOutInv;EArray;IL_Imax;IL_Pmax;GlobInc;WindVel", ";kWh;kWh;kWh;kWh;kWh;W/m2;m/s"]
        if self.omit_loss:
            rows[0] = rows[0].replace("IL_Imax", "EGrdLim")
        for index, line in enumerate(self.weather.wind_m_s):
            stamp = self.stamps[index]
            grid = -self.import_kwh if index == 0 and self.import_kwh is not None else self.grid
            rows.append(f"{stamp};{grid};9;10;0;0;500;{line}")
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

    async def mcp_request(self, operations, name, parameters):
        async with Client(create_server(operations)) as client:
            reply = await client.call_tool(name, parameters)
            self.assertFalse(reply.is_error, reply.structured_content)
            return reply.structured_content

    def request(self, name, *, via="python", **parameters):
        operations = build_operations(root=self.engine.workspace.parent, provider=self.engine)
        if via == "mcp":
            result = asyncio.run(self.mcp_request(operations, name, parameters))
        elif via == "cli":
            output = StringIO()
            with patch("sys.stdin", StringIO(json.dumps(parameters))), redirect_stdout(output):
                code = main(operations, [REGISTRY[name].command, "--json", "-"])
            result = json.loads(output.getvalue())
            self.assertIn(code, (0, 3), result.get("message"))
        else:
            result = invoke(operations, name, parameters)
        self.assertNotIn(result["status"], ("error", "invalid"), result.get("message"))
        return result

    def write_packet(self, packet, folder=""):
        root = self.engine.workspace.parent
        (root / folder).mkdir(exist_ok=True)
        entries = []
        for item in packet.documents:
            path = Path(folder) / item.name
            (root / path).write_bytes(item.data)
            entries.append(dict(path=path.as_posix(), kind=item.kind, revision=item.revision))
        manifest = dict(scope=packet.scope, documents=entries)
        (root / folder / "study.packet.json").write_text(json.dumps(manifest), encoding="utf-8")
        return root

    def source_binding(self, packet, folder):
        self.write_packet(packet, folder)
        inspected = self.request("pv_inspect", sources=[folder + "/study.packet.json"], project=packet.scope)
        self.assertEqual(inspected["status"], "ok", inspected.get("remedy"))
        owner, = [item["fact_id"] for item in inspected["facts"] if item["field"] == "authorization"]
        return dict(evidence_id=inspected["evidence_id"], case_id=packet.scope, authority_id=owner)

    def retrofit_packet(self):
        base = self.inspect()
        document = Document("Upgrade.txt", "text", "R7", b"Signed retrofit options: Birch, Cedar\nStart limit: 3")
        evidence = Evidence(document.source(base.scope), base.scope)
        for option in ("Birch", "Cedar"):
            evidence.add(Token(option, "line:1"), "candidate", option, "approved", "project", base.scope,
                         f"candidate={option}")
        evidence.add(Token("3", "line:2"), "start_limit", 3, "approved", "project", base.scope, "project")
        supplement = evidence.batch()
        batch = domain.ExtractionBatch(base.batch.sources + supplement.sources, base.batch.facts + supplement.facts)
        return replace(base, documents=base.documents + (document,), batch=batch)

    def test_signed_retrofits_do_not_replace_or_block_installed_baseline(self):
        packet = self.retrofit_packet()
        names, identity = evidence_policy(packet)
        self.assertEqual(names, ("Birch", "Cedar"))
        self.assertEqual(identity, domain.fingerprint("evidence-policy", packet.evidence_id, names))
        owner, = [item for item in packet.batch.facts if item.field == "authorization"]
        for purpose in ("design", "revision"):
            with self.assertRaisesRegex(ValueError, "full signed set"):
                self.service.plan_evidence(packet, authority_id=owner.fact_id, purpose=purpose, budget=1)
        self.assertEqual(self.engine.conversions, 0)
        plan = self.service.plan_evidence(packet, authority_id=owner.fact_id, purpose="as_built", budget=1)
        self.assertEqual(plan.policy.allowed_candidates, ("field",))
        self.assertEqual(validate_option_set(packet, plan), ())
        self.assertEqual(plan.candidates[0].model.spec.wiring.topology, packet.topology(True))
        self.assertEqual(plan.policy.ledger.evidence_id, packet.evidence_id)
        result = self.service.execute_plan(plan, plan_sha256=plan.plan_sha256)
        self.assertEqual((result.budget_used, len(self.engine.starts)), (1, 1))
        parent, = self.service.get_results(result)
        check_budget(packet, result.budget_used + 2)
        with self.assertRaisesRegex(ValueError, "signed start limit"):
            check_budget(packet, result.budget_used + 3)
        instruction = replace(owner, raw="Compare only after checking IL_Imax")
        facts = tuple(instruction if item == owner else item for item in packet.batch.facts)
        mandate = replace(packet, batch=replace(packet.batch, facts=facts))
        self.assertEqual(loss_terms(mandate, owner.fact_id, None, purpose="as_built"), (None, None))
        channel, basis = loss_terms(mandate, owner.fact_id, parent, purpose="revision")
        self.assertEqual(channel, "IL_Imax")
        self.assertEqual(basis.authority_id, next(item.fact_id for item in facts
                                                  if item.field == "zero_loss_comparison_basis"))
        missing = tuple(item for item in facts if item.field != "zero_loss_comparison_basis")
        with self.assertRaisesRegex(ValueError, "baseline_loss_not_observed"):
            loss_terms(replace(packet, batch=replace(packet.batch, facts=missing)), owner.fact_id, parent)

    def test_revision_policy_intersects_locks_but_not_evidence_requirements(self):
        packet = self.inspect(roof=True)
        plan = self.service.plan_design(packet, components(self.service, packet))
        policy = replace(plan.policy, ledger=replace(plan.policy.ledger, purpose="revision"))
        swap = domain.AuthorizedChange("equipment", plan.authority_id, "1" * 64)
        tilt = domain.AuthorizedChange("geometry", plan.authority_id, "2" * 64)
        first = replace(policy, allowed_candidates=("Drive",), locked_fields=("weather", "geometry", "capacity"),
                        changes=(swap,))
        second = replace(policy, allowed_candidates=("Rack",), locked_fields=("capacity", "equipment", "weather"),
                         changes=(tilt,))
        merged = combined_policy((first, second), ("Drive", "Rack"), 3)
        self.assertEqual(merged.locked_fields, ("weather", "capacity"))
        self.assertEqual(merged.changes, (swap, tilt))
        self.assertEqual(merged.budget, 3)
        unrelated = replace(second, required_evidence=("native_readback", "settlement"))
        with self.assertRaisesRegex(ValueError, "candidate constraints"):
            combined_policy((first, unrelated), ("Drive", "Rack"), 3)

    def test_electrical_infeasibility_reports_the_cause_before_conversion(self):
        originals = tuple(replace(item, data=item.data.replace(b"VMaxIEC=1500", b"VMaxIEC=600"))
                          if item.kind == "PAN" else item for item in documents(roof=True))
        packet = self.service.inspect("campus", originals)
        binding = self.source_binding(packet, "short-series")
        reply = self.request("pv_plan_design", family="ci_roof", purpose="design", budget=1, **binding)
        self.assertEqual(reply["status"], "blocked")
        self.assertIn("hard_infeasible", reply["remedy"])
        self.assertIn("voltage", reply["remedy"])
        self.assertEqual((self.engine.conversions, self.engine.starts), (0, []))

    def test_infeasible_original_option_is_sealed_but_never_dispatched(self):
        root = self.engine.workspace.parent
        sources = write_originals(root, "Quarry", economics="firm", year=2025)
        panel = root / "base" / "b42.PAN"
        panel.write_bytes(panel.read_bytes().replace(b"VMaxIEC=1500", b"VMaxIEC=600"))
        self.engine.stamps = tuple(row.split(";")[1].replace(" ", "T") for row in
                                   (root / "base" / "anemometer.csv").read_text().splitlines()[1:])
        packet = self.request("pv_inspect", via="cli", sources=sources, project="Quarry")
        owner, = [fact["fact_id"] for fact in packet["facts"] if fact["field"] == "authorization"]
        plan = self.request("pv_plan_comparison", via="mcp", authority_id=owner, budget=2, case_id="Quarry",
                            evidence_id=packet["evidence_id"], policy_id=packet["policy_id"],
                            candidate_ids=["Willow", "Copper"])
        self.assertEqual(plan["status"], "planned", plan.get("remedy"))
        self.assertEqual(plan["required_starts"], 1)
        self.assertRegex(plan["message"], "Willow: hard_infeasible: .*voltage")
        self.assertEqual(len(self.engine.starts), 0)
        result = self.request("pv_execute", via="cli", plan_sha256=plan["plan_sha256"])
        self.assertEqual(result["status"], "withheld", result.get("remedy"))
        self.assertEqual([item["candidate_id"] for item in result["quantities"]], ["Copper"])
        self.assertNotIn("selected_id", result["outcome"])
        self.request("pv_export", study_id=result["study_id"], destination="quarry.zip")
        archive = (root / "quarry.zip").read_bytes()
        candidates = verify_archive(archive).adjudication.plan.candidates
        self.assertEqual([(item.candidate_id, item.model.feasible) for item in candidates],
                         [("Copper", True), ("Willow", False)])
        self.assertIsInstance(candidates[1].plan, domain.ModelPlan)
        self.assertTrue(candidates[1].model.holds.prohibits("launch"))
        verified = self.request("pv_verify", via="mcp", artifact="quarry.zip", mode="audit")
        self.assertEqual(verified.get("study_id"), result["study_id"], verified.get("remedy"))
        self.assertEqual(len(self.engine.starts), 1)

    def test_grid_cap_allows_only_interval_csv_rounding_and_preserves_imports(self):
        intent = SimpleNamespace(export_limit_kw=655.0)
        model = SimpleNamespace(spec=SimpleNamespace(intent=intent))
        output = SimpleNamespace(cadence_seconds=3600)
        execution = SimpleNamespace(model=model, output=output)
        for cadence, limit in ((3600, 655.0), (1800, 327.5)):
            output.cadence_seconds = cadence
            for extra in (0.0001, 0.001, 0.0011):
                grid = domain.IntervalSeries("E_Grid", "kWh", (0, cadence), (-2.5, limit + extra))
                receipt = SimpleNamespace(execution=execution, readback=SimpleNamespace(series=(grid,)))
                if extra <= 0.001:
                    self.assertAlmostEqual(grid_energy(receipt), limit + extra - 2.5)
                else:
                    with self.assertRaisesRegex(ValueError, "exceeds the approved export limit"):
                        grid_energy(receipt)

    def test_child_calculates_changes_and_includes_prior_failed_start_across_restarts(self):
        binding = self.source_binding(self.inspect(), "river")
        preview = self.request("pv_plan_design", family="fixed_ground", purpose="as_built", budget=2, **binding)
        approval = dict(plan_sha256=preview["plan_sha256"], request_id="river-start")
        self.engine.omit_loss = True
        failed = self.request("pv_execute", **approval)
        self.assertEqual(failed["status"], "blocked", failed)
        self.assertIn("required_channel_missing", failed["remedy"])
        self.engine.omit_loss = False
        acquired = self.request("pv_execute", **approval)
        self.assertEqual(acquired["budget_used"], 2)
        self.assertEqual(self.request("pv_execute", **approval), acquired)
        self.request("pv_export", study_id=acquired["study_id"], destination="parent.zip")
        root = self.engine.workspace.parent
        parent = verify_archive((root / "parent.zip").read_bytes()).adjudication.receipts[0].receipt
        child = self.inspect(parent=parent.execution.model.spec)
        revision = dict(self.source_binding(child, "redevelopment"), project="Field.PRJ", variant="Field.VC0",
                        year=2025, budget=3, baseline_run_id=acquired["run_id"])
        for wrong in (dict(year=2026), dict(budget=2), dict(variant="Field.VC1")):
            rejected = self.request("pv_plan_revision", **(revision | wrong))
            self.assertEqual(rejected["status"], "blocked", wrong)
        proposed = self.request("pv_plan_revision", **revision)
        self.assertEqual(proposed["status"], "planned", proposed.get("remedy"))
        self.assertEqual((proposed["parent_charges"], proposed["remaining_budget"], proposed["required_starts"]), (2, 1, 1))
        self.assertIn("geometry", {item["key"] for item in proposed["changes"]})
        supplied = self.request("pv_plan_revision", changes=proposed["changes"], **revision)
        self.assertEqual(proposed["plan_sha256"], supplied["plan_sha256"])
        changed = [dict(item, change_sha256="a" * 64) for item in proposed["changes"]]
        conversions = self.engine.conversions
        self.assertEqual(self.request("pv_plan_revision", changes=changed, **revision)["status"], "blocked")
        self.assertEqual(self.engine.conversions, conversions)
        self.check_parent_allowance(revision, proposed)
        stale_job = self.request("pv_execute", plan_sha256=proposed["plan_sha256"], request_id="river-start")
        self.assertEqual((stale_job["status"], len(self.engine.starts)), ("blocked", 2))
        result = self.request("pv_execute", plan_sha256=proposed["plan_sha256"])
        self.assertEqual(result["status"], "withheld", result.get("remedy"))
        self.assertEqual((result["budget_used"], result["remaining_budget"], result["parent_charges"]), (3, 0, 2))
        self.request("pv_export", study_id=result["study_id"], destination="child.zip")
        with TemporaryDirectory() as receiver:
            (Path(receiver) / "child.zip").write_bytes((root / "child.zip").read_bytes())
            operations = build_operations(root=receiver, provider=OfflineEngine(Path(receiver)))
            audited = invoke(operations, "pv_verify", dict(artifact="child.zip", mode="audit"))
        self.assertEqual(audited["status"], "withheld", audited.get("remedy"))
        self.assertEqual(audited["quantities"], result["quantities"])
        self.assertEqual(len(self.engine.starts), 3)

    def check_parent_allowance(self, revision, proposed):
        alternative = self.request("pv_plan_revision", **(revision | {"budget": 4}))
        identities = [proposed["plan_sha256"], alternative["plan_sha256"]]
        common = {key: revision[key] for key in ("case_id", "evidence_id", "authority_id", "baseline_run_id")}
        funded = self.request("pv_plan_comparison", candidate_ids=identities, budget=2,
                              policy_id=proposed["policy_id"], **common)
        self.assertEqual((funded["parent_charges"], funded["budget_used"], funded["remaining_budget"],
                          funded["required_starts"]), (2, 2, 2, 2))
        exhausted = self.request("pv_plan_comparison", candidate_ids=identities, budget=0,
                                 policy_id=proposed["policy_id"], **common)
        self.assertEqual(exhausted["status"], "planned", exhausted.get("remedy"))
        self.assertEqual((exhausted["parent_charges"], exhausted["remaining_budget"], exhausted["required_starts"]),
                         (2, 0, 0))
        result = self.request("pv_execute", plan_sha256=exhausted["plan_sha256"])
        self.assertEqual(result["status"], "withheld", result.get("remedy"))
        self.assertEqual((result["budget_used"], result["quantities"]), (2, []))
        self.assertIn("budget_exhausted", result["outcome"]["required_evidence"])
        self.assertEqual(len(self.engine.starts), 2)

    def test_hash_comparison_keeps_unverified_plans_and_does_not_buy_a_retry(self):
        binding = self.source_binding(self.inspect(roof=True), "forge")
        plans = [self.request("pv_plan_design", family="ci_roof", purpose="design", budget=budget, **binding)
                 for budget in (1, 2)]
        identities = [item["plan_sha256"] for item in plans]
        comparison = dict(binding, policy_id=plans[0]["policy_id"], candidate_ids=identities, budget=1)
        for wrong in (dict(policy_id="c" * 64), dict(candidate_ids=[identities[0], "named"]),
                      dict(baseline_run_id="2" * 64)):
            rejected = self.request("pv_plan_comparison", **(comparison | wrong))
            self.assertEqual(rejected["status"], "blocked", wrong)
        preview = self.request("pv_plan_comparison", **comparison)
        self.assertEqual(preview["required_starts"], 1)
        self.assertEqual(preview["candidate_ids"], ["candidate-1", "candidate-2"])
        self.assertIn("candidate-2", preview["remedy"])
        result = self.request("pv_execute", plan_sha256=preview["plan_sha256"])
        self.assertEqual(result["status"], "withheld", result.get("remedy"))
        self.assertIn("budget_exhausted", result["outcome"]["required_evidence"])
        self.assertNotIn("selected_id", result["outcome"])
        self.assertEqual(len(result["quantities"]), 1)
        self.assertEqual(self.request("pv_execute", plan_sha256=identities[0])["status"], "blocked")
        self.request("pv_export", study_id=result["study_id"], destination="two.zip")
        audited = self.request("pv_verify", artifact="two.zip", mode="audit")
        self.assertEqual(audited["outcome"], result["outcome"])
        self.assertEqual(len(self.engine.starts), 1)

    def test_remaining_two_starts_plus_one_verified_parent_survive_restarts(self):
        binding = self.source_binding(self.inspect(), "yard")
        initial = self.request("pv_plan_design", family="fixed_ground", purpose="as_built", budget=1, **binding)
        acquired = self.request("pv_execute", plan_sha256=initial["plan_sha256"])
        self.request("pv_export", study_id=acquired["study_id"], destination="yard.zip")
        baseline = verify_archive((self.engine.workspace.parent / "yard.zip").read_bytes())
        parent = baseline.adjudication.receipts[0].receipt
        revised = self.source_binding(self.inspect(parent=parent.execution.model.spec), "yard-changes")
        revised["baseline_run_id"] = acquired["run_id"]
        previews = [self.request("pv_plan_revision", project="Field.PRJ", variant="Field.VC0", year=2025,
                                 budget=budget, **revised) for budget in (2, 3)]
        comparison = self.request("pv_plan_comparison", budget=2, policy_id=previews[0]["policy_id"],
                                  candidate_ids=[item["plan_sha256"] for item in previews], **revised)
        self.assertEqual(comparison["status"], "planned", comparison.get("remedy"))
        self.assertEqual((comparison["parent_charges"], comparison["budget_used"], comparison["remaining_budget"],
                          comparison["required_starts"]), (1, 1, 2, 2))
        self.assertEqual(len(self.engine.starts), 1)
        result = self.request("pv_execute", plan_sha256=comparison["plan_sha256"])
        self.assertEqual(result["budget_used"], 3, result.get("remedy"))
        self.assertEqual((result["parent_charges"], result["remaining_budget"]), (1, 0))
        self.assertEqual(len(result["quantities"]), 2)
        self.assertEqual(self.request("pv_execute", plan_sha256=comparison["plan_sha256"]), result)
        self.assertEqual(len(self.engine.starts), 3)

    def test_real_service_continues_across_independent_surface_instances(self):
        packet = self.inspect(roof=True, sensitivity=True)
        root = self.write_packet(packet)
        inspected = self.request("pv_inspect", via="cli", sources=["study.packet.json"])
        self.assertEqual(inspected["evidence_id"], packet.evidence_id)
        self.assertEqual(len(inspected["holds"]), 4)
        authority, = [item["fact_id"] for item in inspected["facts"] if item["field"] == "authorization"]
        preview = self.request("pv_plan_design", via="mcp", case_id="campus", budget=1, purpose="design", family="ci_roof",
                               authority_id=authority, evidence_id=packet.evidence_id)
        self.assertEqual(preview["status"], "planned", preview.get("remedy"))
        self.assertEqual(preview["holds"], inspected["holds"])
        self.assertEqual(preview["objective"], "E_Grid")
        self.assertTrue(any(fact["field"] == "tariff" for fact in preview["facts"]))
        approval = dict(plan_sha256=preview["plan_sha256"], request_id="job-123")
        self.assertEqual(self.request("pv_execute", plan_sha256="0" * 64)["status"], "blocked")
        rates = root / "Rates.txt"
        original = rates.read_bytes()
        rates.write_bytes(original.replace(b"0.08", b"0.09"))
        self.assertEqual(self.request("pv_execute", **approval)["status"], "blocked")
        rates.write_bytes(original)
        self.assertEqual(self.engine.starts, [])
        self.engine.import_kwh = 3.5
        completed = self.request("pv_execute", via="cli", **approval)
        self.assertEqual(completed["quantities"], [dict(candidate_id="field", run_id=completed["run_id"],
                                                       grid_kwh=8759 * 8 - 3.5)])
        self.assertEqual(completed["status"], "withheld", completed.get("remedy"))
        self.assertEqual(self.request("pv_execute", **approval), completed)
        self.assertEqual(self.request("pv_job", job_id="job-123"), completed)
        retrieved = self.request("pv_results", via="mcp", run_id=completed["run_id"])
        self.assertEqual(retrieved, {key: value for key, value in completed.items() if key != "job_id"})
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
        exported = self.request("pv_export", via="cli", study_id=priced["study_id"], destination="out.zip")
        self.assertEqual(exported["status"], "ok", exported.get("remedy"))
        audited = self.request("pv_verify", via="mcp", mode="audit", artifact="out.zip")
        for key in ("quantities", "settlement", "objective", "uncertainty", "parent_charges", "remaining_budget"):
            self.assertEqual(exported[key], audited[key], key)
            self.assertEqual(priced[key], audited[key], key)
        self.assertEqual(audited["settlement"][0]["amount_minor"], 8759 * 8 * 12 - 63)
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
        with patch.object(decision, "adjudicate", wraps=decision.adjudicate) as adjudicate:
            report = verify_study(sealed, provider=self.engine, replay=False)
            adjudicate.assert_called_once()
        with ZipFile(BytesIO(sealed)) as package:
            assets = {item.name: package.read(item.name) for item in updated.assets}
        altered = replace(updated.adjudication.settlement[0], amount_minor=123)
        forged = replace(updated, adjudication=replace(updated.adjudication, settlement=(altered,)))
        with self.assertRaisesRegex(ValueError, "independent adjudication mismatch"):
            verify_study(build_archive(forged, assets=assets), provider=self.engine, replay=False)
        self.assertEqual(report["study_id"], updated.study_id)
        self.assertFalse(report["replayed"])
        self.assertIsNone(report["replay_parity"])
        self.assertEqual((len(self.engine.starts), self.engine.conversions), (1, 1))

    def test_zip_only_audit_supplies_parent_first_replay_approval(self):
        packet = self.inspect()
        prepared = components(self.service, packet)
        plan = self.service.plan_design(packet, prepared, purpose="as_built")
        original = self.service.execute_plan(plan, plan_sha256=plan.plan_sha256)
        parent, = self.service.get_results(original)
        child = self.inspect(parent=parent.execution.model.spec)
        revision = self.service.plan_revision(child, prepared, parent=parent, budget=2)
        result = self.service.execute_plan(revision, plan_sha256=revision.plan_sha256)
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            artifact = "handover.zip"
            (root / artifact).write_bytes(self.service.export_study(result))
            engine = OfflineEngine(root)
            rows = station().decode().splitlines()[1:]
            engine.stamps = tuple(row.partition(",")[0] for row in rows)
            engine.weather = SimpleNamespace(wind_m_s=tuple(float(row.rpartition(",")[2]) for row in rows))
            operations = build_operations(root=root, provider=engine)
            integrity = invoke(operations, "pv_verify", dict(artifact=artifact, mode="integrity"))
            audit = asyncio.run(self.mcp_request(operations, "pv_verify", dict(artifact=artifact, mode="audit")))
            for key in ("scope", "authority_id", "run_ids"):
                self.assertEqual(audit[key], integrity[key])
            self.assertEqual(audit["run_ids"], [parent.run_id, audit["quantities"][0]["run_id"]])
            replay = dict(artifact=artifact, mode="plan_replay", case_id=audit["scope"],
                          authority_id=audit["authority_id"], run_ids=audit["run_ids"], budget=len(audit["run_ids"]))
            preview = invoke(operations, "pv_verify", replay)
            self.assertEqual(preview["required_starts"], 2)
            self.assertEqual(engine.starts, [])
            receiver = build_operations(root=root, provider=engine)
            verified = invoke(receiver, "pv_execute", dict(plan_sha256=preview["plan_sha256"]))
            self.assertEqual(verified.get("study_id"), audit["study_id"], verified.get("remedy"))
            self.assertEqual(verified["run_ids"], audit["run_ids"])
            self.assertEqual((len(engine.starts), engine.conversions), (2, 0))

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
