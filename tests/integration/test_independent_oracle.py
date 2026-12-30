"""Receive synthetic handovers using only stdlib parsers and original engineering observations."""

import csv
from dataclasses import replace
from decimal import Decimal, ROUND_HALF_UP
from hashlib import sha256
from html import unescape
from io import BytesIO, StringIO
import json
import re
import unittest
from zipfile import ZIP_DEFLATED, ZipFile

from pvsyst_auto import domain
from pvsyst_auto.decision.adjudicate import adjudicate
from pvsyst_auto.decision.settlement import TariffSchedule, settle_columnar_year1
from pvsyst_auto.delivery.archive import build_archive
from pvsyst_auto.delivery.integrity import verify_archive
from pvsyst_auto.modeling.roof import roof_holds
from pvsyst_auto.native.outputs import emit_sfi


REGISTER = "evidence/design.csv"
TARIFF = "evidence/tariff.json"
STUDY = "evidence/study.json"
REQUEST = "1" * 64
EMPTY = domain.HoldSet(())
CODES = ("construction_restricted", "quotation_restricted", "recommendation_restricted", "sensitivity_only")


def digest(data):
    return sha256(data).hexdigest()


def design_register(trial):
    authority = ("study_only_authority,Study consent,study_only" if trial else "roof_section,Section B,installed")
    return (
        "id,field,value,condition,scope,subject\n"
        "site,site,Factory,declared,project,campus\n"
        "quantity,total_quantity,8,declared,project,campus\n"
        "module,equipment,Panel,declared,module,Panel\n"
        "inverter,equipment,Unit,declared,inverter,Unit\n"
        "approval,authorization,Design order,approved,project,campus\n"
        "ridge-map,geometry,Survey A,declared,plane,ridge\n"
        "ridge-permit,roof_section,Section A,installed,plane,ridge\n"
        "annex-map,geometry,Survey B,declared,plane,annex\n"
        f"annex-permit,{authority},plane,annex\n"
    ).encode()


def design_ledger(data):
    source = domain.Source("design", "C", digest(data), "2" * 64)
    facts = []
    authorities = []
    for line, row in enumerate(csv.DictReader(StringIO(data.decode())), 2):
        key, field, value = row["id"], row["field"], row["value"]
        if field in ("authorization", "study_only_authority"):
            authorities.append(key)
        normalized = int(value) if field == "total_quantity" else value
        facts.append(domain.CandidateFact(key, f"line:{line}", "design", "C", field, value, normalized,
                                          domain.FIELD_SPECS[field].unit, field, row["condition"],
                                          row["subject"], row["scope"]))
    return domain.EvidenceLedger((source,), tuple(facts), "design", "campus", tuple(authorities),
                                 tuple(fact.fact_id for fact in facts), (), (), (), (), (), EMPTY)


def compile_design(ledger, name, dependencies, output, omit):
    plane = domain.Plane(name, 12, 0, 8, name + "-map", name + "-permit")
    observed = roof_holds(ledger, (plane,))
    holds = domain.HoldSet(tuple(hold for hold in observed.holds if hold.code != omit))
    string = domain.StringAssignment("string", name, "Panel", 8, "unit", 1)
    topology = domain.Topology("common", (string,))
    spec = domain.ProjectSpec(
        ledger, "ci_roof", domain.PhysicalIntent("Factory", "site", output.source_sha256, 8, "quantity", True),
        (plane,), (domain.Equipment("module", "Panel", digest(b"PAN"), "module"),
                   domain.Equipment("inverter", "Unit", digest(b"OND"), "inverter")),
        domain.ProposedWiring(topology, ("approval",), None), None, holds,
    )
    finding = domain.Finding("pass", name, (name + "-map",), "fits | clearance & access")
    model = domain.ModelPlan(spec, (domain.Inverter("unit", "Unit", 1),), (domain.Loss("soiling", 0.02),),
                             output.required_variables, (finding,), holds)
    return domain.NativeExecutionPlan(model, dependencies, digest(name.encode()), domain.Runtime("3" * 64, 1), output)


def simulated_run(candidate, grid, fault):
    execution = candidate.plan
    model = execution.model
    unit = "km/h" if fault == "wind_unit" else "m/s"
    measured = 4 if fault == "stale_grid" and candidate.candidate_id == "ridge" else grid
    data = f"date;E_Grid;WindVel\n;kWh;{unit}\n1970-01-01T00:00:00;{measured};2.5\n".encode()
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
    if fault == "unknown_reason":
        return replace(decision, outcome=domain.Withheld(("uncatalogued_reason: investigate",)))
    if fault == "reordered_reasons":
        return replace(decision, outcome=domain.Withheld(decision.outcome.required_evidence[::-1]))
    if fault == "wrong_winner":
        return replace(decision, outcome=replace(decision.outcome, selected_id="annex"))
    if fault == "wrong_margin":
        return replace(decision, outcome=replace(decision.outcome, margin=decision.outcome.margin + 1))
    if fault == "wrong_total":
        first, second = decision.settlement
        return replace(decision, settlement=(replace(first, amount_minor=first.amount_minor + 1), second))
    if fault == "rounded_margin":
        first, second = decision.settlement
        gap = 2 ** 53 + 1
        settlement = replace(first, amount_minor=second.amount_minor + gap), second
        return replace(decision, settlement=settlement, outcome=replace(decision.outcome, margin=float(gap)))
    if fault == "wrong_tie":
        return replace(decision, outcome=domain.Tie(("ridge", "annex"), 0), permitted_uses=("compare",))
    if fault == "unbound_hold":
        hold = domain.Hold("quotation_restricted", "annex", "plane", ("quote",), ("annex-map",), "Obtain clearance")
        holds = domain.HoldSet((hold,))
        return replace(decision, holds=holds, outcome=replace(decision.outcome, holds=holds),
                       permitted_uses=("compare", "recommend", "construct"))
    return decision


def produce(*, trial=True, pending=False, budget=2, uncertainty=0, omit=None, fault=None):
    schedule = TariffSchedule("USD", 0, 0.20, 0.125, export_limit_kw=9)
    assets = {REGISTER: design_register(trial), TARIFF: domain.canonical_bytes(schedule)}
    if fault == "stale_tariff":
        assets[TARIFF] = domain.canonical_bytes(replace(schedule, export_rate=0.25))
    ledger = design_ledger(assets[REGISTER])
    if fault == "lost_consent":
        ledger = replace(design_ledger(design_register(False)), sources=ledger.sources)
    output = domain.OutputContract(digest(b"MET"), ("E_Grid", "WindVel"), "gregorian", 0, 3600, 1, True)
    native = {role: role.encode() for role in ("PRJ", "variant", "PAN", "OND", "SIT", "MET", "scene")}
    native["SFI"] = emit_sfi(output)
    if fault == "wind_selection":
        native["SFI"] = native["SFI"].replace(b"viWindVel,", b"")
    if fault == "duplicate_selection":
        native["SFI"] = native["SFI"].replace(b"viWindVel,", b"viWindVel,\r  VarIdentWr=viE_Grid,")
    dependencies = tuple(domain.Dependency(role, role, digest(data), True) for role, data in native.items())
    policy = domain.ConstraintPolicy(ledger, (), (), ("native_readback", "settlement"), budget,
                                     ("ridge", "annex"), None, EMPTY,
                                     granted_uses=("launch", "compare", "recommend", "construct", "quote"),
                                     reviewed_uses=(), accountable_uses=("construct", "quote"))
    candidates = tuple(domain.CandidatePlan(name, compile_design(ledger, name, dependencies, output, omit))
                       for name in policy.allowed_candidates)
    change = domain.AuthorizedChange("wiring", "approval", candidates[1].model.spec.wiring.topology.topology_id)
    plan = domain.StudyPlan(REQUEST, replace(policy, changes=(change,)), candidates, "approval", None)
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
    archive = build_archive(artifact, assets=assets)
    return forge_permissions(archive) if fault == "wrong_uses" else archive


def forge_permissions(archive):
    """Change every projection after encoding so domain construction cannot preempt the receiver test."""
    files = members(archive)
    study = parse_json(files[STUDY])
    uses = ["compare", "recommend"]
    study["adjudication"]["permitted_uses"] = uses
    files[STUDY] = json_bytes(study)
    study_id = identity("sealed-study", study)
    for name in ("package.json", "decision.json"):
        projection = parse_json(files[name])
        original = projection["study_id"]
        projection.update(permitted_uses=uses, study_id=study_id)
        if name == "decision.json":
            projection["adjudication"] = study["adjudication"]
        files[name] = json_bytes(projection)
    for name in ("decision.md", "decision.csv"):
        report = files[name].replace(original.encode(), study_id.encode())
        files[name] = report.replace(b"compare, recommend, construct, quote", b"compare, recommend", 1)
    return rehash(files)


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


def rehash(files):
    payload = {name: content for name, content in files.items() if name not in ("package.json", "SHA256SUMS")}
    package = parse_json(files["package.json"])
    package["files"] = {name: digest(content) for name, content in payload.items()}
    payload["package.json"] = json_bytes(package)
    payload["SHA256SUMS"] = "".join(f"{digest(payload[name])}  {name}\n" for name in sorted(payload)).encode()
    stream = BytesIO()
    with ZipFile(stream, "w", compression=ZIP_DEFLATED) as archive:
        for name, data in sorted(payload.items()):
            archive.writestr(name, data)
    return stream.getvalue()


def csv_sections(data):
    rows = csv.reader(StringIO(data.decode(), newline=""), strict=True)
    if next(rows) != ["section", "record", "field", "value"]:
        raise AssertionError("decision.csv header")
    sections = {}
    for title, record, field, value in rows:
        records = sections.setdefault(title, {})
        if record not in records and record != str(len(records) + 1):
            raise AssertionError("CSV projection: invalid record number")
        fields = records.setdefault(record, [])
        fields.append((field, value))
    return {title: [unique_pairs(pairs) for pairs in records.values()] for title, records in sections.items()}


def markdown_text(value):
    return "" if value == "—" else unescape(re.sub(r"\\([\\|`*\[\]~])", r"\1", value))


def markdown_sections(data):
    summary, *tables = data.decode().strip().split("\n## ")
    heading, *bullets = summary.strip().splitlines()
    if heading != "# Study decision":
        raise AssertionError("decision.md heading")
    fields = []
    for line in bullets:
        if line:
            key, value = line.removeprefix("- ").split(": ", 1)
            fields.append((key, markdown_text(value)))
    sections = [("Decision", [unique_pairs(fields)])]
    for table in tables:
        title, blank, header, separator, *rows = table.strip().splitlines()
        names = header.strip("| ").split(" | ")
        if blank or separator != "|---" * len(names) + "|":
            raise AssertionError("decision.md table")
        records = []
        for row in rows:
            values = map(markdown_text, re.split(r"(?<!\\) \| ", row[2:-2]))
            records.append(unique_pairs(zip(names, values, strict=True)))
        sections.append((title, records))
    return unique_pairs(sections)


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


def restrictions_from_register(data):
    rows = list(csv.DictReader(StringIO(data.decode())))
    proofs = {}
    for plane in ("ridge", "annex"):
        scoped = unique_pairs((row["field"], row) for row in rows if row["subject"] == plane and row["scope"] == "plane")
        if "roof_section" in scoped and scoped["roof_section"]["condition"] == "installed":
            proofs[plane] = []
            continue
        consent = scoped.get("study_only_authority")
        if not consent or consent["condition"] != "study_only" or not consent["value"]:
            raise AssertionError("missing roof authority")
        evidence = sorted([scoped["geometry"]["id"], consent["id"]])
        uses = (["construct"], ["quote"], ["recommend"], ["construct", "quote", "recommend"])
        proofs[plane] = [dict(type="Hold", code=code, subject=plane, scope="plane", prohibited_uses=blocked,
                              evidence_ids=evidence, remedy=f"Document roof section {plane} at geometry revision C")
                         for code, blocked in zip(CODES, uses, strict=True)]
    return proofs


def hold_set(holds):
    return {"type": "HoldSet", "holds": holds}


def expected_outcome(holds, prices, remaining, uncertainty):
    reasons = [item["code"] + ": " + item["remedy"] for item in holds if "recommend" in item["prohibited_uses"]]
    pending = [name for name in ("ridge", "annex") if name not in prices]
    if pending and not remaining:
        reasons.append("budget_exhausted")
    if reasons:
        return {"type": "Withheld", "required_evidence": reasons}, {"withheld_for": reasons}
    if pending:
        fields = {"missing": pending, "remaining_budget": remaining}
        return dict(type="NeedsVerification", **fields), fields
    first, second = sorted(prices, key=prices.get, reverse=True)
    margin = prices[first] - prices[second]
    if margin <= uncertainty:
        return dict(type="Tie", candidate_ids=[first, second], uncertainty=uncertainty), {"tied_candidates": [first, second]}
    fields = {"selected_id": first, "margin": float(margin)}
    return dict(type="Recommended", scope="campus", holds=hold_set(holds), **fields), fields


def cell(value):
    if isinstance(value, list):
        return ", ".join(value)
    return "" if value is None else str(value)


def hold_rows(origin, identifier, holds):
    return [dict(origin=origin, identifier=identifier, **{key: value for key, value in hold.items() if key != "type"})
            for hold in holds]


def strip_csv_holds(data, removed):
    rows = list(csv.reader(StringIO(data.decode(), newline="")))
    targets = {record for section, record, field, value in rows
               if section == "Holds" and field == "origin" and value == "decision"}
    records = {record for section, record, field, value in rows
               if section == "Holds" and field == "code" and value in removed and record in targets}
    result = StringIO(newline="")
    csv.writer(result).writerows(row for row in rows if not (row[0] == "Holds" and row[1] in records))
    return result.getvalue().encode()


def strip_holds(files, name, removed):
    if name == "decision.json":
        decision = parse_json(files[name])
        holds = decision["holds"]["holds"]
        decision["holds"]["holds"] = [hold for hold in holds if hold["code"] not in removed]
        return json_bytes(decision)
    if name == "decision.md":
        lines = files[name].decode().splitlines(keepends=True)
        return "".join(line for line in lines if not (line.startswith("| decision |")
                       and line.split(" | ")[2] in removed)).encode()
    return strip_csv_holds(files[name], removed)


class IndependentReceiverTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.original = produce()

    def check_checksums(self, files):
        package = parse_json(files["package.json"])
        lines = files["SHA256SUMS"].decode().splitlines()
        checksums = unique_pairs((name, checksum) for checksum, name in (line.split("  ", 1) for line in lines))
        actual = {name: digest(data) for name, data in files.items() if name != "SHA256SUMS"}
        self.assertEqual(checksums, actual, "SHA256SUMS")
        del actual["package.json"]
        self.assertEqual(package["files"], actual, "package files")
        self.assertEqual(package["study"], STUDY)
        return package

    def check_seal(self, files, package, sealed, decision):
        plan = decision["plan"]
        ledger = plan["policy"]["ledger"]
        self.assertEqual(sealed["adjudication"], decision, "sealed adjudication")
        self.assertEqual(package["study_id"], identity("sealed-study", sealed), "study digest")
        self.assertEqual(sealed["plan_sha256"], identity("approved-plan", plan), "plan digest")
        self.assertEqual(package["plan_sha256"], sealed["plan_sha256"])
        evidence = identity("evidence", ledger["schema_version"], ledger["sources"], ledger["facts"],
                            ledger["derivations"], ledger["diagnostics"])
        self.assertEqual([package["evidence_id"], sealed["request"]["evidence_id"]], [evidence, evidence])
        self.assertEqual(ledger["sources"][0]["sha256"], digest(files[REGISTER]))
        self.assertEqual(ledger["sources"][0]["revision"], "C")
        raw = list(csv.DictReader(StringIO(files[REGISTER].decode())))
        facts = unique_pairs((item["fact_id"], item) for item in ledger["facts"])
        self.assertCountEqual(ledger["resolved_ids"], [row["id"] for row in raw])
        self.assertCountEqual(ledger["authority_ids"], [row["id"] for row in raw if row["condition"] in ("approved", "study_only")])
        for line, row in enumerate(raw, 2):
            fact = facts[row["id"]]
            self.assertEqual((fact["field"], fact["raw"], fact["condition"], fact["scope"], fact["applicability"]),
                             (row["field"], row["value"], row["condition"], row["scope"], row["subject"]))
            self.assertEqual((fact["source_id"], fact["revision"], fact["locator"]), ("design", "C", f"line:{line}"))
        self.assertEqual(sealed["request"]["physical_request_sha256"], plan["physical_request_sha256"])
        self.check_inventory(files, package, sealed)
        return dict(plan_sha256=sealed["plan_sha256"], evidence_id=evidence, ledger_id=identity("ledger", ledger), gaps=[])

    def check_inventory(self, files, package, sealed):
        roots = {STUDY, "package.json", "SHA256SUMS", "decision.json", "decision.csv", "decision.md"}
        roles = {REGISTER: "evidence", TARIFF: "settlement"}
        for link in package["runs"]:
            roots.add(link["receipt"])
            prefix = f"runs/{link['run_id']}/native/"
            for name in ("SFI", "PRJ", "variant", "PAN", "OND", "SIT", "MET", "scene", "results.csv", "saved.csv"):
                roles[prefix + name] = "native"
        self.assertEqual(set(files), roots | roles.keys(), "unbound archive member")
        assets = unique_pairs((asset["name"], asset) for asset in sealed["assets"])
        self.assertEqual(assets.keys(), roles.keys(), "sealed asset coverage")
        for name, role in roles.items():
            self.assertEqual(assets[name]["role"], role, name)
            self.assertEqual(assets[name]["sha256"], digest(files[name]), name)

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

    def check_bindings(self, files, package, decision, proofs, tariff):
        approved = unique_pairs((item["candidate_id"], item["plan"]) for item in decision["plan"]["candidates"])
        self.assertEqual(list(approved), ["ridge", "annex"])
        run_links = []
        prices = {}
        sections = {"Runs": [], "Settlement": [], "Attempts": []}
        for binding in decision["receipts"]:
            name, receipt = binding["candidate_id"], binding["receipt"]
            self.assertNotIn(name, prices)
            self.assertEqual(receipt["execution"], approved[name], "candidate execution")
            self.assertEqual(receipt["original_request_sha256"], decision["plan"]["physical_request_sha256"])
            self.assertEqual(receipt["holds"], hold_set(proofs[name]), "receipt restrictions")
            model = approved[name]["model"]
            saved = receipt["saved_model"]
            self.assertEqual(saved["topology"], model["spec"]["wiring"]["topology"], "stale topology")
            self.assertEqual(saved["model_id"], model_id(model), "stale physical result")
            self.assertEqual(saved["losses"], model["losses"])
            self.assertEqual(saved["inverters"], model["inverters"])
            identifier = run_id(receipt)
            path = f"runs/{identifier}/receipt.json"
            self.assertEqual(parse_json(files[path]), receipt, "candidate receipt")
            grid = self.check_native(files, receipt, identifier)
            exported = min(grid, Decimal(str(tariff["export_limit_kw"])))
            value = exported * Decimal(str(tariff["export_rate"])) * 10 ** tariff["minor_digits"]
            prices[name] = int(value.quantize(Decimal(1), rounding=ROUND_HALF_UP))
            payment = dict(run_id=identifier, amount_minor=prices[name], currency=tariff["currency"],
                           incremental_npv_minor=None, tariff_sha256=identity("year-one-tariff", tariff, None))
            deltas = dict(amount_delta_minor=None, incremental_npv_delta_minor=None)
            sections["Settlement"].append(dict(candidate_id=name, settlement_version="1.0.0", **payment, **deltas))
            run_links.append(dict(candidate_id=name, run_id=identifier, receipt=path, grid_kwh=float(grid),
                                  holds=hold_set(proofs[name]), loss_totals=[], grid_delta_kwh=None, **deltas,
                                  settlement=dict(type="Settlement", settlement_version="1.0.0", **payment)))
            sections["Runs"].append(dict(role="candidate", candidate_id=name, run_id=identifier,
                                         result_sha256=receipt["result_sha256"], interval_count=1, grid_kwh=float(grid),
                                         grid_delta_kwh=None))
            self.assertEqual(len(receipt["attempts"]), 1)
            attempt = receipt["attempts"][0]
            self.assertEqual((attempt["status"], attempt["launch_id"]), ("success", "launch-" + name))
            sections["Attempts"].append(dict(run_id=identifier, launch_id=attempt["launch_id"], status="success", charged=True))
        self.assertEqual(decision["settlement"], [link["settlement"] for link in run_links], "verified prices")
        self.assertEqual(package["runs"], run_links, "package run links")
        return prices, sections

    def check_candidates(self, package, decision, proofs, sections):
        run_ids = {row["candidate_id"]: row["run_id"] for row in sections["Runs"]}
        candidates, findings, restrictions = [], [], []
        for item in decision["plan"]["candidates"]:
            name, model = item["candidate_id"], item["plan"]["model"]
            self.assertEqual(model["spec"]["ledger"], decision["plan"]["policy"]["ledger"])
            self.assertEqual(model["holds"], hold_set(proofs[name]), "model restrictions")
            self.assertEqual(model["spec"]["holds"], hold_set(proofs[name]), "spec restrictions")
            plane, = model["spec"]["planes"]
            self.assertEqual([plane[key] for key in ("plane_id", "geometry_fact_id", "roof_authority_id")],
                             [name, name + "-map", name + "-permit"])
            finding = dict(status="pass", subject=name, evidence_ids=[name + "-map"], detail="fits | clearance & access")
            self.assertEqual(model["findings"], [dict(type="Finding", **finding)])
            findings.append(dict(candidate_id=name, **finding))
            candidates.append(dict(candidate_id=name, model_id=model_id(model), feasible=True, run_id=run_ids.get(name)))
            restrictions.extend(hold_rows("candidate", name, proofs[name]))
        self.assertEqual(package["candidates"], [dict(holds=hold_set(proofs[row["candidate_id"]]), **row)
                                                for row in candidates], "package candidates")
        sections["Candidates"], sections["Findings"] = candidates, findings
        for name, identifier in run_ids.items():
            restrictions.extend(hold_rows("run", identifier, proofs[name]))
        return restrictions

    def receive(self, data):
        files = members(data)
        package = self.check_checksums(files)
        sealed = parse_json(files[STUDY])
        projection = parse_json(files["decision.json"])
        decision = projection.pop("adjudication")
        tariff = parse_json(files[TARIFF])
        self.assertEqual(sealed["request"]["tariff_sha256"], identity("year-one-tariff", tariff, None), "tariff digest")
        self.assertEqual((tariff["minor_digits"], tariff["currency"], tariff["export_limit_kw"]), (2, "USD", 9))
        proofs = restrictions_from_register(files[REGISTER])
        holds = [hold for group in proofs.values() for hold in group]
        for item in (projection, decision):
            self.assertEqual(item["holds"], hold_set(holds), "decision restrictions")
        self.assertEqual(package["holds"], hold_set(holds), "package restrictions")
        prices, sections = self.check_bindings(files, package, decision, proofs, tariff)
        restrictions = hold_rows("decision", None, holds) + self.check_candidates(package, decision, proofs, sections)
        if restrictions:
            sections["Holds"] = restrictions
        policy = decision["plan"]["policy"]
        self.assertEqual(policy["allowed_candidates"], ["ridge", "annex"])
        self.assertEqual(policy["required_evidence"], ["native_readback", "settlement"])
        self.assertEqual((policy["ledger"]["purpose"], policy["ledger"]["scope"], package["scope"]),
                         ("design", "campus", "campus"))
        remaining = policy["budget"] - len(sections["Attempts"])
        self.assertGreaterEqual(remaining, 0)
        outcome, details = expected_outcome(holds, prices, remaining, decision["uncertainty"])
        uses = ["compare", "recommend", "construct", "quote"] if outcome["type"] == "Recommended" else ["compare"]
        disclosure = dict(assurance_level="machine_structured", documentary_review_status="not_requested",
                          granted_uses=["launch", "compare", "recommend", "construct", "quote"],
                          reviewed_uses=[], accountable_uses=["construct", "quote"])
        for key in ("granted_uses", "reviewed_uses", "accountable_uses"):
            self.assertEqual(policy[key], disclosure[key])
        self.assertEqual(policy["ledger"]["assurance_level"], disclosure["assurance_level"])
        for key, value in disclosure.items():
            self.assertEqual(package[key], value)
        for item in (decision, package, projection):
            self.assertEqual(item["outcome"], outcome, "outcome or reason")
            self.assertEqual(item["permitted_uses"], uses, "permitted uses")
            self.assertFalse({"selected_id", "candidate_ids", "missing"}.intersection(item), "second verdict")
        sections["Evidence"] = [self.check_seal(files, package, sealed, decision)]
        self.assertEqual(projection, {key: value for key, value in package.items() if key != "files"})
        sections["Sources"] = [dict(source_id="design", revision="C", sha256=digest(files[REGISTER]))]
        metrics = dict(objective="year1_revenue", offer_status=None, reference_candidate=None, uncertainty=decision["uncertainty"],
                       budget_used=len(prices), budget=policy["budget"], parent_charges=0, remaining_budget=remaining)
        for key, value in metrics.items():
            self.assertEqual(package[key], value, "package decision metrics")
        sections["Decision"] = [dict(outcome=outcome["type"], scope="campus", purpose="design", permitted_uses=uses,
                                     required_evidence=policy["required_evidence"], study_id=package["study_id"],
                                     **(metrics | disclosure | details))]
        expected = {title: [{key: cell(value) for key, value in row.items()} for row in rows]
                    for title, rows in sections.items()}
        self.assertEqual(markdown_sections(files["decision.md"]), expected, "Markdown projection")
        self.assertEqual(csv_sections(files["decision.csv"]), expected, "CSV projection")
        return outcome

    def test_received_outcomes_match_across_all_projections(self):
        cases = (
            ({}, "Withheld"), ({"pending": True}, "Withheld"),
            ({"trial": False, "pending": True, "budget": 1}, "Withheld"),
            ({"trial": False, "pending": True}, "NeedsVerification"),
            ({"trial": False, "uncertainty": 25}, "Tie"),
            ({"trial": False, "uncertainty": 24}, "Recommended"),
            ({"trial": False, "fault": "quoted_channels"}, "Recommended"),
        )
        for settings, expected in cases:
            with self.subTest(settings=settings):
                data = produce(**settings)
                self.assertEqual(self.receive(data)["type"], expected)
                self.assertEqual(verify_archive(data).study_id, parse_json(members(data)["package.json"])["study_id"])

    def test_repacking_and_rehashing_alone_preserves_the_study(self):
        repacked = rehash(members(self.original))
        self.assertEqual(self.receive(repacked), self.receive(self.original))
        self.assertEqual(verify_archive(repacked), verify_archive(self.original))

    def assert_resealed_rejected(self, data, reason, integrity_reason):
        with self.assertRaisesRegex(AssertionError, reason):
            self.receive(data)
        with self.assertRaisesRegex(ValueError, integrity_reason):
            verify_archive(data)

    def test_fully_resealed_wrong_winner_stale_native_evidence_and_stale_pricing(self):
        cases = (
            ("wrong_winner", "outcome or reason", "inconsistent recommendation"),
            ("wrong_margin", "outcome or reason", "inconsistent recommendation"),
            ("wrong_total", "verified prices", "inconsistent recommendation"),
            ("rounded_margin", "verified prices", "inconsistent recommendation"),
            ("wrong_tie", "outcome or reason", "inconsistent tie"),
            ("wrong_uses", "permitted uses", "permitted uses disagree with positive authority"),
            ("unbound_hold", "decision restrictions", "unbound decision hold"),
            ("stale_plane", "saved circuit evidence", "saved circuit evidence mismatch"),
            ("stale_grid", "observed intervals", "inconsistent interval sample"),
            ("stale_tariff", "tariff digest", "stale packaged tariff"),
        )
        for fault, reason, integrity_reason in cases:
            with self.subTest(fault=fault):
                forged = produce(trial=False, fault=fault)
                files = members(forged)
                package = self.check_checksums(files)
                sealed = parse_json(files[STUDY])
                self.assertEqual(package["study_id"], identity("sealed-study", sealed))
                self.assertEqual(package["outcome"], sealed["adjudication"]["outcome"])
                self.assertEqual(parse_json(files["decision.json"])["adjudication"], sealed["adjudication"])
                self.assertEqual(markdown_sections(files["decision.md"]), csv_sections(files["decision.csv"]))
                self.check_inventory(files, package, sealed)
                self.assert_resealed_rejected(forged, reason, integrity_reason)

    def test_unbound_assets_duplicated_claims_and_renumbered_records_fail_closed(self):
        files = members(self.original)
        self.assert_corrupt({**files, "evidence/extra.csv": b"selection,ridge\n"}, "unbound archive member")
        first = b"Decision,1,scope,campus"
        for replacement, reason in ((first + b"\r\n" + first, "duplicate field: scope"),
                                    (b"Decision,01,scope,campus", "CSV projection: invalid record number")):
            with self.subTest(replacement=replacement):
                data = files["decision.csv"].replace(first, replacement)
                self.assert_corrupt({**files, "decision.csv": data}, reason)
        for prefix, reason in ((b'{"holds":{},', "duplicate field: holds"),
                               (b'{"unbounded":NaN,', "non-finite JSON number")):
            with self.subTest(prefix=prefix):
                data = prefix + files["decision.json"][1:]
                self.assert_corrupt({**files, "decision.json": data}, reason)

    def assert_corrupt(self, files, reason):
        changed = rehash(files)
        self.check_checksums(members(changed))
        with self.assertRaisesRegex(AssertionError, reason):
            self.receive(changed)
        with self.assertRaisesRegex(ValueError, "handover projection mismatch|changed handover asset|unbound handover"):
            verify_archive(changed)

    def test_each_and_all_decision_holds_are_required_in_every_projection(self):
        original = members(self.original)
        for name, reason in (("decision.md", "Markdown projection"), ("decision.csv", "CSV projection"),
                             ("decision.json", "decision restrictions")):
            for removed in (*[(code,) for code in CODES], CODES):
                with self.subTest(name=name, removed=removed):
                    altered = strip_holds(original, name, removed)
                    self.assertNotEqual(altered, original[name])
                    self.assert_corrupt({**original, name: altered}, reason)

    def test_shared_loss_of_restrictions_is_detected_from_original_consent(self):
        for missing in ("recommendation_restricted", "construction_restricted", "quotation_restricted"):
            with self.subTest(missing=missing):
                data = produce(omit=missing)
                files = members(data)
                self.check_checksums(files)
                self.assertEqual(markdown_sections(files["decision.md"]), csv_sections(files["decision.csv"]))
                self.assertEqual(parse_json(files["decision.json"])["adjudication"], parse_json(files[STUDY])["adjudication"])
                self.assert_resealed_rejected(data, "decision restrictions", "missing study-only claim restrictions")
        forged = produce(fault="lost_consent")
        files = members(forged)
        self.assertEqual(files[REGISTER], members(self.original)[REGISTER])
        self.assertEqual(self.check_checksums(files)["outcome"]["selected_id"], "ridge")
        self.assert_resealed_rejected(forged, "decision restrictions", "source register contradicts")

    def test_unknown_codes_and_reasons_do_not_pass_by_agreement(self):
        files = members(self.original)
        decision = parse_json(files["decision.json"])
        decision["holds"]["holds"][0]["code"] = "unrecognized_authority"
        self.assert_corrupt({**files, "decision.json": json_bytes(decision)}, "decision restrictions")
        package = parse_json(files["package.json"])
        package["holds"]["holds"].clear()
        self.assert_corrupt({**files, "package.json": json_bytes(package)}, "package restrictions")
        for fault in ("unknown_reason", "reordered_reasons"):
            with self.subTest(fault=fault):
                forged = produce(fault=fault)
                self.check_checksums(members(forged))
                self.assert_resealed_rejected(forged, "outcome or reason", "inconsistent withholding reasons")

    def test_receipt_swaps_wrong_candidate_bindings_and_stale_physical_results(self):
        files = members(self.original)
        first, second = [run["receipt"] for run in parse_json(files["package.json"])["runs"]]
        self.assertNotEqual(files[first], files[second])
        self.assert_corrupt({**files, first: files[second], second: files[first]}, "candidate receipt")
        decision = parse_json(files["decision.json"])
        best, other = decision["adjudication"]["receipts"]
        best["receipt"], other["receipt"] = other["receipt"], best["receipt"]
        self.assert_corrupt({**files, "decision.json": json_bytes(decision)}, "candidate execution")
        decision = parse_json(files["decision.json"])
        first_saved, second_saved = [item["receipt"]["saved_model"] for item in decision["adjudication"]["receipts"]]
        first_saved["model_id"] = second_saved["model_id"]
        self.assert_corrupt({**files, "decision.json": json_bytes(decision)}, "stale physical result")

    def test_changed_tariff_without_new_study_and_unbound_financial_units(self):
        files = members(self.original)
        terms = parse_json(files[TARIFF])
        for field, value in (("export_rate", 0.25), ("export_limit_kw", 6.0), ("minor_digits", 3), ("currency", "EUR")):
            with self.subTest(field=field):
                altered = json_bytes({**terms, field: value})
                self.assert_corrupt({**files, TARIFF: altered}, "tariff digest")
        decision = parse_json(files["decision.json"])
        decision["adjudication"]["settlement"][0]["amount_minor"] *= 100
        self.assert_corrupt({**files, "decision.json": json_bytes(decision)}, "verified prices")
        csv_data = files["decision.csv"].replace(b",currency,USD", b",currency,EUR")
        self.assert_corrupt({**files, "decision.csv": csv_data}, "CSV projection")
        report = files["decision.md"].replace(b"amount_minor", b"amount_major")
        self.assert_corrupt({**files, "decision.md": report}, "Markdown projection")
        package = parse_json(files["package.json"])
        package["study_id"] = "0" * 64
        self.assert_corrupt({**files, "package.json": json_bytes(package)}, "study digest")

    def test_mapped_wind_must_be_selected_once_and_observed_in_metres_per_second(self):
        files = members(self.original)
        prefix = "runs/" + parse_json(files["package.json"])["runs"][0]["run_id"] + "/native/"
        for name, token, replacement, reason in (
            ("SFI", b"viWindVel,", b"", "SFI selection"),
            ("SFI", b"viWindVel,", b"viWindVel,viWindVel,", "SFI selection"),
            ("results.csv", b";m/s", b";km/h", "native units"),
            ("results.csv", b";WindVel", b";Other", "required channels"),
        ):
            with self.subTest(name=name, replacement=replacement):
                path = prefix + name
                altered = files[path].replace(token, replacement)
                self.assert_corrupt({**files, path: altered}, reason)
        for fault, reason in (("wind_selection", "SFI selection"), ("duplicate_selection", "SFI selection"),
                              ("wind_unit", "native units")):
            with self.subTest(resealed=fault):
                forged = produce(fault=fault)
                self.check_checksums(members(forged))
                self.assert_resealed_rejected(forged, reason, "inconsistent " + reason)

    def test_missing_authority_evidence_and_tampered_selected_tied_or_pending_ids(self):
        files = members(self.original)
        rows = files[REGISTER].splitlines(keepends=True)
        missing = b"".join(row for row in rows if not row.startswith(b"annex-permit,"))
        self.assert_corrupt({**files, REGISTER: missing}, "missing roof authority")
        forged = dict(parse_json(files["package.json"]), selected_id="ridge")
        self.assert_corrupt({**files, "package.json": json_bytes(forged)}, "second verdict")
        for settings, field, value in (({}, "selected_id", "annex"), ({"uncertainty": 25}, "candidate_ids", ["ridge"]),
                                       ({"pending": True}, "missing", ["ridge"])):
            with self.subTest(field=field):
                files = members(produce(trial=False, **settings))
                package = parse_json(files["package.json"])
                self.assertIn(field, package["outcome"])
                package["outcome"][field] = value
                self.assert_corrupt({**files, "package.json": json_bytes(package)}, "outcome or reason")
