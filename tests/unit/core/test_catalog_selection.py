"""Unit tests for catalog-driven PV/inverter and discrete BESS selection engines."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pvsyst_auto.catalog.pipeline import build_catalog_component
from pvsyst_auto.catalog.store import CatalogStore
from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.engineering.catalog_bess_selection import (
    build_dual_bess_accounting,
    compute_bess_unit_deliverables,
    select_bess_from_catalog,
)
from pvsyst_auto.engineering.catalog_selection import (
    compute_bifacial_current_factor,
    extract_meteo_min_temperature_c,
    resolve_design_temperatures,
    select_pv_inverter_from_catalog,
)
from pvsyst_auto.workflows.bess_optimize import optimize_bess_sizing


def _seed_pan(store: CatalogStore, *, model: str = "HiMO7-600BD", bifacial: bool = True, imp_a: float = 14.1, isc_a: float = 14.95) -> str:
    fields = {
        "pnom_w": 600.0,
        "voc_v": 51.8,
        "isc_a": isc_a,
        "vmp_v": 42.6,
        "imp_a": imp_a,
        "width_m": 1.134,
        "height_m": 2.278,
        "n_cells_s": 72,
        "n_cells_p": 2,
        "mu_voc_mv_per_c": -129.5,
        "mu_pmp_pct_per_c": -0.29,
        "mu_isc_ma_per_c": 6.7,
        "vmax_iec_v": 1500.0,
        "vmax_ul_v": 1500.0,
        "is_bifacial": bifacial,
        "depth_m": 0.030,
        "weight_kg": 32.0,
        "n_diode": 3,
        "technol": "mtSiMono",
    }
    if bifacial:
        fields["bifaciality_factor"] = 0.80
    res = build_catalog_component(
        {
            "component_type": "PAN",
            "manufacturer": "LONGi",
            "model": model,
            "sources": {"DS1": {"title": f"{model} Datasheet", "page": 1}},
            "fields": fields,
            "field_sources": {k: {"source_id": "DS1", "page": 1} for k in fields},
        },
        catalog_dir=store.root,
        dry_run=False,
    )
    assert res["status"] == "created", res
    return res["component_id"]


def _seed_ond(
    store: CatalogStore,
    *,
    manufacturer: str = "Sungrow",
    model: str = "SG110CX",
    pnom_ac_kw: float = 100.0,
    pmax_ac_kw: float = 110.0,
    vout_ac_v: float = 400.0,
    phases: int = 3,
    vmpp_min_v: float = 200.0,
    vmpp_max_v: float = 1000.0,
    vabs_max_v: float = 1100.0,
    nb_mppt: int = 9,
    nb_inputs: int = 18,
    idc_max_a: float = 270.0,
    isc_max_per_mppt_a: float = 40.0,
    effic_max_pct: float = 98.7,
    effic_euro_pct: float = 98.3,
    assume_tier3: bool = False,
) -> str:
    fields = {
        "pnom_ac_kw": pnom_ac_kw,
        "pmax_ac_kw": pmax_ac_kw,
        "vout_ac_v": vout_ac_v,
        "phases": phases,
        "vmpp_min_v": vmpp_min_v,
        "vmpp_max_v": vmpp_max_v,
        "vabs_max_v": vabs_max_v,
        "nb_mppt": nb_mppt,
        "nb_inputs": nb_inputs,
        "idc_max_a": idc_max_a,
        "effic_max_pct": effic_max_pct,
        "effic_euro_pct": effic_euro_pct,
    }
    tier3 = {
        "p_seuil_w": 500.0,
        "night_loss_w": 10.0,
        "isc_max_per_mppt_a": isc_max_per_mppt_a,
        "width_m": 1.05,
        "height_m": 0.66,
        "depth_m": 0.36,
        "weight_kg": 87.0,
    }
    accepted: list[str] = []
    if assume_tier3:
        accepted = list(tier3.keys())
    else:
        fields.update(tier3)
    res = build_catalog_component(
        {
            "component_type": "OND",
            "manufacturer": manufacturer,
            "model": model,
            "sources": {"DS1": {"title": f"{model} Datasheet", "page": 2}},
            "fields": fields,
            "field_sources": {k: {"source_id": "DS1", "page": 2} for k in fields},
            "accepted_assumptions": accepted,
        },
        catalog_dir=store.root,
        dry_run=False,
    )
    assert res["status"] == "created", res
    return res["component_id"]


def _seed_bess(
    store: CatalogStore,
    *,
    manufacturer: str = "Sungrow",
    model: str = "PowerStack215",
    coupling_type: str = "ac_cabinet",
    rated_energy_kwh: float = 215.0,
    rated_power_kw: float = 100.0,
    nominal_voltage_v: float = 768.0,
    ac_voltage_v: float | None = 400.0,
    rte_pct: float = 88.0,
    pcs_eff_pct: float = 97.0,
    dod_max_pct: float = 90.0,
    aux_power_kw: float = 1.5,
    cycle_life: int = 6000,
    soh_eol: float = 0.80,
) -> str:
    fields = {
        "coupling_type": coupling_type,
        "chemistry": "LFP",
        "rated_energy_kwh": rated_energy_kwh,
        "rated_power_kw": rated_power_kw,
        "nominal_voltage_v": nominal_voltage_v,
        "round_trip_efficiency_pct": rte_pct,
        "pcs_efficiency_pct": pcs_eff_pct,
        "dod_max_pct": dod_max_pct,
        "cycle_life_80dod": cycle_life,
        "n_cells_s": max(1, int(round(nominal_voltage_v / 3.2))),
        "n_cells_p": 1,
        "max_charge_current_a": round(((rated_power_kw + aux_power_kw) / (pcs_eff_pct / 100.0)) * 1000.0 / nominal_voltage_v * 1.10, 1),
        "max_discharge_current_a": round(((rated_power_kw + aux_power_kw) / (pcs_eff_pct / 100.0)) * 1000.0 / nominal_voltage_v * 1.10, 1),
        "aux_power_kw": aux_power_kw,
        "internal_resistance_mohm": 0.5,
        "coulombic_efficiency": 0.97,
        "soh_eol": soh_eol,
        "lifetime_years_20c": 15.0,
        "width_m": 1.3,
        "height_m": 2.35,
        "depth_m": 1.3,
        "weight_kg": 2400.0,
    }
    if ac_voltage_v is not None:
        fields["ac_voltage_v"] = ac_voltage_v
    res = build_catalog_component(
        {
            "component_type": "BESS",
            "manufacturer": manufacturer,
            "model": model,
            "sources": {"DS1": {"title": f"{model} Datasheet", "page": 1}},
            "fields": fields,
            "field_sources": {k: {"source_id": "DS1", "page": 1} for k in fields},
        },
        catalog_dir=store.root,
        dry_run=False,
    )
    assert res["status"] == "created", res
    return res["component_id"]


def _write_weather_csv(path: Path, min_temp: float = -8.5) -> Path:
    lines = ["Date;GlobHor;T_Amb", "dd/mm/yy hh:mm;W/m2;degC"]
    for h in range(48):
        t = min_temp if h == 5 else (min_temp + 10.0 + (h % 12))
        lines.append(f"01/01/25 {h % 24:02d}:00;300;{t:.2f}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _write_baseline_sfi_csv(path: Path) -> Path:
    lines = ["PVSYST 8.1.7", "date;GlobInc;EArray;E_Grid;PR", ";W/m2;kWh;kWh;ratio"]
    for day in range(1, 3):
        for h in range(24):
            irr = 600.0 if 8 <= h <= 16 else 0.0
            e_grid = 55.0 if 8 <= h <= 16 else 0.0
            lines.append(f"{day:02d}/01/25 {h:02d}:00;{irr:.1f};{e_grid * 1.03:.2f};{e_grid:.2f};0.82")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class TestCatalogPvInverterSelection(unittest.TestCase):
    def test_missing_temperature_blocks_and_asks(self):
        with tempfile.TemporaryDirectory() as td:
            cat = CatalogStore(Path(td) / "cat")
            pan_id = _seed_pan(cat)
            res = select_pv_inverter_from_catalog(cat, pan_component_id=pan_id, target_dc_kw=220.0)
            self.assertEqual(res["status"], "needs_input")
            self.assertIn("min_ambient_c_or_meteo_csv", res["missing_inputs"])
            self.assertEqual(len(res["questions"]), 1)

    def test_meteo_csv_extraction_applies_safety_margin(self):
        with tempfile.TemporaryDirectory() as td:
            wcsv = _write_weather_csv(Path(td) / "site_weather.csv", min_temp=-12.0)
            extracted = extract_meteo_min_temperature_c(wcsv)
            self.assertAlmostEqual(extracted["min_ambient_c"], -12.0, places=2)
            plan = resolve_design_temperatures(meteo_csv=wcsv, cold_safety_margin_c=4.0)
            self.assertTrue(plan["ready"])
            self.assertAlmostEqual(plan["design_min_ambient_c"], -16.0, places=2)

    def test_bifacial_current_factor_rejects_under_rated_mppt_and_ranks_top3(self):
        with tempfile.TemporaryDirectory() as td:
            cat = CatalogStore(Path(td) / "cat")
            pan_id = _seed_pan(cat, bifacial=True, imp_a=14.1, isc_a=14.95)
            # Effective Imp = 14.1 * (1 + 0.15 * 0.80) = 15.792 A; Effective Isc = 14.95 * 1.12 = 16.744 A
            bi = compute_bifacial_current_factor({"bifacial": True, "bifaciality_factor": 0.80})
            self.assertAlmostEqual(bi["current_factor"], 1.12, places=4)

            # OND #1: 15 A per MPPT -> MUST be rejected due to bifacial rear-gain current!
            low_curr_id = _seed_ond(
                cat, model="LowCurr100K", pnom_ac_kw=100.0, nb_mppt=10, nb_inputs=20,
                idc_max_a=150.0, isc_max_per_mppt_a=20.0,
            )
            # OND #2: 36 A per MPPT (2 strings/MPPT feasible), verified, high efficiency -> ranks #1
            good_hi_id = _seed_ond(
                cat, model="SG110CX-Pro", pnom_ac_kw=100.0, nb_mppt=9, nb_inputs=18,
                idc_max_a=324.0, isc_max_per_mppt_a=45.0, effic_max_pct=98.8, effic_euro_pct=98.5,
            )
            # OND #3: 36 A per MPPT, Tier-3 assumptions, lower efficiency -> ranks below #2
            good_assumed_id = _seed_ond(
                cat, model="SG100CX-Assumed", pnom_ac_kw=100.0, nb_mppt=8, nb_inputs=16,
                idc_max_a=288.0, isc_max_per_mppt_a=45.0, effic_max_pct=98.2, effic_euro_pct=97.8,
                assume_tier3=True,
            )
            # OND #4: 36 A per MPPT, 50 kW -> also passes for 220 kW (4 inverters)
            good_50_id = _seed_ond(
                cat, model="SG50CX", pnom_ac_kw=50.0, pmax_ac_kw=55.0, nb_mppt=5, nb_inputs=10,
                idc_max_a=180.0, isc_max_per_mppt_a=45.0, effic_max_pct=98.6, effic_euro_pct=98.2,
            )

            wcsv = _write_weather_csv(Path(td) / "weather.csv", min_temp=-10.0)
            res = select_pv_inverter_from_catalog(
                cat,
                pan_component_id=pan_id,
                target_dc_kw=220.0,
                meteo_csv=wcsv,
                cold_safety_margin_c=4.0,
                ac_voltage_v=400.0,
                phases=3,
                top_k=3,
            )
            self.assertEqual(res["status"], "selected")
            self.assertEqual(len(res["top_candidates"]), 3)
            self.assertEqual(res["recommended"]["component_id"], good_hi_id)
            self.assertIn(good_assumed_id, [c["component_id"] for c in res["top_candidates"]])
            self.assertIn(good_50_id, [c["component_id"] for c in res["top_candidates"]])
            rej_ids = {r["component_id"]: r["rejected_reasons"] for r in res["rejected_candidates"]}
            self.assertIn(low_curr_id, rej_ids)
            self.assertTrue(any(r["code"] == "MPPT_IDC_EXCEEDED" for r in rej_ids[low_curr_id]))

    def test_no_match_hard_blocks_with_gap_spec_and_opt_in_generic_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cat = CatalogStore(root / "cat")
            pan_id = _seed_pan(cat, bifacial=True, imp_a=14.1, isc_a=14.95)
            # Only a mismatched 230V single-phase 10 kW inverter in catalog
            _seed_ond(
                cat, model="Small10K", pnom_ac_kw=10.0, pmax_ac_kw=11.0, vout_ac_v=230.0,
                phases=1, nb_mppt=2, nb_inputs=2, idc_max_a=24.0, isc_max_per_mppt_a=15.0,
            )
            blocked = select_pv_inverter_from_catalog(
                cat, pan_component_id=pan_id, target_dc_kw=220.0, min_ambient_c=-10.0, ac_voltage_v=400.0, phases=3,
            )
            self.assertEqual(blocked["status"], "blocked_no_match")
            self.assertIsNone(blocked["recommended"])
            self.assertIn("gap_specification", blocked)
            self.assertGreater(blocked["gap_specification"]["required_min_idc_per_mppt_a"], 15.0)
            self.assertFalse(blocked["used_generic_fallback"])

            # Create a workspace with a Generic 100kW OND and explicitly opt in to fallback
            ws = root / "ws"
            (ws / "ComposPV" / "Inverters").mkdir(parents=True)
            cat_tmp = CatalogStore(root / "cat_tmp")
            gen_id = _seed_ond(
                cat_tmp, manufacturer="Generic", model="Generic_100kW", pnom_ac_kw=100.0,
                nb_mppt=9, nb_inputs=18, idc_max_a=324.0, isc_max_per_mppt_a=45.0,
            )
            cat_tmp.sync_to_workspace(ws, component_ids=[gen_id])
            ws_comp = ComponentStore(ws)

            fb = select_pv_inverter_from_catalog(
                cat,
                pan_component_id=pan_id,
                target_dc_kw=220.0,
                min_ambient_c=-10.0,
                ac_voltage_v=400.0,
                phases=3,
                fallback_to_workspace_generic=True,
                workspace_store=ws_comp,
            )
            self.assertEqual(fb["status"], "fallback_generic_warning")
            self.assertTrue(fb["used_generic_fallback"])
            self.assertTrue(fb["red_warnings"])
            self.assertEqual(fb["recommended"]["trust_tier"], "unverified_workspace_fallback")


class TestCatalogBessSelection(unittest.TestCase):
    def test_net_ac_deliverable_year10_eol_and_eol_guarantee_upsizing(self):
        with tempfile.TemporaryDirectory() as td:
            cat = CatalogStore(Path(td) / "cat")
            _seed_bess(
                cat, model="PowerStack215", coupling_type="ac_cabinet",
                rated_energy_kwh=215.0, rated_power_kw=100.0, ac_voltage_v=400.0,
                rte_pct=88.0, pcs_eff_pct=97.0, dod_max_pct=90.0, aux_power_kw=1.5, soh_eol=0.80,
            )
            unit = compute_bess_unit_deliverables({
                "rated_energy_kwh": 215.0, "rated_power_kw": 100.0, "dod_max_pct": 90.0,
                "round_trip_efficiency_pct": 88.0, "pcs_efficiency_pct": 97.0,
                "aux_power_kw": 1.5, "soh_eol": 0.80, "cycle_life_80dod": 6000, "lifetime_years_20c": 15.0,
            })
            # usable_dc = 193.5; * 0.97 = 187.695; - 1.5 * 2.15 (3.225) = 184.47 kWh Year-1 net AC
            self.assertAlmostEqual(unit["year1_net_ac_deliverable_kwh"], 184.47, places=1)
            self.assertLess(unit["year10_net_ac_deliverable_kwh"], unit["year1_net_ac_deliverable_kwh"])
            self.assertLess(unit["eol_net_ac_deliverable_kwh"], unit["year10_net_ac_deliverable_kwh"])

            # Target 320 kWh net AC: 2 units satisfy Year-1 (368.94 kWh), but EOL is ~293.8 kWh (< 320 kWh) -> needs 3 units!
            res_y1 = select_bess_from_catalog(
                cat, target_net_ac_kwh=320.0, coupling_type="ac_cabinet", grid_ac_voltage_v=400.0,
                guarantee_eol_capacity=False,
            )
            self.assertEqual(res_y1["status"], "selected")
            self.assertEqual(res_y1["recommended"]["unit_count"], 2)
            self.assertIn("year10_net_ac_deliverable_kwh", res_y1["recommended"]["totals"])
            self.assertIn("eol_net_ac_deliverable_kwh", res_y1["recommended"]["totals"])

            res_eol = select_bess_from_catalog(
                cat, target_net_ac_kwh=320.0, coupling_type="ac_cabinet", grid_ac_voltage_v=400.0,
                guarantee_eol_capacity=True,
            )
            self.assertEqual(res_eol["status"], "selected")
            self.assertEqual(res_eol["recommended"]["unit_count"], 3)
            self.assertGreaterEqual(res_eol["recommended"]["totals"]["eol_net_ac_deliverable_kwh"], 320.0)

    def test_coupling_topology_hard_gates_dc_hybrid_and_ac_voltage(self):
        with tempfile.TemporaryDirectory() as td:
            cat = CatalogStore(Path(td) / "cat")
            dc_id = _seed_bess(
                cat, model="HybridHV20", coupling_type="dc_hybrid",
                rated_energy_kwh=20.0, rated_power_kw=10.0, nominal_voltage_v=384.0,
                ac_voltage_v=None, aux_power_kw=0.05,
            )
            ac_id = _seed_bess(
                cat, model="AC215_400V", coupling_type="ac_cabinet",
                rated_energy_kwh=215.0, rated_power_kw=100.0, ac_voltage_v=400.0,
            )
            # DC hybrid voltage outside inverter window [150, 300] V -> blocked
            bad_dc = select_bess_from_catalog(
                cat, target_net_ac_kwh=15.0, coupling_type="dc_hybrid", hybrid_battery_v_range=(150.0, 300.0),
            )
            self.assertEqual(bad_dc["status"], "blocked_no_match")
            rej_map = {r["component_id"]: r["rejected_reasons"] for r in bad_dc["rejected_candidates"]}
            self.assertTrue(any(x["code"] == "DC_HYBRID_BATTERY_VOLTAGE_MISMATCH" for x in rej_map[dc_id]))

            # DC hybrid inside [200, 500] V -> passes
            ok_dc = select_bess_from_catalog(
                cat, target_net_ac_kwh=15.0, coupling_type="dc_hybrid", hybrid_battery_v_range=(200.0, 500.0),
            )
            self.assertEqual(ok_dc["status"], "selected")
            self.assertEqual(ok_dc["recommended"]["component_id"], dc_id)

            # AC cabinet with 800V bus requested -> blocked
            bad_ac = select_bess_from_catalog(
                cat, target_net_ac_kwh=150.0, coupling_type="ac_cabinet", grid_ac_voltage_v=800.0,
            )
            self.assertEqual(bad_ac["status"], "blocked_no_match")
            rej_ac = {r["component_id"]: r["rejected_reasons"] for r in bad_ac["rejected_candidates"]}
            self.assertTrue(any(x["code"] == "AC_BUS_VOLTAGE_MISMATCH" for x in rej_ac[ac_id]))

    def test_dual_accounting_and_discrete_bess_optimize_integration(self):
        acct = build_dual_bess_accounting(
            pvsyst_native_pv_only={"year1_energy_kwh": 100000.0, "year1_gross_benefit": 80000.0, "npv": 300000.0},
            extended_grid_charge_delta={"grid_to_bat_kwh": 45000.0, "incremental_year1_benefit": 25000.0, "incremental_npv": 90000.0},
            pcs_efficiency_pct=97.0,
            aux_annual_kwh=4500.0,
            aux_tariff_rate=0.6,
            coupling_type="ac_cabinet",
        )
        self.assertTrue(acct["strict_isolation_enforced"])
        self.assertAlmostEqual(acct["pvsyst_native_pv_only"]["aux_annual_cost"], 2700.0, places=2)
        self.assertAlmostEqual(acct["pvsyst_native_pv_only"]["year1_net_benefit_after_aux"], 77300.0, places=2)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cat_dir = root / "cat"
            cat = CatalogStore(cat_dir)
            _seed_bess(cat, model="PowerStack215", coupling_type="ac_cabinet", rated_energy_kwh=215.0, rated_power_kw=100.0)
            ws = root / "ws"
            (ws / "Results").mkdir(parents=True)
            _write_baseline_sfi_csv(ws / "Results" / "base.csv")

            res = optimize_bess_sizing(
                workspace=ws,
                baseline_csv="base.csv",
                installed_dc_kw=200.0,
                bess_kwh_values=[200.0],
                pcs_kw_values=[100.0],
                tariff={
                    "mode": "tou",
                    "import_tariff": 0.7,
                    "feed_in_tariff": 0.3,
                    "tou_schedule": [
                        {"label": "valley", "hours": [0, 1, 2, 3, 4, 5, 6, 7], "import_rate": 0.3},
                        {"label": "peak", "hours": [8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23], "import_rate": 1.2},
                    ],
                },
                financial={"currency": "CNY", "capex_per_kw": 3500.0, "battery_capex_per_kwh": 900.0},
                strategies=["tou_arbitrage"],
                load_profile={"mode": "constant", "power_kw": 80.0},
                catalog_bess={"catalog_dir": str(cat_dir), "target_net_ac_kwh": 320.0, "coupling_type": "ac_cabinet", "grid_ac_voltage_v": 400.0},
                dry_run=True,
            )
            self.assertIn("catalog_bess_selection", res)
            nonzero = [c for c in res["candidates"] if c["bess_kwh"] > 0]
            # Discrete paired units >= rec_units (2, 3, 4 cabinets -> never violates 320 kWh min with 1 unit!)
            self.assertEqual(len(nonzero), 3)
            self.assertEqual(sorted(c["discrete_units"] for c in nonzero), [2, 3, 4])
            self.assertTrue(all("discrete_units" in c and "eol_net_ac_deliverable_kwh" in c for c in nonzero))
            # Verify dispatch used nameplate rated_bess_kwh (no DoD/RTE double-counting)
            self.assertTrue(all(abs(c["bess_kwh"] - c["rated_bess_kwh"]) < 1e-6 for c in nonzero))
            self.assertTrue(any((c.get("accounting_breakdown") or {}).get("strict_isolation_enforced") for c in nonzero))
            # Verify TOU auxiliary energy is priced using interval rates (positive cost even when flat import_tariff=0)
            self.assertTrue(all((c.get("accounting_breakdown") or {}).get("pvsyst_native_pv_only", {}).get("aux_annual_cost", 0.0) > 0 for c in nonzero))

            # Unknown catalog_bess key must raise clean ValueError (not TypeError)
            with self.assertRaises(ValueError):
                optimize_bess_sizing(
                    workspace=ws,
                    baseline_csv="base.csv",
                    installed_dc_kw=200.0,
                    bess_kwh_values=[200.0],
                    pcs_kw_values=[100.0],
                    tariff={"mode": "feed_in", "feed_in_tariff": 0.4},
                    financial={"currency": "CNY", "capex_per_kw": 3500.0},
                    catalog_bess={"catalog_dir": str(cat_dir), "bogus_key": 123},
                )


        # Verify MCP pvsyst_suggest_sizing rejects path traversal in catalog_dir / meteo_csv
        from unittest.mock import patch
        from types import SimpleNamespace
        from pvsyst_auto.api.engineering import pvsyst_suggest_sizing

        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "ws"
            (ws / "UserData" / "ComponentCatalog").mkdir(parents=True)
            with patch("pvsyst_auto.api.engineering.cli", return_value=SimpleNamespace(workspace=ws)):
                with self.assertRaises(ValueError):
                    pvsyst_suggest_sizing(
                        pan_name="PAN_X",
                        ond_name="auto",
                        target_dc_kw=100.0,
                        catalog_selection={"catalog_dir": "../outside_dir", "min_ambient_c": -10.0},
                    )
                with self.assertRaises(ValueError):
                    pvsyst_suggest_sizing(
                        pan_name="PAN_X",
                        ond_name="auto",
                        target_dc_kw=100.0,
                        catalog_selection={"meteo_csv": "../outside.csv"},
                    )


if __name__ == "__main__":
    unittest.main()
