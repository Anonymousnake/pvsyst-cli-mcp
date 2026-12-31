"""Receive synthetic handovers using only stdlib parsers and original engineering observations."""

import csv
from dataclasses import replace
from decimal import Decimal, ROUND_HALF_UP
from hashlib import sha256
from io import BytesIO, StringIO
import json
import re
import unittest
from zipfile import ZipFile

from pvsyst_auto import domain
from pvsyst_auto.decision.adjudicate import adjudicate
from pvsyst_auto.decision.settlement import TariffSchedule, settle_columnar_year1
from pvsyst_auto.delivery.archive import build_archive
from pvsyst_auto.delivery.integrity import verify_archive
from pvsyst_auto.native.outputs import emit_sfi


REGISTER = "evidence/design.csv"
TARIFF = "evidence/tariff.json"
REQUEST = "1" * 64
EMPTY = domain.HoldSet(())
DESIGN_CSV = (
    b"id,field,value,condition,scope,subject\n"
    b"site,site,Factory,declared,project,campus\n"
    b"quantity,total_quantity,8,declared,project,campus\n"
    b"module,equipment,Panel,declared,module,Panel\n"
    b"inverter,equipment,Unit,declared,inverter,Unit\n"
    b"ridge-map,geometry,Survey A,declared,plane,ridge\n"
    b"annex-map,geometry,Survey B,declared,plane,annex\n"
)


def digest(data):
    return sha256(data).hexdigest()


def design_ledger(data):
    source = domain.Source("design", "C", digest(data), "2" * 64)
    facts = []
    for line, row in enumerate(csv.DictReader(StringIO(data.decode())), 2):
        key, field, value = row["id"], row["field"], row["value"]
        normalized = int(value) if field == "total_quantity" else value
        facts.append(domain.CandidateFact(key, f"line:{line}", "design", "C", field, value, normalized,
                                          domain.FIELD_SPECS[field].unit, field, row["condition"],
                                          row["subject"], row["scope"]))
    return domain.EvidenceLedger((source,), tuple(facts), "design", "campus",
                                 tuple(fact.fact_id for fact in facts), EMPTY)


def compile_design(ledger, name, dependencies, output):
    plane = domain.Plane(name, 12, 0, 8, name + "-map")
    string = domain.StringAssignment("string", name, "Panel", 8, "unit", 1)
    topology = domain.Topology("common", (string,))
    spec = domain.ProjectSpec(
        ledger, "ci_roof", domain.PhysicalIntent("Factory", "site", output.source_sha256, 8, "quantity", True),
        (plane,), (domain.Equipment("module", "Panel", digest(b"PAN"), "module"),
                   domain.Equipment("inverter", "Unit", digest(b"OND"), "inverter")),
        domain.ProposedWiring(topology), None, EMPTY,
    )
    finding = domain.Finding("pass", name, (name + "-map",), "fits | clearance & access")
    model = domain.ModelPlan(spec, (domain.Inverter("unit", "Unit", 1),), (domain.Loss("soiling", 0.02),),
                             output.required_variables, (finding,), EMPTY)
    return domain.NativeExecutionPlan(model, dependencies, digest(name.encode()), domain.Runtime("3" * 64, 1), output)


def simulated_run(candidate, grid, fault):
    execution = candidate.plan
    model = execution.model
    unit = "km/h" if fault == "wind_unit" else "m/s"
    measured = 4 if fault == "stale_grid" and candidate.candidate_id == "ridge" else grid
    data = f"date;E_Grid;WindVel\n;kWh;{unit}\n1970-01-01T00:00:00;{measured};2.5\n".encode()
    if fault == "missing_wind":
        data = data.replace(b";WindVel", b";Other")
    if fault == "quoted_channels":
        data = data.replace(b"E_Grid;WindVel", b'"E_Grid";"WindVel"')
    plane = "ridge" if fault == "stale_plane" else candidate.candidate_id
    snapshot = f"string,plane,module,count,inverter,mppt\nstring,{plane},Panel,8,unit,1\n".encode()
    saved = domain.SavedModel(model.spec.wiring.topology, model.inverters, model.losses, model.model_id, digest(snapshot))
    series = domain.IntervalSeries("E_Grid", "kWh", (0,), (grid,)), domain.IntervalSeries("WindVel", "m/s", (0,), (2.5,))
    readback = domain.IntervalReadback(execution.output.source_sha256, ("viE_Grid", "viWindVel"),
                                       "gregorian", series, ())
    evidence = {"dependencies": domain.canonical_bytes(execution.dependencies), "intervals": data, "saved_model": snapshot}
    checks = tuple(domain.VerificationFinding(check, digest(content), "verified") for check, content in evidence.items())
    attempt = domain.Attempt("launch-" + candidate.candidate_id, "success", "6" * 64)
    receipt = domain.NativeReceipt(execution, REQUEST, REQUEST, (attempt,), digest(data), saved, readback,
                                   checks, model.holds)
    return domain.ReceiptBinding(candidate.candidate_id, receipt), {"results.csv": data, "saved.csv": snapshot}


def corrupt_decision(decision, fault):
    if fault == "wrong_winner":
        return replace(decision, outcome=replace(decision.outcome, selected_id="annex"))
    if fault == "wrong_margin":
        return replace(decision, outcome=replace(decision.outcome, margin=decision.outcome.margin + 1))
    if fault == "wrong_total":
        first, second = decision.settlement
        return replace(decision, settlement=(replace(first, amount_minor=first.amount_minor + 1), second))
    if fault == "wrong_tie":
        return replace(decision, outcome=domain.Tie(("ridge", "annex"), 0))
    return decision


def produce(*, pending=False, uncertainty=0, fault=None):
    schedule = TariffSchedule("USD", 0, 0.20, 0.125, export_limit_kw=9)
    assets = {REGISTER: DESIGN_CSV, TARIFF: domain.canonical_bytes(schedule)}
    if fault == "stale_tariff":
        assets[TARIFF] = domain.canonical_bytes(replace(schedule, export_rate=0.25))
    ledger = design_ledger(assets[REGISTER])
    output = domain.OutputContract(digest(b"MET"), ("E_Grid", "WindVel"), "gregorian", 0, 3600, 1, True)
    native = {role: role.encode() for role in ("PRJ", "variant", "PAN", "OND", "SIT", "MET", "scene")}
    native["SFI"] = emit_sfi(output)
    if fault == "wind_selection":
        native["SFI"] = native["SFI"].replace(b"viWindVel,", b"")
    if fault == "duplicate_selection":
        native["SFI"] = native["SFI"].replace(b"viWindVel,", b"viWindVel,\r  VarIdentWr=viE_Grid,")
    dependencies = tuple(domain.Dependency(role, role, digest(data), True) for role, data in native.items())
    policy = domain.ConstraintPolicy(ledger, ("ridge", "annex"), EMPTY, objective="year1_revenue",
                                     required_evidence=("native_readback", "settlement"))
    candidates = tuple(domain.CandidatePlan(name, compile_design(ledger, name, dependencies, output))
                       for name in policy.candidate_ids)
    plan = domain.StudyPlan(REQUEST, policy, candidates)
    bindings = []
    for candidate, grid in zip(candidates, (10, 7), strict=True):
        if pending and candidate.candidate_id == "annex":
            continue
        binding, observed = simulated_run(candidate, grid, fault)
        prefix = f"runs/{binding.receipt.run_id}/native/"
        assets.update({prefix + name: content for name, content in (native | observed).items()})
        bindings.append(binding)
    prices = tuple(settle_columnar_year1(item.receipt, schedule=schedule, load=None) for item in bindings)
    decision = adjudicate(plan, tuple(bindings), settlement=prices, uncertainty=uncertainty)
    decision = corrupt_decision(decision, fault)
    request = domain.SealedRequest(REQUEST, ledger.evidence_id, schedule.terms_sha256(None), None)
    roles = {REGISTER: "evidence", TARIFF: "settlement"}
    inventory = tuple(domain.Asset(name, digest(content), roles.get(name, "native")) for name, content in assets.items())
    artifact = domain.StudyArtifact(request, plan.plan_sha256, decision, inventory)
    return build_archive(artifact, assets=assets)


def unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise AssertionError(f"duplicate field: {key}")
        result[key] = value
    return result


def reject_nonfinite(token):
    raise AssertionError(f"non-finite JSON number: {token}")


def parse_json(data):
    return json.loads(data, object_pairs_hook=unique_pairs, parse_constant=reject_nonfinite)


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")).encode()


def identity(namespace, *values):
    return digest(json_bytes(["pvsyst_auto", namespace, values]))


def members(data):
    with ZipFile(BytesIO(data)) as archive:
        return unique_pairs((entry.filename, archive.read(entry)) for entry in archive.infolist())


def model_id(model):
    spec = model["spec"]
    intent = spec["intent"]
    geometry = [(plane["plane_id"], plane["tilt_deg"], plane["azimuth_deg"], plane["module_capacity"])
                for plane in spec["planes"]]
    components = [(item["kind"], item["model"], item["sha256"]) for item in spec["equipment"]]
    physical = (("geometry", (spec["family"], geometry)), ("equipment", (components, model["inverters"])),
                ("capacity", intent["module_count"]), ("export_limit", intent["export_limit_kw"]),
                ("weather", (intent["weather_sha256"], intent["mapped_wind"])),
                ("wiring", spec["wiring"]["topology"]), ("losses", model["losses"]))
    return identity("physical-model", model["schema_version"], model["solver_version"], intent["site"], physical)


def run_id(receipt):
    compiled = receipt["execution"]
    execution = identity("native-execution", model_id(compiled["model"]), compiled["dependencies"],
                         compiled["materialization_sha256"], compiled["runtime"], compiled["output"],
                         compiled["compiler_version"])
    return identity("native-run", receipt["schema_version"], execution, receipt["original_request_sha256"],
                    receipt["effective_request_sha256"], receipt["attempts"], receipt["result_sha256"],
                    receipt["saved_model"], receipt["readback"], receipt["findings"])


class IndependentReceiverTests(unittest.TestCase):
    def check_inventory(self, files, sealed):
        manifest = parse_json(files["manifest.json"])
        actual = {name: digest(data) for name, data in files.items() if name != "manifest.json"}
        self.assertEqual(manifest, dict(schema_version=2, files=actual))
        roots = {"study.json", "report.md", "summary.csv", "monthly.csv", "assumptions.json", "manifest.json"}
        roles = {REGISTER: "evidence", TARIFF: "settlement"}
        paths = {name: name for name in roles}
        for number, binding in enumerate(sealed["adjudication"]["receipts"], 1):
            roots.add(f"runs/{number:02d}/receipt.json")
            identifier = run_id(binding["receipt"])
            for name in ("SFI", "PRJ", "variant", "PAN", "OND", "SIT", "MET", "scene", "results.csv", "saved.csv"):
                key = f"runs/{identifier}/native/{name}"
                roles[key] = "native"
                paths[key] = f"runs/{number:02d}/native/{name}"
        self.assertEqual(set(files), roots | set(paths.values()))
        assets = unique_pairs((asset["name"], asset) for asset in sealed["assets"])
        self.assertEqual(assets.keys(), roles.keys())
        for key, role in roles.items():
            self.assertEqual((assets[key]["role"], assets[key]["sha256"]), (role, actual[paths[key]]))

    def check_register(self, files, plan):
        ledger = plan["policy"]["ledger"]
        self.assertEqual(ledger["sources"][0]["sha256"], digest(files[REGISTER]))
        self.assertEqual(ledger["sources"][0]["revision"], "C")
        raw = list(csv.DictReader(StringIO(files[REGISTER].decode())))
        facts = unique_pairs((item["fact_id"], item) for item in ledger["facts"])
        self.assertCountEqual(ledger["resolved_ids"], [row["id"] for row in raw])
        for line, row in enumerate(raw, 2):
            fact = facts[row["id"]]
            self.assertEqual((fact["field"], fact["raw"], fact["condition"], fact["scope"], fact["applicability"]),
                             (row["field"], row["value"], row["condition"], row["scope"], row["subject"]))
            self.assertEqual((fact["source_id"], fact["revision"], fact["locator"]), ("design", "C", f"line:{line}"))

    def check_saved_evidence(self, files, prefix, receipt):
        snapshot = files[prefix + "saved.csv"]
        row, = csv.DictReader(StringIO(snapshot.decode()))
        observed = dict(type="StringAssignment", string_id=row["string"], plane_id=row["plane"],
                        module_model=row["module"], module_count=int(row["count"]),
                        inverter_id=row["inverter"], mppt=int(row["mppt"]))
        saved = receipt["saved_model"]
        self.assertEqual(saved["topology"]["strings"], [observed], "saved circuit evidence")
        self.assertEqual(saved["saved_sha256"], digest(snapshot), "saved model digest")
        bindings = {"dependencies": json_bytes(receipt["execution"]["dependencies"]),
                    "intervals": files[prefix + "results.csv"], "saved_model": snapshot}
        self.assertCountEqual(receipt["findings"], [dict(type="VerificationFinding", check=check,
                              evidence_sha256=digest(content), status="verified") for check, content in bindings.items()])

    def check_native(self, files, receipt, identifier):
        prefix = f"runs/{identifier}/native/"
        compiled = receipt["execution"]
        output = compiled["output"]
        self.assertIs(output["mapped_wind"], True)
        self.assertIs(compiled["model"]["spec"]["intent"]["mapped_wind"], True)
        self.assertEqual(output["required_variables"], ["E_Grid", "WindVel"])
        self.assertEqual(output["source_sha256"], digest(files[prefix + "MET"]))
        variables = re.findall(r"(?m)^\s*VarIdentWr=([^\r\n]+)", files[prefix + "SFI"].decode().replace("\r", "\n"))
        self.assertEqual(len(variables), 1, "SFI selection")
        selected = variables[0].rstrip(",").split(",")
        self.assertEqual(selected, ["viE_Grid", "viWindVel"], "SFI selection")
        result = files[prefix + "results.csv"]
        header, units, samples = csv.reader(StringIO(result.decode()), delimiter=";", strict=True)
        self.assertEqual(header, ["date", "E_Grid", "WindVel"], "required channels")
        self.assertEqual(units, ["", "kWh", "m/s"], "native units")
        self.assertEqual(samples[0], "1970-01-01T00:00:00")
        self.assertEqual([output[key] for key in ("start_utc", "interval_count", "cadence_seconds")], [0, 1, 3600])
        readback = receipt["readback"]
        self.assertEqual(readback["sfi_variables"], selected, "readback selection")
        self.assertEqual(readback["source_sha256"], output["source_sha256"])
        self.assertEqual(readback["series"], [
            dict(type="IntervalSeries", variable=name, unit=unit, timestamps_utc=[0], samples=[float(sample)])
            for name, unit, sample in zip(header[1:], units[1:], samples[1:], strict=True)
        ], "observed intervals")
        self.assertEqual(receipt["result_sha256"], digest(result))
        self.check_saved_evidence(files, prefix, receipt)
        for dependency in compiled["dependencies"]:
            self.assertEqual(digest(files[prefix + dependency["name"]]), dependency["sha256"])
        return Decimal(samples[1])

    def receive(self, data):
        files = members(data)
        sealed = parse_json(files["study.json"])
        self.check_inventory(files, sealed)
        decision = sealed["adjudication"]
        plan = decision["plan"]
        self.assertEqual(sealed["plan_sha256"], identity("study-plan", plan))
        self.check_register(files, plan)
        self.assertEqual(sealed["request"]["physical_request_sha256"], plan["physical_request_sha256"])
        self.assertEqual(plan["policy"]["objective"], "year1_revenue")
        tariff = parse_json(files[TARIFF])
        terms = identity("year-one-tariff", tariff, None)
        self.assertEqual(sealed["request"]["tariff_sha256"], terms, "tariff digest")
        candidates = unique_pairs((item["candidate_id"], item["plan"]) for item in plan["candidates"])
        self.assertEqual(list(candidates), ["ridge", "annex"])
        rows = list(csv.DictReader(StringIO(files["summary.csv"].decode()), strict=True))
        self.assertEqual([row["candidate_id"] for row in rows], list(candidates))
        prices = {}
        self.assertEqual(len(decision["receipts"]), len(decision["settlement"]))
        for number, (binding, price) in enumerate(zip(decision["receipts"], decision["settlement"], strict=True), 1):
            name, receipt = binding["candidate_id"], binding["receipt"]
            self.assertNotIn(name, prices)
            self.assertEqual(parse_json(files[f"runs/{number:02d}/receipt.json"]), receipt, "candidate receipt")
            self.assertEqual(receipt["execution"], candidates[name], "candidate execution")
            self.assertEqual(receipt["original_request_sha256"], plan["physical_request_sha256"])
            model = candidates[name]["model"]
            saved = receipt["saved_model"]
            self.assertEqual(saved["topology"], model["spec"]["wiring"]["topology"])
            self.assertEqual(saved["model_id"], model_id(model), "stale physical result")
            self.assertEqual(saved["losses"], model["losses"])
            self.assertEqual(saved["inverters"], model["inverters"])
            grid = self.check_native(files, receipt, f"{number:02d}")
            exported = min(grid, Decimal(str(tariff["export_limit_kw"])))
            value = exported * Decimal(str(tariff["export_rate"])) * 10 ** tariff["minor_digits"]
            prices[name] = int(value.quantize(Decimal(1), rounding=ROUND_HALF_UP))
            self.assertEqual((price["run_id"], price["tariff_sha256"]), (run_id(receipt), terms))
            self.assertEqual((price["currency"], price["amount_minor"]), (tariff["currency"], prices[name]),
                             "verified prices")
            row = next(row for row in rows if row["candidate_id"] == name)
            self.assertEqual((Decimal(row["grid_kwh"]), row["currency"], int(row["amount_minor"])),
                             (grid, tariff["currency"], prices[name]))
        return self.check_outcome(decision, prices, files["report.md"].decode())

    def check_outcome(self, decision, prices, report):
        uncertainty = decision["uncertainty"]
        missing = [name for name in decision["plan"]["policy"]["candidate_ids"] if name not in prices]
        if missing:
            expected = dict(type="NeedsVerification", missing=missing)
            line = "待验证方案　" + "、".join(missing)
        else:
            best, other = sorted(prices, key=prices.get, reverse=True)
            gap = prices[best] - prices[other]
            if gap <= uncertainty:
                expected = dict(type="Tie", candidate_ids=[best, other], uncertainty=uncertainty)
                line = f"容差内并列　{best}、{other}"
            else:
                expected = dict(type="Recommended", selected_id=best, scope="campus", margin=gap,
                                holds=dict(type="HoldSet", holds=[]))
                line = f"推荐方案　{best}"
        self.assertEqual(decision["outcome"], expected, "unexpected verdict")
        self.assertIn(line, report)
        return expected["type"]

    def test_received_outcomes_match_across_all_projections(self):
        for settings, expected in (({"pending": True}, "NeedsVerification"), ({"uncertainty": 25}, "Tie"),
                                   ({"uncertainty": 24, "fault": "quoted_channels"}, "Recommended")):
            with self.subTest(settings=settings):
                data = produce(**settings)
                self.assertEqual(self.receive(data), expected)
                sealed = parse_json(members(data)["study.json"])
                self.assertEqual(verify_archive(data).study_id, identity("sealed-study", sealed))

    def assert_resealed_rejected(self, fault, reason, integrity_reason):
        data = produce(fault=fault)
        with self.assertRaisesRegex(AssertionError, reason):
            self.receive(data)
        with self.assertRaisesRegex(ValueError, integrity_reason):
            verify_archive(data)

    def test_fully_resealed_wrong_winner_stale_native_evidence_and_stale_pricing(self):
        for fault, reason, integrity_reason in (
            ("stale_plane", "saved circuit evidence", "saved circuit evidence mismatch"),
            ("stale_grid", "observed intervals", "inconsistent interval sample"),
            ("stale_tariff", "tariff digest", "stale packaged tariff"),
        ):
            with self.subTest(fault=fault):
                self.assert_resealed_rejected(fault, reason, integrity_reason)
        # A self-consistent ZIP can carry an incorrect decision. Recompute it from the original observations.
        for fault in ("wrong_winner", "wrong_margin", "wrong_tie", "wrong_total"):
            with self.subTest(fault=fault):
                data = produce(fault=fault)
                reason = "verified prices" if fault == "wrong_total" else "unexpected verdict"
                with self.assertRaisesRegex(AssertionError, reason):
                    self.receive(data)
                files = members(data)
                recorded = domain.decode_record(files["study.json"]).adjudication
                schedule = domain.decode_value(TariffSchedule, parse_json(files[TARIFF]))
                prices = tuple(settle_columnar_year1(item.receipt, schedule=schedule, load=None)
                               for item in recorded.receipts)
                self.assertNotEqual(adjudicate(recorded.plan, recorded.receipts, settlement=prices), recorded)

    def test_mapped_wind_must_be_selected_once_and_observed_in_metres_per_second(self):
        self.assert_resealed_rejected("missing_wind", "required channels", "required_channel_missing")
        for fault, reason in (("wind_selection", "SFI selection"), ("duplicate_selection", "SFI selection"),
                              ("wind_unit", "native units")):
            with self.subTest(fault=fault):
                self.assert_resealed_rejected(fault, reason, "inconsistent " + reason)
