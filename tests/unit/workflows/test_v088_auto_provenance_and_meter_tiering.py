"""Companion run discovery is descriptive unless strict run verification succeeds."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pvsyst_auto.api.results import MeterComparisonRequest
from pvsyst_auto.engineering.meter_comparison import compare_meter
from pvsyst_auto.results import fingerprint
from pvsyst_auto.workflows._report_meter import build_meter_report_bundle
from pvsyst_auto.workflows._run_evidence import evaluate_run_gate
from pvsyst_auto.workflows.optimize import run_feasibility_study
from tests.unit.core.test_verification_gate import _write_clean_csv
from tests.unit.workflows.test_simulation import _setup_workspace


class CompanionEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.ws, _, self.cli, self.store = _setup_workspace(self)
        self.folder = self.ws / "Results"
        self.csv = self.folder / "Output.csv"
        self.csv.write_text("Project;Plant.PRJ\nSimulation variant;Plant.VC1\nWeather data;weather.MET\n")
        self.pan = self.store.components._path("PAN", "module.PAN")
        self.ond = self.store.components._path("OND", "inverter.OND")
        self.met = self.ws / "Meteo/weather.MET"
        self.pan_source = {"sha256": fingerprint(self.pan), "synthesized": True}
        self.sidecar(self.pan, self.pan_source)
        self.sidecar(self.ond, {"sha256": fingerprint(self.ond), "provenance":
                     [{"reference_match": True, "sourceID": "data", "locator": "p2"}]})
        self.sidecar(self.met, {"sha256": fingerprint(self.met), "source_type": "reanalysis_era5"})
        self.rec = {"request": {"new_project": "Plant.PRJ", "variant": "VC1"}, "status": "completed",
                    "artifacts": {"csv": "output.CSV"}, "output_guards": {"csv": fingerprint(self.csv)},
                    "inputs": {key: {"path": str(path), "sha256": fingerprint(path)}
                               for key, path in (("PAN", self.pan), ("OND", self.ond), ("met_name", self.met))}}

    def sidecar(self, asset, record):
        (self.folder / (asset.name + ".sources.json")).write_text(json.dumps(record))

    def save(self, name="plant_house_task.json"):
        path = self.folder / name
        path.write_text(json.dumps(self.rec), encoding="utf8")
        return path

    def gate(self, **kwargs):
        return evaluate_run_gate({"status": "ok", "findings": [], "evaluated_rule_count": 12, "rows": 8760,
                                  "step_minutes": 60}, store=self.store, csv_path=self.csv,
                                 **{"project": "Plant.PRJ", "variant": "vc1", **kwargs})

    def test_house_design_annual_and_same_stem(self):
        for name in ("plant_house_task.json", "plant_design_v1.json", "Plant_annual_2024.json", "Output.json"):
            with self.subTest(name=name):
                path = self.save(name)
                gate = self.gate(provenance={"weather_source": "measured"})
                self.assertEqual(gate["traffic_light"], "yellow")
                self.assertEqual((gate["manifest_name"], gate["auto_discovered_manifest"]), (name, True))
                bound = gate["bound_inputs"]
                self.assertEqual(bound["weather_source"], "reanalysis_era5")
                self.assertEqual([c["trust_tier"] for c in bound["components"]], ["synthesized", "datasheet_verified"])
                self.assertNotIn("not bound to this simulation run", str(gate["assumptions_disclosure"]))
                path.unlink()

    def test_needs_review_and_proxy_do_not_establish_green(self):
        self.rec["status"] = "needs_review"
        self.rec["inputs"]["OND"]["library"] = "builtin"
        self.save()
        gate = self.gate()
        self.assertEqual(gate["traffic_light"], "yellow")
        self.assertEqual(gate["bound_inputs"]["components"][1]["trust_tier"], "builtin_proxy")
        self.assertIn("needs_review", str(gate["assumptions_disclosure"]))

    def test_datasheet_requires_both_citation_fields(self):
        self.save()
        ref = dict(reference_match=True, sourceID="data", locator="p2")
        for invalid in ({"sourceID": "  "}, {"locator": 2}):
            with self.subTest(invalid=invalid):
                self.sidecar(self.ond, {"sha256": fingerprint(self.ond), "provenance": [ref, ref | invalid]})
                self.assertEqual(self.gate()["bound_inputs"]["components"][1]["trust_tier"], "unverified")

    def test_actual_house_plan_component_refs_and_weather_mode(self):
        del self.rec["inputs"]
        self.rec["plan"] = {"met": self.met.name, "component_references":
                           {"PAN": [self.pan.name], "OND": self.ond.name}}
        self.rec["design_evidence"] = {"weather": {"mode": "open_meteo"}}
        self.save()
        bound = self.gate()["bound_inputs"]
        self.assertEqual([c["name"] for c in bound["components"]], [self.pan.name, self.ond.name])
        self.assertEqual(bound["weather_source"], "reanalysis_era5")

    def test_symlink_is_not_a_companion_manifest(self):
        external = self.ws / "other.json"
        external.write_text(json.dumps(self.rec))
        link = self.folder / "plant_house_task.json"
        try:
            link.symlink_to(external)
        except OSError:
            self.skipTest("Creating a symlink requires Windows developer mode or elevated rights")
        self.assertIsNone(self.gate()["bound_inputs"])

    def test_stale_hash_in_either_guard_fails_closed(self):
        for field in ("output_guards", "result_files"):
            self.rec[field] = {"csv": {"sha256": "f" * 64}}
            self.save()
            gate = self.gate()
            self.assertIsNone(gate["bound_inputs"])
            self.assertIn("Stale run CSV", str(gate["assumptions_disclosure"]))
            self.assertNotEqual(gate["traffic_light"], "green")
            del self.rec[field]

    def test_house_reuse_requires_both_hashes_for_verified_binding(self):
        digest = fingerprint(_write_clean_csv(self.csv))
        self.rec.update(native_consumption_verified=True, variant="VC1", artifacts={"csv": self.csv.name},
                        request={"new_project": "Template.PRJ"}, output_guards={"csv": digest}, guards=123)
        spec = dict(study_name="Reuse", installed_dc_kw=100, house_run_manifest=self.save().name)
        partial = run_feasibility_study(self.cli, self.store, spec=spec)["house_run_binding"]
        self.assertEqual(partial["historical_binding_status"], "historical_binding_unavailable")
        self.assertEqual(partial["repricing_basis"]["verified_csv_sha256"], digest)
        self.rec["guards"] = {"native_variant": fingerprint(self.ws / "Projects/Template.VC1")}
        self.save()
        complete = run_feasibility_study(self.cli, self.store, spec=spec)["house_run_binding"]
        self.assertEqual(complete["historical_binding_status"], "verified_run_hashes")

    def test_ambiguous_wrong_identity_and_explicit_bad_name(self):
        self.save()
        self.assertIsNone(self.gate(project="Elsewhere.PRJ")["bound_inputs"])
        self.assertIsNone(self.gate(variant="VC2")["bound_inputs"])
        self.assertIsNone(self.gate(provenance={"run_manifest_name": "missing.json"})["bound_inputs"])
        self.save("plant_design2.json")
        self.assertIn("Ambiguous", str(self.gate()["assumptions_disclosure"]))

    def test_external_and_oversized_artifacts_are_not_bound(self):
        path = self.save()
        path.write_bytes(b" " * (5 * 1024 * 1024) + b"{}")
        self.assertIsNone(self.gate()["bound_inputs"])
        for saved in (str(self.ws / self.csv.name), "Results/../" + self.csv.name):
            self.rec["artifacts"]["csv"] = saved
            self.save()
            self.assertIsNone(self.gate()["bound_inputs"])

    def test_native_csv_identity_cannot_be_overridden_by_matching_hash(self):
        self.csv.write_text("Project;Elsewhere.PRJ\n")
        self.rec["output_guards"]["csv"] = fingerprint(self.csv)
        self.save()
        gate = self.gate()
        self.assertIsNone(gate["bound_inputs"])
        self.assertIn("contradicts native CSV project", str(gate["assumptions_disclosure"]))

    def test_revision_verification_failure_has_no_relaxed_fallback(self):
        self.rec["operation"] = "engineering_revision"
        self.save("Output.json")
        with patch("pvsyst_auto.workflows._run_evidence._resolve_inputs", side_effect=ValueError("stale asset")):
            self.assertIsNone(self.gate()["bound_inputs"])

    def test_synthetic_native_weather_overrides_measured_sidecar(self):
        self.met.write_text("TypeM = Synthetic\n")
        self.rec["inputs"]["met_name"]["sha256"] = fingerprint(self.met)
        self.sidecar(self.met, {"sha256": fingerprint(self.met), "source_type": "measured",
                                "sourceID": "owner", "locator": "series"})
        self.save()
        self.assertEqual(self.gate()["bound_inputs"]["weather_source"], "synthetic")

    def test_relative_result_and_optional_guards_preserve_matching_evidence(self):
        self.rec["artifacts"]["csv"] = "Results/" + self.csv.name
        for asset in self.rec["inputs"].values():
            asset["sha256"] = asset["sha256"].upper()
        guards = {"bad\0key": "ignored", "csv": fingerprint(self.csv)}
        for key, other in (("output_guards", "result_files"), ("result_files", "output_guards")):
            self.rec[key], self.rec[other] = guards, None
            self.save()
            bound = self.gate()["bound_inputs"]
            self.assertEqual(bound["csv_binding"], "verified_sha256")
            self.assertEqual(bound["weather_source"], "reanalysis_era5")
            self.assertEqual(bound["components"][1]["trust_tier"], "datasheet_verified")

    def test_unnormalized_or_short_path_alias_discovers_companion(self):
        aliased_csv = self.ws / "Meteo" / ".." / "Results" / self.csv.name
        self.assertNotEqual(aliased_csv.absolute().parent, aliased_csv.resolve().parent)
        self.assertEqual(aliased_csv.resolve(), self.csv.resolve())
        self.rec["artifacts"]["csv"] = str(aliased_csv)
        self.rec["output_guards"] = {str(aliased_csv): fingerprint(self.csv)}
        self.save("plant_house_task.json")
        diag = {"status": "ok", "findings": [], "evaluated_rule_count": 12, "rows": 8760, "step_minutes": 60}
        gate = evaluate_run_gate(diag, store=self.store, csv_path=aliased_csv, project="Plant.PRJ", variant="VC1")
        self.assertEqual((gate["manifest_name"], gate["auto_discovered_manifest"]), ("plant_house_task.json", True))
        self.assertEqual(gate["bound_inputs"]["csv_binding"], "verified_sha256")
        self.assertEqual(self.gate()["bound_inputs"]["csv_sha256"], fingerprint(self.csv))


class MeterEvidenceTests(unittest.TestCase):
    def test_unverified_declared_and_incomplete(self):
        with TemporaryDirectory() as tmp:
            sim, meter = Path(tmp) / "native.csv", Path(tmp) / "readings.csv"
            header = "Simulation:;Hourly values\ndate;E_Grid\n;kW\n"
            row = "01/01/25 00:00;11\n"
            sim.write_text(header + row + "01/01/25 01:00;22\n")
            meter.write_text("time,value\n2025-01-01T00:00Z,10\n2025-01-01T01:00Z,20\n")
            base = dict(csv_name=meter.name, boundary="grid_ac", timestamp_column="time", value_column="value",
                        unit="kWh", step_minutes=60, timestamp_label="start", timezone="UTC", simulation_timezone="UTC")

            def compare(**scopes):
                return compare_meter(sim, meter, "Results", MeterComparisonRequest(**base, **scopes))

            raw = compare()
            self.assertEqual(raw["evidence_tier"], "statistical_only_unverified_scope")
            self.assertFalse(raw["field_validation_eligible"])
            raw["seasonal_bias"] = [{"season": "winter", "signed_bias_pct": 10}]
            bundle = build_meter_report_bundle(meter_comparison=raw)
            panel = bundle.comparison
            self.assertEqual((bundle.overall_status, panel.status), ("descriptive_only", "descriptive_only"))
            self.assertEqual(panel.signed_bias_pct, 10)
            self.assertGreater(panel.nrmse_pct, 0)
            self.assertEqual(panel.seasonal_bias[0]["season"], "winter")
            self.assertTrue(panel.warnings)
            self.assertEqual(panel.reason, "Statistical comparison only: physical meter scope not declared; field accuracy not assessed")
            self.assertEqual(build_meter_report_bundle(meter_comparison={**raw, "paired_intervals": 0}).comparison.status, "not_assessed")
            self.assertEqual(build_meter_report_bundle(meter_comparison={**raw, "status": "blocked"}).comparison.status, "blocked")
            scopes = dict.fromkeys(("simulation_scope", "meter_scope"), {"kind": "project", "id": "plant"})
            declared = compare(**scopes)
            self.assertEqual(declared["evidence_tier"], "declared_scope_comparison")
            self.assertFalse(declared["field_validation_eligible"])
            self.assertEqual(declared["field_validation"]["status"], "descriptive_only")
            self.assertEqual(build_meter_report_bundle(meter_comparison=declared).comparison.status, "descriptive_only")
            sim.write_text(header + row + "01/01/25 02:00;22\n")
            self.assertFalse(compare(**scopes)["field_validation_eligible"])
