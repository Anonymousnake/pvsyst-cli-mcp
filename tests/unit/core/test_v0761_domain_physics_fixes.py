"""Domain regressions for the 0.76.1 hardening release."""
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from pvsyst_auto.components.datasheet_extract import extract_datasheet_draft
from pvsyst_auto.components.single_diode import synthesize_pan_from_datasheet
from pvsyst_auto.components.store import _refit_pan
from pvsyst_auto.energy.storage import plan_tou_storage_schedule
from pvsyst_auto.engineering import diagnostics
from pvsyst_auto.engineering._storage_pr import evaluate_storage_pr_context
from pvsyst_auto.engineering.catalog_selection import _evaluate_ond_candidate
from pvsyst_auto.weather import acquisition, horizon


class DomainPhysicsFixes(TestCase):
    def test_100_mwp_100_kw_inverters_at_unity(self):
        # MPPT/voltage limits allow at most 20 modules x 10 strings x 500 W.
        hit, reasons = _evaluate_ond_candidate(
            pan_specs=dict(pnom_w=500, voc_v=50, vmp_v=40, imp_a=12.5, isc_a=13, vmax_iec_v=1500),
            pan_temps=(0, 0, 0), ond_id="100k", ond_norm={},
            ond_entry={"specs": dict(pnom_ac_kw=100, vmpp_min_v=780, vmpp_max_v=810, vabs_max_v=1000,
                                     nb_mppt=10, nb_inputs=20, idc_max_per_mppt_a=15, isc_max_per_mppt_a=16)},
            temp_plan=dict(design_min_ambient_c=25, min_operating_c=25, max_operating_c=25),
            bifacial_info={"current_factor": 1}, target_dc_kw=100_000, voltage_standard="IEC",
            min_dc_ac_ratio=0.95, max_dc_ac_ratio=1.30, capacity_tolerance_pct=0,
            ac_voltage_v=None, phases=None, orientation_count=1, scenario="utility",
        )
        self.assertIsNotNone(hit, reasons)
        self.assertEqual(hit["sizing"]["n_inverters"], 1000)
        self.assertEqual(hit["sizing"]["dc_ac_ratio"], 1.0)

    def test_negative_discharge_cannot_explain_critical_pr(self):
        units = {"GlobInc": "W/m²", "PR": "ratio", "EArray": "kWh", "E_Grid": "kWh", "EBatDis": "kWh"}
        vc = ["PVObject_SubArray=pvSubArray", "NModSerie=20", "NStringCh=10", "PVObject_Module=pvModule",
              "PNom=500", "End of PVObject pvModule", "End of PVObject pvSubArray"]
        for info in (None, {"grid_storage": {}}):
            with self.subTest(known=info is not None), patch.object(diagnostics, "RegularResultCsv") as reader, \
                    patch.object(diagnostics, "_variant_context", return_value=(info, {"vc_lines": vc})):
                csv = reader.return_value
                csv.units, csv.headers, csv.step_minutes = units, ["date", *units], 60
                csv.idx = {name: i for i, name in enumerate(units)}
                csv.iter_rows.return_value = [
                    (datetime(2021, 1, 1, 11), [1000, .3, 90, 30, 25], 1),
                    (datetime(2021, 1, 1, 12), [1000, .3, 90, 30, -1], 1),
                ]
                result = diagnostics.diagnose_simulation_csv("mock.csv")
                self.assertNotIn("storage_pr_metrics", result)
                low = next(f for f in result["findings"] if f["code"] == "PR_TOO_LOW")
                self.assertEqual(low["severity"], "critical")

    def test_unreadable_workspace_pan_never_uses_builtin(self):
        components = Mock()
        components._path.return_value.read_text.side_effect = PermissionError("unreadable")
        result = evaluate_storage_pr_context(
            has_grid_storage=True, store=SimpleNamespace(components=components),
            vc_lines=["PVObject_SubArray=pvSubArray", "NModSerie=20", "NStringCh=10",
                      "PVModule=demo.PAN", "End of PVObject pvSubArray"],
            egrid_kwh=30, earray_kwh=90, ebat_ch_kwh=40, ebat_dis_kwh=25, globinc_kwh_m2=1,
        )
        components._path.assert_called_once_with("PAN", "demo.PAN", "workspace")
        self.assertIsNone(result["pnom_dc_kwp"])
        self.assertIn("unreadable", result["pan_lookup_error"])

    def test_all_days_preserves_distinct_peak_windows(self):
        periods = [
            dict(name="work", hours=[18], day_type="weekday", import_rate=.8),
            dict(name="rest", hours=[12], day_type="weekend", import_rate=.5),
        ]
        opts = dict(tou_schedule=periods, charge_power_kw=10, default_import_rate=.1)
        plans = plan_tou_storage_schedule(**opts, day_type="all")["schedules_by_day_type"]
        for day, peak in (("weekday", 18), ("weekend", 12)):
            self.assertEqual(plans[day], plan_tou_storage_schedule(**opts, day_type=day))
            self.assertGreater(plans[day]["discharging_schedule_48"][2 * peak], 0)

    def test_all_days_common_schedule_retains_48_slots(self):
        plan = plan_tou_storage_schedule(tou_schedule=[dict(hours=[12], import_rate=.9)],
                                         charge_power_kw=10, day_type="all")
        self.assertEqual(len(plan["storage_updates"]["discharging_schedule_48"]), 48)

    def test_required_declarations_outside_source_window(self):
        for kind, head, tail, field in (
            ("PAN", "LONGi Monocrystalline Silicon\nModel: LP-600\nVmp: 44 V\nImp: 13.6 A\nVoc: 52 V\nIsc: 14.4 A",
             "Pmax: 600 W", "PNom"),
            ("BTR", "CATL LFP Battery Rack\nModel: BR-280\nNominal Voltage: 1000 V\nNominal Capacity: 280 Ah",
             "Nominal Energy: 280 kWh", "EnergyKWh"),
        ):
            with self.subTest(kind=kind):
                valid = extract_datasheet_draft(component_type=kind, datasheet_text=head + "\n" + tail)
                self.assertEqual(valid["status"], "ready", valid)
                draft = extract_datasheet_draft(component_type=kind, datasheet_text=head + "\n" + "x" * 24000 + "\n" + tail)
                self.assertIn(field, draft["extracted_fields"])
                self.assertNotEqual(draft["status"], "ready")
                self.assertIn(field, draft["missing_required_fields"])

    def test_absent_unit_is_not_a_citation(self):
        text = "LONGi Monocrystalline Silicon\nModel: LP-600\nVmp: 44 V\nImp: 13.6 A\nVoc: 52 V\nIsc: 14.4 A\nPmax: 600"
        draft = extract_datasheet_draft(component_type="PAN", datasheet_text=text)
        self.assertNotEqual(draft["status"], "ready")
        self.assertIn("PNom", draft["missing_required_fields"])

    def test_provisional_fit_does_not_patch_native_terms(self):
        text, _ = synthesize_pan_from_datasheet(
            manufacturer="ApexSolar", model="HiTOP-600", pnom_w=600, isc_a=14.3, voc_v=52,
            imp_a=13.55, vmp_v=44.3, width_m=1.134, height_m=2.382, n_cells_s=72, n_cells_p=2,
        )
        with patch("pvsyst_auto.components.single_diode.derive_single_diode_parameters",
                   return_value={"fallback": True}) as solve:
            for candidate in (text.replace("NCelS=72", ""), text.replace("mtSiMono", "mtCIS"), text):
                unchanged, fit = _refit_pan(candidate)
                self.assertFalse(fit["refitted"])
                self.assertEqual(unchanged, candidate)
            solve.assert_called_once()

    def test_pvgis_complete_label_and_minutes(self):
        for label in ("20150101:0060", "20150101:00xx", "20150101:0000Z", "20150101-0000", "00000101:0000"):
            with self.subTest(label=label), self.assertRaises(acquisition.WeatherAcquisitionError):
                acquisition._pvgis_timestamp(label, 2021)
        self.assertEqual(acquisition._pvgis_timestamp("20150101:0015", 2021), datetime(2021, 1, 1, 0, 15))

    def test_wrong_site_or_source_is_a_cache_miss(self):
        valid = dict(mode="none", points=[], latitude=46.2, longitude=6.15, source="pvgis_v5_3")
        for mismatch in (dict(latitude=46.3), dict(longitude=6.25), dict(source="other")):
            with patch.object(horizon, "_safe_cache_read", return_value={**valid, **mismatch}), \
                    patch.object(horizon, "_pvgis_horizon_get", side_effect=horizon.HorizonFetchError("cache miss")):
                with self.assertRaisesRegex(horizon.HorizonFetchError, "cache miss"):
                    horizon.fetch_pvgis_horizon(46.2, 6.15, cache_dir=Path("cache"))

    def test_bad_terrain_row_rejected_even_with_three_good_points(self):
        for bad in (None, [1, 2], [1, 2, 3, 4]):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "terrain_points"):
                horizon.normalize_horizon_spec(dict(mode="auto", terrain_points=[[0, 0, 1], [1, 0, 1], [0, 1, 3], bad]))

    def test_broken_configured_cache_is_not_silently_redirected(self):
        with patch("pvsyst_auto.project.paths.workspace_state_dir", side_effect=ValueError("unsafe state")):
            with self.assertRaisesRegex(horizon.HorizonFetchError, "unsafe state"):
                horizon._resolve_workspace_horizon_cache_with_boundary(Path("workspace"))
