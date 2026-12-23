"""CSV-only variant attribution and signed energy totals at the public result adapters."""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pvsyst_auto.api import results
from pvsyst_auto.engineering.diagnostics import diagnose_simulation_csv
from pvsyst_auto.results import fingerprint, summarize_native_results
from tests.unit.workflows.test_simulation import _setup_workspace


class CsvOnlyAttributionTests(unittest.TestCase):
    def setUp(self):
        self.root, _, _, self.store = _setup_workspace(self)
        self.vc = self.root / "Projects/Template.VC0"
        self.vc.write_text(self.vc.read_text().replace("FieldType=FixedPlane", "FieldType=Sheds\n  Pitch=4.880"))
        self.csv = self.root / "Results/Annual.csv"
        self.csv.write_text("Project;Template.PRJ\nSimulation variant;Template.VC0\n"
                            "Simulation:;Hourly values\ndate;EArray;E_Grid;GlobInc;GlobShd\n;kW;kW;W/m2;W/m2\n"
                            "01/01/25 12:00;20;18;800;400\n01/01/25 13:00;20;18;800;400\n")
        self.record = {"working_project": "Template.PRJ", "working_variant": "VC0",
                       "status": "completed", "artifacts": {"csv": self.csv.name},
                       "met_name": "weather.MET", "result_files": {"csv": fingerprint(self.csv)}}
        for name, ret in (("result_path", self.csv), ("variant_store", self.store)):
            p = patch.object(results, name, return_value=ret)
            p.start()
            self.addCleanup(p.stop)

    def manifest(self, name="Annual.json"):
        (self.csv.parent / name).write_text(json.dumps(self.record))

    def diagnose(self, **options):
        return results.pvsyst_diagnose_results(csv_name=self.csv.name, **options)

    def test_verified_companion_enables_real_geometry_and_both_diagnostic_passes(self):
        self.manifest()
        with patch.object(results, "diagnose_simulation_csv", wraps=diagnose_simulation_csv) as calls:
            diag = self.diagnose(thresholds={"shading_loss_max_pct": 4})
        self.assertEqual(len(calls.call_args_list), 2)
        for call in calls.call_args_list:
            self.assertEqual((call.kwargs["project"], call.kwargs["variant"], call.kwargs["store"]),
                             ("Template.PRJ", "VC0", self.store))
        self.assertTrue(diag["variant_attribution_used"])
        self.assertTrue(next(r for r in diag["coverage"] if r["code"] == "LOAD_NOT_ENABLED")["evaluated"])
        shade = next(r for r in diag["findings"] if r["code"] == "SHADING_LOSS_HIGH")
        self.assertIn("FieldType=Sheds, Pitch=4.880", shade["message"])
        gate = diag["verification_gate"]
        self.assertTrue(gate["auto_discovered_manifest"])
        self.assertEqual(gate["bound_inputs"]["csv_binding"], "verified_sha256")

    def test_bad_hash_and_ambiguous_companions_fail_closed_in_gate(self):
        for reason in ("Stale run CSV", "Ambiguous"):
            with self.subTest(reason=reason):
                if reason == "Ambiguous":
                    self.record["result_files"]["csv"] = fingerprint(self.csv)
                    self.manifest("alternative_design.json")
                else:
                    self.record["result_files"]["csv"] = "0" * 64
                self.manifest()
                diag = self.diagnose()
                self.assertFalse(diag["variant_attribution_used"])
                gate = diag["verification_gate"]
                self.assertIsNone(gate["bound_inputs"])
                self.assertNotEqual(gate["traffic_light"], "green")
                self.assertIn(reason, str(gate["assumptions_disclosure"]))

    def test_missing_manifest_or_variant_preserves_csv_only_diagnosis(self):
        for missing in ("manifest", "variant"):
            with self.subTest(missing=missing):
                if missing == "variant":
                    self.manifest()
                    self.vc.unlink()
                diag = self.diagnose()
                self.assertFalse(diag["variant_attribution_used"])
                self.assertEqual(next(r for r in diag["coverage"] if r["code"] == "LOAD_NOT_ENABLED")["reason"],
                                 "missing_vc0")

    def test_named_manifest_does_not_borrow_context_from_another_csv(self):
        self.manifest("explicit.json")
        provenance = {"run_manifest_name": "explicit.json"}
        self.assertTrue(self.diagnose(provenance=provenance)["variant_attribution_used"])
        self.record["artifacts"]["csv"] = "different.csv"
        self.manifest("explicit.json")
        self.assertFalse(self.diagnose(provenance=provenance)["variant_attribution_used"])


class ResultEnergyTests(unittest.TestCase):
    def test_hourly_and_subhourly_flow_loss_energy_but_not_setpoints(self):
        flows = ("ShdElec", "InvLoss", "IL_Oper", "IL_Vmin", "EArrNom", "EArray", "E_Grid")
        excluded = ("GlobInc", "PR", "T_Amb", "PGridLim")
        names = flows + ("EBatDis",) + excluded
        units = ("kW",) * len(flows) + ("Wh", "W/m²", "ratio", "°C", "kW")
        with TemporaryDirectory() as tmp:
            for step in (60, 15):
                with self.subTest(step=step):
                    path = Path(tmp) / f"results{step}.csv"
                    rows = ["date;" + ";".join(names), ";" + ";".join(units)]
                    for i, weight in enumerate((1, -1, 2, 1)):
                        stamp = datetime(2025, 1, 1) + timedelta(minutes=i * step)
                        values = [weight * (j + 1) for j in range(len(flows))] + [250, 800, 0.9, 20, 100]
                        rows.append(stamp.strftime("%d/%m/%y %H:%M;") + ";".join(map(str, values)))
                    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
                    direct = summarize_native_results(path, names)
                    with patch.object(results, "result_path", return_value=path):
                        self.assertEqual(direct, results.pvsyst_read_results(path.name, ",".join(names)))
                    self.assertEqual(direct["step_minutes"], step)
                    summary = direct["summary"]
                    for j, name in enumerate(flows):
                        expected = 3 * (j + 1) * step / 60
                        self.assertEqual((summary[name]["observed_energy_kwh"], summary[name]["energy_kwh"]),
                                         (expected, expected), name)
                    for field in ("observed_energy_kwh", "energy_kwh"):
                        self.assertEqual(summary["EBatDis"][field], 1)
                        for name in excluded:
                            self.assertIsNone(summary[name][field], name)
