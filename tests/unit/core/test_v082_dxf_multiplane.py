"""Real ASCII DXF binding through the multi-plane packing workflow."""
import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from pvsyst_auto.scene._roof_dxf_planes import resolve_dxf_plane_specs
from pvsyst_auto.scene._roof_planes import prepare_planes, validate_house_topology
from pvsyst_auto.workflows._roof_multiplane import plan_multiplane_roof_auto_layout


def rect(x, y, w, h):
    return [(x,y), (x+w,y), (x+w,y+h), (x,y+h)]


class DxfPlanes(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name).resolve()
        self.user = self.ws / "UserData"
        self.user.mkdir()

    def drawing(self, rings):
        pairs = [(0,"SECTION"),(2,"HEADER"),(9,"$INSUNITS"),(70,4),(0,"ENDSEC"),(0,"SECTION"),(2,"ENTITIES")]
        for layer, ring in rings:
            pairs.extend([(0,"LWPOLYLINE"),(8,layer),(90,len(ring)),(70,1)])
            for x,y in ring:
                pairs.extend([(10,x*1000),(20,y*1000)])
        pairs.extend([(0,"ENDSEC"),(0,"EOF")])
        (self.user / "site.dxf").write_text("".join(f"{g}\n{v}\n" for g,v in pairs), encoding="ascii")

    def pack(self, cfg):
        mod = dict(name="RL450", nom_power=450., width_m=1.134, length_m=1.722, depth_m=.03)
        return plan_multiplane_roof_auto_layout(workspace=self.ws, auto_layout=cfg, module_geometry=mod,
                                                modules_per_string=10)

    def test_stepped_and_skylight(self):
        high, low, hole = rect(0,0,25,30), rect(30,0,25,30), rect(5,5,10,10)
        self.drawing([("ROOF_HIGH", hole), ("ROOF_LOW",low), ("ROOF_HIGH",high), ("OTHER",low)])
        cfg = dict(mode="roof_flat_tilted", dxf_name="site.dxf",
                   planes=[dict(name="High", dxf_layer="roof_high", eave_height_m=9.),
                           dict(name="Low", dxf_layer="ROOF_LOW", eave_height_m=4.)])
        original = deepcopy(cfg)
        from pvsyst_auto.scene.dxf_import import read_bounded_cad_bytes
        with patch("pvsyst_auto.scene._roof_dxf_planes.read_bounded_cad_bytes", wraps=read_bounded_cad_bytes) as read:
            summary = self.pack(cfg)["summary"]
            self.assertEqual(read.call_count, 1)
        self.assertEqual(cfg, original)
        self.assertEqual(summary["cad_coverage"], dict(source="dxf_multiplane", dxf_name="site.dxf",
                         unit_scale=.001, planes_bound=["High","Low"], holes_extracted=1,
                         layers_matched={"High":"ROOF_HIGH", "Low":"ROOF_LOW"}, unmatched_closed_layers=["OTHER"],
                         fidelity_status="verified"))
        self.assertNotIn(str(self.ws), json.dumps(summary["cad_coverage"]))
        for row in summary["planes"]:
            self.assertGreater(row["module_count"], 0)
        self.assertEqual(summary["planes"][0]["roof_gross_area_m2"] - summary["planes"][0]["roof_area_m2"], 100)
        self.assertEqual(prepare_planes(cfg, None, workspace=self.ws)[0][0]["roof"]["exclusion_zones"], [hole])

    def test_gable(self):
        self.drawing([("ROOF_EAST", rect(20,0,20,30)), ("ROOF_WEST",rect(0,0,20,30))])
        cfg = dict(mode="roof_flush", dxf_name="site.dxf", gable_ridge_axis="y",
                   planes=[dict(name=n, dxf_layer="ROOF_"+n.upper(), roof_azimuth_deg=az,
                                roof_tilt_deg=15., eave_height_m=4.) for n,az in [("East",-90),("West",90)]])
        result = self.pack(cfg)
        summary = result["summary"]
        self.assertTrue(summary["gable"])
        self.assertEqual(summary["cad_coverage"]["planes_bound"], ["East","West"])
        self.assertEqual([o["azimuth_deg"] for o in result["orientations"]], [-90.,90.])
        validate_house_topology(result["house"], result["layout"]["tables"], result["obstacles"])

    def test_rejections(self):
        self.drawing([("R",rect(0,0,10,10)), ("R",rect(15,0,5,5))])
        p = dict(name="A", dxf_layer="R")
        for cfg,pattern in [
            (dict(planes=[p]),"requires auto_layout.dxf_name"),
            (dict(planes=[p], dxf_name="site.dxf"),"one outer boundary"),
            (dict(planes=[dict(p,dxf_layer="absent")], dxf_name="site.dxf"),"No closed"),
            (dict(planes=[dict(p,roof_polygon=rect(0,0,1,1))], dxf_name="site.dxf"),"another plane geometry"),
            (dict(planes=[p], dxf_name="../evil.dxf"),".+"),
        ]:
            with self.subTest(cfg=cfg), self.assertRaisesRegex(ValueError,pattern):
                resolve_dxf_plane_specs(self.ws,cfg)
