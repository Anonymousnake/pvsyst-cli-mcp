"""Parity and historical binding regressions for the v0.87 rooftop workflows."""
from __future__ import annotations

from contextlib import ExitStack
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from pvsyst_auto.results import fingerprint
from pvsyst_auto.workflows import design_selector_roof as roof, optimize
from pvsyst_auto.workflows._feasibility_house import (
    compute_economics_revision_sha256, resolve_feasibility_house_source,
)
from pvsyst_auto.workflows._report_run import resolve_scenario_house_run
from tests.unit.workflows import test_v079_feasibility_house as fixtures


class PackingTests(unittest.TestCase):
    def test_bounded_apportionment(self):
        subs = [{"orientation_id": oid, "n_mod_serie": 5, "n_string_ch": 4} for oid in (3, 2, 1)]
        self.assertEqual(roof._flush_targets(subs, 4, 10), {1: 20, 2: 10, 3: 10})
        self.assertEqual(roof._flush_targets(subs, 6, 10), {1: 20, 2: 20, 3: 20})
        self.assertIsNone(roof._flush_targets(subs, 7, 10))
        self.assertIsNone(roof._flush_targets(subs, 2, 10))
        subs[0]["n_string_ch"] = 1
        self.assertIsNone(roof._flush_targets(subs, 3, 10))

    def test_retry_and_packed_candidate(self):
        def plan(**kwargs):
            exact = kwargs.get("exact_modules_by_orient")
            ns = kwargs["modules_per_string"]
            counts = exact or {3: 30, 2: 30, 1: 30}
            return {"summary": {"total_modules": sum(counts.values()), "gcr": .5},
                    "orientations": [{"id": k, "tilt_deg": 15, "azimuth_deg": k * 20} for k in counts],
                    "subarrays": [{"orientation_id": k, "n_mod_serie": ns, "n_string_ch": n // ns}
                                  for k, n in counts.items()], "house": {}, "layout": {}, "shading_mode": "none"}

        rec = {"series_modules": 10, "module_count": 40, "installed_dc_kw": 999.0,
               "installed_ac_kw": 16.0, "inverter_count": 1, "dc_ac_ratio": 99.0}
        for cfg, expected in (({"capacity_tolerance_pct": 2}, [2, 2]), ({}, [10, 15]),
                              ({"capacity_tolerance_pct": None}, [10, 15])):
            with self.subTest(cfg=cfg), ExitStack() as stack:
                def mock(module, key, **kwargs):
                    return stack.enter_context(patch.object(module, key, **kwargs))
                from pvsyst_auto.workflows import _roof_multiplane
                planner = mock(_roof_multiplane, "plan_multiplane_roof_auto_layout", side_effect=plan)
                sizing = mock(roof, "suggest_sizing", side_effect=[
                    {"status": "ready", "recommended": {"series_modules": 5}}, {"status": "blocked"},
                    {"status": "ready", "recommended": rec}])
                mock(roof, "read_ond_electrical_limits", return_value=None)
                mock(roof, "electrical_max_parallel_per_mppt", return_value=4)
                mock(roof, "allocate_roof_subarrays", side_effect=lambda subs, **kw: subs)
                mock(roof, "verify_roof_circuit", return_value=(1, 16.0))
                result = roof.build_roof_candidate(
                    {"label": "Flush", "architecture": "roof_flush"}, idx_c=1, prefix="T", year=2024,
                    site_spec={}, site_ctx={"planes": [{"roof_azimuth_deg": i * 20} for i in (1, 2, 3)],
                                           "setback_m": 1.0}, store=SimpleNamespace(components=None, workspace=None),
                    pan_name="T.PAN", ond_name="T.OND", pan_mw=1, pan_ml=2, pan_w=450, ond_ac_kw=16,
                    cost_cfg={"fixed_capex": 10, "capex_per_kw_dc": 100}, grid_ac_limit=None,
                    max_budget=2000, overflow_policy="trim", auto_cfg=cfg, report_language="en")
                self.assertEqual(planner.call_args.kwargs["exact_modules_by_orient"], {1: 20, 2: 10, 3: 10})
                self.assertEqual([x.kwargs["capacity_tolerance_pct"] for x in sizing.call_args_list[1:]], expected)
                self.assertEqual((result["retry_scale"], result["capacity_tolerance_pct"]), (.96, expected[-1]))
                self.assertEqual((result["module_count"], result["installed_dc_kw"], result["dc_ac_ratio"],
                                  result["capex_total"]), (40, 18, 18 / 16, 1810))


class HistoricalTests(unittest.TestCase):
    save = fixtures.HouseStudyTests.save

    def setUp(self):
        fixtures.HouseStudyTests.setUp(self)
        self.variant = self.root / "Projects" / "BessOpt.VC0"
        self.csv_sha, self.var_sha = fingerprint(self.base_csv), fingerprint(self.variant)
        self.record["output_guards"] = {"Results/" + self.base_csv.name: self.csv_sha,
                                        "Projects/" + self.variant.name: self.var_sha}
        self.save()

    def resolve(self, fn, **kw):
        return fn(self.root, {**self.source, **kw})

    def test_tamper_rejected_at_both_entry_points(self):
        for path, pattern in [(self.base_csv, "Stale house run CSV"), (self.variant, "Stale house run variant")]:
            data = path.read_bytes()
            path.write_bytes(b"changed")
            for fn in (resolve_scenario_house_run, resolve_feasibility_house_source):
                with self.subTest(file=path.name, function=fn.__name__), self.assertRaisesRegex(ValueError, pattern):
                    self.resolve(fn)
            path.write_bytes(data)

    def test_report_binding_metadata(self):
        from pvsyst_auto.workflows.report import generate_report
        for dry in (True, False):
            report = generate_report(workspace=self.root, store=self.store, title="Bound",
                                     output_name="bound.html", scenarios=[{"label": "A", **self.source}],
                                     language="en", dry_run=dry)
            self.assertEqual(report["historical_binding_status"], "verified_run_hashes")
            self.assertEqual(report["scenario_historical_binding_status"], {"A": "verified_run_hashes"})

    def test_capacity_conflict(self):
        for fn in (resolve_scenario_house_run, resolve_feasibility_house_source):
            with self.subTest(fn=fn.__name__):
                with self.assertRaisesRegex(ValueError, "installed_dc_kw"):
                    self.resolve(fn, installed_dc_kw=120.051)
                self.assertEqual(self.resolve(fn, installed_dc_kw=120.05)["installed_dc_kw"], 120.05)

    def test_legacy_top_level_and_native_guards(self):
        self.record.pop("output_guards")
        self.save()
        self.assertEqual(self.resolve(resolve_scenario_house_run)["historical_binding_status"],
                         "unverified_legacy_manifest")
        self.record.update(csv_sha256=self.csv_sha, variant_sha256=self.var_sha)
        self.save()
        self.assertEqual(self.resolve(resolve_scenario_house_run)["historical_binding_status"], "verified_run_hashes")
        self.record["guards"] = {"native_variant": "0" * 64}
        self.save()
        with self.assertRaisesRegex(ValueError, "Stale house run variant"):
            self.resolve(resolve_scenario_house_run)

    def test_economics_revision_is_canonical(self):
        def rev(tariff, calendar=None, financial=None):
            return compute_economics_revision_sha256(csv_sha256=self.csv_sha, tariff=tariff,
                                                      calendar=calendar, financial=financial)
        self.assertEqual(rev({"x": 1, "y": 2}), rev({"y": 2, "x": 1}))
        self.assertNotEqual(rev({}), rev({}, {"start": 1}))
        self.assertNotEqual(rev({}), rev({}, financial={"life": 20}))

    def test_tariff_only_repricing_reuses_verified_generation(self):
        spec = {"study_name": "Tariff", **self.source,
                "financial": {"project_life_years": 10, "discount_rate_pct": 6, "capex_per_kw": 1000}}
        with patch("subprocess.Popen", side_effect=AssertionError("must not launch PVsystCLI")) as launch:
            runs = [optimize.run_feasibility_study(self.cli, self.store, dry_run=False, confirm=True,
                    spec={**spec, "tariff": {"mode": "feed_in", "feed_in_tariff": price, "import_tariff": price}})
                    for price in (0.2, 0.8)]
            launch.assert_not_called()
        for result in runs:
            self.assertEqual(result["executive_summary"]["estimated_cli_calls"], 0)
            self.assertEqual(result["house_run_binding"]["repricing_basis"]["verified_csv_sha256"], self.csv_sha)
            self.assertEqual(result["house_run_binding"]["historical_binding_status"], "verified_run_hashes")
        self.assertNotEqual(*(r["house_run_binding"]["economics_revision_sha256"] for r in runs))
        self.assertNotEqual(*(r["executive_summary"]["npv"] for r in runs))
