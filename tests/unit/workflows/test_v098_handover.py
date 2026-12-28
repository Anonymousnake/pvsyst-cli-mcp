"""Offline, synthetic evidence for native handover scope and signed AC schedules."""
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

from pvsyst_auto.native.inputs import SFI_TEMPLATE
from pvsyst_auto.replay import check_archive, replay_package
from pvsyst_auto.workflows._handover_files import AssetChanged, Workspace
from pvsyst_auto.workflows._handover_inputs import Inventory
from pvsyst_auto.workflows._handover_scope import add_handover_scope, eligible_greenfield
from pvsyst_auto.workflows.engineering_delivery import build_delivery
from tests._fixtures import init_full_workspace


SCOPE = "engineering/handover_scope.json"
MONTHLY = "engineering/monthly_ac.csv"
CONTEXT = {"Project": "Orchard.PRJ", "Simulation variant": "Orchard.VC0",
           "Geographical Site": "Slope.SIT", "Weather data": "Local.MET"}
PREAMBLE = "".join(f"{key};{value}\r\n" for key, value in CONTEXT.items())


def digest(data):
    return sha256(data).hexdigest()


def annual(year=2023, step=60):
    lines = [PREAMBLE, "Simulation:;Hourly values\r\ndate;E_Grid;EOutInv\r\n;Wh;W\r\n"]
    stamp = datetime(year, 1, 1)
    while stamp.year == year:
        grid, inv = (-125, 0) if stamp.month == 1 or stamp.hour < 6 else (825, 2000)
        lines.append(f"{stamp:%d/%m/%y %H:%M};{grid};{inv}\r\n")
        stamp += timedelta(minutes=step)
    return "".join(lines).encode("utf-8-sig")


class ArchiveFixture(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = init_full_workspace(Path(directory.name))
        self.target = self.root / "Results" / "Run.csv"
        self.files = {
            "Projects/Orchard.PRJ": b"PVObject_=pvProject\nEnd of PVObject pvProject\n",
            "Projects/Orchard.VC0": (b"PVObject_=pvVCalcul\n  PVObject_Array=pvSubArray\n"
                                    b"    PVModule=Leaf.PAN\n    GInverter=Stem.OND\n    NModSerie=7\n    NStringCh=3\n"
                                    b"  End of PVObject pvSubArray\nEnd of PVObject pvVCalcul\n"),
            "ComposPV/PVmodules/Leaf.PAN": b"module model",
            "ComposPV/Inverters/Stem.OND": b"inverter model",
            "Sites/Slope.SIT": b"site",
            "Meteo/Local.MET": b"PVObject_=pvMeteo\nEnd of PVObject pvMeteo\n",
            "Models/Run.SFI": b"definition",
            "Results/Run.pdf": b"%PDF-1.4\nsynthetic report header\n",
        }
        for relative, data in self.files.items():
            (self.root / relative).write_bytes(data)
        self.hashes = {Path(relative).name: digest(data) for relative, data in self.files.items()}
        self.source_hash = digest(b"independently recorded source")
        self.weather_hash = digest(b"recorded weather observations")
        self.design_hash = digest(b"design source binding")

    def result(self, data, year, sources):
        self.target.write_bytes(data)
        inputs = {role: {"name": name, "sha256": self.hashes[name]}
                  for role, name in (("site", "Slope.SIT"), ("meteo", "Local.MET"), ("PAN", "Leaf.PAN"),
                                     ("OND", "Stem.OND"), ("sfi", "Run.SFI"))}
        result = dict(status="needs_review", stage="completed", year=year, native_consumption_verified=True,
                      working_project="Orchard.PRJ", working_variant="VC0", design_digest=digest(b"design"),
                      working_files={name: self.hashes[name] for name in ("Orchard.PRJ", "Orchard.VC0")},
                      artifacts={"csv": "Run.csv", "pdf": "Run.pdf", "sfi": "Run.SFI"}, input_assets=inputs,
                      result_files={"csv": digest(data), "pdf": self.hashes["Run.pdf"]}, native_context=dict(CONTEXT),
                      metrics={"year": year, "complete_year": True, "sha256": digest(data), "ac_cable_loss_kwh": 7.125},
                      electrical_bom={"summary": {"dc_loss_stc_pct": 1.1, "ac_loss_pct": 0.75}},
                      geometry_audit={"status": "modeled"})
        if sources:
            inputs["weather_source"] = {"sha256": self.weather_hash, "path": str(self.root / "Unbound.csv")}
            inputs["weather_manifest"] = {"sha256": self.source_hash, "raw": "RESTRICTED-METADATA"}
            result["design_facts"] = {"binding_sha256": self.design_hash, "text": "RESTRICTED-ORIGINAL"}
        return result


class HandoverTests(ArchiveFixture):
    @classmethod
    def setUpClass(cls):
        cls.hourly = annual()
        cls.half_hourly = annual(2024, 30)

    def greenfield(self, result, *, house=False, dry_run=False, scope=None):
        spec = {"year": result["year"], "losses": {"dc_wiring_loss_pct": 1.25}}
        if house:
            result.update(operation="engineering_house", phase="completed")
        if scope:
            spec["scope"] = scope
        return build_delivery(SimpleNamespace(workspace=self.root), result=result, spec=spec,
                              filename="Handover.zip", dry_run=dry_run)

    def _replay_zip(self, *, variables="viE_Grid,viEOutInv", step="Hour", data=None):
        definition = SFI_TEMPLATE.format(variables=variables, type_val_w=step, comment="Delivered, not a preset")
        self.sfi = definition.encode()
        (self.root / "Models/Run.SFI").write_bytes(self.sfi)
        self.hashes["Run.SFI"] = digest(self.sfi)
        self.recorded = data or self.hourly.replace(b";Wh;W", b";kW;kW")
        result = self.greenfield(self.result(self.recorded, 2023, False))
        self.assertTrue(result["package_complete"], result.get("missing_required"))
        return self.root / result["artifact"]

    def test_checked_zip_replays_delivered_definition_and_normalizes_power(self):
        package = self._replay_zip()
        receipt = check_archive(package)
        self.assertEqual(receipt["status"], "intact", receipt)
        self.assertEqual(receipt["replay_request"]["sfi_name"], "Run.SFI")
        definition = receipt["output_definition"]
        self.assertEqual(definition["sha256"], digest(self.sfi))
        self.assertEqual(definition["variables"], ["viE_Grid", "viEOutInv"])
        self.assertEqual(definition["units"], {"E_Grid": "kW", "EOutInv": "kW"})

        def simulate(project, variant, *, sfi, time_step, out_csv, **options):
            self.assertEqual((project, variant, sfi.name, time_step), ("Orchard.PRJ", "VC0", "Run.SFI", "hour"))
            self.assertEqual(sfi.read_bytes(), self.sfi)
            self.assertNotEqual(sfi.parent, self.root / "Models")
            self.assertEqual(options["start_date"], "2023.01.01")
            out_csv.write_bytes(self.recorded.replace(b";kW;kW", b";W;W").replace(b";-125;0", b";-125000;0")
                                .replace(b";825;2000", b";825000;2000000"))
            return {"warnings": []}

        with patch("pvsyst_auto.replay.PVsystCLI") as native:
            native.return_value.run_simulation.side_effect = simulate
            native.return_value.version.return_value = "8.1.7"
            result = replay_package(package, cli_path="offline", inverter_limit={"max_active_kw": 2001, "source": "Study"})
            self.assertEqual(native.call_args.kwargs["max_transient_retries"], 0)
            native.return_value.run_simulation.assert_called_once()
        self.assertEqual(result["status"], "matched", result.get("error"))
        self.assertFalse(result["exact_match"])
        self.assertEqual(result["output_columns"], ["E_Grid", "EOutInv"])
        self.assertEqual(result["units"], {"E_Grid": "W", "EOutInv": "W"})
        self.assertEqual(result["inverter_output_check"]["status"], "within_limit")
        for stats in result["interval_differences"].values():
            self.assertEqual((stats["expected_unit"], stats["observed_unit"], stats["unit"]), ("kW", "W", "kW"))
            self.assertEqual(stats["max_abs_delta"], 0)

    def test_replay_preflight_refuses_missing_ambiguous_or_changed_sfi_before_cli(self):
        package = self._replay_zip()
        with ZipFile(package) as original:
            files = {name: original.read(name) for name in original.namelist() if not name.endswith("/")}
        for issue in ("missing", "ambiguous", "digest", "role", "pending"):
            content = dict(files)
            manifest = json.loads(content["manifest.json"])
            entry = next(item for item in manifest["coverage"] if item["role"] == "sfi")
            if issue == "missing":
                del content[entry["relative"]]
            elif issue == "ambiguous":
                manifest["coverage"].append(entry)
            elif issue == "digest":
                entry["sha256"] = "0" * 64
            elif issue == "role":
                entry["role"] = "attachment"
            else:
                manifest["run_status"] = "pending"
            content["manifest.json"] = json.dumps(manifest).encode()
            content["SHA256SUMS"] = "".join(f"{digest(data)}  {name}\n" for name, data in sorted(content.items())
                                            if name != "SHA256SUMS").encode()
            changed = package.with_name(issue + ".zip")
            with ZipFile(changed, "w") as archive:
                for name, data in content.items():
                    archive.writestr(name, data)
            with self.subTest(issue=issue), patch("pvsyst_auto.replay.PVsystCLI") as native:
                blocked = replay_package(changed, cli_path="offline")
                self.assertEqual(blocked["status"], "blocked")
                self.assertIn("pending" if issue == "pending" else "sfi", blocked["error"].lower())
                self.assertEqual(blocked["safe_to_correct"], issue != "pending")
                native.assert_not_called()

    def test_limit_never_uses_grid_as_inverter_output(self):
        data = self.hourly.replace(b";EOutInv", b"").replace(b";Wh;W", b";kW")
        data = data.replace(b";-125;0", b";-125").replace(b";825;2000", b";825")
        package = self._replay_zip(variables="viE_Grid", data=data)
        with patch("pvsyst_auto.replay.PVsystCLI") as native:
            result = replay_package(package, cli_path="offline", inverter_limit={"max_active_kw": 2001, "source": "Study"})
            native.assert_not_called()
        self.assertIn("EOutInv", result["error"])
        self.assertNotIn("inverter_output_check", result)

    def test_sfi_clock_mismatch_is_safe_but_uncertain_dispatch_is_not(self):
        with patch("pvsyst_auto.replay.PVsystCLI") as native:
            package = self._replay_zip(step="SubHour")
            result = replay_package(package, cli_path="offline")
            self.assertIn("time step", result["error"])
            self.assertTrue(result["safe_to_correct"])
            native.assert_not_called()
            package.unlink()
            package = self._replay_zip()
            native.return_value.run_simulation.return_value = {"status": "pending"}
            result = replay_package(package, cli_path="offline")
            self.assertEqual(result["status"], "blocked")
            self.assertFalse(result["safe_to_correct"])
            native.return_value.run_simulation.assert_called_once()

    def revision(self, result, *, bound=True, context=None, inventory=None, year=None):
        result["operation"] = "engineering_revision"
        result.pop("design_digest", None)
        identity = {"kind": "engineering_revision", "project": "Orchard.PRJ", "variant": "VC0",
                    "year": year or result["year"], "run_manifest_sha256": digest(b"run receipt")}
        inventory = inventory or Inventory(Workspace(self.root))
        inventory.add("csv", "Results", self.target.name, ".csv", expected=digest(self.target.read_bytes()) if bound else None)
        inventory.add("pdf", "Results", "Run.pdf", ".pdf", expected=self.hashes["Run.pdf"])
        inventory.add("native_variant", "Projects", "Orchard.VC0", ".VC0", capture=True, expected=self.hashes["Orchard.VC0"])
        documents = {}
        spec = {"ac_cabling": {"length_m": 19.5}, "losses": {"dc_wiring_loss_pct": 1.25}, "notes": "RESTRICTED-REMARK"}
        summary = add_handover_scope(inventory, identity, result, spec, CONTEXT if context is None else context, documents)
        self.assertFalse(inventory.missing_required())
        for path in documents:
            self.assertTrue(any(row.get("relative") == path and not row["required"] for row in inventory.coverage))
        return summary, documents

    def assert_scope(self, summary, documents, sources):
        self.assertEqual(summary["owner_acceptance"], "not_assessed")
        self.assertEqual(summary["document"], SCOPE)
        scope = json.loads(documents[SCOPE])
        self.assertEqual(scope["schema"], "pvsyst.handover_scope.v1")
        self.assertEqual(scope["owner_acceptance"], "not_assessed")
        self.assertEqual(scope["run_status"], "needs_review")
        self.assertEqual(scope["missing"], summary["missing"])
        self.assertNotIn(b"RESTRICTED", documents[SCOPE])
        self.assertNotIn(self.root.name.encode(), documents[SCOPE])
        roles = scope["roles"]
        for role in roles.values():
            self.assertIn(role["state"], {"included", "reference_only", "missing", "not_assessed"})
            self.assertTrue(role.get("evidence") or role.get("reason"))
        for role in ("owner_pdf", "terminal_schedule", "structural_signoff", "originals_authorization"):
            self.assertIn(role, summary["missing"])
            self.assertTrue(summary["details"][role])
        self.assertEqual(roles["native_report"]["state"], "included")
        self.assertEqual(roles["hourly_results"]["state"], "included")
        self.assertNotEqual(roles["physical_layout"]["state"], "included")
        self.assertEqual(roles["geometry_and_shading"]["state"], "not_assessed")
        self.assertEqual(roles["electrical_checks"]["state"], "missing")
        for role, checksum in (("original_weather", self.weather_hash), ("weather_provenance", self.source_hash),
                               ("sources", self.design_hash)):
            self.assertEqual(roles[role]["state"], "reference_only" if sources else "missing")
            if sources:
                self.assertEqual(roles[role]["evidence"], [{"sha256": checksum}])
        values = scope["parameters"]["recorded_values"]
        self.assertEqual(values["declared_dc_wiring_loss_stc_pct"], 1.25)
        self.assertEqual(values["bom_rated_ac_loss_pct"], 0.75)
        self.assertNotIn("recorded_annual_ac_cable_loss_kwh", values)
        return scope

    def assert_schedule(self, scope, documents, data, year, step):
        monthly = scope["roles"]["monthly_ac"]
        self.assertEqual(monthly["state"], "included")
        self.assertEqual(monthly["source_csv"], "Results/Run.csv")
        self.assertEqual(monthly["source_sha256"], digest(data))
        self.assertEqual(monthly["year"], year)
        self.assertEqual(monthly["step_minutes"], step)
        self.assertEqual(monthly["channels"]["E_Grid"]["integration"], "interval_energy_once")
        self.assertEqual(monthly["channels"]["EOutInv"]["integration"], "power_times_step_hours")
        self.assertIn("not a measure of cable loss", monthly["balance"])
        rows = list(csv.DictReader(io.StringIO(documents[MONTHLY].decode("ascii"))))
        self.assertEqual([row["period"] for row in rows], [f"{year}-{month:02d}" for month in range(1, 13)] + ["annual"])
        self.assertEqual(Decimal(rows[0]["E_Grid_kWh"]), -Decimal("0.125") * 31 * 24 * 60 / step)
        days = 29 if year == 2024 else 28
        self.assertEqual(Decimal(rows[1]["EOutInv_kWh"]), days * 18 * 2)
        self.assertEqual(Decimal(rows[1]["E_Grid_kWh"]), Decimal("14.1") * days * 60 / step)
        for row in rows:
            self.assertEqual(Decimal(row["inverter_minus_grid_kWh"]), Decimal(row["EOutInv_kWh"]) - Decimal(row["E_Grid_kWh"]))
        for key in ("EOutInv_kWh", "E_Grid_kWh", "inverter_minus_grid_kWh"):
            self.assertEqual(sum(Decimal(row[key]) for row in rows[:-1]), Decimal(rows[-1][key]))

    def test_single_ground_and_roof_archives_have_optional_hashed_scope(self):
        for house, sources in ((False, True), (True, False)):
            with self.subTest(house=house, sources=sources):
                result = self.result(self.hourly, 2023, sources)
                planned = self.greenfield(result, house=house, dry_run=True)
                archive = self.root / "Results" / "Handover.zip"
                self.assertFalse(archive.exists())
                response = self.greenfield(result, house=house)
                self.assertEqual(response["status"], "created", response.get("issues") or response.get("missing_required"))
                self.assertTrue(response["package_complete"])
                self.assertEqual(response["run_status"], "needs_review")
                with ZipFile(archive) as package:
                    manifest = json.loads(package.read("manifest.json"))
                    summary = manifest["handover_scope"]
                    self.assertEqual(response["handover_scope"], summary)
                    self.assertEqual(planned["handover_scope"], summary)
                    self.assertEqual(summary["monthly_ac"], "included")
                    if not sources:
                        engineering = json.loads(package.read("engineering/summary.json"))["engineering_summary"]
                        assumptions = json.loads(package.read("engineering/assumptions.json"))["assumptions_and_gaps"]
                        self.assertNotIn("design_facts_summary", engineering)
                        self.assertEqual(assumptions["design_facts"], {})
                    self.assertEqual(package.read("Results/Run.pdf"), self.files["Results/Run.pdf"])
                    self.assertFalse(any(name.endswith("Unbound.csv") for name in package.namelist()))
                    documents = {path: package.read(path) for path in (SCOPE, MONTHLY)}
                    scope = self.assert_scope(summary, documents, sources)
                    self.assertEqual(scope["identity"]["kind"], "house" if house else "design")
                    self.assertEqual(scope["roles"]["equipment"]["state"], "included")
                    self.assert_schedule(scope, documents, self.hourly, 2023, 60)
                    self.assertEqual(planned["files"], manifest["files"])
                    self.assertEqual(response["files"], manifest["files"])
                    index = {entry["relative"]: entry["sha256"] for entry in manifest["files"]}
                    monthly = scope["roles"]["monthly_ac"]
                    source = monthly["source_csv"]
                    self.assertEqual(monthly["source_sha256"], index[source])
                    self.assertEqual(result["metrics"]["sha256"], index[source])
                    for record in (planned, response, manifest):
                        coverage = {row["role"]: row for row in record["coverage"]}
                        self.assertEqual(coverage["csv"]["sha256"], index[source])
                        self.assertEqual(coverage["csv"]["binding"], "recorded_sha256")
                        for role, name in (("monthly_ac", MONTHLY), ("handover_scope", SCOPE)):
                            self.assertEqual(coverage[role]["relative"], name)
                            self.assertFalse(coverage[role]["required"])
                    for role in scope["roles"].values():
                        for evidence in role.get("evidence", []):
                            if "relative" in evidence:
                                self.assertEqual(index[evidence["relative"]], evidence["sha256"])
                    for path, content in {**documents, source: package.read(source)}.items():
                        self.assertEqual(index[path], digest(content))
                        self.assertIn(f"{digest(content)}  {path}\n", package.read("SHA256SUMS").decode())
                archive.unlink()

    def test_revision_uses_actual_manifest_identity_and_leap_year_subhourly_data(self):
        for sources in (False, True):
            with self.subTest(sources=sources):
                result = self.result(self.half_hourly, 2024, sources)
                summary, documents = self.revision(result)
                scope = self.assert_scope(summary, documents, sources)
                self.assertEqual(scope["identity"]["run_manifest_sha256"], digest(b"run receipt"))
                self.assertNotIn("design_digest", scope["identity"])
                self.assertEqual(scope["parameters"]["recorded_values"]["declared_ac_cable_length_m"], 19.5)
                self.assert_schedule(scope, documents, self.half_hourly, 2024, 30)

    def test_revision_evidence_follows_target_not_source_variant_or_feedback_csv(self):
        data = self.hourly.replace(b"Orchard.VC0", b"Orchard.VC2")
        result = self.result(data, 2023, False)
        context = {**CONTEXT, "Simulation variant": "Orchard.VC2"}
        result.update(operation="engineering_revision", working_variant="VC2", native_context=context)
        result.pop("design_digest")
        target_variant = self.files["Projects/Orchard.VC0"].replace(b"NStringCh=3", b"NStringCh=4")
        (self.root / "Projects" / "Orchard.VC2").write_bytes(target_variant)
        (self.root / "Results" / "Feedback.csv").write_bytes(self.hourly)
        inventory = Inventory(Workspace(self.root))
        for role, folder, name, checksum in (
            ("source_variant", "Projects", "Orchard.VC0", self.hashes["Orchard.VC0"]),
            ("cabling_csv", "Results", "Feedback.csv", digest(self.hourly)),
            ("native_variant", "Projects", "Orchard.VC2", digest(target_variant)),
            ("csv", "Results", "Run.csv", digest(data)),
            ("meteo", "Meteo", "Local.MET", self.hashes["Local.MET"]),
            ("PAN", "ComposPV/PVmodules", "Leaf.PAN", self.hashes["Leaf.PAN"]),
            ("OND", "ComposPV/Inverters", "Stem.OND", self.hashes["Stem.OND"]),
        ):
            inventory.add(role, folder, name, Path(name).suffix, expected=checksum, capture=role.endswith("variant"))
        identity = {"kind": "engineering_revision", "project": "Orchard.PRJ", "variant": "VC2", "year": 2023,
                    "run_manifest_sha256": digest(b"target revision receipt")}
        docs = {}
        summary = add_handover_scope(inventory, identity, result, {}, context, docs)
        scope = json.loads(docs[SCOPE])
        self.assertEqual(scope["identity"], identity)
        self.assertEqual(summary["monthly_ac"], "included")
        self.assert_schedule(scope, docs, data, 2023, 60)
        self.assertEqual(scope["roles"]["wiring"]["evidence"],
                         [{"relative": "Projects/Orchard.VC2", "sha256": digest(target_variant)}])
        self.assertEqual(scope["roles"]["native_weather"]["state"], "included")
        self.assertEqual(scope["roles"]["original_weather"]["state"], "missing")
        self.assertEqual(scope["roles"]["equipment"]["state"], "included")
        self.assertNotIn(b"Feedback.csv", docs[SCOPE])
        self.assertNotIn(b"Orchard.VC0", docs[SCOPE])

    def test_missing_channel_and_wrong_year_are_optional_for_both_kinds(self):
        for data in (self.hourly.replace(b"EOutInv", b"EArray"), self.half_hourly):
            with self.subTest(missing_column=b"EOutInv" not in data):
                result = self.result(data, 2023, False)
                plan = self.greenfield(result, dry_run=True)
                self.assertTrue(plan["package_complete"])
                self.assertNotIn(MONTHLY, [entry["relative"] for entry in plan["files"]])
                summary, documents = self.revision(result)
                self.assertNotIn(MONTHLY, documents)
                for receipt in (summary, plan["handover_scope"]):
                    self.assertEqual(receipt["monthly_ac"], "missing")
                    self.assertIn("monthly_ac", receipt["missing"])
                    self.assertIn("EOutInv" if b"EOutInv" not in data else "year", receipt["details"]["monthly_ac"])

    def test_untrusted_clock_units_cells_and_annual_records_never_yield_a_schedule(self):
        cases = {
            "missing grid": self.hourly.replace(b"E_Grid", b"EArray"),
            "blank": self.hourly.replace(b";-125;0", b";;0", 1),
            "nonfinite": self.hourly.replace(b";-125;0", b";-125;Inf", 1),
            "out of order": self.hourly.replace(b"01/01/23 02:00", b"01/01/23 00:00"),
            "out of prefix context": self.hourly.replace(b"Simulation:;", b"x" * 65536 + b"\r\nProject;Other.PRJ\r\nSimulation:;"),
            "absent unit": self.hourly.replace(b";Wh;W", b";Wh;"),
            "irradiance": self.hourly.replace(b";Wh;W", b";W/m2;W"),
            "contradictory dates": self.hourly.replace(b"Hourly values", b"Hourly values; from 01/01/22; to 31/12/22"),
            "contradictory interval": self.hourly.replace(b"Hourly values", b"15 min values"),
            "wrong context": self.hourly.replace(b"Orchard.VC0", b"Orchard.VC1"),
        }
        for label, data in cases.items():
            with self.subTest(label=label):
                summary, documents = self.revision(self.result(data, 2023, False))
                self.assertEqual(summary["monthly_ac"], "missing")
                self.assertNotIn(MONTHLY, documents)
        for key, value in (("step_minutes", 30), ("grid_energy_kwh", 9.5), ("complete_year", False)):
            with self.subTest(key=key):
                result = self.result(self.hourly, 2023, False)
                result["metrics"][key] = value
                self.assertNotIn(MONTHLY, self.revision(result)[1])

    def test_duplicate_boundaries_rejected_even_with_valid_row_width_and_values(self):
        for name in (b"EOutInv", b"E_Grid", b"e_grid"):
            with self.subTest(name=name):
                data = self.hourly.replace(b";EOutInv\r\n", b";EOutInv;" + name + b"\r\n").replace(b";Wh;W\r\n", b";Wh;W;W\r\n")
                data = data.replace(b";-125;0\r\n", b";-125;0;13\r\n").replace(b";825;2000\r\n", b";825;2000;14\r\n")
                summary, docs = self.revision(self.result(data, 2023, False))
                self.assertIn("unique", summary["details"]["monthly_ac"])
                self.assertNotIn(MONTHLY, docs.keys())

    def test_explicit_reference_calendar_and_saved_vs_requested_parameter_basis(self):
        result = self.result(annual(1990), 2026, False)
        result["metrics"].update(year=1990, requested_year=2026, step_minutes=60, rows=8760,
                                 first="1990-01-01 00:00:00", last="1990-12-31 23:00:00")
        result["simulated_year"] = 1990
        result["loss_baseline_disclosure"] = {"dc_wiring": {"saved_mode": "percent", "loss_pct": 1.5}}
        summary, documents = self.revision(result)
        scope = self.assert_scope(summary, documents, False)
        self.assertEqual(scope["identity"]["year"], 2026)
        self.assertEqual(scope["roles"]["monthly_ac"]["year"], 1990)
        self.assertEqual(scope["parameters"]["recorded_values"]["saved_dc_wiring_loss_stc_pct"], 1.5)
        result["metrics"].pop("requested_year")
        self.assertNotIn(MONTHLY, self.revision(result)[1])

    def test_arbitrary_calendar_override_is_not_a_reference_year(self):
        result = self.result(self.hourly, 2026, False)
        result["metrics"].update(year=2023, requested_year=2026)
        result["simulated_year"] = 2023
        self.assertEqual(self.greenfield(result, dry_run=True)["handover_scope"]["monthly_ac"], "missing")
        result["design_evidence"] = {"weather": {"mode": "synthetic_from_site"}}
        self.assertEqual(self.greenfield(result, dry_run=True)["handover_scope"]["monthly_ac"], "included")
        self.assertNotIn(MONTHLY, self.revision(result)[1])

    def test_subhourly_signed_power_and_interval_energy_with_independent_loss_channel(self):
        data = self.half_hourly.replace(b"E_Grid;EOutInv", b"E_Grid;EOutInv;EACOhmL").replace(b";Wh;W", b";kW;kWh;W")
        data = data.replace(b";-125;0\r\n", b";-0.25;0;0\r\n").replace(b";825;2000\r\n", b";1.65;1;10\r\n")
        result = self.result(data, 2024, False)
        loss = (366 - 31) * 18 * 0.01
        result["metrics"]["ac_cable_loss_kwh"] = loss
        _, docs = self.revision(result)
        rows = list(csv.DictReader(io.StringIO(docs[MONTHLY].decode())))
        self.assertEqual(Decimal(rows[0]["E_Grid_kWh"]), Decimal("-186"))
        self.assertEqual(Decimal(rows[1]["EOutInv_kWh"]), Decimal("1044"))
        self.assertEqual(Decimal(rows[1]["E_Grid_kWh"]), Decimal("817.8"))
        values = json.loads(docs[SCOPE])["parameters"]["recorded_values"]
        self.assertAlmostEqual(values["recorded_annual_ac_cable_loss_kwh"], loss)
        result["metrics"]["ac_cable_loss_kwh"] = 12
        _, docs = self.revision(result)
        self.assertIn(MONTHLY, docs)
        self.assertNotIn("recorded_annual_ac_cable_loss_kwh", json.loads(docs[SCOPE])["parameters"]["recorded_values"])

    def test_snapshot_only_csv_and_aggregate_circuits_do_not_upgrade_scope(self):
        result = self.result(self.hourly, 2023, False)
        result["metrics"].pop("sha256")
        result["result_files"].pop("csv")
        result.update(utility_summary={"subarray_allocations": [{"strings": 3}]}, device_check={}, placement={},
                      design_evidence={"electrical_checks": {"source_text": "RESTRICTED-CHECK"}})
        response = self.greenfield(result)
        self.assertTrue(response["package_complete"])
        self.assertIn("Results/Run.csv", response["design_identity"]["historical_binding_missing"])
        with ZipFile(self.root / response["artifact"]) as package:
            self.assertNotIn(MONTHLY, package.namelist())
            self.assertNotIn(b"RESTRICTED-CHECK", package.read(SCOPE))
            self.assertNotIn(b"RESTRICTED-CHECK", package.read("engineering/summary.json"))
            roles = json.loads(package.read(SCOPE))["roles"]
            self.assertEqual(roles["hourly_results"]["state"], "not_assessed")
            self.assertEqual(roles["physical_layout"]["state"], "missing")
            self.assertEqual(roles["electrical_checks"]["state"], "missing")
            self.assertEqual(roles["wiring"]["state"], "reference_only")

    def test_malformed_binding_and_private_data_cannot_supply_a_schedule(self):
        for invalid in ("RESTRICTED-RECORD", [], {"Project": "Other.PRJ"}):
            with self.subTest(kind=type(invalid).__name__):
                result = self.result(self.hourly, 2023, False)
                result["native_context"] = invalid
                summary, docs = self.revision(result)
                self.assertNotIn(MONTHLY, docs.keys())
                self.assertNotIn("RESTRICTED", json.dumps(summary) + docs[SCOPE].decode())

    def test_malformed_revision_digest_is_not_evidence_or_public_text(self):
        result = self.result(self.hourly, 2023, False)
        inventory = Inventory(Workspace(self.root))
        inventory.add("csv", "Results", self.target.name, ".csv", expected=digest(self.hourly))
        identity = {"kind": "engineering_revision", "project": "Orchard.PRJ", "variant": "VC0", "year": 2023,
                    "run_manifest_sha256": "RESTRICTED-BAD-DIGEST", "design_digest": digest(b"not a design")}
        docs = {}
        receipt = add_handover_scope(inventory, identity, result, {}, CONTEXT, docs)
        self.assertEqual(receipt["monthly_ac"], "missing")
        self.assertNotIn(MONTHLY, docs.keys())
        self.assertNotIn("RESTRICTED", json.dumps(receipt) + docs[SCOPE].decode())
        self.assertNotIn("design_digest", json.loads(docs[SCOPE])["identity"])

    def test_only_same_run_preview_sources_and_bound_report_are_credited(self):
        for same_run in (True, False):
            result = self.result(self.hourly, 2023, False)
            result["result_files"].pop("pdf")
            result["preview"] = {"simulation": {
                "metrics": {"sha256": digest(self.hourly if same_run else b"other result")},
                "inputs": {"weather_source": {"sha256": self.weather_hash, "raw": "RESTRICTED"},
                           "weather_manifest": {"sha256": self.source_hash}},
            }}
            response = self.greenfield(result)
            self.assertTrue(response["package_complete"])
            archive = self.root / response["artifact"]
            with ZipFile(archive) as package:
                data = package.read(SCOPE)
                self.assertNotIn(b"RESTRICTED", data)
                roles = json.loads(data)["roles"]
                self.assertEqual(roles["native_report"]["state"], "not_assessed")
                for name in ("original_weather", "weather_provenance"):
                    self.assertEqual(roles[name]["state"], "reference_only" if same_run else "missing")
            archive.unlink()

    def test_no_snapshot_only_fallback_and_no_source_inference(self):
        result = self.result(self.hourly, 2023, False)
        (self.root / "Meteo" / "Local.csv").write_text("RESTRICTED-ORIGINAL", encoding="utf-8")
        result["weather_provenance"] = {"manifest_name": "Local.json", "source": "RESTRICTED-ORIGINAL"}
        for params in ({"bound": False}, {"context": {}}, {"year": 2024}):
            with self.subTest(params=params):
                summary, documents = self.revision(result, **params)
                self.assertNotIn(MONTHLY, documents)
                self.assertNotIn(b"RESTRICTED", documents[SCOPE])
                self.assertIn("original_weather", summary["missing"])
                self.assertIn("weather_provenance", summary["missing"])

    def test_no_fallback_to_another_role_and_no_conflicting_source_claims(self):
        result = self.result(self.hourly, 2023, True)
        result["design_evidence"] = {"design_input_sha256": {"csv_name": digest(b"different observations")}}
        inventory = Inventory(Workspace(self.root))
        inventory.add("cabling_csv", "Results", self.target.name, ".csv", expected=digest(self.hourly))
        identity = {"kind": "design", "project": "Orchard.PRJ", "variant": "VC0"}
        documents = {}
        summary = add_handover_scope(inventory, identity, result, {}, CONTEXT, documents)
        self.assertIn("hourly_results", summary["missing"])
        self.assertIn("original_weather", summary["missing"])
        self.assertNotIn(MONTHLY, documents)
        self.assertNotIn(self.weather_hash.encode(), documents[SCOPE])

    def test_conflicting_run_identity_or_recorded_result_digest_cannot_be_rebound(self):
        result = self.result(self.hourly, 2023, False)
        result["working_variant"] = "VC3"
        self.assertNotIn(MONTHLY, self.revision(result)[1])
        result["working_variant"] = "VC0"
        result["result_files"]["csv"] = digest(b"different run")
        with self.assertRaises(AssetChanged):
            self.revision(result)

    def test_post_parse_change_blocks_instead_of_publishing(self):
        inventory = Inventory(Workspace(self.root))
        result = self.result(self.hourly, 2023, False)
        scan = inventory.workspace.scan

        def change(relative, **kwargs):
            if relative == "Results/Run.csv" and kwargs.get("expected") and not kwargs.get("prefix"):
                self.target.write_bytes(self.hourly + b"\r\n")
            return scan(relative, **kwargs)

        with patch.object(inventory.workspace, "scan", side_effect=change), self.assertRaises(AssetChanged):
            self.revision(result, inventory=inventory)

    def test_scope_is_not_added_to_other_deliveries(self):
        for scope in ("ground_tracker", "stand_alone"):
            plan = self.greenfield(self.result(self.hourly, 2023, False), scope=scope, dry_run=True)
            self.assertNotIn("handover_scope", plan)
            self.assertNotIn(SCOPE, [entry["relative"] for entry in plan["files"]])
        self.assertFalse(eligible_greenfield({"kind": "sharded_design"}, {}, {}))
        self.assertFalse(eligible_greenfield({"kind": "design"}, {"operation": "engineering_revision"}, {}))
        self.assertFalse(eligible_greenfield({"kind": "design"}, {"scope": "ground_tracker"}, {"scope": "ground_sheds"}))
        self.assertFalse(eligible_greenfield({"kind": "design"}, {"preview": {"simulation": {"scope": "ground_tracker"}}}, {}))
