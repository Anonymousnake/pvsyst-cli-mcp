"""Cross-boundary handover recovery and adversarial archive mutations."""

from dataclasses import replace
from functools import cache
from hashlib import sha256
from io import BytesIO
import json
import struct
from types import MappingProxyType
import unittest
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile
import zlib

import pvsyst_auto.domain as domain
from pvsyst_auto.decision import TariffSchedule, settle_columnar_year1
from pvsyst_auto.delivery.archive import build_archive
from pvsyst_auto.delivery.integrity import verify_archive
from pvsyst_auto.delivery.manifest import build_manifest
from pvsyst_auto.delivery.render import render_report
from pvsyst_auto.delivery.views import build_views


REGISTER = b"synthetic roof survey, revision 2\n"
SOURCE = "evidence/survey-Δ.txt"
CLEAR = domain.HoldSet(())
NATIVE = {"SIT": b"TimeZone=0\n", "SFI": b"VarIdentWr=viEArray,viIL_Imax,viE_Grid,\n"}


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


@cache
def roof_execution(study_only):
    holds = CLEAR
    if study_only:
        claims = (("sensitivity_only", ("construct", "quote", "recommend")),
                  ("construction_restricted", ("construct",)), ("quotation_restricted", ("quote",)),
                  ("recommendation_restricted", ("recommend",)))
        holds = domain.HoldSet(tuple(domain.Hold(code, "roof", "plane", uses, ("survey", "study"),
                                                "Supply the sealed section proof") for code, uses in claims))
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
        ("EArray", "IL_Imax", "E_Grid"), (domain.Finding("pass", "fit", ("survey",), "fits"),), holds,
    )
    roles = ("PRJ", "variant", "SIT", "MET", "scene", "SFI", "PAN", "OND", "transitive")
    dependencies = tuple(domain.Dependency(role, role, digest(NATIVE.get(role, role.encode())), role != "transitive")
                         for role in roles)
    output = domain.OutputContract(digest(b"MET"), model.required_observations, "gregorian", 0, 3600, 1, False)
    return domain.NativeExecutionPlan(model, dependencies, "2" * 64, domain.Runtime("3" * 64, 1), output)


def result_csv(launch, grid):
    return (f"Run={launch}\ndate;EArray;IL_Imax;E_Grid\n;kWh;kWh;kWh\n1970-01-01T00:00:00;9;0;{grid}\n").encode()


def native_receipt(execution, launch, grid=7.0):
    model = execution.model
    saved = domain.SavedModel(model.spec.wiring.topology, model.inverters, model.losses, model.model_id, digest(b"variant"))
    series = (domain.IntervalSeries("EArray", "kWh", (0,), (9,)), domain.IntervalSeries("IL_Imax", "kWh", (0,), (0,)),
              domain.IntervalSeries("E_Grid", "kWh", (0,), (grid,)))
    readback = domain.IntervalReadback(
        digest(b"MET"), execution.output.sfi_variables, "gregorian", series,
        (domain.LossObservation("IL_Imax", 0, 9),),
    )
    result = digest(result_csv(launch, grid))
    proofs = {"dependencies": domain.fingerprint("native-inventory", execution.dependencies),
              "saved_model": saved.saved_sha256, "intervals": domain.fingerprint("native-intervals", result, readback)}
    findings = tuple(domain.VerificationFinding(check, proof, "verified") for check, proof in proofs.items())
    attempts = (domain.Attempt(launch, "success", "6" * 64),)
    if launch == "west":
        attempts = (domain.Attempt("earlier", "timeout", "7" * 64), *attempts)
    return domain.NativeReceipt(execution, "8" * 64, "9" * 64, attempts, result, saved,
                                readback, findings, model.holds)


@cache
def decision_example(*, study_only=False):
    east = roof_execution(study_only)
    west = replace(east, model=replace(east.model, losses=(domain.Loss("soiling", 0.02),)))
    exclusion = domain.Hold("hard_infeasible", "fit", "plane", ("launch",), ("survey",), "Resize the layout")
    blocked = replace(east.model, holds=east.model.holds | domain.HoldSet((exclusion,)),
                      findings=(domain.Finding("hard_infeasible", "fit", ("survey",), "outside"),))
    candidates = (domain.CandidatePlan("east", east), domain.CandidatePlan("west", west),
                  domain.CandidatePlan("north", blocked))
    policy = domain.ConstraintPolicy(east.model.spec.ledger, (), (), ("native_readback",), 5,
                                     ("east", "west", "north"), None, CLEAR,
                                     granted_uses=("launch", "compare", "recommend", "construct", "quote"),
                                     reviewed_uses=(), accountable_uses=("construct", "quote"))
    plan = domain.StudyPlan("8" * 64, policy, candidates, "permit", native_receipt(east, "anchor"))
    bindings = (domain.ReceiptBinding("east", native_receipt(east, "east")),)
    bindings += (domain.ReceiptBinding("west", native_receipt(west, "west", 5.0)),)
    settlement = tuple(domain.Settlement(item.receipt.run_id, "a" * 64, -37, "EUR") for item in bindings)
    uses = ("compare",)
    if study_only:
        outcome = domain.Withheld(tuple(hold.code + ": " + hold.remedy for hold in east.model.holds.holds
                                        if "recommend" in hold.prohibited_uses))
    else:
        outcome = domain.Recommended("east", "test", 2, holds=CLEAR)
        uses = ("compare", "recommend", "construct", "quote")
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
        assets[prefix + "result.csv"] = result_csv(receipt.attempts[-1].launch_id, receipt.readback.series[-1].samples[0])
        for dependency in receipt.execution.dependencies:
            if dependency.redistributable:
                assets[prefix + dependency.name] = NATIVE.get(dependency.role, dependency.role.encode())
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

    def test_resealed_clipping_underflow_cannot_be_presented_as_verified_zero(self):
        decision = self.artifact.adjudication
        first, second = decision.receipts
        original = first.receipt
        for token in (b"1e-999", b"-1e-999", b"0.0", b"-0e-12"):
            data = result_csv("east", 7.0).replace(b";9;0;", b";9;" + token + b";")
            proof = domain.fingerprint("native-intervals", digest(data), original.readback)
            findings = tuple(replace(item, evidence_sha256=proof) if item.check == "intervals" else item
                             for item in original.findings)
            run = replace(original, result_sha256=digest(data), findings=findings)
            settlements = replace(decision.settlement[0], run_id=run.run_id), decision.settlement[1]
            altered = replace(decision, receipts=(replace(first, receipt=run), second), settlement=settlements)
            artifact, assets = seal(altered)
            path = f"runs/{run.run_id}/native/result.csv"
            inventory = tuple(replace(item, sha256=digest(data)) if item.name == path else item for item in artifact.assets)
            artifact = replace(artifact, assets=inventory)
            archive = build_archive(artifact, assets=assets | {path: data})
            with self.subTest(token=token):
                if token in (b"0.0", b"-0e-12"):
                    self.assertEqual(verify_archive(archive), artifact)
                else:
                    with self.assertRaisesRegex(ValueError, "underflow"):
                        verify_archive(archive)

    def test_resealed_commercial_load_must_align_with_each_priced_receipt(self):
        decision = self.artifact.adjudication
        schedule = TariffSchedule("EUR", 0, 0.25, 0.10)
        load = domain.LoadSeries(digest(b"load"), (0,), 3600, (3,))
        prices = tuple(settle_columnar_year1(item.receipt, schedule=schedule, load=load) for item in decision.receipts)
        for supplied in (load, replace(load, timestamps_utc=(3600,)), replace(load, cadence_seconds=1800),
                         replace(load, timestamps_utc=(0, 3600), load_kw=(3, 3))):
            terms = schedule.terms_sha256(supplied)
            request = replace(self.artifact.request, load_sha256=load.source_sha256, tariff_sha256=terms)
            settlement = tuple(replace(item, tariff_sha256=terms) for item in prices)
            extra = {"evidence/tariff.json": domain.canonical_bytes(schedule),
                     "evidence/load.json": domain.canonical_bytes(supplied)}
            records = tuple(domain.Asset(name, digest(data), "settlement") for name, data in extra.items())
            artifact = replace(self.artifact, request=request, adjudication=replace(decision, settlement=settlement),
                               assets=(*self.artifact.assets, *records))
            archive = build_archive(artifact, assets=self.assets | extra)
            with self.subTest(load=supplied):
                if supplied == load:
                    self.assertEqual(verify_archive(archive), artifact)
                else:
                    with self.assertRaisesRegex(ValueError, "unaligned packaged load"):
                        verify_archive(archive)

    def test_exact_layout_inventory_and_recovery(self):
        self.assertEqual(verify_archive(self.data), self.artifact)
        self.assertEqual(verify_archive(repack(self.members)), self.artifact)
        self.assertEqual(verify_archive(reindexed(self.members)), self.artifact)
        self.assertEqual(self.members["evidence/study.json"], domain.encode_record(self.artifact))
        decision = json.loads(self.members["decision.json"])
        self.assertEqual(decision.pop("adjudication"), json.loads(domain.encode_record(self.artifact.adjudication)))
        self.assertEqual(decision, {k: v for k, v in json.loads(self.members["package.json"]).items() if k != "files"})
        self.assertEqual(decision["assurance_level"], "machine_structured")
        self.assertEqual(decision["documentary_review_status"], "not_requested")
        self.assertEqual(decision["permitted_uses"], ["compare", "recommend", "construct", "quote"])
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
