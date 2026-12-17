"""Unit tests for post-simulation verification gate, bounded 1-round A/B loop, and report blocking."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from openpyxl import load_workbook

from pvsyst_auto.engineering.verification_gate import (
    audit_bess_energy_balance,
    evaluate_verification_gate,
    propose_bounded_ab_retry,
)
from pvsyst_auto.workflows.closed_loop_verify import run_closed_loop_verification
from pvsyst_auto.workflows.optimize import run_feasibility_study
from pvsyst_auto.workflows.report import generate_report


def _clean_diag(weighted_pr: float = 0.83) -> dict:
    return {
        "status": "ok",
        "max_severity": "none",
        "finding_count": 0,
        "needs_review": False,
        "weighted_pr": weighted_pr,
        "rows": 8760,
        "step_minutes": 60.0,
        "evaluated_rule_count": 6,
        "findings": [],
    }


def _finding_diag(code: str, severity: str, observed: float, threshold: float, unit: str = "%", pr: float = 0.78) -> dict:
    return {
        "status": "anomalies_detected" if severity in ("high", "critical") else "ok",
        "max_severity": severity,
        "finding_count": 1,
        "needs_review": severity in ("high", "critical"),
        "weighted_pr": pr,
        "findings": [{
            "code": code,
            "severity": severity,
            "metric": code,
            "observed": observed,
            "threshold": threshold,
            "unit": unit,
            "message": f"{code} observed {observed}{unit} > {threshold}{unit}",
            "recommended_actions": ["Review sizing"],
        }],
    }


def _write_clean_csv(path: Path, *, il_imax_kwh: float = 0.0) -> Path:
    lines = ["PVSYST 8.1.7", "date;GlobInc;EArray;EOutInv;E_Grid;IL_Imax;PR", ";W/m2;kWh;kWh;kWh;kWh;ratio"]
    for day in range(1, 5):
        for h in range(24):
            irr = 700.0 if 8 <= h <= 16 else 0.0
            e_arr = 80.0 if 8 <= h <= 16 else 0.0
            e_inv = max(0.0, e_arr - il_imax_kwh) if 8 <= h <= 16 else 0.0
            imax = il_imax_kwh if 8 <= h <= 16 else 0.0
            lines.append(f"{day:02d}/01/25 {h:02d}:00;{irr:.1f};{e_arr:.2f};{e_inv:.2f};{e_inv:.2f};{imax:.2f};0.82")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class TestVerificationGate(unittest.TestCase):
    def test_unbound_datasheet_claims_cannot_grant_engineering_grade(self):
        gate = evaluate_verification_gate(
            _clean_diag(),
            provenance={
                "components": [
                    {"role": "PAN", "component_id": "pan_longi", "trust_tier": "datasheet_verified"},
                    {"role": "OND", "component_id": "ond_sg110", "trust_tier": "datasheet_verified"},
                ],
                "weather_source": "measured_8760",
                "load_source": "measured_8760",
            },
        )
        self.assertEqual(gate["traffic_light"], "yellow")
        self.assertEqual(gate["confidence_tier"], "preliminary_with_assumptions")
        self.assertTrue(gate["allow_investment_conclusion"])
        self.assertFalse(gate["suppress_headline_economics"])
        self.assertTrue(any("not bound" in x for x in gate["assumptions_disclosure"]))

    def test_tier3_assumptions_and_synthetic_weather_demote_to_preliminary(self):
        provenance = {
            "components": [{
                "role": "OND",
                "component_id": "ond_sg100",
                "trust_tier": "datasheet_verified_with_assumptions",
                "assumption_fields": ["isc_max_per_mppt_a"],
            }],
            "weather_source": "synthetic_template",
            "load_source": "constant",
        }
        expected = {
            "components": (
                "ASSUMED_COMPONENT_SPECS",
                "OND (ond_sg100) is datasheet_verified_with_assumptions (fields: isc_max_per_mppt_a).",
            ),
            "weather_source": (
                "SYNTHETIC_WEATHER_SOURCE",
                "Weather input uses non-measured source 'synthetic_template'; treat yield as preliminary.",
            ),
            "load_source": (
                "SYNTHETIC_LOAD_PROFILE",
                "Load profile uses template/simplified source 'constant' rather than measured 8760 hourly data.",
            ),
        }

        def check_demotion(gate, flags, extra=()):
            self.assertEqual(gate["traffic_light"], "yellow")
            self.assertEqual(gate["confidence_tier"], "preliminary_with_assumptions")
            self.assertTrue(gate["allow_investment_conclusion"])
            self.assertFalse(gate["suppress_headline_economics"])
            self.assertCountEqual([(f["code"], f["message"]) for f in gate["yellow_flags"]], flags)
            self.assertCountEqual(gate["assumptions_disclosure"], [*extra, *(msg for _, msg in flags)])

        check_demotion(
            evaluate_verification_gate(_clean_diag(), provenance=provenance),
            list(expected.values()),
            ["Component, weather and applicable load sources are not bound to this simulation run."],
        )

        # Start from green so missing input bindings cannot mask a broken demotion.
        bound = {
            "components": [{"role": "PAN", "component_id": "pan_longi", "trust_tier": "datasheet_verified"}],
            "weather_source": "measured_8760",
            "load_source": "measured_8760",
        }
        clean = evaluate_verification_gate(_clean_diag(), _bound_inputs=bound)
        self.assertEqual((clean["traffic_light"], clean["confidence_tier"]), ("green", "engineering_grade"))
        for key, flag in expected.items():
            with self.subTest(source=key):
                gate = evaluate_verification_gate(_clean_diag(), provenance={key: provenance[key]}, _bound_inputs=bound)
                check_demotion(gate, [flag])

    def test_generic_fallback_and_red_faults_force_blocked_diagnostic_only(self):
        gate_gen = evaluate_verification_gate(
            _clean_diag(),
            selection_meta={"used_generic_fallback": True},
        )
        self.assertEqual(gate_gen["traffic_light"], "red")
        self.assertEqual(gate_gen["confidence_tier"], "blocked_diagnostic_only")
        self.assertFalse(gate_gen["allow_investment_conclusion"])
        self.assertTrue(gate_gen["suppress_headline_economics"])

        bess_audit = audit_bess_energy_balance(
            {"battery_charge_kwh": 10000.0, "battery_discharge_kwh": 11500.0},
            expected_rte_pct=88.0,
            usable_energy_kwh=200.0,
        )
        self.assertTrue(any(f["code"] == "BESS_ENERGY_IMBALANCE" for f in bess_audit["findings"]))

        gate_rte = evaluate_verification_gate(
            _clean_diag(),
            bess_metrics={"battery_charge_kwh": 10000.0, "battery_discharge_kwh": 7200.0},
            expected_bess_rte_pct=88.0,
            usable_bess_kwh=200.0,
        )
        self.assertEqual(gate_rte["confidence_tier"], "blocked_diagnostic_only")
        self.assertTrue(any(r["code"] == "BESS_RTE_DIVERGENCE" for r in gate_rte["red_flags"]))

    def test_bounded_retry_proposals_for_three_explicit_triggers(self):
        # 1. IL_Vmax -> decrement n_series (and block if below min_series_allowed)
        ov_diag = _finding_diag("INVERTER_OVERVOLTAGE", "high", 0.9, 0.5, "%")
        p_ok = propose_bounded_ab_retry(ov_diag, current_sizing={"n_series": 20}, min_series_allowed=16)
        self.assertTrue(p_ok["should_retry"])
        self.assertEqual(p_ok["action"], "decrement_series_module")
        self.assertEqual(p_ok["parameters"]["to_n_series"], 19)

        p_unsafe = propose_bounded_ab_retry(ov_diag, current_sizing={"n_series": 16}, min_series_allowed=16)
        self.assertFalse(p_unsafe["should_retry"])

        # 2. IL_Imax > 1% -> swap to Top-2 higher-Idc inverter
        imax_diag = _finding_diag("INVERTER_CURRENT_LIMIT", "high", 2.4, 1.0, "%")
        top_cands = [
            {"component_id": "ond_a", "electrical_limits": {"idc_max_per_mppt_a": 26.0}},
            {"component_id": "ond_b", "native_filename": "OND_B.OND", "electrical_limits": {"idc_max_per_mppt_a": 32.0}, "sizing": {"n_inverters": 2}},
        ]
        p_imax = propose_bounded_ab_retry(
            imax_diag,
            current_sizing={"ond_component_id": "ond_a", "idc_max_per_mppt_a": 26.0},
            selection_top_candidates=top_cands,
        )
        self.assertTrue(p_imax["should_retry"])
        self.assertEqual(p_imax["action"], "swap_inverter_higher_current")
        self.assertEqual(p_imax["parameters"]["to_ond_component_id"], "ond_b")

        # 3. IL_Pmax > 3% -> adjust inverter count
        pmax_diag = _finding_diag("INVERTER_CLIPPING_HIGH", "medium", 4.5, 3.0, "%")
        p_pmax = propose_bounded_ab_retry(pmax_diag, current_sizing={"n_inverters": 2})
        self.assertTrue(p_pmax["should_retry"])
        self.assertEqual(p_pmax["action"], "adjust_inverter_or_string_count")
        self.assertEqual(p_pmax["parameters"]["to_n_inverters"], 3)


class TestClosedLoopAndReportBlocking(unittest.TestCase):
    def test_closed_loop_executes_at_most_one_retry_and_compares_ab(self):
        with self.assertRaises(ValueError):
            run_closed_loop_verification(baseline_diagnostics=_clean_diag(), max_retries=2)

        calls = []

        def _exec_retry(proposal: dict) -> dict:
            calls.append(proposal["action"])
            return {
                "diagnostics": _clean_diag(weighted_pr=0.84),
                "metrics": {"label": "SG110_Top2", "annual_e_grid_kwh": 320000.0},
            }

        res = run_closed_loop_verification(
            baseline_diagnostics=_finding_diag("INVERTER_CURRENT_LIMIT", "high", 2.2, 1.0, "%", pr=0.79),
            baseline_metrics={"label": "SG100_Top1", "annual_e_grid_kwh": 310000.0},
            provenance={
                "components": [{"role": "OND", "component_id": "ond_2", "trust_tier": "datasheet_verified"}],
                "weather_source": "measured_8760",
            },
            current_sizing={"ond_component_id": "ond_1", "idc_max_per_mppt_a": 25.0},
            selection_top_candidates=[
                {"component_id": "ond_1", "electrical_limits": {"idc_max_per_mppt_a": 25.0}},
                {"component_id": "ond_2", "electrical_limits": {"idc_max_per_mppt_a": 32.0}},
            ],
            retry_executor=_exec_retry,
        )
        self.assertTrue(res["retry_performed"])
        self.assertEqual(res["retries_executed"], 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(res["recommended_variant"], "B")
        self.assertEqual(res["active_gate"]["confidence_tier"], "preliminary_with_assumptions")
        self.assertEqual(res["ab_comparison"]["deltas"]["delta_e_grid_kwh"], 10000.0)

        # If Variant B introduces a NEW red fault code (e.g. INVERTER_UNDERVOLTAGE), it MUST NOT win
        res_new_red = run_closed_loop_verification(
            baseline_diagnostics=_finding_diag("INVERTER_CURRENT_LIMIT", "high", 2.2, 1.0, "%"),
            retry_executor=lambda p: {"diagnostics": _finding_diag("INVERTER_UNDERVOLTAGE", "high", 2.5, 1.5, "%")},
        )
        self.assertEqual(res_new_red["recommended_variant"], "A")
        self.assertFalse(res_new_red["ab_comparison"]["gate_improved"])

        # If Round 1 retry STILL has red flags, stays blocked_diagnostic_only and never loops again
        calls.clear()
        res_still_red = run_closed_loop_verification(
            baseline_diagnostics=_finding_diag("INVERTER_CURRENT_LIMIT", "high", 2.5, 1.0, "%"),
            retry_executor=lambda p: {"diagnostics": _finding_diag("INVERTER_CURRENT_LIMIT", "high", 2.8, 1.0, "%")},
        )
        self.assertEqual(res_still_red["retries_executed"], 1)
        self.assertEqual(res_still_red["recommended_variant"], "A")
        self.assertEqual(res_still_red["active_gate"]["confidence_tier"], "blocked_diagnostic_only")
        self.assertFalse(res_still_red["active_gate"]["allow_investment_conclusion"])

    def test_report_html_excel_and_feasibility_enforce_confidence_gate(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "Results").mkdir(parents=True)
            _write_clean_csv(ws / "Results" / "good.csv", il_imax_kwh=0.0)
            _write_clean_csv(ws / "Results" / "bad_imax.csv", il_imax_kwh=4.0)  # 5% IL_Imax -> red blocker!

            fin = {"currency": "CNY", "capex_per_kw": 3500.0}
            tar = {"mode": "feed_in", "feed_in_tariff": 0.45}

            # Case 1: Preliminary with assumptions -> yellow banner + assumptions disclosed + headline KPIs shown
            rep_yellow = generate_report(
                workspace=ws,
                title="Preliminary Study",
                output_name="yellow.html",
                excel_output_name="yellow.xlsx",
                scenarios=[{"label": "Base", "csv_name": "good.csv", "installed_dc_kw": 100.0}],
                financial=fin,
                tariff=tar,
                provenance={
                    "components": [{"role": "OND", "component_id": "ond_x", "trust_tier": "datasheet_verified_with_assumptions", "assumption_fields": ["night_loss_w"]}],
                    "weather_source": "synthetic_template",
                },
                overwrite=True,
            )
            self.assertEqual(rep_yellow["confidence_tier"], "preliminary_with_assumptions")
            self.assertTrue(rep_yellow["allow_investment_conclusion"])
            html_y = Path(rep_yellow["report_path"]).read_text(encoding="utf-8")
            self.assertIn("preliminary_with_assumptions", html_y)
            self.assertIn("night_loss_w", html_y)
            self.assertIn("内部收益率 IRR", html_y)

            # Case 2: Red blocker -> blocked_diagnostic_only EVEN if caller supplies a fake green gate!
            rep_red = generate_report(
                workspace=ws,
                title="Blocked Study",
                output_name="red.html",
                excel_output_name="red.xlsx",
                scenarios=[{"label": "BadRun", "csv_name": "bad_imax.csv", "installed_dc_kw": 100.0}],
                financial=fin,
                tariff=tar,
                provenance={"components": [{"role": "OND", "component_id": "ond_bad", "trust_tier": "datasheet_verified"}]},
                verification_gate={"confidence_tier": "engineering_grade", "traffic_light": "green"},
                overwrite=True,
            )
            self.assertEqual(rep_red["confidence_tier"], "blocked_diagnostic_only")
            self.assertFalse(rep_red["allow_investment_conclusion"])
            self.assertIsNone(rep_red["best_scenario"])
            html_r = Path(rep_red["report_path"]).read_text(encoding="utf-8")
            self.assertIn("blocked_diagnostic_only", html_r)
            self.assertNotIn("内部收益率 IRR", html_r)
            self.assertIn("Diagnostic Only", html_r)

            wb = load_workbook(rep_red["excel_report_path"])
            ws_cf = wb.worksheets[1]
            self.assertIn("INVESTMENT CONCLUSION BLOCKED", str(ws_cf["A1"].value))
            self.assertEqual(str(ws_cf["B3"].value), "BLOCKED (Diagnostic Only)")
            self.assertEqual(str(ws_cf["B4"].value), "BLOCKED (Diagnostic Only)")
            ws_comp = wb.worksheets[3]
            self.assertEqual(str(ws_comp["A2"].value), "BLOCKED")
            self.assertEqual(str(ws_comp["G2"].value), "BLOCKED (Diagnostic Only)")

            # Case 3: run_feasibility_study blocks executive_summary investment conclusions on red CSV
            fake_cli = SimpleNamespace(workspace=ws)
            fake_store = SimpleNamespace(components=None)
            feas = run_feasibility_study(
                fake_cli,
                fake_store,
                spec={
                    "study_name": "RedFeas",
                    "existing_csv": "bad_imax.csv",
                    "installed_dc_kw": 100.0,
                    "financial": fin,
                    "tariff": tar,
                },
                dry_run=True,
            )
            self.assertEqual(feas["verification_gate"]["confidence_tier"], "blocked_diagnostic_only")
            self.assertTrue(feas["executive_summary"]["investment_conclusion_blocked"])
            self.assertNotIn("irr_pct", feas["executive_summary"])
            self.assertNotIn("npv", feas["executive_summary"])

    def test_missing_provenance_exact_diag_codes_and_html_xss_escape(self):
        from pvsyst_auto.workflows.closed_loop_verify import render_dual_accounting_html

        # Missing provenance cannot earn engineering_grade
        g_no_prov = evaluate_verification_gate(_clean_diag())
        self.assertEqual(g_no_prov["confidence_tier"], "preliminary_with_assumptions")

        # Exact diagnostics.py codes PR_TOO_HIGH and NIGHTTIME_EXPORT must trigger RED
        for code in ("PR_TOO_HIGH", "PR_TOO_LOW", "NIGHTTIME_EXPORT"):
            g = evaluate_verification_gate(_finding_diag(code, "high", 1.2, 0.94, "ratio"))
            self.assertEqual(g["confidence_tier"], "blocked_diagnostic_only", code)

        # Dual-accounting HTML renderer must HTML-escape non-numeric attacker strings
        rendered = render_dual_accounting_html({
            "pvsyst_native_pv_only": {"year1_energy_kwh": "<script>alert(1)</script>"},
            "extended_grid_charge_delta": {"grid_to_bat_kwh": 0.0},
        })
        self.assertNotIn("<script>", rendered)
        self.assertIn("&lt;script&gt;", rendered)


if __name__ == "__main__":
    unittest.main()
