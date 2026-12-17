"""Unit tests for Phase 1 brownfield repowering inside pvsyst_run_engineering_task."""
from __future__ import annotations

import json
import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

from pydantic import ValidationError

from pvsyst_auto.api.engineering import EngineeringChanges, EngineeringRevisionRequest
from pvsyst_auto.components.single_diode import synthesize_ond_from_datasheet, synthesize_pan_from_datasheet
from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.project.synthesize import synthesize_project_and_variant
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.scene.dome import opposite_azimuth_deg, synthesize_ground_dome_shading
from pvsyst_auto.scene.reader import module_layout_state, shading_state, synthesize_ground_shed_shading
from pvsyst_auto.workflows.revision import export_engineering_delivery, run_engineering_task
from pvsyst_auto.replay import check_archive, replay_package
from tests._fixtures import FakeCliBase, init_workspace, write_utf8_crlf


def _pan_text(*, manufacturer: str, model: str, pnom: float, width: float, height: float,
              vmp: float = 41.0, voc: float = 49.0, bifaciality_factor: float | None = None) -> str:
    imp = round(pnom / vmp, 2)
    isc = round(imp * 1.06, 2)
    return synthesize_pan_from_datasheet(
        manufacturer=manufacturer, model=model, pnom_w=pnom, isc_a=isc, voc_v=voc,
        imp_a=imp, vmp_v=vmp, width_m=width, height_m=height,
        bifaciality_factor=bifaciality_factor,
    )[0]


def _ond_text(*, manufacturer: str, model: str, pnom_kw: float, pmax_kw: float | None = None,
              nb_mppt: int = 2, vmin: float = 500.0, vmax: float = 1300.0, vabs: float = 1500.0) -> str:
    return synthesize_ond_from_datasheet(
        manufacturer=manufacturer, model=model, pnom_ac_kw=pnom_kw, pmax_ac_kw=pmax_kw or pnom_kw * 1.1,
        vmpp_min_v=vmin, vmpp_max_v=vmax, vabs_max_v=vabs, nb_mppt=nb_mppt, nb_inputs=nb_mppt * 2,
        idc_max_a=60.0 * nb_mppt, effic_max_pct=98.6, effic_euro_pct=98.2,
    )[0]


class _RepowerCli(FakeCliBase):
    """Fake PVsystCLI returning higher yield when repowered equipment or new variant is simulated."""

    def __init__(self, workspace: Path):
        super().__init__(workspace, version="8.1.7")
        self.runs: list[tuple[str, str]] = []

    def run_simulation(self, project, variant, *, sfi, out_csv, report_pdf, site, met,
                       time_step="hour", start_date="2024.01.01", end_date="2024.12.31",
                       report_language="en", report_pages=None, log_level=3):
        self.runs.append((project, variant))
        from pvsyst_auto.components.editor import objects

        vc_path = self.workspace / "Projects" / f"{Path(project).stem}.{variant}"
        vc_lines = vc_path.read_text(encoding="utf-8-sig")
        dc_kw = 0.0
        for blk in objects(vc_lines):
            if blk.object_type == "pvSubArray":
                pan_name = blk.one("PVModule")[1]
                pan_text = (self.workspace / "ComposPV" / "PVmodules" / pan_name).read_text(encoding="utf-8-sig")
                pnom = float(next(b for b in objects(pan_text) if not b.path).one("PNom")[1])
                dc_kw += pnom * int(blk.one("NModSerie")[1]) * int(blk.one("NStringCh")[1]) / 1000.0
        pr_target = 0.84 if variant == "VC1" else 0.80
        rows = [
            "PVsyst export",
            f"Project;{project}",
            f"Simulation variant;{Path(project).stem}.{variant}",
            f"Geographical Site;{site.name}",
            f"Weather data;{met.name}",
            "",
            "date;E_Grid;EArray;GlobInc;IL_Pmax;PR",
            ";kW;kW;W/m2;kW;ratio",
        ]
        dt = datetime(2024, 1, 1)
        end = datetime(2025, 1, 1)
        while dt < end:
            glob = 500.0 if 8 <= dt.hour <= 16 else 0.0
            e_grid = round(dc_kw * (glob / 1000.0) * pr_target, 3)
            e_arr = round(e_grid * 1.03, 3)
            clip = round(1.5 if variant == "VC0" and dt.hour == 12 else 0.2, 3)
            pr_col = f"{pr_target:.2f}" if glob > 0 else "0.00"
            rows.append(f"{dt:%d/%m/%y %H:%M};{e_grid};{e_arr};{glob};{clip};{pr_col}")
            dt += timedelta(hours=1)
        write_utf8_crlf(out_csv, "\n".join(rows) + "\n")
        report_pdf.parent.mkdir(parents=True, exist_ok=True)
        report_pdf.write_bytes(b"%PDF-1.4\n%fake\n")
        return {"returncode": 0, "warnings": [], "stdout": "OK", "stderr": ""}


class RepowerWorkflowTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.ws = Path(td.name) / "PVsyst8.1_Data"
        init_workspace(self.ws)
        self.comp_store = ComponentStore(self.ws)
        self.store = VariantStore(self.ws, components=self.comp_store)
        self.cli = _RepowerCli(self.ws)

        # Write old and new modules / inverters cleanly via builder
        for name, sub, text in (
            ("OldMod_450W.PAN", "PVmodules", _pan_text(manufacturer="Lab", model="Old450", pnom=450.0, width=1.05, height=2.10, vmp=41.5, voc=49.5)),
            ("NewMod_580W.PAN", "PVmodules", _pan_text(manufacturer="Lab", model="New580", pnom=580.0, width=1.13, height=2.28, vmp=43.0, voc=51.5, bifaciality_factor=0.75)),
            ("CompactMod_550W.PAN", "PVmodules", _pan_text(manufacturer="Lab", model="Compact550", pnom=550.0, width=1.00, height=2.00, vmp=42.5, voc=50.5)),
            ("OldInv_50kW.OND", "Inverters", _ond_text(manufacturer="Lab", model="Old50K", pnom_kw=50.0, nb_mppt=2)),
            ("NewInv_100kW.OND", "Inverters", _ond_text(manufacturer="Lab", model="New100K", pnom_kw=100.0, nb_mppt=4)),
        ):
            write_utf8_crlf(self.ws / "ComposPV" / sub / name, text)

        # Valid SIT & MET
        write_utf8_crlf(self.ws / "Sites" / "Site.SIT", "PVObject_=pvSite\n  Site=Test Site\n  TimeZone=8.0\n  Latitude=31.2\n  Longitude=121.5\nEnd of PVObject pvSite\n")
        write_utf8_crlf(
            self.ws / "Meteo" / "Weather.MET",
            "PVObject_=pvMeteo\n  Version=8.1.7\n  Comment=Synthetic\n  Site=Test Site\n  Year=2024\n"
            + "\n".join(f"2024/{m:02d}/01 00:00,0,20" for m in range(1, 13))
            + "\nEnd of PVObject pvMeteo\n",
        )

    def _seed_project(
        self,
        project_name: str,
        *,
        orientations: list[dict],
        subarrays: list[dict],
        shading_lines: list[str] | None = None,
        add_module_layout: bool = False,
    ) -> None:
        synth = synthesize_project_and_variant(
            self.store,
            project_comment=f"Project {project_name}",
            variant_comment="Baseline",
            site_name="Site.SIT",
            met_name="Weather.MET",
            orientations=orientations,
            subarrays=subarrays,
            shading_lines=shading_lines,
        )
        vc_text = synth["vc0_text"]
        if add_module_layout:
            ml_block = (
                "  PVObject_ModuleLayout=pvModuleLayout\r\n"
                "    Comment=Module layout test\r\n"
                "    PrintOnReport=False\r\n"
                "    ShowNames=2\r\n"
                "  End of PVObject pvModuleLayout\r\n"
            )
            vc_text = vc_text.replace("End of PVObject pvVCalcul", ml_block + "End of PVObject pvVCalcul")
        stem = Path(project_name).stem
        (self.ws / "Projects" / project_name).write_bytes(synth["prj_text"].encode("utf-8"))
        (self.ws / "Projects" / f"{stem}.VC0").write_bytes(vc_text.encode("utf-8"))

    def test_multi_subarray_sheds_swap_sizing_cabling_trf_bifacial_ageing_and_baseline_ab(self):
        self._seed_project(
            "MultiShed.PRJ",
            orientations=[
                {"id": 1, "field_type": "Sheds", "tilt_deg": 20.0, "azimuth_deg": 0.0, "pitch_m": 6.0, "collector_width_m": 2.2, "shed_count": 4},
                {"id": 2, "field_type": "Sheds", "tilt_deg": 25.0, "azimuth_deg": 15.0, "pitch_m": 6.5, "collector_width_m": 2.2, "shed_count": 4},
            ],
            subarrays=[
                {"subarray_id": 1, "orientation_id": 1, "comment": "Array East", "pan_name": "OldMod_450W.PAN", "ond_name": "OldInv_50kW.OND", "n_mod_serie": 20, "n_string_ch": 12, "n_inverter": 2, "n_inv_mppt": 4, "independent_mppt": True, "pnom_ac_in_mppt": 25.0},
                {"subarray_id": 2, "orientation_id": 2, "comment": "Array South", "pan_name": "OldMod_450W.PAN", "ond_name": "OldInv_50kW.OND", "n_mod_serie": 20, "n_string_ch": 12, "n_inverter": 2, "n_inv_mppt": 4, "independent_mppt": True, "pnom_ac_in_mppt": 25.0},
            ],
        )
        changes = {
            "components": {
                "pan_name": "NewMod_580W.PAN",
                "by_subarray": [{"subarray_id": 1, "ond_name": "NewInv_100kW.OND"}],
            },
            "auto_resize": {"target_dc_kw": 260.0},
            "dc_cabling": {"mode": "percent", "value": 1.25},
            "ac_cabling": {"length_m": 45.0, "metal": "Copper", "section": "ISO60228_35"},
            "transformers": {"mv": {"count": 1, "output_voltage_kv": 20.0, "iron_loss_frac": 0.001, "copper_loss_frac": 0.01}},
            "bifacial": {"enabled": True, "model": "Sheds2D", "ground_albedo": 0.25, "bifaciality_factor": 0.75},
            "ageing": {"simulation_year": 5, "annual_module_degradation_percent": 0.45},
            "losses": {"LIDLoss": 1.2, "UFactor": 24.0},
        }
        economics = {
            "financial": {"discount_rate_pct": 7.0, "project_life_years": 20, "currency": "CNY"},
            "tariff": {"mode": "feed_in", "feed_in_tariff": 0.55},
            "repower_capex_total": 450000.0,
            "baseline_remaining_capex": 0.0,
        }
        dry = run_engineering_task(
            self.cli, self.store,
            source_project="MultiShed.PRJ", source_variant="VC0",
            new_project="MultiShed_Repow.PRJ", new_variant="VC1",
            objective="Swap to 580W modules & 100kW inverter on sub1 with MV + cabling",
            year=2024, nominal_dc_power_kw=216.0, power_source="source",
            changes=changes, compare_with_baseline=True, economics=economics, dry_run=True,
        )
        self.assertEqual(dry["status"], "ready", dry.get("issues"))
        self.assertFalse((self.ws / "Projects" / "MultiShed_Repow.PRJ").exists())

        res = run_engineering_task(
            self.cli, self.store,
            source_project="MultiShed.PRJ", source_variant="VC0",
            new_project="MultiShed_Repow.PRJ", new_variant="VC1",
            objective="Swap to 580W modules & 100kW inverter on sub1 with MV + cabling",
            year=2024, nominal_dc_power_kw=216.0, power_source="source",
            changes=changes, compare_with_baseline=True, economics=economics, dry_run=False,
        )
        self.assertIn(res["status"], ("completed", "needs_review"), res)
        self.assertTrue(res["native_consumption_verified"])
        self.assertTrue(res["source_preserved"])
        # Baseline simulated in isolated copy + revised simulated
        self.assertEqual(self.cli.runs, [("MultiShed_Repow.PRJ", "VC1"), ("MultiShed_Repow.PRJ", "VC0")])

        vc1_text = (self.ws / "Projects" / "MultiShed_Repow.VC1").read_text(encoding="utf-8-sig")
        self.assertIn("PVModule=NewMod_580W.PAN", vc1_text)
        self.assertIn("GInverter=NewInv_100kW.OND", vc1_text)
        self.assertIn("GInverter=OldInv_50kW.OND", vc1_text)  # sub 2 kept OldInv
        self.assertIn("MVTransfoNode", vc1_text.replace("TransformerNode", "MVTransfoNode") if "TransformerNode" in vc1_text else "")
        self.assertIn("PVObject_Bifacial=pvBiFacial", vc1_text)
        self.assertIn("PVObject_Ageing=pvAgeing", vc1_text)
        self.assertIn("NoYearSimul=5", vc1_text)
        self.assertIn("StdCrossSect=ISO60228_35", vc1_text)

        comp = res["baseline_vs_revised"]
        self.assertGreater(comp["deltas"]["delta_grid_energy_kwh"], 0)
        self.assertIn("economics_comparison", comp)
        self.assertGreater(comp["economics_comparison"]["incremental"]["incremental_npv"], -1e12)

        name = Path(res['artifacts']['manifest']).name
        delivery = export_engineering_delivery(self.store, manifest_name=name, output_name='Paired.zip', dry_run=False)
        self.assertEqual(delivery['status'], 'exported', delivery.get('issues'))
        base_csv = Path(comp['source']['csv'])
        with zipfile.ZipFile(self.ws / 'Results/Paired.zip') as archive:
            self.assertEqual(archive.read('Results/' + base_csv.name), base_csv.read_bytes())
            self.assertIn('Projects/MultiShed_Repow.VC0', archive.namelist())
            evidence = json.loads(archive.read('replay.json'))['runs'][0]['field_evidence']
            self.assertTrue(any(r['saved'] == 'NewMod_580W.PAN' for r in evidence))
            self.assertTrue(all(r['effect'] == 'unverified' for r in evidence))
            self.assertIn('Results/MultiShed_Repow_baseline_2024.pdf', archive.namelist())
            self.assertIn('Models/MultiShed_Repow_engineering_2024.SFI', archive.namelist())
            with zipfile.ZipFile(self.ws / 'Results/Altered.zip', 'w') as altered:
                for member in archive.namelist():
                    altered.writestr(member, b'changed' if member == 'differences.md' else archive.read(member))
        with self.assertRaisesRegex(ValueError, 'differences.md'):
            check_archive(self.ws / 'Results/Altered.zip')
        paired = self.ws / 'Results/Paired.zip'
        self.assertEqual(check_archive(paired)['status'], 'intact')
        ref = dict(reference_csv=base_csv, reference_build=res['cli_version'])
        self.assertEqual(replay_package(paired, **ref)['status'], 'matched')
        with self.assertRaisesRegex(ValueError, 'build'):
            replay_package(paired, reference_csv=base_csv, reference_build='different')
        # Offset equal and opposite interval errors. Annual totals alone would pass.
        text = base_csv.read_text(encoding='utf-8-sig').splitlines()
        for index, shift in ((8, 0.1), (9, -0.1)):
            row = text[index].split(';')
            row[2] = str(float(row[2]) + shift)
            text[index] = ';'.join(row)
        base_csv.write_text('\n'.join(text), encoding='utf8')
        self.assertEqual(replay_package(paired, **ref)['status'], 'different')
        blocked = export_engineering_delivery(self.store, manifest_name=name, output_name='Changed.zip', dry_run=False)
        self.assertEqual(blocked['status'], 'blocked')
        self.assertFalse((self.ws / 'Results/Changed.zip').exists())

    def test_3d_module_layout_and_shd_area_smart_guard(self):
        shd = synthesize_ground_shed_shading(
            shed_count=4, pitch_m=10.0, tilt_deg=20.0, azimuth_deg=0.0,
            module_rows=2, module_columns=20,
            module_width_m=1.05, module_length_m=2.10,
        )
        self._seed_project(
            "Shaded3D.PRJ",
            orientations=[{"id": 1, "field_type": "FixedPlane", "tilt_deg": 20.0, "azimuth_deg": 0.0}],
            subarrays=[{"subarray_id": 1, "orientation_id": 1, "comment": "3D Array",
                        "pan_name": "OldMod_450W.PAN", "ond_name": "OldInv_50kW.OND",
                        "n_mod_serie": 20, "n_string_ch": 8, "n_inverter": 1, "n_inv_mppt": 2, "independent_mppt": True, "pnom_ac_in_mppt": 25.0}],
            shading_lines=shd,
            add_module_layout=True,
        )

        # 1) OND swap ONLY preserves pvShading & pvModuleLayout with zero warnings
        ond_only = run_engineering_task(
            self.cli, self.store,
            source_project="Shaded3D.PRJ", source_variant="VC0",
            new_project="Shaded3D_Ond.PRJ", new_variant="VC1",
            objective="Upgrade inverter only", year=2024, nominal_dc_power_kw=72.0, power_source="source",
            changes={"components": {"ond_name": "NewInv_100kW.OND"}, "losses": {"LIDLoss": 1.0}},
            dry_run=False,
        )
        self.assertIn(ond_only["status"], ("completed", "needs_review"), ond_only)
        self.assertEqual(ond_only["repower_plan"]["warnings"], [])
        vc1_lines = (self.ws / "Projects" / "Shaded3D_Ond.VC1").read_text(encoding="utf-8-sig").splitlines()
        self.assertTrue(module_layout_state(vc1_lines)["configured"])
        self.assertEqual(shading_state(vc1_lines)["mode"], "active")

        # 2) PAN swap without policy blocks cleanly
        blocked_ml = run_engineering_task(
            self.cli, self.store,
            source_project="Shaded3D.PRJ", source_variant="VC0",
            new_project="Shaded3D_Blk.PRJ", new_variant="VC1",
            objective="Blocked PAN swap", year=2024, nominal_dc_power_kw=72.0, power_source="source",
            changes={"components": {"pan_name": "CompactMod_550W.PAN"}},
            dry_run=True,
        )
        self.assertEqual(blocked_ml["status"], "blocked")
        self.assertIn("pvModuleLayout", blocked_ml["issues"][0])

        # 3) PAN swap with strip_module_layout AND too-large count without fit_3d_area blocks by ShdArea
        blocked_area = run_engineering_task(
            self.cli, self.store,
            source_project="Shaded3D.PRJ", source_variant="VC0",
            new_project="Shaded3D_AreaBlk.PRJ", new_variant="VC1",
            objective="Area overflow check", year=2024, nominal_dc_power_kw=72.0, power_source="source",
            changes={"components": {"pan_name": "NewMod_580W.PAN"},
                     "subarray_sizing": [{"subarray_id": 1, "n_mod_serie": 25, "n_string_ch": 12}],
                     "scene_conflict_policy": "strip_module_layout"},
            dry_run=True,
        )
        self.assertEqual(blocked_area["status"], "blocked")
        self.assertIn("3D shading collector area", blocked_area["issues"][0])

        # 4) Compact PAN swap + auto_resize(fit_3d_area=True) + strip_module_layout succeeds
        stripped = run_engineering_task(
            self.cli, self.store,
            source_project="Shaded3D.PRJ", source_variant="VC0",
            new_project="Shaded3D_Strip.PRJ", new_variant="VC1",
            objective="Fit inside 3D area and strip module_layout", year=2024, nominal_dc_power_kw=72.0, power_source="source",
            changes={
                "components": {"pan_name": "CompactMod_550W.PAN", "ond_name": "OldInv_50kW.OND"},
                "auto_resize": {"target_dc_kw": 120.0, "fit_3d_area": True},
                "scene_conflict_policy": "strip_module_layout",
            },
            dry_run=False,
        )
        self.assertIn(stripped["status"], ("completed", "needs_review"), stripped)
        self.assertTrue(any("Stripped pvModuleLayout" in w for w in stripped["warnings"]))
        vc1_strip_lines = (self.ws / "Projects" / "Shaded3D_Strip.VC1").read_text(encoding="utf-8-sig").splitlines()
        self.assertFalse(module_layout_state(vc1_strip_lines)["configured"])
        self.assertEqual(shading_state(vc1_strip_lines)["mode"], "active")
        self.assertLessEqual(stripped["nominal_dc_power_kw"], 99.5)

    def test_dome_project_inverter_swap_and_strict_schema_checks(self):
        dome_orients = [
            {"id": 1, "field_type": "Dome", "tilt_deg": 10.0, "azimuth_deg": -90.0, "pair_orientation_id": 2},
            {"id": 2, "field_type": "DomeBackfaces", "tilt_deg": 10.0, "azimuth_deg": opposite_azimuth_deg(-90.0), "pair_orientation_id": 1},
        ]
        dome_shd = synthesize_ground_dome_shading(
            shed_count=2, pitch_m=6.0, tilt_deg=10.0, azimuth_deg=-90.0, top_spacing_m=0.2,
            module_rows=1, module_columns=10, module_width_m=1.13, module_length_m=2.28,
        )
        self._seed_project(
            "DomePlant.PRJ",
            orientations=dome_orients,
            subarrays=[
                {"subarray_id": 1, "orientation_id": 1, "comment": "East Face",
                 "pan_name": "NewMod_580W.PAN", "ond_name": "OldInv_50kW.OND",
                 "n_mod_serie": 20, "n_string_ch": 1, "n_inverter": 1, "n_inv_mppt": 1, "independent_mppt": False, "pnom_ac_in_mppt": 50.0},
                {"subarray_id": 2, "orientation_id": 2, "comment": "West Face",
                 "pan_name": "NewMod_580W.PAN", "ond_name": "OldInv_50kW.OND",
                 "n_mod_serie": 20, "n_string_ch": 1, "n_inverter": 1, "n_inv_mppt": 1, "independent_mppt": False, "pnom_ac_in_mppt": 50.0},
            ],
            shading_lines=dome_shd,
        )
        res = run_engineering_task(
            self.cli, self.store,
            source_project="DomePlant.PRJ", source_variant="VC0",
            new_project="DomePlant_Swap.PRJ", new_variant="VC1",
            objective="Swap inverter on dual-face Dome plant", year=2024,
            nominal_dc_power_kw=23.2, power_source="source",
            changes={"components": {"ond_name": "NewInv_100kW.OND"}, "losses": {"PMismMPP": 1.5}},
            dry_run=False,
        )
        self.assertIn(res["status"], ("completed", "needs_review"), res)
        self.assertEqual(shading_state((self.ws / "Projects" / "DomePlant_Swap.VC1").read_text(encoding="utf-8-sig").splitlines())["mode"], "active")

        # Strict schema validation checks
        req = EngineeringRevisionRequest(
            source_project="DomePlant.PRJ", source_variant="VC0",
            new_project="X.PRJ", new_variant="VC1", objective="Check", year=2024,
            nominal_dc_power_kw=23.2, power_source="source",
            changes=EngineeringChanges(components={"ond_name": "NewInv_100kW.OND"}),
            compare_with_baseline=True,
        )
        self.assertTrue(req.compare_with_baseline)
        with self.assertRaisesRegex(ValidationError, r"Duplicate subarray_id 1 in components\.by_subarray"):
            EngineeringChanges(components={"by_subarray": [{"subarray_id": 1, "pan_name": "A.PAN"}, {"subarray_id": 1, "ond_name": "B.OND"}]})


    def test_codex_round1_regressions(self):
        from pvsyst_auto.components.editor import objects

        # A. Mixed orientation + Aluminium/ISO60228_70 AC cable + ordinary MPPT + $20100900 shading
        self._seed_project(
            "MixedOrd.PRJ",
            orientations=[
                {"id": 1, "field_type": "FixedPlane", "tilt_deg": 20.0, "azimuth_deg": -90.0},
                {"id": 2, "field_type": "FixedPlane", "tilt_deg": 20.0, "azimuth_deg": 90.0},
            ],
            subarrays=[
                {"subarray_id": 1, "orientation_id": 1, "orientation_id_2": 2, "n_str_orient_1": 2,
                 "comment": "Mixed", "pan_name": "OldMod_450W.PAN", "ond_name": "OldInv_50kW.OND",
                 "n_mod_serie": 20, "n_string_ch": 4, "n_inverter": 1, "n_inv_mppt": 1, "independent_mppt": False, "pnom_ac_in_mppt": 50.0},
            ],
        )
        # First add active Aluminium/ISO60228_70 AC cabling, then run length-only edit + OND swap
        res_ac1 = run_engineering_task(
            self.cli, self.store,
            source_project="MixedOrd.PRJ", source_variant="VC0",
            new_project="MixedOrd_AC1.PRJ", new_variant="VC1",
            objective="Set Alu 70mm2 AC cable", year=2024, nominal_dc_power_kw=36.0, power_source="source",
            changes={"ac_cabling": {"length_m": 25.0, "metal": "Aluminium", "section": "ISO60228_70"}},
            dry_run=False,
        )
        self.assertIn(res_ac1["status"], ("completed", "needs_review"), res_ac1)
        res_ac2 = run_engineering_task(
            self.cli, self.store,
            source_project="MixedOrd_AC1.PRJ", source_variant="VC1",
            new_project="MixedOrd_AC2.PRJ", new_variant="VC2",
            objective="Length-only AC edit + OND swap preserves mixed orient, ordinary MPPT=1, Alu 70mm2",
            year=2024, nominal_dc_power_kw=36.0, power_source="source",
            changes={"components": {"ond_name": "NewInv_100kW.OND"}, "ac_cabling": {"length_m": 60.0}},
            dry_run=False,
        )
        self.assertIn(res_ac2["status"], ("completed", "needs_review"), res_ac2)
        vc2 = (self.ws / "Projects" / "MixedOrd_AC2.VC2").read_text(encoding="utf-8-sig")
        self.assertIn("Material=Aluminium", vc2)
        self.assertIn("StdCrossSect=ISO60228_70", vc2)
        self.assertIn("NInvMPPT=1", vc2)
        self.assertIn("NStrOrient1=2", vc2)

        # B. Asymmetric split cleanly replaces SubArrays without stray closing tags & updates nominal DC kWp
        self._seed_project(
            "SingleFixed.PRJ",
            orientations=[{"id": 1, "field_type": "FixedPlane", "tilt_deg": 20.0, "azimuth_deg": 0.0}],
            subarrays=[{"subarray_id": 1, "orientation_id": 1, "comment": "Main",
                        "pan_name": "OldMod_450W.PAN", "ond_name": "NewInv_100kW.OND",
                        "n_mod_serie": 20, "n_string_ch": 12, "n_inverter": 1, "n_inv_mppt": 4, "independent_mppt": True, "pnom_ac_in_mppt": 25.0}],
        )
        # Vmin limits the new PAN to 23..26 modules/string. Only 7 strings
        # meet 93.38 kW within 5%, so 4 MPPTs must split into 3x2 and 1x1.
        write_utf8_crlf(
            self.ws / "ComposPV/Inverters/HighV.OND",
            _ond_text(manufacturer="Lab", model="HighV", pnom_kw=100.0, nb_mppt=4, vmin=820),
        )
        asym_dry = run_engineering_task(
            self.cli, self.store,
            source_project="SingleFixed.PRJ", source_variant="VC0",
            new_project="SingleFixed_Asym.PRJ", new_variant="VC1",
            objective="Test asymmetric split cleanly", year=2024, nominal_dc_power_kw=108.0, power_source="source",
            changes={"components": {"pan_name": "NewMod_580W.PAN", "ond_name": "HighV.OND"},
                     "auto_resize": {"target_dc_kw": 93.38, "allow_asymmetric_mppt": True}},
            dry_run=True,
        )
        self.assertEqual(asym_dry["status"], "ready", asym_dry.get("issues"))
        split = asym_dry["repower_plan"]["split_asym_spec"]
        self.assertIsNotNone(split)
        self.assertTrue(split["recommended"]["asymmetric_mppt"])
        allocations = split["recommended"]["subarray_allocations"]
        self.assertCountEqual([(a["n_inv_mppt"], a["n_string_ch"]) for a in allocations], [(3, 6), (1, 1)])
        self.assertAlmostEqual(asym_dry["nominal_dc_power_kw"], split["recommended"]["installed_dc_kw"], places=2)

        # C. Dry-run preflight catches invalid tilt, DC 1e35, monofacial bifacial, and economics without baseline compare
        for bad_name, bad_changes, bad_extra in (
            ("BadTilt.PRJ", {"tilt": 999.0, "losses": {"LIDLoss": 1.0}}, {}),
            ("BadDC.PRJ", {"dc_cabling": {"mode": "percent", "value": 1e35}}, {}),
            ("BadBifi.PRJ", {"bifacial": {"enabled": True, "model": "Sheds2D", "ground_albedo": 0.2}}, {}),
            ("BadEcon.PRJ", {"losses": {"LIDLoss": 1.0}}, {"economics": {"financial": {"discount_rate_pct": 6.0, "capex_per_kw": 3500.0}}}),
        ):
            r = run_engineering_task(
                self.cli, self.store,
                source_project="SingleFixed.PRJ", source_variant="VC0",
                new_project=bad_name, new_variant="VC1",
                objective="Preflight reject check", year=2024, nominal_dc_power_kw=108.0, power_source="source",
                changes=bad_changes, dry_run=True, **bad_extra,
            )
            self.assertEqual(r["status"], "blocked", f"{bad_name} should block: {r}")

        # D. Stripping $20100900 detailed shading produces $20000100 linear flag
        from pvsyst_auto.workflows.repower_ops import strip_module_layout_and_shdelec
        fake_lines = [
            "PVObject_=pvVCalcul\r\n", "  Flags=$00100C41\r\n",
            "  PVObject_Ombrage=pvShading\r\n", "    Flags=$20100900\r\n", "  End of PVObject pvShading\r\n",
            "  PVObject_ModuleLayout=pvModuleLayout\r\n", "  End of PVObject pvModuleLayout\r\n",
            "End of PVObject pvVCalcul\r\n",
        ]
        cleaned_txt = "".join(strip_module_layout_and_shdelec(fake_lines))
        self.assertNotIn("pvModuleLayout", cleaned_txt)
        self.assertIn("Flags=$20000100", cleaned_txt)
        self.assertIn("Flags=$00100001", cleaned_txt)

    def test_codex_round2_regressions(self):
        # 1. Real asymmetric auto-resize (2-MPPT 700..1100V OND, 27.0 kWp -> forced 2+1 split of 20-mod strings)
        write_utf8_crlf(
            self.ws / "ComposPV" / "Inverters" / "Dual20K.OND",
            _ond_text(manufacturer="Lab", model="Dual20K", pnom_kw=20.0, nb_mppt=2, vmin=700.0, vmax=950.0, vabs=1100.0),
        )
        self._seed_project(
            "AsymReal.PRJ",
            orientations=[{"id": 1, "field_type": "FixedPlane", "tilt_deg": 20.0, "azimuth_deg": 0.0}],
            subarrays=[{"subarray_id": 1, "orientation_id": 1, "comment": "Main",
                        "pan_name": "OldMod_450W.PAN", "ond_name": "Dual20K.OND",
                        "n_mod_serie": 20, "n_string_ch": 4, "n_inverter": 1, "n_inv_mppt": 2,
                        "independent_mppt": True, "pnom_ac_in_mppt": 10.0, "dc_wiring_loss_pct": 2.1}],
        )
        asym = run_engineering_task(
            self.cli, self.store,
            source_project="AsymReal.PRJ", source_variant="VC0",
            new_project="AsymReal_Rev.PRJ", new_variant="VC1",
            objective="Asym 27.0kW real sizer", year=2024, nominal_dc_power_kw=36.0, power_source="source",
            changes={"auto_resize": {"target_dc_kw": 27.0, "target_dc_ac_ratio": 1.35, "allow_asymmetric_mppt": True}},
            dry_run=True,
        )
        self.assertEqual(asym["status"], "ready", asym.get("issues"))
        self.assertIsNotNone(asym["repower_plan"].get("split_asym_spec"), asym["repower_plan"])
        self.assertEqual(len(asym["repower_plan"]["split_asym_spec"]["recommended"]["subarray_allocations"]), 2)

        # 2. MPPT physical port ceiling, compatible shared swap, & ordinary PNomAC_InMPPT
        bad_mppt = run_engineering_task(
            self.cli, self.store,
            source_project="AsymReal.PRJ", source_variant="VC0",
            new_project="BadMppt.PRJ", new_variant="VC1",
            objective="Impossible 4 MPPT on 2-port OND", year=2024, nominal_dc_power_kw=36.0, power_source="source",
            changes={"subarray_sizing": [{"subarray_id": 1, "n_inv_mppt": 4}]},
            dry_run=True,
        )
        self.assertEqual(bad_mppt["status"], "blocked")

        self._seed_project(
            "Shared2.PRJ",
            orientations=[{"id": 1, "field_type": "FixedPlane", "tilt_deg": 20.0, "azimuth_deg": 0.0}],
            subarrays=[
                {"subarray_id": 1, "orientation_id": 1, "comment": "Part1", "pan_name": "OldMod_450W.PAN", "ond_name": "OldInv_50kW.OND",
                 "n_mod_serie": 20, "n_string_ch": 2, "n_inverter": 1, "n_inv_mppt": 1, "independent_mppt": True,
                 "power_sharing_inverter_id": 0, "pnom_ac_in_mppt": 25.0},
                {"subarray_id": 2, "orientation_id": 1, "comment": "Part2", "pan_name": "OldMod_450W.PAN", "ond_name": "OldInv_50kW.OND",
                 "n_mod_serie": 20, "n_string_ch": 1, "n_inverter": 1, "n_inv_mppt": 1, "independent_mppt": True,
                 "power_sharing_inverter_id": 0, "pnom_ac_in_mppt": 25.0},
            ],
        )
        shared_swap = run_engineering_task(
            self.cli, self.store,
            source_project="Shared2.PRJ", source_variant="VC0",
            new_project="Shared2_Swap.PRJ", new_variant="VC1",
            objective="Compatible shared 2-port swap", year=2024, nominal_dc_power_kw=27.0, power_source="source",
            changes={"components": {"ond_name": "Dual20K.OND"}},
            dry_run=True,
        )
        self.assertEqual(shared_swap["status"], "ready", shared_swap.get("issues"))
        self.assertEqual([s["n_inv_mppt"] for s in shared_swap["repower_plan"]["subarrays"]], [1, 1])

        self._seed_project(
            "OrdFixed.PRJ",
            orientations=[{"id": 1, "field_type": "FixedPlane", "tilt_deg": 20.0, "azimuth_deg": 0.0}],
            subarrays=[{"subarray_id": 1, "orientation_id": 1, "comment": "Ord",
                        "pan_name": "OldMod_450W.PAN", "ond_name": "OldInv_50kW.OND",
                        "n_mod_serie": 20, "n_string_ch": 6, "n_inverter": 1, "n_inv_mppt": 1,
                        "independent_mppt": False, "pnom_ac_in_mppt": 50.0}],
        )
        ord_swap = run_engineering_task(
            self.cli, self.store,
            source_project="OrdFixed.PRJ", source_variant="VC0",
            new_project="OrdSwap.PRJ", new_variant="VC1",
            objective="Ordinary 100kW OND swap", year=2024, nominal_dc_power_kw=54.0, power_source="source",
            changes={"components": {"ond_name": "NewInv_100kW.OND"}},
            dry_run=True,
        )
        self.assertEqual(ord_swap["status"], "ready", ord_swap.get("issues"))
        self.assertAlmostEqual(ord_swap["repower_plan"]["subarrays"][0]["pnom_ac_in_mppt"], 100.0, places=2)

        # 3. Series-only edit preserves unequal 1+3 MPPT branches & per-branch 12/34 mOhm DC cables
        from pvsyst_auto.workflows.repower_ops import replace_inverter_branches
        unequal_vc = [
            "PVObject_=pvVCalcul\r\n",
            "  SubArrays=Start\r\n",
            "    PVObject_=pvSubArray\r\n", "      SubArrayId=1\r\n", "      PVModule=OldMod_450W.PAN\r\n",
            "      GInverter=Dual20K.OND\r\n", "      NModSerie=20\r\n", "      NStringCh=4\r\n",
            "      NInverter=1\r\n", "      NInvMPPT=2\r\n", "      PNomAC_InMPPT=10.00\r\n",
            "    End of PVObject pvSubArray\r\n",
            "  EndTags\r\n",
            "  PVObject_SystemCircuit=pvCircuit\r\n",
            "    BaseNode=Start\r\n", "      InjectionPointNode Start;\r\n", "        Children=Start\r\n",
            "          InverterNode Start;\r\n", "            NElements=1\r\n", "            SubArrayId=1\r\n", "            Children=Start\r\n",
            "              MPPTNode Start;\r\n", "                NElements=1\r\n", "                SubArrayId=1\r\n", "                Children=Start\r\n",
            "                  StringNode Start;\r\n", "                    NElements=1\r\n", "                    CableDefinition=Start\r\n", "                        Resistance=12 mΩ\r\n", "                    CableDefinition=End\r\n",
            "                    SubArrayId=1\r\n", "                  StringNode End;\r\n",
            "                Children=End\r\n", "              MPPTNode End;\r\n",
            "              MPPTNode Start;\r\n", "                NElements=1\r\n", "                SubArrayId=1\r\n", "                Children=Start\r\n",
            "                  StringNode Start;\r\n", "                    NElements=3\r\n", "                    CableDefinition=Start\r\n", "                        Resistance=34 mΩ\r\n", "                    CableDefinition=End\r\n",
            "                    SubArrayId=1\r\n", "                  StringNode End;\r\n",
            "                Children=End\r\n", "              MPPTNode End;\r\n",
            "            Children=End\r\n", "          InverterNode End;\r\n",
            "        Children=End\r\n", "      InjectionPointNode End;\r\n",
            "    BaseNode=End\r\n",
            "  End of PVObject pvCircuit\r\n",
            "End of PVObject pvVCalcul\r\n",
        ]
        series_res = "".join(replace_inverter_branches(
            unequal_vc,
            [{"id": 1, "target_pan": "OldMod_450W.PAN", "target_ond": "Dual20K.OND", "n_mod_serie": 22, "n_string_ch": 4,
              "n_inverter": 1, "n_inv_mppt": 2, "pnom_ac_in_mppt": 10.0, "independent_mppt": True, "comment": "M",
              "before": {"n_mod_serie": 20, "n_string_ch": 4, "n_inverter": 1, "n_inv_mppt": 2}}],
            None, "\r\n",
        ))
        self.assertIn("NModSerie=22", series_res)
        self.assertIn("NElements=3", series_res)
        self.assertIn("12 mΩ", series_res)
        self.assertIn("34 mΩ", series_res)

        # 4. Manual sizing voltage limit rejected (100 * 49.5V > 1500V)
        bad_voc = run_engineering_task(
            self.cli, self.store,
            source_project="OrdFixed.PRJ", source_variant="VC0",
            new_project="BadVoc.PRJ", new_variant="VC1",
            objective="Overvoltage check", year=2024, nominal_dc_power_kw=54.0, power_source="source",
            changes={"subarray_sizing": [{"subarray_id": 1, "n_mod_serie": 100}]},
            dry_run=True,
        )
        self.assertEqual(bad_voc["status"], "blocked")

        # 5. Dependent pvModuleLayout blocks tilt edit
        self._seed_project(
            "MLFixed.PRJ",
            orientations=[{"id": 1, "field_type": "FixedPlane", "tilt_deg": 20.0, "azimuth_deg": 0.0}],
            subarrays=[{"subarray_id": 1, "orientation_id": 1, "comment": "M",
                        "pan_name": "OldMod_450W.PAN", "ond_name": "OldInv_50kW.OND",
                        "n_mod_serie": 20, "n_string_ch": 6, "n_inverter": 1, "n_inv_mppt": 1, "independent_mppt": False, "pnom_ac_in_mppt": 50.0}],
            add_module_layout=True,
        )
        bad_tilt_ml = run_engineering_task(
            self.cli, self.store,
            source_project="MLFixed.PRJ", source_variant="VC0",
            new_project="BadTiltML.PRJ", new_variant="VC1",
            objective="Tilt on pvModuleLayout", year=2024, nominal_dc_power_kw=54.0, power_source="source",
            changes={"tilt": 25.0},
            dry_run=True,
        )
        self.assertEqual(bad_tilt_ml["status"], "blocked")

        # 6. DB-only PAN string resize scales revised nominal_dc_power_kw instead of staying stale
        self._seed_project(
            "DbMix.PRJ",
            orientations=[{"id": 1, "field_type": "FixedPlane", "tilt_deg": 20.0, "azimuth_deg": 0.0}],
            subarrays=[
                {"subarray_id": 1, "orientation_id": 1, "comment": "Readable", "pan_name": "OldMod_450W.PAN", "ond_name": "NewInv_100kW.OND",
                 "n_mod_serie": 20, "n_string_ch": 4, "n_inverter": 1, "n_inv_mppt": 4, "independent_mppt": True, "pnom_ac_in_mppt": 25.0},
                {"subarray_id": 2, "orientation_id": 1, "comment": "DBOnly", "pan_name": "DbOnly_NoFile.PAN", "ond_name": "NewInv_100kW.OND",
                 "n_mod_serie": 20, "n_string_ch": 4, "n_inverter": 1, "n_inv_mppt": 4, "independent_mppt": True, "pnom_ac_in_mppt": 25.0},
            ],
        )
        db_scale = run_engineering_task(
            self.cli, self.store,
            source_project="DbMix.PRJ", source_variant="VC0",
            new_project="DbMix_Scaled.PRJ", new_variant="VC1",
            objective="Scale DB subarray", year=2024, nominal_dc_power_kw=76.0, power_source="source",
            changes={"subarray_sizing": [{"subarray_id": 2, "n_string_ch": 8}]},
            dry_run=True,
        )
        self.assertEqual(db_scale["status"], "ready", db_scale.get("issues"))
        self.assertAlmostEqual(db_scale["nominal_dc_power_kw"], 116.0, places=2)

        # 8. AC cabling length-only edit preserves ISO60228_150 & blocks CustomResistance=True
        from pvsyst_auto.workflows.repower_ops import apply_ac_cabling_multi
        vc_iso150 = [
            "PVObject_=pvVCalcul\r\n",
            "  PVObject_=pvMainArray\r\n", "    Flags=$00000000\r\n", "    ACWireMetal=Copper\r\n",
            "    SubArrays=Start\r\n", "      PVObject_=pvSubArray\r\n", "        SubArrayId=1\r\n", "        ACWireLength=10.0\r\n", "      End of PVObject pvSubArray\r\n", "    EndTags\r\n",
            "  End of PVObject pvMainArray\r\n",
            "  PVObject_SystemCircuit=pvCircuit\r\n", "    BaseNode=Start\r\n",
            "      InverterNode Start;\r\n", "        NElements=1\r\n",
            "        CableDefinition=Start\r\n", "            CustomResistance=False\r\n", "            Length=10 m\r\n",
            "            CableType=Start\r\n", "                Material=Copper\r\n", "                StdCrossSect=ISO60228_150\r\n",
            "            CableType=End\r\n", "        CableDefinition=End\r\n",
            "        SubArrayId=1\r\n", "      InverterNode End;\r\n",
            "    BaseNode=End\r\n", "  End of PVObject pvCircuit\r\n",
            "End of PVObject pvVCalcul\r\n",
        ]
        ac_kept = "".join(apply_ac_cabling_multi(vc_iso150, {"length_m": 60.0}))
        self.assertIn("StdCrossSect=ISO60228_150", ac_kept)
        self.assertIn("Length=60 m", ac_kept)
        vc_custom = [ln.replace("CustomResistance=False", "CustomResistance=True") for ln in vc_iso150]
        with self.assertRaises(ValueError):
            apply_ac_cabling_multi(vc_custom, {"length_m": 60.0})

        # 9 & 10. Preflight catches baseline_csv_name without compare_with_baseline & malformed csv.Error
        bad_opt = run_engineering_task(
            self.cli, self.store,
            source_project="OrdFixed.PRJ", source_variant="VC0",
            new_project="BadOpt.PRJ", new_variant="VC1",
            objective="Ignored baseline csv check", year=2024, nominal_dc_power_kw=54.0, power_source="source",
            changes={"losses": {"LIDLoss": 1.0}},
            compare_with_baseline=False, baseline_csv_name="Base_2024.csv", dry_run=True,
        )
        self.assertEqual(bad_opt["status"], "blocked")

        write_utf8_crlf(self.ws / "Results" / "Malformed.csv", 'Project;"unclosed quote\n')
        bad_csv = run_engineering_task(
            self.cli, self.store,
            source_project="OrdFixed.PRJ", source_variant="VC0",
            new_project="BadCsv.PRJ", new_variant="VC1",
            objective="Malformed csv blocked cleanly", year=2024, nominal_dc_power_kw=54.0, power_source="source",
            changes={"losses": {"LIDLoss": 1.0}},
            compare_with_baseline=True, baseline_csv_name="Malformed.csv", dry_run=True,
        )
        self.assertEqual(bad_csv["status"], "blocked")

    def test_codex_round3_regressions(self):
        # 1) Shared-inverter PowerSharingInverterId=0 (not coerced to -1) exceeds 1-MPPT OND on swap
        write_utf8_crlf(
            self.ws / "ComposPV" / "Inverters" / "Mono1P_50kW.OND",
            _ond_text(manufacturer="Lab", model="Mono1P", pnom_kw=50.0, nb_mppt=1),
        )
        self._seed_project(
            "ShareZero.PRJ",
            orientations=[
                {"id": 1, "field_type": "Sheds", "tilt_deg": 20.0, "azimuth_deg": 0.0, "pitch_m": 6.0, "collector_width_m": 2.2, "shed_count": 4},
                {"id": 2, "field_type": "Sheds", "tilt_deg": 25.0, "azimuth_deg": 10.0, "pitch_m": 6.0, "collector_width_m": 2.2, "shed_count": 4},
            ],
            subarrays=[
                {"subarray_id": 1, "orientation_id": 1, "comment": "Sub1", "pan_name": "OldMod_450W.PAN", "ond_name": "OldInv_50kW.OND", "n_mod_serie": 20, "n_string_ch": 2, "n_inverter": 1, "n_inv_mppt": 1, "independent_mppt": True, "power_sharing_inverter_id": 0, "pnom_ac_in_mppt": 25.0},
                {"subarray_id": 2, "orientation_id": 2, "comment": "Sub2", "pan_name": "OldMod_450W.PAN", "ond_name": "OldInv_50kW.OND", "n_mod_serie": 20, "n_string_ch": 2, "n_inverter": 1, "n_inv_mppt": 1, "independent_mppt": True, "power_sharing_inverter_id": 0, "pnom_ac_in_mppt": 25.0},
            ],
        )
        bad_share = run_engineering_task(
            self.cli, self.store,
            source_project="ShareZero.PRJ", source_variant="VC0",
            new_project="ShareZero_Swap.PRJ", new_variant="VC1",
            objective="Swap shared 0-id inverter to 1-MPPT OND", year=2024, nominal_dc_power_kw=36.0, power_source="source",
            changes={"components": {"ond_name": "Mono1P_50kW.OND"}},
            dry_run=True,
        )
        self.assertEqual(bad_share["status"], "blocked", bad_share)

        # 2) Cold Voc > VAbsMax AND STC Vmp < VMppMin blocked on manual subarray_sizing
        self._seed_project(
            "VoltCheck.PRJ",
            orientations=[{"id": 1, "field_type": "Sheds", "tilt_deg": 20.0, "azimuth_deg": 0.0, "pitch_m": 6.0, "collector_width_m": 2.2, "shed_count": 4}],
            subarrays=[{"subarray_id": 1, "orientation_id": 1, "comment": "Main", "pan_name": "OldMod_450W.PAN", "ond_name": "OldInv_50kW.OND", "n_mod_serie": 20, "n_string_ch": 12, "n_inverter": 2, "n_inv_mppt": 4, "independent_mppt": True, "pnom_ac_in_mppt": 25.0}],
        )
        for bad_n_mod in (30, 10):  # 30*voc(-10C) > 1500V VAbsMax; 10*41.5 = 415V < 500V VMppMin
            bad_v = run_engineering_task(
                self.cli, self.store,
                source_project="VoltCheck.PRJ", source_variant="VC0",
                new_project=f"VoltBad_{bad_n_mod}.PRJ", new_variant="VC1",
                objective="Voltage bounds check", year=2024, nominal_dc_power_kw=round(bad_n_mod * 12 * 0.45, 1), power_source="source",
                changes={"subarray_sizing": [{"subarray_id": 1, "n_mod_serie": bad_n_mod}]},
                dry_run=True,
            )
            self.assertEqual(bad_v["status"], "blocked", (bad_n_mod, bad_v))

        # 3) Asymmetric split preserves raw .VC0 wiring & loss fields across split subarrays
        write_utf8_crlf(
            self.ws / "ComposPV" / "Inverters" / "Tight3M_100kW.OND",
            _ond_text(manufacturer="Lab", model="Tight3M", pnom_kw=100.0, nb_mppt=3, vmin=820.0, vmax=1200.0),
        )
        vc0_path = self.ws / "Projects" / "VoltCheck.VC0"
        vc0_txt = (
            vc0_path.read_text(encoding="utf-8-sig")
            .replace("      RSCablagePC=1.50", "      RSCablagePC=1.45")
            .replace("      ACWireLength=0.0", "      ACWireLength=33.5")
            .replace("      LightSoaking=0.00", "      LightSoaking=0.80")
            .replace("      PMismUFixe=2.50", "      PMismUFixe=1.10")
            .replace("      PVObject_IAM=pvIAM", "      PVObject_IAM = pvIAM")
            .replace("          Point_7=80.0,0.67885", "          Point_7=80.0,0.55000")
            .replace("      WiringResistance=TWiringResistance", "      WiringResistance = TWiringResistance")
            .replace("        Resistivity=18.800", "        Resistivity=28.000")
        )
        write_utf8_crlf(vc0_path, vc0_txt)
        # With vmin=820..1200V, 23..24 mod/str is forced; at 112 kW both 10*24 and 11*23 force asym split on 3 MPPTs
        split_res = run_engineering_task(
            self.cli, self.store,
            source_project="VoltCheck.PRJ", source_variant="VC0",
            new_project="VoltCheck_Asym.PRJ", new_variant="VC1",
            objective="Asym split preserves raw wiring fields", year=2024, nominal_dc_power_kw=112.0, power_source="source",
            changes={
                "components": {"ond_name": "Tight3M_100kW.OND"},
                "auto_resize": {"target_dc_kw": 112.0, "allow_asymmetric_mppt": True},
            },
            dry_run=False,
        )
        self.assertIn(split_res["status"], ("completed", "needs_review"), split_res)
        vc1_txt = (self.ws / "Projects" / "VoltCheck_Asym.VC1").read_text(encoding="utf-8-sig")
        self.assertGreaterEqual(vc1_txt.count("RSCablagePC=1.45"), 2)
        self.assertGreaterEqual(vc1_txt.count("ACWireLength=33.5"), 2)
        self.assertGreaterEqual(vc1_txt.count("LightSoaking=0.80"), 2)
        self.assertGreaterEqual(vc1_txt.count("PMismUFixe=1.10"), 2)
        self.assertGreaterEqual(vc1_txt.count("Point_7=80.0,0.55000"), 2)
        self.assertGreaterEqual(vc1_txt.count("Resistivity=28.000"), 2)

        # 4) fit_3d_area sums mixed orientations (NoOrientation + NoOrientation2) + blocks distinct unreadable DB PANs
        self._seed_project(
            "MixedShd.PRJ",
            orientations=[
                {"id": 1, "field_type": "Sheds", "tilt_deg": 20.0, "azimuth_deg": 0.0, "pitch_m": 6.0, "collector_width_m": 2.2, "shed_count": 4},
                {"id": 2, "field_type": "Sheds", "tilt_deg": 20.0, "azimuth_deg": 180.0, "pitch_m": 6.0, "collector_width_m": 2.2, "shed_count": 4},
            ],
            subarrays=[
                {"subarray_id": 1, "orientation_id": 1, "comment": "S1", "pan_name": "OldMod_450W.PAN", "ond_name": "OldInv_50kW.OND", "n_mod_serie": 20, "n_string_ch": 6, "n_inverter": 1, "n_inv_mppt": 2, "independent_mppt": True, "pnom_ac_in_mppt": 25.0},
                {"subarray_id": 2, "orientation_id": 2, "comment": "S2", "pan_name": "OldMod_450W.PAN", "ond_name": "OldInv_50kW.OND", "n_mod_serie": 20, "n_string_ch": 6, "n_inverter": 1, "n_inv_mppt": 2, "independent_mppt": True, "pnom_ac_in_mppt": 25.0},
            ],
            shading_lines=synthesize_ground_dome_shading(
                shed_count=6, pitch_m=5.5, tilt_deg=10.0, azimuth_deg=-90.0,
                module_rows=1, module_columns=20, module_width_m=1.05, module_length_m=2.10,
                front_orient_id=1, back_orient_id=2,
            ),
        )
        fit_res = run_engineering_task(
            self.cli, self.store,
            source_project="MixedShd.PRJ", source_variant="VC0",
            new_project="MixedShd_Fit.PRJ", new_variant="VC1",
            objective="Mixed orient fit 3d area", year=2024, nominal_dc_power_kw=120.0, power_source="source",
            changes={
                "components": {"pan_name": "NewMod_580W.PAN"},
                "auto_resize": {"fit_3d_area": True},
                "scene_conflict_policy": "keep_with_warning",
            },
            dry_run=True,
        )
        self.assertEqual(fit_res["status"], "ready", fit_res)
        self.assertEqual(set(fit_res["repower_plan"]["scene"]["collector_area_by_orient_m2"]), {1, 2})

        self._seed_project(
            "MultiDb.PRJ",
            orientations=[{"id": 1, "field_type": "Sheds", "tilt_deg": 20.0, "azimuth_deg": 0.0, "pitch_m": 6.0, "collector_width_m": 2.2, "shed_count": 4}],
            subarrays=[
                {"subarray_id": 1, "orientation_id": 1, "comment": "D1", "pan_name": "OldMod_450W.PAN", "ond_name": "OldInv_50kW.OND", "n_mod_serie": 20, "n_string_ch": 6, "n_inverter": 1, "n_inv_mppt": 2, "independent_mppt": True, "pnom_ac_in_mppt": 25.0},
                {"subarray_id": 2, "orientation_id": 1, "comment": "D2", "pan_name": "OldMod_450W.PAN", "ond_name": "OldInv_50kW.OND", "n_mod_serie": 20, "n_string_ch": 6, "n_inverter": 1, "n_inv_mppt": 2, "independent_mppt": True, "pnom_ac_in_mppt": 25.0},
            ],
        )
        mdb_vc0 = self.ws / "Projects" / "MultiDb.VC0"
        mdb_txt = mdb_vc0.read_text(encoding="utf-8-sig").replace("PVModule=OldMod_450W.PAN", "PVModule=MissingA.PAN", 1).replace("PVModule=OldMod_450W.PAN", "PVModule=MissingB.PAN", 1)
        write_utf8_crlf(mdb_vc0, mdb_txt)
        bad_db = run_engineering_task(
            self.cli, self.store,
            source_project="MultiDb.PRJ", source_variant="VC0",
            new_project="MultiDb_Bad.PRJ", new_variant="VC1",
            objective="Block resize on distinct unreadable DB PANs", year=2024, nominal_dc_power_kw=80.0, power_source="source",
            changes={"auto_resize": {"target_dc_kw": 80.0}},
            dry_run=True,
        )
        self.assertEqual(bad_db["status"], "blocked", bad_db)

        # 5) capex_per_kw_dc=0 accepted + short baseline CSV blocked + TRIAL remaining=1 blocked for fresh A/B
        zero_capex = run_engineering_task(
            self.cli, self.store,
            source_project="VoltCheck.PRJ", source_variant="VC0",
            new_project="ZeroCapex.PRJ", new_variant="VC1",
            objective="Zero repower capex preflight", year=2024, nominal_dc_power_kw=108.0, power_source="source",
            changes={"losses": {"LIDLoss": 1.0}},
            compare_with_baseline=True,
            economics={
                "financial": {"currency": "USD", "project_life_years": 25, "discount_rate_pct": 6.0, "capex_per_kw": 1000.0},
                "tariff": {"mode": "feed_in", "feed_in_tariff": 0.1},
                "capex_per_kw_dc": 0.0,
            },
            dry_run=True,
        )
        self.assertEqual(zero_capex["status"], "ready", zero_capex)

        write_utf8_crlf(
            self.ws / "Results" / "Short.csv",
            "PVsyst export\nProject;VoltCheck.PRJ\nSimulation variant;VoltCheck.VC0\nGeographical Site;Site.SIT\nWeather data;Weather.MET\n\ndate;E_Grid\n;kW\n01/01/24 00:00;0.0\n",
        )
        short_rev = run_engineering_task(
            self.cli, self.store,
            source_project="VoltCheck.PRJ", source_variant="VC0",
            new_project="ShortRev.PRJ", new_variant="VC1",
            objective="Short CSV preflight", year=2024, nominal_dc_power_kw=90.0, power_source="source",
            changes={"losses": {"LIDLoss": 1.0}},
            compare_with_baseline=True, baseline_csv_name="Short.csv", dry_run=True,
        )
        self.assertEqual(short_rev["status"], "blocked", short_rev)

        from unittest import mock
        with mock.patch.object(self.cli, "license_info", return_value={"status": "TRIAL", "remaining_executions": 1}):
            trial_rev = run_engineering_task(
                self.cli, self.store,
                source_project="VoltCheck.PRJ", source_variant="VC0",
                new_project="TrialRev.PRJ", new_variant="VC1",
                objective="TRIAL remaining=1 blocked", year=2024, nominal_dc_power_kw=90.0, power_source="source",
                changes={"losses": {"LIDLoss": 1.0}},
                compare_with_baseline=True, dry_run=True,
            )
            self.assertEqual(trial_rev["status"], "blocked", trial_rev)

        # 6) design_min_temperature_c=0.0 passes string Voc at 0C even when -10C would exceed VAbsMax
        write_utf8_crlf(
            self.ws / "ComposPV" / "Inverters" / "Vmax1080_50kW.OND",
            _ond_text(manufacturer="Lab", model="Vmax1080", pnom_kw=50.0, nb_mppt=2, vmin=500.0, vmax=980.0, vabs=1080.0),
        )
        temp_ok = run_engineering_task(
            self.cli, self.store,
            source_project="VoltCheck.PRJ", source_variant="VC0",
            new_project="Temp0C.PRJ", new_variant="VC1",
            objective="design_min_temperature_c=0.0 honors user temperature", year=2024, nominal_dc_power_kw=108.0, power_source="source",
            changes={
                "components": {"ond_name": "Vmax1080_50kW.OND"},
                "auto_resize": {"target_dc_kw": 90.0, "design_min_temperature_c": 0.0},
            },
            dry_run=True,
        )
        self.assertEqual(temp_ok["status"], "ready", temp_ok)

        # 7) financial.capex_per_kw_dc accepted on wire schema, standalone evaluate_economics, & takes precedence over top-level
        from pvsyst_auto.engineering.economics import evaluate_economics
        from pvsyst_auto.workflows.repower_baseline import resolve_revised_capex
        req_capex = EngineeringRevisionRequest.model_validate({
            "source_project": "VoltCheck.PRJ", "source_variant": "VC0",
            "new_project": "ZeroCapex2.PRJ", "new_variant": "VC1",
            "objective": "Wire schema financial.capex_per_kw_dc", "year": 2024,
            "nominal_dc_power_kw": 100.0, "power_source": "source",
            "changes": {"losses": {"LIDLoss": 1.0}},
            "compare_with_baseline": True,
            "economics": {"financial": {"capex_per_kw_dc": 1000.0}, "capex_per_kw_dc": 0.0},
        })
        self.assertEqual(req_capex.economics.financial.capex_per_kw_dc, 1000.0)
        self.assertAlmostEqual(
            resolve_revised_capex(
                {"financial": {"capex_per_kw_dc": 1000.0}, "capex_per_kw_dc": 0.0}, 100.0,
            ),
            100000.0,
        )
        standalone_econ = evaluate_economics(
            workspace=None,
            scenarios=[{"label": "A", "installed_dc_kw": 100.0, "annual_yield_kwh": 150000.0}],
            financial={"currency": "USD", "project_life_years": 25, "discount_rate_pct": 6.0, "capex_per_kw_dc": 1000.0},
            tariff={"mode": "feed_in", "feed_in_tariff": 0.1},
        )
        self.assertEqual(standalone_econ["scenarios"][0]["financials"]["capex_total"], 100000.0)


if __name__ == "__main__":
    unittest.main()
