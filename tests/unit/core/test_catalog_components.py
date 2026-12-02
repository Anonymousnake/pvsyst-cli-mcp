"""Unit and regression tests for the independent datasheet-to-PVsyst component catalog module."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
import io
import json
import math
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pvsyst_auto.catalog import (
    CatalogStore,
    audit_datasheet,
    build_catalog_batch,
    build_catalog_component,
    validate_datasheet_physics,
)
from pvsyst_auto.catalog import cli as catalog_cli
from pvsyst_auto.components.single_diode import synthesize_ond_from_datasheet
from pvsyst_auto.components.store import ComponentStore
from tests._fixtures import FakeCliBase, init_workspace


def _pan_request(**overrides) -> dict:
    req = {
        "component_type": "PAN",
        "manufacturer": "LongiDemo",
        "model": "LR5-72HBD-585M",
        "sources": {"DS1": {"title": "LongiDemo 585W Datasheet Rev2", "page": 1}},
        "fields": {
            "pnom_w": 585.0,
            "voc_v": 51.6,
            "isc_a": 14.32,
            "vmp_v": 43.3,
            "imp_a": 13.51,
            "width_m": 1134.0,
            "height_m": 2278.0,
            "n_cells_s": 72,
            "n_cells_p": 2,
            "mu_voc_mv_per_c": -0.25,
            "mu_pmp_pct_per_c": -0.30,
            "mu_isc_ma_per_c": 0.045,
            "vmax_iec_v": 1500.0,
            "is_bifacial": True,
            "bifaciality_factor": 80.0,
            "depth_m": 30.0,
            "weight_kg": 32.0,
            "n_diode": 3,
            "vmax_ul_v": 1500.0,
            "technol": "mtSiMono",
        },
        "units": {
            "width_m": "mm",
            "height_m": "mm",
            "depth_m": "mm",
            "mu_voc_mv_per_c": "%/degC",
            "mu_isc_ma_per_c": "%/degC",
            "bifaciality_factor": "%",
        },
    }
    req.update(overrides)
    return req


def _ond_request(**overrides) -> dict:
    req = {
        "component_type": "OND",
        "manufacturer": "SungrowDemo",
        "model": "SG110CX-V11",
        "sources": {"DS2": {"title": "SG110CX Datasheet", "page": 2}},
        "fields": {
            "pnom_ac_kw": 100.0,
            "pmax_ac_kw": 110.0,
            "vout_ac_v": 400.0,
            "phases": 3,
            "vmpp_min_v": 200.0,
            "vmpp_max_v": 1000.0,
            "vabs_max_v": 1100.0,
            "nb_mppt": 9,
            "nb_inputs": 18,
            "idc_max_per_mppt_a": 30.0,
            "effic_max_pct": 98.7,
            "effic_euro_pct": 98.3,
        },
    }
    req.update(overrides)
    return req


def _bess_request(**overrides) -> dict:
    req = {
        "component_type": "BESS",
        "manufacturer": "CatlDemo",
        "model": "EnerOne-215kWh",
        "sources": {"DS3": {"title": "215kWh C&I Liquid-Cooled Cabinet Spec", "page": 1}},
        "fields": {
            "coupling_type": "ac_cabinet",
            "chemistry": "LFP",
            "rated_energy_kwh": 215.0,
            "rated_power_kw": 100.0,
            "nominal_voltage_v": 768.0,
            "ac_voltage_v": 400.0,
            "round_trip_efficiency_pct": 88.0,
            "dod_max_pct": 90.0,
            "cycle_life_80dod": 6000,
        },
    }
    req.update(overrides)
    return req


class CatalogComponentsTests(unittest.TestCase):
    def test_tier1_missing_blocks_with_questions_and_forbids_assumption_bypass(self) -> None:
        req = _pan_request()
        del req["fields"]["voc_v"]
        del req["fields"]["bifaciality_factor"]
        req["accepted_assumptions"] = ["voc_v"]

        res = audit_datasheet(req)
        self.assertEqual(res["status"], "blocked")
        missing_fields = {q["field"] for q in res["missing_questions"]}
        self.assertIn("voc_v", missing_fields)
        self.assertIn("bifaciality_factor", missing_fields)
        self.assertTrue(any(e["code"] == "tier1_cannot_be_assumed" and e["field"] == "voc_v" for e in res["errors"]))
        q_voc = next(q for q in res["missing_questions"] if q["field"] == "voc_v")
        self.assertTrue(q_voc["question_zh"] and q_voc["question_en"])

        bess = _bess_request()
        del bess["fields"]["ac_voltage_v"]
        b_res = audit_datasheet(bess)
        self.assertEqual(b_res["status"], "blocked")
        self.assertIn("ac_voltage_v", {q["field"] for q in b_res["missing_questions"]})

    def test_tier3_requires_explicit_confirmation_never_silent_defaults(self) -> None:
        ond = _ond_request()
        res = audit_datasheet(ond)
        self.assertEqual(res["status"], "needs_confirmation")
        self.assertEqual(res["errors"], [])
        self.assertEqual(res["missing_questions"], [])
        gap_keys = set(res["confirmable_assumption_keys"])
        self.assertTrue({"p_seuil_w", "night_loss_w", "isc_max_per_mppt_a", "width_m", "weight_kg"}.issubset(gap_keys))

        with tempfile.TemporaryDirectory() as td:
            blocked_build = build_catalog_component(ond, catalog_dir=td, dry_run=False)
            self.assertEqual(blocked_build["status"], "needs_confirmation")
            self.assertFalse(blocked_build["created"])
            self.assertEqual(list(Path(td).iterdir()), [])

            ond_confirmed = dict(ond, accepted_assumptions=res["confirmable_assumption_keys"])
            built = build_catalog_component(ond_confirmed, catalog_dir=td, dry_run=False)
            self.assertEqual(built["status"], "created")
            self.assertTrue(built["created"])
            self.assertEqual(built["index_entry"]["trust_tier"], "datasheet_verified_with_assumptions")
            self.assertIn("p_seuil_w", built["index_entry"]["assumption_fields"])
            self.assertEqual(built["index_entry"]["specs"]["idc_max_per_mppt_a"], 30.0)
            self.assertEqual(built["index_entry"]["specs"]["application_class"], "ci_lv_400v")

    def test_layer1_physics_hard_errors_and_layer2_non_mutating_correction_suggestions(self) -> None:
        bad_pan = _pan_request()
        bad_pan["fields"].update({
            "pnom_w": 550.0,
            "n_cells_s": 144,
            "n_cells_p": 1,
            "mu_pmp_pct_per_c": 0.30,
            "width_m": 1134.0,
        })
        bad_pan["units"]["width_m"] = "m"
        orig_snapshot = json.dumps(bad_pan, sort_keys=True)
        res = audit_datasheet(bad_pan)
        self.assertEqual(json.dumps(bad_pan, sort_keys=True), orig_snapshot, "Audit must never mutate caller input")
        self.assertEqual(res["status"], "blocked")
        codes = {e["code"] for e in res["errors"]}
        self.assertTrue({"pnom_vi_mismatch", "half_cut_cell_count_trap", "positive_temp_coeff", "implausible_dimension"}.issubset(codes))
        sugg_by_field = {s["field"]: s for s in res["correction_suggestions"]}
        self.assertEqual(sugg_by_field["n_cells_s"]["suggested_value"], 72)
        self.assertEqual(sugg_by_field["n_cells_p"]["suggested_value"], 2)
        self.assertAlmostEqual(sugg_by_field["mu_pmp_pct_per_c"]["suggested_value"], -0.30)
        self.assertAlmostEqual(sugg_by_field["width_m"]["suggested_value"], 1.134)

        bad_ond = _ond_request()
        del bad_ond["fields"]["idc_max_per_mppt_a"]
        bad_ond["fields"].update({
            "idc_max_a": 30.0,
            "effic_max_pct": 0.987,
            "phases": 1,
            "vout_ac_v": 400.0,
        })
        res_ond = audit_datasheet(bad_ond)
        self.assertEqual(res_ond["status"], "blocked")
        ond_codes = {e["code"] for e in res_ond["errors"]}
        self.assertTrue({"idc_too_low_for_pnom", "ratio_as_pct", "phase_voltage_mismatch"}.issubset(ond_codes))
        ond_sugg = {s["field"]: s for s in res_ond["correction_suggestions"]}
        self.assertAlmostEqual(ond_sugg["idc_max_a"]["suggested_value"], 270.0)
        self.assertAlmostEqual(ond_sugg["effic_max_pct"]["suggested_value"], 98.7)

        bad_bess = _bess_request()
        bad_bess["fields"].update({
            "capacity_ah": 500.0,
            "n_cells_s": 100,
            "round_trip_efficiency_pct": 95.0,
        })
        res_bess = audit_datasheet(bad_bess)
        self.assertEqual(res_bess["status"], "blocked")
        bess_codes = {e["code"] for e in res_bess["errors"]}
        self.assertTrue({"energy_ah_mismatch", "cell_voltage_out_of_range"}.issubset(bess_codes))
        self.assertTrue(any(w["code"] == "likely_dc_rte_not_ac" for w in res_bess["warnings"]))
        bess_sugg = {s["field"]: s for s in res_bess["correction_suggestions"]}
        self.assertEqual(bess_sugg["n_cells_s"]["suggested_value"], 240)

    def test_dual_layer_bess_batch_search_sync_collision_and_truthful_native_verify(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cat_dir = Path(td) / "catalog"
            ws_dir = init_workspace(Path(td) / "PVsyst8.1_Data")

            pan = _pan_request()
            ond_ci = _ond_request()
            ond_ci["accepted_assumptions"] = audit_datasheet(ond_ci)["confirmable_assumption_keys"]
            ond_1p = _ond_request(model="SG5K-1P")
            ond_1p["fields"].update({
                "pnom_ac_kw": 5.0, "pmax_ac_kw": 5.5, "vout_ac_v": 230.0, "phases": 1,
                "vmpp_min_v": 90.0, "vmpp_max_v": 560.0, "vabs_max_v": 600.0,
                "nb_mppt": 2, "nb_inputs": 2, "idc_max_per_mppt_a": 16.0,
            })
            ond_1p["accepted_assumptions"] = audit_datasheet(ond_1p)["confirmable_assumption_keys"]
            bess = _bess_request()
            bess_audit = audit_datasheet(bess)
            self.assertIn("max_charge_current_a", bess_audit["confirmable_assumption_keys"])
            self.assertIn("max_discharge_current_a", bess_audit["confirmable_assumption_keys"])
            bess["accepted_assumptions"] = bess_audit["confirmable_assumption_keys"]

            batch = build_catalog_batch([pan, ond_ci, ond_1p, bess], catalog_dir=cat_dir, dry_run=False)
            self.assertEqual(batch["total"], 4)
            self.assertEqual(batch["committed_count"], 4)
            self.assertEqual(batch["counts"], {"created": 4})

            ond_1p_file = Path(batch["items"][2]["artifacts"]["native_file"])
            self.assertIn("MonoTri=Mono", ond_1p_file.read_text(encoding="utf-8-sig"))

            bess_item = batch["items"][3]
            self.assertEqual(Path(bess_item["artifacts"]["native_file"]).suffix, ".BTR")
            self.assertTrue(Path(bess_item["artifacts"]["bess_spec_file"]).is_file())
            bess_spec = json.loads(Path(bess_item["artifacts"]["bess_spec_file"]).read_text(encoding="utf-8"))
            self.assertEqual(bess_spec["coupling_type"], "ac_cabinet")
            self.assertAlmostEqual(bess_spec["c_rate"], round(100.0 / 215.0, 3))
            self.assertAlmostEqual(bess_spec["usable_energy_kwh"], 193.5)
            self.assertAlmostEqual(bess_item["index_entry"]["specs"]["usable_energy_kwh"], 193.5)

            store = CatalogStore(cat_dir)
            ci_onds = store.search(component_type="OND", ac_voltage_v=400.0, min_idc_per_mppt_a=25.0)
            self.assertEqual([r["model"] for r in ci_onds], ["SG110CX-V11"])
            ac_bess = store.search(component_type="BESS", coupling_type="ac_cabinet")
            self.assertEqual([r["model"] for r in ac_bess], ["EnerOne-215kWh"])

            with self.assertRaises(FileExistsError):
                build_catalog_component(pan, catalog_dir=cat_dir, dry_run=False, overwrite=False)

            sync1 = store.sync_to_workspace(ws_dir, include_bess_specs=True)
            self.assertEqual(sync1["copied_count"], 4)
            self.assertEqual(sync1["skipped_existing_count"], 0)
            self.assertFalse(any(p.suffix == ".json" for p in (ws_dir / "ComposPV" / "Batteries").iterdir()))
            self.assertTrue(any(p.suffix == ".json" for p in (ws_dir / "UserData" / "BessCatalog").iterdir()))

            cstore = ComponentStore(ws_dir)
            for kind_code, fname in (
                ("PAN", Path(batch["items"][0]["artifacts"]["native_file"]).name),
                ("OND", ond_1p_file.name),
                ("BTR", Path(bess_item["artifacts"]["native_file"]).name),
            ):
                val_rep = cstore.validate(kind_code, fname)
                self.assertEqual(val_rep["structural_errors"], [], val_rep)
                self.assertEqual(val_rep["known_value_errors"], [], val_rep)

            sync2 = store.sync_to_workspace(ws_dir, overwrite=False, include_bess_specs=True)
            self.assertEqual(sync2["copied_count"], 0)
            self.assertEqual(sync2["skipped_existing_count"], 4)

            # P1 #6: verify_native=True blocks cleanly without CLI; with CLI probes availability & Python validation
            # without falsely setting native_verified=True (so verified_only stays truthful).
            no_cli = build_catalog_component(pan, catalog_dir=cat_dir, dry_run=True, verify_native=True, cli=None)
            self.assertEqual(no_cli["status"], "blocked")
            with_cli = build_catalog_component(pan, catalog_dir=cat_dir, dry_run=True, verify_native=True, cli=FakeCliBase(ws_dir))
            self.assertEqual(with_cli["status"], "preview")
            nv = with_cli["native_verification"]
            self.assertTrue(nv["check_passed"])
            self.assertTrue(nv["cli_available"])
            self.assertTrue(nv["python_validated"])
            self.assertFalse(nv["native_cli_loaded"])
            self.assertFalse(nv["native_verified"])
            self.assertFalse(with_cli["index_entry"]["native_verified"])
            self.assertEqual(store.search(verified_only=True), [])

    def test_store_security_ownership_concurrency_and_bess_sync_atomicity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cat_dir = root / "cat"
            ws_dir = init_workspace(root / "PVsyst8.1_Data")

            # P1 #2: preview rejects invalid explicit IDs & filenames before apply.
            bad_id = audit_datasheet(_pan_request(component_id="../evil"))
            self.assertEqual(bad_id["status"], "blocked")
            self.assertTrue(any(e["code"] == "invalid_component_id" for e in bad_id["errors"]))
            bad_fn = audit_datasheet(_pan_request(native_filename="../escape.PAN"))
            self.assertEqual(bad_fn["status"], "blocked")
            self.assertTrue(any(e["code"] == "invalid_native_filename" for e in bad_fn["errors"]))
            wrong_ext = audit_datasheet(_pan_request(native_filename="wrong.OND"))
            self.assertEqual(wrong_ext["status"], "blocked")

            # Build PAN A and PAN B.
            pan_a = _pan_request(component_id="PAN_A", native_filename="ModA.PAN")
            res_a = build_catalog_component(pan_a, catalog_dir=cat_dir, dry_run=False)
            self.assertEqual(res_a["status"], "created")

            # P1 #4: overwrite=True CANNOT overwrite a file owned by a DIFFERENT component_id.
            pan_b_hijack = _pan_request(component_id="PAN_B", model="Other585", native_filename="ModA.PAN")
            with self.assertRaises(FileExistsError):
                build_catalog_component(pan_b_hijack, catalog_dir=cat_dir, dry_run=False, overwrite=True)

            # Overwriting the SAME component_id with a renamed filename removes the old artifact.
            pan_a_renamed = _pan_request(component_id="PAN_A", native_filename="ModA_v2.PAN")
            res_a2 = build_catalog_component(pan_a_renamed, catalog_dir=cat_dir, dry_run=False, overwrite=True)
            self.assertEqual(res_a2["status"], "created")
            self.assertFalse((cat_dir / "PVmodules" / "ModA.PAN").exists())
            self.assertTrue((cat_dir / "PVmodules" / "ModA_v2.PAN").is_file())

            # P1 #2: get() rejects tampered escaping provenance_relpath in catalog_index.json.
            secret = root / "outside.json"
            secret.write_text('{"secret": true}', encoding="utf-8")
            idx_path = cat_dir / "catalog_index.json"
            orig_idx = idx_path.read_text(encoding="utf-8")
            tampered = json.loads(orig_idx)
            tampered["components"]["PAN_A"]["provenance_relpath"] = "../outside.json"
            idx_path.write_text(json.dumps(tampered), encoding="utf-8")
            with self.assertRaises(ValueError):
                CatalogStore(cat_dir).get("PAN_A")
            idx_path.write_text(orig_idx, encoding="utf-8")

            # P1 #3: concurrent multi-instance saves do not lose index entries.
            def _save_worker(i: int) -> None:
                req = _pan_request(component_id=f"PAN_CONC_{i}", model=f"Conc-{i}", native_filename=f"Conc_{i}.PAN")
                build_catalog_component(req, catalog_dir=cat_dir, dry_run=False)

            with ThreadPoolExecutor(max_workers=4) as ex:
                list(ex.map(_save_worker, range(6)))
            loaded = CatalogStore(cat_dir).load_index()["components"]
            for i in range(6):
                self.assertIn(f"PAN_CONC_{i}", loaded)

            # P1 #5: BESS sync verifies SHA-256, requires sidecar, respects overwrite=False on sidecar, and rolls back pair.
            bess = _bess_request(component_id="BESS_SYNC", native_filename="SyncBess.BTR")
            bess["accepted_assumptions"] = audit_datasheet(bess)["confirmable_assumption_keys"]
            bess_res = build_catalog_component(bess, catalog_dir=cat_dir, dry_run=False)
            self.assertEqual(bess_res["status"], "created")

            # Existing sidecar with overwrite=False skips BOTH .BTR and .bess.json.
            bess_ws_dir = ws_dir / "UserData" / "BessCatalog"
            bess_ws_dir.mkdir(parents=True, exist_ok=True)
            preexisting_sidecar = bess_ws_dir / "BESS_SYNC.bess.json"
            preexisting_sidecar.write_text('{"sentinel": 1}', encoding="utf-8")
            skip_res = CatalogStore(cat_dir).sync_to_workspace(
                ws_dir, component_ids=["BESS_SYNC"], overwrite=False, include_bess_specs=True,
            )
            self.assertEqual(skip_res["copied_count"], 0)
            self.assertEqual(skip_res["skipped_existing_count"], 1)
            self.assertFalse((ws_dir / "ComposPV" / "Batteries" / "SyncBess.BTR").exists())
            self.assertEqual(json.loads(preexisting_sidecar.read_text(encoding="utf-8")), {"sentinel": 1})
            preexisting_sidecar.unlink()

            # Missing catalog BESS spec fails loudly instead of reporting synced.
            bess_spec_path = Path(bess_res["artifacts"]["bess_spec_file"])
            saved_bess_bytes = bess_spec_path.read_bytes()
            bess_spec_path.unlink()
            with self.assertRaises(FileNotFoundError):
                CatalogStore(cat_dir).sync_to_workspace(
                    ws_dir, component_ids=["BESS_SYNC"], include_bess_specs=True,
                )
            bess_spec_path.write_bytes(saved_bess_bytes)

            # Tampered native .BTR fails SHA-256 integrity check.
            btr_path = Path(bess_res["artifacts"]["native_file"])
            saved_btr_bytes = btr_path.read_bytes()
            btr_path.write_bytes(saved_btr_bytes + b"\r\n")
            with self.assertRaises(ValueError):
                CatalogStore(cat_dir).sync_to_workspace(
                    ws_dir, component_ids=["BESS_SYNC"], include_bess_specs=True,
                )
            btr_path.write_bytes(saved_btr_bytes)

            # Simulated failure on second file write rolls back .BTR cleanly (overwrite=False uses publish_new).
            import pvsyst_auto.catalog.store as cat_store_mod
            real_publish = cat_store_mod.publish_new
            calls = {"n": 0}

            def _fail_second_publish(path, data):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise OSError("Simulated disk full on sidecar write")
                return real_publish(path, data)

            with patch.object(cat_store_mod, "publish_new", side_effect=_fail_second_publish):
                with self.assertRaises(OSError):
                    CatalogStore(cat_dir).sync_to_workspace(
                        ws_dir, component_ids=["BESS_SYNC"], include_bess_specs=True,
                    )
            self.assertFalse((ws_dir / "ComposPV" / "Batteries" / "SyncBess.BTR").exists())

    def test_physics_units_numeric_edge_cases_and_high_pseuil_curve(self) -> None:
        # P1 #9: kVA rejected on pmax_ac_kw; vmax_ul_v assumption note is honest.
        ond_kva = _ond_request()
        ond_kva["units"] = {"pmax_ac_kw": "kVA"}
        res_kva = audit_datasheet(ond_kva)
        self.assertEqual(res_kva["status"], "blocked")
        self.assertTrue(
            any(e["code"] == "unsupported_unit" and "power factor" in e["message"].lower() for e in res_kva["errors"])
        )

        pan_no_ul = _pan_request()
        del pan_no_ul["fields"]["vmax_ul_v"]
        ul_gap = next(g for g in audit_datasheet(pan_no_ul)["confirmable_gaps"] if g["field"] == "vmax_ul_v")
        self.assertIn("placeholder", ul_gap["reference_note"].lower())

        # P1 #10: BESS strict reconciliation & supplemental validation.
        b_bad = _bess_request()
        b_bad["fields"].update({
            "capacity_ah": 275.0,             # 275*768/1000 = 211.2 kWh vs 215 kWh (1.77% > 1%)
            "usable_energy_kwh": 500.0,       # > rated_energy_kwh
            "pcs_efficiency_pct": 120.0,      # > 99.6%
            "aux_power_kw": -2.0,             # negative
            "max_discharge_current_a": 1.0,   # 0.768 kW << 100 kW
        })
        b_res = audit_datasheet(b_bad)
        self.assertEqual(b_res["status"], "blocked")
        b_codes = {e["code"] for e in b_res["errors"]}
        self.assertTrue({
            "energy_ah_mismatch", "usable_gt_rated", "implausible_pcs_efficiency",
            "negative_value", "current_too_low_for_power",
        }.issubset(b_codes))

        # P1 #11: OND impossible power ceiling, idc conflict, 0 inputs, Isc < Idc.
        o_bad = _ond_request()
        del o_bad["fields"]["idc_max_per_mppt_a"]
        o_bad["fields"].update({"idc_max_a": 95.0, "nb_inputs": 0, "isc_max_per_mppt_a": 5.0})
        o_res = audit_datasheet(o_bad)
        self.assertEqual(o_res["status"], "blocked")
        o_codes = {e["code"] for e in o_res["errors"]}
        self.assertTrue({"idc_too_low_for_pnom", "invalid_inputs", "isc_lt_idc"}.issubset(o_codes))

        o_conflict = _ond_request()
        o_conflict["fields"]["idc_max_a"] = 500.0  # conflicts with 9 * 30 = 270 A
        self.assertTrue(any(e["code"] == "idc_total_per_mppt_conflict" for e in audit_datasheet(o_conflict)["errors"]))

        # P1 #12: high PSeuil on 1 kW inverter produces feasible monotonic curve (no (201, 195) spike).
        ond_text, _ = synthesize_ond_from_datasheet(
            manufacturer="SmallInv", model="S1K", pnom_ac_kw=1.0, pmax_ac_kw=1.0,
            vmpp_min_v=100.0, vmpp_max_v=450.0, vabs_max_v=500.0,
            effic_max_pct=97.0, effic_euro_pct=96.0, vout_ac_v=230.0, phases=1,
            nb_mppt=1, nb_inputs=1, idc_max_a=10.0, p_seuil_w=200.0, night_loss_w=0.0,
        )
        pts = []
        for line in ond_text.splitlines():
            s = line.strip()
            if s.startswith("Point_") and "=" in s:
                xy = s.split("=", 1)[1].split(",")
                px, py = float(xy[0]), float(xy[1])
                if px > 0.0 or py > 0.0:
                    pts.append((px, py))
        self.assertGreaterEqual(len(pts), 6)
        self.assertAlmostEqual(pts[0][0], 200.0)
        self.assertAlmostEqual(pts[0][1], 0.0)
        for p_in, p_out in pts[1:]:
            self.assertLessEqual(p_out, (p_in - 200.0) * 0.97 + 0.5, f"Unrealistic point ({p_in}, {p_out})")
        self.assertIn("Night_Loss=0.00", ond_text)

        # P2 #1: PAN bifacial consistency, cell/diode bounds, and VALID_TECHNOLS parity.
        p_bi_conflict = _pan_request()
        p_bi_conflict["fields"]["is_bifacial"] = False
        self.assertTrue(any(e["code"] == "bifacial_conflict" for e in audit_datasheet(p_bi_conflict)["errors"]))
        p_bi_zero = _pan_request()
        p_bi_zero["fields"]["bifaciality_factor"] = 0.0
        self.assertTrue(any(e["code"] == "bifacial_conflict" for e in audit_datasheet(p_bi_zero)["errors"]))
        p_no_bi = _pan_request()
        del p_no_bi["fields"]["is_bifacial"]
        del p_no_bi["fields"]["bifaciality_factor"]
        del p_no_bi["units"]["bifaciality_factor"]
        self.assertEqual(audit_datasheet(p_no_bi)["status"], "needs_confirmation")
        self.assertIn("is_bifacial", audit_datasheet(p_no_bi)["confirmable_assumption_keys"])
        p_bad_tech = _pan_request()
        p_bad_tech["fields"].update({"technol": "mtSiHJT", "n_cells_p": 0, "n_diode": -1})
        t_codes = {e["code"] for e in audit_datasheet(p_bad_tech)["errors"]}
        self.assertTrue({"invalid_enum", "out_of_range"}.issubset(t_codes))

        # P2 #2: BESS per-cell resistance uses per-string I10 for parallel strings (280Ah, 2P, 2mOhm -> 28 mV < 40 mV).
        b_par = _bess_request()
        b_par["fields"].update({
            "rated_energy_kwh": 215.04,
            "capacity_ah": 280.0,
            "n_cells_p": 2,
            "internal_resistance_mohm": 2.0,
        })
        b_par_audit = audit_datasheet(b_par)
        self.assertEqual(b_par_audit["errors"], [])
        self.assertAlmostEqual(b_par_audit["derived_metrics"]["ir_drop_i10_mv"], 28.0)

        # P2 #3: Conflicting duplicate unit aliases, orphaned units, disallowed unit rejected.
        o_u = _ond_request()
        o_u["fields"]["PNomConv"] = o_u["fields"].pop("pnom_ac_kw")
        o_u["units"] = {"PNomConv": "W", "pnom_ac_kw": "MW", "phases": "cycles", "ghost_field": "kW"}
        u_codes = {e["code"] for e in audit_datasheet(o_u)["errors"]}
        self.assertTrue({"duplicate_unit_alias", "unsupported_unit", "unknown_unit_field"}.issubset(u_codes))
        o_orph = _ond_request()
        o_orph["units"] = {"p_seuil_w": "W"}  # known field not present in fields -> orphaned_unit
        self.assertTrue(any(e["code"] == "orphaned_unit" for e in audit_datasheet(o_orph)["errors"]))

        # P2 #4: Numeric edge cases (OverflowError, 1e308 MW, zero-area underflow, direct bool/NaN/Inf/str).
        edge_phys = validate_datasheet_physics("PAN", {"voc_v": True, "isc_a": float("nan"), "vmp_v": float("inf"), "imp_a": "bad"})
        self.assertFalse(edge_phys["valid"])
        self.assertGreaterEqual(len(edge_phys["errors"]), 4)
        huge_ond = _ond_request()
        huge_ond["fields"]["pnom_ac_kw"] = 10**400
        self.assertEqual(audit_datasheet(huge_ond)["status"], "blocked")
        inf_ond = _ond_request()
        inf_ond["fields"]["pnom_ac_kw"] = 1e308
        inf_ond["units"] = {"pnom_ac_kw": "MW"}
        self.assertEqual(audit_datasheet(inf_ond)["status"], "blocked")
        tiny_pan = _pan_request()
        tiny_pan["fields"]["width_m"] = 1e-200
        tiny_pan["fields"]["height_m"] = 1e-200
        tiny_pan["units"]["width_m"] = "m"
        tiny_pan["units"]["height_m"] = "m"
        self.assertEqual(audit_datasheet(tiny_pan)["status"], "blocked")

        # P2 #8: OND 99.7% passes, BESS <0.05C warns (doesn't error), zero coeff gives no -0.0 suggestion.
        o_997 = _ond_request()
        o_997["fields"]["effic_max_pct"] = 99.7
        self.assertEqual(audit_datasheet(o_997)["errors"], [])
        b_long = _bess_request()
        b_long["fields"]["rated_power_kw"] = 5.0  # 43h duration (< 0.05C)
        b_long_res = audit_datasheet(b_long)
        self.assertFalse(any(e["code"] == "implausible_c_rate" for e in b_long_res["errors"]))
        self.assertTrue(any(w["code"] == "long_duration_bess" for w in b_long_res["warnings"]))
        p_zero = _pan_request()
        p_zero["fields"]["mu_pmp_pct_per_c"] = 0.0
        p_zero_res = audit_datasheet(p_zero)
        self.assertFalse(any(s["field"] == "mu_pmp_pct_per_c" for s in p_zero_res["correction_suggestions"]))

    def test_provenance_sanitization_cli_errors_and_batch_preflight(self) -> None:
        # P2 #5: duplicate stripped source IDs, newline source IDs rejected; raw text never echoed.
        p_bad_src = _pan_request(sources={"DS1": {"title": "A"}, " DS1 ": {"title": "B"}, "BAD\nID": {"title": "C"}})
        s_codes = {e["code"] for e in audit_datasheet(p_bad_src)["errors"]}
        self.assertTrue({"duplicate_source_id", "invalid_source_id"}.issubset(s_codes))

        p_raw = _pan_request(sources={"DS1": {"title": "Sheet", "text": "SUPER_SECRET_RAW_BLOB_12345"}})
        raw_audit = audit_datasheet(p_raw)
        self.assertNotIn("SUPER_SECRET_RAW_BLOB_12345", json.dumps(raw_audit))
        self.assertIn("text_sha256", raw_audit["sources"]["DS1"])

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cat_dir = root / "cat"

            # P2 #6: batch preflight prevents committing item 0 when item 1 is invalid or duplicates item 0.
            p1 = _pan_request(component_id="PAN_OK1", native_filename="Ok1.PAN")
            bad_batch = build_catalog_batch([p1, "not-an-object"], catalog_dir=cat_dir, dry_run=False)
            self.assertEqual(bad_batch["committed_count"], 0)
            self.assertFalse((cat_dir / "PVmodules" / "Ok1.PAN").exists())

            dup_batch = build_catalog_batch([p1, p1], catalog_dir=cat_dir, dry_run=False)
            self.assertEqual(dup_batch["committed_count"], 0)
            self.assertFalse((cat_dir / "PVmodules" / "Ok1.PAN").exists())

            # P2 #6: CLI malformed JSON & collision return clean JSON error + exit code 1 (no traceback).
            bad_json = root / "bad.json"
            bad_json.write_text("{broken json", encoding="utf-8")
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = catalog_cli.main(["audit", str(bad_json)])
            self.assertEqual(rc, 1)
            self.assertEqual(json.loads(buf.getvalue())["status"], "error")

    def test_standalone_cli_and_mcp_strict_audit_bounds_and_filter_parity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws_dir = init_workspace(root / "PVsyst8.1_Data")
            approved_cat = ws_dir / "UserData" / "ComponentCatalog"
            outside_cat = root / "outside_catalog"
            spec_file = root / "ond.json"
            ond = _ond_request()
            spec_file.write_text(json.dumps(ond), encoding="utf-8")

            # CLI audit returns exit code 2 (needs_confirmation) before Tier-3 acceptance.
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_audit = catalog_cli.main(["audit", str(spec_file)])
            self.assertEqual(rc_audit, 2)
            audit_out = json.loads(buf.getvalue())
            self.assertEqual(audit_out["status"], "needs_confirmation")

            # CLI keeps explicit --catalog-dir freedom.
            ond["accepted_assumptions"] = audit_out["confirmable_assumption_keys"]
            spec_file.write_text(json.dumps(ond), encoding="utf-8")
            for argv, expected_rc in (
                (["build", str(spec_file), "--catalog-dir", str(approved_cat)], 0),
                (["build", str(spec_file), "--catalog-dir", str(approved_cat), "--apply"], 0),
                (["list", "--catalog-dir", str(approved_cat), "--type", "OND"], 0),
                (["sync", "--catalog-dir", str(approved_cat), "--workspace", str(ws_dir)], 0),
            ):
                out_buf = io.StringIO()
                with redirect_stdout(out_buf):
                    rc = catalog_cli.main(argv)
                self.assertEqual(rc, expected_rc, out_buf.getvalue())

            import pvsyst_auto.api.projects as api_projects
            from pvsyst_auto.api.schemas import SourceDeclarationRequest, SourceTextRequest

            fake_cli = root / "PVsystCLI.exe"
            fake_cli.write_bytes(b"stub")
            with patch.dict(os.environ, {"PVSYST_WORKSPACE": str(ws_dir), "PVSYST_CLI": str(fake_cli)}, clear=False):
                os.environ.pop("PVSYST_CATALOG_DIR", None)

                # P1 #1: MCP rejects catalog_dir outside approved workspace root.
                with self.assertRaises(ValueError):
                    api_projects.pvsyst_list_components(
                        component_type="OND", library="catalog", catalog_dir=str(outside_cat),
                    )
                with self.assertRaises(ValueError):
                    api_projects.pvsyst_list_components(
                        component_type="OND", library="catalog", catalog_dir="../../escape",
                    )

                # P2 #7: MCP catalog listing enforces validation, pagination offset, and electrical filters.
                with self.assertRaises(ValueError):
                    api_projects.pvsyst_list_components(component_type="OND", library="catalog", offset=-1)
                with self.assertRaises(ValueError):
                    api_projects.pvsyst_list_components(
                        component_type="OND", library="catalog", min_power_w=200000, max_power_w=100000,
                    )
                listed_hit = api_projects.pvsyst_list_components(
                    component_type="OND", library="catalog", min_system_voltage_v=1000, min_mppt=8, offset=0, limit=10,
                )
                self.assertEqual(listed_hit["library"], "catalog")
                self.assertEqual(listed_hit["offset"], 0)
                self.assertEqual(listed_hit["total"], 1)
                listed_miss = api_projects.pvsyst_list_components(
                    component_type="OND", library="catalog", min_mppt=12,
                )
                self.assertEqual(listed_miss["total"], 0)

                # P1 #7: template_name + strict_audit explicitly blocks instead of silently bypassing.
                tpl_blocked = api_projects.pvsyst_build_sourced_component(
                    component_type="PAN", new_name="TplStrict.PAN", manufacturer="TestMfr", model="T585",
                    template_name="SomeTemplate.PAN",
                    sources={"S1": SourceTextRequest(kind="manufacturer", title="DS", locator="p1", text="PNom 585 W")},
                    declarations=[SourceDeclarationRequest(
                        field="PNom", value=585.0, unit="W", source_id="S1",
                        excerpt="PNom 585 W", source_value_text="585", source_unit_text="W",
                    )],
                    dry_run=True, strict_audit=True,
                )
                self.assertEqual(tpl_blocked["status"], "blocked")

                # P1 #7 & #8: strict_audit + catalog_dir builds IDENTICAL bytes/name using audited values (Depth 30mm!)
                # and does NOT leave workspace files when catalog preflight fails.
                pan_text = (
                    "PNom 585 W Voc 51.6 V ISC 14.32 A Vmp 43.3 V Imp 13.51 A "
                    "Width 1134 mm Height 2278 mm Depth 30 mm Weight 32 kg "
                    "NCelS 72 cells NCelP 2 strings NDiode 3 count VMaxIEC 1500 V VMaxUL 1500 V "
                    "BifacialityFactor 80 % MuISC 0.045 pct_per_degC muVocSpec -0.25 pct_per_degC muPmpReq -0.30 pct_per_degC"
                )
                src = {"S1": SourceTextRequest(kind="manufacturer", title="LongiDemo DS", locator="p1", text=pan_text)}
                decls = [
                    SourceDeclarationRequest(field=f, value=v, unit=u, source_id="S1", excerpt=ex, source_value_text=vt, source_unit_text=ut)
                    for f, v, u, ex, vt, ut in (
                        ("PNom", 585.0, "W", "PNom 585 W", "585", "W"),
                        ("Voc", 51.6, "V", "Voc 51.6 V", "51.6", "V"),
                        ("ISC", 14.32, "A", "ISC 14.32 A", "14.32", "A"),
                        ("Vmp", 43.3, "V", "Vmp 43.3 V", "43.3", "V"),
                        ("Imp", 13.51, "A", "Imp 13.51 A", "13.51", "A"),
                        ("Width", 1134.0, "mm", "Width 1134 mm", "1134", "mm"),
                        ("Height", 2278.0, "mm", "Height 2278 mm", "2278", "mm"),
                        ("Depth", 30.0, "mm", "Depth 30 mm", "30", "mm"),
                        ("Weight", 32.0, "kg", "Weight 32 kg", "32", "kg"),
                        ("NCelS", 72, "cells", "NCelS 72 cells", "72", "cells"),
                        ("NCelP", 2, "strings", "NCelP 2 strings", "2", "strings"),
                        ("NDiode", 3, "count", "NDiode 3 count", "3", "count"),
                        ("VMaxIEC", 1500.0, "V", "VMaxIEC 1500 V", "1500", "V"),
                        ("VMaxUL", 1500.0, "V", "VMaxUL 1500 V", "1500", "V"),
                        ("BifacialityFactor", 80.0, "%", "BifacialityFactor 80 %", "80", "%"),
                        ("MuISC", 0.045, "pct_per_degC", "MuISC 0.045 pct_per_degC", "0.045", "pct_per_degC"),
                        ("muVocSpec", -0.25, "pct_per_degC", "muVocSpec -0.25 pct_per_degC", "-0.25", "pct_per_degC"),
                        ("muPmpReq", -0.30, "pct_per_degC", "muPmpReq -0.30 pct_per_degC", "-0.30", "pct_per_degC"),
                    )
                ]
                # Combined apply with missing Tier-3 (technol not confirmed) leaves zero workspace artifacts.
                unconfirmed = api_projects.pvsyst_build_sourced_component(
                    component_type="PAN", new_name="Unified Mod 585.PAN", manufacturer="LongiDemo", model="Uni585",
                    sources=src, declarations=decls, dry_run=False, acknowledge_inherited_model=True,
                    strict_audit=True, catalog_dir="subcat",
                )
                self.assertEqual(unconfirmed["status"], "needs_confirmation")
                self.assertFalse(unconfirmed["component_created"])
                self.assertFalse((ws_dir / "ComposPV" / "PVmodules" / "Unified Mod 585.PAN").exists())

                # Confirmed combined apply writes identical bytes & filename to workspace and catalog.
                created = api_projects.pvsyst_build_sourced_component(
                    component_type="PAN", new_name="Unified Mod 585.PAN", manufacturer="LongiDemo", model="Uni585",
                    sources=src, declarations=decls, dry_run=False, acknowledge_inherited_model=True,
                    strict_audit=True, accepted_assumptions=["technol"], catalog_dir="subcat",
                )
                self.assertTrue(created["component_created"])
                self.assertTrue(created["catalog_result"]["created"])
                ws_pan = Path(created["artifacts"]["component"])
                cat_pan = Path(created["catalog_result"]["artifacts"]["native_file"])
                self.assertEqual(ws_pan.name, "Unified Mod 585.PAN")
                self.assertEqual(cat_pan.name, "Unified Mod 585.PAN")
                self.assertEqual(ws_pan.read_bytes(), cat_pan.read_bytes())
                self.assertIn("Depth=0.030", ws_pan.read_text(encoding="utf-8-sig"))
                # Provenance keeps field citations and never leaks raw source text.
                prov = json.loads(Path(created["catalog_result"]["artifacts"]["provenance_file"]).read_text(encoding="utf-8"))
                self.assertEqual(prov["citation_coverage"], "complete")
                self.assertIn("pnom_w", prov["field_sources"])
                self.assertNotIn(pan_text, json.dumps(prov))

                # Second combined apply with a new workspace name but colliding catalog ID preflights catalog
                # BEFORE committing workspace, leaving zero orphaned workspace files.
                with self.assertRaises(FileExistsError):
                    api_projects.pvsyst_build_sourced_component(
                        component_type="PAN", new_name="Unified Mod 585 Copy.PAN", manufacturer="LongiDemo", model="Uni585",
                        sources=src, declarations=decls, dry_run=False, acknowledge_inherited_model=True,
                        strict_audit=True, accepted_assumptions=["technol"], catalog_dir="subcat",
                    )
                self.assertFalse((ws_dir / "ComposPV" / "PVmodules" / "Unified Mod 585 Copy.PAN").exists())
                self.assertFalse((ws_dir / "Results" / "Unified Mod 585 Copy.PAN.sources.json").exists())

                # P1 #7: OND strict audit with phases + legacy 3-voltage keys and BTR strict audit with coupling_type.
                ond_txt = (
                    "PNomConv 100 kW PMaxOUT 110 kW VOutConv 400 V phases 3 count "
                    "VMppMin 200 V VMPPMax 1000 V VAbsMax 1100 V NbMPPT 9 count NbInputs 18 count "
                    "IDCMax 270 A EfficMax 98.7 % EfficEuro 98.3 % "
                    "VNomEff1 400 V VNomEff2 600 V VNomEff3 800 V "
                    "EfficMaxV1 98.2 % EfficMaxV2 98.7 % EfficMaxV3 98.4 % "
                    "EfficEuroV1 97.8 % EfficEuroV2 98.3 % EfficEuroV3 98.0 %"
                )
                ond_src = {"O1": SourceTextRequest(kind="manufacturer", title="SG110 DS", locator="p2", text=ond_txt)}
                ond_decls = [
                    SourceDeclarationRequest(field=f, value=v, unit=u, source_id="O1", excerpt=ex, source_value_text=vt, source_unit_text=ut)
                    for f, v, u, ex, vt, ut in (
                        ("PNomConv", 100.0, "kW", "PNomConv 100 kW", "100", "kW"),
                        ("PMaxOUT", 110.0, "kW", "PMaxOUT 110 kW", "110", "kW"),
                        ("VOutConv", 400.0, "V", "VOutConv 400 V", "400", "V"),
                        ("phases", 3, "count", "phases 3 count", "3", "count"),
                        ("VMppMin", 200.0, "V", "VMppMin 200 V", "200", "V"),
                        ("VMPPMax", 1000.0, "V", "VMPPMax 1000 V", "1000", "V"),
                        ("VAbsMax", 1100.0, "V", "VAbsMax 1100 V", "1100", "V"),
                        ("NbMPPT", 9, "count", "NbMPPT 9 count", "9", "count"),
                        ("NbInputs", 18, "count", "NbInputs 18 count", "18", "count"),
                        ("IDCMax", 270.0, "A", "IDCMax 270 A", "270", "A"),
                        ("EfficMax", 98.7, "%", "EfficMax 98.7 %", "98.7", "%"),
                        ("EfficEuro", 98.3, "%", "EfficEuro 98.3 %", "98.3", "%"),
                        ("VNomEff1", 400.0, "V", "VNomEff1 400 V", "400", "V"),
                        ("VNomEff2", 600.0, "V", "VNomEff2 600 V", "600", "V"),
                        ("VNomEff3", 800.0, "V", "VNomEff3 800 V", "800", "V"),
                        ("EfficMaxV1", 98.2, "%", "EfficMaxV1 98.2 %", "98.2", "%"),
                        ("EfficMaxV2", 98.7, "%", "EfficMaxV2 98.7 %", "98.7", "%"),
                        ("EfficMaxV3", 98.4, "%", "EfficMaxV3 98.4 %", "98.4", "%"),
                        ("EfficEuroV1", 97.8, "%", "EfficEuroV1 97.8 %", "97.8", "%"),
                        ("EfficEuroV2", 98.3, "%", "EfficEuroV2 98.3 %", "98.3", "%"),
                        ("EfficEuroV3", 98.0, "%", "EfficEuroV3 98.0 %", "98.0", "%"),
                    )
                ]
                ond_gap = api_projects.pvsyst_build_sourced_component(
                    component_type="OND", new_name="StrictOnd3V.OND", manufacturer="SungrowDemo", model="SG110-3V",
                    sources=ond_src, declarations=ond_decls, dry_run=True, strict_audit=True,
                )
                self.assertEqual(ond_gap["status"], "needs_confirmation")
                ond_prev = api_projects.pvsyst_build_sourced_component(
                    component_type="OND", new_name="StrictOnd3V.OND", manufacturer="SungrowDemo", model="SG110-3V",
                    sources=ond_src, declarations=ond_decls, dry_run=True, strict_audit=True,
                    accepted_assumptions=ond_gap["confirmable_assumption_keys"],
                )
                self.assertEqual(ond_prev["status"], "needs_review")
                self.assertTrue(ond_prev["synthesized_metadata"]["three_voltage"])

                btr_txt = (
                    "EnergyKWh 215 kWh rated_power_kw 100 kW VNom 768 V ac_voltage_v 400 V "
                    "round_trip_efficiency_pct 88 % dod_max_pct 90 % CycleLife80DOD 6000 cycles"
                )
                btr_src = {"B1": SourceTextRequest(kind="manufacturer", title="BESS DS", locator="p1", text=btr_txt)}
                btr_decls = [
                    SourceDeclarationRequest(field=f, value=v, unit=u, source_id="B1", excerpt=ex, source_value_text=vt, source_unit_text=ut)
                    for f, v, u, ex, vt, ut in (
                        ("EnergyKWh", 215.0, "kWh", "EnergyKWh 215 kWh", "215", "kWh"),
                        ("rated_power_kw", 100.0, "kW", "rated_power_kw 100 kW", "100", "kW"),
                        ("VNom", 768.0, "V", "VNom 768 V", "768", "V"),
                        ("ac_voltage_v", 400.0, "V", "ac_voltage_v 400 V", "400", "V"),
                        ("round_trip_efficiency_pct", 88.0, "%", "round_trip_efficiency_pct 88 %", "88", "%"),
                        ("dod_max_pct", 90.0, "%", "dod_max_pct 90 %", "90", "%"),
                        ("CycleLife80DOD", 6000, "cycles", "CycleLife80DOD 6000 cycles", "6000", "cycles"),
                    )
                ]
                btr_gap = api_projects.pvsyst_build_sourced_component(
                    component_type="BTR", new_name="StrictBess.BTR", manufacturer="CatlDemo", model="Strict215",
                    sources=btr_src, declarations=btr_decls, chemistry="LFP", dry_run=True, strict_audit=True,
                    catalog_attributes={"coupling_type": "ac_cabinet"},
                )
                self.assertEqual(btr_gap["status"], "needs_confirmation")
                btr_prev = api_projects.pvsyst_build_sourced_component(
                    component_type="BTR", new_name="StrictBess.BTR", manufacturer="CatlDemo", model="Strict215",
                    sources=btr_src, declarations=btr_decls, chemistry="LFP", dry_run=True, strict_audit=True,
                    accepted_assumptions=btr_gap["confirmable_assumption_keys"],
                    catalog_attributes={"coupling_type": "ac_cabinet"},
                )
                self.assertEqual(btr_prev["status"], "needs_review")
                self.assertEqual(btr_prev["physics_audit"]["effective_values"]["coupling_type"], "ac_cabinet")

    def test_r2_hardening_regressions(self) -> None:
        # R2 P1 #8: BESS discharge current must sustain rated AC output after PCS eff + aux; exact current parity.
        b_insuff = _bess_request()
        b_insuff["fields"].update({
            "pcs_efficiency_pct": 90.0,
            "aux_power_kw": 2.0,
            "max_discharge_current_a": 112.1234,
            "max_charge_current_a": 135.0,
        })
        b_insuff["accepted_assumptions"] = audit_datasheet(b_insuff)["confirmable_assumption_keys"]
        b_insuff_res = audit_datasheet(b_insuff)
        self.assertEqual(b_insuff_res["status"], "blocked")
        self.assertTrue(any(e["code"] == "current_too_low_for_power" for e in b_insuff_res["errors"]))

        b_exact = _bess_request()
        b_exact["fields"].update({
            "pcs_efficiency_pct": 95.0,
            "aux_power_kw": 1.0,
            "max_discharge_current_a": 150.1234,
            "max_charge_current_a": 140.5678,
        })
        b_exact["accepted_assumptions"] = audit_datasheet(b_exact)["confirmable_assumption_keys"]
        b_exact_prev = build_catalog_component(b_exact, dry_run=True)
        self.assertEqual(b_exact_prev["status"], "preview")
        self.assertIn("IMaxDischarge=150.1234", b_exact_prev["diff"])
        self.assertEqual(b_exact_prev["bess_spec"]["max_discharge_current_a"], 150.1234)
        self.assertEqual(b_exact_prev["index_entry"]["specs"]["max_discharge_current_a"], 150.1234)

        # R2 P1 #9: OND DC ceiling checks pmax_ac_kw and tighter per-MPPT sum.
        o_pmax = _ond_request()
        o_pmax["fields"].update({"pnom_ac_kw": 100.0, "pmax_ac_kw": 120.0, "nb_mppt": 9, "idc_max_per_mppt_a": 12.0})
        self.assertTrue(any(e["code"] == "idc_too_low_for_pmax" for e in audit_datasheet(o_pmax)["errors"]))

        o_tight = _ond_request()
        o_tight["fields"].update({
            "pnom_ac_kw": 100.0, "pmax_ac_kw": 100.0, "nb_mppt": 10,
            "idc_max_per_mppt_a": 10.0, "idc_max_a": 104.0,  # within 5%, but per-MPPT sum = 100 A -> 98.7 kW < 100 kW
        })
        self.assertTrue(any(e["code"] == "idc_too_low_for_pnom" for e in audit_datasheet(o_tight)["errors"]))

        # R2 P1 #10: high-PSeuil 100 kW inverter still reaches full nominal 100 kW at top of curve.
        ond_hi_text, _ = synthesize_ond_from_datasheet(
            manufacturer="HiSeuil", model="S100K", pnom_ac_kw=100.0, pmax_ac_kw=100.0,
            vmpp_min_v=200.0, vmpp_max_v=1000.0, vabs_max_v=1100.0,
            effic_max_pct=98.7, effic_euro_pct=98.3, vout_ac_v=400.0, phases=3,
            nb_mppt=9, nb_inputs=18, idc_max_a=270.0, p_seuil_w=24000.0, night_loss_w=10.0,
        )
        hi_pts = []
        for line in ond_hi_text.splitlines():
            s = line.strip()
            if s.startswith("Point_") and "=" in s:
                px, py = (float(x) for x in s.split("=", 1)[1].split(","))
                if px > 0 or py > 0:
                    hi_pts.append((px, py))
        self.assertGreaterEqual(hi_pts[-1][1], 99990.0)

        # R2 P1 #11: supplied 3V OND profile rejects positive output below PSeuil on non-first point.
        with self.assertRaises(ValueError):
            synthesize_ond_from_datasheet(
                manufacturer="Bad3V", model="S100K", pnom_ac_kw=100.0, pmax_ac_kw=100.0,
                vmpp_min_v=200.0, vmpp_max_v=1000.0, vabs_max_v=1100.0,
                effic_max_pct=98.7, effic_euro_pct=98.3, vout_ac_v=400.0, phases=3,
                nb_mppt=9, nb_inputs=18, idc_max_a=270.0, p_seuil_w=500.0, night_loss_w=10.0,
                three_voltage_voltages=(400.0, 600.0, 800.0),
                three_voltage_curves={"ProfilPIOV2": [[100.0, 0.0], [200.0, 100.0], [600.0, 300.0], [120000.0, 100000.0]]},
            )

        # R2 P2 #3, #4, #5, #7, #8: malformed 3V, overflow JSON safety, citation accuracy, suggestion bounds, empty IDs.
        o_bad3v = _ond_request()
        o_bad3v["fields"]["three_voltage_voltages"] = 7
        self.assertEqual(audit_datasheet(o_bad3v)["status"], "blocked")

        ov = validate_datasheet_physics("BESS", {"rated_energy_kwh": 1e308, "nominal_voltage_v": 1.0})
        self.assertFalse(ov["valid"])
        json.dumps(ov, allow_nan=False)

        o_exp_idc = _ond_request()
        o_exp_idc["fields"]["idc_max_a"] = 270.0
        o_exp_idc["field_sources"] = {"idc_max_per_mppt_a": "DS2", "nb_mppt": "DS2"}
        exp_audit = audit_datasheet(o_exp_idc)
        self.assertIn("idc_max_a", exp_audit["uncited_fields"])

        o_100 = _ond_request()
        o_100["fields"]["effic_max_pct"] = 1.0
        self.assertFalse(any(s["field"] == "effic_max_pct" for s in audit_datasheet(o_100)["correction_suggestions"]))
        b_2kv = _bess_request()
        b_2kv["fields"].update({"nominal_voltage_v": 2000.0, "n_cells_s": 100})
        self.assertFalse(any(s["field"] == "n_cells_s" for s in audit_datasheet(b_2kv)["correction_suggestions"]))
        p_m009 = _pan_request()
        p_m009["fields"]["mu_pmp_pct_per_c"] = -0.009
        self.assertFalse(any(s["field"] == "mu_pmp_pct_per_c" for s in audit_datasheet(p_m009)["correction_suggestions"]))

        self.assertEqual(audit_datasheet(_pan_request(component_id=""))["status"], "blocked")
        self.assertEqual(audit_datasheet(_pan_request(native_filename=""))["status"], "blocked")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cat_dir = root / "cat"
            ws_dir = init_workspace(root / "PVsyst8.1_Data")

            # R2 P2 #1: read/preview on existing empty directory does NOT create .catalog.lock.
            ro_dir = root / "ro_cat"
            ro_dir.mkdir()
            self.assertEqual(CatalogStore(ro_dir).load_index()["components"], {})
            self.assertFalse((ro_dir / ".catalog.lock").exists())

            # R2 P1 #6: non-directory Inverters file blocks batch at preflight -> 0 commits (PAN not committed).
            bad_cat = root / "bad_cat"
            bad_cat.mkdir()
            (bad_cat / "Inverters").write_text("not-a-dir", encoding="utf-8")
            ond_ok = _ond_request()
            ond_ok["accepted_assumptions"] = audit_datasheet(ond_ok)["confirmable_assumption_keys"]
            bad_batch = build_catalog_batch([_pan_request(), ond_ok], catalog_dir=bad_cat, dry_run=False)
            self.assertEqual(bad_batch["committed_count"], 0)
            self.assertFalse((bad_cat / "PVmodules").exists())

            # R2 P1 #2: journal recovery restores pre-transaction native bytes after simulated interrupted write.
            p_orig = _pan_request(component_id="PAN_JRN", native_filename="Jrn.PAN")
            res_j = build_catalog_component(p_orig, catalog_dir=cat_dir, dry_run=False)
            native_p = Path(res_j["artifacts"]["native_file"])
            orig_bytes = native_p.read_bytes()
            txn_dir = cat_dir / ".catalog_txn"
            txn_dir.mkdir(exist_ok=True)
            (txn_dir / "bak_0.bin").write_bytes(orig_bytes)
            native_p.write_bytes(b"CORRUPTED_PARTIAL_WRITE")
            (cat_dir / ".catalog.journal.json").write_text(
                json.dumps({"schema_version": 1, "phase": "writing", "backups": {"PVmodules/Jrn.PAN": ".catalog_txn/bak_0.bin"}, "superseded": []}),
                encoding="utf-8",
            )
            CatalogStore(cat_dir).load_index()
            self.assertEqual(native_p.read_bytes(), orig_bytes)
            self.assertFalse((cat_dir / ".catalog.journal.json").exists())

            # R2 P1 #3: rename of A does NOT unlink Shared.PAN if legacy entry B still references it.
            idx_p = cat_dir / "catalog_index.json"
            idx_data = json.loads(idx_p.read_text(encoding="utf-8"))
            legacy_b = dict(idx_data["components"]["PAN_JRN"])
            legacy_b["provenance_relpath"] = "Provenance/PAN_LEGACY_B.provenance.json"
            idx_data["components"]["PAN_LEGACY_B"] = legacy_b
            idx_p.write_text(json.dumps(idx_data), encoding="utf-8")
            p_ren = _pan_request(component_id="PAN_JRN", native_filename="Jrn_Renamed.PAN")
            build_catalog_component(p_ren, catalog_dir=cat_dir, dry_run=False, overwrite=True)
            self.assertTrue(native_p.is_file(), "Shared native file still referenced by PAN_LEGACY_B must not be deleted")

            # R2 P1 #5: BESS sync rejects mismatched sidecar (both sha256 and pairing).
            b_sync = _bess_request(component_id="BESS_PAIR", native_filename="Pair.BTR")
            b_sync["accepted_assumptions"] = audit_datasheet(b_sync)["confirmable_assumption_keys"]
            b_res = build_catalog_component(b_sync, catalog_dir=cat_dir, dry_run=False)
            sidecar_p = Path(b_res["artifacts"]["bess_spec_file"])
            orig_side = sidecar_p.read_text(encoding="utf-8")
            bad_side = json.loads(orig_side)
            bad_side["btr_file_name"] = "Other.BTR"
            sidecar_p.write_text(json.dumps(bad_side), encoding="utf-8")
            with self.assertRaises(ValueError):
                CatalogStore(cat_dir).sync_to_workspace(ws_dir, component_ids=["BESS_PAIR"], include_bess_specs=True)
            # Even without stored bess_spec_sha256, pairing check still blocks mismatched sidecar.
            idx_d2 = json.loads(idx_p.read_text(encoding="utf-8"))
            idx_d2["components"]["BESS_PAIR"].pop("bess_spec_sha256", None)
            idx_p.write_text(json.dumps(idx_d2), encoding="utf-8")
            with self.assertRaises(ValueError):
                CatalogStore(cat_dir).sync_to_workspace(ws_dir, component_ids=["BESS_PAIR"], include_bess_specs=True)
            sidecar_p.write_text(orig_side, encoding="utf-8")

            # R2 P1 #7: legacy native_verified=True row (without native_cli_loaded=True) does NOT match verified_only.
            idx_d3 = json.loads(idx_p.read_text(encoding="utf-8"))
            idx_d3["components"]["PAN_JRN"]["native_verified"] = True
            idx_d3["components"]["PAN_JRN"].pop("native_cli_loaded", None)
            idx_p.write_text(json.dumps(idx_d3), encoding="utf-8")
            self.assertEqual(CatalogStore(cat_dir).search(verified_only=True), [])

            # R2 P2 #6: PAN min_system_voltage_v uses max(VMaxIEC, VMaxUL).
            p_ul = _pan_request(component_id="PAN_UL1500", model="UL1500", native_filename="UL1500.PAN")
            p_ul["fields"]["vmax_iec_v"] = 1000.0
            p_ul["fields"]["vmax_ul_v"] = 1500.0
            build_catalog_component(p_ul, catalog_dir=cat_dir, dry_run=False)
            self.assertIn("PAN_UL1500", [r["component_id"] for r in CatalogStore(cat_dir).search(component_type="PAN", min_system_voltage_v=1500.0)])

            # R2 P2 #2 & #4: MCP strict OND accepts MW + lowercase kw/percent; huge min_power_w raises ValueError.
            import pvsyst_auto.api.projects as api_projects
            from pvsyst_auto.api.schemas import SourceDeclarationRequest, SourceTextRequest
            fake_cli = root / "PVsystCLI.exe"
            fake_cli.write_bytes(b"stub")
            with patch.dict(os.environ, {"PVSYST_WORKSPACE": str(ws_dir), "PVSYST_CLI": str(fake_cli)}, clear=False):
                os.environ.pop("PVSYST_CATALOG_DIR", None)
                with self.assertRaises(ValueError):
                    api_projects.pvsyst_list_components(component_type="OND", library="catalog", min_power_w=10**310)
                mw_txt = (
                    "PNomConv 0.1 MW PMaxOUT 110 kw VOutConv 400 V phases 3 count "
                    "VMppMin 200 V VMPPMax 1000 V VAbsMax 1100 V NbMPPT 9 count NbInputs 18 count "
                    "IDCMax 270 A EfficMax 98.7 percent EfficEuro 98.3 %"
                )
                mw_src = {"M1": SourceTextRequest(kind="manufacturer", title="MW DS", locator="p1", text=mw_txt)}
                mw_decls = [
                    SourceDeclarationRequest(field=f, value=v, unit=u, source_id="M1", excerpt=ex, source_value_text=vt, source_unit_text=ut)
                    for f, v, u, ex, vt, ut in (
                        ("PNomConv", 0.1, "MW", "PNomConv 0.1 MW", "0.1", "MW"),
                        ("PMaxOUT", 110.0, "kw", "PMaxOUT 110 kw", "110", "kw"),
                        ("VOutConv", 400.0, "V", "VOutConv 400 V", "400", "V"),
                        ("phases", 3, "count", "phases 3 count", "3", "count"),
                        ("VMppMin", 200.0, "V", "VMppMin 200 V", "200", "V"),
                        ("VMPPMax", 1000.0, "V", "VMPPMax 1000 V", "1000", "V"),
                        ("VAbsMax", 1100.0, "V", "VAbsMax 1100 V", "1100", "V"),
                        ("NbMPPT", 9, "count", "NbMPPT 9 count", "9", "count"),
                        ("NbInputs", 18, "count", "NbInputs 18 count", "18", "count"),
                        ("IDCMax", 270.0, "A", "IDCMax 270 A", "270", "A"),
                        ("EfficMax", 98.7, "percent", "EfficMax 98.7 percent", "98.7", "percent"),
                        ("EfficEuro", 98.3, "%", "EfficEuro 98.3 %", "98.3", "%"),
                    )
                ]
                mw_gap = api_projects.pvsyst_build_sourced_component(
                    component_type="OND", new_name="StrictMW.OND", manufacturer="SungrowDemo", model="SG100MW",
                    sources=mw_src, declarations=mw_decls, dry_run=True, strict_audit=True,
                )
                self.assertEqual(mw_gap["status"], "needs_confirmation")
                self.assertEqual(mw_gap["normalized_values"]["pnom_ac_kw"], 100.0)

    def test_r3_hardening_regressions(self) -> None:
        # R3 P1 #9: high-PSeuil 100 kW OND with IDCMax=102 A cannot reach 100 kW within DC limit.
        o_hi = _ond_request()
        del o_hi["fields"]["idc_max_per_mppt_a"]
        o_hi["fields"].update({"pnom_ac_kw": 100.0, "pmax_ac_kw": 100.0, "idc_max_a": 102.0, "p_seuil_w": 24000.0})
        self.assertEqual(audit_datasheet(o_hi)["status"], "blocked")
        with self.assertRaises(ValueError):
            synthesize_ond_from_datasheet(
                manufacturer="HiBad", model="S100", pnom_ac_kw=100.0, pmax_ac_kw=100.0,
                vmpp_min_v=200.0, vmpp_max_v=1000.0, vabs_max_v=1100.0,
                effic_max_pct=98.7, effic_euro_pct=98.3, vout_ac_v=400.0, phases=3,
                nb_mppt=9, nb_inputs=18, idc_max_a=102.0, p_seuil_w=24000.0, night_loss_w=10.0,
            )

        # R3 P1 #10: all-zero supplied 3V OND profile rejected.
        with self.assertRaises(ValueError):
            synthesize_ond_from_datasheet(
                manufacturer="Zero3V", model="Z100", pnom_ac_kw=100.0, pmax_ac_kw=100.0,
                vmpp_min_v=200.0, vmpp_max_v=1000.0, vabs_max_v=1100.0,
                effic_max_pct=98.7, effic_euro_pct=98.3, vout_ac_v=400.0, phases=3,
                nb_mppt=9, nb_inputs=18, idc_max_a=270.0, p_seuil_w=500.0, night_loss_w=10.0,
                three_voltage_voltages=(400.0, 600.0, 800.0),
                three_voltage_curves={"ProfilPIOV2": [[500.0, 0.0], [15000.0, 0.0], [70000.0, 0.0], [120000.0, 0.0]]},
            )

        # R3 P2 #3: 1e308 inputs in Tier-3 estimation never crash or emit NaN/Inf JSON.
        b_huge = _bess_request()
        b_huge["fields"]["rated_power_kw"] = 1e308
        json.dumps(audit_datasheet(b_huge), allow_nan=False)
        o_huge = _ond_request()
        o_huge["fields"]["pnom_ac_kw"] = 1e308
        json.dumps(audit_datasheet(o_huge), allow_nan=False)

        # R3 P2 #4: CEC-to-Euro conversion preserves field citation.
        o_cec = _ond_request()
        del o_cec["fields"]["effic_euro_pct"]
        o_cec["fields"]["effic_cec_pct"] = 98.1
        o_cec["field_sources"] = {"effic_cec_pct": "DS2"}
        cec_audit = audit_datasheet(o_cec)
        self.assertIn("effic_euro_pct", cec_audit["cited_fields"])

        # R3 P2 #6: PAN pnom_w suggestion suppressed when Vmp*Imp < 10 W.
        p_tiny_vi = _pan_request()
        p_tiny_vi["fields"]["imp_a"] = 0.1
        self.assertFalse(any(s["field"] == "pnom_w" for s in audit_datasheet(p_tiny_vi)["correction_suggestions"]))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cat_dir = root / "cat"
            ws_dir = init_workspace(root / "PVsyst8.1_Data")

            # R3 P1 #4: untrusted journal targeting non-artifact file (.catalog.lock / unrelated) is rejected.
            cat_dir.mkdir()
            sentinel = cat_dir / "unrelated.txt"
            sentinel.write_text("keep", encoding="utf-8")
            (cat_dir / ".catalog.journal.json").write_text(
                json.dumps({"schema_version": 1, "phase": "writing", "backups": {"unrelated.txt": None}, "superseded": []}),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                CatalogStore(cat_dir).load_index()
            self.assertTrue(sentinel.is_file())
            (cat_dir / ".catalog.journal.json").unlink()

            # R3 P1 #6: hashless legacy BESS sidecar altered from 100 kW to 999 kW is blocked by sync.
            b_leg = _bess_request(component_id="BESS_LEG", native_filename="Leg.BTR")
            b_leg["accepted_assumptions"] = audit_datasheet(b_leg)["confirmable_assumption_keys"]
            b_res = build_catalog_component(b_leg, catalog_dir=cat_dir, dry_run=False)
            idx_p = cat_dir / "catalog_index.json"
            idx_d = json.loads(idx_p.read_text(encoding="utf-8"))
            idx_d["components"]["BESS_LEG"].pop("bess_spec_sha256", None)
            idx_p.write_text(json.dumps(idx_d), encoding="utf-8")
            side_p = Path(b_res["artifacts"]["bess_spec_file"])
            orig_side = side_p.read_text(encoding="utf-8")
            tampered_side = json.loads(orig_side)
            tampered_side["rated_power_kw"] = 999.0
            side_p.write_text(json.dumps(tampered_side), encoding="utf-8")
            with self.assertRaises(ValueError):
                CatalogStore(cat_dir).sync_to_workspace(ws_dir, component_ids=["BESS_LEG"], include_bess_specs=True)
            side_p.write_text(orig_side, encoding="utf-8")

            # R3 P2 #1: ordinary file at UserData/BessCatalog raises ValueError (not skipped_existing).
            (ws_dir / "UserData").mkdir(parents=True, exist_ok=True)
            bad_bess_dir = ws_dir / "UserData" / "BessCatalog"
            bad_bess_dir.write_text("file-not-dir", encoding="utf-8")
            with self.assertRaises(ValueError):
                CatalogStore(cat_dir).sync_to_workspace(ws_dir, component_ids=["BESS_LEG"], include_bess_specs=True)
            bad_bess_dir.unlink()

            # R3 P1 #7: overwrite batch preflight rejects directory occupying owned artifact path.
            ond_r3 = _ond_request(component_id="OND_R3", native_filename="R3.OND")
            ond_r3["accepted_assumptions"] = audit_datasheet(ond_r3)["confirmable_assumption_keys"]
            build_catalog_component(ond_r3, catalog_dir=cat_dir, dry_run=False)
            ond_file = cat_dir / "Inverters" / "R3.OND"
            ond_file.unlink()
            ond_file.mkdir()
            p_fresh = _pan_request(component_id="PAN_FRESH_R3", model="FreshR3", native_filename="FreshR3.PAN")
            bad_ow = build_catalog_batch([p_fresh, ond_r3], catalog_dir=cat_dir, dry_run=False, overwrite=True)
            self.assertEqual(bad_ow["committed_count"], 0)
            self.assertFalse((cat_dir / "PVmodules" / "FreshR3.PAN").exists())
            ond_file.rmdir()

            # R3 P2 #5: legacy PAN index row omitting vmax_ul_v still matches min_system_voltage_v=1500 via native fallback.
            p_ul_leg = _pan_request(component_id="PAN_LEG_UL", model="LegUL", native_filename="LegUL.PAN")
            p_ul_leg["fields"]["vmax_iec_v"] = 1000.0
            p_ul_leg["fields"]["vmax_ul_v"] = 1500.0
            build_catalog_component(p_ul_leg, catalog_dir=cat_dir, dry_run=False)
            idx_d2 = json.loads(idx_p.read_text(encoding="utf-8"))
            idx_d2["components"]["PAN_LEG_UL"]["specs"].pop("vmax_ul_v", None)
            idx_p.write_text(json.dumps(idx_d2), encoding="utf-8")
            self.assertIn("PAN_LEG_UL", [r["component_id"] for r in CatalogStore(cat_dir).search(component_type="PAN", min_system_voltage_v=1500.0)])

            # R3 P1 #8: strict MCP rejects mW (never collapses mW -> MW).
            import pvsyst_auto.api.projects as api_projects
            from pvsyst_auto.api.schemas import SourceDeclarationRequest, SourceTextRequest
            fake_cli = root / "PVsystCLI.exe"
            fake_cli.write_bytes(b"stub")
            with patch.dict(os.environ, {"PVSYST_WORKSPACE": str(ws_dir), "PVSYST_CLI": str(fake_cli)}, clear=False):
                os.environ.pop("PVSYST_CATALOG_DIR", None)
                mw_bad = api_projects.pvsyst_build_sourced_component(
                    component_type="OND", new_name="BadMilli.OND", manufacturer="SungrowDemo", model="SG100mW",
                    sources={"M1": SourceTextRequest(kind="manufacturer", title="DS", locator="p1", text="PNomConv 0.1 mW")},
                    declarations=[SourceDeclarationRequest(
                        field="PNomConv", value=0.1, unit="mW", source_id="M1",
                        excerpt="PNomConv 0.1 mW", source_value_text="0.1", source_unit_text="mW",
                    )],
                    dry_run=True, strict_audit=True,
                )
                self.assertEqual(mw_bad["status"], "blocked")
                self.assertTrue(mw_bad["issues"])

            # R3 P1 #5: post-commit cleanup error preserves BOTH workspace and catalog artifacts in combined MCP apply.
            import pvsyst_auto.catalog.store as cat_store_mod
            pan_txt = (
                "PNom 585 W Voc 51.6 V ISC 14.32 A Vmp 43.3 V Imp 13.51 A "
                "Width 1134 mm Height 2278 mm Depth 30 mm Weight 32 kg "
                "NCelS 72 cells NCelP 2 strings NDiode 3 count VMaxIEC 1500 V VMaxUL 1500 V "
                "BifacialityFactor 80 % MuISC 0.045 pct_per_degC muVocSpec -0.25 pct_per_degC muPmpReq -0.30 pct_per_degC"
            )
            src_p = {"S1": SourceTextRequest(kind="manufacturer", title="DS", locator="p1", text=pan_txt)}
            decls_p = [
                SourceDeclarationRequest(field=f, value=v, unit=u, source_id="S1", excerpt=ex, source_value_text=vt, source_unit_text=ut)
                for f, v, u, ex, vt, ut in (
                    ("PNom", 585.0, "W", "PNom 585 W", "585", "W"),
                    ("Voc", 51.6, "V", "Voc 51.6 V", "51.6", "V"),
                    ("ISC", 14.32, "A", "ISC 14.32 A", "14.32", "A"),
                    ("Vmp", 43.3, "V", "Vmp 43.3 V", "43.3", "V"),
                    ("Imp", 13.51, "A", "Imp 13.51 A", "13.51", "A"),
                    ("Width", 1134.0, "mm", "Width 1134 mm", "1134", "mm"),
                    ("Height", 2278.0, "mm", "Height 2278 mm", "2278", "mm"),
                    ("Depth", 30.0, "mm", "Depth 30 mm", "30", "mm"),
                    ("Weight", 32.0, "kg", "Weight 32 kg", "32", "kg"),
                    ("NCelS", 72, "cells", "NCelS 72 cells", "72", "cells"),
                    ("NCelP", 2, "strings", "NCelP 2 strings", "2", "strings"),
                    ("NDiode", 3, "count", "NDiode 3 count", "3", "count"),
                    ("VMaxIEC", 1500.0, "V", "VMaxIEC 1500 V", "1500", "V"),
                    ("VMaxUL", 1500.0, "V", "VMaxUL 1500 V", "1500", "V"),
                    ("BifacialityFactor", 80.0, "%", "BifacialityFactor 80 %", "80", "%"),
                    ("MuISC", 0.045, "pct_per_degC", "MuISC 0.045 pct_per_degC", "0.045", "pct_per_degC"),
                    ("muVocSpec", -0.25, "pct_per_degC", "muVocSpec -0.25 pct_per_degC", "-0.25", "pct_per_degC"),
                    ("muPmpReq", -0.30, "pct_per_degC", "muPmpReq -0.30 pct_per_degC", "-0.30", "pct_per_degC"),
                )
            ]
            with patch.dict(os.environ, {"PVSYST_WORKSPACE": str(ws_dir), "PVSYST_CLI": str(fake_cli)}, clear=False):
                os.environ.pop("PVSYST_CATALOG_DIR", None)
                with patch.object(cat_store_mod, "clear_journal", side_effect=OSError("Simulated cleanup failure")):
                    res_pc = api_projects.pvsyst_build_sourced_component(
                        component_type="PAN", new_name="PostCommit.PAN", manufacturer="LongiDemo", model="PostC585",
                        sources=src_p, declarations=decls_p, dry_run=False, acknowledge_inherited_model=True,
                        strict_audit=True, accepted_assumptions=["technol"], catalog_dir="postcat",
                    )
                self.assertTrue(res_pc["component_created"])
                self.assertTrue(res_pc["catalog_result"]["created"])
                self.assertIn("cleanup_warning", res_pc["catalog_result"])
                self.assertTrue((ws_dir / "ComposPV" / "PVmodules" / "PostCommit.PAN").is_file())
                self.assertTrue(Path(res_pc["catalog_result"]["artifacts"]["native_file"]).is_file())


if __name__ == "__main__":
    unittest.main()
