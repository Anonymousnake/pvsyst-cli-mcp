"""Synthetic sealed studies and adversarial, in-memory receiver checks."""

import csv
from dataclasses import FrozenInstanceError, replace
from functools import cache
from hashlib import sha256
from io import BytesIO, StringIO
import json
import struct
import unittest
from zipfile import ZIP_STORED, ZipFile, ZipInfo

import pvsyst_auto.domain as domain
from pvsyst_auto.decision import adjudicate, bound_schedule, settle_columnar_year1
from pvsyst_auto.delivery.archive import build_archive
from pvsyst_auto.delivery.integrity import verify_archive
from pvsyst_auto.delivery.manifest import build_manifest
from pvsyst_auto.delivery.render import render_report
from pvsyst_auto.delivery.views import ReportViews, build_views


REGISTER = b"synthetic roof survey, revision 2\n"
SOURCE = "evidence/survey-Δ.txt"
CLEAR = domain.HoldSet(())
GRANTS = ("launch", "compare", "recommend", "construct", "quote")
ACCOUNTABLE = ("construct", "quote")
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
def decision_example(*, study_only=False, pending=False, tied=False):
    east = roof_execution(study_only)
    west = replace(east, model=replace(east.model, losses=(domain.Loss("soiling", 0.02),)))
    exclusion = domain.Hold("hard_infeasible", "fit", "plane", ("launch",), ("survey",), "Resize the layout")
    blocked = replace(east.model, holds=east.model.holds | domain.HoldSet((exclusion,)),
                      findings=(domain.Finding("hard_infeasible", "fit", ("survey",), "outside"),))
    candidates = (domain.CandidatePlan("east", east), domain.CandidatePlan("west", west.model if pending else west),
                  domain.CandidatePlan("north", blocked))
    policy = domain.ConstraintPolicy(east.model.spec.ledger, (), (), ("native_readback",), 5,
                                     ("east", "west", "north"), None, CLEAR,
                                     granted_uses=GRANTS, accountable_uses=ACCOUNTABLE)
    plan = domain.StudyPlan("8" * 64, policy, candidates, "permit", native_receipt(east, "anchor"))
    bindings = (domain.ReceiptBinding("east", native_receipt(east, "east")),)
    if not pending:
        bindings += (domain.ReceiptBinding("west", native_receipt(west, "west", 8.0 if tied else 5.0)),)
    settlement = tuple(domain.Settlement(item.receipt.run_id, "a" * 64, -37, "EUR") for item in bindings)
    uses = ("compare",)
    if study_only:
        outcome = domain.Withheld(tuple(hold.code + ": " + hold.remedy for hold in east.model.holds.holds
                                        if "recommend" in hold.prohibited_uses))
    elif pending:
        outcome = domain.NeedsVerification(("west",), 3)
    elif tied:
        outcome = domain.Tie(("west", "east"), 1)
    else:
        outcome = domain.Recommended("east", "test", 2, holds=CLEAR)
        uses = ("compare", "recommend", "construct", "quote")
    return domain.Adjudication(plan, bindings, settlement, outcome, 1, uses, east.model.holds)


def seal(decision, *, schedule=None, offer=None):
    plan = decision.plan
    tariff = schedule.terms_sha256(None) if schedule else "a" * 64
    request = domain.SealedRequest(plan.physical_request_sha256, plan.policy.ledger.evidence_id, tariff, None)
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
    if schedule:
        assets["evidence/terms.json"] = domain.canonical_bytes(schedule)
        assets["evidence/offer.txt"] = offer
        inventory += (domain.Asset("evidence/terms.json", digest(assets["evidence/terms.json"]), "settlement"),
                      domain.Asset("evidence/offer.txt", digest(offer), "evidence"))
    return domain.StudyArtifact(request, plan.plan_sha256, decision, inventory), assets


def investment_ledger(ledger, status):
    meter = "account=Mill|period=1970"
    rows = (("objective", "project", "incremental_npv"), ("reference_candidate", "project", "Juniper"),
            ("candidate", "candidate=Aster", "Aster"), ("candidate", "candidate=Juniper", "Juniper"),
            ("tariff", "tariff:import:EUR", 0.18), ("tariff", "tariff:export:EUR", 0.1),
            ("settlement_boundary", meter, "E_Grid"), ("settlement_deduction", meter, "included"),
            ("capital_cost", "candidate=Aster", 100.165), ("capital_cost", "candidate=Juniper", 100),
            ("degradation", "project", 0), ("annual_opex", "project", 0), ("discount_rate", "project", 0.25),
            ("study_years", "project", 1), ("offer_status", "project", status), ("currency", "project", "EUR"),
            ("valuation_date", "project", "2026-12-01"), ("issue_date", "project", "2026-11-10"),
            ("valid_until", "project", "2027-01-10"))
    content = "".join(f"{field} ({column}): {value}\n" for field, column, value in rows).encode()
    source = domain.Source("proposal", "issued", digest(content), "3" * 64)
    terms = []
    for index, (field, column, value) in enumerate(rows, 1):
        spec = domain.FIELD_SPECS[field]
        terms.append(domain.CandidateFact(f"offer-{index}", f"line:{index}", source.source_id, source.revision,
                                          field, str(value), value, spec.unit, column, spec.conditions[0], "test",
                                          spec.scopes[0]))
    bands = (domain.TariffBand("Mill", "import", "EUR", 0.18), domain.TariffBand("Mill", "export", "EUR", 0.1))
    return replace(ledger, sources=(*ledger.sources, source), facts=ledger.facts + tuple(terms), tariffs=bands,
                   resolved_ids=ledger.resolved_ids + tuple(item.fact_id for item in terms)), content


def investment(*, restricted=False, pending=False, uncertainty=0.25, status="firm"):
    execution = roof_execution(restricted)
    ledger, offer = investment_ledger(execution.model.spec.ledger, status)
    model = replace(execution.model, spec=replace(execution.model.spec, ledger=ledger))
    first = replace(execution, model=model)
    second = replace(first, model=replace(model, losses=(domain.Loss("soiling", 0.02),)))
    candidates = (domain.CandidatePlan("Aster", first), domain.CandidatePlan("Juniper", second))
    policy = domain.ConstraintPolicy(ledger, (), (), ("native_readback", "settlement", "incremental_npv"), 4,
                                     ("Aster", "Juniper"), None, CLEAR,
                                     granted_uses=GRANTS, accountable_uses=ACCOUNTABLE)
    plan = domain.StudyPlan("8" * 64, policy, candidates, "permit", native_receipt(first, "prior"))
    receipt = native_receipt(first, "Aster", 7.0)
    if restricted:
        hold = domain.Hold("quotation_restricted", "supplier", "commercial", ("quote",), ("offer-15",), "Renew")
        receipt = replace(receipt, holds=receipt.holds | domain.HoldSet((hold,)))
    bindings = (domain.ReceiptBinding("Aster", receipt),)
    if not pending:
        bindings += (domain.ReceiptBinding("Juniper", native_receipt(second, "Juniper", 5.0)),)
    schedule = bound_schedule(ledger, utc_offset_minutes=0)
    prices = tuple(settle_columnar_year1(item.receipt, schedule=schedule, load=None) for item in bindings)
    if status == "indicative":
        decision = domain.Adjudication(plan, bindings, prices, domain.Withheld(("commercial_terms",)),
                                       uncertainty, ("compare",), CLEAR)
    else:
        decision = adjudicate(plan, bindings, settlement=prices, uncertainty=uncertainty)
    return seal(decision, schedule=schedule, offer=offer)


def unpack(data):
    with ZipFile(BytesIO(data)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def repack(members, *, checksums=True):
    files = dict(members)
    if checksums:
        files["SHA256SUMS"] = "".join(f"{digest(data)}  {name}\n" for name, data in sorted(files.items())
                                      if name != "SHA256SUMS").encode()
    stream = BytesIO()
    with ZipFile(stream, "w", compression=ZIP_STORED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return stream.getvalue()


def append_member(data, member):
    stream = BytesIO(data)
    with ZipFile(stream, "a") as archive:
        archive.writestr(member, b"other")
    return stream.getvalue()


def reindexed(members):
    package = json.loads(members["package.json"])
    package["files"] = {name: digest(data) for name, data in members.items()
                        if name not in ("package.json", "SHA256SUMS")}
    manifest = json.dumps(package, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return repack(members | {"package.json": manifest})


class DeliveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.artifact, cls.assets = seal(decision_example())
        cls.data = build_archive(cls.artifact, assets=cls.assets)
        cls.members = unpack(cls.data)
        cls.stored = repack(cls.members)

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

    def test_restricted_investment_preserves_exact_hold_union_and_verified_quantities_in_every_projection(self):
        artifact, assets = investment(restricted=True)
        decision = artifact.adjudication
        self.assertIsInstance(decision.outcome, domain.Withheld)
        expected = decision.plan.baseline.holds | decision.receipts[0].receipt.holds
        self.assertEqual(len(expected.holds), 5)
        data = build_archive(artifact, assets=assets)
        self.assertEqual(verify_archive(data), artifact)
        members = unpack(data)
        self.assertEqual(members["evidence/offer.txt"], assets["evidence/offer.txt"])
        projection = json.loads(members["decision.json"])
        self.assertEqual(domain.decode_value(domain.Adjudication, projection["adjudication"]), decision)
        views = build_views(artifact)
        self.assertEqual(views.decision.holds, expected)
        self.assertEqual([run.grid_kwh for run in views.runs], [7, 7, 5])
        package = json.loads(members["package.json"])
        self.assertEqual(domain.decode_value(domain.HoldSet, package["holds"]), expected)
        self.assertEqual(package["objective"], "incremental_npv")
        self.assertEqual(package["reference_candidate"], "Juniper")
        self.assertEqual((package["uncertainty"], package["parent_charges"], package["remaining_budget"]), (0.25, 1, 1))
        self.assertEqual([(row["candidate_id"], row["grid_kwh"], row["settlement"]["amount_minor"],
                           row["settlement"]["incremental_npv_minor"]) for row in package["runs"][1:]],
                         [("Aster", 7, 70, -1), ("Juniper", 5, 50, 0)])
        for name in ("decision.json", "decision.csv", "decision.md", "package.json", "evidence/study.json"):
            with self.subTest(name=name):
                for token in ("Aster", "Juniper", "incremental_npv_minor", "amount_minor", "0.25", "-1", "Withheld"):
                    self.assertIn(token.encode(), members[name])
                for hold in expected.holds:
                    self.assertIn(hold.code.encode(), members[name])
                    self.assertIn(hold.remedy.encode(), members[name])
                self.assertNotIn(b"selected_id", members[name])
        rows = list(csv.DictReader(StringIO(members["decision.csv"].decode(), newline="")))
        self.assertEqual([row["value"] for row in rows if row["field"] == "grid_kwh"], ["7.0", "7.0", "5.0"])
        self.assertEqual([row["value"] for row in rows if row["field"] == "incremental_npv_minor"], ["-1", "0"])
        self.assertEqual([row["value"] for row in rows if row["field"] == "amount_delta_minor"], ["20", "0"])
        self.assertEqual([row["value"] for row in rows if row["field"] == "incremental_npv_delta_minor"], ["-1", "0"])
        self.assertIn(b"| grid_kwh |", members["decision.md"])
        self.assertIn(b"objective: incremental_npv", members["decision.md"])

    def test_rounded_financial_disclosures_do_not_create_a_new_verdict_during_handover(self):
        cases = (({}, domain.Recommended), ({"uncertainty": 0.5}, domain.Tie),
                 ({"pending": True}, domain.NeedsVerification), ({"status": "indicative"}, domain.Withheld))
        for options, expected in cases:
            with self.subTest(options=options):
                artifact, assets = investment(**options)
                data = build_archive(artifact, assets=assets)
                self.assertEqual(verify_archive(data), artifact)
                members = unpack(data)
                decision = artifact.adjudication
                self.assertIsInstance(decision.outcome, expected)
                if expected is domain.Recommended:
                    self.assertEqual(decision.outcome.selected_id, "Juniper")
                    self.assertEqual(decision.outcome.margin, 0.5)
                else:
                    for member in members.values():
                        self.assertNotIn(b"selected_id", member)
                if expected is domain.Withheld:
                    self.assertEqual([item.amount_minor for item in decision.settlement], [70, 50])
                    self.assertTrue(all(item.incremental_npv_minor is None for item in decision.settlement))
                    self.assertIn(b"indicative", members["decision.md"])

    def test_commercial_reason_requires_an_exact_code_even_with_a_settlement(self):
        artifact, assets = investment(status="indicative")
        self.assertEqual(artifact.adjudication.outcome.required_evidence, ("commercial_terms",))
        forged = domain.Withheld(("commercial_terms: forged",))
        decision = replace(artifact.adjudication, outcome=forged)
        changed = build_archive(replace(artifact, adjudication=decision), assets=assets)
        with self.assertRaisesRegex(ValueError, "inconsistent withholding"):
            verify_archive(changed)

    def test_one_verified_candidate_requires_a_comparison_reference(self):
        example = decision_example(pending=True)
        policy = replace(example.plan.policy, allowed_candidates=("east",))
        plan = replace(example.plan, policy=policy, candidates=example.plan.candidates[:1])
        outcome = domain.Withheld(("comparison_reference_required: no verified margin",))
        withheld = replace(example, plan=plan, outcome=outcome)
        artifact, assets = seal(withheld)
        self.assertEqual(verify_archive(build_archive(artifact, assets=assets)), artifact)
        wrong = replace(withheld, outcome=domain.Withheld(("budget_exhausted",)))
        with self.assertRaisesRegex(ValueError, "inconsistent withholding"):
            verify_archive(build_archive(replace(artifact, adjudication=wrong), assets=assets))

    def test_archive_rejects_stripped_restrictions_wrong_disclosures_and_impossible_margins(self):
        artifact, assets = investment(restricted=True)
        members = unpack(build_archive(artifact, assets=assets))
        package = json.loads(members["package.json"])
        package["holds"]["holds"].pop()
        with self.assertRaisesRegex(ValueError, "projection mismatch"):
            verify_archive(reindexed(members | {"package.json": json.dumps(package).encode()}))
        forged = members["decision.csv"].replace(b"incremental_npv_minor,-1", b"incremental_npv_minor,11")
        with self.assertRaisesRegex(ValueError, "projection mismatch"):
            verify_archive(reindexed(members | {"decision.csv": forged}))
        artifact, assets = investment()
        decision = artifact.adjudication
        wrong = replace(decision, outcome=replace(decision.outcome, margin=20))
        data = build_archive(replace(artifact, adjudication=wrong), assets=assets)
        with self.assertRaisesRegex(ValueError, "inconsistent disclosed"):
            verify_archive(data)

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
        decision = decision_example(tied=True)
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
        artifact, assets = seal(replace(decision, outcome=replace(decision.outcome, holds=holds), holds=holds,
                                        permitted_uses=("compare", "recommend", "construct")))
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

    def test_unsafe_names_and_non_regular_entries(self):
        for name in ("../escape", "evidence/./item", "evidence//item", "/absolute", "C:/drive", "x:stream",
                     "evidence/a.", "evidence/a ", "evidence/nul.bin", "evidence/Lpt¹", "evidence/conout$",
                     "evidence/a\rb", "evidence/a\u202eb", "evidence/", "evidence/survey-Δ.txt/child"):
            with self.subTest(member=name), self.assertRaisesRegex(ValueError, "logical|unsafe|shadows"):
                verify_archive(append_member(self.stored, name))
        for mode in (0o120777 << 16, 0o040755 << 16, 0x400):
            link = ZipInfo("evidence/link")
            link.external_attr = mode
            with self.subTest(mode=mode), self.assertRaisesRegex(ValueError, "unsafe"):
                verify_archive(append_member(self.stored, link))

    def test_noncanonical_or_wrong_root_cannot_be_recovered(self):
        root = self.members["evidence/study.json"]
        for data in (self.members["decision.json"], b"not JSON", b"\xff", b"{}", b'{"type":null,' + root[1:],
                     root.replace(b'"schema_version":1', b'"schema_version":2', 1)):
            with self.assertRaises(ValueError):
                verify_archive(repack(self.members | {"evidence/study.json": data}))

    def test_checksum_bytes_and_zip_corruption(self):
        for data in (b"", bytearray(self.data), b"not a zip", self.data[:-1], b"prefix" + self.data,
                     self.data + b"extra", repack(self.members | {"SHA256SUMS": b""}, checksums=False),
                     self.stored.replace(REGISTER, b"!" * len(REGISTER), 1)):
            with self.assertRaises(ValueError):
                verify_archive(data)

    def test_receiver_rejects_inconsistent_zip_sizes_even_with_matching_hashes(self):
        data = self.stored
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
