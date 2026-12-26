"""Independent synthetic SFI exports for the plant inverter-output audit."""
import hashlib
import json
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pvsyst_auto.components.builder import build_sourced_component
from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.engineering import inverter_output
from pvsyst_auto.engineering.inverter_output import audit_inverter_output
from pvsyst_auto.project.synthesize import synthesize_project_text, synthesize_variant_text
from pvsyst_auto.project.variants import VariantStore
from tests._fixtures import init_workspace


LIMIT = {"max_active_kw": 8, "source": "Acceptance sheet, plant AC maximum, revision B"}


def export(year=2025, step=60, unit="kW", readings=None):
    period = "Hourly" if step == 60 else f"{step} minute"
    lines = ["PVSYST", f"Simulation:;{period} values; from 01/01/{year % 100:02}; to 31/12/{year % 100:02}",
             "", "date;E_Grid;EOutInv;EArray", f";kW;{unit};kW", ""]
    stamp = datetime(year, 1, 1)
    interval = timedelta(minutes=step)
    samples = readings or {}
    index = 0
    while stamp.year == year:
        lines.append(f"{stamp.day:02}/{stamp.month:02}/{year % 100:02} {stamp.hour:02}:{stamp.minute:02};"
                     f"90;{samples.get(index, '0')};99")
        stamp += interval
        index += 1
    return "\r\n".join(lines) + "\r\n"


class InverterOutputTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.hourly = export(readings={12: "8.000", 35: "7.9999"})
        cls.half_hourly = export(year=2024, step=30, unit="Wh", readings={1: "4000.0", 17567: "4000.10"})

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "run.csv"

    def audit(self, text, *, limit=LIMIT, year=2025):
        data = text.encode("utf-8-sig")
        self.path.write_bytes(data)
        result = audit_inverter_output(self.path, limit=limit, year=year)
        self.assertEqual(self.path.read_bytes(), data)
        json.dumps(result, allow_nan=False)
        self.assertNotIn(self.path.parent.name, json.dumps(result))
        return result

    def assert_unverified(self, result):
        self.assertEqual(result["status"], "unverified")
        self.assertTrue(result["issues"])
        self.assertTrue(all(isinstance(issue, str) and issue for issue in result["issues"]))

    def test_equal_printed_peak_is_not_an_exceedance_or_a_grid_check(self):
        result = self.audit(self.hourly)
        self.assertEqual(result["status"], "within_limit")
        self.assertEqual(result["max_active_kw"], 8)
        self.assertEqual(result["source"], LIMIT["source"])
        self.assertEqual(result["peak_kw"], 8)
        self.assertEqual(result["peak"]["raw_value"], "8.000")
        self.assertEqual(result["peak"]["print_resolution_kw"], 0.001)
        self.assertEqual(result["exceedance_count"], 0)
        self.assertEqual(result["exceedances"], [])
        self.assertEqual(result["issues"], [])
        basis = result["provenance"]
        self.assertEqual(basis["source_sha256"], hashlib.sha256(self.path.read_bytes()).hexdigest())
        self.assertEqual((basis["column"], basis["unit"], basis["rows"], basis["step_minutes"]),
                         ("EOutInv", "kW", 8760, 60))
        self.assertTrue(basis["complete_year"])

    def test_preserve_every_lexeme_even_below_float_spacing_and_decimal_context(self):
        tiny = "8.000000000000000000000000000000001"
        text = export(readings={0: tiny, 1: "8.0000001", 3: "+8.0100", 8759: "8.100E+0"})
        result = self.audit(text)
        self.assertEqual(result["status"], "exceeded")
        self.assertEqual(result["exceedance_count"], 4)
        self.assertEqual(result["peak_kw"], 8.1)
        rows = result["exceedances"]
        self.assertEqual([(row["timestamp"], row["raw_value"]) for row in rows], [
            ("01/01/25 00:00", tiny), ("01/01/25 01:00", "8.0000001"),
            ("01/01/25 03:00", "+8.0100"), ("31/12/25 23:00", "8.100E+0")])
        self.assertEqual(rows[0]["power_kw_exact"], tiny)
        self.assertEqual(rows[2]["print_resolution_kw"], 0.0001)
        self.assertEqual(rows[3]["print_resolution_kw"], 0.001)
        self.assertEqual(rows[3]["power_kw"], 8.1)
        self.assertEqual(rows[3]["line"], 8766)
        self.assertEqual(result["peak"], rows[3])

    def test_documented_overload_and_reaudit_changed_file(self):
        overload = {"max_active_kw": 8.5, "source": "Documented overload allowance"}
        first = self.audit(self.hourly.replace("8.000", "8.450"), limit=overload)
        second = self.audit(self.hourly.replace("8.000", "8.501"), limit=overload)
        self.assertEqual((first["status"], second["status"]), ("within_limit", "exceeded"))
        self.assertNotEqual(first["provenance"]["source_sha256"], second["provenance"]["source_sha256"])

    def test_subhourly_energy_is_divided_by_duration_but_power_is_not(self):
        energy = self.audit(self.half_hourly, year=2024)
        self.assertEqual(energy["status"], "exceeded")
        self.assertEqual(energy["provenance"]["rows"], 17568)
        self.assertEqual(energy["provenance"]["step_minutes"], 30)
        self.assertEqual(energy["exceedance_count"], 1)
        self.assertEqual(energy["peak_kw"], 8.0002)
        self.assertEqual(energy["peak"]["print_resolution_kw"], 0.00002)
        self.assertEqual(energy["peak"]["timestamp"], "31/12/24 23:30")
        power = self.audit(self.half_hourly.replace(";Wh;", ";W;"), year=2024)
        self.assertEqual(power["status"], "within_limit")
        self.assertEqual(power["peak_kw"], 4.0001)





    def test_changed_snapshot_cannot_pass(self):
        self.path.write_bytes(self.hourly.encode("utf-8-sig"))
        replacement = self.path.with_name("replacement.csv")
        replacement.write_bytes(self.path.read_bytes())
        with patch.object(Path, "stat", return_value=replacement.stat()):
            result = audit_inverter_output(self.path, limit=LIMIT, year=2025)
        self.assert_unverified(result)
        self.assertFalse(result["provenance"]["complete_year"])
        self.assertIn("changed", result["issues"][0])

    def test_unknown_or_invalid_cap_is_never_a_pass(self):
        self.assert_unverified(self.audit(self.hourly, limit=None))
        self.assert_unverified(self.audit(self.hourly, limit={"nominal_kw": 8, "grid_limit_kw": 8}))
        for limit in ({}, {"nominal_kw": 8}, {"grid_limit_kw": 8}, {"max_active_kw": 8},
                      dict(LIMIT, source="  "), dict(LIMIT, source=False), dict(LIMIT, max_active_kw=True),
                      dict(LIMIT, max_active_kw="8"), dict(LIMIT, max_active_kw=0),
                      dict(LIMIT, max_active_kw=float("inf")), dict(LIMIT, max_active_kw=float("nan"))):
            with self.subTest(limit=limit):
                self.assertIsNone(inverter_output._bound(limit))

    def test_full_clock_not_just_row_count(self):
        for year in (None, 2026, 2025.0, True, 9999):
            with self.subTest(year=year):
                self.assert_unverified(self.audit(self.hourly, year=year))
        lines = self.hourly.splitlines(keepends=True)
        for text in ("".join(lines[:-1]), self.hourly + lines[-1], self.hourly.replace(lines[6], ""),
                     self.hourly.replace(lines[80], lines[81]), self.hourly.replace(lines[80], ""),
                     self.hourly.replace(lines[80] + lines[81], lines[81] + lines[80]),
                     self.hourly.replace("01/02/25 10:00", "01/02/25 10:01"),
                     self.hourly.replace("01/02/25 10:00", "01/02/24 10:00"),
                     self.hourly.replace("01/01/25 01:00", "01/01/25 00:07"),
                     self.hourly + "totals;1;0;0\r\n"):
            with self.subTest(length=len(text)):
                self.assert_unverified(self.audit(text))

    def test_bad_declarations_or_ambiguous_columns(self):
        for old, new in (("Hourly", "Daily"), ("Hourly", "15 minute"), ("to 31/12/25", "to 30/12/25"),
                         ("from 01/01/25", "from 01/01/24"), ("EOutInv", "PGridLim"),
                         ("EArray", "eoutinv"), ("EArray", "EOutInv"), ("date;", "month;"),
                         (";kW;kW;kW", ";kW;kW"), (";kW;kW;kW", "h;kW;kW;kW"),
                         (";kW;kW;kW", ";kW;;kW"), (";kW;kW;kW", ";kW;kVA;kW"),
                         (";kW;kW;kW", ";kW;kWh/m2;kW")):
            with self.subTest(new=new):
                self.assert_unverified(self.audit(self.hourly.replace(old, new)))







class NativeLimitFixture(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = init_workspace(Path(directory.name))
        self.components = ComponentStore(self.root)
        self.ond = self.root / "ComposPV/Inverters/Device.OND"
        self.sidecar = self.root / "Results/Device.OND.sources.json"
        project = synthesize_project_text(project_comment="Example", met_name="Sun.MET", site_body=["Latitude=10"])
        (self.root / "Projects/Panel.PRJ").write_bytes(project.encode())
        self.parameters = self.variant([{"subarray_id": 1, "n_inverter": 3, "n_string_ch": 6}])

    def variant(self, arrays):
        text = synthesize_variant_text(variant_comment="Array", site_body=["Latitude=10"], meteo_lines=[],
                                       orientations=[{"id": 1}], subarrays=arrays, default_ond="Device.OND")
        (self.root / "Projects/Panel.VC0").write_bytes(text.encode())
        return VariantStore(self.root, self.components).inspect_parameters("Panel.PRJ", "VC0", include_topology=True)

    def build(self, maximum=6):
        ratings = [("PNomConv", 6, "kW", "Rated AC power"), ("VMppMin", 190, "V", "Minimum MPPT"),
                   ("VMPPMax", 800, "V", "Maximum MPPT"), ("VAbsMax", 990, "V", "Absolute maximum voltage"),
                   ("NbMPPT", 2, "count", "Trackers")]
        if maximum is not None:
            ratings.append(("PMaxOUT", maximum, "kW", "Maximum active AC output power"))
        declarations = [dict(field=key, value=value, unit=unit, source_id="lab", excerpt=f"{label}: {value} {unit}",
                             source_value_text=str(value), source_unit_text=unit) for key, value, unit, label in ratings]
        sources = {"lab": dict(kind="manufacturer", model="Inv-A", title="Beacon Inv-A ratings",
                               locator="Ratings sheet, table 1", text="Beacon Inv-A\n" + "\n".join(
                                   row["excerpt"] for row in declarations))}
        result = build_sourced_component(self.components, component_type="OND", new_name=self.ond.name,
                                         manufacturer="Beacon", model="Inv-A", sources=sources,
                                         declarations=declarations, acknowledge_inherited_model=True, dry_run=False)
        self.assertTrue(result["component_created"], result["issues"])


class NativeLimitTests(NativeLimitFixture):
    def derive(self, parameters=None):
        return inverter_output.native_inverter_limit(self.parameters if parameters is None else parameters,
                                                     self.components)

    def test_only_cited_active_maximum_times_physical_units(self):
        self.build()
        limit = self.derive()
        self.assertEqual(set(limit), {"max_active_kw", "source"})
        self.assertEqual(limit["max_active_kw"], 18)
        self.assertIn("PMaxOUT", limit["source"])
        self.assertIn(self.parameters["sha256"], limit["source"])
        self.assertIn(hashlib.sha256(self.ond.read_bytes()).hexdigest(), limit["source"])
        self.assertNotIn(str(self.root), limit["source"])
        csv_path = self.root / "Results/hourly.csv"
        csv_path.write_bytes(export(readings={8: "18.0001"}).replace(";90;", ";12;").encode())
        result = audit_inverter_output(csv_path, limit=limit, year=2025)
        self.assertEqual(result["status"], "exceeded")
        self.assertEqual(result["provenance"]["startup_and_low_load"], "unverified")

    def test_synthesized_nominal_fallback_and_unbound_files_do_not_count(self):
        self.assertIsNone(self.derive())
        self.build(maximum=None)
        self.assertIsNone(self.derive())
        self.sidecar.unlink()
        self.assertIsNone(self.derive())

    def test_conflicting_missing_or_apparent_source_cannot_supply_a_bound(self):
        self.build()
        original = json.loads(self.sidecar.read_text(encoding="utf-8"))
        for change in ({"unit": "kVA"}, {"model": "Inv-B"}, {"kind": "assumption"}, {"value": 7},
                       {"reference_match": False}, {"excerpt": "Maximum apparent output: 6 kVA"},
                       {"excerpt": "Grid export limit: 6 kW"}, {"excerpt": "Nominal AC: 6 kW"}):
            with self.subTest(change=change):
                record = deepcopy(original)
                next(row for row in record["provenance"] if row["field"] == "PMaxOUT").update(change)
                self.sidecar.write_text(json.dumps(record), encoding="utf-8")
                self.assertIsNone(self.derive())
        original["provenance"].append(next(row for row in original["provenance"] if row["field"] == "PMaxOUT"))
        self.sidecar.write_text(json.dumps(original), encoding="utf-8")
        self.assertIsNone(self.derive())
