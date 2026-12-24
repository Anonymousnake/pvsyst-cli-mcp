"""A selector candidate spans the roofs as one near-shading and electrical scene."""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pvsyst_auto.api.schemas_design import DesignOptionsRequest
from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.workflows.design_selector import _normalize_site, compare_design_options
from pvsyst_auto.workflows.house import run_house_task
from pvsyst_auto.workflows.revision import export_engineering_delivery, load_engineering_run
from tests._fixtures import init_workspace
from tests.unit.workflows.test_design_selector import (
    _base_spec, _DesignSelectorCli, _write_pan_and_ond, _write_site_and_met,
)


class RoofCli(_DesignSelectorCli):
    def run_simulation(self, project, variant, *, report_pdf=None, **kwargs):
        # The shared fake writes a report unconditionally; redirect it within the temporary workspace.
        result = super().run_simulation(project, variant, report_pdf=report_pdf or self.workspace / "mock.pdf", **kwargs)
        # GlobShd is irradiance, not electrical power, in a native house export.
        csv = kwargs["out_csv"]
        csv.write_text(csv.read_text(encoding="utf-8-sig").replace(
            ";kW;kW;W/m2;kW;kW;ratio", ";kW;kW;W/m2;W/m2;kW;ratio", 1), encoding="utf-8-sig")
        return result


def roofs():
    return {"planes": [
        {"name": "HighSouth", "length_m": 64, "width_m": 36, "eave_height_m": 12},
        {"name": "LowNorth", "roof_polygon": [[0, 36], [64, 36], [64, 72], [0, 72]],
         "eave_height_m": 4, "setback_m": 0.5},
    ], "setback_m": 1, "latitude_deg": 32}


class MultiPlaneSelectorTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = init_workspace(Path(tmp.name) / "PVsyst8.1_Data")
        _write_pan_and_ond(self.ws)
        _write_site_and_met(self.ws)
        self.cli = RoofCli(self.ws)
        self.store = VariantStore(self.ws, components=ComponentStore(self.ws))

    def compare(self, site, architectures, live=False):
        spec = _base_spec(site=site, architectures=architectures, include_density_variants=False)
        return compare_design_options(self.cli, self.store, spec=spec, dry_run=not live, confirm=live)

    def test_site_normalization(self):
        site = roofs()
        site["planes"][0]["origin_xy_m"] = [-2, -2]
        site["exclusion_zones"] = [[[2, 2], [6, 2], [6, 6], [2, 6]]]
        site["planes"][1]["exclusion_zones"] = [[[2, 40], [4, 40], [4, 42], [2, 42]]]
        ctx = _normalize_site(self.ws, site)
        self.assertEqual(ctx["site_area_m2"], 2 * 64 * 36 - 20)
        self.assertEqual((ctx["origin_xy"], ctx["bbox_width_m"], ctx["bbox_depth_m"]), ((-2, -2), 66, 74))
        self.assertFalse(ctx["is_rectangle"])
        ctx["planes"][0]["origin_xy_m"][0] = 123
        self.assertEqual(site["planes"][0]["origin_xy_m"], [-2, -2])
        for changes in ({"name": "lownorth"}, {"eave_height_m": 0}, {"origin_xy_m": [1]}):
            invalid = deepcopy(site)
            invalid["planes"][0].update(changes)
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                _normalize_site(self.ws, invalid)

    def test_unified_scene_in_dry_run_and_mocked_live(self):
        archs = ["roof_flat_tilted", "roof_flat_dome"]
        site = roofs()
        site["obstacles"] = [{"kind": "building", "name": "Neighbor", "origin_m": [74, 30, 0],
                              "length_m": 3, "width_m": 3, "height_m": 6}]
        for live in (False, True):
            with self.subTest(live=live), patch("pvsyst_auto.workflows.house.run_house_task", wraps=run_house_task) as run:
                result = self.compare(site, archs, live)
                self.assertIn(result["status"], ("completed", "needs_review") if live else ("ready",),
                              (result["issues"], result["rejected_candidates"]))
                self.assertEqual(result["site_summary"]["source_mode"], "planes")
                self.assertEqual(len(result["candidates"]), 2, result["rejected_candidates"])
                self.assertEqual(len(run.call_args_list), 2)
                for candidate, call in zip(result["candidates"], run.call_args_list):
                    self.assertEqual(candidate["plane_count"], 2)
                    self.assertTrue(candidate["multi_plane"])
                    planes = candidate["planes"]
                    self.assertEqual([(p["name"], p["eave_height_m"]) for p in planes],
                                     [("HighSouth", 12), ("LowNorth", 4)])
                    req = call.kwargs["request"]
                    meshes = {m["name"]: m for m in req["house"]["meshes"]}
                    tables = req["layout"]["tables"]
                    self.assertEqual([o["name"] for o in req["obstacles"]].count("Neighbor"), 1)
                    for plane in planes:
                        slab = meshes["RoofSlab_" + plane["name"]]
                        self.assertEqual(max(v[2] for v in slab["vertices"]), plane["eave_height_m"])
                        pt = [t for t in tables if t["name"].startswith(plane["name"] + "_")]
                        self.assertGreater(len(pt), 0)
                        self.assertEqual(len(pt), plane["table_count"])
                        self.assertTrue(all(t["roof_mesh"] in meshes for t in pt))
                        count = sum(t["module_rows"] * t["module_columns"] for t in pt)
                        self.assertEqual(plane["module_count"], count)
                        self.assertAlmostEqual(plane["installed_dc_kw"], count * 0.55)
                    self.assertEqual(candidate["module_count"], sum(p["module_count"] for p in planes))
                    self.assertAlmostEqual(candidate["installed_dc_kw"], sum(p["installed_dc_kw"] for p in planes))
        self.assertEqual(len(self.cli.simulated), 2)
        simulated_dc = {project: float(dc) for project, _, dc in self.cli.simulated}
        for c in result["candidates"]:
            self.assertAlmostEqual(simulated_dc[c["project"]], c["installed_dc_kw"], delta=0.051)

    def test_roof_handoff_keeps_only_declared_sources(self):
        sources = {"equipment": "Lab datasheets", "weather": "Synthetic reference year", "site": "Roof survey"}
        for prefix, declarations, missing in (
            ("Absent", {}, {"declarations"}),
            ("Partial", {"weather": sources["weather"]}, {"declarations.equipment", "declarations.site"}),
            ("Complete", sources, set()),
        ):
            with self.subTest(prefix=prefix):
                spec = DesignOptionsRequest(**_base_spec(
                    project_prefix=prefix, site={"site_dimensions_m": {"length_m": 45, "width_m": 30}},
                    architectures=["roof_flat_tilted"], include_density_variants=False,
                    financial={"discount_rate_pct": 6.0, "project_life_years": 25},
                    declarations=declarations or None,
                ))
                result = compare_design_options(self.cli, self.store, spec=spec.model_dump(exclude_none=True),
                                                dry_run=False, confirm=True)
                self.assertEqual(len(result["comparison_table"]), 1, result["rejected_candidates"])
                row = result["comparison_table"][0]
                name = Path(row["project"]).stem + "_house_task.json"
                record = load_engineering_run(self.store, name)
                handoff = record["input_handoff"]
                self.assertEqual(handoff["declarations"], declarations)
                self.assertEqual({item["field"] for item in handoff["missing_items"]
                                  if item["reason"] == "engineering_basis_not_supplied"}, missing)
                if missing:
                    self.assertEqual((row["sim_status"], handoff["status"]), ("needs_review", "needs_review"))
                if prefix == "Complete":
                    wrong_project = deepcopy(record)
                    wrong_project["input_handoff"]["project"] = "Other.PRJ"
                    (self.ws / "Results" / name).write_text(json.dumps(wrong_project), encoding="utf-8")
                    resumed = run_house_task(self.store, self.store.components, self.cli, request=record["request"],
                                             dry_run=False, confirm=True, resume=True)
                    self.assertEqual(resumed["status"], "blocked")
                    self.assertFalse(resumed["native_consumption_verified"])
                if prefix == "Absent":
                    record["runs"][-1]["native"]["csv"] = str(self.ws / "Results" / "other.csv")
                elif prefix == "Partial":
                    handoff["missing_items"] = []
                else:
                    self.assertTrue(handoff["review_items"])
                    handoff.update(review_items=[], status="ready")
                (self.ws / "Results" / name).write_text(json.dumps(record), encoding="utf-8")
                delivery = export_engineering_delivery(self.store, manifest_name=name, output_name="invalid.zip",
                                                       dry_run=False)
                self.assertEqual(delivery["status"], "blocked")
                self.assertFalse((self.ws / "Results" / "invalid.zip").exists())
                if prefix == "Absent":
                    resumed = run_house_task(self.store, self.store.components, self.cli, request=record["request"],
                                             dry_run=False, confirm=True, resume=True)
                    self.assertEqual(resumed["status"], "blocked")
                    self.assertFalse(resumed["native_consumption_verified"])

    def test_single_roof_regression(self):
        result = self.compare({"site_dimensions_m": {"length_m": 64, "width_m": 72}}, ["roof_flat_tilted"])
        self.assertEqual(result["status"], "ready", result["rejected_candidates"])
        self.assertNotIn("planes", result["candidates"][0])

    def test_ground_architectures_rejected_without_packing_bbox(self):
        with patch("pvsyst_auto.workflows.design_selector._pack_candidate") as pack:
            result = self.compare(roofs(), ["ground_sheds", "ground_tracker"])
        self.assertEqual(result["status"], "blocked")
        self.assertEqual([r["code"] for r in result["rejected_candidates"]], ["UNSUPPORTED_OPTION"] * 2)
        pack.assert_not_called()

    def test_slope_rejects_flat_mounts_per_candidate(self):
        site = roofs()
        for plane in site["planes"]:
            plane["roof_tilt_deg"] = 8
        result = self.compare(site, ["roof_flat_tilted", "roof_flat_dome", "roof_flush"])
        self.assertEqual(result["status"], "ready", (result["issues"], result["rejected_candidates"]))
        self.assertEqual([c["architecture"] for c in result["candidates"]], ["roof_flush"])
        self.assertEqual([r["code"] for r in result["rejected_candidates"]], ["UNSUPPORTED_OPTION"] * 2)
