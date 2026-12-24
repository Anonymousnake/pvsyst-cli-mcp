"""Blind M4 regressions for component evidence, project intake and reporting (036–040)."""
from __future__ import annotations

import hashlib
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pvsyst_auto._response_compact import compact_house_response
from pvsyst_auto.api import context as api_context
from pvsyst_auto.api import projects as api_projects
from pvsyst_auto.api import results as api_results
from pvsyst_auto.api.schemas_scene import HouseTaskRequest
from pvsyst_auto.components.single_diode import synthesize_ond_from_datasheet, synthesize_pan_from_datasheet
from pvsyst_auto.components.store import ComponentStore, electrical_inventory
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.workflows._house_capacity import inverter_capacity
from pvsyst_auto.workflows._house_sources import resolve_house_design_sources
from pvsyst_auto.workflows._report_meter import build_meter_report_bundle
from pvsyst_auto.workflows.design_facts import resolve_design_facts
from pvsyst_auto.workflows.house_auto import hydrate_house_auto_layout
from tests._pdf_stub import ensure_pypdf_or_stub
from tests.unit.components.test_v093_pdf_multicolumn_datasheets import (
    _build_pdf_bytes,
    _huawei_3model_ond_items,
    _positioned_stream,
)
from tests.unit.workflows.test_v093_multisource_extraction import _ascii_dxf, _lwpoly, _resolved_values


HUAWEI_MODEL = "SUN2000-100KTL-M2"
HUAWEI_OND = """Huawei Technologies Co., Ltd.
Model | SUN2000-100KTL-M2 | SUN2000-115KTL-M2
Rated AC Active Power | 100 kW | 115 kW
Max. AC Active Power | 110 kW | 125 kW
Rated Output Voltage | 400 V 3-phase
MPPT Operating Voltage Range | 200 V ~ 1000 V
Max. Input Voltage | 1100 V
Number of MPPTs | 10 | 12
Max. Input Current per MPPT | 30 A | 32 A
Max. Efficiency | 98.8% | 98.8%
European Weighted Efficiency | 98.6% | 98.6%
"""

METER_REQUEST = {
    "csv_name": "meter_2023.csv",
    "folder": "UserData",
    "boundary": "grid_ac",
    "timestamp_column": "timestamp",
    "value_column": "energy_kwh",
    "unit": "kWh",
    "step_minutes": 60,
    "timestamp_label": "start",
    "timezone": "+08:00",
    "simulation_timezone": "+08:00",
}


class WorkspaceTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name)
        for folder in ("ComposPV/PVmodules", "ComposPV/Inverters", "Results", "UserHourly", "UserData", "Meteo", "Projects"):
            (self.workspace / folder).mkdir(parents=True)
        self.components = ComponentStore(self.workspace)
        self.cli = SimpleNamespace(workspace=self.workspace)


class Blind036DerivedIdcMaxTests(WorkspaceTest):
    def build(self, *, model=HUAWEI_MODEL, **kwargs):
        if "datasheet_name" not in kwargs:
            kwargs.setdefault("datasheet_text", HUAWEI_OND)
        with patch.object(api_projects, "components", return_value=self.components), \
                patch.object(api_projects, "cli", return_value=self.cli):
            return api_projects.pvsyst_build_sourced_component(
                "OND", "Huawei_v094.OND", "Huawei", model, verbose=True, **kwargs,
            )

    def test_written_ond_derives_300_a_as_a_default_not_a_cited_total(self):
        built = self.build(dry_run=False, acknowledge_inherited_model=True)
        self.assertEqual(built["issues"], [])
        self.assertTrue(built["component_created"])
        derived = built["defaulted_fields"]["IDCMax"]
        self.assertEqual((derived["value"], derived["unit"]), (300, "A"))
        self.assertIn("derived from cited NbMPPT (10)", derived["reason"])
        self.assertIn("30 A", derived["reason"])
        self.assertNotIn("IDCMax", built.get("missing_critical_fields", []))
        status = built["source_evidence"]["field_status"]
        self.assertEqual(status["NbMPPT"], "cited_exact_model")
        self.assertEqual(status["IDCMax"], "defaulted")
        self.assertNotIn("IDCMax", {entry["field"] for entry in built["provenance"]})
        ond = self.workspace / "ComposPV/Inverters/Huawei_v094.OND"
        field = electrical_inventory("OND", ond.read_text(encoding="utf-8"))["fields"]["IDCMax"]
        self.assertEqual((field["status"], field["value"]), ("declared", 300))

    def test_second_column_uses_its_own_mppt_count_and_current(self):
        preview = self.build(model="SUN2000-115KTL-M2")
        self.assertEqual(preview["issues"], [])
        self.assertEqual(preview["defaulted_fields"]["IDCMax"]["value"], 12 * 32)
        self.assertFalse(preview["component_created"])

    def test_userdata_pdf_uses_selected_model_and_not_short_circuit_rating(self):
        path = self.workspace / "UserData/Huawei.pdf"
        path.write_bytes(_build_pdf_bytes([_positioned_stream(_huawei_3model_ond_items())]))
        with ensure_pypdf_or_stub():
            preview = self.build(model="SUN2000-125KTL-M2", datasheet_name=path.name)
        self.assertEqual(preview["issues"], [])
        self.assertEqual(preview["defaulted_fields"]["IDCMax"]["value"], 12 * 30)
        self.assertEqual(preview["source_evidence"]["field_status"]["IDCMax"], "defaulted")

    def test_cited_total_overrides_the_inference(self):
        preview = self.build(datasheet_text=HUAWEI_OND + "Max DC Input Current | 280 A | 350 A\n")
        self.assertEqual(preview["issues"], [])
        self.assertNotIn("IDCMax", preview["defaulted_fields"])
        self.assertEqual(preview["source_evidence"]["field_status"]["IDCMax"], "cited_exact_model")
        current = next(entry for entry in preview["provenance"] if entry["field"] == "IDCMax")
        self.assertEqual(current["value"], 280)

    def test_no_per_mppt_current_or_no_cited_count_keeps_critical_warning(self):
        for label in ("Max. Input Current per MPPT", "Number of MPPTs"):
            with self.subTest(missing=label):
                text = "\n".join(row for row in HUAWEI_OND.splitlines() if not row.startswith(label))
                preview = self.build(datasheet_text=text)
                self.assertEqual(preview["defaulted_fields"]["IDCMax"]["value"], 0)
                self.assertIn("IDCMax", preview["missing_critical_fields"])

    def test_manual_count_override_does_not_reuse_inferred_current(self):
        excerpt = f"{HUAWEI_MODEL} Number of MPPTs: 8"
        source = api_projects.SourceTextRequest(
            kind="manufacturer", title="MPPT count revision", locator="p.1", model=HUAWEI_MODEL, text=excerpt,
        )
        count = api_projects.SourceDeclarationRequest(
            field="NbMPPT", value=8, unit="count", source_id="revision", excerpt=excerpt,
            source_value_text="8", source_unit_text="",
        )
        preview = self.build(sources={"revision": source}, declarations=[count])
        self.assertEqual(preview["issues"], [])
        self.assertEqual(preview["defaulted_fields"]["IDCMax"]["value"], 0)
        self.assertIn("IDCMax", preview["missing_critical_fields"])


class Blind037UserDataMeterTests(WorkspaceTest):
    def test_userdata_allowed_only_for_meter_csvs(self):
        request = api_results.MeterComparisonRequest(**METER_REQUEST)
        self.assertEqual(request.folder, "UserData")
        with patch.object(api_context, "cli", return_value=self.cli):
            path = api_context.result_path(request.folder, request.csv_name, allow_user_data=True)
            self.assertEqual(path, (self.workspace / "UserData/meter_2023.csv").resolve())
            for folder in ("Results", "UserHourly"):
                self.assertEqual(api_context.result_path(folder, "sim.csv"), (self.workspace / folder / "sim.csv").resolve())
            with self.assertRaisesRegex(ValueError, "Results folder must be Results or UserHourly"):
                api_results.pvsyst_read_results("sim.csv", folder="UserData")
            with self.assertRaisesRegex(ValueError, "Results folder must be Results or UserHourly"):
                api_results.pvsyst_read_results("sim.csv", compare_to="base.csv", compare_folder="UserData")
            for folder, name in (("Projects", "meter.csv"), ("UserData", "../meter.csv"), ("UserData", "meter.txt")):
                with self.subTest(folder=folder, name=name), self.assertRaises(ValueError):
                    api_context.result_path(folder, name, allow_user_data=True)

    def test_quality_screened_userdata_comparison_can_feed_report_directly(self):
        (self.workspace / "Results/sim_2023.csv").write_text(
            "PVsyst Simulated hourly file\ndate;E_Grid;GlobInc;PR\n;kW;W/m2;ratio\n"
            "01/01/23 00:00;0.0;0.0;0.0\n01/01/23 01:00;10.0;200.0;0.82\n"
            "01/01/23 02:00;20.0;400.0;0.84\n01/01/23 03:00;30.0;600.0;0.85\n", encoding="utf-8",
        )
        (self.workspace / "UserData/meter_2023.csv").write_text(
            "timestamp,energy_kwh,quality\n2023-01-01 00:00:00,0.0,1\n2023-01-01 01:00:00,9.5,1\n"
            "2023-01-01 02:00:00,0.0,0\n2023-01-01 03:00:00,28.5,1\n", encoding="utf-8",
        )
        request = api_results.MeterComparisonRequest(**METER_REQUEST, quality_column="quality", invalid_quality_values=[0])
        with patch.object(api_context, "cli", return_value=self.cli):
            result = api_results.pvsyst_read_results("sim_2023.csv", meter_comparison=request)
        comparison = result["meter_comparison"]
        self.assertEqual(comparison["meter"]["folder"], "UserData")
        self.assertEqual(comparison["expected_intervals"], 4)
        self.assertEqual(comparison["paired_intervals"], 3)
        self.assertEqual(comparison["excluded_intervals"], 1)
        self.assertEqual(comparison["meter"]["excluded_samples_by_reason"], {"invalid_quality_value": 1})
        self.assertEqual(comparison["metrics"]["meter_kwh"], 38)
        panel = build_meter_report_bundle(meter_comparison=result).comparison
        self.assertEqual((panel.matched_intervals, panel.excluded_intervals), (3, 1))

    def resolve_csv(self, text, **spec):
        path = self.workspace / "UserData/meter.csv"
        path.write_text(text, encoding="utf-8")
        entry = {"id": "meter", "kind": "meter", "path": "UserData/meter.csv"}
        _, report = resolve_design_facts(self.workspace, {**spec, "design_sources": {"sources": [entry]}})
        self.assertEqual(report["sources"][0]["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
        return report

    def test_full_year_timeseries_is_summarized_and_flags_weather_mismatch(self):
        start = datetime(2023, 1, 1)
        rows = [f"{start + timedelta(hours=hour)},12.5,1" for hour in range(8760)]
        report = self.resolve_csv("timestamp,energy_kwh,quality\n" + "\n".join(rows), year=2024)
        summary = report["sources"][0]
        self.assertEqual(summary["row_count"], 8760)
        self.assertEqual(summary["timestamp_column"], "timestamp")
        self.assertEqual(summary["detected_years"], [2023])
        self.assertEqual(_resolved_values(report)["meter_year"], 2023)
        self.assertIn("weather_vs_meter_year", {impact["rule"] for impact in report["conflict_impacts"]})
        self.assertIn("meter_year", {issue["field"] for issue in report["issues"]})

    def test_semicolon_bom_nonfirst_timestamp_and_two_digit_dates(self):
        report = self.resolve_csv("\ufeffenergy;Date;quality\n5;01/01/23 00:00;1\n\n6;02/01/2023 00:00;1\n", year=2023)
        self.assertEqual(report["issues"], [])
        summary = report["sources"][0]
        self.assertEqual((summary["row_count"], summary["timestamp_column"], summary["detected_years"]), (2, "Date", [2023]))
        self.assertEqual(_resolved_values(report)["meter_year"], 2023)

    def test_only_complete_end_labelled_year_absorbs_next_january_midnight(self):
        start = datetime(2023, 1, 1)
        rows = [f"{(start + timedelta(hours=hour)).isoformat(timespec='minutes')}+08:00,1" for hour in range(1, 8761)]
        report = self.resolve_csv("timestamp,meter_kwh\n" + "\n".join(rows), year=2024)
        self.assertEqual(report["sources"][0]["detected_years"], [2023])
        self.assertEqual(report["sources"][0]["timestamp_label"], "end")
        self.assertEqual(_resolved_values(report)["meter_year"], 2023)
        self.assertIn("weather_vs_meter_year", {item["rule"] for item in report["conflict_impacts"]})
        del rows[4000]
        incomplete = self.resolve_csv("timestamp,meter_kwh\n" + "\n".join(rows))
        self.assertEqual(incomplete["sources"][0]["detected_years"], [2023, 2024])
        self.assertNotIn("meter_year", incomplete["resolved"])

    def test_multi_year_or_unrecognized_timestamps_warn_without_resolving_a_year(self):
        for rows, years in (("2023-12-31 23:00:00,5\n2024-01-01 00:00:00,6", [2023, 2024]), ("unknown,7", [])):
            with self.subTest(years=years):
                report = self.resolve_csv("timestamp,energy_kwh\n" + rows)
                self.assertEqual(report["issues"], [])
                self.assertEqual(report["sources"][0]["detected_years"], years)
                self.assertNotIn("meter_year", report["resolved"])
                self.assertTrue(any("year" in warning["message"].lower() for warning in report["warnings"]))

    def test_key_value_meter_csv_still_binds_facts(self):
        report = self.resolve_csv("field,value,unit\nmeter_year,2023,\nannual_load_kwh,120000,kWh\n")
        self.assertEqual(report["issues"], [])
        values = _resolved_values(report)
        self.assertEqual((values["meter_year"], values["annual_load_kwh"]), (2023, 120000))
        self.assertNotIn("detected_years", report["sources"][0])

    def test_date_in_first_column_with_custom_heading(self):
        report = self.resolve_csv("reading;energy\n2023-06-20 14:00;1\n")
        self.assertEqual(report["sources"][0]["timestamp_column"], "reading")
        self.assertEqual(_resolved_values(report)["meter_year"], 2023)


class RooftopTests(WorkspaceTest):
    def setUp(self):
        super().setUp()
        self.store = VariantStore(self.workspace, self.components)
        pan, _ = synthesize_pan_from_datasheet(
            manufacturer="Lab", model="580W", pnom_w=580.0, vmp_v=44.10, imp_a=13.15,
            voc_v=52.20, isc_a=14.00, width_m=1.134, height_m=2.278, depth_m=0.030, weight_kg=31.0,
            n_cells_s=72, n_cells_p=2, n_diode=3, vmax_iec_v=1500.0, vmax_ul_v=1500.0,
        )
        ond, _ = synthesize_ond_from_datasheet(
            manufacturer="Lab", model="100kW", pnom_ac_kw=100.0, pmax_ac_kw=110.0,
            vmpp_min_v=200.0, vmpp_max_v=1000.0, vabs_max_v=1100.0, vout_ac_v=400.0,
            phases=3, nb_mppt=10, nb_inputs=20, idc_max_a=300.0, effic_max_pct=98.8, effic_euro_pct=98.6,
        )
        (self.workspace / "ComposPV/PVmodules/Lab_580W.PAN").write_text(pan, encoding="utf-8")
        (self.workspace / "ComposPV/Inverters/Lab_100kW.OND").write_text(ond, encoding="utf-8")
        self.request = {
            "purpose": "new_design", "new_project": "FactoryRoof.PRJ", "year": 2024,
            "weather_manifest_name": "weather_2024.json", "pan_name": "Lab_580W.PAN", "ond_name": "Lab_100kW.OND",
        }

    def drawing(self, name="roof", *, exclusions=False):
        shapes = [_lwpoly("ROOF_BOUNDARY", [(0, 0), (60, 0), (60, 35), (0, 35)])]
        if exclusions:
            shapes.append(_lwpoly("EXCLUSION_HVAC", [(10, 10), (15, 10), (15, 15), (10, 15)]))
        path = f"UserData/{name}.dxf"
        (self.workspace / path).write_text(_ascii_dxf(shapes), encoding="utf-8")
        return {"id": name, "kind": "layout", "path": path}

    def test_unique_dxf_binds_geometry_and_manifest_replaces_weather_questions(self):
        layers = {"boundary": "ROOF_BOUNDARY", "exclusions": "EXCLUSION_HVAC"}
        drawing = dict(self.drawing(exclusions=True), dxf_unit_scale=1.0, dxf_layers=layers)
        brief = {"id": "brief", "kind": "design", "text": "Parapet height: 0.9 m\nTilt: 10 deg\nAzimuth: 0 deg\n"}
        request = dict(self.request, design_sources={"sources": [drawing, brief]})
        validated = HouseTaskRequest.model_validate(request).model_dump(exclude_none=True)
        resolved, report = resolve_house_design_sources(self.store, validated)
        self.assertEqual(report["issues"], [])
        roof = resolved["auto_layout"]["roof"]
        self.assertEqual(roof["dxf_name"], "roof.dxf")
        self.assertEqual(roof["dxf_layers"], layers)
        self.assertEqual(roof["dxf_unit_scale"], 1.0)
        self.assertEqual(roof["parapet_height_m"], 0.9)
        self.assertFalse({"length_m", "width_m"}.intersection(roof))
        self.assertEqual(report["applied"]["auto_layout.roof.dxf_name"], "roof.dxf")
        self.assertFalse({"weather.sit_name", "weather.met_name"}.intersection(item["field"] for item in report["questions"]))
        self.assertNotIn("obstacle_count", {item["field"] for item in report["warnings"]})
        self.assertEqual(HouseTaskRequest.model_validate(resolved).auto_layout.roof.dxf_name, "roof.dxf")

    def test_dxf_overrides_require_a_drawing_and_positive_scale(self):
        for path, scale in (("UserData/brief.txt", 1.0), ("UserData/roof.dxf", 0.0)):
            source = {"id": "drawing", "kind": "layout", "path": path, "dxf_unit_scale": scale}
            with self.subTest(path=path), self.assertRaises(ValueError):
                HouseTaskRequest.model_validate(dict(self.request, design_sources={"sources": [source]}))

    def test_explicit_rectangle_and_multiple_drawings_prevent_auto_binding(self):
        first, second = self.drawing(), self.drawing("other")
        for sources, layout in (([first], {"roof": {"length_m": 60, "width_m": 35}}), ([first, second], {})):
            with self.subTest(layout=layout):
                request = dict(self.request, design_sources={"sources": sources}, auto_layout=layout)
                resolved, report = resolve_house_design_sources(self.store, request)
                self.assertNotIn("dxf_name", resolved["auto_layout"].get("roof", {}))
                self.assertNotIn("auto_layout.roof.dxf_name", report.get("applied", {}))

    def test_hydrated_roof_reports_ac_inventory_in_both_compact_summaries(self):
        request = dict(self.request, auto_layout={
            "mode": "roof_flat_tilted", "roof": {"length_m": 60, "width_m": 35, "parapet_height_m": 0.5},
            "tilt_deg": 10.0, "azimuth_deg": 0.0, "modules_per_string": 18,
        })
        hydrated, summary = hydrate_house_auto_layout(self.store, self.components, request)
        self.assertGreater(summary["inverter_count"], 0)
        self.assertEqual(summary["installed_ac_kw"], summary["inverter_count"] * 100.0)
        self.assertEqual(summary["dc_ac_ratio"], round(summary["installed_dc_kw"] / summary["installed_ac_kw"], 4))
        compact = compact_house_response(
            {"status": "preview", "auto_layout_summary": summary, "plan": {"source": hydrated}},
            verbose=False,
        )
        for section in ("capacity_summary", "scene_summary"):
            for key in ("inverter_count", "installed_ac_kw", "dc_ac_ratio"):
                self.assertEqual(compact[section][key], summary[key])

    def test_shared_group_zero_counted_once_and_missing_ratings_never_give_partial_totals(self):
        rows = [{"n_inverter": 2, "power_sharing_inverter_id": 0}] * 2 + [
            {"n_inverter": 1}, {"n_inverter": 1, "ond_name": "50.OND"},
        ]
        limits = {"100.OND": {"pnom_ac_kw": 100}, "50.OND": {"pnom_ac_kw": 50}}
        self.assertEqual(inverter_capacity(rows, "100.OND", 420, limits.get),
                         {"inverter_count": 4, "installed_ac_kw": 350, "dc_ac_ratio": 1.2})
        del limits["50.OND"]
        self.assertEqual(inverter_capacity(rows, "100.OND", 420, limits.get), {"inverter_count": 4})

    def test_partial_chinese_sld_high_dc_to_export_and_clean_dxf(self):
        _, report = resolve_design_facts(self.workspace, {"design_sources": {"sources": [
            {"id": "brief", "kind": "design", "text": "光伏装机容量：10 MW\n并网容量：3 MW\nModule STC power: 580 Wp\n"},
            self.drawing(),
            {"id": "sld", "kind": "single_line", "text": "1#逆变器 MPPT1: 2串×18块\n1#逆变器 MPPT2: 2串×18块\n"},
        ]}})
        impact = next(item for item in report["conflict_impacts"] if item["rule"] == "ambiguous_capacity")
        dc = next(item for item in impact["impact_scenarios"] if item["interpretation"] == "dc_mwp")
        self.assertIn("behind-the-meter self-consumption or BESS", dc["grid_match_note"])
        self.assertIn("3.33x", dc["grid_match_note"])
        warnings = {item["field"]: item["message"] for item in report["warnings"]}
        self.assertIn("72 modules", warnings["string_connection"])
        self.assertIn("partial block", warnings["string_connection"])
        self.assertIn("0 obstacles", warnings["obstacle_count"])


class Blind040ReportMeterTests(unittest.TestCase):
    def test_request_shapes_direct_callers_to_computed_output(self):
        for request in (METER_REQUEST, {"timestamp_column": "time", "value_column": "energy"},
                        {"csv_name": "meter.csv", "step_minutes": 60, "timestamp_label": "start"}):
            for payload in (request, {"meter_comparison": request}):
                with self.subTest(payload=payload), self.assertRaisesRegex(ValueError, "pvsyst_read_results"):
                    build_meter_report_bundle(meter_comparison=payload)

    def test_computed_zero_pairs_remains_not_assessed(self):
        payload = dict(METER_REQUEST, status="no_complete_pairs", matched_intervals=0, expected_intervals=24)
        self.assertEqual(build_meter_report_bundle(meter_comparison=payload).overall_status, "not_assessed")
