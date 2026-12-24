"""Offline station CSV intake and the single-design weather boundary."""
import hashlib
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from pvsyst_auto.api import simulation
from pvsyst_auto.api._schema_compact import get_schema_by_name_json, get_schema_index_json
from pvsyst_auto.api.schemas import SingleDesignRequest, WeatherRequest
from pvsyst_auto.contracts.weather import WeatherSourceFormat
from pvsyst_auto.weather.shared import prepare_shared_weather
from pvsyst_auto.workflows import design
from pvsyst_auto.workflows._design_fact_lines import weather_header
from pvsyst_auto.workflows._design_weather import _check_weather, prepare_design_weather
from pvsyst_auto.workflows.design_facts import resolve_design_facts
from tests.unit.workflows import test_design_flow as fixtures


HEADER = "stamp_start,GHI_Wm2,DHI_Wm2,Tair_C,Wind_ms"


def station_mapping(**changes):
    return {
        "site": {"name": "North field", "country": "United States", "data_source": "Hourly logger",
                 "latitude": 39, "longitude": -76, "altitude_m": 90, "utc_offset_minutes": -300},
        "columns": {"ghi": {"column": "GHI_Wm2", "unit": "W/m2"},
                    "dhi": {"column": "DHI_Wm2", "unit": "W/m2"},
                    "temperature": {"column": "Tair_C", "unit": "degC"}},
        "source_utc_offset_minutes": -300, "interval_label": "start", "timestamp_column": "stamp_start",
        **changes,
    }


def weather(**changes):
    return {"mode": "csv", "csv_name": "hourly.csv", "country_code": "US", "time_basis": design.TIME_BASIS,
            "source_format": station_mapping(), **changes}


class StationDesignTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name).resolve() / design.EXPECTED_WORKSPACE_BASENAME
        self.source = self.workspace / "Meteo" / "hourly.csv"
        self.source.parent.mkdir(parents=True)
        self.store = fixtures.FakeStore(self.workspace)
        self.cli = fixtures.FakeCLI(self.workspace)
        self.cli._lock = self.store.lock

    def dry_run(self, request):
        with patch.object(design, "discover_design_inputs", side_effect=fixtures.discovery_ready), \
                patch.object(design, "download_weather") as download, patch.object(design, "simulate_template") as simulate:
            result = design.simulate_design(self.cli, self.store, spec=request, dry_run=True, verbose=True)
            download.assert_not_called()
            simulate.assert_not_called()
            return result

    def test_serialized_design_dry_run_preserves_original_and_validates_hourly_year(self):
        start = datetime(2023, 1, 1)
        with self.source.open("w", encoding="utf-8", newline="") as stream:
            stream.write(HEADER.replace(",", ";") + ";flag\n")
            for hour in range(8760):
                stamp = start + timedelta(hours=hour)
                radiation = "420;95" if 7 <= stamp.hour < 18 else "0;0"
                stream.write(f"{stamp:%Y-%m-%d %H:%M};{radiation};17;2;ok\n")
        digest = hashlib.sha256(self.source.read_bytes()).hexdigest()
        before = set(self.workspace.rglob("*"))
        mapping = station_mapping(delimiter=";", timestamp_format="%Y-%m-%d %H:%M",
                                  quality={"column": "flag", "valid_values": ["ok"]})
        request = SingleDesignRequest.model_validate(fixtures.spec(year=2023, weather=weather(source_format=mapping)))
        self.assertIsInstance(request.weather.source_format, WeatherSourceFormat)
        serialized = request.model_dump(mode="json", exclude_none=True)
        self.assertEqual(SingleDesignRequest.model_validate(serialized), request)
        with patch.object(simulation, "cli", return_value=self.cli), patch.object(simulation, "variant_store", return_value=self.store), \
                patch.object(design, "discover_design_inputs", side_effect=fixtures.discovery_ready), \
                patch.object(design, "download_weather") as download, patch.object(design, "simulate_template") as simulate, \
                patch.object(design, "prepare_weather", wraps=design.prepare_weather) as prepare:
            result = simulation.pvsyst_simulate_design(request, dry_run=True)
            download.assert_not_called()
            simulate.assert_not_called()
        self.assertEqual(result["status"], "ready_for_weather", result["issues"])
        prepare.assert_called_once_with(
            self.cli, csv_name=self.source.name, year=2023, sit_name="Plant.SIT", met_name="Plant.MET",
            country_code="US", time_basis=design.TIME_BASIS, step_minutes=60, dry_run=True,
            source_format=WeatherSourceFormat.model_validate(mapping), allow_window_creation=None,
        )
        prepared = result["preview"]["prepare"]
        self.assertEqual((prepared["year"], prepared["step_minutes"], prepared["country_code"], prepared["time_basis"]),
                         (2023, 60, "US", design.TIME_BASIS))
        station = prepared["station_source"]
        self.assertEqual(station["original"], {"name": self.source.name, "sha256": digest})
        self.assertEqual(prepared["source"]["name"], Path(prepared["artifacts"]["station_canonical"]).name)
        self.assertEqual(prepared["source"]["sha256"], prepared["inspection"]["sha256"])
        self.assertNotEqual(prepared["source"]["sha256"], digest)
        self.assertEqual(station["format"], serialized["weather"]["source_format"])
        self.assertEqual(station["native_import_roles"], ["GHI", "DHI", "Tamb"])
        self.assertFalse(prepared["native_met_verified"])
        self.assertEqual(set(self.workspace.rglob("*")), before)
        self.assertEqual(hashlib.sha256(self.source.read_bytes()).hexdigest(), digest)

    def test_resource_and_dispatch_accept_dict_or_contract_model(self):
        registry = json.loads(get_schema_index_json())["schemas"]
        self.assertIn("source_format", registry["WeatherRequest"]["keys"])
        self.assertIn("WeatherSourceFormat", registry)
        root = json.loads(get_schema_by_name_json("SingleDesignRequest"))["definition"]
        resource = root["$defs"]["WeatherRequest"]
        self.assertIn({"$ref": "#/$defs/WeatherSourceFormat"}, resource["properties"]["source_format"]["anyOf"])
        self.assertFalse(root["$defs"]["WeatherSourceFormat"]["additionalProperties"])
        self.assertNotIn("source_format", resource.get("required", []))
        mapping = station_mapping(delimiter=";")
        typed = WeatherSourceFormat.model_validate(mapping)
        for value in (mapping, typed):
            request = weather(source_format=value)
            issues = []
            _check_weather(request, issues)
            self.assertEqual(issues, [])
            prepare = Mock()
            prepare_design_weather(prepare, self.cli, request, csv_name=self.source.name, year=2023, country_code="US")
            self.assertEqual(prepare.call_args.kwargs["source_format"], typed)
            self.assertEqual(prepare.call_args.kwargs["step_minutes"], 60)

    def test_untrusted_fields_and_ambiguous_station_metadata_fail_closed(self):
        typed = WeatherSourceFormat.model_validate(station_mapping())
        for request in (
            weather(source_format=station_mapping(extra=None)),
            weather(source_format=station_mapping(site={**station_mapping()["site"], "extra": ""})),
            weather(source_format=typed.model_copy(update={"delimiter": "|"})),
            weather(source_format=typed.model_copy(update={"extra": True})),
            weather(source_format=typed.model_copy(update={"site": typed.site.model_copy(update={"extra": True})})),
            weather(source_format=station_mapping(delimiter="\t")),
            weather(source_format=station_mapping(timestamp_format=" ")),
            weather(source_format=station_mapping(timestamp_column=None, calendar={
                "year": " ", "month": "mo", "day": "dy", "hour": "hr"})),
            weather(source_format=station_mapping(site={**station_mapping()["site"], "data_source": " "})),
            weather(latitude=-39), weather(longitude=76), weather(altitude=0),
        ):
            with self.subTest(request=request):
                with self.assertRaises(ValueError):
                    SingleDesignRequest.model_validate(fixtures.spec(weather=request))
                issues = []
                _check_weather(request, issues)
                self.assertIn("weather.source_format", [issue["field"] for issue in issues])
                prepare = Mock()
                with self.assertRaises(ValueError):
                    prepare_design_weather(prepare, self.cli, request)
                prepare.assert_not_called()

    def test_existing_weather_round_trip_has_no_station_fields(self):
        request = WeatherRequest(mode="existing", sit_name="Archived.SIT", met_name="Archived.MET")
        serialized = request.model_dump(exclude_none=True)
        self.assertNotIn("source_format", serialized)
        issues = []
        _check_weather(serialized, issues)
        self.assertEqual(issues, [])
        with self.assertRaisesRegex(ValueError, "source_format"):
            WeatherRequest.model_validate({**serialized, "source_format": station_mapping()})

    def test_invalid_mapping_or_clock_blocks_before_preparation(self):
        for mapping in ({}, station_mapping(site=None), station_mapping(timestamp_column="GHI_Wm2"),
                        station_mapping(source_utc_offset_minutes="-300"), station_mapping(dst=True),
                        station_mapping(interval_label="end"), station_mapping(source_utc_offset_minutes=0),
                        station_mapping(unmapped=True), station_mapping(unmapped=None), station_mapping(delimiter="\t")):
            with self.subTest(mapping=mapping):
                request = weather(source_format=mapping)
                with self.assertRaises(ValueError):
                    WeatherRequest.model_validate(request)
                result = self.dry_run(fixtures.spec(weather=request))
                self.assertEqual(result["stage"], "spec")
                self.assertIn("weather.source_format", [issue["field"] for issue in result["issues"]])
        for key, value in (("time_basis", None), ("time_basis", "UTC"), ("country_code", None), ("csv_name", None)):
            with self.subTest(field=key, value=value):
                result = self.dry_run(fixtures.spec(weather=weather(**{key: value})))
                self.assertIn("weather." + key, [issue["field"] for issue in result["issues"]])

    def test_shared_preparation_forwards_validated_station_format_once(self):
        mapping = station_mapping()
        request = weather(source_format=mapping)
        prepare = Mock(return_value={"status": "prepared", "warnings": ["unmapped wind"],
                                     "artifacts": {"manifest": "Station.json"}})
        reference, warnings, _ = prepare_shared_weather(
            self.cli, weather=request, year=2023, project_prefix="Group", prepare=prepare)
        prepare.assert_called_once()
        self.assertEqual(prepare.call_args.kwargs["source_format"], WeatherSourceFormat.model_validate(mapping))
        self.assertEqual(prepare.call_args.kwargs["step_minutes"], 60)
        self.assertEqual(warnings, ["unmapped wind"])
        self.assertEqual(reference["weather_manifest_name"], "Station.json")
        self.assertNotIn("source_format", reference)
        with self.assertRaisesRegex(ValueError, "source_format"):
            prepare_shared_weather(self.cli, weather={**request, "mode": "existing"}, year=2023,
                                   project_prefix="Group", prepare=prepare)
        prepare.assert_called_once()

    def test_non_csv_modes_reject_mapping_instead_of_ignoring_it(self):
        for mode in ("existing", "synthetic_from_site", "open_meteo", "pvgis_tmy", "nasa_power"):
            with self.subTest(mode=mode):
                request = weather(mode=mode)
                with self.assertRaisesRegex(ValueError, "source_format"):
                    WeatherRequest.model_validate(request)
                result = self.dry_run(fixtures.spec(weather=request))
                self.assertIn("weather.source_format", [issue["field"] for issue in result["issues"]])
                prepare = Mock()
                with self.assertRaisesRegex(ValueError, "source_format"):
                    prepare_design_weather(prepare, self.cli, request)
                prepare.assert_not_called()

    def test_header_is_only_filename_evidence_and_never_supplies_a_mapping(self):
        for separator in (",", ";"):
            header = HEADER.replace(",", separator)
            self.source.write_text("#logger\n" + header + "\n", encoding="utf-8-sig")
            entry = {"id": "hourly", "kind": "weather", "path": "Meteo/hourly.csv"}
            resolved, report = resolve_design_facts(self.workspace, {"design_sources": {"sources": [entry]}})
            self.assertEqual(report["issues"], [])
            self.assertEqual(report["sources"][0]["header"], header)
            self.assertEqual(report["facts"][0]["source"]["line"], 2)
            self.assertEqual(resolved["weather"], {"mode": "csv", "csv_name": self.source.name})
            self.assertNotIn("year", resolved)
        result = self.dry_run(fixtures.spec(weather=weather(source_format=None)))
        self.assertEqual((result["status"], result["stage"]), ("blocked", "weather_prepare"))
        self.assertNotIn("station_source", result["preview"]["prepare"])
        for invalid in (HEADER.replace("stamp_start", "stamp"), HEADER.replace(",Wind_ms", ""),
                        HEADER.replace("Tair_C", "air"), HEADER.replace(",", ";", 1), HEADER + ",GHI_Wm2"):
            with self.assertRaises(ValueError):
                weather_header(invalid.encode())
