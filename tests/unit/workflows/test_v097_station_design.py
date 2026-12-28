"""Offline station CSV intake and the single-design weather boundary."""
import hashlib
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from pvsyst_auto.api import simulation
from pvsyst_auto.api._schema_compact import get_schema_by_name_json, get_schema_index_json
from pvsyst_auto.api.schemas import SingleDesignRequest, WeatherRequest
from pvsyst_auto.contracts.weather import WeatherSourceFormat
from pvsyst_auto.weather.shared import prepare_shared_weather
from pvsyst_auto.workflows import design
from pvsyst_auto.workflows._design_fact_lines import weather_header
from pvsyst_auto.workflows._design_weather import _check_weather, prepare_design_weather
from pvsyst_auto.workflows._house_sources import resolve_house_design_sources
from pvsyst_auto.workflows._input_resolution import resolve_project_inputs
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

    def test_staged_weather_path_matches_only_its_verified_filename(self):
        raw = ('#logger\n' + HEADER + '\n').encode()
        self.source.write_bytes(raw)
        entry = dict(id='logger', kind='weather', path=r'.\Meteo\hourly.csv', sha256=hashlib.sha256(raw).hexdigest())
        spec = {'design_sources': {'sources': [entry], 'inspect_only': True}}
        store = SimpleNamespace(workspace=self.workspace)
        _, roof = resolve_house_design_sources(store, spec)
        self.assertFalse(roof['issues'], roof['issues'])
        citation = roof['facts'][0]['source']
        self.assertEqual((citation['path'], citation['sha256'], citation['line']), ('Meteo/hourly.csv', entry['sha256'], 2))
        names = ['hourly.csv', 'Meteo/hourly.csv', r'Meteo\hourly.csv', './Meteo/hourly.csv', r'.\Meteo\hourly.csv']
        if os.name == 'nt':
            names.append(r'.\METEO\HOURLY.CSV')
        for name in names:
            with self.subTest(name=name):
                request = {**spec, 'weather': {'csv_name': name}}
                resolved, report = resolve_project_inputs(store, request)
                self.assertFalse(report['issues'], report['issues'])
                self.assertEqual(request['weather']['csv_name'], name)
                self.assertEqual(resolved['weather']['csv_name'], 'hourly.csv')
                self.assertEqual(report['facts'], roof['facts'])

    def test_weather_path_does_not_mask_conflicts_or_unverified_evidence(self):
        raw = (HEADER + '\n').encode()
        self.source.write_bytes(raw)
        self.source.with_name('other.csv').write_bytes(b'#other\n' + raw)
        (self.workspace / 'UserData').mkdir()
        (self.workspace / 'UserData/hourly.csv').write_bytes(b'#different\n' + raw)
        entry = dict(id='logger', kind='weather', path='Meteo/hourly.csv')
        other = dict(entry, id='second', path='Meteo/other.csv')
        note = dict(id='note', kind='design', text='Weather CSV: hourly.csv')
        cases = [('UserData/hourly.csv', [entry]), ('Meteo/../Meteo/hourly.csv', [entry]),
                 (entry['path'], [dict(entry, path='./Meteo/../Meteo/hourly.csv')]),
                 ('Meteo/sub/hourly.csv', [entry]), ('Meteo/other.csv', [entry]),
                 (entry['path'], [entry, other]), (entry['path'], [note]),
                 (entry['path'], [dict(entry, sha256='0' * 64)])]
        for name, sources in cases:
            with self.subTest(name=name, sources=sources):
                request = {'weather': {'csv_name': name}, 'design_sources': {'sources': sources}}
                resolved, report = resolve_design_facts(self.workspace, request)
                self.assertTrue(report['issues'])
                self.assertEqual(resolved['weather']['csv_name'], name)

    def test_same_weather_path_with_changed_bytes_is_not_one_source(self):
        sources = [dict(id=name, kind='weather', path='Meteo/hourly.csv') for name in ('old', 'new')]
        snapshots = [(self.source, (prefix + HEADER + '\n').encode()) for prefix in ('', '#revision\n')]
        spec = {'weather': {'csv_name': 'hourly.csv'}, 'design_sources': {'sources': sources}}
        with patch('pvsyst_auto.workflows._design_facts_extract.read_attachment', side_effect=snapshots):
            _, report = resolve_design_facts(self.workspace, spec)
        self.assertEqual(report['conflicts'][0]['facts'], [fact['id'] for fact in report['facts']])
        self.assertNotIn('weather.csv_name', report['resolved'])

    def test_weather_filenames_are_not_folded_like_equipment_labels(self):
        names = ('site-east.csv', 'site\u2013east.csv')
        entries = []
        for index, name in enumerate(names):
            self.source.with_name(name).write_text(HEADER + '\n', encoding='utf-8')
            entries.append(dict(id=f'logger{index}', kind='weather', path=f'Meteo/{name}'))
        spec = {'weather': {'csv_name': entries[1]['path']}, 'design_sources': {'sources': entries[1:]}}
        resolved, report = resolve_design_facts(self.workspace, spec)
        self.assertFalse(report['issues'], report['issues'])
        self.assertEqual(resolved['weather']['csv_name'], names[1])
        spec['weather']['csv_name'] = names[0]
        _, report = resolve_design_facts(self.workspace, spec)
        self.assertIn('weather.csv_name', [item['field'] for item in report['issues']])
        spec['design_sources']['sources'] = entries
        _, report = resolve_design_facts(self.workspace, spec)
        self.assertIn('weather.csv_name', [item['field'] for item in report['conflicts']])
        self.assertNotIn('weather.csv_name', report['resolved'])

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
