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
from pvsyst_auto.service import approved_owner, evidence_policy
from pvsyst_auto.surface import REGISTRY, invoke
from pvsyst_auto.surface.cli import main
from pvsyst_auto.surface.mcp_server import create_server
from pvsyst_auto.verify import check_budget, combined_policy, grid_energy, loss_terms, validate_option_set, verify_study
from tests.support import plant
from tests.support.offline_engine import OfflineEngine
from tests.support.plant import components, documents, station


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

    def inspect(self, *, roof=False, sensitivity=False, parent=None, authorization=None, **terms):
        originals = documents(roof=roof, sensitivity=sensitivity, parent=parent, authorization=authorization)
        read = self.service.inspect("campus", originals)
        self.assertEqual(read.intake_state, "needs_binding")
        payload = plant.bind_payload(read, roof=roof, sensitivity=sensitivity, parent=parent, **terms)
        packet = self.service.bind_inspection(read, payload)
        self.assertEqual((packet.intake_state, packet.assurance_level), ("ready", "operator_interpreted"))
        self.set_weather(packet)
        return packet

    def set_weather(self, packet):
        rows = packet.document("weather").data.decode().splitlines()[1:]
        self.engine.stamps = tuple(row.partition(",")[0] for row in rows)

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

    def bind_sources(self, packet, folder, *, via="python"):
        self.write_packet(packet, folder)
        path = (Path(folder) / "study.packet.json").as_posix()
        read = self.request("pv_inspect", action="read", via=via, sources=[path], project=packet.scope)
        self.assertEqual(read["intake_state"], "needs_binding")
        submission, = json.loads(packet.assets()["evidence/submission.json"])
        bound = self.request("pv_inspect", action="bind", via=via, evidence_id=read["evidence_id"], submission=submission)
        self.assertEqual(bound["status"], "ok", bound.get("remedy"))
        self.assertEqual(bound["evidence_id"], packet.evidence_id)
        self.assertEqual(bound["assurance_level"], "operator_interpreted")
        return bound

    def source_binding(self, packet, folder):
        bound = self.bind_sources(packet, folder)
        return dict(evidence_id=bound["evidence_id"], case_id=packet.scope, authority_id=bound["authority_id"])

    def revision_packet(self, parent, *, retain=False):
        # Preserve the installed survey and cite the new signed instruction alongside it.
        text = (b"Retain the installed 18 degree field and wiring." if retain else
                b"Revise South tilt from 18 to 20 degrees, retain wiring and compare E_Grid.")
        addendum = Document("Revision.txt", "text", "B", text)
        read = self.service.inspect("campus", (*documents(), addendum))
        number, = [b.block_id for b in read.blocks if b.source_id == addendum.logical_id]
        citation = dict(block=number)
        payload = plant.bind_payload(read, purpose="revision", parent=None if retain else parent, objective="E_Grid")
        payload["remaining"] = [item for item in payload["remaining"] if item["at"] != [citation]]
        owner = next(item for item in payload["instruments"] if item["role"] == "owner")
        owner["at"].append(citation)
        for claim in payload["claims"]:
            if claim["body"]["kind"] in ("grant", "delta") or claim["id"] == "geometry":
                claim["at"].append(citation)
        return self.service.bind_inspection(read, payload)

    def test_signed_retrofits_do_not_replace_or_block_installed_baseline(self):
        terms = dict(candidates=("Birch", "Cedar"), start_limit=3, objective="E_Grid", loss_channel="IL_Imax")
        instruction = ("Acquire the installed baseline. Compare Birch and Cedar on E_Grid after checking IL_Imax. "
                       "Allow three starts including the installed baseline.")
        originals = documents(authorization=instruction)
        read = self.service.inspect("campus", originals)
        payload = plant.bind_payload(read, start_limit=3)
        general = next(item for item in payload["claims"] if item["id"] == "owner")
        named = dict(general, body=dict(general["body"], candidates=list(terms["candidates"])))
        payload["claims"].append(dict(named, id="options"))
        packet = self.service.bind_inspection(read, payload)
        self.set_weather(packet)
        names, identity = evidence_policy(packet)
        self.assertEqual(names, ("Birch", "Cedar"))
        self.assertEqual(identity, domain.fingerprint("evidence-policy", packet.evidence_id, names))
        owner = approved_owner(packet)
        for purpose in ("design", "revision"):
            with self.assertRaisesRegex(ValueError, "full signed set"):
                self.service.plan_evidence(packet, authority_id=owner, purpose=purpose, budget=1)
        self.assertEqual(self.engine.conversions, 0)
        plan = self.service.plan_evidence(packet, authority_id=owner, purpose="as_built", budget=1)
        self.assertEqual(plan.policy.allowed_candidates, ("field",))
        self.assertEqual(validate_option_set(packet, plan), ())
        self.assertEqual(plan.candidates[0].model.spec.wiring.topology, packet.register(True)[0])
        self.assertEqual(plan.policy.ledger.evidence_id, packet.evidence_id)
        result = self.service.execute_plan(plan, plan_sha256=plan.plan_sha256)
        self.assertEqual((result.budget_used, len(self.engine.starts)), (1, 1))
        parent, = self.service.get_results(result)
        check_budget(packet, result.budget_used + 2)
        with self.assertRaisesRegex(ValueError, "signed start limit"):
            check_budget(packet, result.budget_used + 3)
        self.assertEqual(loss_terms(packet, owner, None, purpose="as_built"), (None, None))
        restricted = self.inspect(parent=parent, **terms, authorization=instruction)
        with self.assertRaisesRegex(ValueError, "baseline_loss_not_observed"):
            loss_terms(restricted, approved_owner(restricted), parent, purpose="revision")
        mandate = self.inspect(parent=parent, **terms, zero_loss_basis="Independent meter check",
                               authorization=instruction + " Independent meter check permits zero-loss comparison.")
        channel, basis = loss_terms(mandate, approved_owner(mandate), parent, purpose="revision")
        self.assertEqual(channel, "IL_Imax")
        self.assertEqual(basis.authority_id, next(item.fact_id for item in mandate.ledger.facts
                                                  if item.field == "zero_loss_comparison_basis"))

    def test_revision_policy_intersects_locks_but_not_evidence_requirements(self):
        packet = self.inspect(roof=True, purpose="revision")
        policy = domain.ConstraintPolicy(packet.ledger, (), (), ("native_readback",), 1, ("field",), None,
                                         packet.holds, granted_uses=packet.granted_uses,
                                         reviewed_uses=packet.reviewed_uses, accountable_uses=packet.accountable_uses,
                                         disclosure_sha256=packet.disclosure_sha256)
        owner = approved_owner(packet)
        swap = domain.AuthorizedChange("equipment", owner, "1" * 64)
        tilt = domain.AuthorizedChange("geometry", owner, "2" * 64)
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
        packet = plant.bound_inspection("campus", originals, roof=True)
        binding = self.source_binding(packet, "short-series")
        reply = self.request("pv_plan_design", family="ci_roof", purpose="design", budget=1, **binding)
        self.assertEqual(reply["status"], "blocked")
        self.assertIn("hard_infeasible", reply["remedy"])
        self.assertIn("voltage", reply["remedy"])
        self.assertEqual((self.engine.conversions, self.engine.starts), (0, []))

    def quarry_options(self, *, indicative=False):
        options = ("Copper", "Willow")
        terms = ("Maximize year-one revenue for Copper and Willow. Copper retains the installed rating. "
                 "Willow uses the 600 V variant." if not indicative else
                 "Maximize year-one revenue for Copper and Willow. Willow pricing is indicative only.")
        sources = list(documents(roof=True, authorization=terms))
        settlement = b"Yard 2025: settle net E_Grid with deductions included."
        sources.append(Document("Terms.txt", "commercial", "A", settlement))
        deltas = []
        if not indicative:
            limited = plant.PANEL.replace(b"VMaxIEC=1500", b"VMaxIEC=600")
            sources.append(Document("Limited.PAN", "PAN", "A", limited))
            for name, panel in zip(options, (plant.PANEL, limited), strict=True):
                swap = dict(op="replace", target="module", component_model="Mono361",
                            component_sha256=sha256(panel).hexdigest())
                deltas.append(dict(option=name, base_type="survey", base_ref="Survey.txt", operations=[swap]))
        read = self.service.inspect("Quarry", tuple(sources))
        payload = plant.bind_payload(read, roof=True, purpose="design", candidates=options, reference_candidate="Copper",
                                     objective="year1_revenue", start_limit=2, deltas=deltas)
        block, = [b.block_id for b in read.blocks if b.source_id == "Terms.txt"]
        payload["remaining"] = [row for row in payload["remaining"] if row["at"] != [dict(block=block)]]
        for key, value in (("settlement_boundary", "E_Grid"), ("settlement_deduction", "included")):
            body = dict(kind="datum", subject="project", scope="commercial", condition="declared",
                        field=key, value=value, account="Yard", period="2025")
            payload["claims"].append(dict(id=key, instrument="commercial", at=[dict(block=block)], body=body))
        if indicative:
            body = dict(kind="datum", subject="Willow", scope="commercial", condition="declared",
                        field="offer_status", value="indicative")
            payload["claims"].append(dict(id="estimate", instrument="commercial", option="Willow",
                                          at=payload["claims"][0]["at"], body=body))
        bound = self.service.bind_inspection(read, payload)
        self.set_weather(bound)
        return self.bind_sources(bound, "quarry", via="python" if indicative else "cli")

    def test_indicative_offer_preserves_measurements_but_withholds_commercial_comparison(self):
        packet = self.quarry_options(indicative=True)
        plan = self.request("pv_plan_comparison", authority_id=packet["authority_id"], budget=2, case_id="Quarry",
                            evidence_id=packet["evidence_id"], policy_id=packet["policy_id"],
                            candidate_ids=["Willow", "Copper"])
        self.assertEqual(plan["required_starts"], 2)
        self.assertEqual(self.engine.starts, [])
        result = self.request("pv_execute", plan_sha256=plan["plan_sha256"])
        self.assertEqual(result["status"], "withheld", result.get("remedy"))
        self.assertEqual(len(self.engine.starts), 2)
        self.assertEqual(len(result["quantities"]), 2)
        self.assertEqual(len(result["settlement"]), 2)
        self.assertNotIn("selected_id", result["outcome"])
        self.assertNotIn("compare", result["permitted_uses"])
        gaps = {hold["subject"] for hold in result["holds"] if hold["code"] == "commercial_gap"}
        self.assertEqual(gaps, {"Willow", "candidate=Willow"})

    def test_infeasible_original_option_is_sealed_but_never_dispatched(self):
        root = self.engine.workspace.parent
        packet = self.quarry_options()
        owner = packet["authority_id"]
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
        child = self.revision_packet(parent)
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
        retained = dict(revision, **self.source_binding(self.revision_packet(parent, retain=True), "retained"))
        self.check_parent_allowance(retained, self.request("pv_plan_revision", **retained))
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
        revised = self.source_binding(self.revision_packet(parent, retain=True), "yard-changes")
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
        self.assertEqual(result.get("budget_used"), 3, result.get("remedy"))
        self.assertEqual((result["parent_charges"], result["remaining_budget"]), (1, 0))
        self.assertEqual(len(result["quantities"]), 2)
        self.assertEqual(self.request("pv_execute", plan_sha256=comparison["plan_sha256"]), result)
        self.assertEqual(len(self.engine.starts), 3)

    def test_real_service_continues_across_independent_surface_instances(self):
        packet = self.inspect(roof=True, sensitivity=True)
        root = self.engine.workspace.parent
        inspected = self.bind_sources(packet, "", via="cli")
        self.assertEqual(inspected["evidence_id"], packet.evidence_id)
        self.assertIn("sensitivity_only", {hold["code"] for hold in inspected["holds"]})
        authority = inspected["authority_id"]
        preview = self.request("pv_plan_design", via="mcp", case_id="campus", budget=1, purpose="design", family="ci_roof",
                               authority_id=authority, evidence_id=packet.evidence_id)
        self.assertEqual(preview["status"], "planned", preview.get("remedy"))
        for hold in inspected["holds"]:
            self.assertIn(hold, preview["holds"])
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
        read = self.service.inspect("campus", packet.documents)
        self.assertIs(self.service.inspect("campus", packet.documents, evidence_id=read.evidence_id), read)
        self.assertNotEqual(read.evidence_id, packet.evidence_id)
        changed = tuple(replace(item, data=item.data.replace(b"0.08", b"0.10")) if item.kind == "commercial" else item
                        for item in packet.documents)
        with self.assertRaisesRegex(ValueError, "stale source evidence"):
            self.service.inspect("campus", changed, evidence_id=read.evidence_id)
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
        self.assertEqual(result.outcome, domain.Withheld(("independent_review_required",)))
        self.assertEqual(result.permitted_uses, ("compare",))
        self.assertTrue(all(finding.status == "verified" for finding in receipt.findings))
        self.assertFalse(receipt.holds.prohibits("compare"))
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
        self.assertEqual(report["verification"], dict(
            archive_integrity="passed", source_anchors="passed", machine_reconstruction="passed",
            documentary_review="unreviewed", engineering_recomputation="passed", native_replay="not_requested"))
        self.assertEqual(report["disclosure"], packet.disclosure_summary())
        self.assertFalse(report["replayed"])
        self.assertIsNone(report["replay_parity"])
        self.assertEqual((len(self.engine.starts), self.engine.conversions), (1, 1))

    def test_zip_only_audit_supplies_parent_first_replay_approval(self):
        packet = self.inspect()
        prepared = components(self.service, packet)
        plan = self.service.plan_design(packet, prepared, purpose="as_built")
        original = self.service.execute_plan(plan, plan_sha256=plan.plan_sha256)
        parent, = self.service.get_results(original)
        child = self.revision_packet(parent)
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
            self.assertEqual(integrity["status"], "ok", integrity.get("remedy"))
            self.assertEqual(audit["status"], "withheld", audit.get("remedy"))
            self.assertEqual(audit["verification"], dict(
                archive_integrity="passed", source_anchors="passed", machine_reconstruction="passed",
                documentary_review="unreviewed", engineering_recomputation="passed", native_replay="not_requested"))
            self.assertEqual(audit["disclosure"]["review_status"], "unreviewed")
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
            self.assertEqual(verified["verification"], dict(audit["verification"], native_replay="passed"))
            self.assertEqual(verified["disclosure"], audit["disclosure"])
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
        child = self.inspect(parent=parent, objective="E_Grid", loss_channel="IL_Imax",
                             zero_loss_basis="Independent meter check",
                             authorization="Retain wiring and set South tilt to 20 degrees. Check IL_Imax. "
                                           "Compare E_Grid even at zero loss using the independent meter check.")
        options = dict(parent=parent, budget=2, loss_channel="IL_Imax")
        blocked = self.service.plan_revision(child, prepared, **options)
        self.assertEqual(blocked, domain.Withheld(("baseline_loss_not_observed",)))
        self.assertEqual((len(self.engine.starts), self.engine.conversions), (1, 1))
        basis, = [item for item in child.batch.facts if item.field == "zero_loss_comparison_basis"]
        proof = domain.ZeroLossBasis(basis.fact_id, basis.normalized)
        approved = self.service.plan_revision(child, prepared, zero_loss_comparison_basis=proof, **options)
        self.assertEqual(approved.policy.zero_loss_comparison_basis.authority_id, basis.fact_id)
        with self.assertRaisesRegex(ValueError, "stale approval"):
            self.service.execute_plan(approved, plan_sha256=plan.plan_sha256)
        self.assertEqual(len(self.engine.starts), 1)
        revised = self.service.execute_plan(approved, plan_sha256=approved.plan_sha256)
        self.assertEqual(revised.budget_used, 2)
        self.assertEqual(revised.outcome, domain.Withheld(("independent_review_required",)))
        self.assertEqual(revised.permitted_uses, ("compare",))
        self.assertEqual((len(self.engine.starts), self.engine.conversions), (2, 1))

    def test_d5_reconstructed_restrictions_reject_even_a_consistently_resealed_study(self):
        packet = self.inspect(roof=True, sensitivity=True)
        plan = self.service.plan_design(packet, components(self.service, packet))
        result = self.service.execute_plan(plan, plan_sha256=plan.plan_sha256)
        self.assertIsInstance(result.outcome, domain.Withheld)
        self.assertIsNone(getattr(result.outcome, "selected_id", None))
        expected = {"sensitivity_only", "recommendation_restricted", "construction_restricted",
                    "quotation_restricted", "unresolved_conflict"}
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

    def test_dxf_roof_footprint_cutouts_flow_into_scene_and_reject_blocked_or_forged_rings(self):
        def dxf_doc(cutout_y):
            def poly(layer, pts):
                body = "".join(f"10\n{x}\n20\n{y}\n" for x, y in pts)
                return f"0\nLWPOLYLINE\n8\n{layer}\n90\n{len(pts)}\n70\n1\n{body}"
            text = ("0\nSECTION\n2\nHEADER\n9\n$INSUNITS\n70\n4\n0\nENDSEC\n0\nSECTION\n2\nENTITIES\n"
                    + poly("Boundary", [(0, 0), (20000, 0), (20000, 22000), (0, 22000)])
                    + poly("Skylight", [(0, 0), (20000, 0), (20000, cutout_y), (0, cutout_y)])
                    + "0\nENDSEC\n0\nEOF\n")
            return Document("Roof.dxf", "dxf", "A", text.encode())

        def bind_roof(cutout_y, footprint_cutouts):
            docs = documents(roof=True) + (dxf_doc(cutout_y),)
            read = self.service.inspect("campus", docs)
            payload = plant.bind_payload(read, roof=True)
            dxf_blocks = [b.block_id for b in read.blocks if b.source_id == "Roof.dxf"]
            footprint = json.dumps(dict(unit="m", boundary=[[0, 0], [20, 0], [20, 22], [0, 22]],
                                        cutouts=footprint_cutouts, setback_m=0.0, cutout_clearance_m=0.5),
                                   separators=(",", ":"))
            payload["claims"].append(dict(
                id="roof-footprint", instrument="surveyor", at=[dict(block=b) for b in dxf_blocks],
                body=dict(kind="datum", field="roof_footprint", subject="South", scope="plane",
                          condition="declared", value=footprint)))
            return self.service.bind_inspection(read, payload)

        feasible = bind_roof(5000, [[[0, 0], [20, 0], [20, 5], [0, 5]]])
        self.set_weather(feasible)
        plan = self.service.plan_design(feasible, components(self.service, feasible))
        result = self.service.execute_plan(plan, plan_sha256=plan.plan_sha256)
        archive = self.service.export_study(result)
        with ZipFile(BytesIO(archive)) as package:
            scene = package.read(f"runs/{result.receipts[0].receipt.run_id}/native/Field.SHD").decode("utf-8-sig")
        origin_line, = [line.strip() for line in scene.splitlines() if "DOrigine=" in line]
        origin_y = float(origin_line.partition("=")[2].split(",")[1])
        self.assertGreaterEqual(origin_y, 5.5)
        self.assertTrue(self.service.verify_study(archive, replay=False)["verified"])

        blocked = bind_roof(12000, [[[0, 0], [20, 0], [20, 12], [0, 12]]])
        with self.assertRaisesRegex(ValueError, "hard_infeasible"):
            self.service.plan_design(blocked, components(self.service, blocked))

        forged = bind_roof(5000, [[[1, 1], [2, 1], [2, 2], [1, 2]]])
        with self.assertRaisesRegex(ValueError, "does not match cited DXF rings"):
            self.service.plan_design(forged, components(self.service, forged))

        # Regression: putting a .txt anchor before DXF anchors must NOT bypass DXF ring verification.
        docs = documents(roof=True) + (dxf_doc(5000),)
        read = self.service.inspect("campus", docs)
        payload = plant.bind_payload(read, roof=True)
        txt_block = [b.block_id for b in read.blocks if b.source_id == "Survey.txt"][1]
        dxf_blocks = [b.block_id for b in read.blocks if b.source_id == "Roof.dxf"]
        payload["claims"].append(dict(
            id="roof-footprint-txt-first", instrument="surveyor",
            at=[dict(block=txt_block), *(dict(block=b) for b in dxf_blocks)],
            body=dict(kind="datum", field="roof_footprint", subject="South", scope="plane",
                      condition="declared",
                      value=json.dumps(dict(unit="m", boundary=[[0, 0], [20, 0], [20, 22], [0, 22]],
                                            cutouts=[[[1, 1], [2, 1], [2, 2], [1, 2]]],
                                            setback_m=0.0, cutout_clearance_m=0.5), separators=(",", ":")))))
        txt_first = self.service.bind_inspection(read, payload)
        with self.assertRaisesRegex(ValueError, "does not match cited DXF rings"):
            self.service.plan_design(txt_first, components(self.service, txt_first))

    def test_packet_load_series_unifies_execution_export_and_verify_settlement(self):
        rows = station().decode().splitlines()[1:]
        load_csv = "timestamp,load_kW\n" + "\n".join(f"{row.partition(',')[0]},3.0" for row in rows) + "\n"
        terms = b"Yard 2025 settlement: net E_Grid with deductions included."
        docs = documents(roof=True) + (Document("Terms.txt", "commercial", "A", terms),
                                       Document("Load.csv", "load", "A", load_csv.encode()))
        read = self.service.inspect("campus", docs)
        payload = plant.bind_payload(read, roof=True, objective="year1_revenue")
        term_block, = [b.block_id for b in read.blocks if b.source_id == "Terms.txt"]
        payload["remaining"] = [item for item in payload["remaining"] if item["at"] != [dict(block=term_block)]]
        for field, val in (("settlement_boundary", "E_Grid"), ("settlement_deduction", "included")):
            payload["claims"].append(dict(id=field, instrument="commercial", at=[dict(block=term_block)],
                                          body=dict(kind="datum", subject="project", scope="commercial",
                                                    condition="declared", field=field, value=val,
                                                    account="Yard", period="2025")))
        packet = self.service.bind_inspection(read, payload)
        self.set_weather(packet)
        plan = self.service.plan_design(packet, components(self.service, packet))
        result = self.service.execute_plan(plan, plan_sha256=plan.plan_sha256)
        self.assertEqual(result.outcome, domain.Withheld(("independent_review_required",)))
        self.assertEqual(result.settlement[0].amount_minor, 8760 * 94)
        archive = self.service.export_study(result)
        study = verify_archive(archive)
        self.assertEqual(study.request.load_sha256, packet.optional_load().source_sha256)
        self.assertTrue(self.service.verify_study(archive, replay=False)["verified"])

        bad_csv = load_csv.replace("2025-", "2026-")
        bad_docs = tuple(replace(d, data=bad_csv.encode()) if d.name == "Load.csv" else d for d in docs)
        bad_read = self.service.inspect("campus", bad_docs)
        bad_packet = self.service.bind_inspection(bad_read, payload)
        starts_before = len(self.engine.starts)
        with self.assertRaisesRegex(ValueError, "load and weather intervals differ"):
            self.service.plan_design(bad_packet, components(self.service, bad_packet))
        self.assertEqual(len(self.engine.starts), starts_before)
