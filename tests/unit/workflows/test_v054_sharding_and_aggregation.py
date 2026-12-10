"""Offline contract tests for v0.54.0 coupling-aware multi-variant sharding and hourly aggregation."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest

from pvsyst_auto.api.schemas import SingleDesignRequest
from pvsyst_auto.components.single_diode import synthesize_ond_from_datasheet, synthesize_pan_from_datasheet
from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.modeling.aggregate import aggregate_shard_csvs
from pvsyst_auto.modeling.diagnostics import BACKEND_UNSUPPORTED
from pvsyst_auto.modeling.partition import analyze_and_partition
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.workflows.design import simulate_design
from tests._fixtures import FakeCliBase, init_workspace, write_utf8_crlf


def _write_synthetic_pvsyst_csv(
    path: Path,
    *,
    year: int = 2024,
    dc_kw: float,
    pr: float = 0.82,
    peak_globinc_kw_m2: float = 0.85,
) -> Path:
    start = datetime(year, 1, 1, 0, 0)
    n_hours = 8784 if (year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)) else 8760
    lines = [
        f"PVsyst synthetic shard;{path.stem};",
        "Simulation;",
        "",
        "date;GlobInc;GlobEff;EArray;E_Grid;IL_Pmax;PR",
        ";kWh/m2;kWh/m2;kWh;kWh;kWh;ratio",
    ]
    for h in range(n_hours):
        dt = start + timedelta(hours=h)
        hr = dt.hour
        if 6 <= hr <= 18:
            g = peak_globinc_kw_m2 * (1.0 - abs(hr - 12) / 7.0)
            ge = g * 0.96
            eg = dc_kw * g * pr
            ea = eg / 0.97
            il = 0.01 * eg
            step_pr = eg / (dc_kw * g) if g > 0 else 0.0
        else:
            g = ge = eg = ea = il = step_pr = 0.0
        lines.append(f"{dt.strftime('%d/%m/%y %H:%M')};{g:.6f};{ge:.6f};{ea:.6f};{eg:.6f};{il:.6f};{step_pr:.6f}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _seed_workspace() -> tuple[Path, VariantStore, FakeCliBase]:
    root = Path(tempfile.mkdtemp(prefix="pvsyst_v054_"))
    ws = init_workspace(root / "PVsyst8.1_Data")
    pan = synthesize_pan_from_datasheet(
        manufacturer="LabPV", model="Mono550", pnom_w=550.0,
        isc_a=13.9, voc_v=49.8, imp_a=13.1, vmp_v=42.0,
        width_m=1.134, height_m=2.278,
    )[0]
    ond = synthesize_ond_from_datasheet(
        manufacturer="LabInv", model="Inv100K", pnom_ac_kw=100.0, pmax_ac_kw=110.0,
        vmpp_min_v=250.0, vmpp_max_v=950.0, vabs_max_v=1100.0,
        nb_mppt=8, nb_inputs=16, idc_max_a=240.0, effic_max_pct=98.6, effic_euro_pct=98.2,
    )[0]
    write_utf8_crlf(ws / "ComposPV" / "PVmodules" / "LabPV_550W.PAN", pan)
    write_utf8_crlf(ws / "ComposPV" / "Inverters" / "LabInv_100kW.OND", ond)
    write_utf8_crlf(
        ws / "Sites" / "Geneva.SIT",
        "PVObject_=pvSite\n  Version=8.1.7\n  Site=Geneva\n  Country=CH\n  Latitude=46.2\n  Longitude=6.15\n  Altitude=400.0\n  TimeZone=1.0\nEnd of PVObject pvSite\n",
    )
    write_utf8_crlf(
        ws / "Meteo" / "Geneva.MET",
        "PVObject_=pvMeteo\n  Version=8.1.7\n  Comment=Synthetic\n  Site=Geneva\n  Year=2024\n"
        + "\n".join(f"2024/{m:02d}/01 00:00,0,20" for m in range(1, 13))
        + "\nEnd of PVObject pvMeteo\n",
    )
    comps = ComponentStore(ws)
    store = VariantStore(ws, comps)
    cli = FakeCliBase(ws, version="8.1.7")
    return ws, store, cli


class CouplingRefusalAndPartitionTests(unittest.TestCase):
    def test_refuses_multi_zone_under_single_policy(self):
        shards, diags, _ = analyze_and_partition({
            "new_project": "Plant.PRJ",
            "variant_policy": "single",
            "zones": [
                {"name": "Z1", "scope": "ground_sheds", "target_dc_kw": 200.0},
                {"name": "Z2", "scope": "ground_tracker", "target_dc_kw": 200.0},
            ],
        })
        self.assertIsNone(shards)
        self.assertEqual(diags[0].category, BACKEND_UNSUPPORTED)

    def test_refuses_shared_inverter_overlapping_polygons_transformers_and_ac_bess(self):
        # Shared inverter group
        s1, d1, _ = analyze_and_partition({
            "new_project": "P1.PRJ",
            "variant_policy": "independent",
            "zones": [
                {"name": "A", "scope": "ground_sheds", "target_dc_kw": 100.0, "inverter_group_id": 1},
                {"name": "B", "scope": "ground_sheds", "target_dc_kw": 100.0, "inverter_group_id": 1},
            ],
        })
        self.assertIsNone(s1)
        self.assertEqual(d1[0].category, BACKEND_UNSUPPORTED)

        # Overlapping site polygons (cross-zone shading)
        s2, d2, _ = analyze_and_partition({
            "new_project": "P2.PRJ",
            "variant_policy": "independent",
            "zones": [
                {"name": "A", "scope": "ground_sheds", "target_dc_kw": 100.0, "ground_layout": {"site_polygon": [[0, 0], [50, 0], [50, 50], [0, 50]]}},
                {"name": "B", "scope": "ground_sheds", "target_dc_kw": 100.0, "ground_layout": {"site_polygon": [[40, 0], [90, 0], [90, 50], [40, 50]]}},
            ],
        })
        self.assertIsNone(s2)
        self.assertIn("overlap", d2[0].message.lower())

        # Shared plant MV transformer
        s3, d3, _ = analyze_and_partition({
            "new_project": "P3.PRJ",
            "variant_policy": "independent",
            "transformers": {"mv_iron_loss_kw": 2.5},
            "zones": [
                {"name": "A", "scope": "ground_sheds", "target_dc_kw": 200.0},
                {"name": "B", "scope": "ground_tracker", "target_dc_kw": 200.0},
            ],
        })
        self.assertIsNone(s3)
        self.assertEqual(d3[0].category, BACKEND_UNSUPPORTED)

        # Shared AC BESS / grid AC limit
        s4, d4, _ = analyze_and_partition({
            "new_project": "P4.PRJ",
            "variant_policy": "independent",
            "zones": [
                {"name": "A", "scope": "ground_sheds", "target_dc_kw": 200.0, "grid_ac_limit_kw": 300.0},
                {"name": "B", "scope": "ground_tracker", "target_dc_kw": 200.0},
            ],
        })
        self.assertIsNone(s4)
        self.assertEqual(d4[0].category, BACKEND_UNSUPPORTED)

    def test_auto_shards_ten_orientations_into_two_independent_variants(self):
        sub_orients = [{"tilt": 15.0 + i, "azimuth": -40.0 + 10.0 * i, "weight": 1.0} for i in range(10)]
        shards, diags, meta = analyze_and_partition({
            "scope": "ground_sheds",
            "new_project": "TenOrient.PRJ",
            "target_dc_kw": 1000.0,
            "variant_policy": "independent",
            "ground_layout": {"sub_orientations": sub_orients},
        })
        self.assertEqual(diags, [])
        self.assertEqual(meta["trigger"], "sub_orientations_gt_8")
        self.assertEqual(len(shards), 2)
        self.assertEqual(len(shards[0]["spec"]["ground_layout"]["sub_orientations"]), 8)
        self.assertEqual(len(shards[1]["spec"]["ground_layout"]["sub_orientations"]), 2)
        self.assertAlmostEqual(shards[0]["spec"]["target_dc_kw"], 800.0, places=3)
        self.assertAlmostEqual(shards[1]["spec"]["target_dc_kw"], 200.0, places=3)


class HourlyAggregationTests(unittest.TestCase):
    def test_aggregate_shard_csvs_conserves_energy_and_recomputes_weighted_pr(self):
        tmp = Path(tempfile.mkdtemp(prefix="pvsyst_agg_"))
        csv_a = _write_synthetic_pvsyst_csv(tmp / "zone_a.csv", year=2024, dc_kw=200.0, pr=0.80, peak_globinc_kw_m2=0.80)
        csv_b = _write_synthetic_pvsyst_csv(tmp / "zone_b.csv", year=2024, dc_kw=300.0, pr=0.85, peak_globinc_kw_m2=0.90)
        merged = tmp / "merged.csv"

        out = aggregate_shard_csvs(
            [
                {"csv": csv_a, "dc_kw": 200.0, "collector_area_m2": 950.0},
                {"csv": csv_b, "dc_kw": 300.0, "collector_area_m2": 1400.0},
            ],
            merged_csv_path=merged,
            year=2024,
            project_label="TwoZone",
        )
        self.assertTrue(merged.is_file())
        self.assertEqual(out["hourly_rows"], 8784)
        self.assertAlmostEqual(out["total_dc_kw"], 500.0, places=3)
        # Verify exact energy-weighted PR = (200*0.80*0.80 + 300*0.90*0.85) / (200*0.80 + 300*0.90)
        expected_pr_pct = (200.0 * 0.80 * 0.80 + 300.0 * 0.90 * 0.85) / (200.0 * 0.80 + 300.0 * 0.90) * 100.0
        self.assertAlmostEqual(out["plant_pr_percent"], expected_pr_pct, places=2)
        self.assertAlmostEqual(out["metrics"]["pr_percent"], expected_pr_pct, delta=0.15)
        self.assertIn("area_weighted_globinc_kwh_m2", out)

    def test_simulate_design_sharded_mixed_fixed_and_tracker_dry_run(self):
        _, store, cli = _seed_workspace()
        req = SingleDesignRequest.model_validate({
            "scope": "ground_sheds",
            "new_project": "MixedPlant.PRJ",
            "year": 2024,
            "sizing_mode": "auto_from_components",
            "variant_policy": "independent",
            "module": {"file_name": "LabPV_550W.PAN"},
            "inverter": {"file_name": "LabInv_100kW.OND"},
            "weather": {"mode": "existing", "sit_name": "Geneva.SIT", "met_name": "Geneva.MET"},
            "zones": [
                {
                    "name": "SouthFixed",
                    "scope": "ground_sheds",
                    "target_dc_kw": 220.0,
                    "tilt": 25.0,
                    "azimuth": 0.0,
                    "ground_layout": {"pitch_m": 7.5, "module_rows": 2, "module_orientation": "portrait"},
                },
                {
                    "name": "NorthTracker",
                    "scope": "ground_tracker",
                    "target_dc_kw": 220.0,
                    "ground_layout": {"pitch_m": 6.5, "backtracking": True},
                },
            ],
        })
        res = simulate_design(cli, store, spec=req.model_dump(exclude_none=True), dry_run=True)
        self.assertEqual(res["status"], "ready", res)
        summary = res["sharding_summary"]
        self.assertEqual(summary["variant_policy"], "independent")
        self.assertEqual(summary["coupling_check"], "independent_verified")
        self.assertEqual(summary["shard_count"], 2)
        self.assertGreater(summary["total_dc_kw"], 400.0)
        self.assertEqual([s["zone"] for s in summary["shards"]], ["SouthFixed", "NorthTracker"])


if __name__ == "__main__":
    unittest.main()
