"""Resolved export facts, saved pvSystem readbacks and hourly observations."""
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.workflows._design_grid_limit import FIELD, bound_limit, observe_limit, resolve_limit, stage_limit, terminal_request
from pvsyst_auto.workflows._house_sources import resolve_house_design_sources
from pvsyst_auto.workflows._input_resolution import resolve_project_inputs
from pvsyst_auto.workflows.design import prepare_design_project, simulate_design
from pvsyst_auto.workflows.design_facts import resolve_design_facts
from pvsyst_auto.workflows.house import run_house_task
from tests._fixtures import init_full_workspace
from tests.unit.core.test_bifacial_utility import UTILITY_OND, UTILITY_PAN, _FakeUtilityCLI
from tests.unit.core.test_synthesize import MET_TEXT, SITE_TEXT
from tests.unit.workflows.test_roof_auto_layout import _seed_roof_workspace


TERMINAL_LIMIT = {"max_active_kw": 45.2, "source": "Signed plant continuous active-power schedule"}


def sources(text):
    return {"sources": [{"id": "approval", "kind": "grid_approval", "text": text}]}


def report_for(text):
    return resolve_design_facts(Path.cwd(), {"design_sources": sources(text)})[1]


class ExportAuthorityTests(unittest.TestCase):
    def test_only_explicit_representable_limits_bind(self):
        self.assertIsNone(bound_limit({"native_inverter_envelope": TERMINAL_LIMIT}))
        for invalid in (True, 0, -1, float("inf"), float("nan"), 45.21, "45.2"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                terminal_request(dict(TERMINAL_LIMIT, max_active_kw=invalid))
        for invalid in (dict(TERMINAL_LIMIT, source=" "), dict(TERMINAL_LIMIT, quantity="apparent"), {"max_kva": 45.2}):
            with self.assertRaises(ValueError):
                terminal_request(invalid)
        evidence = {"inverter_limit": TERMINAL_LIMIT, "inverter_terminal": terminal_request(TERMINAL_LIMIT)}
        self.assertEqual(bound_limit(evidence)["requested"]["point"], "inverter")
        for changes in ({"inverter_limit": dict(TERMINAL_LIMIT, source="Revised")}, {"inverter_limit": None},
                        {"inverter_terminal": None}, {"grid_export_limit": {}}):
            with self.assertRaises(ValueError):
                bound_limit({**evidence, **changes})

    def test_only_selected_explicit_authority(self):
        self.assertIsNone(resolve_limit(report_for("AC capacity: 100 kW")))
        self.assertIsNone(resolve_limit({"applied": {FIELD: 100}, "physical_effects": {FIELD: 100}}))
        report = report_for("Grid export limit: 100 kW")
        self.assertEqual(resolve_limit(report)["requested"]["limit_kw"], 100)
        self.assertEqual(resolve_limit(report)["requested"]["fact_id"], report["resolved"][FIELD])
        with self.assertRaises(ValueError):
            bound_limit({"grid_export_limit": resolve_limit(report)})
        for edits in ({"unit": "kVA"}, {"point": "inverter"}, {"quantity": "apparent"}, {"value": 99.99},
                      {"value": True}, {"value": float("nan")}, {"status": "assumption"}, {"status": "derived"}):
            changed = deepcopy(report)
            changed["facts"][0].update(edits)
            with self.subTest(edits=edits), self.assertRaises(ValueError):
                resolve_limit(changed)
        for text in ("Grid export limit: 100 kW\nGrid export limit: 90 kW", "Grid export limit: unknown",
                     "Grid approval capacity: 100 kW\nGrid export limit: 100 kW", "Grid export limit: 100 kVA"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                resolve_limit(report_for(text))
        for changed in ({"resolved": {}}, {"resolved": {FIELD: "missing"}}, {"facts": report["facts"] * 2},
                        {"issues": [{"field": FIELD}]}, {"group_briefs": [report]}):
            with self.assertRaises(ValueError):
                resolve_limit({**report, **changed})

    def test_authority_is_narrower_than_extraction_and_preserves_selection(self):
        for label in ("approved AC capacity", "Grid approval capacity", "并网容量", "核准交流容量", "接入容量", "并网批复容量"):
            with self.subTest(label=label):
                self.assertIsNone(resolve_limit(report_for(f"{label}: 50 kW")))
        report = report_for("grid_export_limit_kw: 50 kW")
        self.assertEqual(resolve_limit(report)["requested"]["limit_kw"], 50)
        for label in ("变压器容量上限", "interconnection limit", "ac grid limit", ""):
            report["facts"][0]["source"]["label"] = label
            with self.subTest(label=label), self.assertRaises(ValueError):
                resolve_limit(report)
        report["facts"][0]["source"]["label"] = "上网功率上限"
        self.assertEqual(resolve_limit(report)["requested"]["limit_kw"], 50)
        config = sources("Grid export limit: 40 kW")
        config["sources"].append({"id": "authorized", "kind": "grid_approval", "text": "Grid export limit: 50 kW"})
        config["select_sources"] = {FIELD: "authorized"}
        _, report = resolve_design_facts(Path.cwd(), {"design_sources": config})
        receipt = resolve_limit(report)["requested"]
        self.assertEqual((receipt["source_id"], receipt["fact_id"], receipt["limit_kw"]),
                         ("authorized", report["resolved"][FIELD], 50))
        report["conflicts"][0].pop("selected")
        with self.assertRaises(ValueError):
            resolve_limit(report)

    def test_explicit_injection_labels_reach_the_native_request(self):
        for label in ("Grid injection limit", "上网功率限制", "并网点上网功率上限", "上网功率上限"):
            with self.subTest(label=label):
                report = report_for(f"{label}: 50 kW")
                self.assertEqual(resolve_limit(report)["requested"]["limit_kw"], 50)

    def test_mixed_approval_order_cannot_choose_the_control(self):
        approval, limit = "Approved AC capacity: 50 kW", "Grid export limit: 50 kW"
        for lines in ((approval, limit), (limit, approval)):
            report = report_for("\n".join(lines))
            self.assertNotIn(FIELD, report["resolved"])
            self.assertEqual(report["issues"][0]["field"], FIELD)
            with self.assertRaises(ValueError):
                resolve_limit(report)
        config = sources(approval)
        config["sources"].append({"id": "injection", "kind": "grid_approval", "text": limit})
        for order in (config["sources"], list(reversed(config["sources"]))):
            for choice in (None, "approval", "injection"):
                options = {"sources": order, "select_sources": {FIELD: choice} if choice else {}}
                _, report = resolve_design_facts(Path.cwd(), {"design_sources": options})
                if choice != "injection":
                    self.assertNotIn(FIELD, report["resolved"])
                    with self.assertRaises(ValueError):
                        resolve_limit(report)
                else:
                    request = resolve_limit(report)["requested"]
                    self.assertEqual(request["source_id"], choice)
                    self.assertEqual(request["fact_id"], report["conflicts"][0]["selected"])

    def test_wrong_interval_units_and_hourly_excess(self):
        evidence = resolve_limit(report_for("Grid export limit: 100 kW"))
        start = datetime(1990, 1, 1)

        def check(unit, value, minutes=60):
            samples = [(["date", "E_Grid"], [start + timedelta(minutes=minutes * index), value]) for index in range(8760)]
            with patch("pvsyst_auto.workflows._design_grid_limit.result_units", return_value={"E_Grid": unit}), \
                    patch("pvsyst_auto.workflows._design_grid_limit.fingerprint", return_value="a" * 64), \
                    patch("pvsyst_auto.workflows._design_grid_limit.iter_result_csv", return_value=samples):
                observe_limit("output.csv", evidence)

        for unit, value in (("Wh", 100000), ("W", 100000), ("kWh", 100), ("kW", 100)):
            check(unit, value)
            self.assertEqual(evidence["observed"]["peak_kw"], 100)
        for args in (("kVA", 100), ("kWh", 25, 15), ("kW", float("inf")), ("kW", 100.01)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                check(*args)
        self.assertEqual(evidence["observed"]["exceeding_hours"], 8760)


class NativeExportTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.ws = init_full_workspace(Path(temporary.name))
        for name, text in (("Sites/Geneva_MN90.SIT", SITE_TEXT), ("Meteo/Geneva_MN90_SYN.MET", MET_TEXT),
                           ("ComposPV/PVmodules/Bifi440.PAN", UTILITY_PAN), ("ComposPV/Inverters/Inv50.OND", UTILITY_OND)):
            (self.ws / name).write_text(text, encoding="utf-8")
        self.store = VariantStore(self.ws, ComponentStore(self.ws))
        self.cli = _FakeUtilityCLI(self.ws, year=1990, nominal_dc_kw=52.80)

    def design(self, name, scope, **limits):
        return dict(scope=scope, new_project=name, year=1990, sizing_mode="auto_from_components", target_dc_kw=52.80,
                    tilt=20.0, azimuth=0.0, module={"file_name": "Bifi440.PAN"}, inverter={"file_name": "Inv50.OND"},
                    weather={"mode": "existing", "sit_name": self.cli.site, "met_name": self.cli.met}, **limits)

    def inputs(self, name, scope="ground_sheds", text="Grid export limit: 100 kW"):
        spec = self.design(name, scope, design_sources=sources(text))
        spec, report = resolve_project_inputs(self.store, spec)
        self.assertFalse(report["issues"], report["issues"])
        return dict(spec=spec, input_report=report, verbose=True)

    def test_saved_fixed_and_ground_limit_and_conflicts(self):
        for scope, name in (("ground_sheds", "Ground.PRJ"), ("fixed_unshaded_grid", "Fixed.PRJ")):
            spec = self.design(name, scope, inverter_limit=TERMINAL_LIMIT)
            result = prepare_design_project(self.cli, self.store, spec=spec, dry_run=False, verbose=True)
            self.assertIn(result["status"], ("prepared", "needs_review"), result["issues"])
            evidence = result["design_evidence"]["inverter_terminal"]
            saved = self.store.inspect_parameters(name, "VC0")
            self.assertEqual(saved["grid_limit"], {"mode": "constant", "limit_kw": 45.2,
                                                   "point": "inverter", "separate_loss": False})
            self.assertEqual(saved["power_controls"]["grid_limit"], evidence["applied"]["power_controls"])
            self.assertEqual(saved["power_controls"]["power_factor"]["mode"], "none")
            text = self.store._read(self.store._path(name, "VC0")).decode("utf-8")
            request = terminal_request(TERMINAL_LIMIT)
            self.assertEqual(stage_limit(self.store, text, request), text)
            for old, new in (("$01000000", "$05000000"), ("$01000000", "$01100000"),
                             ("$01000000", "$03000000"), ("PLimGrid=45.2", "PLimGrid=44.9"),
                             ("LimGrSeparLoss=False", "LimGrSeparLoss=True"), ("SystemType=Grid", "SystemType=Battery")):
                self.assertIn(old, text)
                with self.subTest(scope=scope, change=new), self.assertRaises(ValueError):
                    stage_limit(self.store, text.replace(old, new), request)

    def test_utility_and_fixed_prepare_and_execute(self):
        for scope, stem in (("ground_sheds", "Ground"), ("fixed_unshaded_grid", "Fixed")):
            for prepare, runner in ((True, prepare_design_project), (False, simulate_design)):
                name = stem + ("Prep" if prepare else "Run") + ".PRJ"
                with self.subTest(name=name):
                    inputs = self.inputs(name, scope)
                    preview = runner(self.cli, self.store, dry_run=True, **inputs)
                    self.assertNotIn("applied", preview["grid_export_limit"])
                    self.assertFalse((self.ws / "Projects" / name).exists())
                    result = runner(self.cli, self.store, dry_run=False, **inputs)
                    self.assertIn(result["status"], ("prepared" if prepare else "completed", "needs_review"), result["issues"])
                    evidence = result["grid_export_limit"]
                    self.assertEqual(evidence["requested"], preview["grid_export_limit"]["requested"])
                    saved = self.store.inspect_parameters(name, "VC0")
                    self.assertEqual(saved["grid_limit"]["limit_kw"], 100)
                    self.assertEqual(saved["power_controls"]["grid_limit"], evidence["applied"]["power_controls"])
                    self.assertTrue(evidence["applied"]["grid_limit"]["separate_loss"])
                    if prepare:
                        self.assertNotIn("observed", evidence)
                    else:
                        self.assertEqual(evidence["observed"]["rows"], 8760)
                        self.assertEqual(evidence["observed"]["exceeding_hours"], 0)

    def test_missing_projects_in_unrelated_root_does_not_authorize_repairs(self):
        inputs = self.inputs("Unrelated.PRJ")
        (self.ws / "Projects").rmdir()
        (self.ws / "DataMeas").rmdir()
        (self.ws / "unrelated.txt").write_text("not an empty project scaffold")
        before = set(self.ws.rglob("*"))
        result = prepare_design_project(self.cli, self.store, dry_run=False, **inputs)
        self.assertEqual(result["stage"], "workspace_init", result["issues"])
        self.assertEqual(set(self.ws.rglob("*")), before)

    def test_read_only_then_tamper_before_launch(self):
        (self.ws / "ComposPV/Gensets").rmdir()
        inputs = self.inputs("Tamper.PRJ")
        before = set(self.ws.rglob("*"))
        preview = simulate_design(self.cli, self.store, dry_run=True, **inputs)
        self.assertEqual(preview["status"], "ready", preview["issues"])
        self.assertEqual(set(self.ws.rglob("*")), before)
        original = self.store.create_project

        def tampered(project, prj, variants):
            self.assertIn("PLimGrid=100.0", variants["VC0"])
            return original(project, prj, {"VC0": variants["VC0"].replace("PLimGrid=100.0", "PLimGrid=90.0")})

        with patch.object(self.store, "create_project", side_effect=tampered):
            result = simulate_design(self.cli, self.store, dry_run=False, **inputs)
        self.assertIn(result["status"], ("failed", "blocked"))
        self.assertIn("grid limit", str(result["issues"]))
        self.assertFalse(self.cli.runs)
        self.assertTrue((self.ws / "ComposPV/Gensets").is_dir())

    def test_ac_approval_equal_to_nameplate_does_not_enable_control(self):
        self.assertIn("PNomConv=50\n", UTILITY_OND)
        inputs = self.inputs("Approval.PRJ", text="Approved AC capacity: 50 kW")
        preview = simulate_design(self.cli, self.store, dry_run=True, **inputs)
        self.assertEqual(preview["status"], "ready", preview["issues"])
        self.assertNotIn("grid_export_limit", preview)
        result = simulate_design(self.cli, self.store, dry_run=False, **inputs)
        self.assertIn(result["status"], ("completed", "needs_review"), result["issues"])
        self.assertNotIn("grid_export_limit", result["design_evidence"])
        saved = self.store.inspect_parameters("Approval.PRJ", "VC0")
        self.assertEqual(saved["grid_limit"]["mode"], "none")
        self.assertEqual(saved["power_controls"]["grid_limit"]["mode"], "none")

    def test_nominal_only_and_blocked_paths(self):
        inputs = self.inputs("Nominal.PRJ", text="AC capacity: 100 kW")
        result = prepare_design_project(self.cli, self.store, dry_run=False, **inputs)
        self.assertIn(result["status"], ("prepared", "needs_review"), result["issues"])
        self.assertEqual(self.store.inspect_parameters("Nominal.PRJ", "VC0")["grid_limit"]["mode"], "none")
        _, report = resolve_house_design_sources(self.store, {"design_sources": sources("Grid export limit: 100 kW")})
        self.assertTrue(any(issue["field"] == FIELD for issue in report["issues"]))
        for unsupported in ({"scope": "stand_alone"}, {"zones": [{}]}, {"variant_policy": "multiple"}):
            inputs = self.inputs("Blocked.PRJ")
            inputs["spec"].update(unsupported)
            result = simulate_design(self.cli, self.store, dry_run=False, **inputs)
            self.assertEqual(result["status"], "blocked")
            self.assertFalse((self.ws / "Projects/Blocked.PRJ").exists())

    def test_real_csv_excess_rejects_fake_native_success(self):
        result = simulate_design(self.cli, self.store, dry_run=False, **self.inputs("Excess.PRJ", text="Grid export limit: 1 kW"))
        self.assertEqual(result["status"], "failed", result["issues"])
        self.assertGreater(result["grid_export_limit"]["observed"]["exceeding_hours"], 0)
        self.assertFalse(result.get("native_consumption_verified"))

    def test_roof_confirm_only_scaffolds_before_new_project(self):
        workspace, components, store, cli = _seed_roof_workspace(self.ws / "roof")
        request = dict(site_name="RoofSite.SIT", met_name="RoofSite.MET", pan_name="RoofLab_450W.PAN",
                       ond_name="RoofInv_50kW.OND", new_project="Roof.PRJ", variant_name="Roof", year=2024,
                       auto_layout=dict(mode="roof_flat_tilted", tilt_deg=15.0, pitch_m=2.6, modules_per_string=12,
                                        roof=dict(length_m=32.0, width_m=22.0, eave_height_m=6.0, parapet_height_m=0.6)),
                       report_pdf=False)
        marker = workspace / "DataMeas"
        if marker.exists():
            marker.rmdir()
        for preview in (True, False):
            result = run_house_task(store, components, cli, request=request, dry_run=preview, confirm=False)
            self.assertIn(result["status"], ("ready", "confirmation_required"), result["issues"])
            self.assertFalse(marker.exists())
        with patch.object(store, "create_project", side_effect=ValueError("offline stop")) as create:
            run_house_task(store, components, cli, request=request, dry_run=False, confirm=True)
            create.assert_called_once()
        self.assertTrue(marker.is_dir())
