"""Unit regression tests for v0.59.0 Round 3 field fixes (losses, timestamps, CSV storage PR, roof combiner)."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from pydantic import ValidationError

from pvsyst_auto.api.schemas import DesignLossRequest, LossRequest
from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.components.builder import synthesize_ond_from_datasheet, synthesize_pan_from_datasheet
from pvsyst_auto.energy.profiles import load_snapshot, parse_load_timestamp, prepare_load_profile
from pvsyst_auto.energy.unavailability import native_availability
from pvsyst_auto.engineering.diagnostics import diagnose_simulation_csv
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.workflows._design_losses import (
    apply_design_losses_to_vc0_text,
    build_loss_baseline_disclosure,
    normalize_design_losses,
)
from pvsyst_auto.workflows.bess_dispatch import _parse_load_timestamp
from pvsyst_auto.workflows.house_auto import allocate_roof_subarrays, hydrate_house_auto_layout, read_ond_electrical_limits
from pvsyst_auto.workflows.utility import preflight_utility_synthesis


def _write_crlf(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8"))


class _FakeCli:
    def __init__(self, workspace: Path):
        import threading
        self.workspace = workspace
        self._lock = threading.RLock()


class V059FieldFixesTests(unittest.TestCase):
    # --- Finding 1: Native design losses & baseline disclosure ---

    def test_design_loss_schema_separation_and_validation(self):
        with self.assertRaises(ValidationError) as ctx:
            LossRequest(soiling=2.0)  # non-design LossRequest stays clean
        self.assertIn((("soiling",), "extra_forbidden"), [(e["loc"], e["type"]) for e in ctx.exception.errors()])
        dl = DesignLossRequest(
            soiling=[1.0] * 12,
            unavailability={"mode": "random", "time_fraction_pct": 1.0, "period_count": 3, "random_seed": 42},
            dc_wiring_loss_pct=2.5,
        )
        self.assertEqual(dl.dc_wiring_loss_pct, 2.5)

        parsed, issues = normalize_design_losses({"soiling": 0.0, "dc_wiring_loss_pct": 0.0})
        self.assertEqual(issues, [])
        self.assertEqual(parsed["soiling"], {"mode": "constant", "yearly_loss_pct": 0.0})
        self.assertEqual(parsed["dc_wiring_loss_pct"], 0.0)

        for bad in (
            {"soiling": [1.0] * 11},
            {"soiling": 1.25},  # finer than 0.1
            {"soiling": True},
            {"dc_wiring_loss_pct": 99.0},
            {"dc_wiring_loss_pct": 1.234},
            {"unavailability": {"mode": "random", "time_fraction_pct": 10.0, "period_count": 1, "min_duration_hours": 1, "max_duration_hours": 24}},
        ):
            _, errs = normalize_design_losses(bad)
            self.assertTrue(errs, f"Expected validation error for {bad}")

    def test_utility_synthesis_extended_losses_and_baseline_disclosure(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "PVsyst8.1_Data"
            for sub in ("Projects", "Sites", "Meteo", "ComposPV/PVmodules", "ComposPV/Inverters", "Results", "Models"):
                (ws / sub).mkdir(parents=True, exist_ok=True)
            pan = synthesize_pan_from_datasheet(
                manufacturer="Sharp", model="NU-U235F2", pnom_w=235.0,
                isc_a=8.6, voc_v=37.0, imp_a=7.84, vmp_v=30.0, width_m=0.994, height_m=1.64,
            )[0]
            ond = synthesize_ond_from_datasheet(
                manufacturer="AE", model="PVP260", pnom_ac_kw=260.0, pmax_ac_kw=260.0,
                vmpp_min_v=295.0, vmpp_max_v=595.0, vabs_max_v=600.0,
                nb_mppt=1, nb_inputs=96, idc_max_a=925.0, effic_max_pct=97.5, effic_euro_pct=97.0,
            )[0]
            _write_crlf(ws / "ComposPV/PVmodules/Sharp235.PAN", pan)
            _write_crlf(ws / "ComposPV/Inverters/AE260.OND", ond)
            comp = ComponentStore(ws)
            store = VariantStore(ws, comp)
            pan_info = {"name": "Sharp235.PAN", "library": "workspace", "path": str(ws / "ComposPV/PVmodules/Sharp235.PAN"), "electrical": comp.inspect("PAN", "Sharp235.PAN")["electrical"]}
            ond_info = {"name": "AE260.OND", "library": "workspace", "path": str(ws / "ComposPV/Inverters/AE260.OND"), "electrical": comp.inspect("OND", "AE260.OND")["electrical"]}
            cap_plan = {
                "series_modules": 12, "string_count": 96, "inverter_count": 1, "mppt_per_inverter": 1,
                "module_count": 1152, "installed_dc_kw": 270.72, "installed_ac_kw": 260.0, "dc_ac_ratio": 1.0412,
            }
            base_spec = {
                "scope": "ground_sheds", "new_project": "LossBase.PRJ", "year": 2016,
                "tilt": 20.0, "azimuth": 0.0, "ground_layout": {"pitch_m": 9.7, "shed_count": 5},
            }
            prev_base, issues_base, _ = preflight_utility_synthesis(
                store, spec=base_spec, pan_info=pan_info, ond_info=ond_info, capacity_plan=cap_plan,
                sit_name="Site.SIT", met_name="Site.MET", allow_missing_site=True, allow_missing_met=True, dry_run=True,
            )
            self.assertEqual(issues_base, [])
            disc_base = prev_base["loss_baseline_disclosure"]
            self.assertEqual(disc_base["soiling"]["source"], "synthesized")
            self.assertEqual(disc_base["note"], "Soiling is 0% and no system outages are scheduled.")

            ext_spec = {
                **base_spec,
                "losses": {
                    "soiling": [3.0, 2.5, 2.0, 1.5, 1.0, 1.0, 1.0, 1.0, 1.5, 2.0, 2.5, 3.0],
                    "unavailability": {"mode": "random", "time_fraction_pct": 1.0, "period_count": 3, "min_duration_hours": 4, "max_duration_hours": 48, "random_seed": 19},
                    "dc_wiring_loss_pct": 3.0,
                },
            }
            prev_ext, issues_ext, _ = preflight_utility_synthesis(
                store, spec=ext_spec, pan_info=pan_info, ond_info=ond_info, capacity_plan=cap_plan,
                sit_name="Site.SIT", met_name="Site.MET", allow_missing_site=True, allow_missing_met=True, dry_run=True,
            )
            self.assertEqual(issues_ext, [])
            self.assertIn("Soiling=Soiling", prev_ext["vc0_text"])
            self.assertIn("SystemUnavail=TUnavailability", prev_ext["vc0_text"])
            self.assertIn("RSCablagePC=3.00", prev_ext["vc0_text"])
            disc_ext = prev_ext["loss_baseline_disclosure"]
            self.assertEqual(disc_ext["soiling"]["source"], "explicit")
            self.assertEqual(disc_ext["soiling"]["mode"], "monthly")
            self.assertEqual(disc_ext["unavailability"]["source"], "explicit")
            self.assertEqual(disc_ext["unavailability"]["mode"], "random")
            self.assertEqual(disc_ext["unavailability"]["random_seed"], 19)
            self.assertEqual(disc_ext["unavailability"]["period_count"], 3)
            self.assertAlmostEqual(disc_ext["unavailability"]["scheduled_hours"], 87.6, delta=0.2)
            self.assertIn("time_fraction_note", disc_ext["unavailability"])
            self.assertEqual(disc_ext["dc_wiring"]["loss_pct"], 3.0)
            self.assertGreater(disc_ext["dc_wiring"]["resistance_mohm"], 0.0)
            self.assertNotIn("note", disc_ext)

            # Explicit zero soiling preserves explicit source and still discloses 0% baseline note
            parsed_zero, _ = normalize_design_losses({"soiling": 0.0})
            vc0_zero, _ = apply_design_losses_to_vc0_text(prev_base["vc0_text"], store=store, parsed_losses=parsed_zero)
            disc_zero = build_loss_baseline_disclosure(vc0_text=vc0_zero, explicit_losses={"soiling": 0.0}, origin="synthesized")
            self.assertEqual(disc_zero["soiling"]["source"], "explicit")
            self.assertEqual(disc_zero["soiling"]["yearly_loss_pct"], 0.0)
            self.assertEqual(disc_zero["note"], "Soiling is 0% and no system outages are scheduled.")

    # --- Finding 2: Strict zero-second load & availability timestamps ---

    def test_zero_second_timestamps_and_roundtrip(self):
        from datetime import datetime, timedelta
        self.assertEqual(parse_load_timestamp("2019-01-01 00:00:00", "iso"), datetime(2019, 1, 1, 0, 0))
        self.assertEqual(parse_load_timestamp("2019-01-01T05:00:00", "iso"), datetime(2019, 1, 1, 5, 0))
        self.assertEqual(parse_load_timestamp("01.01.2019 00:00:00", "pvsyst_dot"), datetime(2019, 1, 1, 0, 0))
        self.assertEqual(parse_load_timestamp("01/01/2019 00:00:00", "pvsyst_slash"), datetime(2019, 1, 1, 0, 0))
        for bad, fmt in (
            ("2019-01-01 00:00:30", "iso"),
            ("2019-01-01T00:00:00Z", "iso"),
            ("2019-01-01 00:00:00+08:00", "iso"),
            ("2019-01-01 00:00:00.000", "iso"),
            ("01.01.2019T00:00:00", "pvsyst_dot"),
            ("2019-02-29 00:00:00", "iso"),
        ):
            with self.assertRaises(ValueError, msg=f"Should reject {bad} for {fmt}"):
                parse_load_timestamp(bad, fmt)

        self.assertEqual(_parse_load_timestamp("2019-01-01T02:00:00"), datetime(2019, 1, 1, 2, 0))
        self.assertIsNone(_parse_load_timestamp("2019-01-01 02:00:30"))
        self.assertIsNone(_parse_load_timestamp("2019-01-01T02:00:00Z"))

        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "PVsyst8.1_Data"
            for sub in ("UserData", "UserHourlyParams", "Results"):
                (ws / sub).mkdir(parents=True, exist_ok=True)
            cli = _FakeCli(ws)
            for year, expected_rows, sep in ((2019, 8760, " "), (2016, 8784, "T")):
                t0 = datetime(year, 1, 1, 0, 0)
                rows = ["Date;P Load", ";kW"]
                for i in range(expected_rows):
                    dt = t0 + timedelta(hours=i)
                    rows.append(f"{dt.strftime('%Y-%m-%d')}{sep}{dt.strftime('%H:%M:00')};12.5")
                csv_name = f"load_{year}.csv"
                out_name = f"norm_{year}.csv"
                (ws / "UserData" / csv_name).write_text("\n".join(rows) + "\n", encoding="utf-8")
                res = prepare_load_profile(
                    cli, csv_name=csv_name, year=year, output_name=out_name,
                    utc_offset_hours=-8, time_basis="local_standard_interval_start",
                    date_format="iso", dry_run=False,
                )
                self.assertEqual(res["status"], "prepared", res.get("issues"))
                rec, prof, vals = load_snapshot(ws, f"norm_{year}_load.json")
                self.assertEqual(len(vals), expected_rows)
                self.assertIn("01.01." + str(year) + " 00:00;", prof.read_text(encoding="ascii"))

                # Tampering normalized file with ':00' must fail strict normalized check
                tampered = prof.read_text(encoding="ascii").replace(" 00:00;", " 00:00:00;", 1)
                prof.write_text(tampered, encoding="ascii")
                with self.assertRaises(ValueError):
                    load_snapshot(ws, f"norm_{year}_load.json")

            # native_availability accepts ISO ':00' and 'T'
            t0 = datetime(2019, 1, 1, 0, 0)
            av_rows = ["Date;Grid Available", ";ratio"]
            for i in range(8760):
                dt = t0 + timedelta(hours=i)
                av_rows.append(f"{dt.strftime('%Y-%m-%dT%H:%M:00')};{'0' if i in (10, 11) else '1'}")
            (ws / "UserData" / "avail_2019.csv").write_text("\n".join(av_rows) + "\n", encoding="utf-8")
            _, meta = native_availability(
                ws, {"csv_name": "avail_2019.csv", "year": 2019, "utc_offset_hours": -8, "time_basis": "local_standard_interval_start"}, "\r\n",
            )
            self.assertEqual(meta["unavailable_hours"], 2)

    # --- Finding 3: CSV-only storage PR diagnostics ---

    def _write_diag_csv(self, path: Path, cols: list[str], units: list[str], rows: list[list[str]]) -> None:
        header = [
            "PVsyst Hourly Results",
            "", "", "", "", "", "", "", "", "",
            ";".join(["date", *cols]),
            ";".join(["", *units]),
            *[";".join(r) for r in rows],
        ]
        path.write_text("\n".join(header) + "\n", encoding="utf-8")

    def test_csv_only_storage_pr_and_battery_evidence(self):
        from datetime import datetime, timedelta
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            t0 = datetime(2019, 6, 1, 0, 0)
            # Case A: active battery discharge (>= 3%), PR=0.7465 under custom pr_min=0.80 -> medium (not high)
            rows_a = []
            for i in range(24):
                dt = (t0 + timedelta(hours=i)).strftime("%d/%m/%y %H:%M")
                day = 6 <= i <= 17
                rows_a.append([
                    dt, "500" if day else "0", "500" if day else "0",
                    "100" if day else "0", "40" if day else "15", "0.7465" if day else "0",
                    "30" if day else "0", "0" if day else "15",
                ])
            csv_a = p / "storage_7465.csv"
            self._write_diag_csv(csv_a, ["GlobHor", "GlobInc", "EArray", "E_Grid", "PR", "EBatCh", "EBatDis"], ["W/m2", "W/m2", "kW", "kW", "ratio", "kW", "kW"], rows_a)
            res_a = diagnose_simulation_csv(csv_a, thresholds={"pr_min": 0.80})
            self.assertFalse(res_a["variant_attribution_used"])
            self.assertEqual(res_a["storage_pr_metrics"]["evidence_source"], "csv_battery_discharge")
            self.assertIsNone(res_a["storage_pr_metrics"]["array_dc_pr"])
            pr_f = [f for f in res_a["findings"] if f["code"] == "PR_TOO_LOW"]
            self.assertEqual(len(pr_f), 1)
            self.assertEqual(pr_f[0]["severity"], "medium")

            # Case B: PR=0.25 with active discharge and no VC0 -> stays critical (never masked)
            rows_b = [[r[0], r[1], r[2], r[3], r[4], "0.25" if float(r[2]) > 0 else "0", r[6], r[7]] for r in rows_a]
            csv_b = p / "storage_025.csv"
            self._write_diag_csv(csv_b, ["GlobHor", "GlobInc", "EArray", "E_Grid", "PR", "EBatCh", "EBatDis"], ["W/m2", "W/m2", "kW", "kW", "ratio", "kW", "kW"], rows_b)
            res_b = diagnose_simulation_csv(csv_b)
            pr_fb = [f for f in res_b["findings"] if f["code"] == "PR_TOO_LOW"]
            self.assertEqual(pr_fb[0]["severity"], "critical")

            # Case C: Genuine zero-discharge nighttime export is still flagged even with battery columns present
            rows_c = []
            for i in range(24):
                dt = (t0 + timedelta(hours=i)).strftime("%d/%m/%y %H:%M")
                day = 6 <= i <= 17
                rows_c.append([
                    dt, "500" if day else "0", "500" if day else "0",
                    "100" if day else "0", "90" if day else ("5" if i == 2 else "0"), "0.85" if day else "0",
                    "0", "0",
                ])
            csv_c = p / "zero_dis_night.csv"
            self._write_diag_csv(csv_c, ["GlobHor", "GlobInc", "EArray", "E_Grid", "PR", "EBatCh", "EBatDis"], ["W/m2", "W/m2", "kW", "kW", "ratio", "kW", "kW"], rows_c)
            res_c = diagnose_simulation_csv(csv_c)
            self.assertIsNone(res_c.get("storage_pr_metrics"))
            self.assertIn("NIGHTTIME_EXPORT", [f["code"] for f in res_c["findings"]])

            # Case D: Battery SOC/charge present without EBatDis skips unclassifiable nighttime export & reports missing_column
            rows_d = [[r[0], r[1], r[2], r[3], r[4], r[5], "10"] for r in rows_c]
            csv_d = p / "missing_ebatdis.csv"
            self._write_diag_csv(csv_d, ["GlobHor", "GlobInc", "EArray", "E_Grid", "PR", "EBatCh"], ["W/m2", "W/m2", "kW", "kW", "ratio", "kW"], rows_d)
            res_d = diagnose_simulation_csv(csv_d)
            cov_d = {c["code"]: c for c in res_d["coverage"]}
            self.assertFalse(cov_d["NIGHTTIME_EXPORT"]["evaluated"])
            self.assertEqual(cov_d["NIGHTTIME_EXPORT"]["reason"], "missing_column")
            self.assertFalse(cov_d["E_GRID_EXCEEDS_EARRAY"]["evaluated"])

            # Case E: Exact 3% discharge boundary vs <3% boundary + unrecognized EBatDis unit + E_User-only non-storage
            # 12 daytime hours * 100 kW = 1200 kWh EArray; 3.0% = 36 kWh -> 12 night hours * 3.0 kW = 36 kWh
            rows_e3 = [
                [r[0], r[1], r[2], r[3], r[4], "0.7465" if float(r[2]) > 0 else "0", "3.0" if float(r[2]) > 0 else "0", "0" if float(r[2]) > 0 else "3.0"]
                for r in rows_a
            ]
            csv_e3 = p / "storage_3pct.csv"
            self._write_diag_csv(csv_e3, ["GlobHor", "GlobInc", "EArray", "E_Grid", "PR", "EBatCh", "EBatDis"], ["W/m2", "W/m2", "kW", "kW", "ratio", "kW", "kW"], rows_e3)
            res_e3 = diagnose_simulation_csv(csv_e3, thresholds={"pr_min": 0.80})
            self.assertEqual(res_e3["storage_pr_metrics"]["evidence_source"], "csv_battery_discharge")
            self.assertEqual([f for f in res_e3["findings"] if f["code"] == "PR_TOO_LOW"][0]["severity"], "medium")

            rows_e29 = [
                [r[0], r[1], r[2], r[3], r[4], "0.7465" if float(r[2]) > 0 else "0", "2.8" if float(r[2]) > 0 else "0", "0" if float(r[2]) > 0 else "2.8"]
                for r in rows_a
            ]
            csv_e29 = p / "storage_29pct.csv"
            self._write_diag_csv(csv_e29, ["GlobHor", "GlobInc", "EArray", "E_Grid", "PR", "EBatCh", "EBatDis"], ["W/m2", "W/m2", "kW", "kW", "ratio", "kW", "kW"], rows_e29)
            res_e29 = diagnose_simulation_csv(csv_e29, thresholds={"pr_min": 0.80})
            self.assertIsNone(res_e29.get("storage_pr_metrics"))
            self.assertEqual([f for f in res_e29["findings"] if f["code"] == "PR_TOO_LOW"][0]["severity"], "high")

            # Unrecognized EBatDis unit with EBatCh reports unrecognized_unit on E_GRID_EXCEEDS_EARRAY & NIGHTTIME_EXPORT
            csv_badu = p / "bad_unit_ebatdis.csv"
            self._write_diag_csv(csv_badu, ["GlobHor", "GlobInc", "EArray", "E_Grid", "PR", "EBatCh", "EBatDis"], ["W/m2", "W/m2", "kW", "kW", "ratio", "kW", "bogus"], rows_a)
            res_badu = diagnose_simulation_csv(csv_badu)
            cov_badu = {c["code"]: c for c in res_badu["coverage"]}
            self.assertEqual(cov_badu["NIGHTTIME_EXPORT"]["reason"], "unrecognized_unit")
            self.assertEqual(cov_badu["E_GRID_EXCEEDS_EARRAY"]["reason"], "unrecognized_unit")

            # Pure E_User column without battery columns does NOT mark storage context
            rows_u = [[r[0], r[1], r[2], r[3], r[4], "0.85" if float(r[2]) > 0 else "0", "20"] for r in rows_c]
            csv_u = p / "load_only.csv"
            self._write_diag_csv(csv_u, ["GlobHor", "GlobInc", "EArray", "E_Grid", "PR", "E_User"], ["W/m2", "W/m2", "kW", "kW", "ratio", "kW"], rows_u)
            res_u = diagnose_simulation_csv(csv_u)
            self.assertIn("NIGHTTIME_EXPORT", [f["code"] for f in res_u["findings"]])

            # Partial missing EBatDis cell marks E_GRID_EXCEEDS_EARRAY & NIGHTTIME_EXPORT incomplete_column
            rows_part = [list(r) for r in rows_a]
            rows_part[2][7] = ""  # missing EBatDis on one night hour
            csv_part = p / "partial_ebatdis.csv"
            self._write_diag_csv(csv_part, ["GlobHor", "GlobInc", "EArray", "E_Grid", "PR", "EBatCh", "EBatDis"], ["W/m2", "W/m2", "kW", "kW", "ratio", "kW", "kW"], rows_part)
            res_part = diagnose_simulation_csv(csv_part)
            cov_part = {c["code"]: c for c in res_part["coverage"]}
            self.assertFalse(cov_part["NIGHTTIME_EXPORT"]["evaluated"])
            self.assertEqual(cov_part["NIGHTTIME_EXPORT"]["reason"], "incomplete_column")
            self.assertFalse(cov_part["E_GRID_EXCEEDS_EARRAY"]["evaluated"])
            self.assertEqual(cov_part["E_GRID_EXCEEDS_EARRAY"]["reason"], "incomplete_column")

            # Disjoint EArray/E_Grid vs EBatDis intervals must NOT downgrade high PR_TOO_LOW
            rows_disj = []
            for i in range(24):
                dt = (t0 + timedelta(hours=i)).strftime("%d/%m/%y %H:%M")
                first = i < 12
                rows_disj.append([
                    dt, "500" if first else "0", "500" if first else "0",
                    "100" if first else "", "60" if first else "", "0.60" if first else "0",
                    "0" if first else "", "" if first else "5.0",
                ])
            csv_disj = p / "disjoint_ebatdis.csv"
            self._write_diag_csv(csv_disj, ["GlobHor", "GlobInc", "EArray", "E_Grid", "PR", "EBatCh", "EBatDis"], ["W/m2", "W/m2", "kW", "kW", "ratio", "kW", "kW"], rows_disj)
            res_disj = diagnose_simulation_csv(csv_disj)
            self.assertIsNone(res_disj.get("storage_pr_metrics"))
            self.assertEqual([f for f in res_disj["findings"] if f["code"] == "PR_TOO_LOW"][0]["severity"], "high")

            # Negative EBatDis must NOT be abs()-converted into active discharge evidence
            rows_neg = [[r[0], r[1], r[2], r[3], r[4], "0.60" if float(r[2]) > 0 else "0", "0", "-4.0"] for r in rows_a]
            csv_neg = p / "negative_ebatdis.csv"
            self._write_diag_csv(csv_neg, ["GlobHor", "GlobInc", "EArray", "E_Grid", "PR", "EBatCh", "EBatDis"], ["W/m2", "W/m2", "kW", "kW", "ratio", "kW", "kW"], rows_neg)
            res_neg = diagnose_simulation_csv(csv_neg)
            self.assertIsNone(res_neg.get("storage_pr_metrics"))
            self.assertEqual([f for f in res_neg["findings"] if f["code"] == "PR_TOO_LOW"][0]["severity"], "high")

    # --- Finding 4: Roof central/combiner inverter & zero silent trimming ---

    def test_roof_combiner_satcon_full_24_strings_and_zero_silent_trim(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "PVsyst8.1_Data"
            for sub in ("Projects", "Sites", "Meteo", "ComposPV/PVmodules", "ComposPV/Inverters"):
                (ws / sub).mkdir(parents=True, exist_ok=True)
            pan = synthesize_pan_from_datasheet(
                manufacturer="Sharp", model="NU-U235F2", pnom_w=235.0,
                isc_a=8.6, voc_v=37.0, imp_a=7.84, vmp_v=30.0, width_m=0.994, height_m=1.64,
            )[0]
            satcon = synthesize_ond_from_datasheet(
                manufacturer="Satcon", model="PowerGatePlus75", pnom_ac_kw=75.0, pmax_ac_kw=75.0,
                vmpp_min_v=295.0, vmpp_max_v=595.0, vabs_max_v=600.0,
                nb_mppt=1, nb_inputs=1, idc_max_a=240.0, effic_max_pct=96.5, effic_euro_pct=96.0,
            )[0]
            low_curr = synthesize_ond_from_datasheet(
                manufacturer="TinyCurr", model="TC75", pnom_ac_kw=75.0, pmax_ac_kw=75.0,
                vmpp_min_v=295.0, vmpp_max_v=595.0, vabs_max_v=600.0,
                nb_mppt=1, nb_inputs=1, idc_max_a=140.0, effic_max_pct=96.5, effic_euro_pct=96.0,
            )[0]
            _write_crlf(ws / "ComposPV/PVmodules/F58_Sharp235.PAN", pan)
            _write_crlf(ws / "ComposPV/Inverters/F58_Satcon75.OND", satcon)
            _write_crlf(ws / "ComposPV/Inverters/LowCurr75.OND", low_curr)
            # Ambiguous OND missing NbInputs & IDCMax
            ambig = "\n".join(
                ln for ln in satcon.splitlines()
                if not ln.strip().startswith(("NbInputs=", "IDCMax="))
            ) + "\n"
            _write_crlf(ws / "ComposPV/Inverters/Ambig75.OND", ambig)

            comp = ComponentStore(ws)
            store = VariantStore(ws, comp)
            lim_satcon = read_ond_electrical_limits(comp, "F58_Satcon75.OND")
            self.assertTrue(lim_satcon["external_combiner_capable"])
            lim_ambig = read_ond_electrical_limits(comp, "Ambig75.OND")
            self.assertFalse(lim_ambig["external_combiner_capable"])

            # Invalid declared NbInputs=0 must raise instead of normalizing into combiner-capable
            bad_ond = satcon.replace("NbInputs=1", "NbInputs=0")
            _write_crlf(ws / "ComposPV/Inverters/BadZero75.OND", bad_ond)
            with self.assertRaisesRegex(ValueError, "invalid NbInputs"):
                read_ond_electrical_limits(comp, "BadZero75.OND")

            nist_req = {
                "new_project": "NISTRoof_v59.PRJ", "variant_name": "VC0", "year": 2016,
                "site_name": "NIST.SIT", "met_name": "NIST.MET",
                "pan_name": "F58_Sharp235.PAN", "ond_name": "F58_Satcon75.OND",
                "shading_mode": "module_layout", "wiring_mode": "shade_aware_native",
                "auto_layout": {
                    "roof": {"length_m": 54, "width_m": 29, "eave_height_m": 5.5, "parapet_height_m": 0.5, "setback_m": 0.75},
                    "orientation": "landscape", "tilt_deg": 10, "azimuth_deg": 0, "pitch_m": 1.25,
                    "modules_per_string": 13, "target_dc_kw": 73.32, "max_table_columns": 52,
                    "string_aligned_tables": True, "latitude_deg": 39.1354,
                },
                "obstacles": [
                    {"kind": "building", "name": "Vent1", "origin_m": [13, 8, 5.5], "length_m": 1.2, "width_m": 1.1, "height_m": 1.4, "roof": {"kind": "flat"}},
                    {"kind": "building", "name": "Vent2", "origin_m": [35, 13, 5.5], "length_m": 1.2, "width_m": 1.1, "height_m": 1.4, "roof": {"kind": "flat"}},
                    {"kind": "building", "name": "Vent3", "origin_m": [19, 20, 5.5], "length_m": 1.2, "width_m": 1.1, "height_m": 2.0, "roof": {"kind": "flat"}},
                ],
            }
            hyd, summ = hydrate_house_auto_layout(store, comp, nist_req)
            self.assertEqual(summ["table_count"], 12)
            self.assertEqual(summ["total_modules"], 312)
            self.assertEqual(summ["total_strings"], 24)
            self.assertEqual(hyd["subarrays"][0]["n_inverter"], 1)
            self.assertEqual(hyd["subarrays"][0]["n_string_ch"], 24)
            self.assertTrue(summ.get("external_dc_combiner_required"))
            self.assertTrue(any("External DC combiner required" in w for w in (summ.get("warnings") or ())))

            # Insufficient current OND fails preflight instead of silently trimming 24 strings down
            with self.assertRaisesRegex(ValueError, "Cannot allocate"):
                hydrate_house_auto_layout(store, comp, {**nist_req, "ond_name": "LowCurr75.OND"})

            # Ambiguous OND missing NbInputs/IDCMax is NOT treated as combiner-capable
            with self.assertRaisesRegex(ValueError, "Cannot allocate"):
                hydrate_house_auto_layout(store, comp, {**nist_req, "ond_name": "Ambig75.OND"})

            # 0.04 DC/AC ratio on single inverter rejected cleanly before CLI launch
            with self.assertRaisesRegex(ValueError, "Cannot allocate"):
                allocate_roof_subarrays(
                    [{"subarray_id": 1, "orientation_id": 1, "n_mod_serie": 13, "n_string_ch": 1}],
                    pan_name="F58_Sharp235.PAN", ond_name="F58_Satcon75.OND",
                    mod_wp=235.0, ond_ac_kw=75.0, nb_mppt=1, max_parallel=24,
                )

            # Shared E-W dome counts shared physical inverter once (2 x 13 x 235W = 6.11 kWp on 1 x 6 kW = 1.018 DC/AC)
            dome_subs = allocate_roof_subarrays(
                [
                    {"subarray_id": 1, "orientation_id": 1, "n_mod_serie": 13, "n_string_ch": 1},
                    {"subarray_id": 2, "orientation_id": 2, "n_mod_serie": 13, "n_string_ch": 1},
                ],
                pan_name="F58_Sharp235.PAN", ond_name="Shared6K.OND",
                mod_wp=235.0, ond_ac_kw=6.0, nb_mppt=2, max_parallel=2,
            )
            self.assertEqual(dome_subs[0]["power_sharing_inverter_id"], 0)
            self.assertEqual(dome_subs[0]["n_inverter"], 1)

            # Stand-alone scope rejects extended losses cleanly
            from pvsyst_auto.workflows.design import simulate_design
            sa_res = simulate_design(
                _FakeCli(ws), store,
                spec={"scope": "stand_alone", "new_project": "SA.PRJ", "losses": {"soiling": 2.0}},
                dry_run=True,
            )
            self.assertEqual(sa_res["status"], "blocked")
            self.assertTrue(any("Stand-Alone" in str(i.get("message", "")) for i in sa_res["issues"]))

    def test_template_extended_losses_and_cabling_feedback_conflict(self):
        import hashlib
        from pvsyst_auto.api.schemas import SingleDesignRequest
        from pvsyst_auto.api.simulation import pvsyst_simulate_design
        from pvsyst_auto.project.synthesize import synthesize_project_text, synthesize_variant_text
        from pvsyst_auto.workflows._design_losses import apply_template_dc_wiring_loss
        from pvsyst_auto.workflows.design_selector_roof import preflight_roof_candidate

        with self.assertRaisesRegex(ValueError, "apply_cabling_feedback"):
            pvsyst_simulate_design(
                spec=SingleDesignRequest(
                    new_project="Conflict.PRJ", year=2019, target_dc_kw=100.0,
                    losses=DesignLossRequest(dc_wiring_loss_pct=2.0),
                ),
                apply_cabling_feedback=True,
                dry_run=True,
            )

        # Non-dry-run template dc_wiring_loss_pct commit exercises SHA check, cache-strip, backup, and readback
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "PVsyst8.1_Data"
            for sub in ("Projects", "ComposPV/PVmodules", "ComposPV/Inverters"):
                (ws / sub).mkdir(parents=True, exist_ok=True)
            pan = synthesize_pan_from_datasheet(
                manufacturer="Sharp", model="NU-U235F2", pnom_w=235.0,
                isc_a=8.6, voc_v=37.0, imp_a=7.84, vmp_v=30.0, width_m=0.994, height_m=1.64,
            )[0]
            ond = synthesize_ond_from_datasheet(
                manufacturer="AE", model="PVP260", pnom_ac_kw=260.0, pmax_ac_kw=260.0,
                vmpp_min_v=295.0, vmpp_max_v=595.0, vabs_max_v=600.0,
                nb_mppt=1, nb_inputs=96, idc_max_a=925.0, effic_max_pct=97.5, effic_euro_pct=97.0,
            )[0]
            _write_crlf(ws / "ComposPV/PVmodules/Sharp235.PAN", pan)
            _write_crlf(ws / "ComposPV/Inverters/AE260.OND", ond)
            comp = ComponentStore(ws)
            store = VariantStore(ws, comp)
            site_body = ["Comment=Site;;", "Version=8.1.7", "Flags=$0006083F", "NomF=S.SIT", "Site=S", "Latitude=39.1", "Longitude=-77.2", "Altitude=140", "TimeZone=-5.0", "HLeg=True", "UnitsDisp=kWh_m2_m", "Albedo=0.20"]
            prj_txt = synthesize_project_text(project_comment="TplDC", met_name="S.MET", site_body=site_body)
            vc0_txt = synthesize_variant_text(
                variant_comment="TplDC", site_body=site_body,
                meteo_lines=["  PVObject_MeteoSimul=pvMeteo", "    Flags=$010084E1", "    NomF=S.MET", "    SiteM=S", "  End of PVObject pvMeteo"],
                orientations=[{"id": 1, "field_type": "FixedPlane", "tilt_deg": 20.0, "azimuth_deg": 0.0}],
                subarrays=[{"subarray_id": 1, "orientation_id": 1, "pan_name": "Sharp235.PAN", "ond_name": "AE260.OND", "n_mod_serie": 12, "n_string_ch": 96, "n_inverter": 1, "n_inv_mppt": 1, "pnom_ac_in_mppt": 260.0}],
            )
            store.create_project("TplDC.PRJ", prj_txt, {"VC0": vc0_txt})
            raw_before = store._read(store._path("TplDC.PRJ", "VC0"))
            sha_before = hashlib.sha256(raw_before).hexdigest()
            res_dc = apply_template_dc_wiring_loss(store, "TplDC.PRJ", "VC0", sha_before, 2.5)
            self.assertEqual(res_dc["status"], "updated")
            self.assertNotEqual(res_dc["sha256"], sha_before)
            self.assertTrue(res_dc["backup_name"])
            vc0_after = store._read(store._path("TplDC.PRJ", "VC0")).decode("utf-8-sig")
            self.assertIn("RSCablagePC=2.50", vc0_after)
            disc = build_loss_baseline_disclosure(vc0_text=vc0_after, explicit_losses={"dc_wiring_loss_pct": 2.5, "ageing": {"enabled": True, "simulation_year": 10}}, origin="inherited")
            self.assertEqual(disc["dc_wiring"]["loss_pct"], 2.5)
            self.assertEqual(disc["ageing"]["simulation_year"], 10)

            # Roof selector preflight propagates external combiner warning
            pf = preflight_roof_candidate(
                _FakeCli(ws), store,
                {"warnings": ["External DC combiner required: 24 parallel strings"], "house_request": {}},
                weather={"mode": "open_meteo"}, allow_window_creation=False,
            )
            self.assertEqual(pf["status"], "ready_for_weather")
            self.assertIn("External DC combiner required: 24 parallel strings", pf["warnings"])


if __name__ == "__main__":
    unittest.main()
