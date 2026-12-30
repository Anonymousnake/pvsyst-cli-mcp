"""Licensed acceptance through original documents, public operations and a ZIP-only receiver."""

import asyncio
from contextlib import redirect_stdout
from dataclasses import replace
from io import BytesIO, StringIO
import json
import math
import os
from pathlib import Path
from random import Random
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

from mcp import Client

from pvsyst_auto import domain
from pvsyst_auto.bootstrap import build_operations
from pvsyst_auto.delivery.integrity import verify_archive
from pvsyst_auto.modeling.project import Field
from pvsyst_auto.native.cli import PVsystCLI
from pvsyst_auto.native.windows import profile_ini
from pvsyst_auto.surface.cli import main
from pvsyst_auto.surface.mcp_server import create_server
from tests.support import plant


def _profile():
    return re.sub(r"(?m)^NRun=\d+\r?$", "NRun=", profile_ini().read_text(encoding="utf-16"))


async def _mcp(operations, name, arguments):
    async with Client(create_server(operations)) as client:
        response = await client.call_tool(name, arguments)
        return response.structured_content


def _datum(field, value, *, scope="commercial", subject="project", condition="declared", **axes):
    return dict(kind="datum", field=field, value=value, scope=scope, subject=subject, condition=condition, **axes)


class SiteSchedule:
    """Original site documents and the operator's citations for each licensed scenario."""

    def __init__(self, scope, *, roof=False, installed=False, parent=None, economics=None, composite=False):
        self.scope = scope
        self.rows = {}
        self.background = {}
        self.roof = roof
        self.installed = installed
        self.restricted = economics in ("blank", "restricted")
        self.options = ("Juniper", "Reed") if composite else ("Copper", "Willow") if economics else ()
        self.objective = "incremental_npv" if (economics and economics != "blank") or composite else "E_Grid"
        self.grant(parent, economics)
        self.survey(parent, economics, composite)
        self.commercial(economics)
        self.documents = self.originals()

    def cite(self, source, role, text, body, *, option=None):
        row = self.rows.setdefault(source, (role, {}))[1].setdefault(text, [])
        row.append(dict(body=body, option=option) if option else dict(body=body))

    def grant(self, parent, economics):
        uses = ["launch", "compare", "recommend", "construct", "quote"]
        purpose = "revision" if parent else "as_built" if self.installed else "design"
        grant = dict(kind="grant", purpose=purpose, disposition="grant", uses=uses, objective=self.objective)
        authority = f"{self.scope} grants {', '.join(uses)}"
        instruction = f"{authority} for {purpose}. Maximize {self.objective}."
        if self.options:
            reference, alternative = self.options
            grant.update(candidates=list(self.options), reference_candidate=reference, start_limit=2)
            instruction += f" Compare {alternative} with reference {reference}. Two starts."
        if economics == "tie":
            grant["absolute_tolerance"] = 1250
            instruction += " Treat a difference of up to USD 1250 as a tie."
        if parent:
            self.background["Mandate.txt"] = f"{authority} for design. Maximize E_Grid."
            instruction += f" Child keeps wiring of {parent.run_id} and adjusts South tilt from 22 to 24 degrees."
            op = dict(op="adjust", target="South", field="tilt_deg", before_value=22, after_value=24, unit="deg")
            grant["candidates"] = ["Child"]
            self.cite("Revision.txt", "owner", instruction,
                      dict(kind="delta", base_type="run", base_ref=parent.run_id,
                           operations=[dict(op="keep", target="wiring"), op]), option="Child")
            self.cite("Revision.txt", "owner", instruction, grant)
            return
        self.cite("Mandate.txt", "owner", instruction, grant)

    def plane(self, name, field, origin, *, option=None):
        value = domain.canonical_bytes(field).decode()
        source = "Adjustment.txt" if option else "Survey.txt"
        text = f"{option or 'Survey'} {name} {value}"
        self.cite(source, "surveyor", text, _datum("geometry", value, scope="plane", subject=name), option=option)
        if option:
            return
        self.cite(source, "surveyor", f"{name} origin {origin} metres",
                  _datum("plane_origin", origin, scope="plane", subject=name))
        if self.roof and not self.restricted:
            self.cite(source, "surveyor", f"{name} roof section R-{name}",
                      _datum("roof_section", "R-" + name, scope="plane", subject=name))
        if self.restricted:
            permit = f"Study {name} under S-14 only. No recommendation, construction or quotation."
            self.cite("Mandate.txt", "owner", permit,
                      _datum("study_only_authority", "S-14", scope="plane", subject=name, condition="study_only"))
            self.cite("Mandate.txt", "owner", permit,
                      dict(kind="restrict", subject=name, scope="plane", code="sensitivity_only",
                           prohibited_uses=["recommend", "construct", "quote"]))

    def survey(self, parent, economics, composite):
        count = 52 if self.roof else 108
        self.cite("Inventory.txt", "installer", f"Total modules {count}",
                  _datum("total_quantity", count, scope="project", subject=self.scope))
        capacity = 20 if self.roof else 40
        grid = dict(kind="grid", meter="Yard", direction="export", unit="kW")
        self.cite("Grid.txt", "grid", f"Approved capacity {capacity} kW at Yard",
                  dict(grid, field="approved_capacity", value=capacity))
        if self.roof:
            field = Field("ci_roof", 12, -90, 18.1, 3.6, 8, 10, 1, 1.8, 18, 2, 0.015, 0.01)
            self.plane("East", field, "[0,0]")
            self.plane("West", replace(field, azimuth_deg=90, columns=16, rows=1, width_m=16.1, depth_m=1.8), "[30,0]")
        else:
            limit = 26 if composite else 27.5
            self.cite("Grid.txt", "grid", f"Yard export limit {limit} kW", dict(grid, field="export_limit", value=limit))
            field = Field("fixed_ground", 20 if composite else 22, 0, 18.1, 20, 0.8, 10, 1, 1.8, 18, 3, 0.015, 0.01)
            self.plane("South", field, "[0,0]")
        if parent:
            self.plane("South", replace(field, tilt_deg=24), "[0,0]", option="Child")
        elif economics == "blank":
            self.adjust("East", field, "tilt_deg", 15, "deg")
        elif composite:
            self.adjust("South", field, "wiring_loss", 0.08, "fraction")

    def adjust(self, name, field, key, after, unit):
        reference, alternative = self.options
        before = getattr(field, key)
        text = f"Retain {reference}. For {alternative} adjust {name} {key} from {before} to {after} {unit}."
        op = dict(op="adjust", target=name, field=key, before_value=before, after_value=after, unit=unit)
        self.cite("Mandate.txt", "owner", text,
                  dict(kind="delta", base_type="option", base_ref=reference, operations=[op]), option=alternative)
        self.plane(name, replace(field, **{key: after}), "[0,0]", option=alternative)

    def commercial(self, economics):
        for direction, rate in (("export", "0.08"), ("import", "0.18")):
            self.cite("Rates.txt", "commercial", f"Yard {direction} {rate} USD/kWh",
                      dict(kind="band", account="Yard", direction=direction, currency="USD", rate=rate))
        for key, value in (("settlement_boundary", "E_Grid"), ("settlement_deduction", "included")):
            self.cite("Rates.txt", "commercial", f"Yard 2025 {key} {value}",
                      _datum(key, value, account="Yard", period="2025"))
        if economics == "blank":
            self.cite("Rates.txt", "commercial", "Willow indicative offer. Prices left blank.",
                      _datum("offer_status", "indicative"), option="Willow")
        if self.objective != "incremental_npv":
            return
        for key, value in (("valuation_date", "2025-06-01"), ("discount_rate", 0.05), ("study_years", 20)):
            self.cite("Mandate.txt", "owner", f"Valuation {key} {value}", _datum(key, value))
        if economics == "withheld":
            self.cite("Mandate.txt", "owner", "Pending commercial consent for Willow. Do not compare, recommend or quote.",
                      dict(kind="restrict", scope="commercial", subject="Willow", code="commercial_gap",
                           prohibited_uses=["compare", "recommend", "quote"]), option="Willow")
        offers = (("Juniper", 0), ("Reed", 1500)) if self.options == ("Juniper", "Reed") else (("Copper", 0), ("Willow", 1250))
        for option, amount in offers:
            terms = dict(offer_status="firm", currency="USD", issue_date="2025-01-01", valid_until="2025-12-31",
                         incremental_cost=amount, incremental_opex=0, degradation=0.005)
            for key, value in terms.items():
                self.cite("Offer.txt", "commercial", f"{option} {key} {value}", _datum(key, value), option=option)

    def originals(self):
        documents = [doc for doc in plant.documents() if doc.name in ("Panel.PAN", "Weather.csv", "Station.json")]
        if self.roof:
            inverter = plant.INVERTER.replace(b"NbInputs=3", b"NbInputs=4").replace(b"NbMPPT=1", b"NbMPPT=2")
            runs = [f"S{i}-{j},{name},Mono361,{count},INV1,{i}"
                    for i, (name, count, strings) in enumerate((("East", 18, 2), ("West", 16, 1)), 1)
                    for j in range(strings)]
        else:
            inverter = plant.INVERTER
            runs = [f"S{i}-{j},South,Mono361,18,INV{i},1" for i in (1, 2) for j in range(3)]
        Random(7183).shuffle(runs)
        register = "string,plane,module,count,inverter,mppt\n" + "\n".join(runs)
        documents.append(plant.Document("Wiring.csv", "installed" if self.installed else "proposal", "A", register.encode()))
        documents.append(plant.Document("Grid.OND", "OND", "A", inverter))
        for name, (_, rows) in self.rows.items():
            documents.append(plant.Document(name, "text", "A", "\n".join(rows).encode()))
        for name, text in self.background.items():
            documents.append(plant.Document(name, "text", "A", text.encode()))
        Random(874).shuffle(documents)
        return tuple(documents)

    def write(self, root):
        entries = []
        for doc in self.documents:
            path = root / doc.name
            if path.exists():
                if path.read_bytes() != doc.data:
                    raise AssertionError("A revision must preserve the original study inputs")
            else:
                path.write_bytes(doc.data)
            entries.append(dict(path=doc.name, kind=doc.kind, revision=doc.revision))
        manifest = dict(scope=self.scope, documents=entries)
        name = "revision.packet.json" if "Revision.txt" in self.rows else "study.packet.json"
        (root / name).write_text(json.dumps(manifest), encoding="utf-8")
        return name

    def submission(self, read):
        claims, issuers, remaining = [], {}, []
        for block in read.blocks:
            if block.source_id in self.background:
                remaining.append(dict(at=[dict(block=block.block_id)], state="background",
                                      reason="Prior design order. The revision cites its own authorization."))
            if block.source_id not in self.rows:
                continue
            role, rows = self.rows[block.source_id]
            anchor = dict(block=block.block_id)
            issuers.setdefault(role, []).append(anchor)
            for claim in rows[read.block_texts[block.block_id]]:
                identity = "owner" if claim["body"]["kind"] == "grant" else f"claim-{len(claims)}"
                claims.append(dict(id=identity, instrument=role, at=[anchor], **claim))
        instruments = [dict(id=role, role=role, issuer=role + "-office", revision="A", state="issued",
                            signed=True, at=anchors) for role, anchors in issuers.items()]
        return dict(version="bind.v1", instruments=instruments, claims=claims, remaining=remaining)


class OriginalStudyTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.assert_idle()
        self.profile = _profile()
        self.addCleanup(self.assert_restored)
        self.dispatches = []
        self.trusted = {}
        self.review_targets = set()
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

    def authenticate(self, payload, prior):
        self.assertIn(prior.review_target, self.review_targets)
        self.assertEqual(payload["target_sha256"], prior.review_target)
        self.assertEqual(payload["proof_ref"], "signed-review-record")
        return True, "site-engineer"

    def call(self, root, name, *, mcp=False, **arguments):
        operations = build_operations(root=root)
        operations.reviewer_auth = self.authenticate
        for review in self.trusted.values():
            operations.service.register_trusted_review(review)
        if mcp:
            result = asyncio.run(_mcp(operations, name, arguments))
        else:
            output = StringIO()
            with patch("sys.stdin", StringIO(json.dumps(arguments))), redirect_stdout(output):
                code = main(operations, (name[3:].replace("_", "-"), "--json", "-"))
            self.assertIn(code, (0, 3), output.getvalue()[:500])
            result = json.loads(output.getvalue())
        for review in operations.service.trusted_reviews:
            self.trusted[review.review_id] = review
        self.assertIn(result["status"], ("ok", "planned", "withheld"), result.get("remedy", result.get("message")))
        return result

    def inspect(self, root, scope, **inputs):
        schedule = SiteSchedule(scope, **inputs)
        self.sources = schedule.documents
        starts = len(self.dispatches)
        source = schedule.write(root)
        reply = self.call(root, "pv_inspect", action="read", project=scope, sources=[source])
        self.assertEqual(reply["intake_state"], "needs_binding")
        read = build_operations(root=root).workspace.inspect(evidence_id=reply["evidence_id"])
        packet = self.call(root, "pv_inspect", action="bind", evidence_id=read.evidence_id,
                           submission=schedule.submission(read), mcp=True)
        self.assertEqual((packet["intake_state"], packet["assurance_level"]), ("ready", "operator_interpreted"))
        self.assertEqual(packet["coverage"]["unresolved"], 0)
        if schedule.options:
            bound = build_operations(root=root).workspace.inspect(evidence_id=packet["evidence_id"])
            self.review_targets.add(bound.review_target)
            packet = self.call(root, "pv_inspect", action="review", evidence_id=bound.evidence_id,
                               submission=plant.review_payload(bound))
            self.assertEqual(packet["assurance_level"], "independently_reviewed")
        self.assertEqual(len(self.dispatches), starts)
        return packet, dict(case_id=scope, authority_id=packet["authority_id"], evidence_id=packet["evidence_id"])

    def recover(self, contents):
        return verify_archive(contents, trusted_reviews=tuple(self.trusted.values()))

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
        archive = (root / name).read_bytes()
        policy = self.recover(archive).adjudication.plan.policy
        if policy.ledger.assurance_level == "operator_interpreted":
            self.assertEqual(result["outcome"], dict(type="Withheld", required_evidence=["independent_review_required"]))
            self.assertEqual(result["permitted_uses"], ["compare"])
        elif result["outcome"]["type"] == "Recommended":
            self.assertEqual(result["permitted_uses"], ["compare", "recommend", "construct", "quote"])
        return result, archive

    def replay(self, contents):
        study = self.recover(contents)
        decision = study.adjudication
        runs = [decision.plan.baseline] if decision.plan.baseline else []
        runs.extend(item.receipt for item in decision.receipts)
        before = len(self.dispatches)
        with TemporaryDirectory() as temporary:
            receiver = Path(temporary)
            name = "sealed.zip"
            (receiver / name).write_bytes(contents)
            audit = self.call(receiver, "pv_verify", mode="audit", artifact=name)
            reviewed = decision.plan.policy.ledger.assurance_level == "independently_reviewed"
            self.assertEqual(audit["verification"], dict(
                archive_integrity="passed", source_anchors="passed", machine_reconstruction="passed",
                documentary_review="passed" if reviewed else "unreviewed",
                engineering_recomputation="passed", native_replay="not_requested"))
            self.assertEqual(audit["disclosure"]["bundle_id"], decision.plan.policy.ledger.bundle_id)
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
        self.assertEqual(checked["verification"], dict(audit["verification"], native_replay="passed"))
        self.assertEqual(checked["disclosure"], audit["disclosure"])
        self.assertEqual(len(self.dispatches) - before, len(runs))
        self.assertIn("replay", checked["message"].lower())
        print(f"ZIP only: {len(runs)} exact interval replay(s), 0.0000% difference", flush=True)

    def check_native(self, archive, *, roof=False, revision=False, tilt=22, limit=27.5):
        study = self.recover(archive)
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
        packet, binding = self.inspect(self.root, scope, roof=True, economics="blank")
        names, section, tilt = ("Copper", "Willow"), "East", 12
        self.assertIn("sensitivity_only", {item["code"] for item in packet["holds"]})
        plan = self.call(self.root, "pv_plan_comparison", **binding, policy_id=packet["policy_id"], budget=2,
                         candidate_ids=packet["candidate_ids"])
        self.assertEqual(self.dispatches, [])
        result, archive = self.execute(self.root, plan, 2)
        self.assertEqual(result["status"], "withheld")
        self.assertIsNone(result["outcome"].get("selected_id"))
        self.assertEqual(result["budget_used"], 2)
        self.assertEqual({item["candidate_id"] for item in result["quantities"]}, set(names))
        for binding in self.recover(archive).adjudication.receipts:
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
        packet, binding = self.inspect(self.root, scope, composite=True)
        facts, cursor = [], None
        while True:
            args = dict(action="read", evidence_id=packet["evidence_id"], view="facts")
            if cursor:
                args["cursor"] = cursor
            view = self.call(self.root, "pv_inspect", **args)
            facts.extend(view["facts"])
            cursor = view["page"].get("next_cursor")
            if not cursor:
                break
        owner, = [item for item in facts if item["field"] == "authorization"]
        self.assertEqual(owner["source_id"], "Mandate.txt")
        self.assertEqual(set(packet["candidate_ids"]), {"Reed", "Juniper"})
        plan = self.call(self.root, "pv_plan_comparison", **binding, policy_id=packet["policy_id"], budget=2,
                         candidate_ids=packet["candidate_ids"])
        result, archive = self.execute(self.root, plan, 2)
        self.assertEqual(result["outcome"].get("selected_id"), "Juniper", result["outcome"])
        self.assertEqual(len(result["settlement"]), 2)
        with ZipFile(BytesIO(archive)) as package:
            for source in self.sources:
                self.assertEqual(package.read("evidence/source/" + source.logical_id), source.data)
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
        parent = self.recover(archive).adjudication.receipts[0].receipt
        _, binding = self.inspect(self.root, scope, parent=parent)
        change = self.call(self.root, "pv_plan_revision", baseline_run_id=result["run_id"], budget=2,
                           project="Field.PRJ", variant="Field.VC0", year=2025, **binding)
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
                values = {item["incremental_npv_minor"] for item in result["settlement"]}
                self.assertEqual(values, {0, -125000})
                if case == "withheld":
                    self.assertEqual(result["permitted_uses"], [])
                    self.assertIn("commercial_gap", {item["code"] for item in result["holds"]})
                if restricted:
                    codes = {item["code"] for item in result["holds"]}
                    self.assertEqual(codes, {"quotation_restricted", "recommendation_restricted",
                                             "construction_restricted", "sensitivity_only", "unresolved_conflict"})
                    self.assertEqual(result["holds"], plan["holds"])
                print(f"{case}: {expected}; {result['settlement']}", flush=True)
                self.check_native(archive, roof=restricted)
                self.replay(archive)
