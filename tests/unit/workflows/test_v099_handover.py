"""Synthetic native CSV evidence for signed hourly handover schedules."""
import csv
from datetime import datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from pvsyst_auto.workflows import _native_revision, engineering_delivery
from pvsyst_auto.workflows._handover_constraints import physical_decision
from pvsyst_auto.workflows._handover_documents import engineering_documents
from pvsyst_auto.workflows._handover_files import AssetChanged, Workspace
from pvsyst_auto.workflows._handover_inputs import Inventory
from pvsyst_auto.workflows._handover_scope import add_handover_scope, verify_scope


HOURLY = "engineering/hourly_ac.csv"
MONTHLY = "engineering/monthly_ac.csv"
SCOPE = "engineering/handover_scope.json"
CONTEXT = {"Project": "Hill.PRJ", "Simulation variant": "Hill.VC2"}


def digest(data):
    return sha256(data).hexdigest()


def annual(year=2025, step=60, temperature="°C"):
    lines = ["Project;Hill.PRJ", "Simulation variant;Hill.VC2", f"Simulation:;{step} min values",
             "date;E_Grid;EOutInv" + (";TArray" if temperature is not None else ""),
             ";Wh;kW" + (f";{temperature}" if temperature is not None else "")]
    stamp = datetime(year, 1, 1)
    while stamp.year == year:
        values = "-0.01234;-0.0000006" if stamp.hour < 6 else "821.00111;1.123456789"
        thermal = ";-3.750" if stamp.minute == 0 else ";4.250"
        lines.append(f"{stamp:%d/%m/%y %H:%M};{values}" + (thermal if temperature is not None else ""))
        stamp += timedelta(minutes=step)
    return ("\r\n".join(lines) + "\r\n").encode()


def table(documents, name):
    return list(csv.DictReader(io.StringIO(documents[name].decode("ascii"))))


class HourlyHandoverTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = annual()

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "Results").mkdir()
        self.source = self.root / "Results" / "Study.csv"

    def bind(self, data, year=2025, *, bound=True):
        self.source.write_bytes(data)
        self.inventory = Inventory(Workspace(self.root))
        self.inventory.add("csv", "Results", "Study.csv", ".csv", expected=digest(data) if bound else None)
        self.identity = {"kind": "design", "project": "Hill.PRJ", "variant": "VC2", "year": year}
        self.result = {"year": year, "status": "needs_review", "native_context": CONTEXT,
                       "metrics": {"year": year, "complete_year": True, "sha256": digest(data)}}

    def export(self):
        documents = {}
        summary = add_handover_scope(self.inventory, self.identity, self.result, {}, CONTEXT, documents)
        return summary, documents, json.loads(documents[SCOPE])["roles"]

    def assert_reconciled(self, documents, year):
        hourly = table(documents, HOURLY)
        monthly = table(documents, MONTHLY)
        start = datetime(year, 1, 1)
        self.assertEqual(len(hourly), (datetime(year + 1, 1, 1) - start).days * 24)
        for index, row in enumerate(hourly):
            self.assertEqual(row["timestamp"], str(start + timedelta(hours=index)))
        for column in ("EOutInv_kWh", "E_Grid_kWh"):
            for record in monthly[:-1]:
                total = sum(Decimal(row[column]) for row in hourly if row["timestamp"].startswith(record["period"]))
                self.assertEqual(total.quantize(Decimal("0.000001")), Decimal(record[column]))
            self.assertEqual(sum(Decimal(row[column]) for row in monthly[:-1]), Decimal(monthly[-1][column]))
        return hourly

    def test_signed_precision_temperature_hashes_and_inventory(self):
        self.bind(self.data)
        summary, documents, roles = self.export()
        self.assertIn("hourly_ac", summary)
        self.assertEqual(summary["hourly_ac"], "included")
        self.assertEqual(roles["owner_pdf"]["state"], "missing")
        role = roles["hourly_ac"]
        self.assertEqual(role["evidence"], [{"relative": HOURLY, "sha256": digest(documents[HOURLY])}])
        self.assertEqual(role["source_csv"], "Results/Study.csv")
        self.assertEqual(role["source_sha256"], digest(self.data))
        self.assertEqual(role["channels"]["TArray"]["unit"], "°C")
        self.assertEqual(role["rows"], 8760)
        self.assertEqual(role["year"], 2025)
        entries = [row for row in self.inventory.coverage if row["role"] == "hourly_ac"]
        self.assertEqual([row["relative"] for row in entries if not row["required"]], [HOURLY])
        hourly = self.assert_reconciled(documents, 2025)
        self.assertEqual(Decimal(hourly[0]["EOutInv_kWh"]), Decimal("-0.0000006"))
        self.assertEqual(Decimal(hourly[0]["E_Grid_kWh"]), Decimal("-0.00001234"))
        self.assertEqual(Decimal(hourly[6]["EOutInv_kWh"]), Decimal("1.123456789"))
        self.assertEqual(Decimal(hourly[6]["TArray_degC"]), Decimal("-3.750"))
        self.assertEqual(self.source.read_bytes(), self.data)

    def test_leap_year_combines_power_and_interval_energy_once_per_hour(self):
        self.bind(annual(2024, 30, "degC"), 2024)
        _, documents, roles = self.export()
        self.assertIn(HOURLY, documents.keys())
        hourly = self.assert_reconciled(documents, 2024)
        self.assertEqual(roles["hourly_ac"]["source_step_minutes"], 30)
        self.assertEqual(roles["hourly_ac"]["step_minutes"], 60)
        self.assertEqual(roles["monthly_ac"]["rows"], 17568)
        self.assertEqual(Decimal(hourly[6]["E_Grid_kWh"]), Decimal("1.64200222"))
        self.assertEqual(Decimal(hourly[6]["EOutInv_kWh"]), Decimal("1.123456789"))
        self.assertEqual(Decimal(hourly[6]["TArray_degC"]), Decimal("0.250"))

    def test_no_temperature_assumption_or_partial_column(self):
        for data in (annual(temperature=None), annual(temperature="K"),
                     self.data.replace(b";-3.750", b";NaN", 1), self.data.replace(b";-3.750", b";", 1)):
            with self.subTest(digest=digest(data)):
                self.bind(data)
                _, documents, roles = self.export()
                self.assertIn(HOURLY, documents.keys())
                self.assertNotIn(b"TArray", documents[HOURLY])
                self.assertNotIn("TArray", roles["hourly_ac"]["channels"])
                self.assertIn("TArray", roles["hourly_ac"]["temperature_unavailable"])

    def test_native_year_cannot_be_relabelled_as_requested_year(self):
        self.bind(self.data, year=2026)
        self.assert_withheld()
        self.bind(annual(1990), year=2026)
        self.result.update(simulated_year=1990)
        self.result["metrics"].update(requested_year=2026, year=1990, rows=8760, step_minutes=60,
                                      first="1990-01-01 00:00:00", last="1990-12-31 23:00:00")
        _, documents, roles = self.export()
        self.assertEqual(roles["hourly_ac"]["year"], 1990)
        self.assert_reconciled(documents, 1990)
        self.identity.update(kind="engineering_revision", year=1990, run_manifest_sha256=digest(b"revision"))
        _, documents, roles = self.export()
        self.assertEqual(roles["hourly_ac"]["year"], 1990)
        self.assertEqual(table(documents, HOURLY)[0]["timestamp"], "1990-01-01 00:00:00")

    def test_untrusted_source_clock_metrics_and_units_withhold_both_schedules(self):
        cases = [self.data.replace(b"01/01/25 02:00", b"01/01/25 01:00"),
                 self.data.replace(b";Wh;kW;", b";Wh;kVA;"), self.data.replace(b"Hill.VC2", b"Hill.VC1"),
                 self.data.replace(b";-0.01234;", b";nan;", 1), self.data.rsplit(b"\r\n", 2)[0]]
        for data in cases:
            with self.subTest(digest=digest(data)):
                self.bind(data)
                self.assert_withheld()
        self.bind(self.data, bound=False)
        self.assert_withheld()
        for key, value in (("year", 2024), ("rows", 8784), ("inverter_energy_kwh", 1)):
            with self.subTest(key=key):
                self.bind(self.data)
                self.result["metrics"][key] = value
                self.assert_withheld()

    def test_missing_or_ambiguous_boundaries_and_broken_clock_never_fall_back(self):
        cases = {
            "array is not inverter generation": self.data.replace(b"EOutInv", b"EArray"),
            "inverter generation is not injection": self.data.replace(b"E_Grid", b"E_User"),
            "duplicate boundary": self.data.replace(b"TArray", b"e_grid"),
            "ambiguous energy": self.data.replace(b";Wh;kW;", b";Wh;kWh/kW;"),
            "apparent power": self.data.replace(b";Wh;kW;", b";kVA;kW;"),
            "blank heading": self.data.replace(b";TArray", b";"),
            "undeclared cadence": self.data.replace(b"60 min values", b"two-hour averages"),
            "duplicate project": self.data.replace(b"Project;Hill.PRJ", b"project;Other.PRJ\r\nProject;Hill.PRJ"),
            "missing interval": self.data.replace(b"01/01/25 02:00;-0.01234;-0.0000006;-3.750\r\n", b""),
            "duplicate interval": self.data.replace(b"31/12/25 23:00", b"31/12/25 22:00"),
            "surplus interval": self.data + b"01/01/26 00:00;1;2;3\r\n",
        }
        for label, data in cases.items():
            with self.subTest(label=label):
                self.bind(data)
                self.assert_withheld()

    def test_signed_injection_not_generation_and_no_inferred_cable_loss(self):
        data = self.data.replace(b";Wh;kW;", b";kWh;W;")
        data = data.replace(b";-0.01234;-0.0000006;", b";-2.500;1250;")
        data = data.replace(b";821.00111;1.123456789;", b";2.750;3000;")
        self.bind(data)
        self.result["metrics"].update(inverter_energy_kwh=22447.5, grid_energy_kwh=12592.5, inverter_minus_grid_kwh=9855)
        _, documents, roles = self.export()
        self.assertIn(HOURLY, documents.keys())
        hourly = self.assert_reconciled(documents, 2025)
        self.assertEqual(Decimal(hourly[0]["EOutInv_kWh"]), Decimal("1.25"))
        self.assertEqual(Decimal(hourly[0]["E_Grid_kWh"]), Decimal("-2.5"))
        self.assertEqual(Decimal(hourly[0]["inverter_minus_grid_kWh"]), Decimal("3.75"))
        self.assertNotIn("verified_loss_channel", roles["monthly_ac"])
        self.result["metrics"].update(inverter_energy_kwh=12592.5, grid_energy_kwh=22447.5)
        self.assert_withheld()

    def test_disconnected_output_name_or_column_inventory_is_not_rebound_by_digest(self):
        for record in ({"artifacts": {"csv": "Different.csv"}}, {"numeric_columns": ["E_Grid", "EArray"]},
                       {"input_assets": {"csv": {"name": "Another.csv", "sha256": digest(self.data)}}}):
            with self.subTest(record=record):
                self.bind(self.data)
                self.result.update(record)
                self.assert_withheld()
        self.bind(self.data)
        self.result["metrics"]["exported_columns"] = ["EOutInv", "E_Grid", "TArray"]
        self.assert_withheld()

    def assert_withheld(self):
        summary, documents, roles = self.export()
        for name in ("monthly_ac", "hourly_ac"):
            self.assertEqual(summary.get(name), "missing")
            self.assertIn(name, summary["missing"])
            self.assertEqual(roles[name]["reason"], summary["details"][name])
            self.assertNotIn(f"engineering/{name}.csv", documents)

    def test_different_parse_stream_cannot_supply_evidence(self):
        self.bind(self.data)
        swapped = self.data.replace(b";-3.750", b";-8.750", 1)
        workspace = self.inventory.workspace
        reads = [workspace.read("Results/Study.csv"), io.BytesIO(swapped), workspace.read("Results/Study.csv")]
        with patch.object(workspace, "read", side_effect=reads), self.assertRaises(AssetChanged):
            self.export()

    def test_conflicting_digest_blocks_package(self):
        self.bind(self.data)
        self.result["metrics"]["sha256"] = digest(b"other")
        with self.assertRaises(AssetChanged):
            self.export()

    def test_revision_members_use_actual_generated_bytes_and_legacy_degree_symbol(self):
        self.bind(self.data.decode().encode("cp1252"))
        self.identity.update(kind="engineering_revision", run_manifest_sha256=digest(b"receipt"))
        self.result.update(cli_version="8.1", operation="engineering_revision")
        documents, summary = _native_revision._documents(self.inventory, self.identity, self.result, CONTEXT)
        self.assertIn(HOURLY, documents.keys())
        self.assertIn(b"TArray_degC", documents[HOURLY])
        self.assertEqual(summary["hourly_ac"], "included")
        members = {row["relative"]: row for row in _native_revision._members(self.inventory, documents)}
        self.assertEqual(members[HOURLY]["sha256"], digest(documents[HOURLY]))
        self.assertEqual(members[HOURLY]["bytes"], len(documents[HOURLY]))
        self.assertEqual(members[HOURLY]["transformation"], "generated")

    def adverse(self):
        self.bind(self.data)
        self.result.update(status="completed", native_consumption_verified=True,
                           inverter_output_check={"status": "exceeded", "max_active_kw": 1, "peak_kw": 1.123456789,
                                                  "exceedance_count": 1, "issues": ["RESTRICTED"],
                                                  "exceedances": [{"timestamp": "2025-01-01 06:00:00",
                                                                   "raw_value": "1.123456789", "power_kw": 1.123456789,
                                                                   "path": "RESTRICTED"}]},
                           roof_section_check={"status": "sensitivity_only", "high_edge_m": 1.4,
                                               "sensitivity_authorization": "RESTRICTED"},
                           wind_thermal_check={"status": "unverified", "weather_path": "RESTRICTED"})

    def assert_adverse(self, record):
        self.assertTrue(record["review_required"])
        for key in ("recommendation", "quote", "construction"):
            self.assertEqual(record[key], "withheld")
        checks = record["physical_checks"]
        self.assertEqual(checks["inverter_output_check"]["status"], "exceeded")
        self.assertEqual(checks["roof_section_check"]["status"], "sensitivity_only")
        self.assertEqual(checks["wind_thermal_check"]["status"], "unverified")
        self.assertNotIn("RESTRICTED", json.dumps(record))

    def test_all_adverse_checks_survive_revision_manifest_and_scope(self):
        self.adverse()
        self.identity.update(kind="engineering_revision", run_manifest_sha256=digest(b"run"))
        self.result.update(operation="engineering_revision", cli_version="8.1")
        documents, summary = _native_revision._documents(self.inventory, self.identity, self.result, CONTEXT)
        self.assert_adverse(summary)
        scope = json.loads(documents[SCOPE])
        self.assert_adverse(scope)
        self.assertEqual(scope["owner_acceptance"], "not_assessed")
        self.assertIn(b"withheld", documents["README.md"])
        violation, = scope["physical_checks"]["inverter_output_check"]["exceedances"]
        self.assertEqual(violation["raw_value"], "1.123456789")
        self.assertEqual(violation["timestamp"], "2025-01-01 06:00:00")

    def test_requested_missing_malformed_and_foreign_checks_are_not_passes(self):
        self.bind(self.data)
        self.result.update(inverter_limit={"max_active_kw": 2}, roof_section_check={"status": "accepted"},
                           wind_thermal_check={"status": "verified", "csv_sha256": digest(b"other")})
        summary, _, _ = self.export()
        self.assertTrue(summary["review_required"])
        self.assertEqual([item["status"] for item in summary["physical_checks"].values()], ["unverified"] * 3)

    def test_disconnected_or_contradictory_positive_check_never_releases_decisions(self):
        inverter = {"status": "within_limit", "exceedance_count": 0, "exceedances": [], "issues": [],
                    "peak_kw": 1.123456789, "max_active_kw": 2, "csv_sha256": digest(self.data)}
        roof = {"status": "compliant", "high_edge_m": 1.4, "clearance_m": 2, "projection_m": 0.9, "issues": []}
        cases = [
            ("inverter_output_check", {**inverter, "peak_kw": 0.82100111}),
            ("inverter_output_check", {**inverter, "exceedances": [{"raw_value": "malformed"}]}),
            ("inverter_output_check", {**inverter, "source_csv_sha256": digest(b"foreign")}),
            ("inverter_output_check", {**inverter, "csv_sha256": None}),
            ("roof_section_check", {**roof, "max_high_edge_m": 1.2}),
            ("roof_section_check", {**roof, "min_clearance_m": 2.1}),
            ("wind_thermal_check", {"status": "verified"}),
            ("wind_thermal_check", {"status": "verified", "csv_sha256": digest(self.data), "year": 2024}),
        ]
        self.bind(self.data)
        _, _, roles = self.export()
        for name, check in cases:
            with self.subTest(name=name, check=check):
                result = {**self.result, "native_consumption_verified": True, "status": "completed", name: check}
                summary = physical_decision(result, {}, roles["hourly_ac"])
                self.assertEqual(summary["physical_checks"][name]["status"], "unverified")
                self.assertEqual(summary["recommendation"], "withheld")

    def test_same_run_positive_check_is_not_approval_and_cannot_release_existing_hold(self):
        self.bind(self.data)
        self.result.update(native_consumption_verified=True, status="completed", recommendation_withheld=True,
                           inverter_output_check={"status": "within_limit", "csv_sha256": digest(self.data),
                                                  "max_active_kw": 1.123456789, "peak_kw": 1.123456789,
                                                  "exceedance_count": 0, "exceedances": [], "issues": []})
        summary, documents, _ = self.export()
        self.assertEqual(summary["physical_checks"]["inverter_output_check"]["status"], "within_limit")
        self.assertEqual(summary["recommendation"], "withheld")
        self.assertEqual(json.loads(documents[SCOPE])["engineering_approval"], "not_assessed")

    def test_thermal_claim_needs_bound_temperature_and_matching_explicit_zero(self):
        self.bind(self.data)
        _, _, roles = self.export()
        check = {"status": "verified", "csv_sha256": digest(self.data), "wind_factor": 0, "u_factor": 24, "issues": []}
        result = {**self.result, "native_consumption_verified": True, "wind_thermal_check": check}
        for requested, expected in ((0, "verified"), (1.1, "unverified")):
            decision = physical_decision(result, {"loss_model": {"wind_factor": requested}}, roles["hourly_ac"])
            self.assertEqual(decision["physical_checks"]["wind_thermal_check"]["status"], expected)
        roles["hourly_ac"]["channels"].pop("TArray")
        self.assertTrue(physical_decision(result, {}, roles["hourly_ac"])["recommendation_withheld"])

    def test_foreign_adverse_record_keeps_hold_without_attributing_its_rows_to_this_run(self):
        self.adverse()
        self.result["inverter_output_check"]["csv_sha256"] = digest(b"unrelated CSV")
        summary, documents, _ = self.export()
        self.assert_adverse(summary)
        check = json.loads(documents[SCOPE])["physical_checks"]["inverter_output_check"]
        self.assertTrue(check["binding_conflict"])
        self.assertNotIn("exceedances", check)
        self.assertNotIn("peak_kw", check)

    def test_scope_verification_refuses_changed_decision_and_generated_bytes(self):
        self.adverse()
        summary, documents, _ = self.export()
        with self.assertRaises(ValueError):
            verify_scope(self.inventory, {**summary, "construction": "allowed"}, documents)
        with self.assertRaises(ValueError):
            verify_scope(self.inventory, summary, {**documents, HOURLY: b"replacement"})
        scope = json.loads(documents[SCOPE])
        scope["roles"]["hourly_ac"]["source_sha256"] = digest(b"other run")
        with self.assertRaises(ValueError):
            verify_scope(self.inventory, summary, {**documents, SCOPE: json.dumps(scope).encode()})

    def test_revision_preview_and_written_zip_keep_withholding_even_for_completed_run(self):
        self.adverse()
        (self.root / "Projects").mkdir()
        (self.root / "Projects" / "Hill.PRJ").write_bytes(b"synthetic project")
        self.identity.update(kind="engineering_revision", run_manifest_sha256=digest(b"run"))
        self.result.update(operation="engineering_revision", cli_version="8.1", input_handoff={"status": "ready"})

        def bind_outputs(inventory, run, identity):
            inventory.add("csv", "Results", "Study.csv", ".csv", expected=digest(self.data))
            inventory.add("working_project", "Projects", "Hill.PRJ", ".PRJ", expected=digest(b"synthetic project"))
            return CONTEXT

        def delivery(dry_run):
            return _native_revision.export_native_revision(SimpleNamespace(workspace=self.root), manifest_name="Run.json",
                                                           output_name="Revision.zip", dry_run=dry_run, load_run=None)

        with patch.object(_native_revision, "inspect_layout"), \
                patch.object(_native_revision, "read_run", return_value=(self.result, self.identity)), \
                patch.object(_native_revision, "bind_outputs", side_effect=bind_outputs), \
                patch.object(_native_revision, "verify_run", return_value=self.result):
            preview = delivery(True)
            self.assertEqual(preview["status"], "ready", preview["issues"])
            created = delivery(False)
        self.assertEqual(created["status"], "created", created["issues"])
        self.assertEqual(preview["files"], created["files"])
        with ZipFile(self.root / created["artifact"]) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            self.assertEqual(manifest["handover_scope"], preview["handover_scope"])
            for record in (preview, created, manifest, manifest["handover_scope"], json.loads(archive.read(SCOPE))):
                self.assert_adverse(record)
            checksums = archive.read("SHA256SUMS").decode()
            for entry in manifest["files"]:
                name = entry["relative"]
                self.assertIn(f"{digest(archive.read(name))}  {name}\n", checksums)

    def test_only_bound_facts_and_recorded_terminal_pairs_are_projected(self):
        self.bind(self.data)
        binding, source = digest(b"inputs"), digest(b"source")
        self.identity.update(kind="house", design_digest=digest(b"design"))
        self.result.update(native_consumption_verified=True, design_digest=self.identity["design_digest"],
                           design_evidence={"design_input_sha256": {"design_sources": binding}},
                           design_facts={"binding_sha256": binding,
                                         "sources": [{"id": "D1", "sha256": source, "path": "RESTRICTED"}],
                                         "facts": [{"id": "f1", "field": "tilt", "value": 19, "unit": "deg",
                                                    "status": "extracted", "source": {"source_id": "D1", "sha256": source,
                                                    "line": 8, "column": 2, "quote": "RESTRICTED"}}]},
                           originals_authorization={"transfer": True, "path": "RESTRICTED"})
        runs = {"negative": {"terminal": "CAB2-M1-A-"}, "positive": {"terminal": "CAB2-M1-A+"}}
        mapping = {"stored_membership_verified": True, "issues": [], "strings": [
            {"global_string": 1, "subarray_id": 2, "expected_module_count": 6, "mapped_module_count": 6,
             "wiring": {"terminal_runs": runs, "reference": "RESTRICTED"}}]}
        self.result["roof_evidence"] = {"module_mapping": mapping}
        _, documents, roles = self.export()
        self.assertEqual(roles["terminal_schedule"]["state"], "reference_only")
        self.assertEqual(roles["originals_authorization"]["state"], "missing")
        for role in ("design_basis", "terminal_schedule"):
            path = f"engineering/{role}.json"
            self.assertEqual(roles[role]["evidence"], [{"relative": path, "sha256": digest(documents[path])}])
            self.assertNotIn(b"RESTRICTED", documents[path])
        basis = json.loads(documents["engineering/design_basis.json"])
        self.assertEqual(basis["source_csv_sha256"], digest(self.data))
        self.assertEqual(basis["facts"][0]["source"]["line"], 8)
        self.assertEqual(basis["facts"][0]["source"]["sha256"], source)
        self.assertEqual(json.loads(documents["engineering/terminal_schedule.json"])["strings"][0]["positive"], "CAB2-M1-A+")
        self.assertNotIn(b"RESTRICTED", documents[SCOPE])
        fact = self.result["design_facts"]["facts"][0]
        fact["depends_on"] = ["missing"]
        mapping["summary"] = {"mapped_module_count": 7}
        _, documents, _ = self.export()
        self.assertNotIn("engineering/design_basis.json", documents.keys())
        self.assertNotIn("engineering/terminal_schedule.json", documents.keys())
        fact.pop("depends_on")
        mapping.pop("summary")
        self.result["design_facts"]["binding_sha256"] = digest(b"different source set")
        mapping["stored_membership_verified"] = False
        _, documents, roles = self.export()
        self.assertNotIn("engineering/terminal_schedule.json", documents)
        self.assertNotIn("engineering/design_basis.json", documents)
        self.assertEqual(roles["terminal_schedule"]["state"], "missing")
        mapping["stored_membership_verified"] = True
        self.result["design_facts"]["binding_sha256"] = binding
        self.identity["historical_binding_status"] = "historical_binding_unavailable"
        _, documents, _ = self.export()
        self.assertNotIn("engineering/terminal_schedule.json", documents)
        self.assertNotIn("engineering/design_basis.json", documents)

    def test_preview_and_greenfield_zip_match_with_no_approval(self):
        self.adverse()
        self.result.update(design_digest=digest(b"design"), stage="completed")
        self.identity.update(design_digest=self.result["design_digest"])

        def collect(inventory, result, spec):
            inventory.add("csv", "Results", "Study.csv", ".csv", expected=digest(self.data))
            documents = engineering_documents(inventory, self.identity, result, spec, [], {})
            return self.identity, [], CONTEXT, documents, None

        def delivery(dry_run):
            return engineering_delivery.build_delivery(SimpleNamespace(workspace=self.root), result=self.result,
                                                       spec={}, filename="Evidence.zip", dry_run=dry_run)

        with patch.object(engineering_delivery, "_collect", side_effect=collect), patch.object(engineering_delivery, "inspect_layout"):
            preview = delivery(True)
            created = delivery(False)
        self.assertEqual(created["status"], "created")
        self.assertEqual(preview["files"], created["files"])
        with ZipFile(self.root / created["artifact"]) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            self.assertEqual(manifest["handover_scope"], preview["handover_scope"])
            for record in (preview, created, manifest, manifest["handover_scope"], json.loads(archive.read(SCOPE)),
                           json.loads(archive.read("engineering/summary.json"))["engineering_summary"]):
                self.assert_adverse(record)
            for entry in manifest["files"]:
                self.assertEqual(entry["sha256"], digest(archive.read(entry["relative"])))
