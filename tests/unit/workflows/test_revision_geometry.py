"""Offline native tilt changes, including scene records and manifest readback."""
import json
from pathlib import Path
from unittest.mock import patch

from pvsyst_auto.pvobject import objects
from pvsyst_auto.scene.native_records import _shd_table
from pvsyst_auto.scene.reader import pv_shading_header, synthesize_ground_shed_shading
from pvsyst_auto.workflows.revision import export_engineering_delivery, load_engineering_run, run_engineering_task
from tests.unit.workflows.test_v099_roof import TiltRevisionFixture, section


class RevisionGeometryTests(TiltRevisionFixture):
    def seed(self, kind, pitch=4):
        planes = [dict(id=1, tilt_deg=20, azimuth_deg=-90)]
        if kind == "dual":
            planes.append(dict(id=2, tilt_deg=28, azimuth_deg=90))
        if kind == "sheds":
            planes[0].update(field_type="Sheds", pitch_m=pitch, collector_width_m=2, shed_count=2)
            shading = None
        elif kind == "ground":
            shading = synthesize_ground_shed_shading(shed_count=2, pitch_m=pitch, tilt_deg=20, azimuth_deg=-90,
                module_rows=1, module_columns=15, module_width_m=1, module_length_m=2, module_name="Panel")
        else:
            finite = kind == "rows"
            tables = planes * 2 if finite else planes
            shading = pv_shading_header("Tables", len(tables))
            for index, plane in enumerate(tables, 1):
                ident = plane["id"]
                columns = 15 if finite else 30
                table = dict(orientation_id=ident, tilt_deg=plane["tilt_deg"], origin_m=(index * (pitch if finite else 40), 0, 5),
                             module_rows=1, module_columns=columns, row_spacing_m=0, column_spacing_m=0,
                             orientation="portrait", column_span_m=columns, slope_span_m=2)
                lines = _shd_table(index, index + 1, table, {"field_azimuth_deg": plane["azimuth_deg"]},
                                   dict(name="Panel", width_m=1, length_m=2), 0)
                if finite:
                    lines = [line.replace("TypeOrigine=1", "TypeOrigine=2").replace("$02200024", "$02200074") for line in lines]
                shading += lines
            shading.extend(["    End of ListeObjets", "  End of PVObject pvShading"])
        arrays = [dict(subarray_id=plane["id"], orientation_id=plane["id"], pan_name="Panel.PAN",
                       ond_name="Unit.OND", n_mod_serie=15, n_string_ch=2, n_inverter=1, n_inv_mppt=2,
                       independent_mppt=True, pnom_ac_in_mppt=5) for plane in planes]
        if kind == "dual":
            for group, array in enumerate(arrays):
                array.update(n_mod_serie=10, n_string_ch=3, n_inv_mppt=3, power_sharing_inverter_id=group, pnom_ac_in_mppt=14)
        project = self.synthesize(orientations=planes, subarrays=arrays, shading_lines=shading)
        for suffix in ("prj", "vc0"):
            (self.projects / ("Base." + suffix.upper())).write_text(project[suffix + "_text"], encoding="utf-8", newline="")

    def revise(self, **options):
        spec = dict(source_project="Base.PRJ", source_variant="VC0", new_project="Copy.PRJ", new_variant="VC1",
                    objective="Compare tilts", year=2024, nominal_dc_power_kw=18, power_source="Schedule",
                    changes={"tilt": 2, "scene_conflict_policy": "block"}, declarations={"tilt_mode": "per_slope_increment"},
                    sensitivity_authorization="Owner study 4")
        return run_engineering_task(self.cli, self.store, **{**spec, **options})

    def test_tilt_preserves_mppt_allocation_by_physical_inverter(self):
        self.seed("dual")

        def readback(name, variant):
            rows = self.store.inspect_parameters(name, variant)["subarrays"]
            return [(row["inverter_state"]["PowerSharingInverterId"], row["inverter_state"]["PNomAC_InMPPT"]) for row in rows]

        expected = [(0, 14.0), (1, 14.0)]
        self.assertEqual(readback("Base.PRJ", "VC0"), expected)
        for dry_run in (True, False):
            result = self.revise(dry_run=dry_run, inverter_limit={"max_active_kw": 84, "source": "Plant schedule"})
            self.assertEqual(result["status"], "ready" if dry_run else "needs_review", result.get("issues"))
            rows = result["configuration_preview"]["subarrays"]
            self.assertEqual([(row["power_sharing_inverter_id"], row["pnom_ac_in_mppt"]) for row in rows], expected)
        self.assertEqual(readback("Copy.PRJ", "VC1"), expected)

    def test_native_tilt_round_trip(self):
        for kind in ("ground", "rows", "sheds", "single", "dual"):
            with self.subTest(kind=kind):
                self.seed(kind)
                result = self.revise(new_project=kind + ".PRJ", dry_run=False,
                                     inverter_limit={"max_active_kw": 8, "source": "Plant schedule"})
                self.assertEqual(result["status"], "needs_review", result.get("error") or result["issues"])
                saved = objects((self.projects / (kind + ".VC1")).read_text(encoding="utf-8-sig"))
                expected = [(22, -90), (30, 90)] if kind == "dual" else [(22, -90)]
                for types, tilt, azimuth in (({"pvOrient"}, "FieldTilt", "FieldAzim"),
                                             ({"pvShdArrayShed", "pvShdArrayTable"}, "DInclin", "DAzimut")):
                    if kind == "sheds" and tilt == "DInclin":
                        continue
                    if kind == "rows" and tilt == "DInclin":
                        expected = expected * 2
                    self.assertEqual([(float(row.one(tilt)[1]), float(row.one(azimuth)[1]))
                                      for row in saved if row.object_type in types], expected)
                manifest = Path(result["artifacts"]["manifest"]).name
                loaded = load_engineering_run(self.store, manifest)
                self.assertEqual(loaded["inverter_output_check"]["status"], "within_limit")
                ground = kind in ("ground", "rows", "sheds")
                self.assertEqual("roof_section_check" in loaded, not ground)
                check = loaded["ground_geometry_check" if ground else "roof_section_check"]
                self.assertTrue(check["readback_verified"])
                self.assertEqual(check["status"], "sensitivity_only")
                self.assertTrue(loaded["construction_withheld"])
                self.assertTrue(loaded["recommendation_withheld"])
                self.assertTrue(loaded["quotation_withheld"])
                if ground:
                    self.assertGreater(check["planes"][0]["clearance_m"], 0)
                else:
                    self.assertTrue(all(row["status"] == "unverified" for row in check["planes"]))
                if kind in ("rows", "dual"):
                    delivery = export_engineering_delivery(self.store, manifest_name=manifest, output_name="Study.zip")
                    self.assertEqual(delivery["status"], "ready", delivery["issues"])
                    self.assertEqual(delivery["ground_geometry_check" if ground else "roof_section_check"], check)
                    self.assertTrue(delivery["review_required"])

    def test_physical_stops_and_documented_absolute_tilt(self):
        for kind in ("ground", "rows", "sheds"):
            self.seed(kind, pitch=1.9)
            ready = self.revise(changes={"tilt": 22}, declarations={}, sensitivity_authorization=None)
            self.assertEqual(ready["status"], "ready", ready["issues"])
            self.assertEqual(ready["ground_geometry_check"]["status"], "verified")
            blocked = self.revise(changes={"tilt": 5}, declarations={})
            self.assertEqual(blocked["status"], "blocked")
            self.assertIn("pitch", str(blocked["issues"]).lower())
        self.seed("dual")
        sections = {"1": section(), "2": section(source="West section", tilt_deg=28)}
        for options in ({"roof_section": section()}, {"sensitivity_authorization": None},
                        {"declarations": {"roof_sections": {"1": section()}}},
                        {"declarations": {"roof_sections": {"1": section(), "2": section()}}},
                        {"declarations": {"tilt_mode": "approximate"}},
                        {"changes": {"tilt": 2, "azimuth": 0}}, {"changes": {"tilt": 65}},
                        {"sensitivity_authorization": "denied"}):
            with self.subTest(options=options):
                self.assertEqual(self.revise(**options)["status"], "blocked")
        result = self.revise(changes={"tilt": 24}, declarations={"roof_sections": sections},
                             sensitivity_authorization=None, dry_run=False)
        self.assertTrue(result["native_consumption_verified"], result.get("error") or result["issues"])
        check = result["roof_section_check"]
        self.assertEqual(check["status"], "compliant")
        self.assertEqual([row["native_tilt_deg"] for row in check["planes"]], [24, 24])
        path = Path(result["artifacts"]["manifest"])
        run = json.loads(path.read_text(encoding="utf-8"))
        run["roof_section_check"]["planes"][1]["source"] = "Other drawing"
        path.write_text(json.dumps(run), encoding="utf-8")
        with self.assertRaises(ValueError):
            load_engineering_run(self.store, path.name)

    def test_changed_shading_angle_during_execution_invalidates_readback(self):
        self.seed("dual")
        simulate = self.cli.run_simulation

        def drift(*args, **kwargs):
            target = self.projects / "Copy.VC1"
            target.write_bytes(target.read_bytes().replace(b"DInclin=30.000000", b"DInclin=28.000000"))
            return simulate(*args, **kwargs)

        with patch.object(self.cli, "run_simulation", side_effect=drift):
            result = self.revise(dry_run=False)
        self.assertEqual(result["status"], "failed")
        self.assertFalse(result["native_consumption_verified"])
        self.assertFalse(result["roof_section_check"]["readback_verified"])
