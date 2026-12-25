import tempfile
import unittest
from pathlib import Path

from pvsyst_auto.components._ond_text import extract_ond
from pvsyst_auto.components.builder import _build_zero_template_candidate, build_sourced_component
from pvsyst_auto.components.editor import curve_inventory
from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.project.paths import create_isolated_workspace
from pvsyst_auto.project.synthesize import synthesize_project_and_variant
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.workflows._fixed_design import check_fixed_readback, normalize_fixed


class ActiveCurveTests(unittest.TestCase):
    def build(self, points):
        values = {key: [{"value": value, "unit": unit}] for key, value, unit in (
            ("PNomConv", 8, "kW"), ("PMaxOUT", 9, "kW"), ("VMppMin", 180, "V"),
            ("VMPPMax", 850, "V"), ("VAbsMax", 1000, "V"), ("PSeuil", 60, "W"))}
        return _build_zero_template_candidate(
            "OND", manufacturer="Lab", model="Converter", source_note="Bench data", values=values,
            advanced_physics={"input_output_points_w": points})

    def test_distinct_active_and_apparent(self):
        fields, meta = extract_ond("Nominal AC power 8 kW\nMaximum continuous active power 9 kW\n"
                                   "Maximum apparent power 10 kVA\nGrid export limit 7 kW")
        self.assertEqual((8, 9), (fields["PNomConv"][0], fields["PMaxOUT"][0]))
        self.assertEqual(10, meta["max_apparent_power"]["value"])
        self.assertNotIn("PMaxOUT", extract_ond("Maximum continuous active power 10 kVA")[0])

    def test_file_curve_preserves_pre_limit_points_and_ratings(self):
        points = [[60, 0], [1000, 950], [5000, 4900], [9600, 9300]]
        text, meta, _, _, _ = self.build(points)
        inventory = curve_inventory("OND", text)
        self.assertEqual("file", inventory["control"]["source"])
        self.assertEqual(meta["flags"], inventory["control"]["flags"])
        self.assertEqual(points, inventory["items"][0]["points"])
        for field in ("PNomConv=8.000", "PMaxOUT=9.000", "PSeuil=60.00", "PInEffMax=5000.000"):
            self.assertIn(field, text)
        self.assertIn("not certified", meta["curve_basis"])

    def test_invalid_curve_is_not_silently_repaired(self):
        for first, last in (([61, 0], [9600, 9300]), ([60, 1], [9600, 9300]),
                            ([60, 0], [9000, 8950]), ([60, 0], [9200, 9300])):
            with self.subTest(first=first, last=last), self.assertRaises(ValueError):
                self.build([first, [1000, 950], [5000, 4900], last])

    def test_sourced_build_warns_when_maximum_does_not_enable_overload(self):
        ratings = [("PNomConv", 8, "kW"), ("PMaxOUT", 9, "kW"), ("VMppMin", 180, "V"),
                   ("VMPPMax", 850, "V"), ("VAbsMax", 1000, "V"), ("PSeuil", 60, "W")]
        declarations = [dict(field=key, value=value, unit=unit, source_id="lab", excerpt=f"{key}: {value} {unit}",
                             source_value_text=str(value), source_unit_text=unit) for key, value, unit in ratings]
        sources = {"lab": dict(kind="manufacturer", model="Inv-A", title="Lab Inv-A ratings",
                               locator="Ratings sheet", text="Lab Inv-A\n" + "\n".join(
                                   row["excerpt"] for row in declarations))}
        with tempfile.TemporaryDirectory() as directory:
            store = ComponentStore(create_isolated_workspace(Path(directory)))
            result = build_sourced_component(
                store, component_type="OND", new_name="Device.OND", manufacturer="Lab", model="Inv-A",
                sources=sources, declarations=declarations, acknowledge_inherited_model=True, dry_run=False,
                advanced_physics={"input_output_points_w": [[60, 0], [1000, 950], [5000, 4900], [9600, 9300]]})
            self.assertTrue(result["component_created"], result["issues"])
            report = store.inspect("OND", "Device.OND", "workspace")
            limitations = report["source_evidence"]["limitations"]
            self.assertTrue(any("overload is not enabled" in item for item in limitations))
            self.assertTrue(any("pre-limit W/W" in item for item in limitations))


class SharedStageTests(unittest.TestCase):
    def setUp(self):
        self.row = dict(n_mod_serie=16, n_string_ch=12, n_inv_mppt=6, n_inverter=2,
                        strings_per_mppt=[2] * 6, inverter_id="Bank", power_sharing_inverter_id=0)

    def test_one_shared_bank_preserves_ports_and_strings(self):
        spec = normalize_fixed({"subarrays": [self.row]})
        members = spec["subarrays"]
        self.assertEqual([2, 4], [row["n_inv_mppt"] for row in members])
        self.assertEqual(12, sum(row["n_string_ch"] for row in members))
        self.assertEqual([2] * 6, sum((row["strings_per_mppt"] for row in members), []))
        self.assertEqual(spec, normalize_fixed(spec))
        self.assertEqual((6, 12), (self.row["n_inv_mppt"], self.row["n_string_ch"]))

    def test_without_sharing_no_new_group(self):
        row = dict(self.row, power_sharing_inverter_id=-1)
        self.assertEqual([row], normalize_fixed({"subarrays": [row]})["subarrays"])
        for change in ({"independent_mppt": False}, {"n_inverter": 6}, {"n_inverter": 4}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                normalize_fixed({"subarrays": [dict(self.row, **change)]})

    def test_shared_native_readback_survives_tilt_revision(self):
        members = normalize_fixed({"subarrays": [self.row]})["subarrays"]
        rows = [dict(row, subarray_id=index, orientation_id=1, independent_mppt=True,
                     pnom_ac_in_mppt=4.0) for index, row in enumerate(members, 1)]
        pair = synthesize_project_and_variant(subarrays=rows, pan_name="Module.PAN", ond_name="Device.OND")
        with tempfile.TemporaryDirectory() as directory:
            workspace = create_isolated_workspace(Path(directory))
            store = VariantStore(workspace, ComponentStore(workspace))
            project = workspace / "Projects" / "Array.PRJ"
            project.write_bytes(pair["prj_text"].encode())
            variant = project.with_suffix(".VC0")
            variant.write_bytes(pair["vc0_text"].encode())

            def verify(tilt):
                evidence = {}
                check_fixed_readback(store, project.name, "VC0", tilt=tilt, azimuth=0, pan="Module.PAN",
                                     ond="Device.OND", rows=rows, losses={}, evidence=evidence)
                self.assertTrue(evidence["saved_readback"]["verified"])
                self.assertFalse(evidence["saved_readback"]["effect_verified"])

            verify(25)
            parameters = store.inspect_parameters(project.name, "VC0", include_topology=True)
            parent, = parameters["topology"]["roots"][0]["children"]
            self.assertEqual("2", parent["nelements"]["value"])
            store.update_parameters(project.name, "VC0", expected_sha256=parameters["sha256"],
                                    orientation_updates={"FieldTilt": 27})
            verify(27)
            original = variant.read_bytes()
            for before, after in ((b"$001E0502", b"$001E0402"), (b"PNomAC_InMPPT=4.00", b"PNomAC_InMPPT=4.01")):
                variant.write_bytes(original.replace(before, after, 1))
                with self.subTest(before=before), self.assertRaises(ValueError):
                    verify(27)
