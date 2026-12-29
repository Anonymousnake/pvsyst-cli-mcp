"""Original correspondence, zero-start reviews and exact circuit changes."""

from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pvsyst_auto import domain
from pvsyst_auto.bootstrap import build_operations
from pvsyst_auto.intake.packet import Document
from pvsyst_auto.modeling.project import _common_holds, _option_evidence, evidence_holds, signed_topology
from pvsyst_auto.service import approved_owner, cited_restrictions
from pvsyst_auto.surface.cli import main
from pvsyst_auto.surface.registry import invoke
from pvsyst_auto.verify import check_documents


class DocumentReviewTests(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.operations = build_operations(root=self.root, provider=object())
        self.service = self.operations.service
        self.scope = "JuniperWharf"

    def source(self, name, text):
        self.root.joinpath(name).write_text(text, encoding="utf-8")
        return name

    def cli(self, command, **arguments):
        output = StringIO()
        with patch("sys.stdin", StringIO(json.dumps(arguments))), redirect_stdout(output):
            code = main(self.operations, [command, "--json", "-"])
        result = json.loads(output.getvalue())
        self.assertIn(code, (0, 3), result)
        return result

    def letter(self):
        return (f"Project: {self.scope}\nRevision: C7\nSite: Fern Basin\n"
                "Owner instruction\nSigned by: Petra Wells\n"
                "Instruction: Compare proposed designs for JuniperWharf\n"
                "Options: Plover, Tern\nReference option: Plover\n"
                "Objective: incremental NPV\nStart limit: 0\n"
                "Utility approval\nIssued by: Valley Networks\n"
                "Approved AC capacity: 119 kW\nExport limit: 71 kW\n")

    def test_direct_service_stops_before_parent_weather_or_components(self):
        document = Document("basis.txt", "text", "A6", b"Authorization: Reconstruct the existing plant")
        packet = self.service.inspect(self.scope, (document,))
        owner = approved_owner(packet)
        self.assertIsNotNone(owner)
        stopped = self.service.plan_evidence(packet, authority_id=owner, purpose="revision", budget=0)
        self.assertIsInstance(stopped, domain.Withheld)
        self.assertIn("document_only", stopped.required_evidence)
        self.assertEqual(stopped, self.service.plan_revision(packet, (), parent=None, budget=0))
        self.assertEqual(stopped, self.service.plan_design(packet.evidence_id, (), budget=0))
        self.assertFalse(self.service._plans)
        self.assertFalse(self.service._jobs)
        with self.assertRaisesRegex(ValueError, "stale source"):
            self.service.inspect(self.scope, (replace(document, data=document.data + b"."),),
                                 evidence_id=packet.evidence_id)

    def test_zero_start_cli_keeps_unapproved_site_identity_without_a_parent(self):
        original = self.source("cover.txt", "Site: Fern Basin")
        inspected = self.cli("inspect", project=self.scope, sources=[original])
        self.assertEqual(inspected["status"], "ok")
        self.assertNotIn("authority_id", inspected)
        request = dict(budget=0, case_id=self.scope, evidence_id=inspected["evidence_id"],
                       project=self.scope, variant="Draft", year=2031, authority_id="NotApproval")
        review = self.cli("plan-revision", **request)
        self.assertEqual(review["outcome"]["type"], "Withheld")
        self.assertEqual(review["budget_used"], 0)
        self.assertNotIn("plan_sha256", review)
        self.assertNotIn("authority_id", review)
        self.assertEqual(review["facts"], inspected["facts"])
        self.assertIn("signed owner", review["remedy"])
        self.assertEqual(review, invoke(self.operations, "pv_plan_revision", request))
        self.source(original, "Site: Pine Hollow")
        stale = self.cli("plan-revision", **request)
        self.assertEqual(stale["status"], "blocked")
        self.assertIn("stale", stale["remedy"])

    def test_firm_zero_is_not_missing_indicative_or_foreign_option_pricing(self):
        mandate = Document("finance.txt", "text", "F8", b"Authorization: Compare the equipment replacement\n"
                           b"Objective: incremental_npv\nStart limit: 0")
        header = "Capital cost [EUR],Annual opex [EUR/year],Offer status,Issue date,Valid until"
        row = "0,0,firm,2030-05-02,2030-12-14"
        for table, gap in ((header + "\n" + row, False), (header + "\n" + row.replace("firm", "indicative"), True),
                           (header + "\n" + row[1:], True), ("Option," + header + "\nDistant," + row, True)):
            with self.subTest(table=table):
                quote = Document("replacement.csv", "offers", "K5", table.encode())
                packet = self.service.inspect(self.scope, (quote, mandate))
                restrictions = cited_restrictions(packet)
                findings = [hold for hold in restrictions.holds if hold.code == "commercial_gap"]
                self.assertEqual(bool(findings), gap, restrictions)
                self.assertEqual(len(findings), int(gap))
                self.assertNotIn("missing_coverage", {hold.code for hold in restrictions.holds})
                self.assertTrue(all("recommend" in hold.prohibited_uses for hold in findings))
                outcome = self.service.plan_evidence(packet, authority_id=approved_owner(packet), purpose="revision", budget=7)
                self.assertIsInstance(outcome, domain.Withheld)
                self.assertIn("document_only", outcome.required_evidence)
                self.assertFalse(any("start authority" in item for item in outcome.required_evidence))

    def test_indicative_blanks_preserve_cells_but_only_restrict_quotation_once(self):
        instruction = Document("energy.txt", "text", "G2", b"Authorization: Study proposed layouts\nObjective: E_Grid")
        offers = Document("prices.csv", "offers", "M3", b"Capital cost [EUR],Annual opex [EUR/year],Offer status,Issue date,Valid until\n"
                          b",,indicative,2030-05-02,2030-12-14")
        packet = self.service.inspect(self.scope, (instruction, offers))
        check_documents(packet)
        hold, = cited_restrictions(packet).holds
        self.assertEqual((hold.code, hold.prohibited_uses), ("commercial_gap", ("quote",)))
        status, = [item for item in packet.batch.facts if item.field == "offer_status"]
        self.assertEqual(status.normalized, "indicative")
        self.assertIn(status.fact_id, hold.evidence_ids)
        self.assertFalse({"capital_cost", "annual_opex"} & {item.field for item in packet.batch.facts})
        for anchor in ("prices.csv", "line:2:column:3"):
            self.assertIn(anchor, hold.remedy)

    def test_residual_is_not_reissued_against_weather_rows(self):
        station = (f"Station metadata\nProject: {self.scope}\nSite: Fern Basin\nCountry: US\n"
                   "Station ID: Ravine\nLatitude: 39 deg\nLongitude: -73 deg\nElevation: 45 m\n"
                   "UTC offset: +01:00\nCalendar year: 2031\nCadence: 60 minutes\nInterval convention: interval start\n"
                   "Weather file: sample.csv\nUnapproved override: 17 kW\n")
        rows = (b"timestamp_local,station_id,GHI_W_m2,DHI_Wm2,ambient_temperature_deg_C\n"
                b"2031-01-01T00:00+01:00,Ravine,0,0,8\n")
        packet = self.service.inspect(self.scope, (Document("site.txt", "text", "unversioned", station.encode()),
                                                   Document("sample.csv", "csv", "unversioned", rows)))
        residual, = [hold for hold in cited_restrictions(packet).holds if "unapproved override" in hold.remedy.lower()]
        self.assertEqual(residual.evidence_ids, ("site.txt",))
        self.assertIn("line:14", residual.remedy)
        self.assertTrue(any(issue.startswith("weather:") and "sample.csv" in issue for issue in packet.batch.diagnostics))

    def test_signed_plane_change_requires_an_effective_linked_override(self):
        owner = (f"Owner mandate\nProject: {self.scope}\nRevision: F2\nSigned by: Mel Ruiz\n"
                 "Instruction: Compare proposed designs Ash and Ivy\nOptions: Ash, Ivy\n"
                 "Authorized changes: Ivy changes tilt of Atrium to 17 deg.\nSensitivity only planes: Atrium\n")
        survey = (f"Field survey\nProject: {self.scope}\nRevision: F2\nFamily: C&I roof\nPlane ID: Atrium\n"
                  "Width: 15 m\nDepth: 10 m\nElevation: 6 m\nTilt: 12 deg\nAzimuth: 0 deg\nPitch: 4 m\n"
                  "Module width: 1 m\nModule length: 1.8 m\nColumns: 10\nRows: 1\nWiring loss: 1 %\nMismatch: 1 %\n")
        packet = self.service.inspect(self.scope, (Document("change.txt", "text", "unversioned", owner.encode()),
                                                   Document("roof.txt", "text", "unversioned", survey.encode())))
        self.assertEqual(packet.batch.diagnostics, ())
        batch = packet.batch
        authority, = [fact for fact in batch.facts if fact.field == "authorization"]
        selected = _option_evidence(batch, "Ivy", authority)
        target, = [item for item in selected.facts if item.field == "geometry"]
        self.assertEqual(json.loads(target.normalized)["tilt_deg"], 17)
        base, = [item for item in batch.facts if item.field == "geometry" and item.model_column == "project"]
        untouched = replace(batch, facts=tuple(item for item in batch.facts if item != target))
        self.assertIn(base, _option_evidence(untouched, "Ash", authority).facts)
        for substitution in ((), (replace(target, normalized=base.normalized),), (replace(target, locator="line:9"),)):
            damaged = replace(untouched, facts=untouched.facts + substitution)
            with self.subTest(substitution=substitution), self.assertRaisesRegex(ValueError, "unresolved signed geometry.*Ivy"):
                _option_evidence(damaged, "Ivy", authority)
        complete = evidence_holds(batch, self.scope)
        subsets = evidence_holds(untouched, self.scope)
        self.assertEqual(_common_holds(subsets, complete), complete)
        self.assertEqual(len(complete.holds), 4)
        self.assertTrue(all({target.fact_id, base.fact_id} <= set(hold.evidence_ids) for hold in complete.holds))
        with self.assertRaisesRegex(ValueError, "discarded hold"):
            subsets.includes(complete)

    def test_whole_study_restrictions_are_not_permission_to_select_or_quote(self):
        statement = (f"Plane: {self.scope}\nStudy only authority: Owner sensitivity study for {self.scope}\n"
                     "Authorization: Analyze the proposed equipment").encode()
        packet = self.service.inspect(self.scope, (Document("scope.txt", "text", "D2", statement),))
        holds = cited_restrictions(packet)
        self.assertFalse(holds.prohibits("launch"))
        self.assertTrue(all(holds.prohibits(use) for use in ("recommend", "construct", "quote")))
        self.assertEqual({(hold.scope, hold.subject) for hold in holds.holds}, {("project", self.scope)})

    def test_named_zero_start_review_survives_cli_rebind_without_receipt(self):
        sources = [self.source("combined.txt", self.letter())]
        result = self.cli("inspect", project=self.scope, sources=sources)
        self.assertEqual(result["candidate_ids"], ["Plover", "Tern"])
        self.assertIn("authority_id", result)
        facts = {item["field"]: item for item in result["facts"]}
        self.assertIn("Petra Wells", facts["authorization"]["locator"])
        self.assertNotIn("Valley Networks", facts["authorization"]["locator"])
        self.assertNotIn("Petra Wells", facts["export_limit"]["locator"])
        self.assertNotIn("station", facts)
        binding = dict(case_id=self.scope, authority_id=result["authority_id"], budget=0)
        reply = self.cli("plan-revision", project=self.scope, variant="Layout", year=2031,
                         evidence_id=result["evidence_id"], **binding)
        request = dict(candidate_ids=result["candidate_ids"], policy_id=result["policy_id"], sources=sources, **binding)
        comparison = invoke(self.operations, "pv_plan_comparison", request)
        self.assertEqual(reply, comparison)
        self.assertEqual(reply["status"], "withheld")
        self.assertEqual(reply["outcome"]["type"], "Withheld")
        self.assertEqual((reply["budget_used"], reply["required_starts"]), (0, 0))
        self.assertNotIn("plan_sha256", reply)
        self.assertNotIn("run ID", reply["remedy"])
        gaps = {hold["subject"] for hold in reply["holds"] if hold["code"] == "commercial_gap"}
        self.assertEqual(gaps, {"Plover", "Tern"})
        self.assertFalse(self.service._plans)
        self.source(sources[0], self.letter().replace("71 kW", "72 kW"))
        stale = invoke(self.operations, "pv_inspect", {"evidence_id": result["evidence_id"]})
        self.assertEqual(stale["status"], "blocked")
        self.assertIn("stale", stale["remedy"])

    def test_conflicting_meter_unknown_material_and_missing_quotes_are_independent(self):
        commission = (f"Commissioning certificate\nProject: {self.scope}\nRevision: M4\n"
                      "Signed by: Birch Electrical\nController setting: 68 kW\n")
        controls = self.source("witness.txt", commission)
        approval = self.source("owner.txt", self.letter() + "Undocumented override: 16 kW\n")
        request = dict(project=self.scope, sources=[controls, approval])
        report = invoke(self.operations, "pv_inspect", request)
        self.assertEqual(report["status"], "blocked", report)
        self.assertEqual(report, self.cli("inspect", project=self.scope, sources=[approval, controls]))
        self.assertIn("unknown_material_clause", report["remedy"])
        self.assertIn("owner.txt", report["remedy"])
        conflict, = [item for item in report["conflicts"] if item["conflict_code"] == "grid_authority"]
        cited = {item["fact_id"] for item in report["facts"] if item["field"] in ("controller_limit", "export_limit")}
        self.assertEqual(set(conflict["candidate_ids"]), cited)
        self.assertEqual(len(cited), 2)
        self.assertIn("launch", conflict["affected_actions"])
        self.assertTrue({"commercial_gap", "grid_authority"} <= {hold["code"] for hold in report["holds"]})
        packet = self.operations.workspace.inspect(evidence_id=report["evidence_id"])
        with self.assertRaisesRegex(ValueError, "grid_authority"):
            check_documents(packet)
        review = self.service.plan_evidence(packet, authority_id=approved_owner(packet), purpose="revision", budget=0)
        self.assertTrue(any("grid_authority" in reason for reason in review.required_evidence))
        self.assertTrue(any("firm quote" in reason for reason in review.required_evidence))

    def test_no_caller_or_borrowed_signature_and_no_false_station(self):
        for removed in ("Signed by: Petra Wells\n", f"Project: {self.scope}\n"):
            with self.subTest(removed=removed):
                document = Document("issuer.txt", "text", "unversioned", self.letter().replace(removed, "").encode())
                packet = self.service.inspect(self.scope, (document,))
                self.assertIsNone(approved_owner(packet))
                self.assertTrue(packet.batch.diagnostics)
                with self.assertRaisesRegex(ValueError, "station"):
                    packet.site()
        wrong = self.source("other.txt", self.letter().replace(self.scope, "BogHill"))
        response = self.cli("inspect", project=self.scope, sources=[wrong])
        self.assertNotIn("authority_id", response)
        self.assertIn("project_scope_mismatch", response["remedy"])

    def test_physical_objective_does_not_invent_an_investment_gap(self):
        text = self.letter().replace("incremental NPV", "grid energy").replace("Start limit: 0", "Start limit: 4")
        packet = self.service.inspect(self.scope, (Document("energy.txt", "text", "unversioned", text.encode()),))
        self.assertEqual(packet.batch.diagnostics, ())
        self.assertIsNotNone(approved_owner(packet))
        self.assertFalse(any(hold.code == "commercial_gap" for hold in cited_restrictions(packet).holds))
        self.assertEqual(packet.document("authority"), packet.document("grid_permit"))
        self.assertEqual(packet, self.service.inspect(self.scope, packet.documents))

    def route(self, directive):
        data = ("Authorization: Revise existing plant and " + directive).encode()
        packet = self.service.inspect(self.scope, (Document("instruction.txt", "text", "T2", data),))
        self.assertEqual(packet.batch.diagnostics, ())
        original = domain.Topology("East bank", (
            domain.StringAssignment("Cobalt", "Bluff", "Cairn", 11, "Pine", 1),
            domain.StringAssignment("Flint", "Bluff", "Cairn", 11, "Pine", 1),
            domain.StringAssignment("Jet", "Shoal", "Cairn", 13, "Larch", 1)))
        endpoints = {"Cobalt": ("Pine", "1", "T3"), "Flint": ("Pine", "1", "T4"), "Jet": ("Larch", "1", "T3")}
        return signed_topology(packet.batch, original, endpoints, approved_owner(packet), None, None, specific=False)

    def test_addition_exact_terminal_and_disconnect_have_different_identities(self):
        directive = "add inverter Spruce and transfer string Flint from Pine/1/T4 to Spruce/1/Rear"
        child = self.route(directive)
        self.assertEqual([(run.string_id, run.inverter_id) for run in child.strings],
                         [("Cobalt", "Pine"), ("Flint", "Spruce"), ("Jet", "Larch")])
        other = self.route(directive.replace("Rear", "Front"))
        self.assertEqual(other.strings, child.strings)
        self.assertNotEqual(other.topology_id, child.topology_id)
        opened = self.route("disconnect string Flint")
        self.assertEqual([item.string_id for item in opened.strings], ["Cobalt", "Jet"])
        self.assertNotEqual(opened.topology_id, child.topology_id)

    def test_terminal_only_change_cannot_cover_another_unspecified_move(self):
        instruction = (b"Authorization: Revise existing plant and transfer string Dune from Cedar/1/North "
                       b"to Cedar/1/West and retain all other connections")
        packet = self.service.inspect(self.scope, (Document("cable.txt", "text", "V6", instruction),))
        original = domain.Topology("Ridge wiring", (
            domain.StringAssignment("Dune", "Hill", "Orchid", 8, "Cedar", 1),
            domain.StringAssignment("Loam", "Hill", "Orchid", 8, "Cedar", 1)))
        current = {"Dune": ("Cedar", "1", "North"), "Loam": ("Cedar", "1", "South")}
        proposed = dict(current, Dune=("Cedar", "1", "West"))
        owner = approved_owner(packet)
        child = signed_topology(packet.batch, original, proposed, owner, None, None,
                                specific=True, reference=(original, current))
        self.assertEqual(original.strings, child.strings)
        self.assertNotEqual(original.topology_id, child.topology_id)
        proposed["Loam"] = ("Cedar", "1", "East")
        with self.assertRaisesRegex(ValueError, "untouched endpoints"):
            signed_topology(packet.batch, original, proposed, owner, None, None,
                            specific=True, reference=(original, current))

    def test_invalid_routes_cannot_become_an_unchanged_option(self):
        for text, cause in (("transfer string Flint to Pine/1/T3", "double-booked"),
                            ("transfer string Flint from Pine/1/T2 to Larch/1/T5", "source terminal"),
                            ("move string Flint to Larch/1", "exact transfer"),
                            ("move string Lost to Larch/1/T5", "disconnected"),
                            ("transfer string Flint to Spruce/1/T3", "addition"),
                            ("move string Flint to Larch/1/T5 and keep string Flint unchanged", "locked"),
                            ("conductor-only work and transfer string Flint to Larch/1/A", "conductor-only"),
                            ("disconnect string Flint and move string Flint to Larch/1/Z", "cannot disconnect")):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, cause):
                self.route(text)
