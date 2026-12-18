"""Selector integration: preserve a gable's physical faces through the native house request."""
from collections import Counter
from math import atan, degrees, radians, tan
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.workflows.design_selector import _normalize_site, compare_design_options
from pvsyst_auto.workflows.house import run_house_task
from tests._fixtures import init_workspace
from tests.unit.workflows.test_design_selector import _base_spec, _write_pan_and_ond, _write_site_and_met
from tests.unit.workflows.test_v079_selector_roof_planes import RoofCli


def gable(axis, widths=(16, 16)):
    # Eaves are at the same height. Vary each tilt to keep the ridge continuous.
    rise = widths[0] * tan(radians(18))
    planes = []
    for i, width in enumerate(widths):
        if axis == "y":
            origin, length, depth = ([0, 0] if i == 0 else [-width, 0]), width, 48
            az = (-90, 90)[i]
        else:
            origin, length, depth = ([0, -width] if i == 0 else [0, 0]), 48, width
            az = (0, 180)[i]
        planes.append(dict(name=f"Face{i+1}", origin_xy_m=origin, length_m=length, width_m=depth,
                           roof_azimuth_deg=az, roof_tilt_deg=degrees(atan(rise/width)), eave_height_m=4))
    return dict(planes=planes, gable_ridge_axis=axis, setback_m=0.5)


class SelectorGableTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = init_workspace(Path(tmp.name).resolve() / "PVsyst8.1_Data")
        _write_pan_and_ond(self.ws)
        _write_site_and_met(self.ws)
        self.cli = RoofCli(self.ws)
        self.store = VariantStore(self.ws, components=ComponentStore(self.ws))

    def compare(self, site, archs=("roof_flush",), live=False):
        spec = _base_spec(site=site, architectures=list(archs), include_density_variants=False,
                          project_prefix="Gable" + site.get("gable_ridge_axis", "Auto"))
        with patch("pvsyst_auto.workflows.house.run_house_task", wraps=run_house_task) as run:
            r = compare_design_options(self.cli, self.store, spec=spec, dry_run=not live, confirm=live)
        self.assertIn(r["status"], ("completed", "needs_review") if live else ("ready",),
                      (r["issues"], r["rejected_candidates"]))
        self.assertEqual(len(r["candidates"]), 1)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.kwargs["confirm"], live)
        return r, r["candidates"][0], run.call_args.kwargs["request"]

    def test_symmetric_native_house(self):
        for axis, expected in (("y", [-90, 90]), ("x", [0, 180])):
            for live in (False, True):
                with self.subTest(axis=axis, live=live):
                    _, c, req = self.compare(gable(axis), live=live)
                    self.assertTrue(c["multi_plane"] and c["gable"])
                    self.assertEqual(c["plane_count"], 2)
                    self.assertEqual(c["gable_ridge"]["axis"], axis)
                    for rows in (c["orientations"], req["orientations"]):
                        self.assertEqual([r["id"] for r in rows], [1, 2])
                        for r, az in zip(rows, expected):
                            self.assertAlmostEqual((r["azimuth_deg"] - az + 180) % 360 - 180, 0)
                            self.assertAlmostEqual(r["tilt_deg"], 18, places=2)
                    strings = [s["n_string_ch"] for s in req["subarrays"]]
                    self.assertLessEqual(abs(strings[0]-strings[1]), 1)
                    slabs = [m for m in req["house"]["meshes"] if m["name"].startswith("RoofSlab_")]
                    self.assertEqual(len(slabs), 2)
                    for slab in slabs:
                        edges = Counter((a,b) for face in slab["triangles"] for a,b in zip(face, face[1:]+face[:1]))
                        self.assertTrue(edges and all(n == edges[b,a] == 1 for (a,b), n in edges.items()))

    def test_asymmetric_allocation_and_unsupported_mounts(self):
        # On these sizes the 4-MPPT fixture admits either dedicated inverters or
        # two faces sharing a physical inverter bank. Exercise both real allocations.
        for widths, group in (((12, 24), -1), ((8, 16), 0)):
            with self.subTest(widths=widths, group=group):
                r, c, req = self.compare(gable("y", widths), ("roof_flat_tilted", "roof_flat_dome", "roof_flush"))
                self.assertEqual([x["code"] for x in r["rejected_candidates"]], ["UNSUPPORTED_OPTION"]*2)
                self.assertEqual(c["architecture"], "roof_flush")
                a, b = req["subarrays"]
                self.assertEqual((a["orientation_id"], b["orientation_id"]), (1, 2))
                self.assertLess(0, a["n_string_ch"])
                self.assertLess(a["n_string_ch"], b["n_string_ch"])
                self.assertEqual(c["module_count"], sum(s["n_string_ch"] * s["n_mod_serie"] for s in (a, b)))
                self.assertEqual(a["power_sharing_inverter_id"], group)
                self.assertEqual(a["power_sharing_inverter_id"], b["power_sharing_inverter_id"])
                self.assertEqual(c["inverter_count"], a["n_inverter"] + (b["n_inverter"]
                                 if a["power_sharing_inverter_id"] == -1 else 0))

    def test_exact_split_rescales_capacity_and_tries_nearby_pairs(self):
        from pvsyst_auto.workflows.design_selector_roof import _gable_targets

        plan = {"subarrays": [dict(orientation_id=i, n_mod_serie=18, n_string_ch=n)
                              for i, n in ((1, 4), (2, 8))]}
        # The 18-module probe gives 72 and 144 modules. Re-size to 20 per string.
        # With eight strings, the only feasible first-face counts are 1, 2 and 3.
        self.assertEqual(list(_gable_targets(plan, 8, 20)), [
            {1: 40, 2: 120}, {1: 60, 2: 100}, {1: 20, 2: 140}])
        self.assertEqual(list(_gable_targets(plan, 11, 20)), [])

    def test_inferred_gable(self):
        site = gable("x")
        del site["gable_ridge_axis"]
        _, cand, _ = self.compare(site)
        self.assertEqual(cand["gable_ridge"]["axis"], "x")

    def test_invalid_explicit_axis_or_plane_count(self):
        for axis, count in (("z", 2), ("x", 2), ("y", 1), ("y", 3)):
            with self.subTest(axis=axis, count=count):
                site = gable("y")
                site.update(gable_ridge_axis=axis, planes=(site["planes"]*2)[:count])
                with self.assertRaises(ValueError):
                    _normalize_site(self.ws, site)
