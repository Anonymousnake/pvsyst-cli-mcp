"""Native inverter-terminal limits are not injection limits or nameplate estimates."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.workflows._design_grid_limit import bound_limit, stage_limit, terminal_request
from pvsyst_auto.workflows.design import prepare_design_project
from tests._fixtures import init_full_workspace
from tests.unit.core.test_bifacial_utility import UTILITY_OND, UTILITY_PAN, _FakeUtilityCLI
from tests.unit.core.test_synthesize import MET_TEXT, SITE_TEXT


LIMIT = {"max_active_kw": 45.2, "source": "Signed plant continuous active-power schedule"}


class TerminalLimitTests(unittest.TestCase):
    def test_only_explicit_representable_limits_bind(self):
        self.assertIsNone(bound_limit({"native_inverter_envelope": LIMIT}))
        for invalid in (True, 0, -1, float("inf"), float("nan"), 45.21, "45.2"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                terminal_request(dict(LIMIT, max_active_kw=invalid))
        for invalid in (dict(LIMIT, source=" "), dict(LIMIT, quantity="apparent"), {"max_kva": 45.2}):
            with self.assertRaises(ValueError):
                terminal_request(invalid)
        evidence = {"inverter_limit": LIMIT, "inverter_terminal": terminal_request(LIMIT)}
        self.assertEqual(bound_limit(evidence)["requested"]["point"], "inverter")
        for changes in ({"inverter_limit": dict(LIMIT, source="Revised")}, {"inverter_limit": None},
                        {"inverter_terminal": None}, {"grid_export_limit": {}}):
            with self.assertRaises(ValueError):
                bound_limit({**evidence, **changes})

    def test_saved_fixed_and_ground_limit_and_conflicts(self):
        with TemporaryDirectory() as folder:
            workspace = init_full_workspace(Path(folder))
            for name, text in (("Sites/Geneva_MN90.SIT", SITE_TEXT), ("Meteo/Geneva_MN90_SYN.MET", MET_TEXT),
                               ("ComposPV/PVmodules/Bifi440.PAN", UTILITY_PAN), ("ComposPV/Inverters/Inv50.OND", UTILITY_OND)):
                (workspace / name).write_text(text, encoding="utf-8")
            store = VariantStore(workspace, ComponentStore(workspace))
            cli = _FakeUtilityCLI(workspace, year=1990, nominal_dc_kw=52.80)
            for scope, name in (("ground_sheds", "Ground.PRJ"), ("fixed_unshaded_grid", "Fixed.PRJ")):
                spec = dict(scope=scope, new_project=name, year=1990, sizing_mode="auto_from_components",
                            target_dc_kw=52.80, tilt=20.0, azimuth=0.0, inverter_limit=LIMIT,
                            module={"file_name": "Bifi440.PAN"}, inverter={"file_name": "Inv50.OND"},
                            weather={"mode": "existing", "sit_name": cli.site, "met_name": cli.met})
                result = prepare_design_project(cli, store, spec=spec, dry_run=False, verbose=True)
                self.assertIn(result["status"], ("prepared", "needs_review"), result["issues"])
                evidence = result["design_evidence"]["inverter_terminal"]
                saved = store.inspect_parameters(name, "VC0")
                self.assertEqual(saved["grid_limit"], {"mode": "constant", "limit_kw": 45.2,
                                                        "point": "inverter", "separate_loss": False})
                self.assertEqual(saved["power_controls"]["grid_limit"], evidence["applied"]["power_controls"])
                self.assertEqual(saved["power_controls"]["power_factor"]["mode"], "none")
                text = store._read(store._path(name, "VC0")).decode("utf-8")
                self.assertEqual(stage_limit(store, text, terminal_request(LIMIT)), text)
                for old, new in (("$01000000", "$05000000"), ("$01000000", "$01100000"),
                                 ("$01000000", "$03000000"), ("PLimGrid=45.2", "PLimGrid=44.9"),
                                 ("LimGrSeparLoss=False", "LimGrSeparLoss=True"), ("SystemType=Grid", "SystemType=Battery")):
                    self.assertIn(old, text)
                    with self.subTest(change=new), self.assertRaises(ValueError):
                        stage_limit(store, text.replace(old, new), terminal_request(LIMIT))
