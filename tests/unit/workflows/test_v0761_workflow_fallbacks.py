"""Regression tests for workflow safeguards and explicit advisory fallbacks."""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from pvsyst_auto.workflows import _cabling_feedback as cabling
from pvsyst_auto.workflows import _pareto_opt, repower, revision
from pvsyst_auto.workflows._bvh_surrogate import generate_clear_sky_meteo
from pvsyst_auto.workflows._shade_mppt import maybe_apply_shade_aware_mppt_synthesis
from pvsyst_auto.workflows.bess_optimize import optimize_bess_sizing
from pvsyst_auto.workflows.report import generate_report
from tests.unit.workflows.test_optimize import _write_pv_load_csv
from tests.unit.workflows.test_report import _write_report_csv


class WorkflowFallbackTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.ws = Path(temp.name)
        (self.ws / "Results").mkdir()

    def test_bess_stage_two_rejects_bad_project_before_listing(self):
        csv = _write_pv_load_csv(self.ws / "Results/base.csv", days=2)
        rejected = MagicMock()
        rejected._path.side_effect = ValueError("store rejected project")
        for store, name, message in ((None, "../Bad.PRJ", "without directories"),
                                     (rejected, "Safe.PRJ", "store rejected project")):
            with self.subTest(project=name), self.assertRaisesRegex(ValueError, message):
                optimize_bess_sizing(
                    workspace=self.ws, store=store, baseline_csv=csv.name, installed_dc_kw=100,
                    bess_kwh_values=[100], pcs_kw_values=[50], dry_run=True, verify_top_k=1,
                    tariff={"mode": "self_consumption_flat", "import_tariff": 1},
                    financial={"fixed_capex": 1000},
                    verify_config={"project": name, "source_variant": "VC0", "battery_file_name": "Cell.BTR",
                                   "battery_unit_kwh": 100, "variant_prefix": "VC"},
                )
        rejected._path.assert_called_once_with("Safe.PRJ")

    def _shade(self, preview, **opts):
        return maybe_apply_shade_aware_mppt_synthesis(
            None, kwargs=opts.get("kwargs", {}), synth_preview=preview, capacity_plan={},
            ond_info={}, spec={"shade_aware_mppt": True, **opts.get("spec", {})}, synthesize_fn=MagicMock(),
        )

    def test_parser_failure_reaches_empty_utility_summary(self):
        summary = {}
        with patch("pvsyst_auto.workflows.report_layout.extract_vc_layout_preview", side_effect=ValueError("bad geometry")):
            preview = self._shade({"utility_summary": summary, "vc0_text": "unreadable"})
        self.assertIs(preview["utility_summary"], summary)
        self.assertIn("bad geometry", summary["shade_aware_mppt"]["fallback_reason"])
        self.assertIn("bad geometry", summary["warnings"][0])
        self.assertFalse(summary["shade_aware_mppt"]["subarrays_written"])

    def test_invalid_group_counts_rejected_even_without_tables(self):
        for n in (1, 13, 2.5, True):
            with self.subTest(n=n), self.assertRaisesRegex(ValueError, "shade_mppt_groups"):
                self._shade({}, spec={"shade_mppt_groups": n})

    def test_no_synthetic_latitude_or_missing_terrain_in_wiring(self):
        for kwargs, expected in (({}, "latitude"), ({"terrain": {}, "site_latitude": 15}, "bad DEM")):
            summary = {"ground_3d_layout": {"tables": [{}, {}]}}
            with patch("pvsyst_auto.scene.terrain.build_terrain_mesh", side_effect=ValueError("bad DEM")):
                self._shade({"utility_summary": summary}, kwargs=kwargs)
            self.assertIn(expected, summary["shade_aware_mppt"]["fallback_reason"])

    def test_report_default_gate_survives_relaxed_thresholds_for_every_csv(self):
        low = _write_report_csv(self.ws / "Results/low.csv", pr=0.4)
        normal = _write_report_csv(self.ws / "Results/normal.csv")
        gates = []
        for scenario in ({"csv_name": low.name}, {"csv_names": [low.name]}, {"csv_names": [normal.name, low.name]}):
            result = generate_report(
                workspace=self.ws, title="Parity", output_name="report.html", scenarios=[scenario],
                thresholds={"pr_min": 0.2}, dry_run=True,
            )
            gate = result["verification_gate"]
            self.assertIsNotNone(gate)
            self.assertGreater(gate["red_count"], 0)
            self.assertIn("PR_TOO_LOW", str(gate["red_flags"]))
            gates.append(gate)
        self.assertEqual(gates[0], gates[1])

    def test_clear_sky_tracks_rust_solar_noon(self):
        # Day 81: EoT = -7.53 min. Solar noon at 105E/UTC+8 is 13:07:32;
        # midpoint 13:30 is nearer than 12:30. Day 305 has positive EoT.
        shifted, diffuse, _ = generate_clear_sky_meteo(30, 305 * 24, longitude_deg=105, timezone_offset_h=8)
        meridian, _, _ = generate_clear_sky_meteo(30, 305 * 24)
        for day, peak in ((81, 13), (305, 12)):
            i = (day - 1) * 24
            for data, hour in ((shifted, peak), (diffuse, peak), (meridian, peak - 1)):
                window = data[i:i + 24]
                self.assertEqual(window.index(max(window)), hour)
            self.assertEqual(shifted[i + 1:i + 24], meridian[i:i + 23])

    def test_pareto_passes_solar_clock_to_generator(self):
        with patch.object(_pareto_opt, "generate_clear_sky_meteo", return_value=([], [], [])) as generate:
            with self.assertRaisesRegex(ValueError, "non-zero length"):
                _pareto_opt.optimize_predesign_pareto(
                    candidates=[{}], latitude_deg=30, usable_site_area_m2=1000, longitude_deg=105, time_zone_hours=8,
                )
        generate.assert_called_once_with(30, n_hours=8760, longitude_deg=105, timezone_offset_h=8)

    def test_cabling_failed_inspection_is_advisory_only(self):
        cli = MagicMock(workspace=self.ws)
        store = MagicMock()
        store.inspect.side_effect = ValueError("invalid project")
        args = dict(cli=cli, store=store, spec={"new_project": "Foo.PRJ"}, result={}, apply_cabling_feedback=True)
        bom = cabling.maybe_run_design_cad_and_cabling(**args, dry_run=True)["electrical_bom"]
        self.assertTrue(bom["estimated"])
        self.assertIn("invalid project", str(bom["warnings"]))
        self.assertIn("41.5 V", str(bom["warnings"]))
        with self.assertRaisesRegex(ValueError, "invalid project"):
            cabling.maybe_run_design_cad_and_cabling(**args, dry_run=False)
        store._path.assert_not_called()

    def test_cabling_checks_topology_and_ratings_before_ac_or_dc(self):
        store = MagicMock()
        store.inspect.return_value = {"subarrays": [{"id": 1, "references": {"PAN": ["A.PAN"], "OND": ["B.OND"]}}]}
        store.inspect_parameters.return_value = {"subarrays": []}
        store.components.inspect.return_value = {"electrical": {}}
        bom = {"summary": {"pvsyst_dc_cabling": {}, "pvsyst_ac_cabling": {}}}
        with patch.object(cabling, "create_ac_cabling_variant") as ac, patch.object(cabling, "create_dc_cabling_variant") as dc:
            for expected in ("topology", "PAN rating"):
                with self.assertRaisesRegex(ValueError, expected):
                    cabling.apply_pvsyst_cabling_feedback(
                        cli=None, store=store, project="Foo.PRJ", source_variant="VC0", bom=bom,
                    )
                store.inspect_parameters.return_value["subarrays"] = [
                    {"id": 1, "values": {"NModSerie": 18, "NStringCh": 4, "NInverter": 1}}
                ]
            ac.assert_not_called()
            dc.assert_not_called()
        store._path.side_effect = ValueError("invalid slot path")
        with self.assertRaisesRegex(ValueError, "invalid slot path"):
            cabling._next_available_variant(store, "Foo.PRJ")

    def test_both_revision_entries_enforce_text_limits_before_inspection(self):
        args = dict(source_project="A.PRJ", source_variant="VC0", new_project="B.PRJ", new_variant="VC1",
                    year=2024, power_source="source", objective="objective", nominal_dc_power_kw=10, changes={})
        store = MagicMock()
        for fn in (revision.run_engineering_task, repower.execute_repower_revision):
            for field in ("power_source", "objective"):
                with self.subTest(fn=fn.__name__, field=field):
                    result = fn(None, store, **{**args, field: "x" * 4001})
                    self.assertEqual(result["status"], "blocked")
                    self.assertIn("4000", result["issues"][0])
        store.inspect_project.assert_not_called()

    def test_revision_delegates_under_one_lock_and_one_source_inspection(self):
        cli, store = MagicMock(), MagicMock()
        cli._require.side_effect = ValueError("reached CLI preflight")
        store.inspect_project.return_value = {"variants": ["VC0"]}
        store._root.return_value = self.ws / "Results"
        store.validate_structure.return_value = {"valid": True, "system_type": "Grid"}
        store._text.return_value = (None, [])
        root = MagicMock(path="", object_type="pvVariant")
        root.one.return_value = (0, "False")
        with (
            patch.object(repower, "assert_no_pending_synthetic_bootstrap"),
            patch.object(repower, "objects", return_value=[root]),
            patch.object(revision, "shading_state", return_value={}),
            patch.object(repower, "build_project_handoff", return_value={"status": "ready"}) as handoff,
        ):
            result = revision.run_engineering_task(
                cli, store, source_project="A.PRJ", source_variant="VC0", new_project="B.PRJ", new_variant="VC1",
                year=2024, power_source="x" * 4000, objective="y" * 4000, nominal_dc_power_kw=10,
                changes={"components": {"pan_name": "Demo.PAN"}},
            )
        self.assertEqual(result["issues"], ["reached CLI preflight"])
        store.lock.__enter__.assert_called_once()
        store.inspect_project.assert_called_once_with("A.PRJ")
        store.inspect_parameters.assert_called_once_with("A.PRJ", "VC0")
        handoff.assert_called_once()

    def test_verified_shared_inverter_is_counted_once(self):
        store = MagicMock()
        store.inspect.return_value = {"subarrays": [
            {"id": n, "references": {"PAN": ["A.PAN"], "OND": ["B.OND"]}} for n in (1, 2)
        ]}
        store.inspect_parameters.return_value = {"subarrays": [
            {"id": n, "values": {"NModSerie": "23", "NStringCh": count, "NInverter": 1},
             "inverter_state": {"PowerSharingInverterId": 0}} for n, count in ((1, 6), (2, 1))
        ]}
        store.components.inspect.side_effect = [
            {"electrical": {"fields": {k: {"value": v, "status": "declared"}
                                       for k, v in dict(Vmp=43, Imp=13, ISC=14.3, Voc=52).items()}}},
            {"electrical": {"fields": {"PNomConv": 100, "VOutConv": 800, "NbMPPT": 4}}},
        ]
        saved = cabling._inspect_saved_variant_electrical(store, "P.PRJ", "VC0")
        self.assertEqual((saved["n_strings_total"], saved["n_inverters"]), (7, 1))
        self.assertEqual((saved["isc_stc"], saved["inverter_v_ac"]), (14.3, 800))
