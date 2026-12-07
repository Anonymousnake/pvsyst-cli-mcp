"""Unit tests for v0.42.0 Interactive HTML5 / MCP App Preview Analytics UI & R1 hardening."""
from __future__ import annotations

import json
import math
import re
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from pvsyst_auto.engineering._scada_diag import diagnose_scada_iec61724
from pvsyst_auto.engineering._tx_thermal import simulate_transformer_thermal_ageing
from pvsyst_auto.engineering.verification_gate import evaluate_verification_gate
from pvsyst_auto.scene._geom_clash import audit_site_layout_clashes
from pvsyst_auto.scene._geotech_wind import audit_wind_foundation_geotech
from pvsyst_auto.scene._hydrology import analyze_dem_hydrology
from pvsyst_auto.workflows._delivery_audit_pack import prepare_delivery_audit_pack
from pvsyst_auto.workflows._delivery_hooks import inject_preconstruction_sheets_into_xlsx
from pvsyst_auto.workflows._pareto_opt import optimize_predesign_pareto
from pvsyst_auto.workflows._preview_analytics import (
    _downsample_max_pool,
    _downsample_paired_max_pool,
    normalize_om_payload,
    normalize_pareto_payload,
    normalize_site_overlays,
    package_app_version,
)
from pvsyst_auto.workflows.preview_html import (
    generate_interactive_preview_html,
    render_report_preview_html_staged,
)


def _extract_embedded_data(html_doc: str) -> dict:
    m = re.search(r"const DATA = (\{.*?\});\r?\nfunction switchTab", html_doc, flags=re.S)
    assert m is not None, "Embedded DATA JSON payload not found in generated HTML"
    return json.loads(m.group(1))


def _xlsx_sheet_names_stdlib(xlsx_bytes: bytes) -> list[str]:
    """Read workbook sheet names using stdlib zipfile + ElementTree."""
    import io

    with zipfile.ZipFile(io.BytesIO(xlsx_bytes), "r") as zf:
        root = ET.fromstring(zf.read("xl/workbook.xml"))
    return [el.attrib["name"] for el in root.iter() if el.tag.endswith("}sheet") and "name" in el.attrib]


def _xlsx_all_sheet_xml_text(xlsx_bytes: bytes) -> str:
    import io

    chunks = []
    with zipfile.ZipFile(io.BytesIO(xlsx_bytes), "r") as zf:
        for name in zf.namelist():
            if name.startswith("xl/worksheets/sheet") and name.endswith(".xml"):
                chunks.append(zf.read(name).decode("utf-8", errors="ignore"))
    return "\n".join(chunks)


class TestV042PreviewAnalyticsUI(unittest.TestCase):
    def _sample_tables(self) -> list[dict]:
        return [
            {"x": float(ix * 14), "y": float(iy * 12), "z": 0.5, "width_m": 10.0, "height_m": 4.0, "tilt_deg": 25.0, "azimuth_deg": 0.0}
            for ix in range(3)
            for iy in range(2)
        ]

    def _sample_hydrology(self) -> dict:
        nx, ny = 10, 8
        z_grid = [
            10.0 + 0.05 * (((ix * 5.0) - 20.0) ** 2 + ((iy * 5.0) - 15.0) ** 2) ** 0.5
            for iy in range(ny)
            for ix in range(nx)
        ]
        return analyze_dem_hydrology(
            z_grid=z_grid, nx=nx, ny=ny, origin_x=0.0, origin_y=0.0, cell_size_m=5.0,
            design_rainfall_mm=110.0, curve_number=82.0, channel_threshold_m2=50.0,
            asset_points=[((20.0, 15.0), 1), ((5.0, 5.0), 2)],
        )

    def _sample_clashes(self, tables: list[dict]) -> dict:
        quads = []
        for idx, t in enumerate(tables):
            x, y, hw, hh = t["x"], t["y"], t["width_m"] / 2.0, t["height_m"] / 2.0
            quads.append(((x - hw, y - hh), (x + hw, y - hh), (x + hw, y + hh), (x - hw, y + hh), idx))
        return audit_site_layout_clashes(
            table_quads=quads,
            site_polygon=[(-10.0, -10.0), (60.0, -10.0), (60.0, 40.0), (-10.0, 40.0)],
            exclusion_polygons=[[(12.0, 10.0), (16.0, 10.0), (16.0, 14.0), (12.0, 14.0)]],
            exclusion_clearance_m=1.0,
        )

    def _sample_geotech(self, tables: list[dict]) -> dict:
        return audit_wind_foundation_geotech(
            tables=tables, v_design_ms=34.0, exposure_category="C", soil_class="medium_sand", include_per_table=True,
        )

    def _sample_pareto(self) -> dict:
        cands = [
            {
                "architecture": arch, "tilt_deg": 25.0 if arch == "fixed_sheds" else 0.0,
                "gcr": gcr, "dc_ac_ratio": dc_ac, "bess_kwh": 0.0, "bess_kw": 0.0,
                "capex_per_kwp": 620.0 if arch == "fixed_sheds" else 690.0, "opex_per_kwp_yr": 12.0,
            }
            for arch in ("fixed_sheds", "single_axis_tracker")
            for gcr in (0.35, 0.45)
            for dc_ac in (1.2, 1.35)
        ]
        return optimize_predesign_pareto(
            candidates=cands, latitude_deg=31.2, usable_site_area_m2=40000.0, flat_tariff_per_kwh=0.075,
        )

    def _sample_om(self) -> tuple[dict, dict]:
        n = 48
        poa = [0.0 if (h % 24) < 6 or (h % 24) > 18 else 850.0 * math.sin(math.pi * ((h % 24) - 6) / 12.0) for h in range(n)]
        t_amb = [22.0 + 10.0 * math.sin(math.pi * (h % 24) / 24.0) for h in range(n)]
        inv_kw = [[p * 0.90 for p in poa], [p * 0.89 for p in poa], [p * 0.42 for p in poa]]
        scada = diagnose_scada_iec61724(
            poa_wm2=poa, tamb_c=t_amb, inv_power_kw=inv_kw,
            inv_rated_dc_kw=[1000.0, 1000.0, 1000.0], inv_rated_ac_kw=[850.0, 850.0, 850.0],
            inv_names=["INV-A</SCRIPT>", "INV-B", "INV-C"], dt_hours=1.0,
        )
        tx = simulate_transformer_thermal_ageing(
            load_kva=[2100.0 if 10 <= (h % 24) <= 15 else 900.0 for h in range(n)],
            tamb_c=t_amb, rated_kva=2000.0, cooling_mode="ONAN", dt_hours=1.0, return_series=True,
        )
        return scada, tx

    def test_full_analytics_html_offline_xss_safe_3d_z_and_version_sync(self) -> None:
        tables = self._sample_tables()
        hydro = self._sample_hydrology()
        clash = self._sample_clashes(tables)
        geo = self._sample_geotech(tables)
        pareto = self._sample_pareto()
        scada, tx = self._sample_om()
        civil_roads = {
            "roads": [[[0.0, -5.0, 7.5], [45.0, -5.0, 9.25]]],
            "fence_polygon": [[-10.0, -10.0, 1.0], [60.0, -10.0, 1.0], [60.0, 40.0, 2.0], [-10.0, 40.0, 2.0]],
        }

        with tempfile.TemporaryDirectory(prefix="pvsyst_v042_prev_") as td:
            out_p = Path(td) / "full_analytics.html"
            res = generate_interactive_preview_html(
                output_path=out_p,
                title="Site </script><img src=x onerror=alert(1)> Preview",
                scene={"tables": tables},
                overlays={"hydrology": hydro, "clash_audit": clash, "geotech_wind": geo, "civil_roads": civil_roads},
                pareto_opt=pareto,
                scada_diag=scada,
                tx_thermal=tx,
                language="zh",
            )
            self.assertTrue(res["has_site_overlays"])
            self.assertTrue(res["has_pareto_panel"])
            self.assertTrue(res["has_om_panel"])
            html_doc = out_p.read_text(encoding="utf-8")

            # Zero CDN & XSS safety
            self.assertNotIn("https://", html_doc)
            self.assertNotIn("http://", html_doc)
            self.assertEqual(html_doc.count("</script>"), 1)
            self.assertNotIn("<img src=x onerror=alert(1)>", html_doc)
            # Unified MCP App version handshake (never stale 0.23.0)
            self.assertIn(f'version: "{package_app_version()}"', html_doc)
            self.assertNotIn("0.23.0", html_doc)
            # Streaming initBounds (no Math.min(...xs) stack overflow)
            self.assertNotIn("Math.min(...xs)", html_doc)

            data = _extract_embedded_data(html_doc)
            # 3D Z elevation preserved on roads & fence
            self.assertEqual(data["overlays"]["roads"][0][0], [0.0, -5.0, 7.5])
            self.assertEqual(data["overlays"]["fence"][0], [-10.0, -10.0, 1.0])
            self.assertIsNotNone(data["pareto"])
            self.assertIsNotNone(data["om"]["scada"])
            self.assertTrue(data["om"]["tx"]["limits_explicit"])
            self.assertEqual(data["om"]["tx"]["hot_limit_c"], 120.0)

    def test_large_overlay_fence_bounded_and_decimated(self) -> None:
        huge_fence = [[float(i), float(i % 100), 2.5] for i in range(50_000)]
        ov = normalize_site_overlays({"civil_roads": {"fence_polygon": huge_fence}})
        assert ov is not None
        self.assertTrue(ov["truncated"])
        self.assertGreater(ov["dropped_vertices"], 40_000)
        self.assertLessEqual(len(ov["fence"]), 2000)
        self.assertEqual(ov["fence"][0], [0.0, 0.0, 2.5])
        self.assertEqual(ov["fence"][-1], [49999.0, 99.0, 2.5])

    def test_custom_tx_limits_and_paired_max_pool_precision_and_gaps(self) -> None:
        # Custom 90 C hot-spot limit fails audit -> chart must reflect 90 C limit, not 120 C
        tx_custom = simulate_transformer_thermal_ageing(
            load_kva=[750.0] * 24, tamb_c=[40.0] * 24, rated_kva=1000.0,
            cooling_mode="ONAN", dt_hours=1.0, max_hotspot_limit_c=90.0, max_top_oil_limit_c=85.0, return_series=True,
        )
        self.assertFalse(tx_custom["thermal_compliance"])
        self.assertEqual(tx_custom["max_hotspot_limit_c"], 90.0)
        self.assertEqual(tx_custom["max_top_oil_limit_c"], 85.0)
        om_c = normalize_om_payload(tx_thermal=tx_custom)
        assert om_c is not None
        self.assertEqual(om_c["tx"]["hot_limit_c"], 90.0)
        self.assertEqual(om_c["tx"]["oil_limit_c"], 85.0)
        self.assertTrue(om_c["tx"]["limits_explicit"])

        # Shared-index paired max-pool preserves 120.004 exceedance & aligns NaN gap
        oil = [60.0] * 1460
        hot = [80.0] * 1460
        hot[500] = 120.004
        oil[100] = float("nan")
        oil[101] = float("nan")
        o_ds, h_ds = _downsample_paired_max_pool(oil, hot, max_pts=730)
        self.assertEqual(len(o_ds), 730)
        self.assertEqual(len(h_ds), 730)
        self.assertIsNone(o_ds[50])  # gap at shared index 50
        self.assertEqual(h_ds[50], 80.0)  # hot-spot remains aligned at index 50
        self.assertAlmostEqual(max(v for v in h_ds if v is not None), 120.004, places=6)

        # Non-finite & huge integer safety (no OverflowError, missing KPI stays None not 0.0)
        om_nf = normalize_om_payload(tx_thermal={
            "cooling_mode": "ONAN", "rated_kva": 10**400, "peak_top_oil_c": 99.5, "peak_hotspot_c": 128.4,
            "annual_ageing_days": float("nan"), "estimated_thermal_life_years": float("inf"),
            "overload_headroom_pu": 0.92, "thermal_compliance": False,
        })
        assert om_nf is not None
        self.assertIsNone(om_nf["tx"]["rated_kva"])
        self.assertIsNone(om_nf["tx"]["ageing_days"])
        self.assertFalse(om_nf["tx"]["limits_explicit"])
        json.dumps(om_nf, allow_nan=False)

    def test_pareto_cap_reserves_champions_even_with_600_front_rows(self) -> None:
        front_600 = [
            {
                "candidate_index": i, "architecture": "fixed_sheds", "gcr": 0.4, "dc_ac_ratio": 1.25,
                "bess_kwh": 0.0, "y1_export_mwh": 1000.0, "lcoe": 0.05 + i * 1e-5,
                "irr_pct": 16.0 - i * 0.005, "npv": 500000.0 - i * 100.0, "pareto_rank": 0,
            }
            for i in range(600)
        ]
        champ_601 = {
            "candidate_index": 600, "architecture": "single_axis_tracker", "gcr": 0.35, "dc_ac_ratio": 1.3,
            "bess_kwh": 500.0, "y1_export_mwh": 1400.0, "lcoe": 0.049, "irr_pct": 18.2, "npv": 999999.0, "pareto_rank": 0,
        }
        out = normalize_pareto_payload({
            "evaluated_count": 650, "pareto_front_count": 601,
            "pareto_front": [*front_600, champ_601],
            "champions": {"max_npv": champ_601},
            "all_candidates": [*front_600, champ_601],
        })
        assert out is not None
        self.assertEqual(out["plotted_count"], 600)
        plotted_ids = {c["idx"] for c in out["candidates"]}
        self.assertIn(600, plotted_ids)

    def test_canonical_red_gate_suppresses_pareto_across_all_delivery_artifacts_and_strips_source_xlsx(self) -> None:
        tables = self._sample_tables()
        pareto = self._sample_pareto()
        scada, tx_ok = self._sample_om()
        # Real evaluate_verification_gate() red output (traffic_light='red', suppress_headline_economics=True)
        red_gate = evaluate_verification_gate(
            diagnostics={
                "findings": [{"code": "TRANSFORMER_THERMAL_NONCOMPLIANT", "severity": "critical", "message": "Peak hot-spot 131.5 C"}],
                "rows": 8760,
            },
        )
        self.assertEqual(red_gate["traffic_light"], "red")
        self.assertTrue(red_gate["suppress_headline_economics"])

        with tempfile.TemporaryDirectory(prefix="pvsyst_v042_deliv_") as td:
            ws = Path(td)
            (ws / "Results").mkdir(parents=True, exist_ok=True)
            dummy_store = type("Store", (), {"workspace": ws})()

            # 1) Green delivery: Pareto_Front IS present in Excel, HTML, JSON, MD + workspace MCP App URI published
            pack_ok = prepare_delivery_audit_pack(
                dummy_store,
                {"working_project": "Demo.PRJ", "status": "completed", "artifacts": {}},
                audits_cfg={
                    "tables": tables, "geotech_wind": self._sample_geotech(tables),
                    "pareto_opt": pareto, "scada_diag": scada, "tx_thermal": tx_ok, "include_dxf": False,
                },
                output_name="delivery_ok.zip",
                dry_run=False,
            )
            self.assertFalse(pack_ok["gate_blocked"])
            self.assertIn("Pareto_Front", _xlsx_sheet_names_stdlib(pack_ok["extra_payloads"]["audits/preconstruction_audits.xlsx"]))
            self.assertTrue(pack_ok["mcp_app_resource_uri"].startswith("ui://pvsyst/preview/"))
            self.assertTrue(Path(pack_ok["workspace_preview_path"]).is_file())
            data_ok = _extract_embedded_data(pack_ok["extra_payloads"]["audits/interactive_preview.html"].decode("utf-8"))
            self.assertIsNotNone(data_ok["pareto"])

            # 2) Pre-existing source XLSX already has Pareto_Front; canonical red gate strips it & blocks JSON/MD/HTML/Excel
            src_xlsx = ws / "Results" / "preexisting.xlsx"
            inject_preconstruction_sheets_into_xlsx(src_xlsx, pareto_opt=pareto)
            self.assertIn("Pareto_Front", _xlsx_sheet_names_stdlib(src_xlsx.read_bytes()))

            pack_red = prepare_delivery_audit_pack(
                dummy_store,
                {"working_project": "Demo.PRJ", "status": "completed", "verification_gate": red_gate, "artifacts": {}},
                audits_cfg={"tables": tables, "pareto_opt": pareto, "tx_thermal": tx_ok, "include_dxf": False},
                excel_source_path=src_xlsx,
                output_name="delivery_red.zip",
                dry_run=False,
            )
            self.assertTrue(pack_red["gate_blocked"])
            self.assertTrue(pack_red["review_required"])
            # HTML preview suppressed
            data_red = _extract_embedded_data(pack_red["extra_payloads"]["audits/interactive_preview.html"].decode("utf-8"))
            self.assertTrue(data_red["gate_blocked"])
            self.assertIsNone(data_red["pareto"])
            # JSON & Markdown suppressed (zero champion IRR/LCOE/NPV)
            summary_json = json.loads(pack_red["extra_payloads"]["audits/audit_summary.json"].decode("utf-8"))
            self.assertEqual(summary_json["pareto_opt"]["status"], "suppressed_by_verification_gate")
            self.assertEqual(summary_json["pareto_opt"]["pareto_front"], [])
            self.assertEqual(summary_json["pareto_opt"]["champions"], {})
            self.assertIn("suppressed by verification gate", pack_red["markdown_section"])
            self.assertNotIn("min LCOE=", pack_red["markdown_section"])
            # Excel stripped of Pareto_Front even though source workbook had it
            red_sheets = _xlsx_sheet_names_stdlib(pack_red["extra_payloads"]["audits/preconstruction_audits.xlsx"])
            self.assertNotIn("Pareto_Front", red_sheets)
            self.assertIn("SCADA_TX_Audit", red_sheets)

    def test_excel_formula_injection_blocked_and_malformed_precomputed_rejected(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pvsyst_v042_sec_") as td:
            ws = Path(td)
            xlsx_p = ws / "formula_test.xlsx"
            inject_preconstruction_sheets_into_xlsx(
                xlsx_p,
                pareto_opt={
                    "pareto_front": [{
                        "candidate_index": 0, "architecture": "=1+1", "gcr": 0.4, "dc_ac_ratio": 1.25,
                        "bess_kwh": 0.0, "y1_export_mwh": 1000.0, "lcoe": 0.05, "irr_pct": 12.0, "npv": 100000.0,
                    }]
                },
            )
            xml_text = _xlsx_all_sheet_xml_text(xlsx_p.read_bytes())
            self.assertNotIn("<f>1+1</f>", xml_text)
            self.assertIn(">\x3d1+1</t>", xml_text)
            self.assertIn('t="inlineStr"', xml_text)

            dummy_store = type("Store", (), {"workspace": ws})()
            with self.assertRaises(ValueError):
                prepare_delivery_audit_pack(
                    dummy_store,
                    {"working_project": "Demo.PRJ", "status": "completed", "artifacts": {}},
                    audits_cfg={
                        "hydrology": {
                            "backend": "rust_hydro", "scs_cn_runoff_mm": 50.0,
                            "drainage_polyline_count": 1, "high_risk_asset_count": 0,
                            "drainage_polylines": {"bad": "object"},
                        },
                    },
                    dry_run=True,
                )

    def test_staged_report_preview_forwards_analytics_payloads(self) -> None:
        pareto = self._sample_pareto()
        scada, tx = self._sample_om()
        with tempfile.TemporaryDirectory(prefix="pvsyst_v042_stage_") as td:
            doc, meta = render_report_preview_html_staged(
                preview_path=Path(td) / "staged.html",
                workspace=None, title="Staged Report",
                layout_preview={"tables": self._sample_tables()},
                primary_csv_paths=None, primary_csv_weights=None,
                pareto_opt=pareto, scada_diag=scada, tx_thermal=tx,
                language="en", gate_blocked=False,
            )
            assert doc is not None
            self.assertTrue(meta["has_interactive_3d_preview"])
            data = _extract_embedded_data(doc)
            self.assertIsNotNone(data["pareto"])
            self.assertIsNotNone(data["om"]["scada"])
            self.assertIsNotNone(data["om"]["tx"])

    def test_normalize_site_overlays_empty_returns_none(self) -> None:
        self.assertIsNone(normalize_site_overlays(None))
        self.assertIsNone(normalize_site_overlays({}))

    def test_r2_regressions_schema_merge_budget_collision_and_filename_token(self) -> None:
        from openpyxl import load_workbook
        from pvsyst_auto.api.schemas_economics import FeasibilityReportConfig

        # 1) FeasibilityReportConfig accepts interactive_3d_name under extra='forbid'
        cfg = FeasibilityReportConfig(interactive_3d_name="feas_prev.html")
        self.assertEqual(cfg.interactive_3d_name, "feas_prev.html")

        # 2) Shared-sheet merge preserves prior domain rows while keeping literal cell encoding
        scada, tx = self._sample_om()
        with tempfile.TemporaryDirectory(prefix="pvsyst_v042_r2_") as td:
            ws = Path(td)
            (ws / "Results").mkdir(parents=True, exist_ok=True)
            xlsx_p = ws / "merge_test.xlsx"
            inject_preconstruction_sheets_into_xlsx(xlsx_p, scada_diag=scada)
            inject_preconstruction_sheets_into_xlsx(xlsx_p, tx_thermal=tx)
            wb = load_workbook(xlsx_p, read_only=True)
            try:
                rows = list(wb["SCADA_TX_Audit"].iter_rows(values_only=True))
                domains = {r[0] for r in rows[1:] if r}
                self.assertIn("IEC 61724-1 SCADA", domains)
                self.assertIn("IEC 60076-7 TX", domains)
            finally:
                wb.close()

            # 3) Delivery preview_html_name collision rejected at preflight without mutating file
            prior = ws / "Results" / "prior.html"
            prior.write_text("ORIGINAL", encoding="utf-8")
            dummy_store = type("Store", (), {"workspace": ws})()
            with self.assertRaises(ValueError):
                prepare_delivery_audit_pack(
                    dummy_store,
                    {"working_project": "Demo.PRJ", "status": "completed", "artifacts": {}},
                    audits_cfg={"tx_thermal": tx, "preview_html_name": "prior.html"},
                    protected_paths={prior},
                    dry_run=False,
                )
            self.assertEqual(prior.read_text(encoding="utf-8"), "ORIGINAL")

            # 4) Filename containing __PVSYST_APP_VERSION__ token does not break bridge JS
            tok_p = ws / "Results" / "__PVSYST_APP_VERSION__.html"
            generate_interactive_preview_html(output_path=tok_p, title="Token Filename")
            tok_html = tok_p.read_text(encoding="utf-8")
            self.assertIn('freshName !== "__PVSYST_APP_VERSION__.html"', tok_html)
            self.assertIn(f'version: "{package_app_version()}"', tok_html)

        # 5) Exhausted overlay vertex budget accurately reports dropped fence vertices
        full_lines = [[[float(i), float(j)] for j in range(500)] for i in range(24)]
        ov_ex = normalize_site_overlays({
            "hydrology": {"drainage_polylines": full_lines},
            "civil_roads": {"fence_polygon": [[0.0, 0.0], [10.0, 0.0], [10.0, 10.0], [0.0, 10.0]]},
        })
        assert ov_ex is not None
        self.assertTrue(ov_ex["truncated"])
        self.assertGreaterEqual(ov_ex["dropped_vertices"], 4)
        self.assertEqual(ov_ex["fence"], [])


if __name__ == "__main__":
    unittest.main()
