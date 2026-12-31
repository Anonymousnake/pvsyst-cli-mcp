"""Direct service paths using temporary workspaces and a deterministic transport."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from pvsyst_auto.bootstrap import OfflineProvider, build_service
from pvsyst_auto.native.codecs import decode_component
from tests.support import plant
from tests.support.offline_engine import OfflineEngine


class OfflineServiceTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        env = patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.service = build_service(OfflineProvider())

    def test_catalog_component_and_inspection_without_runtime(self):
        service, root = self.service, self.root
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        local = Path(directory.name)
        os.environ["PVSYST_DATA_PATH"] = str(local)
        (local / "Panel.PAN").write_bytes(plant.PANEL)
        status = service.status(root)
        self.assertEqual(status["runtime"], "offline")
        self.assertTrue(status["capabilities"]["local_catalog"])
        self.assertFalse(status["capabilities"]["native_simulation"])
        request = dict(action="create", kind="OND", destination="devices/Grid.OND",
                       nameplate=dict(model="Grid20", manufacturer="Demo", pnom_kw=20, vmin_mppt_v=200,
                                      vmax_mppt_v=950, vmax_abs_v=1100, imax_mppt_a=40))
        with patch("os.link", side_effect=OSError("hard links unavailable")):
            created = service.component(root, **request)
        self.assertEqual(created["path"], "devices/Grid.OND")
        self.assertIn("效率曲线", created["unverified_items"][0])
        self.assertEqual(created["provenance"]["defaults"][0]["parameter"], "efficiency_curve")
        self.assertEqual(service.component(root, **request)["errors"][0]["code"], "already_exists")
        found = service.component(root, action="inspect", kind="PAN", source="Mono361")
        self.assertEqual(found["pmax_w"], 361)
        self.assertEqual(service.catalog(root, source="pvsyst_user", query="Mono")["total"], 1)
        page = service.catalog(root, limit=1, offset=1)
        self.assertEqual((page["total"], page["entries"][0]["model"]), (2, "Mono361"))
        missing = service.catalog(root, kind="modules", query="NonExistentModel999")
        self.assertEqual((missing["total"], missing["entries"]), (0, []))
        self.assertIn('pv_component(action="create")', missing["hint"])
        self.assertNotIn("hint", service.catalog(root, kind="sites"))
        plate = dict(model="Custom580", manufacturer="Demo", pmax_w=580, voc_v=51.5, isc_a=14.1,
                     vmp_v=43.3, imp_a=13.4, length_m=2.278, width_m=1.134, iam_profile=[[0, 1], [65, 0.91], [90, 0]])
        panel = service.component(root, action="create", kind="PAN", nameplate=plate)
        self.assertIn("显式输入", panel["unverified_items"][0])
        self.assertIn("iam_profile", {p["parameter"] for p in panel["provenance"]["assumptions"]})
        self.assertEqual([p["parameter"] for p in panel["provenance"]["defaults"]], ["single_diode"])
        decoded = decode_component((root / panel["path"]).read_bytes(), kind="PAN")
        fields = {f.key: f.raw for f in decoded.fields}
        self.assertEqual((fields["IAMMode"], fields["NPtsEff"], fields["Point_2"]), ("UserProfile", "3", "65,0.91"))
        (root / "site.SIT").write_bytes(b"PVObject_=pvSite\nSite=Mesa\nTimeZone=-7\nEnd of PVObject pvSite\n")
        (root / "table.csv").write_text("name,value\nA,2\n")
        (root / "data.json").write_text(json.dumps({"note": "b" * 64}))
        result = service.inspect_files(root, ("site.SIT", "table.csv", "data.json", created["path"]))
        self.assertEqual(len(result["files"]), 4)
        self.assertTrue(result["tables"])
        self.assertNotRegex(json.dumps(result), "[0-9a-fA-F]{64}")

    def test_physical_gaps_and_errors_are_actionable(self):
        service, root = self.service, self.root
        missing = service.design(root, design={})
        self.assertEqual(missing["status"], "needs_input")
        self.assertEqual(set(missing["missing_inputs"]), {"module", "inverter", "weather", "site", "geometry"})
        error = service.design(root, design={"geometry": {"tilt_deg": 92}})
        self.assertEqual(error["status"], "error")
        detail, = error["errors"]
        self.assertEqual((detail["field"], detail["actual"], detail["limit"], detail["unit"]),
                         ("geometry.tilt_deg", 92, [0, 90], "deg"))
        self.assertEqual(set(error["provenance"]), {"facts", "assumptions", "defaults"})
        blocked = service.inspect_files(root, ("../" + "a" * 64 + ".json",))
        self.assertEqual(blocked["status"], "error")
        self.assertNotRegex(json.dumps(blocked), "[0-9a-fA-F]{64}")


class ServiceVerificationTests(unittest.TestCase):
    def test_subarray_met_revision_and_recompute(self):
        with TemporaryDirectory() as temporary, patch.dict(os.environ, {}, clear=True):
            root = Path(temporary)
            engine = OfflineEngine(root)
            service = build_service(engine)
            axis = SimpleNamespace(timestamps_utc=range(1735689600, 1767225600, 3600))
            met, sit = engine.convert(plant.Station("Mesa", 35, -105, 1500, 0), axis)
            (root / "Station.MET").write_bytes(met)
            (root / "Station.SIT").write_bytes(sit)
            arrays, planes = [], []
            for i, key in enumerate(("A", "B")):
                (root / f"{key}.PAN").write_bytes(plant.panel_sample("Panel" + key).data)
                (root / f"{key}.OND").write_bytes(plant.inverter_sample("Grid" + key).data)
                planes.append(dict(plane_id=key, origin_m=[60 * i, 0], width_m=40, depth_m=30, tilt_deg=10 + i))
                arrays.append(dict(id=key, plane_id=key, module=f"{key}.PAN", inverter=f"{key}.OND",
                                   wiring=dict(modules_per_string=18, string_count=3)))
            design = dict(family="ci_roof", weather="Station.MET", geometry=planes, subarrays=arrays)
            result = service.design(root, design=design)
            self.assertEqual(result["status"], "ok", result.get("errors"))
            key = result["run_id"]
            self.assertEqual((result["module_count"], result["ac_kw"]), (108, 40))
            (root / "A.PAN").unlink()
            (root / "B.PAN").unlink()
            revised = [arrays[0], dict(arrays[1], module="A.PAN")]
            child = service.design(root, design=dict(subarrays=revised), base_run=key, preview_only=True)
            self.assertEqual(child["status"], "preview", child.get("errors"))
            self.assertNotIn("B.PAN", {p["source"] for p in child["provenance"]["facts"]})
            archive = service.export(root, run_id=key, format="zip")["path"]
            checked = service.verify(root, artifact=archive, mode="recompute")
            self.assertEqual(checked["status"], "ok", checked.get("errors"))

    def test_design_snapshot_comparison_and_handover(self):
        with TemporaryDirectory() as temporary, patch.dict(os.environ, {}, clear=True):
            root = Path(temporary)
            for doc in plant.documents()[1:]:
                (root / doc.name).write_bytes(doc.data)
            engine = OfflineEngine(root)
            service = build_service(engine)
            (root / "Grid.OND").write_bytes(plant.INVERTER.replace(b"  IscMax=48.0", b""))
            design = dict(family="ci_roof", site="Station.json", weather="Weather.csv", module="Mono361",
                          inverter=dict(path="Grid.OND", imax_mppt_a=40, isc_max_mppt_a=48),
                          geometry=dict(width_m=40, depth_m=30, tilt_deg=10),
                          wiring=dict(modules_per_string=18, string_count=3))
            preview = service.design(root, design=design, preview_only=True)
            self.assertEqual(preview["status"], "preview", preview.get("errors"))
            self.assertTrue(all(preview["provenance"].values()))
            self.assertTrue({"inverter.imax_mppt_a", "inverter.isc_max_mppt_a"} <=
                            {p["parameter"] for p in preview["provenance"]["assumptions"]})
            self.assertTrue(any("MPPT" in item for item in preview["unverified_items"]))
            self.assertEqual((engine.conversions, engine.starts), (0, []))
            request = dict(design=design, study_id="roof-10deg", request_id="simulate")
            result = service.design(root, **request)
            self.assertEqual(result["status"], "ok", result.get("errors"))
            key = result["run_id"]
            self.assertEqual(key, "roof-10deg-1")
            self.assertEqual(service.design(root, **request)["run_id"], key)
            self.assertNotRegex(json.dumps(result), "[0-9a-fA-F]{64}")
            self.assertTrue(result["unverified_items"])
            self.assertEqual(result["grid_kwh"], 8 * 8760)
            (root / "Weather.csv").unlink()
            (root / "Panel.PAN").unlink()
            service = build_service(engine)
            child = service.design(root, design={"geometry": {"tilt_deg": 12}}, base_run=key, preview_only=True)
            self.assertEqual(child["dc_kwp"], result["dc_kwp"])
            hourly = service.results(root, run_id=key, view="hourly", offset=8759, limit=5)
            self.assertEqual(len(hourly["entries"]), 1)
            choice = service.compare(root, study_id="options", candidates=(
                dict(name="original", run_id=key), dict(name="invalid", design={"geometry": {"width_m": -1}})))
            self.assertEqual(choice["recommendation"], "original")
            self.assertEqual(choice["candidates"][1]["status"], "error")
            (root / "price.json").write_text('{"export_rate":0.5,"cost_per_w":2}')
            priced = service.reprice(root, pricing="price.json", study_id="options")
            self.assertEqual(priced["economics"]["year1_revenue"], 35040)
            self.assertGreater(priced["economics"]["npv"], 0)
            self.assertTrue(any(p["source"] == "price.json" for p in priced["provenance"]["facts"]))
            report = service.export(root, study_id="options", format="markdown")
            text = (root / report["path"]).read_text(encoding="utf-8")
            for label in ("资料事实", "工程假设", "系统默认", "待核实清单"):
                self.assertIn(label, text)
            csv = service.export(root, study_id="options", format="csv")
            self.assertIn(b"70080", (root / csv["path"]).read_bytes())
            native = service.export(root, run_id=key, format="native")
            project = native["path"] + "/Projects/Field.PRJ"
            self.assertEqual(service.run_native(root, project=project, variant="VC0", preview_only=True)["status"],
                             "preview")
            archive = service.export(root, study_id="options", format="zip")["path"]
            for mode in ("integrity", "recompute"):
                checked = service.verify(root, artifact=archive, mode=mode)
                self.assertEqual(checked["status"], "ok", checked.get("errors"))
            with ZipFile(root / archive, "a") as damaged:
                damaged.writestr("extra.txt", b"unbound")
            self.assertEqual(service.verify(root, artifact=archive)["status"], "error")
            self.assertEqual((engine.conversions, len(engine.starts)), (1, 1))
