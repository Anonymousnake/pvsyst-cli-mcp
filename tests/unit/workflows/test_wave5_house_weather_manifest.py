"""Wave 5 (BLIND-022a): Zero-template HouseTaskRequest with weather_manifest_name."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from pydantic import ValidationError

from pvsyst_auto.api.schemas_scene import HouseTaskRequest
from pvsyst_auto.api.simulation import pvsyst_run_house_task
from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.results import fingerprint
from pvsyst_auto.weather._native_validation import CLEARNESS_LOAD_BLOCKER
from pvsyst_auto.workflows._house_preflight import _prepare
from pvsyst_auto.workflows.house import run_house_task
from tests._fixtures import init_workspace, write_utf8_crlf
from tests.unit.core.test_components import OND, PAN
from tests.unit.core.test_synthesize import FakeCLI, MET_TEXT, SITE_TEXT, _south_roof_house_and_layout


def _dated_met(met_name: str, sit_name: str, year: int) -> str:
    yy = f"{year % 100:02d}"
    body = (
        MET_TEXT.replace("Geneva_MN90_SYN.MET", met_name)
        .replace("Geneva_MN90.SIT", sit_name)
        .replace("TypeM=Synthetic", "TypeM=Imported")
    )
    return body.replace(
        "  PasAccum=60",
        f"  DateDebF=01/01/{yy} 00:00\n  DateFinF=31/12/{yy} 23:00\n  Year={year}\n  PasAccum=60",
    )


class Wave5HouseWeatherManifestTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = init_workspace(Path(tmp.name).resolve())
        self.sit = "Blind90_SRM104_Chennai.SIT"
        self.met = "Blind90_SRM104_Chennai_2020.MET"
        self.manifest_name = "Blind90_SRM104_Chennai_2020_weather.json"
        self.manifest_path = self.root / "Results" / self.manifest_name
        write_utf8_crlf(
            self.root / "Sites" / self.sit,
            SITE_TEXT.replace("Geneva_MN90.SIT", self.sit),
        )
        write_utf8_crlf(
            self.root / "Meteo" / self.met,
            _dated_met(self.met, self.sit, 2020),
        )
        write_utf8_crlf(self.root / "ComposPV/PVmodules/Lab440.PAN", PAN)
        write_utf8_crlf(self.root / "ComposPV/Inverters/Lab50.OND", OND)
        self.components = ComponentStore(self.root)
        self.store = VariantStore(self.root, self.components)
        self.cli = FakeCLI(self.root / "PVsystCLI.exe", self.root)
        self.house, self.layout = _south_roof_house_and_layout()
        self.base_spec = dict(
            weather_manifest_name=self.manifest_name,
            pan_name="Lab440.PAN",
            ond_name="Lab50.OND",
            new_project="SRM104.PRJ",
            variant_name="SRM Chennai",
            year=2020,
            house=self.house,
            layout=self.layout,
            report_pdf=False,
            shading_mode="linear",
        )

    def _write_prepared_manifest(self, name: str | None = None, **overrides) -> Path:
        target = self.root / "Results" / (name or self.manifest_name)
        sit_path = self.root / "Sites" / self.sit
        met_path = self.root / "Meteo" / self.met
        payload = {
            "status": "prepared",
            "stage": "prepared",
            "dry_run": False,
            "year": 2020,
            "time_basis": "local_standard_interval_start",
            "source_preserved": True,
            "conversion_status": "succeeded",
            "met_declarations_status": "valid",
            "native_met_load_blockers": [],
            "conversion": {"warnings": [], "diagnostics": "ok"},
            "source": {"name": "Blind90_SRM104_Chennai_2020.csv"},
            "inspection": {"metadata": {"#Data Source": "Open-Meteo ERA5 reanalysis"}},
            "artifacts": {
                "sit": str(sit_path),
                "met": str(met_path),
                "manifest": str(target),
            },
            "created_files": {
                "sit": {"name": self.sit, "sha256": fingerprint(sit_path)},
                "met": {"name": self.met, "sha256": fingerprint(met_path)},
            },
        }
        payload.update(overrides)
        target.write_text(json.dumps(payload), encoding="utf-8")
        return target

    def _run_api(self, spec: dict, **kwargs) -> dict:
        with patch("pvsyst_auto.api.simulation.variant_store", return_value=self.store), \
                patch("pvsyst_auto.api.simulation.cli", return_value=self.cli):
            return pvsyst_run_house_task(HouseTaskRequest(**spec), **kwargs)

    # ------------------------------------------------------------------ Schema validation
    def test_schema_accepts_zero_template_with_weather_manifest_only_or_partial(self):
        parsed = HouseTaskRequest(**self.base_spec)
        self.assertIsNone(parsed.site_name)
        self.assertIsNone(parsed.met_name)
        self.assertEqual(parsed.weather_manifest_name, self.manifest_name)

        only_site = HouseTaskRequest(**self.base_spec, site_name=self.sit)
        self.assertEqual(only_site.site_name, self.sit)
        self.assertIsNone(only_site.met_name)

        only_met = HouseTaskRequest(**self.base_spec, met_name=self.met)
        self.assertIsNone(only_met.site_name)
        self.assertEqual(only_met.met_name, self.met)

        blank_pair = HouseTaskRequest(**self.base_spec, site_name="", met_name="  ")
        self.assertEqual(blank_pair.weather_manifest_name, self.manifest_name)

    def test_schema_rejects_zero_template_when_site_met_and_manifest_all_omitted(self):
        no_weather = {k: v for k, v in self.base_spec.items() if k != "weather_manifest_name"}
        for extra in (
            {},
            {"weather_manifest_name": ""},
            {"weather_manifest_name": "   "},
            {"site_name": self.sit},
            {"met_name": self.met},
        ):
            with self.subTest(extra=extra), self.assertRaises(ValidationError) as ctx:
                HouseTaskRequest(**no_weather, **extra)
            self.assertIn("weather_manifest_name", str(ctx.exception))

    # ------------------------------------------------------------------ Preflight & dry-run
    def test_dry_run_resolves_sit_and_met_from_prepared_manifest_without_mutating_input(self):
        self._write_prepared_manifest()
        req = HouseTaskRequest(**self.base_spec).model_dump(exclude_none=True)
        before = deepcopy(req)

        out = run_house_task(self.store, self.components, self.cli, request=req, dry_run=True, verbose=True)
        self.assertEqual(out["status"], "ready", out.get("issues"))
        self.assertEqual(out["plan"]["site"], self.sit)
        self.assertEqual(out["plan"]["met"], self.met)
        self.assertEqual(out["weather_source"], "reanalysis_era5")
        self.assertEqual(
            out["weather_provenance"],
            {
                "manifest_name": self.manifest_name,
                "met_name": self.met,
                "sit_name": self.sit,
                "provider": "open_meteo",
                "source": "Open-Meteo ERA5 reanalysis",
                "source_type": "reanalysis_era5",
                "year": 2020,
            },
        )
        self.assertEqual(out["request_summary"]["site_name"], self.sit)
        self.assertEqual(out["request_summary"]["met_name"], self.met)
        self.assertEqual(req, before)
        self.assertEqual(list((self.root / "Projects").iterdir()), [])

    def test_partial_caller_override_fills_only_omitted_and_rejects_mismatch(self):
        self._write_prepared_manifest()
        for partial in ({"site_name": self.sit}, {"met_name": self.met}, {"site_name": "", "met_name": ""}):
            with self.subTest(partial=partial):
                out = self._run_api({**self.base_spec, **partial}, dry_run=True, verbose=True)
                self.assertEqual(out["status"], "ready", out.get("issues"))
                self.assertEqual(out["plan"]["site"], self.sit)
                self.assertEqual(out["plan"]["met"], self.met)

        bad_site = self._run_api({**self.base_spec, "site_name": "Other.SIT"}, dry_run=True)
        self.assertEqual(bad_site["status"], "blocked")
        self.assertIn("SIT", str(bad_site["issues"]))

        bad_met = self._run_api({**self.base_spec, "met_name": "Other.MET"}, dry_run=True)
        self.assertEqual(bad_met["status"], "blocked")
        self.assertIn("MET", str(bad_met["issues"]))

    def test_manifest_shapes_outputs_and_request_and_direct_prepare(self):
        for label, body in (
            (
                "outputs_dict",
                {
                    "status": "prepared",
                    "year": 2020,
                    "outputs": {"sit_name": self.sit, "met_name": self.met},
                },
            ),
            (
                "request_section",
                {
                    "status": "needs_review",
                    "year": 2020,
                    "request": {"sit_name": self.sit, "met_name": self.met},
                },
            ),
        ):
            with self.subTest(label=label):
                self.manifest_path.write_text(json.dumps(body), encoding="utf-8")
                req = HouseTaskRequest(**self.base_spec).model_dump(exclude_none=True)
                paths, plan = _prepare(self.store, self.components, req)
                self.assertEqual(plan["site"], self.sit)
                self.assertEqual(plan["met"], self.met)
                self.assertEqual(paths["site"].name, self.sit)
                self.assertEqual(paths["met"].name, self.met)

    # ------------------------------------------------------------------ Rejection / security cases
    def test_malformed_weather_assets_block_even_with_other_valid_names(self):
        for section, role, value in (("created_files", "met", {}), ("artifacts", "sit", 42)):
            with self.subTest(section=section, role=role):
                self._write_prepared_manifest(**{section: {role: value}})
                out = self._run_api(self.base_spec, dry_run=True)
                self.assertEqual(out["status"], "blocked")
                self.assertIn(role, str(out["issues"]).lower())

    def test_acquisition_manifest_and_invalid_manifests_are_rejected_cleanly(self):
        # 1. Raw acquisition manifest (*_acquisition.json)
        acq_name = "Blind90_SRM104_Chennai_2020_acquisition.json"
        (self.root / "Results" / acq_name).write_text(
            json.dumps(
                {
                    "status": "prepared",
                    "stage": "done",
                    "dry_run": False,
                    "year": 2020,
                    "provider": "open_meteo_era5",
                    "raw_preserved": True,
                    "artifacts": {
                        "csv": str(self.root / "Meteo" / "Blind90_SRM104_Chennai_2020.csv"),
                        "raw_json": str(self.root / "Meteo" / "Blind90_SRM104_Chennai_2020_raw.json"),
                        "manifest": str(self.root / "Results" / acq_name),
                    },
                    "created_files": {
                        "raw_json": {"name": "Blind90_SRM104_Chennai_2020_raw.json", "bytes": 128},
                        "csv": {"name": "Blind90_SRM104_Chennai_2020.csv", "rows": 8784},
                        "manifest": {"name": acq_name},
                    },
                }
            ),
            encoding="utf-8",
        )
        out_acq = self._run_api({**self.base_spec, "weather_manifest_name": acq_name}, dry_run=True)
        self.assertEqual(out_acq["status"], "blocked")
        self.assertIn("acquisition manifest", str(out_acq["issues"]).lower())

        # 2. Missing manifest & path traversal
        for bad_name, token in (("missing_weather.json", "not found"), ("../escape_weather.json", ".json")):
            out = self._run_api({**self.base_spec, "weather_manifest_name": bad_name}, dry_run=True)
            self.assertEqual(out["status"], "blocked")
            self.assertIn(token, str(out["issues"]))

        # 3. Symlink / reparse point manifest
        self._write_prepared_manifest()
        with patch("pvsyst_auto.workflows.house.is_reparse_point", side_effect=lambda p: p == self.manifest_path):
            out_link = self._run_api(self.base_spec, dry_run=True)
        self.assertEqual(out_link["status"], "blocked")
        self.assertIn("Linked weather manifest", str(out_link["issues"]))

        # 4. Dry-run preview manifest, year mismatch, native MET load blocker, stale SHA-256, missing SIT
        self._write_prepared_manifest(status="ready", dry_run=True)
        out_dry = self._run_api(self.base_spec, dry_run=True)
        self.assertEqual(out_dry["status"], "blocked")

        self._write_prepared_manifest(year=2021)
        out_year = self._run_api(self.base_spec, dry_run=True)
        self.assertEqual(out_year["status"], "blocked")
        self.assertIn("2021", str(out_year["issues"]))

        self._write_prepared_manifest(conversion={"warnings": [CLEARNESS_LOAD_BLOCKER], "diagnostics": ""})
        out_blocker = self._run_api(self.base_spec, dry_run=True)
        self.assertEqual(out_blocker["status"], "blocked")
        self.assertIn("native MET load error", str(out_blocker["issues"]))

        self._write_prepared_manifest(
            created_files={
                "sit": {"name": self.sit, "sha256": "stale-sit-digest"},
                "met": {"name": self.met, "sha256": fingerprint(self.root / "Meteo" / self.met)},
            }
        )
        out_digest = self._run_api(self.base_spec, dry_run=True)
        self.assertEqual(out_digest["status"], "blocked")
        self.assertIn("digest", str(out_digest["issues"]))

        self.manifest_path.write_text(
            json.dumps({"status": "prepared", "year": 2020, "met_name": self.met}),
            encoding="utf-8",
        )
        out_no_sit = self._run_api(self.base_spec, dry_run=True)
        self.assertEqual(out_no_sit["status"], "blocked")
        self.assertIn("SIT", str(out_no_sit["issues"]))

    # ------------------------------------------------------------------ Live run, resume, & background job
    def test_live_run_and_resume_with_identical_omitted_sit_met_request(self):
        self._write_prepared_manifest()
        annual = dict(metrics={"diagnostic_flags": [], "pr": 0.81}, native_roof_hourly_outputs={})

        def simulate(project, variant, *, out_csv, **kwargs):
            out_csv.write_text(
                f"Project;{project}\nSimulation variant;{Path(project).stem}.{variant}\nWeather data;{self.met}\n",
                encoding="utf-8",
            )
            return {"warnings": []}

        # First attempt stops after writing the initialized checkpoint (before project creation).
        with patch.object(self.store, "create_project", side_effect=ValueError("simulated pause")):
            paused = self._run_api(self.base_spec, dry_run=False, confirm=True, verbose=True)
        self.assertEqual((paused["status"], paused["phase"]), ("needs_attention", "initialized"))
        ckpt_path = Path(paused["artifacts"]["manifest"])
        ckpt = json.loads(ckpt_path.read_text(encoding="utf-8"))
        self.assertEqual(ckpt["request"]["site_name"], self.sit)
        self.assertEqual(ckpt["request"]["met_name"], self.met)
        self.assertEqual(ckpt["request"]["weather_manifest_name"], self.manifest_name)
        self.assertEqual(ckpt["guards"]["weather_manifest"], fingerprint(self.manifest_path))

        # Tampering the manifest before resume must block cleanly.
        original_manifest_bytes = self.manifest_path.read_bytes()
        self.manifest_path.write_text(
            json.dumps({**json.loads(original_manifest_bytes), "note": "tampered"}),
            encoding="utf-8",
        )
        tampered = self._run_api(self.base_spec, dry_run=True, resume=True)
        self.assertEqual(tampered["status"], "blocked")
        self.assertIn("changed", str(tampered["issues"]).lower())
        self.manifest_path.write_bytes(original_manifest_bytes)

        # Resume with the exact same request (still omitting site_name and met_name!).
        with patch.object(self.cli, "run_simulation", create=True, side_effect=simulate), \
                patch("pvsyst_auto.workflows.house._annual", return_value=annual), \
                patch("pvsyst_auto.workflows.house.record_effects", return_value=False):
            done = self._run_api(self.base_spec, dry_run=False, confirm=True, resume=True, verbose=True)
        self.assertEqual(done.get("phase"), "completed", done.get("issues"))
        self.assertIn(done["status"], ("completed", "needs_review"), done.get("issues"))
        self.assertEqual(done["issues"], [])
        self.assertTrue(done["native_consumption_verified"])
        self.assertEqual(done["weather_source"], "reanalysis_era5")
        self.assertEqual(done["weather_provenance"]["sit_name"], self.sit)
        self.assertEqual(done["weather_provenance"]["met_name"], self.met)

        saved = json.loads(ckpt_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["weather_source"], "reanalysis_era5")
        self.assertEqual(saved["weather_provenance"]["manifest_name"], self.manifest_name)
        self.assertEqual(saved["guards"]["weather_manifest"], fingerprint(self.manifest_path))

    def test_auto_layout_zero_template_with_weather_manifest_only_and_resume(self):
        from pvsyst_auto.components.single_diode import synthesize_ond_from_datasheet, synthesize_pan_from_datasheet

        self._write_prepared_manifest()
        pan_txt = synthesize_pan_from_datasheet(
            manufacturer="Test", model="Auto440", pnom_w=440.0,
            isc_a=13.5, voc_v=49.0, imp_a=12.8, vmp_v=34.375, width_m=1.134, height_m=1.722,
        )[0]
        ond_txt = synthesize_ond_from_datasheet(
            manufacturer="Test", model="Auto20", pnom_ac_kw=20.0, pmax_ac_kw=20.0,
            vmpp_min_v=200.0, vmpp_max_v=800.0, vabs_max_v=1000.0,
            nb_mppt=2, nb_inputs=4, idc_max_a=50.0, effic_max_pct=98.0, effic_euro_pct=97.5,
        )[0]
        write_utf8_crlf(self.root / "ComposPV/PVmodules/Auto440.PAN", pan_txt)
        write_utf8_crlf(self.root / "ComposPV/Inverters/Auto20.OND", ond_txt)
        auto_spec = dict(
            weather_manifest_name=self.manifest_name,
            pan_name="Auto440.PAN",
            ond_name="Auto20.OND",
            new_project="SRM104_Auto.PRJ",
            variant_name="SRM Auto",
            year=2020,
            auto_layout={
                "mode": "roof_flat_tilted",
                "roof": {"length_m": 20.0, "width_m": 15.0, "eave_height_m": 4.0},
                "tilt_deg": 15.0,
                "azimuth_deg": 0.0,
                "pitch_m": 2.6,
                "modules_per_string": 12,
            },
            report_pdf=False,
        )
        preview = self._run_api(auto_spec, dry_run=True, verbose=True)
        self.assertEqual(preview["status"], "ready", preview.get("issues"))
        self.assertEqual(preview["plan"]["site"], self.sit)
        self.assertEqual(preview["plan"]["met"], self.met)
        self.assertEqual(preview["weather_source"], "reanalysis_era5")

        with patch.object(self.store, "create_project", side_effect=ValueError("auto pause")):
            paused = self._run_api(auto_spec, dry_run=False, confirm=True, verbose=True)
        self.assertEqual((paused["status"], paused["phase"]), ("needs_attention", "initialized"))

        resumed_preview = self._run_api(auto_spec, dry_run=True, resume=True, verbose=True)
        self.assertEqual(resumed_preview["status"], "ready", resumed_preview.get("issues"))
        self.assertEqual(resumed_preview["design_digest"], preview["design_digest"])

    def test_background_house_job_binds_weather_manifest_without_site_or_met(self):
        self._write_prepared_manifest()
        annual = dict(metrics={"diagnostic_flags": [], "pr": 0.82}, native_roof_hourly_outputs={})
        bg_spec = {**self.base_spec, "new_project": "SRM104_BG.PRJ"}

        def simulate(project, variant, *, out_csv, **kwargs):
            out_csv.write_text(
                f"Project;{project}\nSimulation variant;{Path(project).stem}.{variant}\nWeather data;{self.met}\n",
                encoding="utf-8",
            )
            return {"warnings": []}

        with patch("pvsyst_auto.api.simulation.variant_store", return_value=self.store), \
                patch("pvsyst_auto.api.simulation.cli", return_value=self.cli), \
                patch.object(self.cli, "run_simulation", create=True, side_effect=simulate), \
                patch("pvsyst_auto.workflows.house._annual", return_value=annual), \
                patch("pvsyst_auto.workflows.house.record_effects", return_value=False):
            submitted = pvsyst_run_house_task(
                HouseTaskRequest(**bg_spec), dry_run=False, confirm=True, background=True
            )
            self.assertTrue(submitted["background"])
            job_id = submitted["job_id"]
            polled = submitted
            for _ in range(100):
                polled = pvsyst_run_house_task(job_id=job_id)
                if polled["job_status"] in ("completed", "failed"):
                    break
                time.sleep(0.05)

        self.assertEqual(polled["job_status"], "completed", polled)
        result = polled["result"]
        self.assertEqual(result.get("phase"), "completed", result.get("issues"))
        self.assertIn(result["status"], ("completed", "needs_review"), result.get("issues"))
        self.assertEqual(result["issues"], [])
        self.assertTrue(result["native_consumption_verified"])
        self.assertEqual(result["weather_source"], "reanalysis_era5")
        self.assertEqual(result["weather_provenance"]["sit_name"], self.sit)
        self.assertEqual(result["weather_provenance"]["met_name"], self.met)


if __name__ == "__main__":
    unittest.main()
