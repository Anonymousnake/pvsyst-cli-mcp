"""House manifest, provenance and high-fidelity scene regressions."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from pvsyst_auto.workflows._handover_documents import engineering_documents
from pvsyst_auto.workflows._report_run import resolve_scenario_house_run
from pvsyst_auto.workflows.preview_html import _normalize_3d_scene_payload, generate_interactive_preview_html
from pvsyst_auto.workflows.report import generate_report
from pvsyst_auto.workflows.report_layout import build_layout_figures
from tests.unit.workflows.test_report import _write_report_csv


def layout():
    mesh = dict(name="parapet", kind="mesh", vertices=[[10,12,2], [15,11,2], [11,14,4]], triangles=[[1,2,0]])
    return dict(roof_meshes=[mesh], obstacles=[
        dict(kind="wall", name="wall1", start_m=[10,0,0], end_m=[12,1,0], thickness_m=.4, height_m=3),
        dict(kind="tree", name="tree1", origin_m=[25,30,2], top_height_m=8, crown_diameter_m=3, trunk_height_m=2, trunk_diameter_m=.5),
        dict(kind="tree", name="absent", top_height_m=4, crown_diameter_m=2)],
        coordinate_frame=dict(input_frame="roof", scene_frame="site", turn_enu_deg=90, applied_azimuth_deg=12),
        tables=[dict(name="R1", origin_m=[11,15,2], long_shed_m=4, larg_shed_m=2, azimuth_deg=0, tilt_deg=0)],
        roof_evidence=dict(module_mapping=dict(stored_membership_verified=True, modules=[
            dict(table="R1", subarray_id=2, global_string=4, row=1, col=1, obstacle_contacts=[{"obstacle":"wall1"}])])))


class PreviewFidelity(unittest.TestCase):
    def test_mesh_varying_elevation_and_provenance(self):
        data = layout()
        scene = _normalize_3d_scene_payload(data)
        self.assertEqual(scene["roof_meshes"][0]["triangles"], [[1,2,0]])
        self.assertEqual(scene["roof_meshes"][0]["vertices"], data["roof_meshes"][0]["vertices"])
        self.assertEqual(len(scene["obstacles"][0]["vertices"]), 8)
        self.assertEqual(scene["skipped_obstacles"][0]["name"], "absent")
        self.assertAlmostEqual(scene["coordinate_audit"]["true_north_vector_xy"][0], 1)
        tbl = scene["tables"][0]
        self.assertEqual([tbl["has_contact"], tbl["verified"], tbl["subarray_id"], tbl["string_ids"]], [True, True, 2, [4]])
        fig, spatial = build_layout_figures(data, language="en", include_3d=True, palette=["#3399ff"])
        self.assertEqual(fig.layout.annotations[0].text, "True North")
        self.assertIn("Contact / collision", [trace.name for trace in fig.data])
        self.assertTrue(any(trace.type=="mesh3d" and 15 in trace.x for trace in spatial.data))
        with tempfile.TemporaryDirectory() as d:
            out=Path(d)/"test.html"
            generate_interactive_preview_html(output_path=out, title="Review", scene=data)
            html=out.read_text("utf8")
            for needle in ("True North", "tri.map(index => o.vertices[index])", "tri.map(i => o.vertices[i])", "Verified string"):
                self.assertIn(needle, html)

    def test_manifest_fill_conflicts_and_report(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d); results=root/"Results"; results.mkdir()
            _write_report_csv(results/"run.csv")
            name="run_house_task.json"
            data=layout()
            rec=dict(request={"new_project":"ReportTest.PRJ"}, variant="VC0", runs=[dict(status="returned", csv="run.csv")],
                     metrics={"nominal_dc_power_kw":42}, layout_preview={k:v for k,v in data.items() if k in ("tables","roof_meshes")},
                     coordinate_frame=data["coordinate_frame"], roof_evidence=data["roof_evidence"])
            (results/name).write_text(json.dumps(rec),"utf8")
            scenario={"label":"House"}
            resolved=resolve_scenario_house_run(root,scenario,default_manifest=name)
            self.assertEqual((resolved["csv_name"],resolved["installed_dc_kw"]),("run.csv",42))
            self.assertNotIn("csv_name",scenario)
            for conflict in (dict(project="wrong.PRJ"),dict(csv_name="else.csv"),dict(house_run_manifest="../"+name)):
                with self.assertRaises(ValueError):
                    resolve_scenario_house_run(root,conflict,default_manifest=name)
            from threading import RLock
            store=Mock()
            store.lock=RLock()
            store.inspect_parameters.return_value={}
            store._read.side_effect=FileNotFoundError
            for dry in (True, False):
                result=generate_report(workspace=root, title="Fidelity", output_name="review.html", house_run_manifest=name,
                                       scenarios=[scenario], store=store, interactive_3d_name="scene.html", dry_run=dry)
                self.assertIn(result["status"], ("ready", "generated"), result.get("issues"))
                self.assertEqual((results/"scene.html").exists(),not dry)

    def test_authored_pvc2_rack_pose_and_shared_north(self):
        from pvsyst_auto.scene.reader import NS
        from pvsyst_auto.workflows._report_run import load_house_run_layout

        def geom(identifier, coords, faces):
            return (f'<geometry id="{identifier}"><mesh><source><float_array>{coords}</float_array></source>'
                    f'<triangles><p>{faces}</p></triangles></mesh></geometry>')
        xml = (f'<COLLADA xmlns="{NS}"><library_geometries>'
               + geom('HousePart1', '2 2 0 4 2 0 4 4 0', '0 1 2')
               + geom('Rack1', '0 0 0 2 0 0 2 1 1 0 1 1', '0 1 2 2 3 0')
               + '</library_geometries><library_visual_scenes><visual_scene><node id="SceneRoot">'
                 '<rotate>0 0 1 90</rotate><node id="PVTable1" name="Rack A"><translate>3 4 1</translate>'
                 '<rotate>0 0 1 90</rotate></node></node></visual_scene></library_visual_scenes></COLLADA>')
        with tempfile.TemporaryDirectory() as d:
            ws=Path(d); (ws/"Results").mkdir(); (ws/"UserData").mkdir()
            (ws/"UserData"/"scene.pvc2").write_text(xml, "utf8")
            name="roof_house_task.json"
            (ws/"Results"/name).write_text(json.dumps(dict(project="Site.PRJ", variant="VC1",
                artifacts=dict(scene="scene.pvc2",csv="site.csv"))), "utf8")
            scene=load_house_run_layout(ws,name)
            self.assertAlmostEqual(scene["coordinate_audit"]["true_north_vector_xy"][0],1)
            self.assertEqual(scene["roof_meshes"][0]["triangles"],[[0,1,2]])
            corners=scene["tables"][0]["footprint"]
            self.assertEqual(corners[0],[3,4,1])
            self.assertAlmostEqual(corners[1][1],6)
            self.assertEqual(_normalize_3d_scene_payload(scene)["tables"][0]["corners"][-1][-1],2)

    def test_handover_redacts_audit(self):
        inventory=Mock()
        docs=engineering_documents(inventory, {}, {"coordinate_frame":{"input_frame":"roof", "path":"private"},
                                   "geometry_audit":{"status":"passed","token":"sensitive"}}, {}, [], {})
        for path in ("engineering/summary.json","engineering/physical.json"):
            payload=docs[path].decode()
            self.assertIn("coordinate_frame",payload)
            self.assertIn("geometry_audit",payload)
            self.assertNotIn("sensitive",payload)
            self.assertNotIn("private",payload)
