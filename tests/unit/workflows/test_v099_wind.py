"""Independent text fixtures for the native hourly wind path."""
from datetime import datetime, timedelta
import hashlib
from pathlib import Path
import tempfile
import unittest

from pvsyst_auto.native.inputs import build_sfi
from pvsyst_auto.contracts.weather import WeatherSourceFormat
from pvsyst_auto.weather._source_format import translate_source
from pvsyst_auto.weather._native_validation import check_wind_flags
from pvsyst_auto.weather.preparation import (
    MEF_TEMPLATE, _import_rows, compare_native_weather, inspect_weather_csv, render_mef,
)
from pvsyst_auto.workflows._design_losses import apply_design_losses_to_vc0_text, normalize_design_losses
from pvsyst_auto.workflows._loss_model import resolve_losses
from pvsyst_auto.workflows._wind_native import read_native_thermal, write_native_thermal
from pvsyst_auto.workflows._wind_thermal import _bound_variant, _response, thermal_variables, verify_wind_thermal


VARIANT = """\ufeffPVObject_=pvVCalcul
  PVObject_PVMainArray=pvMainArray
    Flags=$00100400
    Flags2=$082A
    UFactor=24.0
    PVObject_=pvSubArray
      Version=8.1.0
      SubArrayId=1
      UVFactor=9.5
    End of PVObject pvSubArray
  End of PVObject pvMainArray
  PVObject_System=pvSystem
    SystemType=Grid
  End of PVObject pvSystem
End of PVObject pvVCalcul
""".replace("\n", "\r\n")


class WindNativeTests(unittest.TestCase):
    def test_both_loss_contracts_write_exact_coefficients(self):
        for speed_term in (0, 1.375):
            spec = {}
            config = {"reference": "thermal specification", "u_factor": 21.125, "wind_factor": speed_term, "budget": 0}
            evidence = resolve_losses(spec, config)
            self.assertEqual(evidence["parameters"]["wind_factor"]["value"], speed_term)
            parsed, issues = normalize_design_losses(spec["losses"])
            self.assertEqual(issues, [])
            self.assertEqual(parsed["main_array_updates"], {"UFactor": 21.125, "wind_factor": speed_term})
            updated, meta = apply_design_losses_to_vc0_text(VARIANT, store=None, parsed_losses=parsed)
            self.assertEqual(read_native_thermal(updated), (21.125, speed_term))
            self.assertFalse(meta["thermal"]["effect_verified"])

    def test_no_mounting_fallback_conflict_or_yearly_soiling_approximation(self):
        for losses in ({"wind_factor": 0}, {"UFactor": 20, "wind_factor": True},
                       {"UFactor": 22.0001, "wind_factor": 1}, {"soiling": 1.25}):
            self.assertTrue(normalize_design_losses(losses)[1])
        config = {"mounting": "open_rack", "reference": "test", "budget": 0, "wind_factor": 0}
        with self.assertRaises(ValueError):
            resolve_losses({}, config)
        with self.assertRaises(ValueError):
            resolve_losses({"losses": {"UFactor": 22, "wind_factor": 2}}, {**config, "u_factor": 22})
        with self.assertRaises(ValueError):
            resolve_losses({}, {**config, "u_factor": 22, "soiling_pct": 1.25})
        self.assertEqual(normalize_design_losses({"soiling": 1.2})[0]["soiling"],
                         {"mode": "constant", "yearly_loss_pct": 1.2})
        self.assertEqual(normalize_design_losses({"UFactor": 22})[0]["main_array_updates"], {"UFactor": 22})

    def test_pair_insertion_replacement_and_explicit_zero(self):
        with self.assertRaises(ValueError):
            read_native_thermal(VARIANT)
        updated = write_native_thermal(VARIANT, u_factor=22.5, wind_factor=1.75)
        self.assertEqual(updated, VARIANT.replace("UFactor=24.0", "UFactor=22.500\r\n    UVFactor=1.750"))
        self.assertEqual(read_native_thermal(updated), (22.5, 1.75))
        zero = write_native_thermal(updated, u_factor=24, wind_factor=0)
        self.assertEqual(zero, updated.replace("22.500", "24.000").replace("1.750", "0.000"))
        self.assertEqual(read_native_thermal(zero), (24, 0))

    def test_unsafe_or_ambiguous_native_input_is_not_overwritten(self):
        for before, after in (("Grid", "StandAlone"), ("$082A", "$FFFF"), ("8.1.0", "7.0.0"),
                              ("24.0", "NaN"), ("24.0", "24\nUFactor=25"), ("24.0", "24\nuvfactor=3"),
                              ("24.0", "24\nUVFactor=0\nUVFactor=1")):
            with self.subTest(after=after), self.assertRaises(ValueError):
                write_native_thermal(VARIANT.replace(before, after), u_factor=21, wind_factor=0)

    def test_no_implicit_coefficient_or_rounding(self):
        for uc, uv in ((None, 1), (24, None), (24, False), (24, -1), (24, 0.0001), (24, float("nan"))):
            with self.subTest(uc=uc, uv=uv), self.assertRaises(ValueError):
                write_native_thermal(VARIANT, u_factor=uc, wind_factor=uv)

    def test_hourly_import_and_export_fields(self):
        self.assertEqual(render_mef(), MEF_TEMPLATE)
        wind = render_mef(include_wind=True)
        self.assertIn("VarASCIIList, list of=4 tVarASCII", wind)
        self.assertEqual(wind.count("VarIdent=WindVel"), 1)
        self.assertIn("VarType=WindVel\n      NoField=5\n      FieldMult=1.00000\n      UnitId=m_s", wind)
        with self.assertRaises(ValueError):
            render_mef(30, include_wind=True)
        with tempfile.TemporaryDirectory() as folder:
            sfi = build_sfi(Path(folder) / "hourly.SFI", list(thermal_variables())).read_text(encoding="utf-8-sig")
            self.assertIn("TypeValW=Hour", sfi)
            self.assertIn("viT_Amb,viWindVel,viTArray,", sfi)
            self.assertIn("viEArray,viEOutInv,viE_Grid,", sfi)


class WindWeatherTests(unittest.TestCase):
    year = 2021

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.source = self.folder / "source.csv"
        self.native = self.folder / "hourly.csv"
        self.station = self.folder / "station.csv"

    @classmethod
    def setUpClass(cls):
        source = ["#Weather data hourly data", "#Site;Plain", "#Country;China", "#Data Source;Test",
                  "#Time step;Hour", "#Latitude;35", "#Longitude;120", "#Altitude;200", "#Time Zone;8",
                  "Year;Month;Day;Hour;GHI;DHI;Tamb;WindVel", ";;;;W/m2;W/m2;deg.C;m/s"]
        native = ["PVSYST 8.1.7", "date;GlobHor;DiffHor;T_Amb;WindVel;TArray;GlobInc;GlobEff;EArray;EOutInv;E_Grid",
                  ";W/m2;W/m2;degC;m/s;degC;W/m2;W/m2;kW;kW;kW"]
        station = ["time,total,sky,air,speed"]
        start = datetime(cls.year, 1, 1)
        for hour in range(8760):
            stamp = start + timedelta(hours=hour)
            ghi = 480 if 7 <= stamp.hour < 17 else 0
            speed = (hour % 10) / 2
            source.append(f"{stamp:%Y;%m;%d;%H};{ghi};{ghi // 3};18;{speed}")
            native.append(f"{stamp:%d/%m/%y %H:%M};{ghi};{ghi // 3};18;{speed};25;{ghi};{ghi};3;2;2")
            station.append(f"{stamp:%Y-%m-%d %H:%M},{ghi},{ghi // 3},18,{speed}")
        cls.source_text, cls.native_text, cls.station_text = ("\n".join(rows) + "\n" for rows in (source, native, station))

    def _write_year(self):
        self.source.write_text(self.source_text, encoding="utf-8")
        self.native.write_text(self.native_text, encoding="utf-8")

    def _verify(self, wind_factor=1.3, year=2021):
        return verify_wind_thermal(self.native, weather_path=self.source, year=year, u_factor=24, wind_factor=wind_factor)

    def test_station_wind_is_opt_in_and_requires_units_and_distinct_mapping(self):
        self.station.write_text(self.station_text, encoding="utf-8")
        self.native.write_text(self.native_text, encoding="utf-8")
        spec = WeatherSourceFormat.model_validate({
            "site": {"name": "Plain", "country": "China", "data_source": "Test", "latitude": 35,
                     "longitude": 120, "altitude_m": 200, "utc_offset_minutes": 480},
            "columns": {"ghi": {"column": "total", "unit": "W/m2"}, "dhi": {"column": "sky", "unit": "W/m2"},
                        "temperature": {"column": "air", "unit": "deg.C"}},
            "timestamp_column": "time", "source_utc_offset_minutes": 480, "interval_label": "start",
        })
        old, _, previous = translate_source(self.station, None, spec, self.year, 60)
        self.assertNotIn(b"WindVel", old)
        self.assertEqual(previous["unmapped_columns"], ["speed"])
        for column, unit in (("speed", "km/h"), ("missing", "m/s"), ("air", "m/s")):
            with self.assertRaises(ValueError):
                translate_source(self.station, None, spec, self.year, 60, wind_column={"column": column, "unit": unit})
        canonical, _, evidence = translate_source(self.station, None, spec, self.year, 60,
                                                   wind_column={"column": "speed", "unit": "m/s"})
        self.assertEqual(evidence["unmapped_columns"], [])
        self.assertIn(b";WindVel\n", canonical)
        self.assertIn(b";m/s\n", canonical)
        self.source.write_bytes(canonical)
        report = inspect_weather_csv(self.source, self.year)
        self.assertTrue(report["valid"])
        self.assertEqual(list(_import_rows(self.source, report, None, True))[7][-1], 3.5)
        self.assertFalse(compare_native_weather(self.native, self.source, report)["needs_review"])

    def test_coverage_units_missing_negative_and_stale_source(self):
        self._write_year()
        report = inspect_weather_csv(self.source, self.year)
        self.assertEqual(self._verify(year=2022)["status"], "unverified")
        original = self.source.read_text(encoding="utf-8")
        for before, after in ((";m/s", ";km/h"), (";18;0.5", ";18;"), (";18;0.5", ";18;-1"),
                              (";WindVel", ";Other"), ("2021;01;01;01", "2021;01;01;02")):
            self.source.write_text(original.replace(before, after, 1), encoding="utf-8")
            result = self._verify()
            self.assertEqual(result["status"], "unverified")
            self.assertNotIn("weather_status", result)
        with self.assertRaisesRegex(ValueError, "changed"):
            compare_native_weather(self.native, self.source, report)

    def test_input_match_is_not_proof_and_zero_remains_unverified(self):
        self._write_year()
        for wind, reason in ((0, "invariance"), (1.35, "variant")):
            result = self._verify(wind)
            self.assertEqual(result["weather_status"], "matched", result)
            self.assertEqual(result["rows"], 8760)
            self.assertEqual(result["status"], "unverified")
            self.assertIn(reason, result["issues"][0])
        original = self.native.read_text(encoding="utf-8")
        self.native.write_text(original.replace(";18;0.5;25", ";18;3.5;25", 1), encoding="utf-8")
        mismatch = self._verify()
        self.assertEqual(mismatch["status"], "unverified")
        self.assertEqual(mismatch["max_wind_delta_m_s"], 3)
        self.native.write_text(original.replace(";m/s;", ";km/h;"), encoding="utf-8")
        self.assertIn("m/s", self._verify()["issues"][0])
        self.native.write_text(original.replace(";TArray;", ";Other;"), encoding="utf-8")
        self.assertIn("TArray", self._verify()["issues"][0])

    def test_no_inference_from_flags_or_stale_import(self):
        check_wind_flags({"root": {"Flags": [{"value": "$01C3"}]}})
        for flags in ([], [{"value": "$0143"}], [{"value": "$01C3"}] * 2):
            with self.assertRaises(ValueError):
                check_wind_flags({"root": {"Flags": flags}})
        self._write_year()
        report = inspect_weather_csv(self.source, self.year)
        prepared = self.folder / "import.csv"
        prepared.write_text("Date,GHI,DHI,Tamb,WindVel\n2021-01-01 00:00,0,0,18,1\n", encoding="utf-8")
        report["native_import"] = {"path": str(prepared), "sha256": hashlib.sha256(prepared.read_bytes()).hexdigest()}
        with self.assertRaisesRegex(ValueError, "WindVel differs"):
            compare_native_weather(self.native, self.source, report)
        prepared.write_text("stale", encoding="utf-8")
        with self.assertRaises(ValueError):
            compare_native_weather(self.native, self.source, report)

    def test_equal_weather_and_both_physical_responses_required(self):
        control = dict(month=1, GlobHor=500, DiffHor=100, T_Amb=22, WindVel=4, GlobInc=510, GlobEff=490,
                       TArray=40, EArray=100, EOutInv=98)
        active = dict(control, TArray=37, EArray=101, EOutInv=99)
        self.assertEqual(_response([active], [control])["simultaneous_response_hours"], 1)
        for altered in (control, dict(active, WindVel=5), dict(active, TArray=40), dict(active, EOutInv=98)):
            with self.assertRaises(ValueError):
                _response([altered], [control])
        with self.assertRaisesRegex(ValueError, "month"):
            _response([active, dict(control, month=2)], [control, dict(control, month=2)])

    def test_control_binds_native_project_components_and_stale_variant(self):
        paths = ("Projects/Plant.PRJ", "Sites/Plain.SIT", "Meteo/Plain.MET", "ComposPV/PVmodules/Mod.PAN",
                 "ComposPV/Inverters/Inv.OND")
        for name in paths:
            target = self.folder / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("test input", encoding="utf-8")
        assets = {key: {"path": str(self.folder / name), "sha256": hashlib.sha256(b"test input").hexdigest()}
                  for key, name in (("weather_sit", paths[1]), ("weather_met", paths[2]))}
        variant = self.folder / "Projects/Plant.VC1"
        template = VARIANT.replace("  PVObject_PVMainArray", (
            "  PVObject_SiteSimul=pvSite\n    NomF=Plain.SIT\n  End of PVObject pvSite\n"
            "  PVObject_MeteoSimul=pvMeteo\n    NomF=Plain.MET\n  End of PVObject pvMeteo\n  PVObject_PVMainArray"
        )).replace("SubArrayId=1", "SubArrayId=1\n      PVModule=Mod.PAN\n      GInverter=Inv.OND")
        variant.write_text(write_native_thermal(template, u_factor=20, wind_factor=1), encoding="utf-8", newline="")
        self.native.write_text("PVSYST 8.1.7\nProject;Plant.PRJ\nGeographical Site;Plain.SIT\nWeather data;Plain.MET\n"
                               "Simulation variant;Plant.VC1\ndate;WindVel\n", encoding="utf-8")
        _, inputs = _bound_variant(self.native, variant, assets, (20, 1), {})
        self.assertEqual(set(inputs), {Path(name).name for name in paths})
        with self.assertRaisesRegex(ValueError, "requested pair"):
            _bound_variant(self.native, variant, assets, (20, 2), {})
        import os

        future = self.native.stat().st_mtime + 60
        os.utime(variant, (future, future))
        with self.assertRaisesRegex(ValueError, "changed after"):
            _bound_variant(self.native, variant, assets, (20, 1), {})
