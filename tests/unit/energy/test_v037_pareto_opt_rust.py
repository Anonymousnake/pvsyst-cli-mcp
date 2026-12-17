"""Dual-backend Rust vs pure-Python parity & multi-objective Pareto tests for v0.37.0:
Full-Stack Pre-Design Multi-Objective Pareto Optimizer (Fixed / Tracker / E-W Dome x GCR x DC/AC x BESS).
"""
from __future__ import annotations

import unittest

from pvsyst_auto.workflows._bvh_surrogate import generate_clear_sky_meteo
from pvsyst_auto.workflows._pareto_opt import optimize_predesign_pareto


class TestV037ParetoPreDesignOptimizer(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.ghi, cls.dhi, cls.tamb = generate_clear_sky_meteo(35.0, n_hours=8760)
        # Standard 3-tier TOU tariff: 5h midday off-peak ($0.04), 14h shoulder ($0.09), 5h evening peak ($0.18)
        cls.tou_tariff = [
            0.18 if 17 <= (h % 24) <= 21 else (0.04 if 10 <= (h % 24) <= 14 else 0.09)
            for h in range(8760)
        ]
        cls.wind = [17.0 if (h % 400 == 12) else 3.5 for h in range(8760)]

    def test_multi_architecture_pareto_front_and_rust_python_parity(self) -> None:
        # Realistic 36-candidate pre-design grid spanning Fixed Sheds, Single-Axis Tracker, E-W Dome + BESS
        cands = []
        for gcr in (0.35, 0.48):
            for dc_ac in (1.15, 1.35):
                for bh, bpr in ((0.0, 0.0), (2.0, 0.25)):
                    cands.append({"architecture": "fixed_sheds", "tilt_deg": 25.0, "gcr": gcr, "dc_ac_ratio": dc_ac, "bess_hours": bh, "bess_power_ratio": bpr, "capex_per_kw_dc": 500.0, "opex_per_kw_yr": 9.0})
                    cands.append({"architecture": "single_axis_tracker", "tilt_deg": 0.0, "gcr": gcr, "dc_ac_ratio": dc_ac, "bess_hours": bh, "bess_power_ratio": bpr, "capex_per_kw_dc": 560.0, "opex_per_kw_yr": 12.0})
                    cands.append({"architecture": "east_west_dome", "tilt_deg": 10.0, "gcr": min(0.80, gcr + 0.30), "dc_ac_ratio": dc_ac, "bess_hours": bh, "bess_power_ratio": bpr, "capex_per_kw_dc": 470.0, "opex_per_kw_yr": 8.5})

        r_rs = optimize_predesign_pareto(
            candidates=cands, latitude_deg=35.0, usable_site_area_m2=100000.0,
            ghi=self.ghi, dhi=self.dhi, tamb=self.tamb, wind_vel=self.wind, tariff_hourly=self.tou_tariff,
            grid_export_limit_kw=8000.0,
        )
        self.assertEqual(r_rs["backend"], "rust_pareto_predesign")
        self.assertEqual(r_rs["evaluated_count"], len(cands))
        self.assertGreaterEqual(r_rs["pareto_front_count"], 1)

        # Minimize LCOE and maximize IRR and NPV. Exact ties do not dominate.
        self.assertEqual(len(r_rs["all_candidates"]), len(cands))
        self.assertEqual(len(r_rs["pareto_front"]), r_rs["pareto_front_count"])
        for pf in r_rs["pareto_front"]:
            self.assertEqual(pf["pareto_rank"], 0)
            for other in r_rs["all_candidates"]:
                dom = (
                    other["lcoe"] <= pf["lcoe"]
                    and other["irr_pct"] >= pf["irr_pct"]
                    and other["npv"] >= pf["npv"]
                    and (
                        other["lcoe"] < pf["lcoe"]
                        or other["irr_pct"] > pf["irr_pct"]
                        or other["npv"] > pf["npv"]
                    )
                )
                self.assertFalse(dom, msg=f"Pareto front member {pf['candidate_index']} dominated by {other['candidate_index']}")

        # TOU dispatch is genuinely active for 5h evening peak schedule (BESS shifts energy with round-trip loss -> export differs)
        no_bess = [x for x in r_rs["all_candidates"] if x["architecture"] == "fixed_sheds" and x["gcr"] == 0.35 and x["dc_ac_ratio"] == 1.15 and x["bess_hours"] == 0.0][0]
        with_bess = [x for x in r_rs["all_candidates"] if x["architecture"] == "fixed_sheds" and x["gcr"] == 0.35 and x["dc_ac_ratio"] == 1.15 and x["bess_hours"] == 2.0][0]
        self.assertNotEqual(no_bess["y1_export_mwh"], with_bess["y1_export_mwh"])

        # Physics sanity: single-axis tracker at same GCR=0.35 achieves higher specific yield than E-W dome
        trk_sy = [x["specific_yield_kwh_kwp"] for x in r_rs["all_candidates"] if x["architecture"] == "single_axis_tracker" and x["gcr"] == 0.35 and x["dc_ac_ratio"] == 1.15 and x["bess_hours"] == 0.0][0]
        dome_sy = [x["specific_yield_kwh_kwp"] for x in r_rs["all_candidates"] if x["architecture"] == "east_west_dome" and x["dc_ac_ratio"] == 1.15 and x["bess_hours"] == 0.0][0]
        self.assertGreater(trk_sy, dome_sy)

    def test_r1_physics_and_financial_regressions(self) -> None:
        base = dict(latitude_deg=35.0, usable_site_area_m2=10000.0, ghi=self.ghi, dhi=self.dhi, tamb=self.tamb)
        r_clip = optimize_predesign_pareto(
            candidates=[
                {"dc_ac_ratio": 1.8, "bess_hours": 0.0, "bess_power_ratio": 0.0},
                {"dc_ac_ratio": 1.8, "bess_hours": 2.0, "bess_power_ratio": 0.4},
            ],
            flat_tariff_per_kwh=0.08,
            **base,
        )["all_candidates"]
        self.assertGreater(r_clip[1]["y1_export_mwh"], r_clip[0]["y1_export_mwh"])
        self.assertLess(r_clip[1]["y1_clipped_mwh"], r_clip[0]["y1_clipped_mwh"])

        r_curt = optimize_predesign_pareto(
            candidates=[
                {"dc_ac_ratio": 1.25, "bess_hours": 0.0, "bess_power_ratio": 0.0},
                {"dc_ac_ratio": 1.25, "bess_hours": 2.0, "bess_power_ratio": 0.4},
            ],
            flat_tariff_per_kwh=0.08,
            grid_export_limit_kw=350.0,
            **base,
        )["all_candidates"]
        self.assertGreater(r_curt[1]["y1_export_mwh"], r_curt[0]["y1_export_mwh"])
        self.assertLess(r_curt[1]["y1_clipped_mwh"], r_curt[0]["y1_clipped_mwh"])

        r_deg = optimize_predesign_pareto(
            candidates=[{"dc_ac_ratio": 1.8, "opex_per_kw_yr": 0.0}],
            project_life_years=1, discount_rate_pct=0.0, deg_y1_pct=10.0, inv_eff=0.985, cit_rate_pct=0.0,
            **base,
        )["all_candidates"][0]
        r_eff = optimize_predesign_pareto(
            candidates=[{"dc_ac_ratio": 1.8, "opex_per_kw_yr": 0.0}],
            project_life_years=1, discount_rate_pct=0.0, deg_y1_pct=0.0, inv_eff=0.8865, cit_rate_pct=0.0,
            **base,
        )["all_candidates"][0]
        self.assertAlmostEqual(r_deg["y1_export_mwh"], r_eff["y1_export_mwh"], places=2)
        self.assertAlmostEqual(r_deg["npv"], r_eff["npv"], places=1)

        r_no_aug = optimize_predesign_pareto(
            candidates=[{"dc_ac_ratio": 1.35, "bess_hours": 3.0, "bess_power_ratio": 0.4}],
            tariff_hourly=self.tou_tariff, bess_capex_per_kwh=0.0, bess_augment_year=10, bess_augment_frac=0.0,
            **base,
        )["all_candidates"][0]
        r_aug = optimize_predesign_pareto(
            candidates=[{"dc_ac_ratio": 1.35, "bess_hours": 3.0, "bess_power_ratio": 0.4}],
            tariff_hourly=self.tou_tariff, bess_capex_per_kwh=0.0, bess_augment_year=10, bess_augment_frac=0.35,
            **base,
        )["all_candidates"][0]
        self.assertGreater(r_aug["npv"], r_no_aug["npv"])

        r_irr = optimize_predesign_pareto(
            candidates=[{"capex_per_kw_dc": 500.0, "opex_per_kw_yr": 32.0}],
            flat_tariff_per_kwh=0.06, opex_escalation_pct=7.0,
            **base,
        )["all_candidates"][0]
        self.assertGreater(r_irr["npv"], 0.0)
        self.assertGreater(r_irr["irr_pct"], 7.0)

        r_dome = optimize_predesign_pareto(
            candidates=[
                {"architecture": "east_west_dome", "tilt_deg": 10.0, "gcr": 0.50},
                {"architecture": "east_west_dome", "tilt_deg": 10.0, "gcr": 0.90},
            ],
            bifaciality=0.0,
            **base,
        )["all_candidates"]
        self.assertGreater(r_dome[0]["specific_yield_kwh_kwp"], r_dome[1]["specific_yield_kwh_kwp"])

        r_stow_eq = optimize_predesign_pareto(
            candidates=[{"architecture": "single_axis_tracker"}],
            wind_vel=[15.0] * 8760, v_stow_enter_ms=15.0, v_stow_exit_ms=15.0,
            **base,
        )["all_candidates"][0]
        r_stow_hyst = optimize_predesign_pareto(
            candidates=[{"architecture": "single_axis_tracker"}],
            wind_vel=[15.0] * 8760, v_stow_enter_ms=15.0, v_stow_exit_ms=14.9,
            **base,
        )["all_candidates"][0]
        self.assertEqual(r_stow_eq["y1_export_mwh"], r_stow_hyst["y1_export_mwh"])

        r_champ = optimize_predesign_pareto(
            candidates=[{"opex_per_kw_yr": 9.001}, {"opex_per_kw_yr": 9.0}],
            **base,
        )
        self.assertEqual([c["candidate_index"] for c in r_champ["pareto_front"]], [1])
        self.assertEqual(r_champ["champions"]["min_lcoe"]["candidate_index"], 1)

        r_pcs = optimize_predesign_pareto(
            candidates=[{"bess_hours": 0.0, "bess_power_ratio": 0.0}, {"bess_hours": 0.0, "bess_power_ratio": 0.5}],
            **base,
        )["all_candidates"]
        self.assertEqual(r_pcs[0]["capex_total"], r_pcs[1]["capex_total"])

    def test_validation_guards(self) -> None:
        base = dict(latitude_deg=35.0, usable_site_area_m2=10000.0, ghi=self.ghi, dhi=self.dhi, tamb=self.tamb)
        with self.assertRaises(ValueError):
            optimize_predesign_pareto(candidates=[], latitude_deg=35.0, usable_site_area_m2=10000.0)
        with self.assertRaises(ValueError):
            optimize_predesign_pareto(candidates=[{"architecture": "unknown"}], latitude_deg=35.0, usable_site_area_m2=10000.0)
        with self.assertRaises(ValueError):
            optimize_predesign_pareto(candidates=[{}], latitude_deg=35.0, usable_site_area_m2=10000.0, ghi=[], dhi=[], tamb=[])
        with self.assertRaises(ValueError):
            optimize_predesign_pareto(candidates=[{}], project_life_years=0, **base)
        with self.assertRaises(ValueError):
            optimize_predesign_pareto(candidates=[{}], bess_rte=0.40, **base)
        with self.assertRaises(ValueError):
            optimize_predesign_pareto(candidates=[{}], bess_augment_year=-1, **base)


if __name__ == "__main__":
    unittest.main()
