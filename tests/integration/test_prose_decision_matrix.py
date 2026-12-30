"""Exercise the public decision path with original correspondence and no licensed processes."""

import asyncio
from contextlib import redirect_stdout
from decimal import Decimal, ROUND_HALF_UP
from fractions import Fraction
from io import StringIO
import json
import math
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mcp import Client

from pvsyst_auto import domain
from pvsyst_auto.bootstrap import build_operations
from pvsyst_auto.surface.cli import main
from pvsyst_auto.surface.mcp_server import create_server
from tests.support import prose_correspondence as prose
from tests.support.offline_engine import OfflineEngine


class MeterEngine(OfflineEngine):
    """Attach signed interval observations to physical models, never to dispatch order."""

    def __init__(self, root):
        super().__init__(root)
        self.stamps = prose.HOURS
        self.profiles = {}
        self.dispatched = []

    def dispatch(self, simulation, resumed):
        model = simulation.plan.model.model_id
        self.dispatched.append(model)
        self.grid, self.import_kwh = self.profiles[model]
        super().dispatch(simulation, resumed)


def _facts(packet, field):
    return [fact for fact in packet["facts"] if fact["field"] == field]


def _geometry(model, plane):
    citation = next(item.geometry_fact_id for item in model.spec.planes if item.plane_id == plane)
    return json.loads(model.spec.ledger.cite(citation, "geometry").normalized)


def _energy(reply):
    return {item["candidate_id"]: item["grid_kwh"] for item in reply["quantities"]}


def _incremental_minor(extra_hourly, capital, annual):
    discount = Fraction("1.05")

    def annuity(growth):
        return (1 - (growth / discount) ** 12) / (discount - growth)

    revenue = Fraction(str(extra_hourly)) * 8759 * Fraction("0.125")
    benefit = revenue * annuity(Fraction("0.996") * Fraction("1.01"))
    minor = 100 * (benefit - annual * annuity(Fraction("1.02")) - capital)
    rounded = int(abs(minor) + Fraction(1, 2))
    return -rounded if minor < 0 else rounded


def _diode_string_voc(cell_c):
    """Solve the silo PAN's open-circuit equation at 1000 W/m² by fixed-point iteration."""
    boltzmann_ev = 1.380649e-23 / 1.602176634e-19
    kelvin = cell_c + 273.15
    reference = 298.15
    gamma = 1.04977 - 0.0004 * (cell_c - 25)
    thermal_stc = 60 * 1.04977 * boltzmann_ev * reference
    thermal = 60 * gamma * boltzmann_ev * kelvin
    shunt = 500
    drop = 10 * 0.2
    dark_stc = (10 + (drop - 45) / shunt) / (math.exp(45 / thermal_stc) - math.exp(drop / thermal_stc))
    light = 10 + drop / shunt + dark_stc * math.expm1(drop / thermal_stc) + 0.005 * (cell_c - 25)
    activation = 1.12 / (gamma * boltzmann_ev) * (1 / reference - 1 / kelvin)
    dark = dark_stc * (kelvin / reference) ** 3 * math.exp(activation)
    voltage = 45
    for _ in range(6):
        voltage = thermal * math.log1p((light - voltage / shunt) / dark)
    return 20 * voltage


class ProseDecisionMatrix(unittest.TestCase):
    def setUp(self):
        self.new_desk()

    def new_desk(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.engine = MeterEngine(self.root)
        self.operations = build_operations(root=self.root, provider=self.engine)

    async def mcp(self, command, arguments):
        async with Client(create_server(self.operations)) as client:
            result = await client.call_tool("pv_" + command.replace("-", "_"), arguments)
            self.assertFalse(result.is_error, result.structured_content)
            return result.structured_content

    def both(self, command, *, mcp_first=False, **arguments):
        if mcp_first:
            other = asyncio.run(self.mcp(command, arguments))
        output = StringIO()
        with redirect_stdout(output), patch("sys.stdin", StringIO(json.dumps(arguments))):
            code = main(self.operations, (command, "--json", "-"))
        self.assertIn(code, (0, 3), output.getvalue()[:400])
        answer = json.loads(output.getvalue())
        self.assertEqual(code, 3 if answer["status"] in ("blocked", "conflict", "withheld") else 0)
        if not mcp_first:
            other = asyncio.run(self.mcp(command, arguments))
        self.assertEqual(answer, other, command)
        return answer

    def inspect(self, case, *, detail="compact", folder="."):
        prior = len(self.engine.starts)
        source_root = self.root / folder
        source_root.mkdir(exist_ok=True)
        sources = []
        for name, data in case.files.items():
            path = source_root / name
            path.write_bytes(data)
            sources.append(path.relative_to(self.root).as_posix())
        reply = self.both("inspect", project=case.works.project, sources=sources, detail=detail)
        self.assertEqual(len(self.engine.starts), prior)
        return reply

    def authorized(self, case, **options):
        packet = self.inspect(case, **options)
        self.assertEqual(packet["status"], "ok", packet.get("remedy"))
        self.assertEqual(packet["scope"], case.works.project)
        self.assertCountEqual(packet["candidate_ids"], case.options)
        self.assertFalse(packet["conflicts"])
        self.assertRegex(packet["evidence_id"], "^[0-9a-f]{64}$")
        owners = _facts(packet, "authorization")
        self.assertEqual(len(owners), 1)
        self.assertEqual(owners[0]["source_id"], "Instructions.txt")
        self.assertEqual(owners[0]["condition"], "approved")
        self.assertEqual(owners[0]["applicability"], case.works.project)
        self.assertEqual(owners[0]["fact_id"], packet["authority_id"])
        if case.options:
            self.assertRegex(packet["policy_id"], "^[0-9a-f]{64}$")
            self.assertEqual({fact["normalized"] for fact in _facts(packet, "reference_candidate")}, {case.options[0]})
        return packet

    def comparison(self, packet, budget, **extra):
        request = dict(case_id=packet["scope"], authority_id=packet["authority_id"], budget=budget,
                       policy_id=packet["policy_id"], candidate_ids=packet["candidate_ids"])
        if "sources" not in extra:
            request["evidence_id"] = packet["evidence_id"]
        return self.both("plan-comparison", **request, **extra)

    def preview(self, packet, budget, *, starts=None, objective="E_Grid", **extra):
        prior = len(self.engine.starts)
        reply = self.comparison(packet, budget, **extra)
        self.assertEqual(reply["status"], "planned", reply.get("remedy"))
        self.assertEqual(reply["objective"], objective)
        self.assertEqual(reply["required_starts"], budget if starts is None else starts)
        self.assertEqual(reply["budget_used"], prior)
        self.assertEqual(reply["remaining_budget"], budget)
        self.assertEqual(reply["evidence_id"], packet["evidence_id"])
        self.assertEqual(reply["policy_id"], packet["policy_id"])
        self.assertCountEqual(reply["candidate_ids"], packet["candidate_ids"])
        self.assertEqual(len(self.engine.starts), prior)
        return reply

    def models(self, preview):
        plan = self.operations.workspace.plan(preview["plan_sha256"])
        self.assertEqual(plan.plan_sha256, preview["plan_sha256"])
        models = {item.candidate_id: item.model for item in plan.candidates}
        self.assertCountEqual(models, preview["candidate_ids"])
        self.assertTrue(all(item.spec.intent.mapped_wind for item in models.values()))
        return models

    def installed(self, packet, family):
        reply = self.both("plan-design", case_id=packet["scope"], authority_id=packet["authority_id"],
                          evidence_id=packet["evidence_id"], budget=1, family=family, purpose="as_built")
        self.assertEqual(reply["status"], "planned", reply.get("remedy"))
        self.assertEqual(reply["required_starts"], 1)
        self.assertEqual(self.engine.starts, [])
        plan = self.operations.workspace.plan(reply["plan_sha256"])
        self.assertEqual(len(plan.candidates), 1)
        model = plan.candidates[0].model
        self.assertIsInstance(model.spec.wiring, domain.InstalledWiring)
        self.assertEqual(model.spec.family, family)
        return reply, model

    def execute(self, preview, profiles, *, mcp_first=False):
        plan = self.operations.workspace.plan(preview["plan_sha256"])
        physical = {item.candidate_id: item.model.model_id for item in plan.candidates if item.model.feasible}
        self.assertEqual(len(set(physical.values())), len(physical))
        self.assertCountEqual(profiles, physical)
        self.engine.profiles = {physical[name]: profile for name, profile in profiles.items()}
        prior = len(self.engine.starts)
        reply = self.both("execute", plan_sha256=preview["plan_sha256"], mcp_first=mcp_first)
        self.assertIn(reply["status"], ("ok", "withheld"), reply.get("remedy"))
        self.assertEqual(reply["plan_sha256"], preview["plan_sha256"])
        self.assertEqual(len(self.engine.starts) - prior, preview["required_starts"])
        self.assertEqual(reply["budget_used"], len(self.engine.starts))
        self.assertEqual(len(reply["quantities"]), preview["required_starts"])
        dispatched = self.engine.dispatched[prior:]
        self.assertCountEqual(dispatched, [physical[name] for name in _energy(reply)])
        for name, measured in _energy(reply).items():
            export, imported = profiles[name]
            self.assertAlmostEqual(measured, 8759 * export - imported, places=7)
        return reply

    def assert_investment(self, result, currency, expected):
        self.assertEqual(result["objective"], "incremental_npv")
        self.assertEqual(result["outcome"]["type"], "Recommended", result.get("outcome"))
        self.assertEqual(result["outcome"]["selected_id"], max(expected, key=expected.get))
        by_run = {item["run_id"]: item["candidate_id"] for item in result["quantities"]}
        self.assertEqual({row["currency"] for row in result["settlement"]}, {currency})
        values = {by_run[row["run_id"]]: row["incremental_npv_minor"] for row in result["settlement"]}
        self.assertEqual(values, expected)
        for row in result["settlement"]:
            net = _energy(result)[by_run[row["run_id"]]]
            minor = (Decimal(str(net)) + 1) * Decimal("12.5") - 21
            self.assertEqual(row["amount_minor"], int(minor.quantize(Decimal(1), rounding=ROUND_HALF_UP)))

    def test_scope_wrapping_delimiters_source_order_and_reopened_evidence(self):
        original = prose.textile_layout()
        wrapped = original.amend("Instructions.txt", " — Fallow Textile Works (FTW-52) |",
                                 " | Fallow Textile Works [FTW-52] —")
        wrapped = wrapped.amend("Instructions.txt", "increase the pitch of plane", "increase the pitch\nof plane")
        previous = None
        for case in (original, wrapped):
            with self.subTest(banner=case.files["Instructions.txt"].splitlines()[0]):
                packet = self.authorized(case, detail="full")
                self.assertNotEqual(previous, packet["evidence_id"])
                previous = packet["evidence_id"]
                reverse = list(reversed(case.files))
                self.assertEqual(self.both("inspect", project=case.works.project, sources=reverse), packet)
                self.assertEqual(self.both("inspect", evidence_id=packet["evidence_id"]), packet)
                direct = self.preview(packet, 3, sources=reverse)
                self.assertEqual(self.preview(packet, 3), direct)
                models = self.models(direct)
                angles = {key: model.spec.planes[0].tilt_deg for key, model in models.items()}
                self.assertEqual(angles, {"Shuttle": 24, "Aisle": 24, "Linen": 16})
                self.assertEqual(_geometry(models["Aisle"], "Loom")["pitch_m"], 7.8)
        self.assertEqual(self.engine.starts, [])

    def test_reject_unrelated_unsigned_and_superseded_owner_instructions(self):
        original = prose.textile_layout()
        signature = "Signed by Gannet Weaving on 2026-03-18."
        for reason, old, new, diagnosis in (
            ("project", "(FTW-52)", "(FTW-59)", "scope|mismatch|FTW-59|wrong project"),
            ("issuer", signature, "Signed by Russet Trail Utility on 2026-03-18.", "issuer|owner|sign"),
            ("unsigned", signature, "Unsigned draft for circulation.", "unsigned|signature|draft"),
            ("obsolete", "rev. K", "rev. J (superseded by revision K)", "supersed|obsolete|revision"),
        ):
            with self.subTest(reason=reason):
                packet = self.inspect(original.amend("Instructions.txt", old, new))
                self.assertEqual(packet["status"], "blocked")
                self.assertIsNone(packet.get("authority_id"))
                self.assertFalse([fact for fact in packet.get("facts", ()) if fact["field"] == "authorization"])
                self.assertNotIn("plan_sha256", packet)
                reasons = [reason for reason in packet["remedy"].split(";") if "Instructions.txt" in reason
                           and "unknown_material_clause" not in reason and "unlabelled_text" not in reason]
                self.assertRegex(" ".join(reasons), "(?i)" + diagnosis)
        self.assertEqual(self.engine.conversions, 0)

    def test_installed_field_addition_disconnection_and_zero_delta_npv(self):
        case = prose.pump_reconstruction()
        packet = self.authorized(case)
        self.assertNotIn(b"reference_option", case.files["Changes.csv"])
        self.assertFalse([hold for hold in packet["holds"] if hold["code"] == "commercial_gap"])
        for field in ("incremental_cost", "incremental_opex"):
            deltas = {fact["model_column"]: fact["normalized"] for fact in _facts(packet, field)}
            self.assertEqual(deltas["candidate=Millrace"], 0)
        _, original = self.installed(packet, "fixed_ground")
        preview = self.preview(packet, 3, objective="incremental_npv")
        models = self.models(preview)
        installed = original.spec.wiring.topology.strings
        self.assertEqual(len(installed), 64)
        self.assertEqual(models["Millrace"].spec.wiring.topology.strings, installed)
        self.assertEqual(models["DryBank"].spec.wiring.topology.strings, installed[:56])
        self.assertEqual({item.spec.intent.export_limit_kw for item in models.values()}, {272})
        self.assertEqual({item.inverter_id for item in models["TwinLift"].inverters}, {"SkidA", "SkidB"})
        twin = models["TwinLift"].spec.wiring.topology.strings
        self.assertEqual(twin[:32], installed[:32])
        self.assertEqual([(run.string_id, run.inverter_id, run.mppt) for run in twin[32:]],
                         [(f"R{number:02}", "SkidB", (number - 33) // 4 + 1) for number in range(33, 65)])
        result = self.execute(preview, {"Millrace": (7, 1), "TwinLift": (8, 1), "DryBank": (6, 1)})
        self.assert_investment(result, "MXN", {"Millrace": 0, "TwinLift": _incremental_minor(1, 368500, 4350),
                                               "DryBank": _incremental_minor(-1, 21500, 310)})

    def test_disconnected_row_service_credit_reverses_incremental_npv(self):
        case = prose.pump_reconstruction(service_credit=True)
        self.assertNotIn(b"reference_option", case.files["Changes.csv"])
        packet = self.authorized(case)
        for field, expected in (("incremental_cost", 0), ("incremental_opex", -450)):
            amounts = {item["model_column"]: item["normalized"] for item in _facts(packet, field)
                       if item["source_id"] == "Changes.csv"}
            self.assertEqual(amounts["candidate=Millrace"], 0)
            self.assertEqual(amounts["candidate=DryBank"], expected)
        preview = self.preview(packet, 3, objective="incremental_npv")
        result = self.execute(preview, {"Millrace": (7, 1), "TwinLift": (8, 1), "DryBank": (6.875, 1)})
        self.assertLess(_energy(result)["DryBank"], _energy(result)["Millrace"])
        self.assertLess(_incremental_minor(-0.125, 0, 0), 0)
        credit_case = _incremental_minor(-0.125, 0, -450)
        self.assertEqual(credit_case, 315765)
        self.assert_investment(result, "MXN", {"Millrace": 0, "TwinLift": _incremental_minor(1, 368500, 4350),
                                               "DryBank": credit_case})
        self.assertEqual(result["outcome"]["selected_id"], "DryBank")

    def test_new_ground_unlimited_rows_pitch_and_tilt_are_independent(self):
        case = prose.textile_layout()
        packet = self.authorized(case)
        site = self.operations.workspace.inspect(evidence_id=packet["evidence_id"]).site()
        self.assertEqual((site.site, site.latitude, site.longitude, site.offset),
                         (case.works.site, case.works.latitude, case.works.longitude, -420))
        preview = self.preview(packet, 3)
        models = self.models(preview)
        for name, model in models.items():
            field = _geometry(model, "Loom")
            self.assertEqual(model.spec.intent.module_count, 10 * 2 * 54)
            self.assertEqual((field["rows"], field["columns"]), (2, 54))
            self.assertEqual(field["pitch_m"], 7.8 if name == "Aisle" else 7.5)
            self.assertEqual(field["tilt_deg"], 16 if name == "Linen" else 24)
            self.assertEqual(model.spec.wiring.topology.strings, models["Shuttle"].spec.wiring.topology.strings)
        result = self.execute(preview, {"Shuttle": (7, 1), "Aisle": (8, 1), "Linen": (6, 1)})
        self.assertEqual(result["outcome"]["selected_id"], "Aisle")

    def acquire_silo(self, case):
        baseline = self.authorized(case, folder="Acquisition")
        acquisition, _ = self.installed(baseline, "fixed_ground")
        retained, = acquisition["candidate_ids"]
        acquired = self.execute(acquisition, {retained: (7, 1)})
        parent = self.operations.workspace.parent(acquired["run_id"])
        self.assertTrue(parent.observed_loss("IL_Pmax").observed_zero)
        return parent

    def test_verified_zero_allocation_memo_and_cold_voltage_exclusion(self):
        parent = self.acquire_silo(prose.silo_baseline())
        case = prose.silo_revision()
        without = case._replace(files={key: value for key, value in case.files.items() if key != "RevisionBasis.txt"})
        refused = self.comparison(self.authorized(without), 2, baseline_run_id=parent.run_id)
        self.assertEqual(refused["status"], "blocked")
        self.assertIn("baseline_loss_not_observed", refused["remedy"])
        self.assertNotIn("plan_sha256", refused)
        self.assertEqual(len(self.engine.starts), 1)

        packet = self.authorized(case)
        self.assertEqual({item["normalized"] for item in _facts(packet, "cell_max_temperature")}, {65})
        self.assert_silo_revision(packet, parent, limit=1000, expected_voc=20 * (45 - 0.135 * (-15 - 25)))

    def test_cold_only_signed_banner_excludes_by_each_voltage_bound(self):
        diode_voc = _diode_string_voc(-15)
        for method, coefficient, limit in (("muVocSpec", -135, 1000), ("single diode", -92, 975)):
            with self.subTest(method=method):
                self.new_desk()
                baseline = prose.silo_baseline(cold_only=True)
                revision = prose.silo_revision(cold_only=True)
                if method == "single diode":
                    change = ("KernelSP.PAN", "muVocSpec=-135.0", f"muVocSpec={coefficient}.0")
                    baseline = baseline.amend(*change)
                    revision = revision.amend(*change).amend("Sifter20.OND", "VAbsMax=1000", f"VAbsMax={limit}")
                linear_voc = 20 * (45 + coefficient / 1000 * (-15 - 25))
                self.assertEqual(linear_voc > limit, method == "muVocSpec")
                self.assertEqual(diode_voc > limit, method == "single diode")
                parent = self.acquire_silo(baseline)
                packet = self.authorized(revision)
                owner, = _facts(packet, "authorization")
                self.assertEqual(owner["revision"], "R")
                self.assertIn("2026-02-19", owner["locator"])
                self.assertIn("2026-02-20", owner["locator"])
                self.assertFalse(_facts(packet, "cell_max_temperature"))
                self.assert_silo_revision(packet, parent, limit=limit, expected_voc=max(linear_voc, diode_voc))

    def assert_silo_revision(self, packet, parent, *, limit, expected_voc):
        basis, = _facts(packet, "zero_loss_comparison_basis")
        self.assertEqual(basis["source_id"], "RevisionBasis.txt")
        self.assertEqual({fact["source_id"] for fact in _facts(packet, "site")}, {"Logger.txt"})
        temperatures = _facts(packet, "cell_min_temperature")
        self.assertEqual({(item["source_id"], item["normalized"]) for item in temperatures}, {("Fieldbook.txt", -15)})
        preview = self.preview(packet, 2, baseline_run_id=parent.run_id)
        self.assertEqual(preview["parent_charges"], 1)
        plan = self.operations.workspace.plan(preview["plan_sha256"])
        self.assertEqual(plan.policy.zero_loss_comparison_basis.authority_id, basis["fact_id"])
        models = self.models(preview)
        self.assertEqual({name for name, model in models.items() if model.feasible}, {"Husk", "Bran"})
        excluded = models["Sieve"]
        self.assertTrue(excluded.holds.prohibits("launch"))
        self.assertIsInstance(next(item.plan for item in plan.candidates if item.candidate_id == "Sieve"), domain.ModelPlan)
        self.assert_cold_exclusion(excluded, temperatures, preview["message"], limit, expected_voc)
        result = self.execute(preview, {"Husk": (7, 1), "Bran": (8, 1)})
        self.assertEqual(result["outcome"]["selected_id"], "Bran")
        self.assertCountEqual(_energy(result), ("Husk", "Bran"))
        self.assertNotIn(excluded.model_id, self.engine.dispatched)
        self.assertEqual(result["budget_used"], 3)

    def assert_cold_exclusion(self, excluded, temperatures, message, limit, expected_voc):
        self.assertEqual({device.model for device in excluded.inverters}, {"Sifter20"})
        self.assertEqual({run.module_count for run in excluded.spec.wiring.topology.strings}, {20})
        self.assertGreater(expected_voc, limit)
        hard = [finding for finding in excluded.findings if finding.status == "hard_infeasible"]
        self.assertTrue(hard)
        cited = {identity for finding in hard for identity in finding.evidence_ids}
        self.assertTrue(cited.intersection(item["fact_id"] for item in temperatures))
        self.assertIn("Sieve: hard_infeasible", message)
        for detail in (message, " ".join(finding.detail for finding in hard)):
            self.assertRegex(detail, r"(?i)\bVoc\b")
            self.assertRegex(detail, r"\b20\b")
            self.assertRegex(detail, r"-15(?:\.0+)?\s*(?:deg|°)?C")
            voltages = [float(value) for value in re.findall(r"\b(\d+(?:\.\d+)?)\s*V\b", detail)]
            self.assertIn(limit, voltages)
            self.assertTrue(any(abs(value - expected_voc) < 0.00001 for value in voltages), detail)

    def assert_roof_routes(self, packet, areas):
        evidence = self.operations.workspace.inspect(evidence_id=packet["evidence_id"])
        expected = {("Elm", "Cab7", "1", "1"): 78, ("Yew", "Cab7", "2", "1"): 83, ("Ash", "Cab7", "3", "1"): 69}
        for option, area in {None: 4, **areas}.items():
            _, runs = evidence.register(option is None, candidate_id=option)
            self.assertEqual({run.endpoint: run.conductor.length_m for run in runs}, expected)
            self.assertEqual({(run.conductor.metal, run.conductor.area_mm2) for run in runs}, {("Cu", area)})

    def test_two_face_copper_retrofit_without_investment_quote(self):
        packet = self.authorized(prose.glass_conductors())
        self.assert_roof_routes(packet, {"Wick": 4, "Braid": 10})
        _, original = self.installed(packet, "ci_roof")
        preview = self.preview(packet, 2)
        models = self.models(preview)
        losses = {}
        for name, model in models.items():
            self.assertEqual(model.spec.wiring.topology.strings, original.spec.wiring.topology.strings)
            self.assertEqual({run.plane_id for run in model.spec.wiring.topology.strings}, {"S1", "S2"})
            losses[name], = [loss.fraction for loss in model.losses if loss.kind == "dc_wiring"]
        self.assertGreater(losses["Wick"], losses["Braid"])
        self.assertGreater(losses["Braid"], 0)
        result = self.execute(preview, {"Wick": (7, 1), "Braid": (7.125, 1)})
        self.assertEqual(result["outcome"]["selected_id"], "Braid")
        self.assertIn("compare", result["permitted_uses"])
        self.assertNotIn("quote", result["permitted_uses"])
        self.assertFalse(result["settlement"])
        for reply in (preview, result):
            gaps = [hold for hold in reply["holds"] if hold["code"] == "commercial_gap"]
            self.assertTrue(any(hold["subject"] == "Braid" or "Rewire.csv" in hold["remedy"] for hold in gaps))
            self.assertTrue(all(hold["prohibited_uses"] == ["quote"] for hold in gaps))

    def assert_study_only(self, reply):
        required = {"recommendation_restricted", "construction_restricted", "quotation_restricted", "sensitivity_only"}
        self.assertLessEqual(required, {hold["code"] for hold in reply["holds"]})
        forbidden = {use for hold in reply["holds"] for use in hold["prohibited_uses"]}
        self.assertEqual(forbidden, {"recommend", "construct", "quote"})
        self.assertIsNone(reply.get("selected_id"))
        self.assertIsNone(reply.get("outcome", {}).get("selected_id"))
        if "quantities" in reply:
            self.assertEqual(reply["permitted_uses"], ["compare"])
            self.assertEqual(_energy(reply), {"Skiff": 8759 * 7 - 1, "Flake": 8759 * 8 - 1})

    def test_section_sensitivity_preserves_restrictions_and_numbers_in_zip_only_audit(self):
        packet = self.authorized(prose.cold_store())
        permits = _facts(packet, "study_only_authority")
        self.assertIn(("SectionSurvey.txt", "S1"), {(item["source_id"], item["applicability"]) for item in permits})
        preview = self.preview(packet, 2)
        self.assert_study_only(preview)
        models = self.models(preview)
        for name, model in models.items():
            self.assertEqual({plane.plane_id: (plane.tilt_deg, plane.azimuth_deg) for plane in model.spec.planes},
                             {"S1": (15 if name == "Flake" else 11, -90), "S2": (13, 90)})
            self.assertEqual(model.spec.wiring.topology.strings, models["Skiff"].spec.wiring.topology.strings)
        result = self.execute(preview, {"Skiff": (7, 1), "Flake": (8, 1)}, mcp_first=True)
        self.assertEqual(result["outcome"]["type"], "Withheld")
        self.assert_study_only(result)
        study, _ = self.operations.workspace.study(study_id=result["study_id"])
        for binding in study.adjudication.receipts:
            holds = binding.receipt.holds
            self.assertTrue(all(holds.prohibits(use) for use in ("recommend", "construct", "quote")))
            self.assertFalse(holds.prohibits("compare"))
        exported = self.both("export", study_id=result["study_id"], destination="Analysis.zip")
        self.assertEqual(exported["status"], "ok", exported.get("remedy"))
        self.assert_study_only(exported)
        self.assertEqual(exported["quantities"], result["quantities"])
        self.assertEqual(len(self.engine.starts), 2)
        archive = (self.root / exported["artifact"]).read_bytes()
        self.new_desk()
        (self.root / "Only.zip").write_bytes(archive)
        self.assertEqual([item.name for item in self.root.iterdir()], ["Only.zip"])
        audit = self.both("verify", artifact="Only.zip", mode="audit")
        self.assertEqual(audit["outcome"]["type"], "Withheld")
        self.assert_study_only(audit)
        for key in ("study_id", "scope", "authority_id", "run_ids", "quantities", "holds", "outcome"):
            self.assertEqual(audit[key], result[key])
        self.assertEqual(self.engine.starts, [])

    def test_delivered_roof_inverter_replacement_loses_on_npv_not_energy(self):
        packet = self.authorized(prose.press_replacement())
        self.assert_roof_routes(packet, {"Chase": 4, "Folio": 4})
        _, original = self.installed(packet, "ci_roof")
        preview = self.preview(packet, 2, objective="incremental_npv")
        for name, model in self.models(preview).items():
            self.assertEqual(model.spec.wiring.topology.strings, original.spec.wiring.topology.strings)
            self.assertEqual([device.model for device in model.inverters], ["Quoin20" if name == "Chase" else "Leading20"])
        result = self.execute(preview, {"Chase": (7, 1), "Folio": (8, 1)})
        self.assertGreater(_energy(result)["Folio"], _energy(result)["Chase"])
        self.assert_investment(result, "GBP", {"Chase": 0, "Folio": _incremental_minor(1, 14280, 145)})
        self.assertEqual(result["outcome"]["selected_id"], "Chase")

    def certified(self, case, budget):
        packet = self.authorized(case, folder=case.works.project)
        facts = [fact for fact in packet["facts"] if fact["source_id"] == "UncertaintyNote.txt"]
        self.assertFalse({item["field"] for item in facts} & {"authorization", "candidate", "equipment"})
        tolerance, = [item for item in facts if item["field"] == "absolute_tolerance"]
        self.assertEqual((tolerance["normalized"], tolerance["condition"], tolerance["scope"], tolerance["model_column"],
                          tolerance["applicability"]), (2.5, "approved", "project", "project", case.works.project))
        self.assertEqual([item["normalized"] for item in _facts(packet, "start_limit")], [budget])
        return packet

    def test_split_study_independent_certificate_inclusive_boundary(self):
        for position, gap in (("below", 2.499), ("exact", 2.5), ("above", 2.501)):
            with self.subTest(position=position):
                self.new_desk()
                packet = self.certified(prose.split_study(), 2)
                preview = self.preview(packet, 2)
                result = self.execute(preview, {"Glaze": (7, gap), "Marl": (7, 0)})
                self.assertEqual(result["uncertainty"], 2.5)
                energies = _energy(result)
                self.assertAlmostEqual(energies["Marl"] - energies["Glaze"], gap, places=8)
                outcome = result["outcome"]
                if position == "above":
                    self.assertEqual(outcome["type"], "Recommended")
                    self.assertEqual(outcome["selected_id"], "Marl")
                    self.assertEqual(outcome["margin"], gap)
                else:
                    self.assertEqual(outcome["type"], "Tie")
                    self.assertCountEqual(outcome["candidate_ids"], ["Glaze", "Marl"])
                    self.assertEqual(outcome["uncertainty"], 2.5)
                    self.assertNotIn("selected_id", outcome)

    def test_split_study_cannot_spend_the_other_scopes_allowance(self):
        first = self.certified(prose.split_study(first_stage=True), 1)
        second = self.certified(prose.split_study(), 2)
        self.assertNotEqual(first["scope"], second["scope"])
        self.assertNotEqual(first["policy_id"], second["policy_id"])
        self.assertEqual(set(first["candidate_ids"]) & set(second["candidate_ids"]), set())
        foreign = self.comparison(dict(first, authority_id=second["authority_id"]), 1)
        self.assertEqual(foreign["status"], "blocked")
        self.assertNotIn("plan_sha256", foreign)
        refused = self.comparison(first, 2)
        self.assertEqual(refused["status"], "blocked")
        self.assertNotIn("plan_sha256", refused)
        preview = self.preview(first, 1)
        self.assertEqual(len([model for model in self.models(preview).values() if model.feasible]), 2)
        result = self.execute(preview, {"Kiln": (8, 0), "Slip": (7, 0)})
        self.assertEqual(result["remaining_budget"], 0)
        self.assertEqual(result["outcome"]["type"], "Withheld")
        self.assertIn("budget_exhausted", result["outcome"]["required_evidence"])
        self.assertNotIn("selected_id", result["outcome"])

    def assert_review(self, answer, *, corrected):
        self.assertNotIn("plan_sha256", answer)
        self.assertIsNone(answer.get("outcome", {}).get("selected_id"))
        self.assertEqual((answer["required_starts"], answer["budget_used"], answer["remaining_budget"]), (0, 0, 0))
        self.assertFalse(answer["permitted_uses"])
        codes = {hold["code"] for hold in answer["holds"]}
        self.assertEqual(codes, {"commercial_gap"} if corrected else {"grid_authority", "commercial_gap"})
        gaps = [hold for hold in answer["holds"] if hold["code"] == "commercial_gap"]
        self.assertEqual({hold["subject"] for hold in gaps}, {"Axle"})
        remedy = " ".join(hold["remedy"] for hold in gaps)
        self.assertIn("Quotation.csv", remedy)
        self.assertRegex(remedy, r"line:3:column:\d+")
        self.assertNotIn("line:2:", remedy)
        self.assertRegex(remedy, r"(?i)quote|price|cost")
        self.assertEqual([item["conflict_code"] for item in answer["conflicts"]], [] if corrected else ["grid_authority"])
        limits = _facts(answer, "export_limit")
        controllers = _facts(answer, "controller_limit")
        self.assertEqual([item["normalized"] for item in _facts(answer, "approved_capacity")], [105])
        self.assertEqual([item["normalized"] for item in limits], [73 if corrected else 68])
        self.assertEqual([item["normalized"] for item in controllers], [73, 73])
        self.assertEqual({item["source_id"] for item in controllers}, {"Readback.txt"})
        self.assertEqual(limits[0]["source_id"], "Connection.txt")
        if not corrected:
            conflict, = answer["conflicts"]
            self.assertCountEqual(conflict["candidate_ids"], [item["fact_id"] for item in limits + controllers])
            self.assertIn("RM27", conflict["remedy"])

    def test_zero_start_letter_substitution_clears_only_the_meter_dispute(self):
        original = prose.wheel_shop()
        replacement = prose.wheel_shop("substitute")
        self.assertEqual(original.files.keys(), replacement.files.keys())
        self.assertEqual([key for key in original.files if original.files[key] != replacement.files[key]],
                         ["Connection.txt"])
        for case, corrected in ((original, False), (replacement, True)):
            with self.subTest(corrected=corrected):
                packet = self.inspect(case)
                self.assertIn("commercial_gap", {hold["code"] for hold in packet["holds"]}, packet.get("remedy"))
                self.assertCountEqual(packet["candidate_ids"], case.options)
                self.assert_review(packet, corrected=corrected)
                answer = self.comparison(packet, 0)
                self.assertEqual(answer["outcome"]["type"], "Withheld")
                self.assert_review(answer, corrected=corrected)
        self.assertEqual((self.engine.conversions, self.engine.starts), (0, []))

    def test_foreign_correction_cannot_displace_the_commissioned_conflict(self):
        for mismatch in ("issuer", "scope"):
            with self.subTest(mismatch=mismatch):
                packet = self.inspect(prose.wheel_shop(mismatch))
                self.assertNotIn("plan_sha256", packet)
                self.assertIn("grid_authority", {item["conflict_code"] for item in packet["conflicts"]}, packet.get("remedy"))
                self.assertIn("Amendment.txt", packet["remedy"])
                self.assertIn(("Connection.txt", 68), {(item["source_id"], item["normalized"])
                                                       for item in _facts(packet, "export_limit")})
                review = self.comparison(packet, 0)
                self.assertIn("grid_authority", {item["conflict_code"] for item in review["conflicts"]})
                self.assertNotIn("plan_sha256", review)
        self.assertEqual((self.engine.conversions, self.engine.starts), (0, []))

    def test_unknown_safety_interlock_requires_the_exact_document_line(self):
        original = prose.cold_store()
        for name in ("Instructions.txt", "Fieldbook.txt", "Logger.txt"):
            with self.subTest(document=name):
                lines = original.files[name].decode().splitlines()
                position = next(index for index, line in enumerate(lines) if index > 1 and not line)
                lines.insert(position, "A refrigerant interlock shall trip both arrays if the purge damper stalls.")
                altered = original._replace(files={**original.files, name: ("\n".join(lines) + "\n").encode()})
                reply = self.inspect(altered)
                self.assertEqual(reply["status"], "blocked")
                self.assertNotIn("plan_sha256", reply)
                reasons = [reason for reason in reply["remedy"].split(";") if "interlock" in reason.lower()]
                self.assertTrue(any("unknown_material_clause" in reason and name in reason
                                    and f"line:{position + 1}:" in reason for reason in reasons), reply["remedy"])
        self.assertEqual((self.engine.conversions, self.engine.starts), (0, []))
