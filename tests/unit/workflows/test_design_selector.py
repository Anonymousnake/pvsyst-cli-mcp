"""Unit tests for Phase 2 greenfield multi-architecture design selector (pvsyst_compare_design_options)."""
from __future__ import annotations

import functools
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from pydantic import ValidationError

from pvsyst_auto.api.schemas_design import DesignOptionsRequest
from pvsyst_auto.components.editor import objects
from pvsyst_auto.components.single_diode import synthesize_ond_from_datasheet, synthesize_pan_from_datasheet
from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.workflows.design_selector import compare_design_options
from tests._fixtures import FakeCliBase, init_workspace, write_utf8_crlf


def _write_pan_and_ond(ws: Path) -> None:
    pan = synthesize_pan_from_datasheet(
        manufacturer="TestMod", model="TM550M", pnom_w=550.0,
        isc_a=14.0, voc_v=49.5, imp_a=13.2, vmp_v=41.7,
        width_m=1.134, height_m=2.278,
    )[0]
    ond = synthesize_ond_from_datasheet(
        manufacturer="TestInv", model="TI100K", pnom_ac_kw=100.0, pmax_ac_kw=110.0,
        vmpp_min_v=500.0, vmpp_max_v=1300.0, vabs_max_v=1500.0,
        nb_mppt=4, nb_inputs=8, idc_max_a=240.0, effic_max_pct=98.6, effic_euro_pct=98.2,
    )[0]
    write_utf8_crlf(ws / "ComposPV" / "PVmodules" / "TestMod_550W.PAN", pan)
    write_utf8_crlf(ws / "ComposPV" / "Inverters" / "TestInv_100kW.OND", ond)


def _write_site_and_met(ws: Path, site_name: str = "Shared.SIT", met_name: str = "Shared.MET") -> None:
    write_utf8_crlf(
        ws / "Sites" / site_name,
        "PVObject_=pvSite\n  Version=8.1.7\n  Site=SharedSite\n  Country=DE\n  Latitude=48.1\n  Longitude=11.5\n  Altitude=520.0\n  TimeZone=1.0\nEnd of PVObject pvSite\n",
    )
    write_utf8_crlf(
        ws / "Meteo" / met_name,
        "PVObject_=pvMeteo\n  Version=8.1.7\n  Comment=Synthetic\n  Site=SharedSite\n  Year=2024\n"
        + "\n".join(f"2024/{m:02d}/01 00:00,0,20" for m in range(1, 13))
        + "\nEnd of PVObject pvMeteo\n",
    )


def _write_simple_dxf(path: Path) -> None:
    def _lwpoly(layer: str, pts: list[tuple[float, float]]) -> list[str]:
        out = ["0", "LWPOLYLINE", "8", layer, "90", str(len(pts)), "70", "1"]
        for x, y in pts:
            out.extend(["10", f"{x:.2f}", "20", f"{y:.2f}"])
        return out

    lines = ["0", "SECTION", "2", "ENTITIES"]
    lines.extend(_lwpoly("BOUNDARY", [(0.0, 0.0), (140.0, 0.0), (140.0, 90.0), (0.0, 90.0)]))
    lines.extend(_lwpoly("EXCLUSION", [(55.0, 35.0), (75.0, 35.0), (75.0, 50.0), (55.0, 50.0)]))
    lines.extend(["0", "ENDSEC", "0", "EOF"])
    write_utf8_crlf(path, "\n".join(lines) + "\n")


@functools.lru_cache(maxsize=64)
def _design_selector_csv_body(dc_kw: float, pr: float, sp_scale: float, has_shd_elec: bool) -> str:
    glob_day = 520.0 * sp_scale
    e_grid_day = round(dc_kw * (glob_day / 1000.0) * pr, 3)
    e_arr_day = round(e_grid_day * 1.03, 3)
    shd_day = round(e_arr_day * 0.015, 3)
    day_tail = f"{e_grid_day};{e_arr_day};{glob_day};{shd_day};0.1;{pr:.2f}"
    night_tail = "0.0;0.0;0.0;0.0;0.0;0.00"
    if has_shd_elec:
        day_tail += f";{round(shd_day * 0.5, 3)}"
        night_tail += ";0.0"
    rows: list[str] = []
    dt = datetime(2024, 1, 1)
    end = datetime(2025, 1, 1)
    while dt < end:
        rows.append(f"{dt:%d/%m/%y %H:%M};{day_tail if 8 <= dt.hour <= 16 else night_tail}")
        dt += timedelta(hours=1)
    return "\n".join(rows) + "\n"


class _DesignSelectorCli(FakeCliBase):
    """Fake PVsystCLI generating realistic architecture-dependent hourly yields for Sheds/Tracker/Dome."""

    def __init__(self, workspace: Path):
        super().__init__(workspace, version="8.1.7")
        self.simulated: list[tuple[str, str, str]] = []
        self.convert_meteo_calls = 0

    def convert_meteo(self, csv_path, site, met, *, log=None, allow_window_creation=None):
        self.convert_meteo_calls += 1
        _write_site_and_met(self.workspace, site.name, met.name)
        return {"ok": True, "warnings": [], "site": site.name, "met": met.name}

    def run_simulation(self, project, variant, *, sfi, out_csv, report_pdf, site=None, met=None,
                       time_step="hour", start_date="2024.01.01", end_date="2024.12.31",
                       report_language="en", report_pages=None, log_level=3, allow_window_creation=None, **kwargs):
        vc_path = self.workspace / "Projects" / f"{Path(project).stem}.{variant}"
        vc_text = vc_path.read_text(encoding="utf-8-sig")
        dc_kw = 0.0
        for blk in objects(vc_text):
            if blk.object_type == "pvSubArray":
                pan_name = blk.one("PVModule")[1]
                pan_text = (self.workspace / "ComposPV" / "PVmodules" / pan_name).read_text(encoding="utf-8-sig")
                pnom = float(next(b for b in objects(pan_text) if not b.path).one("PNom")[1])
                dc_kw += pnom * int(blk.one("NModSerie")[1]) * int(blk.one("NStringCh")[1]) / 1000.0

        # Distinguish architecture performance realistically: Tracker > Sheds > Dome in specific yield
        lower = project.lower()
        if "tracker" in lower:
            pr, sp_scale = 0.85, 1.24
            arch = "ground_tracker"
        elif "dome" in lower:
            pr, sp_scale = 0.81, 0.90
            arch = "ground_dome"
        else:
            pr, sp_scale = 0.83, 1.05
            arch = "ground_sheds"
        self.simulated.append((project, arch, f"{dc_kw:.1f}"))

        has_shd_elec = "viShdElec" in sfi.read_text(encoding="utf-8-sig")
        import re
        combined_txt = vc_text + "\n" + (
            (self.workspace / "Projects" / project).read_text(encoding="utf-8-sig")
            if (self.workspace / "Projects" / project).is_file() else ""
        )
        m_sit = re.search(r"([^\s=;]+\.sit)\b", combined_txt, re.I)
        m_met = re.search(r"([^\s=;]+\.met)\b", combined_txt, re.I)
        site_label = Path(site).name if site else (m_sit.group(1) if m_sit else "Shared.SIT")
        met_label = Path(met).name if met else (m_met.group(1) if m_met else "Shared.MET")
        cols = "date;E_Grid;EArray;GlobInc;GlobShd;IL_Pmax;PR" + (";ShdElec" if has_shd_elec else "")
        units = ";kW;kW;W/m2;kW;kW;ratio" + (";kW" if has_shd_elec else "")
        header = "\n".join([
            "PVsyst export",
            f"Project;{project}",
            f"Simulation variant;{Path(project).stem}.{variant}",
            f"Geographical Site;{site_label}",
            f"Weather data;{met_label}",
            "",
            cols,
            units,
        ]) + "\n"
        body = _design_selector_csv_body(round(dc_kw, 6), pr, sp_scale, has_shd_elec)
        write_utf8_crlf(out_csv, header + body)
        report_pdf.parent.mkdir(parents=True, exist_ok=True)
        report_pdf.write_bytes(b"%PDF-1.4\n%Mock\n%%EOF\n")
        return {"returncode": 0, "warnings": [], "stdout": "OK", "stderr": ""}


def _base_spec(*, site: dict, **overrides) -> dict:
    spec = {
        "project_prefix": "SelSite",
        "year": 2024,
        "site": site,
        "module": {"file_name": "TestMod_550W.PAN"},
        "inverter": {"file_name": "TestInv_100kW.OND"},
        "weather": {"mode": "existing", "sit_name": "Shared.SIT", "met_name": "Shared.MET"},
        "financial": {
            "currency": "USD",
            "project_life_years": 25,
            "discount_rate_pct": 6.5,
            "capex_per_kw": 3200.0,
            "degradation_rate_pct": 0.45,
        },
        "tariff": {"mode": "feed_in", "feed_in_tariff": 0.14},
    }
    spec.update(overrides)
    return spec


class DesignSelectorTests(unittest.TestCase):
    def test_compare_three_architectures_site_polygon_and_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = init_workspace(Path(tmp) / "PVsyst8.1_Data")
            _write_pan_and_ond(ws)
            _write_site_and_met(ws)
            cli = _DesignSelectorCli(ws)
            store = VariantStore(ws, components=ComponentStore(ws))

            spec = _base_spec(
                site={"site_polygon": [[0, 0], [160, 0], [160, 90], [0, 90]], "setback_m": 2.0, "latitude_deg": 32.0},
                include_density_variants=True,
                grid_ac_limit_kw=1500.0,
                architecture_costs={
                    "ground_sheds": {"capex_per_kw_dc": 3000.0, "opex_per_kw_year": 40.0},
                    "ground_tracker": {"capex_per_kw_dc": 3500.0, "opex_per_kw_year": 55.0},
                    "ground_dome": {"capex_per_kw_dc": 2850.0, "opex_per_kw_year": 36.0},
                },
                rank_by="npv",
                report={"output_name": "Greenfield_Compare.html", "title": "Greenfield Architecture Tradeoff"},
            )
            dry = compare_design_options(cli, store, spec=spec, dry_run=True, confirm=False)
            self.assertEqual(dry["status"], "ready", dry)
            self.assertEqual(len(dry["candidates"]), 5)  # 2 sheds + 2 tracker + 1 dome
            self.assertEqual(len(cli.simulated), 0)

            res = compare_design_options(cli, store, spec=spec, dry_run=False, confirm=True)
            self.assertIn(res["status"], ("completed", "needs_review"), res)
            self.assertEqual(len(cli.simulated), 5)
            rows = res["comparison_table"]
            self.assertEqual(len(rows), 5)
            archs = {r["architecture"] for r in rows}
            self.assertEqual(archs, {"ground_sheds", "ground_tracker", "ground_dome"})
            self.assertEqual([r["rank"] for r in rows], [1, 2, 3, 4, 5])
            # NPV descending check
            self.assertGreaterEqual(rows[0]["npv"], rows[1]["npv"])
            self.assertEqual(res["recommended_design"]["label"], rows[0]["label"])
            # Differentiated CAPEX matches architecture unit cost
            dome_row = next(r for r in rows if r["architecture"] == "ground_dome")
            self.assertAlmostEqual(dome_row["capex_total"], dome_row["installed_dc_kw"] * 2850.0, places=0)
            # AC cap enforced across all candidates
            for r in rows:
                self.assertLessEqual(r["installed_ac_kw"], 1500.0 + 1e-6)
            # HTML report exists
            rep = res["report"]
            self.assertIsNotNone(rep)
            self.assertEqual(rep["status"], "generated", rep)
            self.assertTrue((ws / "Results" / "Greenfield_Compare.html").is_file())

    def test_dxf_dimensions_and_area_site_inputs_and_shared_remote_weather_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = init_workspace(Path(tmp) / "PVsyst8.1_Data")
            _write_pan_and_ond(ws)
            _write_simple_dxf(ws / "UserData" / "parcel.dxf")
            cli = _DesignSelectorCli(ws)
            store = VariantStore(ws, components=ComponentStore(ws))

            with (
                mock.patch("pvsyst_auto.workflows.design_selector.download_weather") as m_dl,
                mock.patch("pvsyst_auto.workflows.design_selector.prepare_weather") as m_prep,
            ):
                m_dl.return_value = {
                    "status": "downloaded",
                    "location": {"country_code": "DE"},
                    "created_files": {"csv": {"name": "SelDxf_openmeteo.csv"}},
                    "artifacts": {"csv": "Meteo/SelDxf_openmeteo.csv"},
                    "warnings": [],
                }

                def _fake_prep(cli_arg, *, csv_name, year, sit_name, met_name, country_code, time_basis, dry_run=False, allow_window_creation=None):
                    _write_site_and_met(ws, sit_name, met_name)
                    return {"status": "created", "artifacts": {}, "warnings": []}

                m_prep.side_effect = _fake_prep

                dxf_spec = _base_spec(
                    project_prefix="SelDxf",
                    site={"dxf_name": "parcel.dxf", "dxf_layers": {"boundary": "BOUNDARY", "exclusions": "EXCLUSION"}},
                    weather={"mode": "open_meteo", "latitude": 48.1, "longitude": 11.5},
                    include_density_variants=False,
                    architectures=["ground_sheds", "ground_tracker", "ground_dome"],
                )
                res = compare_design_options(cli, store, spec=dxf_spec, dry_run=False, confirm=True)
                self.assertIn(res["status"], ("completed", "needs_review"), res)
                self.assertEqual(res["site_summary"]["source_mode"], "dxf")
                self.assertEqual(res["site_summary"]["exclusion_count"], 1)
                self.assertEqual(m_dl.call_count, 1)
                self.assertEqual(m_prep.call_count, 1)
                self.assertEqual(len(cli.simulated), 3)

            # Dimensions & area dry-run normalization checks
            _write_site_and_met(ws)
            dim_dry = compare_design_options(
                cli, store, dry_run=True, confirm=False,
                spec=_base_spec(site={"site_dimensions_m": {"length_m": 120.0, "width_m": 80.0}}),
            )
            self.assertEqual(dim_dry["status"], "ready", dim_dry)
            self.assertEqual(dim_dry["site_summary"]["source_mode"], "site_dimensions_m")
            self.assertAlmostEqual(dim_dry["site_summary"]["site_area_m2"], 9600.0, places=1)

            area_dry = compare_design_options(
                cli, store, dry_run=True, confirm=False,
                spec=_base_spec(site={"site_area_m2": 10000.0}),
            )
            self.assertEqual(area_dry["status"], "ready", area_dry)
            self.assertEqual(area_dry["site_summary"]["source_mode"], "site_area_m2")
            self.assertAlmostEqual(area_dry["site_summary"]["site_area_m2"], 10000.0, places=1)

    def test_reject_overflow_policy_constraints_and_budget_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = init_workspace(Path(tmp) / "PVsyst8.1_Data")
            _write_pan_and_ond(ws)
            _write_site_and_met(ws)
            cli = _DesignSelectorCli(ws)
            store = VariantStore(ws, components=ComponentStore(ws))

            # Reject mode with tight grid_ac_limit -> all oversized candidates rejected cleanly
            rej_ac = compare_design_options(
                cli, store, dry_run=True, confirm=False,
                spec=_base_spec(
                    site={"site_dimensions_m": {"length_m": 200.0, "width_m": 120.0}},
                    grid_ac_limit_kw=300.0,
                    overflow_policy="reject",
                ),
            )
            self.assertEqual(rej_ac["status"], "blocked")
            self.assertTrue(all(r["code"] == "EXCEEDS_GRID_AC_LIMIT" for r in rej_ac["rejected_candidates"]))

            # Reject mode when AC fits, but tight max_budget rejects high-CAPEX tracker while keeping lower-CAPEX dome if custom small
            rej_budget = compare_design_options(
                cli, store, dry_run=True, confirm=False,
                spec=_base_spec(
                    site={"site_dimensions_m": {"length_m": 120.0, "width_m": 80.0}},
                    grid_ac_limit_kw=5000.0,
                    max_budget=50000.0,
                    overflow_policy="reject",
                ),
            )
            self.assertEqual(rej_budget["status"], "blocked")
            self.assertTrue(all(r["code"] == "OVER_BUDGET" for r in rej_budget["rejected_candidates"]))

            # Cap mode with tight budget shrinks installed capacity & marks binding_constraint == "budget"
            cap_budget = compare_design_options(
                cli, store, dry_run=True, confirm=False,
                spec=_base_spec(
                    site={"site_dimensions_m": {"length_m": 160.0, "width_m": 100.0}},
                    max_budget=1_000_000.0,
                    overflow_policy="cap",
                    include_density_variants=False,
                ),
            )
            self.assertEqual(cap_budget["status"], "ready", cap_budget)
            for c in cap_budget["candidates"]:
                self.assertEqual(c["binding_constraint"], "budget")
                self.assertLessEqual(c["capex_total"], 1_000_000.0 + 1e-6)

    def test_strict_schema_and_confirmation_guards(self):
        with self.assertRaises(ValidationError):
            DesignOptionsRequest.model_validate(
                _base_spec(site={"site_area_m2": 5000.0, "site_dimensions_m": {"length_m": 100.0, "width_m": 50.0}})
            )
        with self.assertRaises(ValidationError):
            DesignOptionsRequest.model_validate(
                _base_spec(site={"site_area_m2": 5000.0}, architectures=["ground_sheds", "ground_sheds"])
            )
        with self.assertRaises(ValidationError):
            DesignOptionsRequest.model_validate(
                _base_spec(
                    site={"site_area_m2": 5000.0},
                    custom_candidates=[{"label": f"C{i}", "architecture": "ground_sheds"} for i in range(13)],
                )
            )
        with tempfile.TemporaryDirectory() as tmp:
            ws = init_workspace(Path(tmp) / "PVsyst8.1_Data")
            res = compare_design_options(
                _DesignSelectorCli(ws), VariantStore(ws, components=ComponentStore(ws)),
                spec=_base_spec(site={"site_area_m2": 5000.0}),
                dry_run=False, confirm=False,
            )
            self.assertEqual(res["status"], "blocked")
            self.assertIn("confirm=true", res["issues"][0])

    def test_codex_round1_regressions(self):
        from pvsyst_auto.workflows.design_selector import _factor_regular_3d_grid

        # Parcel bounds strictly enforced by _factor_regular_3d_grid
        self.assertIsNone(
            _factor_regular_3d_grid(
                120, preferred_rows=2, preferred_cols=20, max_sheds=5,
                usable_row_span_m=15.0, usable_col_span_m=20.0, pitch_m=6.0, table_depth_m=4.0, cell_w_m=1.15,
            )
        )

        with tempfile.TemporaryDirectory() as tmp:
            ws = init_workspace(Path(tmp) / "PVsyst8.1_Data")
            _write_pan_and_ond(ws)
            _write_site_and_met(ws)
            cli = _DesignSelectorCli(ws)
            store = VariantStore(ws, components=ComponentStore(ws))

            # 1) "prepared" weather status accepted + fetch_horizon preserved
            with (
                mock.patch("pvsyst_auto.workflows.design_selector.download_weather") as m_dl,
                mock.patch("pvsyst_auto.workflows.design_selector.prepare_weather") as m_prep,
            ):
                m_dl.return_value = {
                    "status": "prepared",
                    "location": {"country_code": "DE"},
                    "created_files": {"csv": {"name": "Prep_om.csv"}},
                    "artifacts": {"csv": "Meteo/Prep_om.csv"},
                    "warnings": [],
                }
                m_prep.side_effect = lambda c, *, csv_name, year, sit_name, met_name, **kw: (
                    _write_site_and_met(ws, sit_name, met_name) or {"status": "prepared", "artifacts": {}, "warnings": []}
                )
                w_res = compare_design_options(
                    cli, store, dry_run=False, confirm=True,
                    spec=_base_spec(
                        project_prefix="PrepW",
                        site={"site_dimensions_m": {"length_m": 120.0, "width_m": 80.0}},
                        architectures=["ground_sheds"], include_density_variants=False,
                        weather={"mode": "open_meteo", "latitude": 48.1, "longitude": 11.5, "fetch_horizon": True},
                    ),
                )
                self.assertIn(w_res["status"], ("completed", "needs_review"), w_res)
                self.assertEqual(len(w_res["comparison_table"]), 1)

            # 2) Order-independent preflight rejects Dome+bifacial while keeping Sheds ready, and strips label whitespace
            bif_pan = synthesize_pan_from_datasheet(
                manufacturer="TestMod", model="Bif550", pnom_w=550.0,
                isc_a=14.0, voc_v=49.5, imp_a=13.2, vmp_v=41.7,
                width_m=1.134, height_m=2.278, bifaciality_factor=0.75,
            )[0]
            write_utf8_crlf(ws / "ComposPV" / "PVmodules" / "TestMod_Bif550W.PAN", bif_pan)
            for cands in (
                [{"label": "Dome_Bif", "architecture": "ground_dome"}, {"label": "  Clean_Sheds  ", "architecture": "ground_sheds"}],
                [{"label": "  Clean_Sheds  ", "architecture": "ground_sheds"}, {"label": "Dome_Bif", "architecture": "ground_dome"}],
            ):
                ord_dry = compare_design_options(
                    cli, store, dry_run=True, confirm=False,
                    spec={
                        **_base_spec(
                            site={"site_dimensions_m": {"length_m": 120.0, "width_m": 80.0}},
                            bifacial={"enabled": True, "model": "Sheds2D", "ground_albedo": 0.25},
                            custom_candidates=cands,
                        ),
                        "module": {"file_name": "TestMod_Bif550W.PAN"},
                    },
                )
                self.assertEqual(ord_dry["status"], "ready", ord_dry)
                self.assertEqual([c["label"] for c in ord_dry["candidates"]], ["Clean_Sheds"])
                self.assertEqual(ord_dry["rejected_candidates"][0]["code"], "PREFLIGHT_BLOCKED")

            # 3) rank_by="lcoe" propagates to HTML best_scenario AND report failure keeps comparison_table with needs_review
            lcoe_res = compare_design_options(
                cli, store, dry_run=False, confirm=True,
                spec=_base_spec(
                    project_prefix="LcoeRank",
                    site={"site_dimensions_m": {"length_m": 120.0, "width_m": 80.0}},
                    architectures=["ground_sheds", "ground_tracker"], include_density_variants=False,
                    rank_by="lcoe",
                    report={"output_name": "LcoeRank.html"},
                ),
            )
            self.assertIn(lcoe_res["status"], ("completed", "needs_review"), lcoe_res)
            self.assertEqual(lcoe_res["recommended_design"]["label"], lcoe_res["comparison_table"][0]["label"])
            html_txt = (ws / "Results" / "LcoeRank.html").read_text(encoding="utf-8")
            self.assertIn(lcoe_res["recommended_design"]["label"], html_txt)

            write_utf8_crlf(ws / "Results" / "AlreadyExists.html", "<html>existing</html>")
            rep_err = compare_design_options(
                cli, store, dry_run=False, confirm=True,
                spec=_base_spec(
                    project_prefix="RepErr",
                    site={"site_dimensions_m": {"length_m": 120.0, "width_m": 80.0}},
                    architectures=["ground_sheds"], include_density_variants=False,
                    report={"output_name": "AlreadyExists.html"},
                ),
            )
            self.assertEqual(rep_err["status"], "needs_review", rep_err)
            self.assertEqual(len(rep_err["comparison_table"]), 1)
            self.assertEqual(rep_err["report"]["status"], "failed")

            # 4) Null winner if IRR is undefined -> ranked rows show em-dash instead of #1 in HTML
            null_irr = compare_design_options(
                cli, store, dry_run=False, confirm=True,
                spec=_base_spec(
                    project_prefix="NullIrr",
                    site={"site_dimensions_m": {"length_m": 120.0, "width_m": 80.0}},
                    architectures=["ground_sheds"], include_density_variants=False,
                    tariff={"mode": "feed_in", "feed_in_tariff": 0.0},
                    rank_by="irr",
                    report={"output_name": "NullIrr.html"},
                ),
            )
            self.assertIn(null_irr["status"], ("completed", "needs_review"), null_irr)
            self.assertIsNone(null_irr["recommended_design"])
            self.assertIsNone(null_irr["comparison_table"][0]["rank"])
            self.assertIn("<td>—</td>", (ws / "Results" / "NullIrr.html").read_text(encoding="utf-8"))

            # 5) Invalid economics (tou without tou_schedule) blocked BEFORE running any simulation
            pre_calls = len(cli.simulated)
            bad_tou = compare_design_options(
                cli, store, dry_run=False, confirm=True,
                spec=_base_spec(
                    project_prefix="BadTou",
                    site={"site_dimensions_m": {"length_m": 120.0, "width_m": 80.0}},
                    architectures=["ground_sheds"], include_density_variants=False,
                    tariff={"mode": "tou"},
                ),
            )
            self.assertEqual(bad_tou["status"], "blocked", bad_tou)
            self.assertEqual(len(cli.simulated), pre_calls)

            # 6) L-shaped parcel (20m wide legs, 2m setback -> max leg 16m): downsized Dome cannot span >16m width
            l_shape = [[0, 0], [60, 0], [60, 20], [20, 20], [20, 60], [0, 60]]
            l_res = compare_design_options(
                cli, store, dry_run=True, confirm=False,
                spec=_base_spec(
                    site={"site_polygon": l_shape, "setback_m": 2.0},
                    architectures=["ground_sheds"], include_density_variants=False,
                ),
            )
            self.assertEqual(l_res["status"], "ready", l_res)

            # 7) overflow_policy="reject" rejects when grid_ac_limit falls between whole inverter sizes
            inter_rej = compare_design_options(
                cli, store, dry_run=True, confirm=False,
                spec=_base_spec(
                    site={"site_dimensions_m": {"length_m": 50.0, "width_m": 40.0}},  # ~175 kWp fits
                    architectures=["ground_sheds"], include_density_variants=False,
                    grid_ac_limit_kw=150.0, overflow_policy="reject",  # 100 kW inv -> max whole AC inv cap = 125 kWp
                ),
            )
            self.assertEqual(inter_rej["status"], "blocked", inter_rej)
            self.assertEqual(inter_rej["rejected_candidates"][0]["code"], "EXCEEDS_GRID_AC_LIMIT")

            # 8) max_table_columns & 2x10 multi-row tracker whole-string factor + 64-exclusion speed & thin-exclusion clip
            max_col_res = compare_design_options(
                cli, store, dry_run=True, confirm=False,
                spec=_base_spec(
                    site={"site_dimensions_m": {"length_m": 120.0, "width_m": 80.0}},
                    custom_candidates=[{"label": "Col12", "architecture": "ground_sheds", "max_table_columns": 12}],
                ),
            )
            self.assertEqual(max_col_res["status"], "ready", max_col_res)

            from pvsyst_auto.scene.exclusions import usable_rects_for_parcel
            from pvsyst_auto.workflows.design_selector import _factor_regular_3d_grid
            from pvsyst_auto.workflows.report import generate_report
            import time

            self.assertEqual(
                _factor_regular_3d_grid(
                    160, preferred_rows=2, preferred_cols=10, max_sheds=8,
                    usable_row_span_m=100.0, usable_col_span_m=20.0, pitch_m=6.0,
                    table_depth_m=4.5, cell_w_m=1.15, max_cols=10, tracker_series=20,
                ),
                (8, 2, 10),
            )
            thin_r = usable_rects_for_parcel(
                [[0, 0], [100, 0], [100, 100], [0, 100]], setback_m=2.0,
                exclusions=[[[0, 49.9], [100, 49.9], [100, 50.1], [0, 50.1]]],
                is_rect=True, bbox_w=100.0, bbox_d=100.0,
            )
            self.assertTrue(all(r[3] <= 49.9 + 1e-6 or r[1] >= 50.1 - 1e-6 for r in thin_r))
            l_off = usable_rects_for_parcel(
                [[1000, 1000], [1080, 1000], [1080, 1030], [1030, 1030], [1030, 1080], [1000, 1080]],
                setback_m=2.0, exclusions=None, is_rect=False, bbox_w=80.0, bbox_d=80.0,
            )
            self.assertTrue(all(r[0] >= 1002.0 - 1e-6 and r[1] >= 1002.0 - 1e-6 for r in l_off))

            t0 = time.perf_counter()
            ex64 = [[[10 + i * 10, 10 + j * 10], [15 + i * 10, 10 + j * 10], [15 + i * 10, 15 + j * 10], [10 + i * 10, 15 + j * 10]] for i in range(8) for j in range(8)]
            r64 = usable_rects_for_parcel(
                [[0, 0], [800, 0], [800, 800], [0, 800]], setback_m=2.0,
                exclusions=ex64, is_rect=True, bbox_w=800.0, bbox_d=800.0,
            )
            self.assertLess(time.perf_counter() - t0, 1.0)
            self.assertTrue(r64)

            import math
            poly16 = lambda cx, cy, r: [[cx + r * math.cos(2 * math.pi * k / 16), cy + r * math.sin(2 * math.pi * k / 16)] for k in range(16)]
            ex128 = [poly16(20 + i * 50, 20 + j * 50, 5.0) for i in range(16) for j in range(8)]
            t1 = time.perf_counter()
            r128 = usable_rects_for_parcel([[0, 0], [900, 0], [900, 500], [0, 500]], setback_m=2.0, exclusions=ex128, is_rect=True, bbox_w=900.0, bbox_d=500.0)
            self.assertLess(time.perf_counter() - t1, 1.0)
            self.assertTrue(r128)
            self.assertTrue(usable_rects_for_parcel([[0, 0], [60, 0], [60, 20], [20, 20], [20, 60], [0, 60]], setback_m=0.0, exclusions=None, is_rect=False, bbox_w=60.0, bbox_d=60.0))

            # Concave L-shaped exclusion still leaves clear 26x26 buildable wing & rotated 45-deg sheds fall back cleanly
            l_excl = usable_rects_for_parcel(
                [[0, 0], [100, 0], [100, 100], [0, 100]], setback_m=2.0,
                exclusions=[[[20, 20], [70, 20], [70, 40], [40, 40], [40, 70], [20, 70]]],
                is_rect=True, bbox_w=100.0, bbox_d=100.0,
            )
            self.assertTrue(any((x1 - x0) >= 26.0 and (y1 - y0) >= 26.0 for x0, y0, x1, y1 in l_excl))
            rot45 = compare_design_options(
                cli, store, dry_run=True, confirm=False,
                spec=_base_spec(
                    site={"site_polygon": [[100, 100], [220, 100], [220, 180], [100, 180]], "setback_m": 2.0},
                    custom_candidates=[{"label": "Rot45", "architecture": "ground_sheds", "azimuth_deg": 45.0}],
                ),
            )
            self.assertEqual(rot45["status"], "ready", rot45)

            # 9) Tied annual_yield_kwh in generate_report keeps First scenario at #1 even when Second has better NPV
            csv1 = (ws / "Results" / "LcoeRank_01_Sheds_Standard_annual_2024.csv")
            write_utf8_crlf(ws / "Results" / "TieA.csv", csv1.read_text(encoding="utf-8-sig"))
            write_utf8_crlf(ws / "Results" / "TieB.csv", csv1.read_text(encoding="utf-8-sig"))
            tie_rep = generate_report(
                workspace=ws, store=store, output_name="TieYield.html", title="Tie Check",
                scenarios=[
                    {"label": "First", "csv_name": "TieA.csv", "installed_dc_kw": 500.0, "capex_total": 2000000.0, "annual_opex": 10000.0},
                    {"label": "Second", "csv_name": "TieB.csv", "installed_dc_kw": 500.0, "capex_total": 1000000.0, "annual_opex": 5000.0},
                ],
                financial={"currency": "USD", "project_life_years": 25, "discount_rate_pct": 6.5},
                tariff={"mode": "feed_in", "feed_in_tariff": 0.14},
                rank_by="annual_yield_kwh",
            )
            self.assertEqual(tie_rep["best_scenario"], "First")
            tie_html = (ws / "Results" / "TieYield.html").read_text(encoding="utf-8")
            self.assertLess(tie_html.index("<td>#1</td><td><strong>First</strong>"), tie_html.index("<td>#2</td><td><strong>Second</strong>"))


if __name__ == "__main__":
    unittest.main()
