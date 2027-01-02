"""Direct service paths using temporary workspaces and a deterministic transport."""

from datetime import datetime, timedelta
from io import BytesIO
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
                                      vmax_mppt_v=950, vmax_abs_v=1100, imax_mppt_a=40,
                                      three_voltage_voltages=[450, 600, 850], p_lim1_kw=17))
        with patch("os.link", side_effect=OSError("hard links unavailable")):
            created = service.component(root, **request)
        self.assertEqual(created["path"], "devices/Grid.OND")
        self.assertIn("效率曲线", created["unverified_items"][0])
        self.assertIn("三电压", created["provenance"]["defaults"][0]["value"])
        self.assertTrue({"three_voltage_voltages", "p_lim1_kw"} <=
                        {p["parameter"] for p in created["provenance"]["assumptions"]})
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
        self.assertEqual([p["parameter"] for p in panel["provenance"]["defaults"]],
                         ["single_diode", "cells_in_series", "technology", "pnom_tol_pct"])
        low = service.component(root, action="create", kind="PAN",
                                nameplate=dict(plate, model="Calibrated", rel_eff_200_pct=-2.5))
        assumptions = {p["parameter"]: p["value"] for p in low["provenance"]["assumptions"]}
        self.assertIn("低照度", assumptions["single_diode"])
        self.assertEqual(assumptions["rel_eff_200_pct"], "-2.5")
        slash = service.component(root, action="create", kind="PAN",
                                  nameplate=dict(plate, model="GCL-P6/72-330"))
        self.assertEqual(slash["path"], "GCL-P6-72-330.PAN")
        self.assertIn("Model=GCL-P6/72-330", (root / slash["path"]).read_text())
        ond = service.component(root, action="create", kind="OND",
                                nameplate=dict(request["nameplate"], model="Grid20Defaults"))
        self.assertEqual({p["parameter"] for p in ond["provenance"]["defaults"][:4]},
                         {"efficiency_curve", "p_seuil_w", "effic_euro_pct", "night_loss_w"})
        original_inspect = service.files.inspect_component
        with patch.object(service.files, "inspect_component", side_effect=lambda path: dict(
                original_inspect(path), data_source="Nameplate, estimated silicon diode parameters")):
            inspected = service.component(root, action="inspect", kind="PAN", source=slash["path"])
        self.assertIn("铭牌参数自建", inspected["unverified_items"][0])
        for objective, source in ((None, "fallback_default"), ("energy", "explicit")):
            compared = service.compare(root, preview_only=True, objective=objective,
                                       candidates=(dict(name="a", design={}), dict(name="b", design={})))
            self.assertEqual((compared["objective"], compared["objective_source"]), ("energy", source))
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
    def test_routed_design_and_imported_project_comparison(self):
        with TemporaryDirectory() as temporary, patch.dict(os.environ, {}, clear=True):
            root = Path(temporary)
            for doc in plant.documents()[1:]:
                (root / doc.name).write_bytes(doc.data)
            engine = OfflineEngine(root)
            service = build_service(engine, extensions=("bess", "bom", "routing"))
            design = dict(family="ci_roof", site="Station.json", weather="Weather.csv", module="Panel.PAN",
                          inverter="Grid.OND", geometry=dict(width_m=40, depth_m=30, tilt_deg=10),
                          wiring=dict(modules_per_string=18, string_count=3))
            modules = [dict(id=str(i), zone="A", center_m=[i % 18, i // 18 * 2, 0], width_m=1, length_m=2,
                            pmax_wp=361) for i in range(54)]
            routing = dict(modules=modules, pcc_point_m=[30, 2, 0], cost_model={"study_years": 15})
            near = dict(name="near", candidate_sites=[dict(id="A", point_m=[21, 2, 0])])
            far = dict(name="far", candidate_sites=[dict(id="B", point_m=[68, 2, 0])])
            bare = build_service(engine).design(root, design=design, routing=routing)
            self.assertEqual(bare["errors"][0]["code"], "capability_unavailable")
            baseline = dict(routing, candidate_sites=[dict(id="base", point_m=[25, 2, 0])])
            run = service.design(root, design=design, routing=baseline)
            self.assertEqual(run["status"], "ok", run.get("errors"))
            self.assertNotRegex(str(run["unverified_items"]), "固定百分比假设|ACWireLength=0")
            self.assertEqual(len(run["routing"]["string_schedule"]), 3)
            self.assertTrue(service.results(root, run_id=run["run_id"], view="bom")["bom"]["routed_sync"])
            native = service.export(root, run_id=run["run_id"], format="native")["path"]
            project = native + "/Projects/Field.PRJ"
            result = service.run_native(root, project=project, variant="VC0", study_id="sites",
                                        routing=dict(routing, candidates=[near, far]))
            self.assertEqual(result["status"], "ok", result.get("errors"))
            ranking = result["routing_comparison"]
            self.assertEqual((ranking["currency"], result["winner"]), ("USD", "near"))
            self.assertTrue(ranking["energy_loss_already_in_net_yield"])
            self.assertEqual([c["run_id"] for c in result["candidates"]], ["sites-1", "sites-2"])
            for row in (run, *result["candidates"]):
                with ZipFile(root / ".pvsyst/studies" / row["study_id"] / (row["run_id"] + ".zip")) as archive:
                    variant = archive.read("runs/01/native/Field.VC0").decode("utf-8-sig")
                wiring = row["routing"]["native_wiring"]
                self.assertIn(f"RSCablageCh={wiring['dc_by_subarray_mohm']['1'][0]:.3f}", variant)
                self.assertIn(f"Length={wiring['ac_by_inverter'][0]['length_m']:g} m", variant)
            report = service.export(root, study_id="sites", format="markdown")
            text = (root / report["path"]).read_text(encoding="utf-8")
            for label in ("三维布点与全生命周期（USD）对比排序", "15年运维折现", "逐串 MPPT 接线表"):
                self.assertIn(label, text)
            archive = service.export(root, study_id="sites", format="zip")["path"]
            self.assertEqual(service.verify(root, artifact=archive, mode="integrity")["status"], "ok")

    def _routed_project(self, root):
        for doc in plant.documents()[1:]:
            (root / doc.name).write_bytes(doc.data)
        engine = OfflineEngine(root)
        service = build_service(engine, extensions=("bess", "bom", "routing"))
        design = dict(family="ci_roof", site="Station.json", weather="Weather.csv", module="Panel.PAN",
                      inverter="Grid.OND", geometry=dict(width_m=40, depth_m=30, tilt_deg=10),
                      wiring=dict(modules_per_string=18, string_count=3))
        modules = [dict(id=str(i), zone="A", center_m=[i % 18, i // 18 * 2, 0], width_m=1, length_m=2,
                        pmax_wp=361) for i in range(54)]
        base_run = service.design(root, design=design)
        project = service.export(root, run_id=base_run["run_id"], format="native")["path"] + "/Projects/Field.PRJ"
        roof = dict(name="Roof", siting_mode="roof_room", equipment_cost_usd=6000,
                    candidate_sites=[dict(id="R", point_m=[19, 2, 0])])
        ground = dict(name="Ground", siting_mode="downstairs_room", equipment_cost_usd=0,
                      candidate_sites=[dict(id="G", point_m=[65, 2, 0])])
        blocked = dict(name="NoCapacity", mode="centralized", siting_mode="roof_room",
                       candidate_sites=[dict(id="X", point_m=[19, 2, 0], max_inverters=0)])
        routing = dict(modules=modules, pcc_point_m=[20, 2, 0], cost_model={"study_years": 25})
        dispatch = engine.dispatch

        def loss_aware(simulation, resumed):
            dc = next((item.fraction for item in simulation.plan.model.losses if item.kind == "dc_wiring"), 0.0)
            engine.grid = round(8.0 * (1.0 - dc), 4)
            try:
                dispatch(simulation, resumed)
            finally:
                engine.grid = 8

        engine.dispatch = loss_aware
        return engine, service, project, routing, roof, ground, blocked

    def test_routed_objective_consistency_across_restart(self):
        with TemporaryDirectory() as temporary, patch.dict(os.environ, {}, clear=True):
            root = Path(temporary)
            engine, service, project, base_routing, roof, ground, _ = self._routed_project(root)
            run_def = service.run_native(root, project=project, variant="VC0", study_id="def-route",
                                         routing=dict(base_routing, candidates=[roof, ground]))
            self.assertEqual((run_def["status"], run_def["objective"], run_def["objective_source"],
                              run_def["winner"], run_def["recommendation"], run_def["selected_id"]),
                             ("ok", "routing_lifecycle_npv", "routing_default", "Ground", "Ground", "Ground"))
            self.assertEqual((run_def["highlights"]["best_economic"]["name"],
                              run_def["highlights"]["best_energy"]["name"]), ("Ground", "Roof"))
            fresh = build_service(engine, extensions=("bess", "bom", "routing"))
            res_def = fresh.results(root, study_id="def-route", view="summary")
            self.assertEqual((res_def["objective"], res_def["recommendation"], res_def["selected_id"],
                              res_def["winner"]), ("routing_lifecycle_npv", "Ground", "Ground", "Ground"))
            exp_def = fresh.export(root, study_id="def-route", format="zip")
            self.assertEqual((exp_def["status"], exp_def["export_status"], exp_def["study_status"],
                              exp_def["recommendation"]), ("ok", "ok", "ok", "Ground"))
            with ZipFile(root / exp_def["path"]) as zf:
                comp_def = json.loads(zf.read("comparison.json"))
                md_def = zf.read("report.md").decode("utf-8")
            self.assertEqual((comp_def["objective"], comp_def["recommendation"], comp_def["selected_id"],
                              comp_def["winner"]), ("routing_lifecycle_npv", "Ground", "Ground", "Ground"))
            self.assertIn("- 推荐方案　Ground", md_def)
            self.assertIn("- 经济性最佳　Ground", md_def)
            self.assertIn("- 发电量最高　Roof", md_def)
            self.assertEqual(fresh.verify(root, artifact=exp_def["path"], mode="recompute")["status"], "ok")
            run_en = fresh.run_native(root, project=project, variant="VC0", study_id="en-route", objective="energy",
                                      routing=dict(base_routing, candidates=[roof, ground]))
            self.assertEqual((run_en["objective"], run_en["objective_source"], run_en["winner"],
                              run_en["recommendation"]), ("energy", "explicit", "Roof", "Roof"))
            self.assertNotIn("winner", run_en["routing_comparison"])
            self.assertEqual(run_en["routing_comparison"]["economic_leader"], "Ground")
            res_en = build_service(engine, extensions=("bess", "bom", "routing")).results(
                root, study_id="en-route", view="summary")
            exp_en = fresh.export(root, study_id="en-route", format="zip")
            with ZipFile(root / exp_en["path"]) as zf:
                comp_en = json.loads(zf.read("comparison.json"))
            self.assertEqual((res_en["objective"], res_en["recommendation"], comp_en["objective"],
                              comp_en["recommendation"]), ("energy", "Roof", "energy", "Roof"))
            self.assertEqual(fresh.verify(root, artifact=exp_en["path"], mode="integrity")["status"], "ok")
            bad_obj = fresh.run_native(root, project=project, variant="VC0", study_id="bad-obj", objective="energy",
                                       preview_only=True, routing=dict(base_routing, objective="npv", candidates=[roof, ground]))
            self.assertEqual(bad_obj["status"], "error")

    def test_partial_and_all_failed_study_persistence(self):
        with TemporaryDirectory() as temporary, patch.dict(os.environ, {}, clear=True):
            root = Path(temporary)
            engine, fresh, project, base_routing, roof, _, blocked = self._routed_project(root)
            pre_part = fresh.run_native(root, project=project, variant="VC0", study_id="part-pre",
                                        preview_only=True, routing=dict(base_routing, candidates=[roof, blocked]))
            self.assertEqual((pre_part["status"], pre_part["comparison_complete"], pre_part["failed_candidates"]),
                             ("partial", False, ["NoCapacity"]))
            self.assertFalse((root / ".pvsyst/studies/part-pre").exists())
            run_part = fresh.run_native(root, project=project, variant="VC0", study_id="part-run",
                                        routing=dict(base_routing, candidates=[roof, blocked]))
            self.assertEqual((run_part["status"], run_part["comparison_complete"], run_part["succeeded_count"],
                              run_part["failed_count"], run_part["failed_candidates"]),
                             ("partial", False, 1, 1, ["NoCapacity"]))
            for layer in (run_part, run_part["partial_routing_comparison"], run_part["partial_ranking"]):
                self.assertFalse({"winner", "recommendation", "selected_id"} & layer.keys())
            self.assertEqual(run_part["partial_routing_comparison"]["provisional_leader"], "Roof")
            fresh2 = build_service(engine, extensions=("bess", "bom", "routing"))
            res_part = fresh2.results(root, study_id="part-run", view="summary")
            self.assertEqual((res_part["status"], res_part["study_status"], res_part["comparison_complete"],
                              res_part["failed_candidates"], res_part["runs"][0]["run_status"]),
                             ("partial", "partial", False, ["NoCapacity"], "ok"))
            self.assertTrue(res_part["warnings"])
            for layer in (res_part, res_part["partial_routing_comparison"], res_part["partial_ranking"]):
                self.assertFalse({"winner", "recommendation", "selected_id"} & layer.keys())
            one_run = fresh2.results(root, run_id=res_part["runs"][0]["run_id"], view="summary")
            self.assertEqual((one_run["status"], one_run["run_status"], one_run["study_status"]),
                             ("ok", "ok", "partial"))
            exp_part = fresh2.export(root, study_id="part-run", format="zip")
            self.assertEqual((exp_part["status"], exp_part["export_status"], exp_part["study_status"],
                              exp_part["comparison_complete"]), ("ok", "ok", "partial", False))
            with ZipFile(root / exp_part["path"]) as zf:
                comp_part = json.loads(zf.read("comparison.json"))
                md_part = zf.read("report.md").decode("utf-8")
            self.assertEqual((comp_part["status"], comp_part["comparison_complete"], comp_part["failed_candidates"]),
                             ("partial", False, ["NoCapacity"]))
            self.assertFalse({"winner", "recommendation", "selected_id"} & comp_part.keys())
            self.assertIn("比选未完成", md_part)
            self.assertIn("NoCapacity", md_part)
            self.assertNotIn("- 推荐方案", md_part)
            chk_part = fresh2.verify(root, artifact=exp_part["path"], mode="recompute")
            self.assertEqual((chk_part["status"], chk_part["study_status"], chk_part["comparison_complete"]),
                             ("ok", "partial", False))
            run_bad = fresh2.run_native(root, project=project, variant="VC0", study_id="all-bad",
                                        routing=dict(base_routing, candidates=[blocked]))
            self.assertEqual((run_bad["status"], run_bad["succeeded_count"], run_bad["failed_count"]), ("error", 0, 1))
            res_bad = build_service(engine, extensions=("bess", "bom", "routing")).results(
                root, study_id="all-bad", view="summary")
            self.assertEqual((res_bad["status"], res_bad["comparison_complete"], res_bad["failed_candidates"],
                              res_bad["runs"]), ("error", False, ["NoCapacity"], []))
            exp_bad = fresh2.export(root, study_id="all-bad", format="zip")
            self.assertEqual((exp_bad["status"], exp_bad["export_status"], exp_bad["study_status"]),
                             ("ok", "ok", "error"))
            with ZipFile(root / exp_bad["path"]) as zf:
                comp_bad = json.loads(zf.read("comparison.json"))
                self.assertIn("NoCapacity", zf.read("report.md").decode("utf-8"))
            self.assertEqual((comp_bad["run_ids"], comp_bad["comparison_complete"]), ([], False))
            self.assertEqual(fresh2.verify(root, artifact=exp_bad["path"], mode="integrity")["status"], "ok")

    def test_reprice_linkage_across_usd_sync_mixed_pricing_cny_switch_and_partial(self):
        with TemporaryDirectory() as temporary, patch.dict(os.environ, {}, clear=True):
            root = Path(temporary)
            engine, svc, project, base_routing, roof, ground, blocked = self._routed_project(root)
            run_def = svc.run_native(root, project=project, variant="VC0", study_id="rp-route",
                                     routing=dict(base_routing, candidates=[roof, ground]))
            # 1) USD reprice syncs financial terms into routing_lifecycle_npv across results/export/verify.
            usd = dict(currency="USD", export_rate=0.14, study_years=20, discount_rate=0.06, cost_per_w=0.8)
            rp_usd = svc.reprice(root, study_id="rp-route", pricing=usd)
            self.assertEqual((rp_usd["status"], rp_usd["objective"], rp_usd["routing_comparison"]["study_years"]),
                             ("ok", "routing_lifecycle_npv", 20))
            fresh = build_service(engine, extensions=("bess", "bom", "routing"))
            res_usd = fresh.results(root, study_id="rp-route", view="summary")
            self.assertEqual((res_usd["winner"], res_usd["routing_comparison"]["study_years"],
                              res_usd["routing_comparison"]["candidates"][0]["revenue_source"]),
                             (rp_usd["winner"], 20, "year1_revenue_usd"))
            exp_usd = fresh.export(root, study_id="rp-route", format="zip", destination="exports/rp-usd.zip")
            self.assertEqual(fresh.verify(root, artifact=exp_usd["path"], mode="recompute")["status"], "ok")
            # 2) Single-run reprice creates mixed pricing -> withdraws winner until aligned via study_id.
            one_id = run_def["candidates"][0]["run_id"]
            rp_one = fresh.reprice(root, run_id=one_id, pricing=dict(currency="USD", export_rate=0.30))
            self.assertFalse(rp_one["pricing_consistent"])
            res_mix = build_service(engine, extensions=("bess", "bom", "routing")).results(
                root, study_id="rp-route", view="summary")
            self.assertFalse(res_mix["pricing_consistent"])
            for layer in (res_mix, res_mix["routing_comparison"]):
                self.assertFalse({"winner", "recommendation", "selected_id"} & layer.keys())
            exp_mix = fresh.export(root, study_id="rp-route", format="zip", destination="exports/rp-mix.zip")
            self.assertFalse(exp_mix["pricing_consistent"])
            self.assertEqual(fresh.verify(root, artifact=exp_mix["path"], mode="integrity")["status"], "ok")
            # 3) Non-USD pricing warns under routing_lifecycle_npv; explicit objective="npv" switches cleanly.
            cny = dict(currency="CNY", export_rate=0.55, cost_per_w=3.2)
            rp_cny = fresh.reprice(root, study_id="rp-route", pricing=cny)
            self.assertEqual(rp_cny["objective"], "routing_lifecycle_npv")
            self.assertTrue(any("非美元电价" in w for w in rp_cny["warnings"]))
            rp_npv = fresh.reprice(root, study_id="rp-route", objective="npv")
            self.assertEqual((rp_npv["objective"], rp_npv["objective_source"], rp_npv["winner"]),
                             ("npv", "explicit", "Roof"))
            self.assertEqual([r["objective"] for r in rp_npv["runs"]], ["npv", "npv"])
            exp_npv = fresh.export(root, study_id="rp-route", format="zip", destination="exports/rp-npv.zip")
            self.assertEqual(fresh.verify(root, artifact=exp_npv["path"], mode="recompute")["status"], "ok")
            # 4) Single-run reprice on a partial study preserves study_status="partial".
            part = fresh.run_native(root, project=project, variant="VC0", study_id="rp-part",
                                    routing=dict(base_routing, candidates=[roof, blocked]))
            rp_part = fresh.reprice(root, run_id=part["candidates"][0]["run_id"], pricing=usd)
            self.assertEqual((rp_part["run_status"], rp_part["study_status"], rp_part["comparison_complete"]),
                             ("ok", "partial", False))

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
            result = service.design(root, design=design, pdf=True)
            self.assertEqual(result["status"], "ok", result.get("errors"))
            key = result["run_id"]
            self.assertEqual((result["module_count"], result["ac_kw"]), (108, 40))
            (root / "A.PAN").unlink()
            (root / "B.PAN").unlink()
            revised = [arrays[0], dict(arrays[1], module="A.PAN")]
            child = service.design(root, design=dict(subarrays=revised), base_run=key, preview_only=True)
            self.assertEqual(child["status"], "preview", child.get("errors"))
            self.assertNotIn("B.PAN", {p["source"] for p in child["provenance"]["facts"]})
            report = service.export(root, run_id=key, format="pdf")
            pdf = (root / report["path"]).read_bytes()
            self.assertTrue(pdf.startswith(b"%PDF-"))
            archive = service.export(root, run_id=key, format="zip")["path"]
            with ZipFile(root / archive) as saved:
                self.assertEqual(saved.read("runs/01/native/UserReports/Report.pdf"), pdf)
                assets = json.loads(saved.read("study.json"))["assets"]
                self.assertEqual([a["role"] for a in assets if a["name"].endswith("Report.pdf")], ["report"])
            self.assertEqual((len(engine.starts), len(engine.pdf_specs)), (1, 1))
            checked = service.verify(root, artifact=archive, mode="recompute")
            self.assertEqual(checked["status"], "ok", checked.get("errors"))

    def test_native_storage_with_epw_site_and_battery_revision(self):
        with TemporaryDirectory() as temporary, patch.dict(os.environ, {}, clear=True):
            root = Path(temporary)
            engine = OfflineEngine(root)
            service = build_service(engine)
            (root / "Panel.PAN").write_bytes(plant.PANEL)
            (root / "Grid.OND").write_bytes(plant.INVERTER)
            epw = ["LOCATION,Mesa,NM,US,N,1,35,-105,-7,1500", *(["header"] * 6), "DATA PERIODS,1,1"]
            load = ["timestamp,demand_kw"]
            for i in range(8760):
                hour = datetime(2021, 1, 1) + timedelta(hours=i)
                epw.append(f"2021,{hour.month},{hour.day},{hour.hour+1},60,?,15,,,,,,,200,,50,,,,,,2")
                load.append(f"{hour.isoformat()},0.4")
            (root / "Mesa.epw").write_text("\n".join(epw))
            (root / "Demand.csv").write_text("\n".join(load))
            battery = service.component(root, action="create", kind="BTR", nameplate=dict(
                model="Rack", manufacturer="Lab", chemistry="NMC", energy_kwh=5))
            self.assertEqual(battery["provenance"]["defaults"][0]["source"], "NMC_default")
            design = dict(family="ci_roof", weather="Mesa.epw", load="Demand.csv", module="Panel.PAN",
                          inverter="Grid.OND", geometry=dict(width_m=40, depth_m=30, tilt_deg=10),
                          wiring=dict(modules_per_string=18, string_count=3),
                          storage=dict(strategy="self_consumption", energy_kwh=50, power_kw=10))
            auto = service.design(root, design=design)
            self.assertEqual(auto["status"], "ok", auto.get("errors"))
            facts = {p["parameter"] for p in auto["provenance"]["facts"] if p["source"] == "Mesa.epw"}
            self.assertTrue({"site.latitude", "site.longitude", "site.utc_offset_minutes", "site.elevation_m"} <= facts)
            self.assertTrue(any("默认磷酸铁锂" in risk for risk in auto["unverified_items"]))
            key = auto["run_id"]
            (root / "Mesa.epw").unlink()
            preview = service.design(root, design={}, base_run=key, preview_only=True)
            self.assertIn("storage.battery", {p["parameter"] for p in preview["provenance"]["defaults"]})
            child = service.design(root, base_run=key, design={"storage": {"battery": battery["path"]}})
            self.assertEqual(child["status"], "ok", child.get("errors"))
            hourly = service.results(root, run_id=child["run_id"], view="hourly", limit=1)
            self.assertTrue({"EBatCh", "EBatDis", "SOC_End", "E_User"} <= hourly["entries"][0].keys())
            archive = service.export(root, study_id=auto["study_id"], format="zip")["path"]
            checked = service.verify(root, artifact=archive, mode="recompute")
            self.assertEqual(checked["status"], "ok", checked.get("errors"))
            self.assertEqual(len(checked["runs"]), 2)

    def test_online_weather_and_saved_dispatch(self):
        with TemporaryDirectory() as temporary, patch.dict(os.environ, {}, clear=True), patch(
                "urllib.request.build_opener") as opener:
            root = Path(temporary)
            engine = OfflineEngine(root)
            service = build_service(engine, extensions=("bess", "bom"))
            for doc in plant.documents()[1:4]:
                (root / doc.name).write_bytes(doc.data)
            weather = dict(provider="pvgis_tmy")
            inputs = dict(site="Station.json", weather=weather, horizon={"provider": "pvgis"})
            self.assertEqual(service.design(root, design=inputs)["status"], "needs_input")
            design = dict(inputs, family="ci_roof", module="Panel.PAN", inverter="Grid.OND",
                          geometry=dict(width_m=40, depth_m=30), wiring=dict(modules_per_string=18, string_count=3))
            invalid = dict(design, geometry={"tilt_deg": 91})
            self.assertEqual(service.design(root, design=invalid)["errors"][0]["code"], "invalid_geometry")
            conflict = dict(design, weather=dict(weather, horizon="pvgis"), horizon={"enabled": False})
            self.assertEqual(service.design(root, design=conflict)["status"], "error")
            opener.assert_not_called()
            hours = (datetime(2021, 1, 1) + timedelta(hours=i) for i in range(8760))
            rows = [{"time(UTC)": h.strftime("%Y%m%d:%H00"), "G(h)": 200, "Gd(h)": 201 if i == 0 else 50,
                     "T2m": 15, "WS10m": 2} for i, h in enumerate(hours)]
            horizon = [dict(A=a, H_hor=5) for a in range(-180, 180, 45)]
            fetch = opener.return_value.open
            fetch.side_effect = [BytesIO(json.dumps(dict(outputs=out)).encode()) for out in
                                 (dict(tmy_hourly=rows), dict(horizon_profile=horizon))]
            preview = service.design(root, design=design, preview_only=True)
            self.assertEqual(preview["status"], "preview", preview.get("errors"))
            self.assertEqual(fetch.call_count, 2)
            self.assertIn("usehorizon=0", fetch.call_args_list[0].args[0].full_url)
            fetch.side_effect = AssertionError("unexpected network request after preview")
            comp_warn = service.compare(root, study_id="warn-roll", preview_only=True, base=design, candidates=(
                dict(name="a", design={"geometry": {"tilt_deg": 10}}),
                dict(name="b", design={"geometry": {"tilt_deg": 15}}),
            ))
            self.assertTrue(any("Clamped DHI" in w for w in comp_warn["warnings"]))
            result = service.design(root, design=design)
            self.assertEqual(result["status"], "ok", result.get("errors"))
            key = result["run_id"]
            compared = service.compare(root, study_id="warn-run", base=design, candidates=(
                dict(name="warn-a", design={"geometry": {"tilt_deg": 10}}),
                dict(name="warn-b", design={"geometry": {"tilt_deg": 15}})))
            self.assertEqual(compared["status"], "ok", compared.get("errors"))
            archive = service.export(root, study_id="warn-run", format="zip")["path"]
            with ZipFile(root / archive) as saved:
                comparison = json.loads(saved.read("comparison.json"))
            self.assertTrue(any("Clamped DHI" in warning for warning in comparison["warnings"]))
            self.assertEqual(service.verify(root, artifact=archive, mode="recompute")["status"], "ok")
            self.assertEqual(service.export(root, run_id=key, format="pdf")["status"], "error")
            pricing = dict(export_rate=0.5, cost_per_w=2)
            size = dict(energy_kwh=20, power_kw=5)
            single = service.reprice(root, run_id=key, pricing=pricing, bess=dict(size, coupling="ac"))
            self.assertEqual(single["bess"]["coupling"], "ac")
            sweep = service.reprice(root, run_id=key, pricing=pricing,
                                    bess=dict(candidates=[size, dict(size, energy_kwh=40)]))["bess"]
            self.assertEqual((sweep["screening"], sweep["verified"], sweep["selected_id"]), (True, False, None))
            route = dict(kind="ac", source_id="INV1", target_id="bus", start_m=[0, 0, 0], end_m=[3, 4, 0])
            bom = service.results(root, run_id=key, view="bom", routes=[route])["bom"]
            self.assertEqual((bom["module_count"], bom["inverter_count"], bom["ac_cable_m"]), (54, 1, 7))
            report = service.export(root, run_id=key, format="markdown")
            self.assertIn("储能初筛", (root / report["path"]).read_text(encoding="utf-8"))
            archive = service.export(root, run_id=key, format="zip")["path"]
            checked = service.verify(root, artifact=archive, mode="recompute")
            self.assertEqual(checked["status"], "ok", checked.get("errors"))
            bare = build_service(engine)
            for failure in (bare.design(root, design=design, bess=size), bare.run_native(root, run_id=key, bess=size),
                            bare.reprice(root, run_id=key, bess=size), bare.results(root, run_id=key, view="bom")):
                self.assertEqual(failure["errors"][0]["code"], "capability_unavailable")
            self.assertEqual(len(engine.starts), 3)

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
                          geometry=dict(width_m=40, depth_m=30, tilt_deg=10, azimuth_deg=0.0),
                          wiring=dict(modules_per_string=18, string_count=3))
            preview = service.design(root, design=design, preview_only=True)
            self.assertEqual(preview["status"], "preview", preview.get("errors"))
            self.assertTrue(all(preview["provenance"].values()))
            self.assertIn("geometry.azimuth_deg", {p["parameter"] for p in preview["provenance"]["assumptions"]})
            self.assertNotIn("geometry.azimuth_deg", {p["parameter"] for p in preview["provenance"]["defaults"]})
            self.assertEqual(next(p["value"] for p in preview["provenance"]["defaults"]
                                  if p["parameter"] == "losses.u_const"), "20 W/m²K")
            gnd_pre = service.design(root, design=dict(design, family="fixed_ground"), preview_only=True)
            self.assertEqual(next(p["value"] for p in gnd_pre["provenance"]["defaults"]
                                  if p["parameter"] == "losses.u_const"), "29 W/m²K")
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
            self.assertEqual((choice["status"], choice["comparison_complete"], choice["succeeded_count"],
                              choice["failed_count"], choice["failed_candidates"]),
                             ("partial", False, 1, 1, ["invalid"]))
            self.assertFalse({"winner", "recommendation", "selected_id"} & choice.keys())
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
