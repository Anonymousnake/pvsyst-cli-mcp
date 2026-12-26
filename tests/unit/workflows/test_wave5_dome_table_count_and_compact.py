"""Wave 5 (BLIND-023a & BLIND-023b): ground_dome table_count parity and dry-run response compaction."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pvsyst_auto.api import simulation as api
from pvsyst_auto.api.schemas import SingleDesignRequest
from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.modeling.scene import build_scene_from_ground, scene_summary
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.workflows.design_helpers import compact_design_response
from tests._fixtures import init_full_workspace
from tests.unit.core.test_bifacial_utility import UTILITY_MONO_PAN, UTILITY_OND
from tests.unit.core.test_synthesize import MET_TEXT, SITE_TEXT
from tests.unit.workflows.test_v090_ground_dome_asbuilt_and_azim import _CanopyCLI


class Wave5DomeTableCountAndCompactTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = init_full_workspace(Path(tmp.name))
        pan = (
            UTILITY_MONO_PAN.replace("440W", "235W")
            .replace("PNom=440", "PNom=235")
            .replace("Imp=10.45", "Imp=5.58")
            .replace("ISC=11.05", "ISC=6.1")
        )
        ond = (
            UTILITY_OND.replace("50kW", "250kW")
            .replace("PNomConv=50", "PNomConv=250\n    IDCMax=600")
            .replace("PMaxOUT=50", "PMaxOUT=250")
            .replace("NbMPPT=2", "NbMPPT=1")
        )
        for rel, data in (
            ("Sites/Geneva_MN90.SIT", SITE_TEXT),
            ("Meteo/Geneva_MN90_SYN.MET", MET_TEXT),
            ("ComposPV/PVmodules/Panel.PAN", pan),
            ("ComposPV/Inverters/Central.OND", ond),
        ):
            (self.ws / rel).write_text(data, encoding="utf-8")
        self.cli = _CanopyCLI(self.ws)
        self.store = VariantStore(self.ws, ComponentStore(self.ws))
        self.canopy_spec = dict(
            scope="ground_dome",
            purpose="as_built",
            new_project="Canopy.PRJ",
            year=2024,
            tilt=5.0,
            azimuth=-90.0,
            target_dc_kw=242.52,
            module={"file_name": "Panel.PAN"},
            inverter={"file_name": "Central.OND"},
            subarrays=[dict(n_mod_serie=12, n_string_ch=86, n_inv_mppt=1)],
            ground_layout=dict(
                model_mode="3d",
                dome_wiring="mixed",
                pitch_m=21.0,
                shed_count=3,
                module_rows=4,
                ground_clearance_m=5.11,
            ),
            weather=dict(mode="existing", sit_name="Geneva_MN90.SIT", met_name="Geneva_MN90_SYN.MET"),
        )

    def _run_api(self, spec: dict, *, dry_run: bool = True, verbose: bool = False) -> dict:
        req = SingleDesignRequest.model_validate(spec)
        with patch.object(api, "cli", return_value=self.cli), patch.object(api, "variant_store", return_value=self.store):
            return api.pvsyst_simulate_design(req, dry_run=dry_run, verbose=verbose)

    def test_ground_dome_table_count_consistent_across_scene_capacity_and_orientations(self) -> None:
        plain = self._run_api(self.canopy_spec, dry_run=True, verbose=False)
        deliv = self._run_api({**self.canopy_spec, "delivery_zip": "canopy.zip"}, dry_run=True, verbose=False)

        for label, res in (("no_delivery", plain), ("with_delivery", deliv)):
            with self.subTest(label=label):
                self.assertEqual(res["status"], "ready", res.get("issues"))
                self.assertEqual(res["scene_summary"]["table_count"], 6)
                self.assertEqual(res["scene_summary"]["total_modules"], 1032)
                ds = res["design_summary"]
                self.assertEqual(ds["resolved_layout"]["shed_count"], 3)
                self.assertEqual(len(ds["orientations"]), 2)
                self.assertEqual(
                    [(o["label"], o["azimuth_deg"], o["table_count"], o["wired_modules"]) for o in ds["orientations"]],
                    [("Dome_Front", -90.0, 3, 516), ("Dome_Back", 90.0, 3, 516)],
                )
                self.assertEqual(sum(o["table_count"] for o in ds["orientations"]), res["scene_summary"]["table_count"])
                self.assertEqual(sum(o["wired_modules"] for o in ds["orientations"]), res["scene_summary"]["total_modules"])
                self.assertEqual(
                    ds["dome"],
                    {"front_azimuth_deg": -90.0, "back_azimuth_deg": 90.0, "tilt_deg": 5.0, "dome_wiring": "mixed"},
                )

        self.assertEqual(deliv["capacity_summary"]["table_count"], 6)
        self.assertEqual(deliv["capacity_summary"]["module_count"], 1032)
        self.assertEqual(plain["scene_summary"]["scene_id"], deliv["scene_summary"]["scene_id"])

    def test_ground_dome_scene_id_sensitive_to_geometry_and_direct_scene_builder(self) -> None:
        base = self._run_api(self.canopy_spec)
        base_id = base["scene_summary"]["scene_id"]
        same = self._run_api(self.canopy_spec)
        self.assertEqual(same["scene_summary"]["scene_id"], base_id)

        variants = (
            ("pitch_m", {**self.canopy_spec, "ground_layout": {**self.canopy_spec["ground_layout"], "pitch_m": 24.0}}),
            ("azimuth", {**self.canopy_spec, "azimuth": 0.0}),
            ("top_spacing_m", {**self.canopy_spec, "ground_layout": {**self.canopy_spec["ground_layout"], "top_spacing_m": 0.4}}),
            (
                "shed_and_rows",
                {
                    **self.canopy_spec,
                    "ground_layout": {**self.canopy_spec["ground_layout"], "shed_count": 6, "module_rows": 2},
                },
            ),
        )
        for label, spec in variants:
            with self.subTest(change=label):
                res = self._run_api(spec)
                self.assertEqual(res["status"], "ready", res.get("issues"))
                self.assertNotEqual(res["scene_summary"]["scene_id"], base_id)
                if label == "shed_and_rows":
                    self.assertEqual(res["scene_summary"]["table_count"], 12)

        # Direct build_scene_from_ground checks: paired dome, aggregate dome, and table_count fallback
        paired = build_scene_from_ground(
            orientations=[
                {"orientation_id": 1, "tilt_deg": 5.0, "azimuth_deg": -90.0, "modules_assigned": 516},
                {"orientation_id": 2, "tilt_deg": 5.0, "azimuth_deg": 90.0, "modules_assigned": 516},
            ],
            multi_layout={"model_mode": "3d", "dome_wiring": "mixed", "pitch_m": 21.0, "shed_count": 3, "module_rows": 4},
        )
        self.assertEqual(scene_summary(paired)["table_count"], 6)
        self.assertEqual(paired.total_modules, 1032)
        for key, val in (("pitch_m", 24.0), ("shed_count", 4), ("module_rows", 2)):
            mutated = build_scene_from_ground(
                orientations=[
                    {"orientation_id": 1, "tilt_deg": 5.0, "azimuth_deg": -90.0, "modules_assigned": 516},
                    {"orientation_id": 2, "tilt_deg": 5.0, "azimuth_deg": 90.0, "modules_assigned": 516},
                ],
                multi_layout={
                    "model_mode": "3d", "dome_wiring": "mixed", "pitch_m": 21.0, "shed_count": 3, "module_rows": 4,
                    key: val,
                },
            )
            self.assertNotEqual(mutated.scene_id, paired.scene_id, key)

        aggregate = build_scene_from_ground(
            orientations=[{"orientation_id": 1, "tilt_deg": 5.0, "azimuth_deg": -90.0, "modules_assigned": 1032}],
            multi_layout={"model_mode": "3d", "dome_wiring": "mixed", "pitch_m": 21.0, "shed_count": 3, "module_rows": 4},
        )
        self.assertEqual(scene_summary(aggregate)["table_count"], 6)

        via_table_count = build_scene_from_ground(
            orientations=[
                {"orientation_id": 1, "tilt_deg": 5.0, "azimuth_deg": -90.0, "modules_assigned": 516, "table_count": 3},
                {"orientation_id": 2, "tilt_deg": 5.0, "azimuth_deg": 90.0, "modules_assigned": 516, "table_count": 3},
            ],
        )
        self.assertEqual(scene_summary(via_table_count)["table_count"], 6)

    def test_ground_sheds_3d_table_count_not_collapsed_to_one(self) -> None:
        shed_spec = dict(
            scope="ground_sheds",
            new_project="Shed3D.PRJ",
            year=2024,
            tilt=20.0,
            azimuth=0.0,
            target_dc_kw=242.52,
            module={"file_name": "Panel.PAN"},
            inverter={"file_name": "Central.OND"},
            subarrays=[dict(n_mod_serie=12, n_string_ch=86, n_inv_mppt=1)],
            ground_layout=dict(model_mode="3d", pitch_m=10.0, shed_count=6, module_rows=4, module_columns=43),
            weather=dict(mode="existing", sit_name="Geneva_MN90.SIT", met_name="Geneva_MN90_SYN.MET"),
        )
        res = self._run_api(shed_spec)
        self.assertEqual(res["status"], "ready", res.get("issues"))
        self.assertEqual(res["scene_summary"]["table_count"], 6)
        self.assertEqual(res["design_summary"]["orientations"][0]["table_count"], 6)

    def test_dry_run_without_delivery_zip_is_compact_and_preserves_engineering_summaries(self) -> None:
        compact = self._run_api(self.canopy_spec, dry_run=True, verbose=False)
        full = self._run_api(self.canopy_spec, dry_run=True, verbose=True)

        compact_lines = len(json.dumps(compact, indent=2).splitlines())
        full_lines = len(json.dumps(full, indent=2).splitlines())
        self.assertLessEqual(compact_lines, 320, f"Expected <=320 lines, got {compact_lines}")
        self.assertGreater(full_lines, 650)

        # Bulky internals trimmed in compact mode, preserved in verbose mode
        self.assertNotIn("backend_plan", compact)
        self.assertIn("backend_plan", full)
        self.assertNotIn("loss_baseline_disclosure", compact)
        self.assertIn("loss_baseline_disclosure", full)
        self.assertNotIn("simulation", compact["preview"])
        self.assertIn("simulation", full["preview"])
        self.assertNotIn("native", compact["preview"])
        self.assertNotIn("envelope", compact["preview"])
        self.assertTrue(all(set(r.keys()) <= {"backend", "fidelity"} for r in compact["projection_reports"]))
        self.assertTrue(any("preserved" in r for r in full["projection_reports"]))
        self.assertNotIn("components", compact["design_evidence"])
        self.assertNotIn("electrical_checks", compact["design_evidence"])
        self.assertNotIn("modeled_geometry", compact["design_evidence"])
        self.assertNotIn("loss_provenance", compact["design_evidence"])
        self.assertEqual(compact["design_evidence"]["design_digest"], compact["design_digest"])
        self.assertIn("review_required", compact["design_evidence"])

        # Engineering summary fields preserved intact
        for key in (
            "status", "stage", "dry_run", "design_digest", "issues", "warnings",
            "design_summary", "scene_summary", "metrics", "utility_summary",
            "artifacts", "loss_provenance", "selected", "evidence_status",
        ):
            self.assertIn(key, compact, key)
        self.assertEqual(compact["design_summary"]["dome"]["front_azimuth_deg"], -90.0)
        self.assertEqual(compact["design_summary"]["dome"]["back_azimuth_deg"], 90.0)
        self.assertEqual(compact["design_summary"]["dome"]["dome_wiring"], "mixed")
        self.assertEqual(compact["loss_provenance"]["purpose"], "as_built")
