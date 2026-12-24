"""v0.89: transport projections must not erase evidence or mislabel greenfield archives."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from pvsyst_auto.api import simulation
from pvsyst_auto.api.schemas import HouseTaskRequest, SingleDesignRequest
from pvsyst_auto.engineering._loss_provenance import build_loss_provenance
from pvsyst_auto.workflows._package_result import compact_execution
from pvsyst_auto.workflows.engineering_delivery import build_delivery
from tests._fixtures import init_full_workspace


def house_result(dry_run):
    return {
        "operation": "house_task", "status": "ready" if dry_run else "completed",
        "phase": "initialized" if dry_run else "completed", "dry_run": dry_run,
        "native_consumption_verified": not dry_run, "working_project": "Delivery.PRJ",
        "working_variant": "VC1", "design_digest": "a" * 64, "warnings": [], "issues": [],
        "metrics": {"grid_energy_kwh": 85400} if not dry_run else {},
        "exported_columns": ["GlobInc", "E_Grid"], "loss_provenance": build_loss_provenance({}, flow="rooftop"),
        "auto_layout_summary": {"total_modules": 312, "target_dc_kw": 75},
        "scene_preflight": {"orientation_count": 2, "installed_ac_kw": 60},
        "wiring_summary": {"total_strings": 24},
        "plan": {"nominal_dc_kw": 73.32, "obstacles": [], "pv_tables": 12},
        "roof_evidence": {"module_mapping": {"modules": [{"id": i} for i in range(312)]}},
        "preview": {"mesh": {"vertices": [[1, 2, 3]] * 4000}},
    }


def house_spec():
    return HouseTaskRequest(
        source_project="A.PRJ", source_variant="VC0", new_project="Delivery.PRJ", variant_name="Test",
        year=2024, delivery_zip="house.zip", report_pdf=False,
        house={"kind": "mesh", "meshes": [{"name": "r", "vertices": [[0, 0, 0], [1, 0, 0], [0, 1, 0]],
                                          "triangles": [[0, 1, 2]]}]},
        layout={"module_rows": 1, "module_columns": 1, "orientation": "landscape", "row_spacing_m": 0,
                "column_spacing_m": 0, "origin_m": [0, 0, 0], "roof_mesh": "r"},
    )


class CompactDeliveryTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.ws = init_full_workspace(Path(temp.name))
        self.store = SimpleNamespace(workspace=self.ws, components=None)
        for name in ("cli", "variant_store"):
            binding = patch.object(simulation, name, return_value=self.store)
            binding.start()
            self.addCleanup(binding.stop)

    def assert_flags(self, receipt):
        self.assertEqual(receipt["package_kind"], "greenfield_engineering_delivery")
        self.assertIs(receipt["replay_cli_supported"], False)

    def assert_house(self, out, raw):
        self.assert_flags(out["delivery"])
        for key in ("working_variant", "metrics", "loss_provenance", "exported_columns", "design_digest"):
            self.assertEqual(out[key], raw[key], key)
        shared = {"module_count": 312, "table_count": 12, "string_count": 24, "installed_dc_kw": 73.32,
                  "installed_ac_kw": 60, "dc_ac_ratio": 1.222}
        for key, fields in (("scene_summary", {**shared, "orientation_count": 2, "obstacle_count": 0}),
                            ("capacity_summary", {**shared, "target_dc_kw": 75})):
            for field, value in fields.items():
                self.assertEqual(out[key][field], value, f"{key}.{field}")
        self.assertFalse({"preview", "roof_evidence", "plan"}.intersection(out))
        self.assertNotIn("vertices", json.dumps(out))
        self.assertLess(len(json.dumps(out).encode("utf-8")), 8000)

    def test_public_house_planned_delivery(self):
        raw = house_result(True)
        before = deepcopy(raw)
        with patch("pvsyst_auto.workflows.house.run_house_task", return_value=raw) as runner:
            result = simulation.pvsyst_run_house_task(house_spec())
        self.assertIs(runner.call_args.kwargs["verbose"], True)  # full inputs until packaging is done
        self.assert_house(result, before)
        self.assertEqual(result["delivery"]["status"], "planned")
        self.assertFalse((self.ws / "Results/house.zip").exists())
        self.assertEqual(raw, before)

    def test_confirmed_background_house_and_archived_manifest(self):
        raw = house_result(False)
        with patch("pvsyst_auto.workflows.house.run_house_task", return_value=raw) as runner:
            queued = simulation.pvsyst_run_house_task(house_spec(), dry_run=False, confirm=True, background=True)
            deadline = monotonic() + 8
            while True:
                polled = simulation.pvsyst_run_house_task(job_id=queued["job_id"])
                if polled["job_status"] not in ("queued", "running"):
                    break
                if monotonic() >= deadline:
                    self.fail("Background house run did not finish")
                sleep(.02)
        self.assertIs(runner.call_args.kwargs["confirm"], True)
        self.assertEqual(polled["job_status"], "completed", polled)
        result = polled["result"]
        self.assert_house(result, raw)
        # Missing native files in this offline fixture must still be reported as missing.
        self.assertEqual(result["delivery"]["status"], "partial")
        self.assertEqual(result["status"], "needs_review")
        with ZipFile(self.ws / result["delivery"]["artifact"]) as archive:
            self.assert_flags(json.loads(archive.read("manifest.json")))

    def test_planned_and_built_inline_receipts_match_manifest(self):
        args = dict(result=house_result(False), spec={}, filename="inline.zip")
        args["result"]["input_handoff"] = {"status": "needs_review", "declarations": {
            "site": "/roof.csv", "weather": "记录/home/survey/annual.csv", "equipment": "Vendor A / B data.OND"}}
        planned = build_delivery(self.store, **args, dry_run=True)
        self.assert_flags(planned)
        self.assertEqual((planned["status"], planned["artifact"]), ("partial_plan", None))
        built = build_delivery(self.store, **args)
        self.assertEqual(built["status"], "partial", built["issues"])
        with ZipFile(self.ws / built["artifact"]) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            assumptions = json.loads(archive.read("engineering/assumptions.json"))["assumptions_and_gaps"]
            self.assertEqual(assumptions["input_handoff"], {"status": "needs_review", "declarations": {
                "site": "[location omitted]", "weather": "[location omitted]", "equipment": "Vendor A / B data.OND"}})
            self.assert_flags(manifest)
            self.assert_flags(built)
            for key in ("schema", "files", "coverage", "package_complete", "checksum_file"):
                self.assertEqual(built[key], manifest[key])

    def test_existing_summaries_keep_small_labels_not_coordinates(self):
        raw = house_result(True)
        raw["scene_summary"] = {"label": "rooftop", "vertices": [[1, 2, 3]] * 1000}
        raw["capacity_summary"] = {"sizing_basis": "as built", "inverter_count": 6}
        result = compact_execution(raw)
        self.assertEqual(result["scene_summary"]["label"], "rooftop")
        self.assertEqual(result["capacity_summary"]["sizing_basis"], "as built")
        self.assertEqual(result["capacity_summary"]["inverter_count"], 6)
        self.assertNotIn("vertices", result["scene_summary"])
        self.assertNotIn("scene_summary", compact_execution({"scene_summary": {"vertices": [[1, 2, 3]]}}))

    def test_public_design_only_deduplicates_equal_mirrors_in_compact_mode(self):
        spec = SingleDesignRequest(new_project="Delivery.PRJ", year=2024)
        keys = ("design_evidence", "loss_provenance", "physical_effects", "selected", "scene_summary", "metrics",
                "exported_columns", "utility_summary", "design_summary", "weather_comparison")
        mirrors = {key: {"value": i} for i, key in enumerate(keys)}
        detail = {**deepcopy(mirrors), "only_here": 42, "status": "ready"}
        raw = {**mirrors, "status": "ready", "preview": {"simulation": detail, "other": deepcopy(detail)}}
        for verbose in (False, True):
            with self.subTest(verbose=verbose), patch.object(simulation, "simulate_design", return_value=deepcopy(raw)):
                out = simulation.pvsyst_simulate_design(spec, verbose=verbose)
                self.assertEqual(out["preview"]["simulation"], detail if verbose else {"only_here": 42, "status": "ready"})
                self.assertEqual(out["preview"]["other"], detail)
                self.assertEqual({k: out[k] for k in keys}, mirrors)
        different = {**detail, "metrics": {"another_run": 0}, "selected": None, "design_evidence": {"value": False}}
        raw["preview"]["simulation"] = different
        del raw["selected"]
        with patch.object(simulation, "simulate_design", return_value=deepcopy(raw)):
            out = simulation.pvsyst_simulate_design(spec)
        self.assertEqual(out["preview"]["simulation"],
                         {"only_here": 42, "status": "ready", "metrics": {"another_run": 0}, "selected": None,
                          "design_evidence": {"value": False}})

    def test_delivery_builder_sees_full_design_before_projection(self):
        spec = SingleDesignRequest(new_project="Delivery.PRJ", year=2024, delivery_zip="ground.zip")
        ledger = {"checked": True}
        raw = {"status": "completed", "native_consumption_verified": True, "loss_provenance": ledger,
               "preview": {"simulation": {"loss_provenance": dict(ledger), "nested_only": "internal evidence"}}}
        with patch.object(simulation, "simulate_design", return_value=deepcopy(raw)) as runner, \
                patch("pvsyst_auto.workflows._package_result.build_delivery", return_value={
                    "status": "created", "artifact": "Results/ground.zip", "package_complete": True}) as builder:
            result = simulation.pvsyst_simulate_design(spec, dry_run=False)
        self.assertIs(runner.call_args.kwargs["verbose"], True)
        self.assertEqual(builder.call_args.kwargs["result"]["preview"], raw["preview"])
        self.assertEqual(result["loss_provenance"], ledger)
        self.assertNotIn("preview", result)
        self.assert_flags(result["delivery"])
