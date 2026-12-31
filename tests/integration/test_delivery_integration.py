"""Cross-boundary handover recovery and adversarial archive mutations."""

from dataclasses import replace
from hashlib import sha256
from io import BytesIO
import json
import struct
import unittest
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile
import zlib

import pvsyst_auto.domain as domain
from pvsyst_auto.decision import TariffSchedule, adjudicate, settle_columnar_year1
from pvsyst_auto.delivery.archive import build_archive
from pvsyst_auto.delivery.integrity import verify_archive
from pvsyst_auto.delivery.manifest import build_manifest
from pvsyst_auto.delivery.render import render_csv, render_report
from pvsyst_auto.delivery.views import build_views
from pvsyst_auto.verify import read_runs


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
    )
    source = domain.Source("survey", "r2", digest(REGISTER), "1" * 64)
    facts = tuple(domain.CandidateFact(
        key, "cell:" + key, source.source_id, source.revision, field, str(value), value,
        domain.FIELD_SPECS[field].unit, field, condition, subject, scope,
    ) for key, field, value, scope, subject, condition in rows)
    return domain.EvidenceLedger((source,), facts, "design", "test", tuple(item.fact_id for item in facts), CLEAR)


def roof_execution():
    topology = domain.Topology("demo", (domain.StringAssignment("row", "roof", "panel", 6, "inv", 1),))
    spec = domain.ProjectSpec(
        roof_ledger(), "ci_roof", domain.PhysicalIntent("example", "site", digest(b"MET"), 6, "count", False),
        (domain.Plane("roof", 12, 3, 6, "survey"),),
        (domain.Equipment("module", "panel", digest(b"PAN"), "module"),
         domain.Equipment("inverter", "unit", digest(b"OND"), "inverter")),
        domain.ProposedWiring(topology), None, CLEAR,
    )
    model = domain.ModelPlan(
        spec, (domain.Inverter("inv", "unit", 1),), (domain.Loss("soiling", 0.01),),
        ("EArray", "IL_Imax", "E_Grid"), (domain.Finding("pass", "fit", ("survey",), "fits"),), CLEAR,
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


def decision_example():
    east = roof_execution()
    west = replace(east, model=replace(east.model, losses=(domain.Loss("soiling", 0.02),)))
    exclusion = domain.Hold("hard_infeasible", "fit", "plane", ("launch",), ("survey",), "Resize the layout")
    blocked = replace(east.model, holds=east.model.holds | domain.HoldSet((exclusion,)),
                      findings=(domain.Finding("hard_infeasible", "fit", ("survey",), "outside"),))
    candidates = (domain.CandidatePlan("east", east), domain.CandidatePlan("west", west),
                  domain.CandidatePlan("north", blocked))
    policy = domain.ConstraintPolicy(east.model.spec.ledger, ("east", "west", "north"), CLEAR)
    plan = domain.StudyPlan("8" * 64, policy, candidates, native_receipt(east, "anchor"))
    bindings = (domain.ReceiptBinding("east", native_receipt(east, "east")),)
    bindings += (domain.ReceiptBinding("west", native_receipt(west, "west", 5.0)),)
    settlement = tuple(domain.Settlement(item.receipt.run_id, "a" * 64, -37, "EUR") for item in bindings)
    return adjudicate(plan, bindings, settlement=settlement, uncertainty=1)


def seal(decision):
    plan = decision.plan
    request = domain.SealedRequest(plan.physical_request_sha256, plan.policy.ledger.evidence_id, "a" * 64, None)
    assets = {SOURCE: REGISTER}
    runs = [binding.receipt for binding in decision.receipts]
    if plan.baseline:
        runs.append(plan.baseline)
    for receipt in runs:
        prefix = f"runs/{receipt.run_id}/native/"
        assets[prefix + "UserHourly/Intervals.csv"] = result_csv(
            receipt.attempts[-1].launch_id, receipt.readback.series[-1].samples[0])
        for dependency in receipt.execution.dependencies:
            if dependency.redistributable:
                assets[prefix + dependency.name] = NATIVE.get(dependency.role, dependency.role.encode())
    inventory = tuple(domain.Asset(name, digest(data), "evidence" if name == SOURCE else "native")
                      for name, data in assets.items())
    return domain.StudyArtifact(request, plan.plan_sha256, decision, inventory), assets


def unpack(data):
    with ZipFile(BytesIO(data)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def repack(members, *, extra=None, compression=ZIP_STORED):
    stream = BytesIO()
    with ZipFile(stream, "w", compression=compression) as archive:
        for name, data in members.items():
            archive.writestr(name, data)
        if extra is not None:
            archive.writestr(extra, b"extra")
    return stream.getvalue()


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
            path = f"runs/{run.run_id}/native/UserHourly/Intervals.csv"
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

    def test_canonical_documents_include_loser_baseline_and_exclusion(self):
        self.assertEqual(verify_archive(self.data), self.artifact)
        self.assertEqual(build_archive(self.artifact, assets=self.assets), self.data)
        self.assertEqual(self.members["manifest.json"], build_manifest(self.artifact))
        manifest = json.loads(self.members["manifest.json"])
        self.assertEqual(manifest["files"], {key: digest(data) for key, data in self.members.items()
                                             if key != "manifest.json"})
        report = self.members["report.md"].decode()
        self.assertEqual(report, render_report(build_views(self.artifact)))
        self.assertIn("outside", report)
        self.assertTrue({"assumptions.json", "summary.csv", "monthly.csv", "study.json"} <= self.members.keys())
        self.assertEqual(sum(name.endswith("/receipt.json") for name in self.members), 3)
        self.assertNotRegex(report + str(list(self.members)), "[0-9a-fA-F]{64}")

    def single_run(self, name, grid):
        execution = roof_execution()
        inputs = tuple(item for item in execution.dependencies if item.redistributable)
        execution = replace(execution, dependencies=inputs)
        policy = domain.ConstraintPolicy(execution.model.spec.ledger, (name,), CLEAR)
        plan = domain.StudyPlan("8" * 64, policy, (domain.CandidatePlan(name, execution),))
        binding = domain.ReceiptBinding(name, native_receipt(execution, name, grid))
        return seal(adjudicate(plan, (binding,)))

    def test_single_run_archive_uses_bound_inputs_and_cashflows(self):
        study, assets = self.single_run("east", 7.0)
        origin = domain.InputProvenance("tilt", "12°", "user_assumption", "site team")
        design = domain.DirectDesignSpec("test", "ci_roof", provenance=(origin,), unverified_items=("roof",))
        run = dict(run_id="east", study_id="survey", name="East roof", dc_kwp=6, ac_kw=5, diagnostics=dict(grid_kwh=7),
                   economics=dict(cashflows=[dict(year=0, net_cashflow=-100)]))
        extra = {"evidence/design.json": domain.canonical_bytes(("pvsyst_auto", "direct-input", "design", design)),
                 "evidence/run.json": json.dumps(run).encode()}
        records = tuple(domain.Asset(name, digest(data), "evidence") for name, data in extra.items())
        study = replace(study, assets=(*study.assets, *records))
        data = build_archive(study, assets=assets | extra)
        self.assertEqual(verify_archive(data), study)
        members = unpack(data)
        for label in ("East roof", "site team", "survey"):
            self.assertIn(label, members["report.md"].decode())
        self.assertEqual(json.loads(members["assumptions.json"])["unverified_items"], ["roof"])
        self.assertIn(b"-100", members["cashflow.csv"])

    def test_reindexed_comparison_cannot_replace_the_measured_winner(self):
        files = {}
        rows = []
        ranking = []
        for name, grid in (("east", 7.0), ("west", 5.0)):
            study, assets = self.single_run(name, grid)
            run = dict(run_id=name, name=name, documents={}, diagnostics=dict(grid_kwh=grid),
                       provenance=dict(facts=[], assumptions=[], defaults=[]))
            rows.append(run)
            path = "evidence/run.json"
            assets[path] = json.dumps(run).encode()
            record = domain.Asset(path, digest(assets[path]), "evidence")
            files[f"runs/{name}.zip"] = build_archive(replace(study, assets=(*study.assets, record)), assets=assets)
            ranking.append(dict(name=name, run_id=name, value=grid))
        for winner in ("east", "west"):
            comparison = dict(run_ids=["east", "west"], objective="energy", reference=None, ranking=ranking,
                              selected_id=winner, recommendation=winner, tied=[])
            views = build_views(runs=tuple(rows), comparison=comparison)
            files["report.md"] = render_report(views).encode()
            files["summary.csv"] = render_csv(views)
            files["comparison.json"] = json.dumps(comparison).encode()
            manifest = dict(files={name: digest(data) for name, data in files.items()})
            archive = repack(files | {"manifest.json": json.dumps(manifest).encode()})
            if winner == "east":
                self.assertEqual([run.metadata["run_id"] for run in read_runs(archive)], comparison["run_ids"])
            else:
                with self.assertRaisesRegex(ValueError, "comparison differs from verified metrics"):
                    read_runs(archive)

    def test_reindexed_projections_and_changed_evidence_fail(self):
        for name in ("report.md", "runs/02/receipt.json", SOURCE, "monthly.csv", "assumptions.json"):
            changed = self.members[name] + b" "
            manifest = json.loads(self.members["manifest.json"])
            manifest["files"][name] = digest(changed)
            with self.subTest(name=name), self.assertRaises(ValueError):
                verify_archive(repack(self.members | {name: changed, "manifest.json": json.dumps(manifest).encode()}))
        for assets in ({}, self.assets | {SOURCE: b"changed"}, self.assets | {"unknown": b"extra"}):
            with self.assertRaises(ValueError):
                build_archive(self.artifact, assets=assets)

    def test_missing_extra_and_duplicate_members(self):
        for name in (SOURCE, "report.md", "manifest.json", "study.json",
                     next(member for member in self.members if member.endswith("/receipt.json"))):
            files = dict(self.members)
            files.pop(name)
            with self.subTest(missing=name), self.assertRaises(ValueError):
                verify_archive(repack(files))
        with self.assertRaisesRegex(ValueError, "unbound"):
            verify_archive(repack(self.members | {"evidence/unknown": b"extra"}))
        with self.assertWarns(UserWarning):
            duplicate = repack(self.members, extra="report.md")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            verify_archive(duplicate)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            verify_archive(repack(self.members, extra=SOURCE.upper()))
        aliases = {"evidence/CAFÉ.txt": b"first", "evidence/cafe\u0301.txt": b"second"}
        with self.assertRaisesRegex(ValueError, "duplicate"):
            verify_archive(repack(self.members | aliases))

    def test_deflate_cannot_hide_bytes_beyond_the_advertised_size(self):
        for name in (SOURCE, "report.md"):
            content = self.members[name]
            files = self.members | {name: content + b"unbound tail"}
            forged = bytearray(repack(files, compression=ZIP_DEFLATED))
            central = forged.rindex(name.encode()) - 46
            with ZipFile(BytesIO(forged)) as archive:
                local = archive.getinfo(name).header_offset
            for offset in (local + 14, central + 16):
                struct.pack_into("<I", forged, offset, zlib.crc32(content))
                struct.pack_into("<I", forged, offset + 8, len(content))
            with self.subTest(member=name), self.assertRaises(ValueError):
                verify_archive(bytes(forged))
