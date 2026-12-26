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
from tests._fixtures import FakeCliBase, write_utf8_crlf
from tests.unit.workflows.test_v052_scene_and_wiring import _geneva_workspace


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


def _ground_workspace(test: unittest.TestCase) -> Path:
    ws = _geneva_workspace(test)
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
    return ws


def _seed_workspace(test: unittest.TestCase) -> tuple[Path, VariantStore, FakeCliBase]:
    ws = _ground_workspace(test)
    comps = ComponentStore(ws)
    store = VariantStore(ws, comps)
    cli = FakeCliBase(ws, version="8.1.7")
    return ws, store, cli


class CouplingRefusalAndPartitionTests(unittest.TestCase):
    def test_incompatible_zones_cannot_be_partitioned(self):
        sheds = {"name": "A", "scope": "ground_sheds", "target_dc_kw": 200.0}
        tracker = {"name": "B", "scope": "ground_tracker", "target_dc_kw": 200.0}
        shared = [dict(sheds, name=name, target_dc_kw=100.0, inverter_group_id=1) for name in ("A", "B")]
        overlapping = [
            dict(sheds, name=name, target_dc_kw=100.0, ground_layout={"site_polygon": [
                [left, 0], [left + 50, 0], [left + 50, 50], [left, 50],
            ]}) for name, left in (("A", 0), ("B", 40))
        ]
        for reason, zones, options in (
            ("single", [sheds, tracker], {"variant_policy": "single"}),
            ("shared inverter", shared, {}),
            ("overlap", overlapping, {}),
            ("transformer", [sheds, tracker], {"transformers": {"mv_iron_loss_kw": 2.5}}),
            ("AC limit", [dict(sheds, grid_ac_limit_kw=300.0), tracker], {}),
        ):
            with self.subTest(reason=reason):
                shards, diagnostics, _ = analyze_and_partition({
                    "new_project": "Plant.PRJ", "variant_policy": "independent", "zones": zones, **options,
                })
                self.assertIsNone(shards)
                if reason == "overlap":
                    self.assertIn(reason, diagnostics[0].message.lower())
                else:
                    self.assertEqual(diagnostics[0].category, BACKEND_UNSUPPORTED)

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
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        tmp = Path(folder.name)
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
        _, store, cli = _seed_workspace(self)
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
