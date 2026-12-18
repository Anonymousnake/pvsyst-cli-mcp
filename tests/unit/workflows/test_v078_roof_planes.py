"""Mesh, electrical and coordinate contracts for multi-elevation packing."""
from collections import Counter
from copy import deepcopy
from math import cos, radians, sin
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from tests.unit.workflows.test_roof_auto_layout import _seed_roof_workspace, _verify_native_scene_gate
from pvsyst_auto.scene._surface_topology import validate_scene_surfaces
from pvsyst_auto.scene.roof_geometry import net_polygon_area_2d
from pvsyst_auto.scene.roof_layout import plan_roof_auto_layout
from pvsyst_auto.workflows._roof_multiplane import plan_multiplane_roof_auto_layout
from pvsyst_auto.workflows.house_auto import hydrate_house_auto_layout

MOD = {"width_m": 1., "length_m": 2., "nom_power": 450.}
BASE = [
    {"name": "HighRoof", "length_m": 16., "width_m": 12., "eave_height_m": 12., "parapet_height_m": .4},
    {"name": "LowRoof", "length_m": 16., "width_m": 12., "origin_xy_m": [16., 0.], "eave_height_m": 4.,
     "parapet_height_m": .3},
]


def rectangle(x, y, w, h):
    return [[x, y], [x+w, y], [x+w, y+h], [x, y+h]]


def plan(mode="roof_flat_tilted", planes=None, exact=None, **cfg):
    return plan_multiplane_roof_auto_layout(workspace=Path("."), module_geometry=MOD,
                                             auto_layout=dict(mode=mode, planes=deepcopy(BASE if planes is None else planes), **cfg),
                                             modules_per_string=5, exact_modules_by_orient=exact)


def courtyard():
    verts = [[x, y, 4.] for ring in [rectangle(0, 0, 20, 20), rectangle(7, 7, 6, 6)] for x, y in ring]
    faces = []
    for i in range(4):
        j = (i+1)%4
        faces.extend(([i, j, j+4], [i, j+4, i+4]))
    return dict(name="Roof", vertices=verts, triangles=faces)


class RoofPlanes(unittest.TestCase):
    def test_net_concave_nested_overlap_clipped(self):
        roof = [[0, 0], [10, 0], [10, 4], [4, 4], [4, 10], [0, 10]]
        holes = [rectangle(-1, 1, 4, 4), rectangle(1, 2, 4, 3), rectangle(1, 2, 1, 1)]
        # 64 gross; first clips to 12, second to 11 with overlap 6.
        self.assertEqual(net_polygon_area_2d(roof, holes), 47.)
        self.assertEqual(net_polygon_area_2d(roof, [rectangle(-2, -2, 22, 22)]), 0.)
        self.assertEqual(net_polygon_area_2d(roof, []), 64.)
        shift = lambda poly: [(x+1.e9, y-1.e9) for x, y in poly]
        self.assertEqual(net_polygon_area_2d(shift(roof), [shift(h) for h in holes]), 47.)
        self.assertAlmostEqual(net_polygon_area_2d(rectangle(0, 0, 4, 4),
                               [[[0, 0], [4, 0], [0, 4]], [[4, 4], [0, 0], [4, 0]]]), 4.)

    def test_mesh_courtyard_and_exclusions(self):
        scene = dict(kind="mesh", meshes=[courtyard()])
        result = plan_roof_auto_layout(workspace=Path("."), auto_layout=dict(mode="roof_flush",
                   roof=dict(roof_mesh="Roof", exclusion_zones=[rectangle(10, 10, 6, 6)])),
                   module_geometry=MOD, modules_per_string=3, existing_house=scene)
        s = result["summary"]
        self.assertEqual((s["roof_gross_area_m2"], s["roof_area_m2"]), (400, 337))
        self.assertEqual(s["gcr"], round(s["collector_area_m2"]/337, 4))

    def test_adjacent_all_modes(self):
        for mode in ["roof_flat_tilted", "roof_flat_dome", "roof_flush"]:
            with self.subTest(mode=mode):
                res = plan(mode, azimuth_deg=23.)
                s, tr = res["summary"], res["coordinate_transform"]
                self.assertEqual(tr["rotation_center_xy"], [16., 6.])
                self.assertTrue(s["multi_plane"])
                self.assertEqual(s["plane_count"], 2)
                self.assertEqual([p["eave_height_m"] for p in s["planes"]], [12., 4.])
                self.assertTrue(all(p["module_count"] > 0 for p in s["planes"]))
                self.assertEqual(s["roof_gross_area_m2"], s["roof_area_m2"])
                self.assertEqual(sum(p["module_count"] for p in s["planes"]), s["total_modules"])
                self.assertEqual(sum(p["table_count"] for p in s["planes"]), s["table_count"])
                self.assertTrue(all(w["name"].startswith("RoofParapet_") for w in res["obstacles"]))
                self.assertEqual(len(res["obstacles"]), 8)
                meshes = {m["name"]: m for m in res["house"]["meshes"]}
                for m in meshes.values():
                    if not m["name"].startswith("RoofSlab_"):
                        continue
                    edges = Counter(tuple(sorted((f[i], f[(i+1)%3]))) for f in m["triangles"] for i in range(3))
                    self.assertEqual(set(edges.values()), {2})
                centers = []
                for n in ("RoofSlab_HighRoof", "RoofSlab_LowRoof"):
                    v = meshes[n]["vertices"]
                    centers.append([sum(p[k] for p in v)/len(v) for k in (0, 1)])
                delta = radians(tr["rot_delta_deg"])
                for i, expected in enumerate((16*cos(delta), 16*sin(delta))):
                    self.assertAlmostEqual(centers[1][i]-centers[0][i], expected, places=5)
                for t in res["layout"]["tables"]:
                    m = meshes[t["roof_mesh"]]
                    for a, b, c in m["triangles"]:
                        (x, y, _), (u, v, _), (w, z, _) = (m["vertices"][i] for i in (a, b, c))
                        self.assertGreater((u-x)*(z-y)-(v-y)*(w-x), 0)
                self.assertEqual(validate_scene_surfaces(res["house"])["validated_mesh_count"], len(meshes))
                ids = Counter(c["global_string"] for t in res["string_layout"]["tables"] for c in t["cells"])
                self.assertEqual(ids, {i: 5 for i in range(1, s["total_strings"]+1)})

    def test_cross_plane_string_and_overlap(self):
        cfg = [dict(name=f"r{i}", length_m=4.1, width_m=3.1, origin_xy_m=[4.1*i, 0.]) for i in range(2)]
        r = plan("roof_flush", cfg, exact={1: 5})
        self.assertEqual([p["module_count"] for p in r["summary"]["planes"]], [3, 2])
        planes = deepcopy(BASE)
        planes[1]["origin_xy_m"][0] = 10
        r = plan(planes=planes)
        self.assertEqual(r["summary"]["planes"][1]["roof_area_m2"], 120)
        self.assertTrue(all(t["origin_m"][0] >= 16 for t in r["layout"]["tables"] if t["name"].startswith("Low")))

    def test_hydration_dispatch(self):
        # Source-backed mode preserves its source circuit; only the unrelated
        # PAN/OND filesystem lookup is substituted here.
        req = dict(source_project="sample.PRJ", source_variant="VC0",
                   auto_layout={"planes": deepcopy(BASE), "azimuth_deg": 10.})
        store = Mock(workspace=Path("."))
        with patch("pvsyst_auto.workflows.house_auto._resolve_auto_layout_inputs", return_value=(MOD, 5, None, None)):
            hydrated, summary = hydrate_house_auto_layout(store, None, req)
        self.assertNotIn("auto_layout", hydrated)
        self.assertTrue(summary["multi_plane"])
        self.assertEqual(hydrated["house"]["kind"], "mesh")
        self.assertEqual(len(hydrated["layout"]["tables"]), len(hydrated["string_layout"]["tables"]))

    def test_invalid_inputs_and_budgets(self):
        for mode, change in [("roof_flush", {"roof_tilt_deg": 3}), ("roof_flush", {"roof_azimuth_deg": 3}),
                             ("roof_flat_tilted", {"roof_tilt_deg": 2}), ("roof_flat_dome", {"roof_tilt_deg": 1}),
                             ("roof_flush", {"name": "HighRoof"}), ("roof_flat_tilted", {"max_tables": 65})]:
            specs = deepcopy(BASE)
            specs[1].update(change)
            with self.subTest(mode=mode, change=change), self.assertRaises(ValueError):
                plan(mode, specs)
        with self.assertRaises(ValueError):
            plan(max_tables=65)
        self.assertLessEqual(plan(max_tables=4)["summary"]["table_count"], 4)
        with self.assertRaisesRegex(ValueError, "64"):
            plan_multiplane_roof_auto_layout(workspace=Path("."), module_geometry=MOD,
                auto_layout=dict(planes=BASE), modules_per_string=5, existing_obstacles=[{}]*58)

    def test_existing_mesh_reference_and_remaining_house(self):
        roof = courtyard()
        other = {"name": "Canopy", "vertices": [[-4., 0, 2], [-2., 0, 2], [-2., 2, 2]], "triangles": [[0, 1, 2]]}
        house = {"kind": "mesh", "meshes": [roof, other]}
        specs = [{"name": "Atrium", "roof_mesh": "Roof"},
                 {"name": "Second", "length_m": 18., "width_m": 14., "origin_xy_m": [20., 0.]}]
        original = deepcopy(house)
        r = plan_multiplane_roof_auto_layout(workspace=Path("."), auto_layout=dict(mode="roof_flush", planes=specs),
            module_geometry=MOD, modules_per_string=5, existing_house=house)
        self.assertEqual(house, original)
        self.assertEqual(r["summary"]["planes"][0]["roof_area_m2"], 364)
        self.assertIn("Canopy", {m["name"] for m in r["house"]["meshes"]})
        self.assertIn("RoofSurface_Atrium", {t["roof_mesh"] for t in r["layout"]["tables"]})

    def test_seeded_hydration_and_native_support_gate(self):
        with tempfile.TemporaryDirectory() as temp:
            ws, components, store, _ = _seed_roof_workspace(Path(temp))
            # Eight strings total, fed to one physical 50 kW inverter. In dome
            # mode the two four-string faces have separate electrical ownership.
            roofs = deepcopy(BASE)
            for r in roofs:
                r.update(length_m=32., width_m=24.)
            roofs[1]["origin_xy_m"] = [32., 0.]
            for mode in ("roof_flush", "roof_flat_tilted", "roof_flat_dome"):
                with self.subTest(mode=mode):
                    req = dict(new_project="Check.PRJ", variant_name="VC0", year=2024,
                               site_name="RoofSite.SIT", met_name="RoofSite.MET", pan_name="RoofLab_450W.PAN",
                               ond_name="RoofInv_50kW.OND", auto_layout={
                                   "planes": roofs, "modules_per_string": 12, "target_dc_kw": 43.21,
                                   "mode": mode, "azimuth_deg": 15.0,
                               })
                    hydrated, summary = hydrate_house_auto_layout(store, components, req)
                    self.assertTrue(summary["multi_plane"])
                    self.assertEqual(len(hydrated["subarrays"]), 2 if mode == "roof_flat_dome" else 1)
                    _verify_native_scene_gate(ws, components, store, {}, hydrated)
