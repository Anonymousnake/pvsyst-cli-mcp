"""Gable workflow: common house frame, distinct strings and physical inverter accounting."""
from __future__ import annotations

import importlib.util
import math
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from pvsyst_auto.scene._roof_planes import slab_from_sheet, validate_house_topology
from pvsyst_auto.scene.roof_geometry import extract_mesh_roof_surface
from pvsyst_auto.workflows._roof_multiplane import plan_multiplane_roof_auto_layout
from pvsyst_auto.workflows.house_auto import (
    _bounded_trim_candidates, allocate_roof_subarrays, hydrate_house_auto_layout, verify_roof_circuit,
)
from tests.unit.workflows.test_roof_auto_layout import _seed_roof_workspace, _verify_native_scene_gate

MOD = dict(name="RL450", nom_power=450., width_m=1.134, length_m=1.722, depth_m=0.03)


def _fixture():
    # A Y ridge; first face normal points east, second west. Slopes are unequal.
    ridge = dict(axis="y", start_xy=[20., 3.], end_xy=[20., 33.], ridge_z_m=8., length_m=30.)
    planes = []
    for i, (x0, x1, z0, z1, az) in enumerate(((20, 34, 8, 4, -90), (0, 20, 4, 8, 90))):
        name = ["East", "West"][i]
        vertices = [[x0, 3, z0], [x1, 3, z1], [x1, 33, z1], [x0, 33, z0]]
        sheet = dict(name="RoofSurface_"+name, vertices=vertices, triangles=[[0, 1, 2], [0, 2, 3]])
        poly = [v[:2] for v in vertices]
        tilt = math.degrees(math.atan(4/(x1-x0)))
        roof = dict(roof_polygon=poly, eave_height_m=4., roof_tilt_deg=tilt, roof_azimuth_deg=az,
                    setback_m=.5, parapet_height_m=.24 if not i else 0., parapet_thickness_m=.2,
                    exclusion_zones=[[[25, 8], [29, 8], [29, 13], [25, 13]]] if not i else [])
        planes.append(dict(name=name, roof=roof, poly=poly, mesh=None, cap=32, tilt=tilt, az=az,
                           gable=True, gable_ridge=ridge, gable_surface_mesh=sheet,
                           gable_slab_mesh=slab_from_sheet(sheet, "RoofSlab_"+name)))
    return planes, (18.5, 18.)


def _plan(ws, exact=None, **cfg):
    return plan_multiplane_roof_auto_layout(
        workspace=ws, auto_layout=dict(mode="roof_flush", **cfg), module_geometry=MOD,
        modules_per_string=10, exact_modules_by_orient=exact)


def _subs(a, b):
    return [dict(subarray_id=i, orientation_id=i, n_string_ch=k, n_mod_serie=10)
            for i, k in enumerate((a, b), 1)]


def _allocate(subs, **kw):
    args = dict(pan_name="RL.PAN", ond_name="RL.OND", mod_wp=450., ond_ac_kw=24., nb_mppt=4, max_parallel=2)
    return allocate_roof_subarrays(subs, **{**args, **kw})


class GableWorkflowTests(unittest.TestCase):
    def test_frozen_contract_geometry_wiring_and_native_support(self):
        with tempfile.TemporaryDirectory() as td:
            ws, comp, store, _ = _seed_roof_workspace(Path(td).resolve())
            with patch("pvsyst_auto.workflows._roof_multiplane.prepare_planes", return_value=_fixture()):
                p = _plan(ws, {1: 40, 2: 20})
            info, tables = p["summary"], p["layout"]["tables"]
            self.assertTrue(info["gable"])
            self.assertEqual(info["gable_ridge"]["ridge_z_m"], 8)
            self.assertEqual([r["modules"] for r in info["planes"]], [40, 20])
            self.assertEqual([o["azimuth_deg"] for o in p["orientations"]], [-90., 90.])
            self.assertEqual([s["n_string_ch"] for s in p["subarrays"]], [4, 2])
            meshes = {m["name"]: m for m in p["house"]["meshes"]}
            self.assertEqual(set(meshes), {"RoofSurface_East", "RoofSurface_West", "RoofSlab_East", "RoofSlab_West"})
            endpoints = [{tuple(v) for v in meshes[k]["vertices"] if v[2] == 8}
                         for k in ("RoofSurface_East", "RoofSurface_West")]
            self.assertEqual(endpoints[0], endpoints[1])
            self.assertEqual(len(endpoints[0]), 2)
            validate_house_topology(p["house"], tables, p["obstacles"])
            self.assertEqual(info["parapet_wall_count"], 4)
            for w in p["obstacles"]:
                self.assertEqual((w["height_m"], w["thickness_m"]), (.24, .2))
            for t in tables:
                oid = t["orientation_id"]
                self.assertEqual(t["roof_mesh"], ["RoofSurface_East", "RoofSurface_West"][oid-1])
                ctx = extract_mesh_roof_surface([meshes[t["roof_mesh"]]])
                rot = p["orientations"][0]["azimuth_deg"]-p["orientations"][oid-1]["azimuth_deg"]
                self.assertAlmostEqual((ctx["rotation_deg"]-rot+180) % 360-180, 0, places=5)
            owners = {t["name"]: t["orientation_id"] for t in tables}
            ids = Counter()
            for t in p["string_layout"]["tables"]:
                self.assertEqual(t["subarray_id"], owners[t["name"]])
                for c in t["cells"]:
                    ids[c["global_string"]] += 1
                    self.assertEqual(t["subarray_id"], 1 if c["global_string"] <= 4 else 2)
            self.assertEqual(ids, {i: 10 for i in range(1, 7)})
            p["subarrays"] = _allocate(p["subarrays"], ond_ac_kw=50., pan_name="RoofLab_450W.PAN", ond_name="RoofInv_50kW.OND")
            _verify_native_scene_gate(ws, comp, store, {}, p)

    def test_oblique_shared_frame_and_exclusion(self):
        from pvsyst_auto.scene.roof_geometry import rotate_xy
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ws, comp, store, _ = _seed_roof_workspace(Path(tmp.name).resolve())
        planes, pivot = _fixture()

        def rotate(point):
            return [*rotate_xy(*point[:2], 31), *point[2:]]
        for p in planes:
            p["az"] = (p["az"]-31+180) % 360-180
            p["poly"] = [rotate(v) for v in p["poly"]]
            p["roof"].update(roof_polygon=p["poly"], roof_azimuth_deg=p["az"])
            p["roof"]["exclusion_zones"] = [[rotate(v) for v in ring] for ring in p["roof"]["exclusion_zones"]]
            for key in ("gable_surface_mesh", "gable_slab_mesh"):
                p[key]["vertices"] = [rotate(v) for v in p[key]["vertices"]]
            p["gable_ridge"] = {**p["gable_ridge"], "axis": "angled",
                                "start_xy": rotate(p["gable_ridge"]["start_xy"]),
                                "end_xy": rotate(p["gable_ridge"]["end_xy"])}
        with patch("pvsyst_auto.workflows._roof_multiplane.prepare_planes", return_value=(planes, rotate(pivot))):
            p = _plan(ws, {1: 40, 2: 20})
            self.assertEqual([o["azimuth_deg"] for o in p["orientations"]], [-121., 59.])
            self.assertEqual(p["coordinate_transform"]["rot_delta_deg"], -121.)
            p["subarrays"] = _allocate(p["subarrays"], ond_ac_kw=50.,
                                       pan_name="RoofLab_450W.PAN", ond_name="RoofInv_50kW.OND")
            _verify_native_scene_gate(ws, comp, store, {}, p)
            # Entire second face is now excluded: spare first-face slots cannot satisfy its exact target.
            planes[1]["roof"]["exclusion_zones"] = [planes[1]["poly"]]
            with self.assertRaises(ValueError):
                _plan(ws, {1: 40, 2: 20})

    def test_surfaces_with_ridge_gap_are_not_authored(self):
        planes, pivot = _fixture()
        for v in planes[1]["gable_surface_mesh"]["vertices"]:
            v[2] += .02
        with tempfile.TemporaryDirectory() as td, patch(
            "pvsyst_auto.workflows._roof_multiplane.prepare_planes", return_value=(planes, pivot)
        ), self.assertRaisesRegex(ValueError, "same elevation"):
            _plan(Path(td).resolve(), {1: 40, 2: 20})

    def test_target_and_invalid_exact(self):
        with tempfile.TemporaryDirectory() as td, patch(
            "pvsyst_auto.workflows._roof_multiplane.prepare_planes", return_value=_fixture()
        ):
            ws = Path(td).resolve()
            p = _plan(ws, target_dc_kw=27.)
            self.assertEqual(p["summary"]["installed_dc_kw"], 27.)
            for exact in ({1: 20}, {1: 20, 2: 0}, {1: 1, 2: 20}, {1: 20, 2: 10000}):
                with self.subTest(exact=exact), self.assertRaises(ValueError):
                    _plan(ws, exact)

    @unittest.skipUnless(importlib.util.find_spec("pvsyst_auto.scene._roof_gable"), "Dot-1 geometry unavailable")
    def test_real_prepare_and_hydration(self):
        with tempfile.TemporaryDirectory() as td:
            ws, comp, store, _ = _seed_roof_workspace(Path(td).resolve())
            planes = [dict(name="South", origin_xy_m=[0, 0], length_m=30, width_m=16,
                           eave_height_m=4, roof_tilt_deg=15, roof_azimuth_deg=0),
                      dict(name="North", origin_xy_m=[0, 16], length_m=30, width_m=16,
                           eave_height_m=4, roof_tilt_deg=15, roof_azimuth_deg=180)]
            req, summary = hydrate_house_auto_layout(store, comp, dict(
                pan_name="RoofLab_450W.PAN", ond_name="RoofInv_50kW.OND",
                auto_layout=dict(mode="roof_flush", planes=planes, modules_per_string=16, target_dc_kw=57.6)))
            self.assertEqual(summary["total_strings"], 8)
            self.assertEqual(len(req["orientations"]), 2)
            self.assertEqual(summary["gable_ridge"]["axis"], "x")
            _verify_native_scene_gate(ws, comp, store, {}, req)

    @unittest.skipUnless(importlib.util.find_spec("pvsyst_auto.scene._roof_gable"), "Dot-1 geometry unavailable")
    def test_free_sized_asymmetric_trim_replans_geometry_and_wiring(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ws, comp, store, _ = _seed_roof_workspace(Path(tmp.name).resolve())
        planes = [dict(name=n, origin_xy_m=[0, y], length_m=28, width_m=w, eave_height_m=4,
                       roof_tilt_deg=math.degrees(math.atan(2/w)), roof_azimuth_deg=a)
                  for n, y, w, a in (("South", -9.6, 9.6, 0), ("North", 0, 15.7, 180))]
        cfg = dict(mode="roof_flush", planes=planes, modules_per_string=16)
        before = plan_multiplane_roof_auto_layout(workspace=ws, auto_layout=cfg, module_geometry=MOD,
                                                  modules_per_string=16)
        self.assertEqual([s["n_string_ch"] for s in before["subarrays"]], [7, 11])
        req, info = hydrate_house_auto_layout(store, comp, dict(
            pan_name="RoofLab_450W.PAN", ond_name="RoofInv_50kW.OND", auto_layout=cfg))
        self.assertEqual([s["n_string_ch"] for s in req["subarrays"]], [7, 10])
        self.assertEqual(info["strings_trimmed_for_mppt_alignment"], 1)
        self.assertEqual([r["module_count"] for r in info["planes"]], [112, 160])
        _verify_native_scene_gate(ws, comp, store, {}, req)

    def test_shared_and_dedicated_and_ratio(self):
        for counts, ac, mppt, phys, gid in [((4, 2), 24, 4, 1, 0), ((4, 2), 10, 1, 3, -1)]:
            with self.subTest(ac=ac):
                subs = _allocate(_subs(*counts), ond_ac_kw=ac, nb_mppt=mppt)
                self.assertEqual([s["power_sharing_inverter_id"] for s in subs], [gid, gid])
                self.assertEqual(verify_roof_circuit(subs, ond_ac_kw=ac, nb_mppt=mppt, max_parallel=2),
                                 (phys, phys*ac))
                if gid == 0:
                    self.assertTrue(all(s["independent_mppt"] and s["pnom_ac_in_mppt"] == ac/mppt for s in subs))
        with self.assertRaises(ValueError):
            _allocate(_subs(4, 2), min_dc_ac_ratio=5.)
        cand = list(_bounded_trim_candidates([8, 15]))
        self.assertIn([8, 14], cand)
        self.assertIn([7, 13], cand)
        self.assertNotIn([6, 15], cand)
        self.assertEqual(list(_bounded_trim_candidates([8, 8])), [[7, 7]])
