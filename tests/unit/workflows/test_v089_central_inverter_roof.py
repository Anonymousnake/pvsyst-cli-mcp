"""Current-limited central inverter and physical connector regressions (BLIND-010)."""
from pathlib import Path
import tempfile
import unittest

from pvsyst_auto.components.single_diode import synthesize_ond_from_datasheet, synthesize_pan_from_datasheet
from pvsyst_auto.engineering.wiring_search import solve_wiring
from pvsyst_auto.workflows.house import run_house_task
from pvsyst_auto.workflows.house_auto import _validate_pan_ond_envelope, hydrate_house_auto_layout
from tests._fixtures import write_utf8_crlf
from tests.unit.workflows.test_roof_auto_layout import _seed_roof_workspace


class CentralInverterTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws, self.comp, self.store, self.cli = _seed_roof_workspace(Path(tmp.name))
        pan = synthesize_pan_from_datasheet(
            manufacturer="Sharp", model="NU-U235F2", pnom_w=235, isc_a=8.6, voc_v=37,
            imp_a=7.84, vmp_v=30, width_m=0.994, height_m=1.64,
        )[0]
        write_utf8_crlf(self.ws / "ComposPV/PVmodules/Sharp235.PAN", pan)
        self.ond()

    def ond(self, *, mppts=1, inputs=4, idc=270, kw=75, omit_current=False, vmpp_min=290):
        ond = synthesize_ond_from_datasheet(
            manufacturer="Satcon", model="PVS", pnom_ac_kw=kw, pmax_ac_kw=kw,
            vmpp_min_v=vmpp_min, vmpp_max_v=590, vabs_max_v=600, nb_mppt=mppts, nb_inputs=inputs,
            idc_max_a=idc, effic_max_pct=96.5, effic_euro_pct=96,
        )[0]
        if omit_current:
            ond = "\n".join(s for s in ond.splitlines() if not s.strip().startswith("IDCMax=")) + "\n"
        write_utf8_crlf(self.ws / "ComposPV/Inverters/PVS.OND", ond)

    def request(self, strings=26, explicit=False, **changes):
        request = dict(new_project="Building205.PRJ", variant_name="Central", year=2024,
                       site_name="RoofSite.SIT", met_name="RoofSite.MET", report_pdf=False,
                       pan_name="Sharp235.PAN", ond_name="PVS.OND", **changes)
        request["auto_layout"] = dict(
            roof=dict(length_m=74, width_m=44, eave_height_m=5.5, setback_m=.75),
            orientation="landscape", tilt_deg=10, azimuth_deg=0, pitch_m=1.4,
            modules_per_string=12, target_dc_kw=12 * strings * .235,
            max_table_columns=36, string_aligned_tables=True, latitude_deg=39.1354,
        )
        if explicit:
            request["subarrays"] = [dict(subarray_id=1, orientation_id=1, n_string_ch=strings,
                                         n_mod_serie=12, n_inverter=1, independent_mppt=False)]
        return request

    def hydrate(self, req):
        return hydrate_house_auto_layout(self.store, self.comp, req)

    def test_auto_and_explicit_nist_preflight(self):
        for explicit in (False, True):
            with self.subTest(explicit=explicit):
                req = self.request(explicit=explicit, electrical_basis={"max_dc_ac_ratio": 1.25})
                hyd, summary = self.hydrate(req)
                sub = hyd["subarrays"][0]
                self.assertEqual((sub["n_inverter"], sub["n_string_ch"], sub["n_mod_serie"]), (1, 26, 12))
                self.assertEqual(summary["total_modules"], 312)
                self.assertTrue(summary["external_dc_combiner_required"])
                result = run_house_task(self.store, self.comp, self.cli, request=req, dry_run=True)
                self.assertEqual(result["status"], "ready", result.get("issues"))
                message = next(x for x in result["warnings"] if "External DC combiner required" in x)
                for value in ("4 DC input terminal", "26 strings", "IDCMax=270 A"):
                    self.assertIn(value, message)

    def test_caller_drawn_roof_explicit_preflight(self):
        # Supply the finished geometry as caller data, with no auto_layout key.
        req, _ = self.hydrate(self.request(explicit=True))
        self.assertNotIn("auto_layout", req)
        result = run_house_task(self.store, self.comp, self.cli, request=req, dry_run=True)
        self.assertEqual(result["status"], "ready", result.get("issues"))
        self.assertTrue(any("4 DC input terminal" in w for w in result["warnings"]))
        req["subarrays"][0]["n_string_ch"] = 40
        blocked = run_house_task(self.store, self.comp, self.cli, request=req, dry_run=True)
        self.assertEqual(blocked["status"], "blocked")
        self.assertIn("capacity 33", str(blocked["issues"]))

    def test_hot_current_cap_and_explicit_overload(self):
        _, _, cap = _validate_pan_ond_envelope(
            self.store, self.comp, pan_name="Sharp235.PAN", ond_name="PVS.OND", n_mod_serie=12)
        self.assertEqual(cap, 33)  # 270 / (7.84 * 1.02); STC alone would allow 34
        _, _, inferred_cap = _validate_pan_ond_envelope(
            self.store, self.comp, pan_name="Sharp235.PAN", ond_name="PVS.OND", n_mod_serie=None)
        self.assertEqual(inferred_cap, cap)
        for n in (34, 40):
            with self.subTest(n=n), self.assertRaisesRegex(ValueError, "capacity 33"):
                self.hydrate(self.request(n, explicit=True))

    def test_standard_multi_mppt_vs_declared_common_bus(self):
        self.ond(mppts=4, inputs=8)
        req = self.request(24, explicit=True)
        req["subarrays"][0].update(independent_mppt=True, n_inv_mppt=4)
        for n, allowed in ((8, True), (12, False)):
            req["subarrays"][0]["n_string_ch"] = n  # 2 or 3 per MPPT without a common bus
            if allowed:
                self.hydrate(req)
            else:
                with self.assertRaisesRegex(ValueError, "MPPT/input capacity"):
                    self.hydrate(req)
        req["subarrays"][0]["n_string_ch"] = 24
        for common in (False, True):
            req["roof_evidence"] = {"dc_combiners": {"reported_count": 4, "common_dc_bus": common,
                                                     "reference": "site single-line"}}
            if not common:
                with self.assertRaisesRegex(ValueError, "MPPT/input capacity"):
                    self.hydrate(req)
            else:
                _, summary = self.hydrate(req)
                self.assertTrue(summary["external_dc_combiner_required"])
                req["subarrays"][0]["n_string_ch"] = 36  # 9 > floor(270/4/7.997)
                with self.assertRaisesRegex(ValueError, "MPPT/input capacity"):
                    self.hydrate(req)
                req["subarrays"][0]["n_string_ch"] = 24
                self.ond(mppts=4, inputs=8, omit_current=True)
                with self.assertRaisesRegex(ValueError, "MPPT/input capacity"):
                    self.hydrate(req)

    def test_no_combiner_warning_for_connector_count(self):
        _, summary = self.hydrate(self.request(4, explicit=True))
        self.assertFalse(summary.get("external_dc_combiner_required"))

    def test_no_combiner_hint_for_empty_voltage_window_or_search_limit(self):
        for vmpp_min, inputs in ((500, 4), (290, 100)):
            with self.subTest(vmpp_min=vmpp_min, inputs=inputs):
                self.ond(vmpp_min=vmpp_min, inputs=inputs, idc=1100, kw=260)
                result = solve_wiring(
                    self.store, pan_name="Sharp235.PAN", ond_name="PVS.OND", target_dc_kw=None,
                    wiring=dict(purpose="as_built", modules_per_string=12, module_count=12 * 101, inverter_count=1),
                )
                self.assertEqual(result["status"], "blocked")
                self.assertEqual(result["search"]["max_parallel_per_mppt"], inputs)
                self.assertNotIn("connector_cap_hint", result["search"])
                self.assertNotIn("wiring.combiner_boxes", [issue["field"] for issue in result["issues"]])

    def test_connector_count_never_overrides_declared_current(self):
        self.ond(idc=20, kw=10)
        with self.assertRaisesRegex(ValueError, "capacity 2"):
            self.hydrate(self.request(3, explicit=True))

    def test_basis_ratio_bounds_real_allocation_and_failure_message(self):
        self.ond(kw=60)
        req = self.request(29)  # 81.78/60=1.363; 29 prime -> no second integral allocation
        hyd, _ = self.hydrate(req)
        self.assertEqual(hyd["subarrays"][0]["n_inverter"], 1)
        req["electrical_basis"] = {"max_dc_ac_ratio": 1.25}
        with self.assertRaisesRegex(ValueError, r"required band \[0\.50, 1\.25\]"):
            self.hydrate(req)
        req["auto_layout"]["max_dc_ac_ratio"] = 1.4  # lower-level explicit allocation override
        self.assertEqual(self.hydrate(req)[0]["subarrays"][0]["n_inverter"], 1)


if __name__ == "__main__":
    unittest.main()
