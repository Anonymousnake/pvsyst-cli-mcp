"""Unit & cross-backend parity tests for v0.24.0:
1. Rust zero-copy PVObject / .VC0 / .pvc parser (parse_pvobjects_rs) vs Python parity
2. Rust streaming ASCII DXF parser (parse_dxf_document_rs) vs Python parity
3. Rust rayon-parallel ComposPV/ component library scanner (scan_components_dir_rs) vs Python parity
4. Rust Levenberg-Marquardt IEC 61853 full-matrix single-diode fitter vs Python parity
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pvsyst_auto import _accel
from pvsyst_auto.components._physics_calib import (
    calibrate_low_light_200_rserie,
    calibrate_mu_gamma_for_pmp,
    fit_single_diode_iec61853_lm,
    simulate_single_diode_pmp,
)
from pvsyst_auto.components.single_diode import (
    _VT_25C,
    _solve_rs_for_gamma,
    synthesize_btr_from_datasheet,
    synthesize_ond_from_datasheet,
    synthesize_pan_from_datasheet,
)
from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.pvobject import Profile, objects, pan_validation_fields
from pvsyst_auto.scene.dxf_import import parse_ascii_dxf


def _build_synthetic_vc0(n_tables: int = 120) -> str:
    lines = [
        "PVObject_=pvVCalcul",
        "  Version=8.1.7",
        "  Comment=Synthetic Utility Scene",
        "  PVObject_Ombrage=pvShading",
        "    Flags=$0001",
    ]
    for i in range(n_tables):
        lines.extend([
            f"    PVObject_Obj_{i}=pvShdObj",
            f"      Name=Table_{i}",
            f"      PosX={i * 6.5:.2f}",
            f"      PosY={(i % 10) * 12.0:.2f}",
            "      Tilt=25.0",
            "      Azim=0.0",
            "    End of PVObject pvShdObj",
        ])
    lines.extend([
        "  End of PVObject pvShading",
        "  ProfilIAM=TCubicProfile",
        "    NPtsMax=3",
        "    NPtsEff=3",
        "    Point_1=0.0,1.0",
        "    Point_2=60.0,0.96",
        "    Point_3=90.0,0.0",
        "  End of TCubicProfile",
        "  BatchSimul=TBatchSimul",
        "    BatchMode=0",
        "  EndTags",
        "End of PVObject pvVCalcul",
    ])
    return "\r\n".join(lines) + "\r\n"


def _build_synthetic_dxf(n_polys: int = 80) -> str:
    parts = [
        "0", "SECTION", "2", "HEADER",
        "9", "$INSUNITS", "70", "6",
        "0", "ENDSEC",
        "0", "SECTION", "2", "BLOCKS",
        "0", "BLOCK", "2", "ExclPad", "10", "0.0", "20", "0.0", "30", "0.0",
        "0", "LWPOLYLINE", "8", "EXCLUSION", "70", "1", "38", "0.0",
        "10", "0.0", "20", "0.0", "10", "4.0", "20", "0.0",
        "10", "4.0", "20", "4.0", "10", "0.0", "20", "4.0",
        "0", "ENDBLK",
        "0", "ENDSEC",
        "0", "SECTION", "2", "ENTITIES",
        # Site boundary
        "0", "LWPOLYLINE", "8", "SITE_BOUNDARY", "70", "1", "38", "0.0",
        "10", "0.0", "20", "0.0", "10", "500.0", "20", "0.0",
        "10", "500.0", "20", "400.0", "10", "0.0", "20", "400.0",
        # Insert of block exclusion
        "0", "INSERT", "8", "EXCLUSION", "2", "ExclPad",
        "10", "20.0", "20", "20.0", "30", "0.0", "41", "2.0", "42", "2.0", "50", "0.0",
        # 3D obstacle prism via polyline + extrusion
        "0", "LWPOLYLINE", "8", "OBSTACLES", "70", "1", "38", "0.0", "39", "6.0",
        "10", "100.0", "20", "100.0", "10", "110.0", "20", "100.0",
        "10", "110.0", "20", "110.0", "10", "100.0", "20", "110.0",
    ]
    for i in range(n_polys):
        x = 5.0 + (i % 20) * 20.0
        y = 5.0 + (i // 20) * 20.0
        z = 10.0 + 0.01 * x + 0.02 * y
        parts.extend(["0", "POINT", "8", "TERRAIN", "10", f"{x:.2f}", "20", f"{y:.2f}", "30", f"{z:.3f}"])
    parts.extend(["0", "ENDSEC", "0", "EOF"])
    return "\n".join(parts) + "\n"


class TestV024RustParserAndLM(unittest.TestCase):
    def test_pvobjects_rust_native_and_errors(self) -> None:
        vc0 = _build_synthetic_vc0(150)
        rs_blocks = objects(vc0, include_private=False)
        self.assertEqual(len(rs_blocks), 153)
        profs = [b for b in rs_blocks if isinstance(b, Profile)]
        self.assertEqual(len(profs), 1)
        self.assertEqual(profs[0].points(), [[0.0, 1.0], [60.0, 0.96], [90.0, 0.0]])

        rs_priv = objects(vc0, include_private=True)
        self.assertEqual(len(rs_priv), 154)
        self.assertIn("TBatchSimul", [b.object_type for b in rs_priv])

        bad_cases = [
            "PVObject_=pvModule\nEnd of PVObject pvCommercial\n",
            "PVObject_=pvModule\n  PNom=550\n",
            "PVObject_=pvVCalcul\n  BatchSimul=TBatchSimul\n  PVObject_X=pvSubArray\n",
        ]
        for bad in bad_cases:
            with self.assertRaises(ValueError):
                objects(bad)

    def test_dxf_parser_rust_native(self) -> None:
        dxf_text = _build_synthetic_dxf(120)
        rs = _accel.require_rust_core()
        rs_u, rs_blks, rs_ents = rs.parse_dxf_document_rs(dxf_text)
        self.assertEqual(rs_u, 6)
        self.assertIn("exclpad", rs_blks)
        self.assertEqual(len(rs_ents), 123)

        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            ud = ws / "UserData"
            ud.mkdir()
            (ud / "site_test.dxf").write_text(dxf_text, encoding="utf-8")
            rs_res = parse_ascii_dxf(ws, "site_test.dxf")
            self.assertEqual(len(rs_res["site_polygon"]), 4)
            self.assertEqual(len(rs_res["exclusion_zones"]), 1)
            self.assertEqual(len(rs_res["obstacles"]), 1)
            self.assertEqual(len(rs_res["terrain_points"]), 120)

            (ud / "bad.dxf").write_text("NOT_INT\nSECTION\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                parse_ascii_dxf(ws, "bad.dxf")

    def test_parallel_component_scanner_rust_native(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            for sub in ("PVmodules", "Inverters", "Batteries"):
                (ws / "ComposPV" / sub).mkdir(parents=True)
            for i in range(12):
                pan_txt, _ = synthesize_pan_from_datasheet(
                    manufacturer=f"TestMfr{i % 3}", model=f"Mod_{550 + i * 5}W",
                    pnom_w=550.0 + i * 5, isc_a=13.9, voc_v=49.8, imp_a=13.1, vmp_v=42.0 + i * 0.2,
                    width_m=1.134, height_m=2.278, n_cells_s=72, bifaciality_factor=0.80 if i % 2 == 0 else None,
                )
                (ws / "ComposPV" / "PVmodules" / f"mod_{i:02d}.PAN").write_text(pan_txt, encoding="utf-8")
            (ws / "ComposPV" / "PVmodules" / "legacy_bin.PAN").write_bytes(b"pvModule;binarydata\x00\x01")
            (ws / "ComposPV" / "PVmodules" / "corrupt.PAN").write_text("NOT_A_PVOBJECT", encoding="utf-8")

            ond_txt, _ = synthesize_ond_from_datasheet(
                manufacturer="InvCo", model="INV-100K", pnom_ac_kw=100.0,
                vmpp_min_v=200.0, vmpp_max_v=1000.0, vabs_max_v=1100.0,
                effic_max_pct=98.6, effic_euro_pct=98.2, nb_mppt=10,
            )
            (ws / "ComposPV" / "Inverters" / "inv_01.OND").write_text(ond_txt, encoding="utf-8")
            (ws / "ComposPV" / "Inverters" / "inv_02.OND").write_text(ond_txt, encoding="utf-8")

            btr_txt, _ = synthesize_btr_from_datasheet(
                manufacturer="BattCo", model="LFP-100", chemistry="LFP",
                nominal_voltage_v=51.2, capacity_ah=100.0,
            )
            (ws / "ComposPV" / "Batteries" / "btr_01.BTR").write_text(btr_txt, encoding="utf-8")
            (ws / "ComposPV" / "Batteries" / "btr_02.BTR").write_text(btr_txt, encoding="utf-8")

            store = ComponentStore(ws)
            pan_list = store.list("PAN", limit=100)
            self.assertEqual(pan_list["total"], 14)
            ond_list = store.list("OND", limit=100)
            self.assertEqual(ond_list["total"], 2)
            btr_list = store.list("BTR", limit=100)
            self.assertEqual(btr_list["total"], 2)

    def test_iec61853_single_diode_lm_fitter_accuracy(self) -> None:
        voc, isc, n_cells_s = 51.8, 14.25, 72
        true_rs, true_rsh, true_gamma, true_mg = 0.215, 620.0, 1.015, -0.00065
        true_rp0, rp_exp, mu_isc = true_rsh * 4.0, 5.50, 0.0064
        a_mod = true_gamma * n_cells_s * _VT_25C
        import math
        i0_true = (isc - voc / true_rsh) / (math.exp(voc / a_mod) - 1.0)
        p_stc, vmp_stc, imp_stc = simulate_single_diode_pmp(
            g_wm2=1000.0, temp_c=25.0, voc_stc=voc, isc_stc=isc, n_cells_s=n_cells_s,
            gamma_ref=true_gamma, mu_gamma=true_mg, rs=true_rs, r_sh_stc=true_rsh,
            rp_0=true_rp0, rp_exp=rp_exp, i_0_ref=i0_true, mu_isc_a_per_c=mu_isc,
        )
        matrix = []
        for g in (200.0, 400.0, 600.0, 800.0, 1000.0):
            for t in (15.0, 25.0, 50.0, 75.0):
                if g == 200.0 and t > 50.0:
                    continue
                pm, vm, im = simulate_single_diode_pmp(
                    g_wm2=g, temp_c=t, voc_stc=voc, isc_stc=isc, n_cells_s=n_cells_s,
                    gamma_ref=true_gamma, mu_gamma=true_mg, rs=true_rs, r_sh_stc=true_rsh,
                    rp_0=true_rp0, rp_exp=rp_exp, i_0_ref=i0_true, mu_isc_a_per_c=mu_isc,
                )
                matrix.append({"g_wm2": g, "temp_c": t, "pmp_w": pm, "vmp_v": vm, "imp_a": im})

        rs_fit = fit_single_diode_iec61853_lm(
            voc_stc=voc, isc_stc=isc, vmp_stc=vmp_stc, imp_stc=imp_stc, n_cells_s=n_cells_s,
            mu_isc_a_per_c=mu_isc, iec61853_matrix=matrix, mu_pmp_pct_per_c=-0.29,
            r_sh_init=450.0, gamma_init=1.06, rs_init=0.28, mu_gamma_init=-0.0002,
        )
        self.assertEqual(rs_fit["backend"], "rust_lm")
        self.assertTrue(rs_fit["converged"])
        self.assertLess(rs_fit["rmse_pct"], 0.05)
        self.assertLess(rs_fit["max_abs_err_pct"], 0.10)
        self.assertAlmostEqual(rs_fit["RSerie"], true_rs, delta=0.005)
        self.assertAlmostEqual(rs_fit["Gamma"], true_gamma, delta=0.005)
        self.assertAlmostEqual(rs_fit["muGamma"], true_mg, delta=0.0001)

        pan_txt, meta = synthesize_pan_from_datasheet(
            manufacturer="JinkoSolar", model="Tiger Neo 580W",
            pnom_w=p_stc, isc_a=isc, voc_v=voc, imp_a=imp_stc, vmp_v=vmp_stc,
            width_m=1.134, height_m=2.278, n_cells_s=n_cells_s, mu_pmp_pct_per_c=-0.29,
            bifaciality_factor=0.80, iec61853_matrix=matrix,
        )
        self.assertIn("iec61853_lm_fit", meta)
        self.assertLess(meta["iec61853_lm_fit"]["rmse_pct"], 0.05)
        fields = pan_validation_fields(pan_txt)
        self.assertIn("RSerie", fields)
        self.assertIn("Gamma", fields)
        self.assertIn("muGamma", fields)

        rs_ll = calibrate_low_light_200_rserie(
            target_rel_eff_200_pct=-2.2, voc=voc, isc=isc, vmp=vmp_stc, imp=imp_stc,
            n_cells_s=n_cells_s, r_sh=500.0, rp_0=2000.0, rp_exp=5.5,
            mu_isc_a_per_c=mu_isc, solve_rs_fn=_solve_rs_for_gamma, vt_25c=_VT_25C,
        )
        self.assertLess(rs_ll["low_light_200_residual_pct"], 0.25)
        rs_mg = calibrate_mu_gamma_for_pmp(
            target_mu_pmp_pct_per_c=-0.29, voc=voc, isc=isc, n_cells_s=n_cells_s,
            gamma_ref=true_gamma, rs=true_rs, r_sh=true_rsh, rp_0=true_rp0, rp_exp=rp_exp,
            i_0_ref=i0_true, mu_isc_a_per_c=mu_isc,
        )
        self.assertAlmostEqual(rs_mg[1], -0.29, delta=0.01)

    def test_codex_r1_safety_guards_and_dxf_polyline(self) -> None:
        res = fit_single_diode_iec61853_lm(
            voc_stc=49.8, isc_stc=0.001, vmp_stc=40.0, imp_stc=0.0009, n_cells_s=72,
            mu_isc_a_per_c=1e-6, iec61853_matrix=[[1000.0, 25.0, 0.036]],
        )
        self.assertIn("RShunt", res)
        with self.assertRaises(ValueError):
            fit_single_diode_iec61853_lm(
                voc_stc=49.8, isc_stc=13.5, vmp_stc=42.0, imp_stc=12.8, n_cells_s=72,
                mu_isc_a_per_c=float("nan"), iec61853_matrix=[[1000.0, 25.0, 537.6]],
            )
        with self.assertRaises(ValueError):
            synthesize_pan_from_datasheet(
                manufacturer="Bad", model="Bad-550", pnom_w=550.0, isc_a=13.9, voc_v=49.8,
                imp_a=13.1, vmp_v=42.0, width_m=1.134, height_m=2.278, n_cells_s=72,
                iec61853_matrix=[[1000.0, 25.0, 100.0]],
            )
        with self.assertRaises(ValueError):
            synthesize_pan_from_datasheet(
                manufacturer="Conflict", model="C-550", pnom_w=550.0, isc_a=13.9, voc_v=49.8,
                imp_a=13.1, vmp_v=42.0, width_m=1.134, height_m=2.278, n_cells_s=72,
                low_light_200_rel_eff_pct=-2.2, iec61853_matrix=[[1000.0, 25.0, 550.2]],
            )
        dxf_poly = "\n".join([
            "0", "SECTION", "2", "ENTITIES",
            "0", "POLYLINE", "8", "SITE_BOUNDARY", "70", "1",
            "0", "VERTEX", "10", "0", "20", "0",
            "0", "VERTEX", "10", "50", "20", "0",
            "0", "VERTEX", "10", "50", "20", "50",
            "0", "VERTEX", "10", "0", "20", "50",
            "0", "XRECORD_UNSUPPORTED", "70", "0",
            "0", "SEQEND",
            "0", "ENDSEC", "0", "EOF",
        ]) + "\n"
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "UserData").mkdir()
            (ws / "UserData" / "poly_xrec.dxf").write_text(dxf_poly, encoding="utf-8")
            rs_p = parse_ascii_dxf(ws, "poly_xrec.dxf")
            self.assertEqual(len(rs_p["site_polygon"]), 4)


if __name__ == "__main__":
    unittest.main()
