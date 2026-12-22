"""Blind-handoff regressions: reconstruct only known wiring and distinguish archive formats."""
from __future__ import annotations

import asyncio
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from pvsyst_auto.api.context import create_mcp_server
from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.engineering.wiring_search import solve_wiring
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.workflows.engineering_delivery import build_delivery
from pvsyst_auto.workflows.revision import export_engineering_delivery
from tests._fixtures import init_full_workspace
from tests.unit.core.test_bifacial_utility import UTILITY_OND, UTILITY_PAN


ASSUMPTION = ("Single-MPPT inverter (NbMPPT=1, as_built): using OND total IDCMax as sole-MPPT operating "
              "current ceiling; per-MPPT short-circuit limit not independently declared — verify against inverter datasheet.")


class HandoffParityTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.ws = init_full_workspace(Path(temp.name))
        self.store = VariantStore(self.ws, ComponentStore(self.ws))

    def solve(self, ports=1, purpose="as_built", isc=None, idc=900, **ratings):
        # Synthetic PVP260kW-style central inverter: test the declared OND fields, not the filename.
        ond = UTILITY_OND.replace("Model=50kW", "Model=PVP260kW").replace("NbMPPT=2", f"NbMPPT={ports}")
        ond = ond.replace("PNomConv=50", f"PNomConv=260\n    IDCMax={idc}").replace("PMaxOUT=50", "PMaxOUT=260")
        if isc is not None:
            ond = ond.replace("VMppMin=", f"IscMaxMain={isc}\n    VMppMin=")
        (self.ws / "ComposPV/PVmodules/Mod.PAN").write_text(UTILITY_PAN, encoding="utf-8")
        (self.ws / "ComposPV/Inverters/PVP260kW.OND").write_text(ond, encoding="utf-8")
        wiring = dict(purpose=purpose, modules_per_string=16, string_count=38, inverter_count=1,
                      module_count=608, **ratings)
        return solve_wiring(self.store, pan_name="Mod.PAN", ond_name="PVP260kW.OND", target_dc_kw=None, wiring=wiring)

    def test_single_mppt_reconstructs_with_visible_assumption(self):
        for isc in (None, 1000):
            with self.subTest(isc=isc):
                answer = self.solve(isc=isc)
                self.assertEqual(answer["status"], "ready", answer["issues"])
                self.assertEqual(answer["recommended"]["module_count"], 608)
                self.assertEqual(answer["equipment"]["i_mppt"], 900)
                self.assertEqual(answer["equipment"]["isc_mppt"], isc or 900)
                self.assertIn(ASSUMPTION, answer["assumptions"])
                self.assertTrue(answer["requires_review"])

    def test_inference_never_masks_missing_or_conflicting_evidence(self):
        operating = {"mppt_max_operating_current_a": 600}
        explicit = {**operating, "mppt_max_short_circuit_current_a": 650, "rating_reference": "Manual page 17"}
        good = self.solve(**explicit)
        self.assertEqual(good["status"], "ready", good["issues"])
        self.assertEqual((good["equipment"]["i_mppt"], good["equipment"]["isc_mppt"]), (600, 650))
        self.assertNotIn(ASSUMPTION, good["assumptions"])
        for args in (dict(ports=2), dict(purpose="new_design"), dict(idc=0), operating,
                     {"rating_reference": "Manual page 17"}, {**explicit, "rating_reference": ""},
                     {**explicit, "mppt_max_short_circuit_current_a": 580}, {**explicit, "isc": 620}):
            with self.subTest(args=args):
                result = self.solve(**args)
                self.assertEqual(result["status"], "blocked", result)
                self.assertIsNone(result["recommended"])
                self.assertTrue(result["issues"])

    def test_published_schema_hints_and_default_wire_budget(self):
        server = create_mcp_server()
        tools = [t.model_dump(by_alias=True) for t in asyncio.run(server.list_tools())]
        self.assertEqual(len(tools), 24)
        self.assertLessEqual(len(json.dumps(tools, ensure_ascii=False).encode()), 55000)
        for model, field, tokens in (
            ("ExplicitSubarraySpec", "n_inv_mppt", ("Required", "n_inv_mppt or strings_per_mppt")),
            ("SingleDesignRequest", "year", ("Required", "1969..2068", "weather file")),
            ("RoofEvidence", "geometry_level", ("equivalent_rows", "plane_only", "finite_3d", "module_coordinates_and_strings")),
            ("HouseTaskRequest", "wiring_mode", ("whole-string", "NModSerie", "cross-table")),
            ("EconomicsFinancialConfig", "opex_escalation_pct", ("2.0", "0 for flat OPEX")),
        ):
            with self.subTest(model=model, field=field):
                resource, = asyncio.run(server.read_resource("pvsyst://schemas/" + model))
                hint = json.loads(resource.content)["definition"]["properties"][field]["description"]
                for token in tokens:
                    self.assertIn(token, hint)

    def test_packages_identify_replay_mode_in_actual_archive(self):
        files = {
            "Projects/Blind.PRJ": "PVObject_=pvProject\nEnd of PVObject pvProject\n",
            "Projects/Blind.VC0": "PVObject_=pvVCalcul\nEnd of PVObject pvVCalcul\n",
            "Sites/Blind.SIT": "fixture", "Meteo/Blind.MET": "fixture",
            "Results/Blind.csv": ("Project;Blind.PRJ\nSimulation variant;Blind.VC0\nGeographical Site;Blind.SIT\n"
                                  "Weather data;Blind.MET\ndate;E_Grid\n"), "Results/Blind.pdf": "%PDF-1.4\n",
        }
        for path, body in files.items():
            (self.ws / path).write_bytes(body.encode())
        saved = {"site": "Blind", "subarrays": []}
        task = dict(operation="engineering_run", status="completed", stage="completed", native_consumption_verified=True,
                    working_project="Blind.PRJ", working_variant="VC0", artifacts={"csv": "Blind.csv", "pdf": "Blind.pdf"},
                    working_files={Path(k).name: sha256(v.encode()).hexdigest() for k, v in files.items() if k.startswith("Projects/")},
                    input_handoff=dict(project="Blind.PRJ", variant="VC0", status="verified", declarations={},
                                       saved=saved, external_dependencies=[]))
        inline = build_delivery(self.store, result=task, spec={}, filename="inline.zip")
        self.assertIn(inline["status"], ("created", "partial"), inline["issues"])
        with ZipFile(self.ws / "Results/inline.zip") as archive:
            self.assertNotIn("replay.json", archive.namelist())
            manifest = json.loads(archive.read("manifest.json"))
            self.assertEqual(manifest["package_kind"], "greenfield_engineering_delivery")
            self.assertEqual(manifest["replay_mode"], "inspect_and_open_native_files")
            self.assertIs(manifest["replay_cli_supported"], False)
            self.assertIn("not a python -m pvsyst_auto.replay revision bundle", manifest["replay_note"])
            summary = json.loads(archive.read("engineering/summary.json"))
            self.assertEqual(summary["engineering_summary"]["replay_note"], manifest["replay_note"])
            self.assertIn("Projects/Blind.PRJ", archive.namelist())
        with patch("pvsyst_auto.workflows.revision.load_engineering_run", return_value=task), \
             patch("pvsyst_auto.workflows.revision.build_project_handoff", return_value={"status": "verified", "saved": saved}):
            revision = export_engineering_delivery(self.store, manifest_name="Blind_run.json", output_name="revision.zip", dry_run=False)
        self.assertEqual(revision["status"], "exported", revision["issues"])
        with ZipFile(self.ws / "Results/revision.zip") as archive:
            replay = json.loads(archive.read("replay.json"))
            self.assertEqual(replay["package_kind"], "revision_replay_delivery")
            self.assertIs(replay["replay_cli_supported"], True)
            self.assertIn("replay.json", replay["replay_note"])
            self.assertIn("python -m pvsyst_auto.replay", replay["replay_note"])
            self.assertIn(replay["replay_note"], archive.read("summary.md").decode())
