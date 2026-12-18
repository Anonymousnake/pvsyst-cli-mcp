"""Bounded gables are two physical faces, not rotated flat roof sheets."""
import math
import unittest

from pvsyst_auto.scene._roof_planes import prepare_planes, validate_house_topology
from pvsyst_auto.scene.roof_geometry import extract_mesh_roof_surface


def config(axis="x", asymmetric=False):
    planes = []
    for i, width in enumerate((4, 6 if asymmetric else 4)):
        origin = (0, -width if i == 0 else 0) if axis == "x" else (-width if i == 0 else 0, 0)
        planes.append(dict(name="AB"[i], origin_xy_m=list(origin),
                           length_m=10 if axis == "x" else width,
                           width_m=width if axis == "x" else 10,
                           roof_tilt_deg=math.degrees(math.atan2(2, width)),
                           roof_azimuth_deg=((0, 180) if axis == "x" else (90, -90))[i],
                           eave_height_m=3))
    return dict(mode="roof_flush", planes=planes)


class GableGeometryTests(unittest.TestCase):
    def test_cardinal_gables(self):
        for axis in "xy":
            for asymmetric in (False, True):
                cfg = config(axis, asymmetric)
                with self.subTest(axis=axis, asymmetric=asymmetric):
                    planes, _ = prepare_planes(cfg, None)
                    meshes = []
                    for p in planes:
                        ridge = p["gable_ridge"]
                        self.assertTrue(p["gable"])
                        self.assertEqual(ridge["axis"], axis)
                        self.assertEqual(ridge["length_m"], 10)
                        self.assertEqual(ridge["ridge_z_m"], 5)
                        sheet = p["gable_surface_mesh"]
                        meshes.extend((sheet, p["gable_slab_mesh"]))
                        ctx = extract_mesh_roof_surface([sheet], roof_mesh_name=sheet["name"])
                        self.assertAlmostEqual(ctx["tilt_deg"], p["tilt"], places=5)
                        self.assertAlmostEqual((ctx["rotation_deg"]+p["az"]+180) % 360 - 180, 0)
                    validate_house_topology({"kind": "mesh", "meshes": meshes},
                                            [{"roof_mesh": p["gable_surface_mesh"]["name"]} for p in planes])

    def test_rotated_gable(self):
        cfg = config()
        angle = math.radians(37)
        for p in cfg["planes"]:
            x, y = p.pop("origin_xy_m")
            dx, dy = p.pop("length_m"), p.pop("width_m")
            p["roof_polygon"] = [
                [u*math.cos(angle)-v*math.sin(angle), u*math.sin(angle)+v*math.cos(angle)]
                for u, v in ((x, y), (x+dx, y), (x+dx, y+dy), (x, y+dy))]
            p["roof_azimuth_deg"] = (p["roof_azimuth_deg"]-37+180) % 360 - 180
        planes, _ = prepare_planes(cfg, None)
        self.assertEqual(planes[0]["gable_ridge"]["axis"], "angled")
        self.assertEqual(planes[1]["gable_ridge"]["ridge_z_m"], 5)

    def test_mesh_backed(self):
        faces, _ = prepare_planes(config("y", True), None)
        sheets = [p["gable_surface_mesh"] for p in faces]
        actual, _ = prepare_planes(dict(mode="roof_flush", planes=[
            dict(name=p["name"], roof_mesh=s["name"]) for p, s in zip(faces, sheets)]),
            {"meshes": sheets})
        self.assertEqual(actual[1]["gable_ridge"], faces[1]["gable_ridge"])
        self.assertEqual(actual[0]["gable_surface_mesh"]["vertices"], sheets[0]["vertices"])

    def test_invalid(self):
        for change, match in [
            (lambda c: c["planes"][1].update(origin_xy_m=[0, -1]), "overlap"),
            (lambda c: c["planes"][1].update(origin_xy_m=[0, 1]), "shared ridge"),
            (lambda c: c["planes"][1].update(eave_height_m=3.2), "heights"),
            (lambda c: [p.update(roof_azimuth_deg=a) for p, a in zip(c["planes"], (180, 0))], "valley"),
            (lambda c: c.update(gable_ridge_axis="y"), "axis"),
            (lambda c: c.update(mode="roof_flat_dome"), "flat"),
            (lambda c: c.update(mode="roof_flat_tilted"), "flat"),
            (lambda c: c["planes"][0].update(roof_tilt_deg=0), "tilts"),
            (lambda c: c["planes"][1].update(origin_xy_m=[9.8, 0]), "0.5 m"),
        ]:
            c = config()
            change(c)
            with self.subTest(match=match), self.assertRaisesRegex(ValueError, match):
                prepare_planes(c, None)

    def test_original_coplanar(self):
        c = config()
        for p in c["planes"]:
            p.update(roof_tilt_deg=0, roof_azimuth_deg=0)
        planes, pivot = prepare_planes(c, None)
        self.assertEqual(pivot, (5, 0))
        self.assertFalse(any("gable" in p for p in planes))
        self.assertEqual([p["roof"]["exclusion_zones"] for p in planes], [[], []])
