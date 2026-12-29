"""Synthetic sealed studies and adversarial, in-memory receiver checks."""

import csv
from dataclasses import FrozenInstanceError, replace
from hashlib import sha256
from io import BytesIO, StringIO
import json
import struct
from types import MappingProxyType
import unittest
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo
import zlib

import pvsyst_auto.domain as domain
from pvsyst_auto.delivery.archive import build_archive
from pvsyst_auto.delivery.integrity import verify_archive
from pvsyst_auto.delivery.manifest import build_manifest
from pvsyst_auto.delivery.render import render_report
from pvsyst_auto.delivery.views import ReportViews, build_views


REGISTER = b"synthetic roof survey, revision 2\n"
SOURCE = "evidence/survey-Δ.txt"
CLEAR = domain.HoldSet(())


def digest(data):
    return sha256(data).hexdigest()


def roof_ledger():
    rows = (
        ("site", "site", "example", "project", "test", "declared"),
        ("count", "total_quantity", 6, "project", "test", "declared"),
        ("module", "equipment", "panel", "module", "panel", "declared"),
        ("inverter", "equipment", "unit", "inverter", "unit", "declared"),
        ("survey", "geometry", "outline", "plane", "roof", "declared"),
        ("second", "geometry", "outline", "plane", "roof", "declared"),
        ("section", "roof_section", "cross-section", "plane", "roof", "installed"),
        ("study", "study_only_authority", "study", "plane", "roof", "study_only"),
        ("permit", "authorization", "test permit", "project", "test", "approved"),
    )
    source = domain.Source("survey", "r2", digest(REGISTER), "1" * 64)
    facts = tuple(domain.CandidateFact(
        key, "cell:" + key, source.source_id, source.revision, field, str(value), value,
        domain.FIELD_SPECS[field].unit, field, condition, subject, scope,
    ) for key, field, value, scope, subject, condition in rows)
    conflict = domain.ConflictRecord("outline", "equivalent", ("survey", "second"), ("launch",), "Keep both")
    return domain.EvidenceLedger(
        (source,), facts, "design", "test", ("permit", "study"), tuple(item.fact_id for item in facts),
        (conflict,), (), (), (), (), CLEAR,
    )


def roof_execution(study_only):
    holds = CLEAR
    if study_only:
        holds = domain.HoldSet((domain.Hold(
            "sensitivity_only", "roof", "plane", ("construct", "quote", "recommend"), ("study",),
            "Supply the sealed section",
        ),))
    topology = domain.Topology("demo", (domain.StringAssignment("row", "roof", "panel", 6, "inv", 1),))
    spec = domain.ProjectSpec(
        roof_ledger(), "ci_roof", domain.PhysicalIntent("example", "site", digest(b"MET"), 6, "count", False),
        (domain.Plane("roof", 12, 3, 6, "survey", "study" if study_only else "section"),),
        (domain.Equipment("module", "panel", digest(b"PAN"), "module"),
         domain.Equipment("inverter", "unit", digest(b"OND"), "inverter")),
        domain.ProposedWiring(topology, ("permit",), None), None, holds,
    )
    model = domain.ModelPlan(
        spec, (domain.Inverter("inv", "unit", 1),), (domain.Loss("soiling", 0.01),),
        ("EArray", "IL_Imax"), (domain.Finding("pass", "fit", ("survey",), "fits"),), holds,
    )
    roles = ("PRJ", "variant", "SIT", "MET", "scene", "SFI", "PAN", "OND", "transitive")
    dependencies = tuple(domain.Dependency(role, role, digest(role.encode()), role != "transitive")
                         for role in roles)
    output = domain.OutputContract(digest(b"MET"), model.required_observations, "gregorian", 0, 3600, 1, False)
    return domain.NativeExecutionPlan(model, dependencies, "2" * 64, domain.Runtime("3" * 64, 1), output)


def native_receipt(execution, launch):
    model = execution.model
    saved = domain.SavedModel(model.spec.wiring.topology, model.inverters, model.losses, model.model_id, "4" * 64)
    series = (domain.IntervalSeries("EArray", "kWh", (0,), (9,)), domain.IntervalSeries("IL_Imax", "kWh", (0,), (0,)))
    readback = domain.IntervalReadback(
        digest(b"MET"), execution.output.sfi_variables, "gregorian", series,
        (domain.LossObservation("IL_Imax", 0, 9),),
    )
    findings = tuple(domain.VerificationFinding(check, "5" * 64, "verified")
                     for check in ("dependencies", "saved_model", "intervals"))
    attempts = (domain.Attempt(launch, "success", "6" * 64),)
    if launch == "west":
        attempts = (domain.Attempt("earlier", "timeout", "7" * 64), *attempts)
    return domain.NativeReceipt(execution, "8" * 64, "9" * 64, attempts, digest(launch.encode()), saved,
                                readback, findings, model.holds)


def decision_example(*, study_only=False, pending=False):
    east = roof_execution(study_only)
    west = replace(east, model=replace(east.model, losses=(domain.Loss("soiling", 0.02),)))
    exclusion = domain.Hold("hard_infeasible", "fit", "plane", ("launch",), ("survey",), "Resize the layout")
    blocked = replace(east.model, holds=east.model.holds | domain.HoldSet((exclusion,)),
                      findings=(domain.Finding("hard_infeasible", "fit", ("survey",), "outside"),))
    candidates = (domain.CandidatePlan("east", east), domain.CandidatePlan("west", west.model if pending else west),
                  domain.CandidatePlan("north", blocked))
    policy = domain.ConstraintPolicy(east.model.spec.ledger, (), (), ("native_readback",), 5,
                                     ("east", "west", "north"), None, CLEAR)
    plan = domain.StudyPlan("8" * 64, policy, candidates, "permit", native_receipt(east, "anchor"))
    bindings = (domain.ReceiptBinding("east", native_receipt(east, "east")),)
    if not pending:
        bindings += (domain.ReceiptBinding("west", native_receipt(west, "west")),)
    settlement = tuple(domain.Settlement(item.receipt.run_id, "a" * 64, -37, "EUR") for item in bindings)
    uses = ("compare",)
    if study_only:
        outcome = domain.Withheld(("section proof",))
    elif pending:
        outcome = domain.NeedsVerification(("west",), 3)
    else:
        outcome = domain.Recommended("east", "test", 2, holds=CLEAR)
        uses = ("compare", "recommend")
    return domain.Adjudication(plan, bindings, settlement, outcome, 1, uses, east.model.holds)


def seal(decision):
    plan = decision.plan
    request = domain.SealedRequest(plan.physical_request_sha256, plan.policy.ledger.evidence_id, "a" * 64, None)
    assets = {SOURCE: REGISTER}
    runs = [binding.receipt for binding in decision.receipts]
    if plan.baseline:
        runs.append(plan.baseline)
    for receipt in runs:
        prefix = f"runs/{receipt.run_id}/native/"
        assets[prefix + "result.csv"] = receipt.attempts[-1].launch_id.encode()
        for dependency in receipt.execution.dependencies:
            if dependency.redistributable:
                assets[prefix + dependency.name] = dependency.role.encode()
    inventory = tuple(domain.Asset(name, digest(data), "evidence" if name == SOURCE else "native")
                      for name, data in assets.items())
    return domain.StudyArtifact(request, plan.plan_sha256, decision, inventory), assets


def unpack(data):
    with ZipFile(BytesIO(data)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def repack(members, *, extra=None, checksums=True, compression=ZIP_STORED):
    files = dict(members)
    if checksums:
        files["SHA256SUMS"] = "".join(f"{digest(data)}  {name}\n" for name, data in sorted(files.items())
                                      if name != "SHA256SUMS").encode()
    stream = BytesIO()
    with ZipFile(stream, "w", compression=compression) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
        if extra is not None:
            archive.writestr(extra, b"other")
    return stream.getvalue()


def reindexed(members):
    package = json.loads(members["package.json"])
    package["files"] = {name: digest(data) for name, data in members.items()
                        if name not in ("package.json", "SHA256SUMS")}
    manifest = json.dumps(package, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return repack(members | {"package.json": manifest})


def restricted_challenger(decision, code, blocked, allowed):
    hold = domain.Hold(code, "west", "project", (blocked,), ("survey",), "Obtain separate clearance")
    holds = domain.HoldSet((hold,))
    first, challenger = decision.receipts
    receipt = replace(challenger.receipt, holds=holds)
    bindings = (first, replace(challenger, receipt=receipt))
    return replace(decision, receipts=bindings, holds=holds, outcome=replace(decision.outcome, holds=holds),
                   permitted_uses=("compare", "recommend", allowed))


class DeliveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.artifact, cls.assets = seal(decision_example())
        cls.data = build_archive(cls.artifact, assets=cls.assets)
        cls.members = unpack(cls.data)

    def test_exact_layout_inventory_and_recovery(self):
        self.assertEqual(verify_archive(self.data), self.artifact)
        self.assertEqual(verify_archive(repack(self.members)), self.artifact)
        self.assertEqual(verify_archive(reindexed(self.members)), self.artifact)
        self.assertEqual(self.members["evidence/study.json"], domain.encode_record(self.artifact))
        self.assertEqual(self.members["decision.json"], domain.encode_record(self.artifact.adjudication))
        self.assertEqual(self.members["decision.md"], render_report(self.artifact).encode())
        self.assertEqual(self.members["package.json"], build_manifest(self.artifact))
        package = json.loads(self.members["package.json"])
        self.assertEqual(package["study_id"], self.artifact.study_id)
        self.assertEqual(package["outcome"]["selected_id"], "east")
        blocked = package["candidates"][-1]
        self.assertIsNone(blocked["run_id"])
        self.assertEqual(blocked["holds"]["holds"][0]["remedy"], "Resize the layout")
        self.assertEqual(package["holds"]["holds"], [])
        self.assertEqual(package["files"], {name: digest(data) for name, data in self.members.items()
                                            if name not in ("SHA256SUMS", "package.json")})
        self.assertEqual({name: self.members[name] for name in self.assets}, self.assets)
        expected = "".join(f"{digest(content)}  {name}\n" for name, content in sorted(self.members.items())
                           if name != "SHA256SUMS")
        self.assertEqual(self.members["SHA256SUMS"], expected.encode())
        reverse = MappingProxyType(dict(reversed(self.assets.items())))
        self.assertEqual(build_archive(self.artifact, assets=reverse), self.data)

    def test_baseline_loser_and_attempts_are_not_dropped(self):
        views = build_views(self.artifact)
        self.assertIsInstance(views, ReportViews)
        with self.assertRaises(FrozenInstanceError):
            views.decision.scope = "changed"
        self.assertEqual([run.candidate_id for run in views.runs], [None, "east", "west"])
        self.assertEqual(views.decision.budget_used, 4)
        self.assertFalse(views.candidates[-1].feasible)
        self.assertIsNone(views.candidates[-1].run_id)
        self.assertEqual(len([name for name in self.members if name.endswith("/receipt.json")]), 3)
        for run in views.runs:
            receipt = self.members[f"runs/{run.run_id}/receipt.json"]
            self.assertEqual(receipt, domain.encode_record(run.receipt))
            self.assertIn(run.run_id, self.members["decision.md"].decode())
        rows = list(csv.DictReader(StringIO(self.members["decision.csv"].decode(), newline="")))
        values = {(row["field"], row["value"]) for row in rows}
        self.assertTrue({("status", "timeout"), ("loss_kwh", "0.0"), ("amount_minor", "-37"),
                         ("remedy", "Resize the layout"), ("remedy", "Keep both"), ("selected_id", "east")} <= values)

    def test_held_roof_keeps_restrictions_remedies_and_numbers(self):
        artifact, assets = seal(decision_example(study_only=True))
        data = build_archive(artifact, assets=assets)
        self.assertEqual(verify_archive(data), artifact)
        members = unpack(data)
        for name in ("package.json", "decision.json", "decision.md", "decision.csv", "evidence/study.json"):
            for token in (b"Withheld", b"section proof", b"sensitivity_only", b"Supply the sealed section",
                          b"recommend", b"construct", b"quote"):
                self.assertIn(token, members[name])
            self.assertNotIn(b"selected_id", members[name])
        self.assertIn(b"-37", members["decision.md"])
        self.assertIn(b"IL_Imax", members["decision.csv"])

    def test_construction_and_quote_are_independent_of_selection_and_each_other(self):
        for code, blocked, allowed in (("construction_restricted", "construct", "quote"),
                                      ("quotation_restricted", "quote", "construct")):
            with self.subTest(restriction=code):
                decision = restricted_challenger(self.artifact.adjudication, code, blocked, allowed)
                artifact, assets = seal(decision)
                data = build_archive(artifact, assets=assets)
                self.assertEqual(verify_archive(data), artifact)
                members = unpack(data)
                package = json.loads(members["package.json"])
                self.assertEqual(package["outcome"]["selected_id"], "east")
                self.assertEqual(package["permitted_uses"], ["compare", "recommend", allowed])
                self.assertEqual(package["holds"]["holds"][0]["prohibited_uses"], [blocked])
                self.assertEqual(package["candidates"][1]["holds"], package["holds"])
                self.assertEqual(build_views(artifact).candidates[1].holds, decision.holds)
                for name in ("decision.json", "decision.md", "decision.csv"):
                    self.assertIn(code.encode(), members[name])
                    self.assertIn(b"Obtain separate clearance", members[name])
                self.assertIn(f"permitted_uses: compare, recommend, {allowed}", render_report(artifact))
                with self.assertRaisesRegex(ValueError, "prohibited use"):
                    replace(decision, permitted_uses=(*decision.permitted_uses, blocked))

    def test_omitting_loser_restrictions_cannot_hide_behind_unchanged_run_id(self):
        decision = restricted_challenger(self.artifact.adjudication, "quotation_restricted", "quote", "construct")
        artifact, assets = seal(decision)
        members = unpack(build_archive(artifact, assets=assets))
        receipt = decision.receipts[1].receipt
        stripped = replace(receipt, holds=CLEAR)
        self.assertEqual(stripped.run_id, receipt.run_id)
        name = f"runs/{receipt.run_id}/receipt.json"
        for member in (name, "decision.json", "decision.md", "decision.csv", "package.json"):
            with self.subTest(member=member):
                self.assertIn(b"quotation_restricted", members[member])
                self.assertNotIn(b"quotation_restricted", self.members[member])
                with self.assertRaises(ValueError):
                    verify_archive(reindexed(members | {member: self.members[member]}))
        root = json.loads(members["evidence/study.json"])
        root["adjudication"]["holds"]["holds"].clear()
        altered = json.dumps(root, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        with self.assertRaisesRegex(ValueError, "discarded hold"):
            verify_archive(reindexed(members | {"evidence/study.json": altered}))

    def test_no_projection_can_invent_a_winner_for_a_withheld_study(self):
        artifact, assets = seal(decision_example(study_only=True))
        members = unpack(build_archive(artifact, assets=assets))
        for name in ("decision.json", "decision.csv", "decision.md", "package.json"):
            with self.subTest(member=name):
                self.assertNotIn(b"selected_id", members[name])
                self.assertIn(b"selected_id", self.members[name])
                with self.assertRaises(ValueError):
                    verify_archive(reindexed(members | {name: self.members[name]}))

    def test_needs_verification_has_no_screened_run(self):
        artifact, assets = seal(decision_example(pending=True))
        data = build_archive(artifact, assets=assets)
        self.assertEqual(verify_archive(data), artifact)
        views = build_views(artifact)
        self.assertIsNone(views.candidates[1].run_id)
        self.assertEqual([run.candidate_id for run in views.runs], [None, "east"])
        self.assertIn("remaining_budget: 3", render_report(artifact))
        self.assertIn("missing: west", render_report(artifact))
        self.assertNotIn("selected_id", render_report(artifact))
        self.assertEqual(len({name.split("/")[1] for name in unpack(data) if name.startswith("runs/")}), 2)

    def test_tie_does_not_grow_a_selection(self):
        decision = replace(self.artifact.adjudication, outcome=domain.Tie(("west", "east"), 1),
                           permitted_uses=("compare",))
        artifact, assets = seal(decision)
        data = build_archive(artifact, assets=assets)
        self.assertEqual(verify_archive(data), artifact)
        self.assertIn("tied_candidates: west, east", render_report(artifact))
        for name, content in unpack(data).items():
            with self.subTest(member=name):
                self.assertNotIn(b"selected_id", content)

    def test_no_receipts_means_no_run_members(self):
        example = decision_example(pending=True)
        plan = replace(example.plan, baseline=None)
        decision = replace(example, plan=plan, receipts=(), settlement=(),
                           outcome=domain.NeedsVerification(("east", "west"), 5))
        artifact, assets = seal(decision)
        data = build_archive(artifact, assets=assets)
        self.assertEqual(verify_archive(data), artifact)
        self.assertFalse(any(name.startswith("runs/") for name in unpack(data)))

    def test_markdown_and_csv_keep_untrusted_text_in_one_cell(self):
        remedy = '=1+3, "check" | <tag>\n# Other result'
        hold = domain.Hold("quotation_restricted", "terms", "commercial", ("quote",), ("permit",), remedy)
        holds = domain.HoldSet((hold,))
        decision = self.artifact.adjudication
        artifact, assets = seal(replace(decision, outcome=replace(decision.outcome, holds=holds), holds=holds))
        members = unpack(build_archive(artifact, assets=assets))
        markdown = members["decision.md"].decode()
        self.assertIn(r'"check" \| &lt;tag&gt; # Other result', markdown)
        self.assertNotIn("\n# Other result", markdown)
        rows = csv.DictReader(StringIO(members["decision.csv"].decode(), newline=""))
        remedies = [row["value"] for row in rows if row["field"] == "remedy"]
        self.assertIn("'" + remedy, remedies)
        self.assertEqual(json.loads(members["package.json"])["holds"]["holds"][0]["remedy"], remedy)

    def test_build_requires_exact_immutable_asset_mapping(self):
        missing = dict(self.assets)
        missing.pop(SOURCE)
        for assets in (missing, self.assets | {"evidence/extra": b"extra"}, self.assets | {SOURCE: b"altered"},
                       self.assets | {SOURCE: bytearray(REGISTER)}, tuple(self.assets.items())):
            with self.assertRaises(ValueError):
                build_archive(self.artifact, assets=assets)
        for operation in (build_views, build_manifest, render_report):
            with self.assertRaises(ValueError):
                operation(self.artifact.adjudication)

    def test_inventory_must_cover_sources_and_each_run_result(self):
        inventory = self.artifact.assets
        result = next(item for item in inventory if item.name.endswith("/result.csv"))
        for asset in (inventory[0], result):
            with self.subTest(role=asset.role), self.assertRaisesRegex(ValueError, "missing"):
                build_manifest(replace(self.artifact, assets=tuple(item for item in inventory if item != asset)))
        dependency = next(item for item in inventory if item.name.endswith("/PAN"))
        changed = tuple(replace(item, sha256=digest(b"different")) if item == dependency else item for item in inventory)
        with self.assertRaisesRegex(ValueError, "dependency mismatch"):
            build_manifest(replace(self.artifact, assets=changed))

    def test_loser_requires_all_redistributable_dependencies_under_its_own_run(self):
        loser = self.artifact.adjudication.receipts[-1].receipt
        prefix = f"runs/{loser.run_id}/native/"
        self.assertNotIn(prefix + "transitive", self.assets)
        for role in ("PAN", "SFI", "variant"):
            name = prefix + role
            inventory = tuple(item for item in self.artifact.assets if item.name != name)
            assets = {key: value for key, value in self.assets.items() if key != name}
            with self.subTest(role=role), self.assertRaisesRegex(ValueError, "missing native dependency"):
                build_archive(replace(self.artifact, assets=inventory), assets=assets)

    def test_original_baseline_evidence_is_required_without_changing_the_run(self):
        decision = self.artifact.adjudication
        baseline = decision.plan.baseline
        model = baseline.execution.model
        ledger = model.spec.ledger
        original = b"earlier supporting survey"
        source = domain.Source("support", "prior", digest(original), "b" * 64)
        historical = replace(ledger, sources=(*ledger.sources, source))
        prior = replace(model, spec=replace(model.spec, ledger=historical))
        receipt = replace(baseline, execution=replace(baseline.execution, model=prior))
        self.assertEqual(receipt.run_id, baseline.run_id)
        artifact, assets = seal(replace(decision, plan=replace(decision.plan, baseline=receipt)))
        with self.assertRaisesRegex(ValueError, "missing evidence"):
            build_archive(artifact, assets=assets)
        asset = domain.Asset("evidence/history.txt", source.sha256, "evidence")
        complete = replace(artifact, assets=(*artifact.assets, asset))
        data = build_archive(complete, assets=assets | {asset.name: original})
        self.assertEqual(verify_archive(data), complete)

    def test_multiblock_attachments_preserve_exact_bytes_and_roles(self):
        run_id = self.artifact.adjudication.receipts[1].receipt.run_id
        report = f"runs/{run_id}/native/observations.txt"
        summary = "evidence/settlement.csv"
        text = b"synthetic row\n" * 200000
        rows = b"\n".join(digest(str(index).encode()).encode() for index in range(4000))
        extras = (domain.Asset(report, digest(text), "report"), domain.Asset(summary, digest(rows), "settlement"))
        artifact = replace(self.artifact, assets=(*self.artifact.assets, *extras))
        data = build_archive(artifact, assets=self.assets | {report: text, summary: rows})
        self.assertEqual(verify_archive(data), artifact)
        members = unpack(data)
        self.assertEqual(members[report], text)
        self.assertEqual(members[summary], rows)
        with self.assertRaises(ValueError):
            verify_archive(reindexed(members | {report: text[:-1]}))

    def test_dependency_names_cannot_be_taken_by_reports_even_with_matching_bytes(self):
        dependency = next(item for item in self.artifact.assets if item.name.endswith("/PAN"))
        inventory = tuple(replace(item, role="report") if item == dependency else item for item in self.artifact.assets)
        with self.assertRaisesRegex(ValueError, "dependency mismatch"):
            build_manifest(replace(self.artifact, assets=inventory))
        alias = domain.Asset(dependency.name[:-3] + "TRANSITIVE", digest(b"other"), "report")
        with self.assertRaisesRegex(ValueError, "restricted native dependency name"):
            build_manifest(replace(self.artifact, assets=(*self.artifact.assets, alias)))

    def test_removing_whole_loser_subtree_and_manifest_row_is_detected(self):
        loser = self.artifact.adjudication.receipts[-1].receipt
        prefix = f"runs/{loser.run_id}/"
        files = {key: value for key, value in self.members.items() if not key.startswith(prefix)}
        package = json.loads(files["package.json"])
        package["runs"] = [item for item in package["runs"] if item["run_id"] != loser.run_id]
        files["package.json"] = json.dumps(package).encode()
        with self.assertRaisesRegex(ValueError, "missing or unbound"):
            verify_archive(reindexed(files))

    def test_no_orphan_runs_restricted_assets_or_reserved_member_overrides(self):
        receipt = self.artifact.adjudication.receipts[0].receipt
        prefix = f"runs/{receipt.run_id}/"
        for name, role, data in (
            ("runs/west/native/result.csv", "native", b"west"),
            ("runs/" + "0" * 64 + "/native/other", "native", b"other"),
            (prefix + "receipt.json", "receipt", domain.encode_record(receipt)),
            (prefix + "native/extra", "evidence", b"extra"),
            ("evidence/restricted", "evidence", b"transitive"),
            ("evidence/study.json", "evidence", b"other"),
            ("evidence/STUDY.JSON", "report", b"other"),
            ("evidence/study.json/part", "report", b"other"),
            ("decision.md", "report", b"other"),
            ("evidence/CON.txt", "report", b"other"),
            ("evidence/line\nbreak", "settlement", b"other"),
        ):
            extra = domain.Asset(name, digest(data), role)
            artifact = replace(self.artifact, assets=(*self.artifact.assets, extra))
            with self.subTest(member=name), self.assertRaises(ValueError):
                build_archive(artifact, assets=self.assets | {name: data})

    def test_every_projection_rejects_recomputed_manifest_and_checksums(self):
        for name, content in self.members.items():
            if name in self.assets or name == "SHA256SUMS":
                continue
            with self.subTest(member=name):
                files = self.members | {name: content + b" "}
                with self.assertRaisesRegex(ValueError, "projection mismatch"):
                    verify_archive(repack(files) if name == "package.json" else reindexed(files))

    def test_false_selection_and_edited_receipt_do_not_redefine_study(self):
        receipt = self.artifact.adjudication.receipts[-1].receipt
        name = f"runs/{receipt.run_id}/receipt.json"
        forged = replace(receipt, result_sha256=digest(b"different"))
        for member, original, altered in (
            ("decision.json", b'"selected_id":"east"', b'"selected_id":"west"'),
            ("decision.md", b"selected_id: east", b"selected_id: west"),
            ("decision.csv", b"selected_id,east", b"selected_id,west"),
            (name, self.members[name], domain.encode_record(forged)),
            (SOURCE, REGISTER, b"new survey"),
            (f"runs/{receipt.run_id}/native/result.csv", b"west", b"east"),
        ):
            self.assertIn(original, self.members[member])
            changed = self.members[member].replace(original, altered)
            with self.subTest(member=member):
                for data in (repack(self.members | {member: changed}), reindexed(self.members | {member: changed})):
                    with self.assertRaises(ValueError):
                        verify_archive(data)

    def test_missing_extra_and_duplicate_members(self):
        for name in (SOURCE, "decision.md", "package.json", "SHA256SUMS", "evidence/study.json",
                     next(member for member in self.members if member.endswith("/receipt.json"))):
            files = dict(self.members)
            files.pop(name)
            with self.subTest(missing=name), self.assertRaises(ValueError):
                verify_archive(repack(files, checksums=name != "SHA256SUMS"))
        with self.assertRaisesRegex(ValueError, "unbound"):
            verify_archive(repack(self.members | {"evidence/unknown": b"extra"}))
        with self.assertWarns(UserWarning):
            duplicate = repack(self.members, extra="decision.json")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            verify_archive(duplicate)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            verify_archive(repack(self.members, extra=SOURCE.upper()))
        aliases = {"evidence/CAFÉ.txt": b"first", "evidence/cafe\u0301.txt": b"second"}
        with self.assertRaisesRegex(ValueError, "duplicate"):
            verify_archive(reindexed(self.members | aliases))

    def test_unsafe_names_and_non_regular_entries(self):
        for name in ("../escape", "evidence/./item", "evidence//item", "/absolute", "C:/drive", "x:stream",
                     "evidence/a.", "evidence/a ", "evidence/nul.bin", "evidence/Lpt¹", "evidence/conout$",
                     "evidence/a\rb", "evidence/a\u202eb", "evidence/", "evidence/survey-Δ.txt/child"):
            with self.subTest(member=name), self.assertRaisesRegex(ValueError, "logical|unsafe|shadows"):
                verify_archive(repack(self.members, extra=name))
        for mode in (0o120777 << 16, 0o040755 << 16, 0x400):
            link = ZipInfo("evidence/link")
            link.external_attr = mode
            with self.subTest(mode=mode), self.assertRaisesRegex(ValueError, "unsafe"):
                verify_archive(repack(self.members, extra=link))

    def test_noncanonical_or_wrong_root_cannot_be_recovered(self):
        root = self.members["evidence/study.json"]
        for data in (self.members["decision.json"], b"not JSON", b"\xff", b"{}", b'{"type":null,' + root[1:],
                     root.replace(b'"schema_version":1', b'"schema_version":2', 1)):
            with self.assertRaises(ValueError):
                verify_archive(repack(self.members | {"evidence/study.json": data}))

    def test_checksum_bytes_and_zip_corruption(self):
        for data in (b"", bytearray(self.data), b"not a zip", self.data[:-1], b"prefix" + self.data,
                     self.data + b"extra", repack(self.members | {"SHA256SUMS": b""}, checksums=False),
                     repack(self.members).replace(REGISTER, b"!" * len(REGISTER), 1)):
            with self.assertRaises(ValueError):
                verify_archive(data)

    def test_receiver_rejects_inconsistent_zip_sizes_even_with_matching_hashes(self):
        data = repack(self.members)
        central = data.rindex(SOURCE.encode()) - 46
        self.assertEqual(data[central:central + 4], b"PK\x01\x02")
        with ZipFile(BytesIO(data)) as archive:
            local = archive.getinfo(SOURCE).header_offset
        for offset in (central + 24, local + 22):
            forged = bytearray(data)
            struct.pack_into("<I", forged, offset, len(REGISTER) + 1)
            with self.subTest(offset=offset), self.assertRaises(ValueError):
                verify_archive(bytes(forged))

    def test_misreported_member_count_is_not_an_unambiguous_archive(self):
        forged = bytearray(self.data)
        struct.pack_into("<HH", forged, len(forged) - 14, 1, 1)
        with self.assertRaises(ValueError):
            verify_archive(bytes(forged))

    def test_deflate_cannot_hide_bytes_beyond_the_advertised_size(self):
        for name in (SOURCE, "decision.md"):
            content = self.members[name]
            files = self.members | {name: content + b"unbound tail"}
            forged = bytearray(repack(files, checksums=False, compression=ZIP_DEFLATED))
            central = forged.rindex(name.encode()) - 46
            with ZipFile(BytesIO(forged)) as archive:
                local = archive.getinfo(name).header_offset
            for offset in (local + 14, central + 16):
                struct.pack_into("<I", forged, offset, zlib.crc32(content))
                struct.pack_into("<I", forged, offset + 8, len(content))
            with self.subTest(member=name), self.assertRaises(ValueError):
                verify_archive(bytes(forged))
