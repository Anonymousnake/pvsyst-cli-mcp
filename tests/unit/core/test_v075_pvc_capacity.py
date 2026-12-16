"""PVC physical grid capacity: occupied faces exclude inter-module gaps."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.engineering.pvc_sizing import suggest_pvc_sizing
from pvsyst_auto.modeling.resolve import resolve_pvc_design
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.scene._pvc_capacity import area_cap, pvc_capacity
from pvsyst_auto.scene.cad_import import parse_pvc_141
from pvsyst_auto.scene.pvc_clustering import apportion_pvc_orientations, cluster_fixed_pvc_orientations
from tests.unit.core.test_bifacial_utility import UTILITY_OND, UTILITY_PAN
from tests.unit.core.test_pvc_multi_orient_and_map import _fixed_geom_and_inst, _tracker_geom_and_inst, _wrap_pvc_xml


def _horizontal(i, cols=4, gap=20):
    span = 1.722 * cols + (cols - 1) * gap / 1000
    y = i * 5
    geom = f"""
    <geometry id="g{i}"><mesh>
      <source id="p{i}"><float_array count="12">
      0 {y} 0  {span} {y} 0  {span} {y + 1.134} 0  0 {y + 1.134} 0
      </float_array></source>
      <vertices id="v{i}"><input semantic="POSITION" source="#p{i}"/></vertices>
      <triangles count="2"><input semantic="VERTEX" source="#v{i}" offset="0"/><p>0 1 2 0 2 3</p></triangles>
      <frame_parameters>
        <module_width>1134</module_width><module_height>1722</module_height>
        <module_x_spacing>{gap}</module_x_spacing><module_y_spacing>{gap}</module_y_spacing>
        <module_rows>1</module_rows><module_columns>{cols}</module_columns>
        <module_orientation>landscape</module_orientation>
      </frame_parameters></mesh></geometry>"""
    return geom, f'<instance_geometry url="#g{i}"/>'


class PVCCapacityTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name)
        for folder in ("ComposPV/PVmodules", "ComposPV/Inverters", "UserData"):
            (self.ws / folder).mkdir(parents=True)
        self.pan = self.ws / "ComposPV/PVmodules/P.PAN"
        self.pan.write_text(UTILITY_PAN.replace("1.032", "1.134").replace("1.996", "1.722"), encoding="utf-8")
        (self.ws / "ComposPV/Inverters/I.OND").write_text(UTILITY_OND, encoding="utf-8")
        self.store = VariantStore(self.ws, ComponentStore(self.ws))
        self.kw = dict(pan_name="P.PAN", ond_name="I.OND", pvc_name="B.pvc")

    def scene(self, frames):
        geoms, instances = zip(*frames)
        body = _wrap_pvc_xml(list(geoms), list(instances), include_obs_terrain=False)
        (self.ws / "UserData/B.pvc").write_text(body, encoding="utf-8")
        return parse_pvc_141(self.ws, "B.pvc")

    def test_b128_gaps_do_not_create_a_slot(self):
        parsed = self.scene([_horizontal(i) for i in range(32)])
        self.assertEqual(parsed["collector_area_m2"], 252.13)
        self.assertAlmostEqual(parsed["module_face_area_m2"], 249.95, places=2)
        self.assertEqual(area_cap(252.13, 1.134 * 1.722), 129)
        self.assertEqual(parsed["available_slots"], 128)
        self.assertTrue(all(t["available_slots"] == 4 for t in parsed["tables"]))
        _, clusters = cluster_fixed_pvc_orientations(parsed["tables"], 3.0)
        with self.assertRaisesRegex(ValueError, "max_modules=128"):
            apportion_pvc_orientations(clusters, n_mod_serie=43, n_string_ch=3, n_inverter=1,
                                       n_inv_mppt=2, independent_mppt=True, module_area_m2=1.134 * 1.722)
        from pvsyst_auto.scene.pvc_clustering import build_pvc_explicit_subarray_blocks
        with self.assertRaisesRegex(ValueError, "129 modules.*max_modules=128"):
            build_pvc_explicit_subarray_blocks(
                clusters, [dict(n_mod_serie=16, n_string_ch=7, n_inverter=1, n_inv_mppt=2),
                           dict(n_mod_serie=17, n_string_ch=1, n_inverter=1, n_inv_mppt=1)],
                field_type="RegularSheds", pan_name="P.PAN", ond_name="I.OND", independent_mppt=True,
                pnom_ac_in_mppt=25, lid_loss=1.5, pmism_mpp=None, module_quality_loss=None,
                dc_wiring_loss_pct=1, dc_wiring_resistance_mohm=0, module_area_m2=1.134 * 1.722,
            )
        for policy in ("auto", "locked"):
            solved, plan, diags = resolve_pvc_design(self.store, **self.kw, slot_policy=policy)
            self.assertIsNotNone(solved, diags)
            self.assertEqual((solved.total_available_slots, solved.total_wired_modules, solved.total_unwired_slots),
                             (128, 128, 0))
            self.assertEqual(plan.fidelity, "exact")
            suggestion = suggest_pvc_sizing(self.store, **self.kw, slot_policy=policy)
            self.assertEqual(suggestion["design_summary"], solved.summary_dict())
            self.assertEqual(suggestion["orientations"][0]["slot_basis"], "table_grid_counts")
            self.assertEqual(suggestion["orientations"][0]["module_face_area_m2"], parsed["module_face_area_m2"])

    def test_targeted_simulation_matches_suggestion(self):
        from pvsyst_auto.modeling.resolve import resolve_ground_design
        self.scene([_horizontal(i) for i in range(32)])
        spec = dict(scope="ground_sheds", sizing_mode="auto_from_components", target_dc_kw=56.32,
                    ground_layout={"pvc_name": "B.pvc"})
        solved, _, diags, _ = resolve_ground_design(self.store, spec=spec, pan_info={"name": "P.PAN"},
                                                   ond_info={"name": "I.OND"})
        self.assertIsNotNone(solved, diags)
        suggested = suggest_pvc_sizing(self.store, **self.kw, target_dc_kw=56.32)["design_summary"]
        for key in ("available_slots", "slot_basis", "module_face_area_m2", "unwired_slots"):
            self.assertEqual(solved.summary_dict()[key], suggested[key])

    def test_real_spare_and_explicit_locked(self):
        self.scene([_horizontal(0, 17, 0)])
        (self.ws / "ComposPV/Inverters/I.OND").write_text(UTILITY_OND.replace("NbMPPT=2", "NbMPPT=1"), encoding="utf-8")
        explicit = [dict(orientation_id=1, n_mod_serie=16, n_string_ch=1, n_inverter=1, n_inv_mppt=1)]
        solved, plan, diags = resolve_pvc_design(self.store, **self.kw, explicit_subarrays=explicit)
        self.assertIsNotNone(solved, diags)
        self.assertEqual((solved.total_available_slots, solved.total_wired_modules, solved.total_unwired_slots),
                         (17, 16, 1))
        self.assertEqual(plan.fidelity, "approximate")
        blocked, _, diags = resolve_pvc_design(self.store, **self.kw, explicit_subarrays=explicit, slot_policy="locked")
        self.assertIsNone(blocked)
        self.assertTrue(any(d.blocking for d in diags))

    def test_mismatch_and_ambiguity_are_diagnosed(self):
        scene = self.scene([_horizontal(i) for i in range(32)])
        table = scene["tables"][0]
        self.assertEqual(pvc_capacity([table], (1.722, 1.134))["slot_basis"], "table_grid_counts")
        self.assertIn("ambiguous", pvc_capacity([dict(table, orientation_ambiguous=True)])["slot_diagnostic"])
        self.pan.write_text(UTILITY_PAN, encoding="utf-8")
        solved, _, diags = resolve_pvc_design(self.store, **self.kw)
        self.assertIsNotNone(solved, diags)
        self.assertEqual(solved.summary_dict()["slot_basis"], "area_cap_fallback")
        self.assertTrue(any("mismatch" in d.message for d in diags))

    def test_portrait_multiple_clusters_and_tracker(self):
        scene = self.scene([_fixed_geom_and_inst(f"g{i}", cx=0, cy=10*i, azimuth_deg=a)
                            for i, a in enumerate((0, 30))])
        _, clusters = cluster_fixed_pvc_orientations(scene["tables"], 3.0)
        self.assertEqual([c["available_slots"] for c in clusters], [20, 20])
        self.assertEqual([c["slot_basis"] for c in clusters], ["table_grid_counts"] * 2)
        tracker = self.scene([_tracker_geom_and_inst("tr", xc=0, yc=0)])
        self.assertEqual(tracker["available_slots"], 20)
        self.assertEqual(tracker["slot_basis"], "table_grid_counts")
