"""Unit tests for the independent datasheet-to-PVsyst component catalog module."""
from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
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
)
from pvsyst_auto.catalog import cli as catalog_cli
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
        # Bilingual prompts must be populated for AI questioning.
        q_voc = next(q for q in res["missing_questions"] if q["field"] == "voc_v")
        self.assertTrue(q_voc["question_zh"] and q_voc["question_en"])

        # Conditional Tier-1: AC cabinet BESS without ac_voltage_v must block.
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

        # Attempting build without confirming Tier-3 writes nothing and stays needs_confirmation.
        with tempfile.TemporaryDirectory() as td:
            blocked_build = build_catalog_component(ond, catalog_dir=td, dry_run=False)
            self.assertEqual(blocked_build["status"], "needs_confirmation")
            self.assertFalse(blocked_build["created"])
            self.assertEqual(list(Path(td).iterdir()), [])

            # After explicitly accepting Tier-3 assumptions, build succeeds and records assumptions.
            ond_confirmed = dict(ond, accepted_assumptions=res["confirmable_assumption_keys"])
            built = build_catalog_component(ond_confirmed, catalog_dir=td, dry_run=False)
            self.assertEqual(built["status"], "created")
            self.assertTrue(built["created"])
            self.assertEqual(built["index_entry"]["trust_tier"], "datasheet_verified_with_assumptions")
            self.assertIn("p_seuil_w", built["index_entry"]["assumption_fields"])
            self.assertEqual(built["index_entry"]["specs"]["idc_max_per_mppt_a"], 30.0)
            self.assertEqual(built["index_entry"]["specs"]["application_class"], "ci_lv_400v")

    def test_layer1_physics_hard_errors_and_layer2_non_mutating_correction_suggestions(self) -> None:
        # PAN: column misalignment (PNom vs Vmp*Imp), half-cut cell trap, positive temp coeff, mm as m.
        bad_pan = _pan_request()
        bad_pan["fields"].update({
            "pnom_w": 550.0,         # Vmp*Imp = 584.98 W (> 1.5% mismatch)
            "n_cells_s": 144,
            "n_cells_p": 1,          # Voc/144 = 0.358 V/cell -> half-cut trap
            "mu_pmp_pct_per_c": 0.30,  # missing minus sign
            "width_m": 1134.0,
        })
        bad_pan["units"]["width_m"] = "m"  # mm mistakenly tagged as m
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

        # OND: per-MPPT current mistakenly put as total idc_max_a, ratio as %, 1P/400V mismatch.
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

        # BESS: Ah*Vnom vs kWh mismatch, wrong n_cells_s for LFP, and AC RTE > 93% warning.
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

    def test_dual_layer_bess_batch_search_sync_collision_and_native_verify(self) -> None:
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
            bess["accepted_assumptions"] = audit_datasheet(bess)["confirmable_assumption_keys"]

            batch = build_catalog_batch([pan, ond_ci, ond_1p, bess], catalog_dir=cat_dir, dry_run=False)
            self.assertEqual(batch["total"], 4)
            self.assertEqual(batch["counts"], {"created": 4})

            # Verify 1-phase OND emits MonoTri=Mono and valid native PVsyst structure.
            ond_1p_file = Path(batch["items"][2]["artifacts"]["native_file"])
            self.assertIn("MonoTri=Mono", ond_1p_file.read_text(encoding="utf-8-sig"))

            # Verify BESS dual-layer output (.BTR + .bess.json + .provenance.json).
            bess_item = batch["items"][3]
            self.assertTrue(Path(bess_item["artifacts"]["native_file"]).suffix == ".BTR")
            self.assertTrue(Path(bess_item["artifacts"]["bess_spec_file"]).is_file())
            bess_spec = json.loads(Path(bess_item["artifacts"]["bess_spec_file"]).read_text(encoding="utf-8"))
            self.assertEqual(bess_spec["coupling_type"], "ac_cabinet")
            self.assertAlmostEqual(bess_spec["c_rate"], round(100.0 / 215.0, 3))
            self.assertAlmostEqual(bess_spec["usable_energy_kwh"], 193.5)

            # Structured catalog search filters.
            store = CatalogStore(cat_dir)
            ci_onds = store.search(component_type="OND", ac_voltage_v=400.0, min_idc_per_mppt_a=25.0)
            self.assertEqual([r["model"] for r in ci_onds], ["SG110CX-V11"])
            ac_bess = store.search(component_type="BESS", coupling_type="ac_cabinet")
            self.assertEqual([r["model"] for r in ac_bess], ["EnerOne-215kWh"])

            # Overwrite guard rejects duplicate without overwrite=True.
            with self.assertRaises(FileExistsError):
                build_catalog_component(pan, catalog_dir=cat_dir, dry_run=False, overwrite=False)

            # Sync to PVsyst workspace keeps ComposPV pure native and protects existing files.
            sync1 = store.sync_to_workspace(ws_dir, include_bess_specs=True)
            self.assertEqual(sync1["copied_count"], 4)
            self.assertEqual(sync1["skipped_existing_count"], 0)
            self.assertFalse(any(p.suffix == ".json" for p in (ws_dir / "ComposPV" / "Batteries").iterdir()))
            self.assertTrue(any(p.suffix == ".json" for p in (ws_dir / "UserData" / "BessCatalog").iterdir()))

            # ComponentStore validates synced native files cleanly.
            cstore = ComponentStore(ws_dir)
            for kind_code, fname in (
                ("PAN", Path(batch["items"][0]["artifacts"]["native_file"]).name),
                ("OND", ond_1p_file.name),
                ("BTR", Path(bess_item["artifacts"]["native_file"]).name),
            ):
                val_rep = cstore.validate(kind_code, fname)
                self.assertEqual(val_rep["structural_errors"], [], val_rep)
                self.assertEqual(val_rep["known_value_errors"], [], val_rep)

            # Second sync without overwrite skips all 4 existing files.
            sync2 = store.sync_to_workspace(ws_dir, overwrite=False)
            self.assertEqual(sync2["copied_count"], 0)
            self.assertEqual(sync2["skipped_existing_count"], 4)

            # verify_native=True blocks cleanly without CLI, passes with FakeCliBase.
            no_cli = build_catalog_component(pan, catalog_dir=cat_dir, dry_run=True, verify_native=True, cli=None)
            self.assertEqual(no_cli["status"], "blocked")
            with_cli = build_catalog_component(pan, catalog_dir=cat_dir, dry_run=True, verify_native=True, cli=FakeCliBase(ws_dir))
            self.assertEqual(with_cli["status"], "preview")
            self.assertTrue(with_cli["native_verification"]["verified"])

    def test_standalone_cli_and_mcp_strict_audit_integration(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cat_dir = root / "cat"
            ws_dir = init_workspace(root / "PVsyst8.1_Data")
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

            # Accept Tier-3 assumptions, build --apply, list, inspect, sync via CLI.
            ond["accepted_assumptions"] = audit_out["confirmable_assumption_keys"]
            spec_file.write_text(json.dumps(ond), encoding="utf-8")
            for argv, expected_rc in (
                (["build", str(spec_file), "--catalog-dir", str(cat_dir)], 0),
                (["build", str(spec_file), "--catalog-dir", str(cat_dir), "--apply"], 0),
                (["list", "--catalog-dir", str(cat_dir), "--type", "OND"], 0),
                (["sync", "--catalog-dir", str(cat_dir), "--workspace", str(ws_dir)], 0),
            ):
                out_buf = io.StringIO()
                with redirect_stdout(out_buf):
                    rc = catalog_cli.main(argv)
                self.assertEqual(rc, expected_rc, out_buf.getvalue())

            # MCP integration: strict_audit=True blocks incomplete declarations with questions; list supports catalog_dir.
            import pvsyst_auto.api.projects as api_projects
            from pvsyst_auto.api.schemas import SourceDeclarationRequest, SourceTextRequest

            fake_cli = root / "PVsystCLI.exe"
            fake_cli.write_bytes(b"stub")
            with patch.dict(os.environ, {"PVSYST_WORKSPACE": str(ws_dir), "PVSYST_CLI": str(fake_cli)}):
                blocked_mcp = api_projects.pvsyst_build_sourced_component(
                    component_type="PAN",
                    new_name="Incomplete.PAN",
                    manufacturer="TestMfr",
                    model="Test585",
                    sources={"S1": SourceTextRequest(kind="manufacturer", title="LongiDemo Datasheet", locator="LongiDemo_p1", text="PNom 585 W")},
                    declarations=[SourceDeclarationRequest(
                        field="PNom", value=585.0, unit="W", source_id="S1",
                        excerpt="PNom 585 W", source_value_text="585", source_unit_text="W",
                    )],
                    dry_run=True,
                    strict_audit=True,
                )
                self.assertEqual(blocked_mcp["status"], "blocked")
                self.assertTrue(blocked_mcp["missing_questions"])

                listed = api_projects.pvsyst_list_components(
                    component_type="OND", library="catalog", catalog_dir=str(cat_dir),
                )
                self.assertEqual(listed["library"], "catalog")
                self.assertEqual(listed["total"], 1)
                self.assertEqual(listed["items"][0]["model"], "SG110CX-V11")


if __name__ == "__main__":
    unittest.main()
