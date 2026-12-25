"""Synthetic acceptance cases. Only ProductReadbackTests exercises repository code."""
from __future__ import annotations

import math
import unittest
from datetime import datetime, timedelta
from io import StringIO

from .physical_checks import check_inverter_year, check_roof_change, check_wind_response


FIRST = datetime(2027, 1, 1)
BANK = {"count": 2, "nominal_kw": 17.5, "hard_kw": 19.25, "verified": True}
YEAR = {"year": 2027, "unit": "kW", "banks": [BANK]}


def _year(*, end_label=False):
    return [{"date": FIRST + timedelta(hours=offset + int(end_label)),
             "EOutInv": 26 if 8 <= offset % 24 <= 16 else 0, "IL_Pmax": 0}
            for offset in range(8760)]


class InverterEvidenceTests(unittest.TestCase):
    def test_verified_overload_band_and_exact_ceiling_are_not_violations(self):
        readings = _year()
        readings[12]["EOutInv"] = 35
        readings[36]["EOutInv"] = 37
        readings[60]["EOutInv"] = 38.5
        report = check_inverter_year(readings, require_no_clipping=True, **YEAR)
        self.assertEqual(report, {"peak_kw": 38.5, "peak_at": datetime(2027, 1, 3, 12), "above_nominal_hours": 2})

    def test_single_excess_at_end_is_not_clamped_averaged_or_hidden_by_grid_losses(self):
        readings = _year()
        readings[-1].update(EOutInv=38.501, E_Grid=33)
        with self.assertRaisesRegex(AssertionError, "38.501 kW at 2027-12-31 23:00:00 exceeds verified 38.5"):
            check_inverter_year(readings, **YEAR)
        self.assertEqual(readings[-1]["EOutInv"], 38.501)

    def test_count_and_bounds_of_hard_excesses_are_distinct_from_nameplate_and_peak(self):
        rows = _year()
        for offset, power in ((12, 37), (36, 38.55), (60, 41.75), (84, 38.5), (108, 39)):
            rows[offset]["EOutInv"] = power
        rows[14]["IL_Pmax"] = 0.03
        with self.assertRaises(AssertionError) as failure:
            check_inverter_year(rows, require_no_clipping=True, **YEAR)
        diagnostic = str(failure.exception)
        self.assertIn("41.75 kW at 2027-01-03 12:00:00", diagnostic)
        self.assertIn("hard_exceedance_hours=3, first=2027-01-02 12:00:00, last=2027-01-05 12:00:00", diagnostic)
        self.assertIn("nonzero IL_Pmax at 2027-01-01 14:00:00", diagnostic)

    def test_invalid_tail_prevents_a_physical_verdict_even_after_excess_and_clipping(self):
        rows = _year()
        rows[12].update(EOutInv=44, IL_Pmax=0.1)
        final = rows[-1]
        for change, reason in ((dict(date=rows[-2]["date"]), "row 8760"), (dict(EOutInv=math.nan), "EOutInv"),
                               (dict(EOutInv=math.inf), "EOutInv"), (dict(IL_Pmax=math.nan), "IL_Pmax"),
                               (dict(IL_Pmax=math.inf), "IL_Pmax")):
            rows[-1] = {**final, **change}
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, reason):
                check_inverter_year(iter(rows), require_no_clipping=True, **YEAR)
        with self.assertRaisesRegex(ValueError, "got 8759"):
            check_inverter_year(rows[:-1], require_no_clipping=True, **YEAR)

    def test_hour_ending_units_and_mixed_fleet_with_restricted_output(self):
        banks = [BANK, {"count": 1, "nominal_kw": 4.5, "hard_kw": 4, "verified": True}]
        for unit, peak in (("Wh", 42500), ("W", 42500), ("kWh", 42.5), ("MW", 0.0425), ("MWh", 0.0425)):
            with self.subTest(unit=unit):
                rows = _year(end_label=True)
                for row in rows:
                    row["EOutInv"] = 0
                rows[11]["EOutInv"] = peak
                result = check_inverter_year(rows, year=2027, unit=unit, banks=banks, timestamp_label="end")
                self.assertAlmostEqual(result["peak_kw"], 42.5)
                self.assertEqual(result["peak_at"], datetime(2027, 1, 1, 12))
                rows[11]["EOutInv"] = peak * 1.001
                with self.assertRaisesRegex(AssertionError, "exceeds verified 42.5"):
                    check_inverter_year(rows, year=2027, unit=unit, banks=banks, timestamp_label="end")

    def test_nameplate_is_not_proof_and_all_banks_must_have_verified_caps(self):
        for change in ({"verified": False}, {"verified": "true"}, {"count": True}, {"count": 0},
                       {"hard_kw": None}, {"hard_kw": math.inf}, {"nominal_kw": -1}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                check_inverter_year(_year(), year=2027, unit="kW", banks=[BANK, {**BANK, **change}])
        readings = _year()
        readings[14]["EOutInv"] = 35.01
        with self.assertRaisesRegex(AssertionError, "exceeds verified 35"):
            check_inverter_year(readings, year=2027, unit="kW", banks=[{**BANK, "hard_kw": 17.5}])

    def test_count_alone_cannot_validate_the_clock(self):
        rows = _year()
        duplicate = rows[:3900] + [rows[3899]] + rows[3901:]
        half_hourly = [{**row, "date": FIRST + timedelta(minutes=30 * index)} for index, row in enumerate(rows)]
        for label, readings in (("missing", rows[:-1]), ("extra", rows + [rows[0]]), ("wrong origin", _year(end_label=True)),
                                ("duplicate and gap", duplicate), ("half hour", half_hourly)):
            with self.subTest(label=label), self.assertRaisesRegex(ValueError, "8760"):
                check_inverter_year(readings, **YEAR)
        for change in ({"year": 2028}, {"year": 2026}, {"timestamp_label": "center"}, {"unit": "kVA"}, {"unit": ""}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                check_inverter_year(rows, **{**YEAR, **change})

    def test_missing_generation_and_clipping_evidence_are_not_zero(self):
        rows = _year()
        for value in (None, math.nan, math.inf, True, -0.1):
            rows[7]["EOutInv"] = value
            with self.subTest(value=value), self.assertRaises(ValueError):
                check_inverter_year(rows, **YEAR)
        rows[7] = {"date": rows[7]["date"], "E_Grid": 14}
        with self.assertRaisesRegex(ValueError, "EOutInv"):
            check_inverter_year(rows, **YEAR)
        rows[7]["EOutInv"] = 15
        with self.assertRaisesRegex(ValueError, "IL_Pmax"):
            check_inverter_year(rows, require_no_clipping=True, **YEAR)
        rows[7]["IL_Pmax"] = 0.02
        with self.assertRaisesRegex(AssertionError, "IL_Pmax"):
            check_inverter_year(rows, require_no_clipping=True, **YEAR)


THERMAL = dict(uc=20, uv=2.5, heat_fraction=0.75, power_at_25_kw=10, gamma_per_c=-0.004)
CALM = dict(GlobInc=800, T_Amb=15, WindVel=0, TArray=45, EArray=9.2)
BREEZE = dict(GlobInc=800, T_Amb=15, WindVel=4, TArray=35, EArray=9.6)
WINDY = dict(GlobInc=800, T_Amb=15, WindVel=8, TArray=30, EArray=9.8)


class ControlledWindTests(unittest.TestCase):
    def test_independent_heat_balance_and_zero_wind_coefficient_control(self):
        check_wind_response([WINDY, CALM, BREEZE], **THERMAL)
        flat = [CALM, {**CALM, "WindVel": 8}]
        check_wind_response(flat, **{**THERMAL, "uv": 0})
        with self.assertRaisesRegex(AssertionError, "TArray"):
            check_wind_response(flat, **THERMAL)
        with self.assertRaisesRegex(ValueError, "unresolved"):
            check_wind_response(flat, **{**THERMAL, "uv": 0.0001})
        with self.assertRaisesRegex(AssertionError, "TArray"):
            check_wind_response([CALM, WINDY], **{**THERMAL, "uv": 0})

    def test_missing_wind_contrast_is_unknown_but_substituting_one_heat_balance_is_wrong(self):
        fixed_meter = [{**sample, "WindVel": 4} for sample in (CALM, BREEZE, WINDY)]
        with self.assertRaisesRegex(ValueError, "distinct wind speeds"):
            check_wind_response(fixed_meter, **THERMAL)
        fixed_response = [{**BREEZE, "WindVel": speed} for speed in (0, 4, 8)]
        with self.assertRaisesRegex(AssertionError, "TArray at 0 m/s"):
            check_wind_response(fixed_response, **THERMAL)

    def test_different_material_and_weather_cross_reference_temperature(self):
        rows = [dict(GlobInc=640, T_Amb=5, WindVel=1, TArray=25, EArray=6),
                dict(GlobInc=640, T_Amb=5, WindVel=6, TArray=15, EArray=6.18)]
        check_wind_response(rows, uc=16, uv=4, heat_fraction=0.625, power_at_25_kw=6, gamma_per_c=-0.003)

    def test_direction_alone_is_not_enough_and_correct_temperature_cannot_excuse_bad_power(self):
        for altered, field in ((dict(TArray=38, EArray=9.48), "TArray"), (dict(TArray=48), "TArray"),
                               (dict(EArray=9.2), "EArray"), (dict(EArray=9.1), "EArray"), (dict(EArray=9.7), "EArray")):
            with self.subTest(altered=altered), self.assertRaisesRegex(AssertionError, field):
                check_wind_response([CALM, {**BREEZE, **altered}, WINDY], **THERMAL)

    def test_confounded_or_inadequate_sweeps_are_not_evidence(self):
        for change in (dict(GlobInc=801), dict(T_Amb=14.9), dict(WindVel=0), dict(WindVel=-1),
                       dict(WindVel=math.inf), dict(TArray=None), dict(EArray=math.nan)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                check_wind_response([CALM, {**BREEZE, **change}], **THERMAL)
        for change in (dict(uc=0), dict(uv=-0.1), dict(uv=1e308), dict(heat_fraction=1.1), dict(gamma_per_c=0)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                check_wind_response([CALM, BREEZE], **{**THERMAL, **change})


FLAT = dict(unit="m", tilt_deg=0, slope_span=2.26, low_edge=0.28, high_edge=0.28)
TILTED = dict(unit="mm", tilt_deg=30, slope_span=2260, low_edge=280, high_edge=1410)
ENVELOPE = dict(target_deg=30, max_height_m=1.41, min_clearance_m=0.28, available_run_m=2.26)


class RoofRevisionTests(unittest.TestCase):
    def test_inclusive_height_across_units_and_flatter_repair_at_run_limit(self):
        self.assertAlmostEqual(check_roof_change(FLAT, TILTED, **ENVELOPE), 1.41)
        repaired = dict(unit="cm", tilt_deg=0, slope_span=226, low_edge=28, high_edge=28)
        limits = {**ENVELOPE, "target_deg": 0, "max_height_m": 0.28}
        self.assertAlmostEqual(check_roof_change(TILTED, repaired, **limits), 0.28)

    def test_stale_or_inconsistent_revision_cannot_pass_even_if_below_limit(self):
        for change, reason in ((dict(high_edge=280), "high edge"), (dict(high_edge=1.41), "high edge"),
                               (dict(slope_span=2000, high_edge=1280), "resized"),
                               (dict(low_edge=200, high_edge=1330), "moved")):
            with self.subTest(change=change), self.assertRaisesRegex(AssertionError, reason):
                check_roof_change(FLAT, {**TILTED, **change}, **ENVELOPE)
        with self.assertRaisesRegex(AssertionError, "angle change"):
            check_roof_change(FLAT, FLAT, **ENVELOPE)

    def test_true_geometry_can_still_be_non_constructible(self):
        for change, reason in ((dict(max_height_m=1.409), "exceeds"), (dict(min_clearance_m=0.281), "clearance"),
                               (dict(available_run_m=1.95), "roof run")):
            with self.subTest(change=change), self.assertRaisesRegex(AssertionError, reason):
                check_roof_change(FLAT, TILTED, **{**ENVELOPE, **change})

    def test_missing_variants_unknown_units_and_impossible_dimensions_fail_closed(self):
        for variant in (None, {}, {**TILTED, "unit": "unknown"}, {**TILTED, "high_edge": None},
                        {**TILTED, "low_edge": math.nan}, {**TILTED, "slope_span": 0},
                        {**TILTED, "tilt_deg": -5}, {**TILTED, "tilt_deg": 90}):
            with self.subTest(variant=variant), self.assertRaises(ValueError):
                check_roof_change(FLAT, variant, **ENVELOPE)
        with self.assertRaisesRegex(ValueError, "missing roof variant"):
            check_roof_change(None, TILTED, **ENVELOPE)


def _sfi_rows(text):
    from pvsyst_auto.native.csv_reader import _iter_result_cells_stream, _rows_from_cells

    cells = _iter_result_cells_stream(StringIO(text), strict=True)
    for headers, values in _rows_from_cells(cells, strict=True):
        yield dict(zip(headers, values, strict=True))


class ProductReadbackTests(unittest.TestCase):
    """Exercise actual parsers and scene outputs, not a simulator or product compliance gate."""

    def test_converter_readback_and_unclamped_native_inverter_series(self):
        from pvsyst_auto.components.electrical import electrical_inventory

        ond = ("PVObject_=pvGInverter\n  PMaxOUT=99\n  Converter=TConverter\n"
               "    PNomConv=17.5\n    PMaxOUT=19.25\n  End of TConverter\nEnd of PVObject pvGInverter\n")
        fields = electrical_inventory("OND", ond)["fields"]
        for key, independent in (("PNomConv", BANK["nominal_kw"]), ("PMaxOUT", BANK["hard_kw"])):
            field = fields[key]
            self.assertEqual((field["path"], field["unit"], field["status"], field["value"]),
                             ("Converter", "kW", "declared", independent))
        rows = _year()
        rows[3036]["EOutInv"] = 38.75
        sfi = "Simulation:;Hourly values\ndate;E_Grid;EOutInv\n;kWh;kWh\n" + "".join(
            f"{row['date']:%d/%m/%y %H:%M};{row['EOutInv'] * 0.94};{row['EOutInv']}\n" for row in rows)
        with self.assertRaisesRegex(AssertionError, "38.75 kW at 2027-05-07 12:00:00 exceeds verified 38.5"):
            check_inverter_year(_sfi_rows(sfi), year=2027, unit="kWh", banks=[BANK])
        duplicate = sfi.replace("31/12/27 23:00", "31/12/27 22:00")
        with self.assertRaisesRegex(ValueError, "row 8760"):
            check_inverter_year(_sfi_rows(duplicate), year=2027, unit="kWh", banks=[BANK])

    def test_native_readback_of_controlled_dc_observations(self):
        sfi = ("date;WindVel;GlobInc;T_Amb;TArray;EArray;E_Grid\n;m/s;W/m2;degC;degC;kW;kW\n"
               "02/04/27 12:00;0;800;15;45;9.2;8.8\n02/04/27 13:00;4;800;15;35;9.6;9.1\n")
        check_wind_response(_sfi_rows(sfi), **THERMAL)

    def test_rebuilt_table_bounds_include_both_module_rows_and_the_gap(self):
        from pvsyst_auto.scene._roof_audit import build_roof_coordinate_audit

        def measured(tilt):
            profile = dict(name="Canopy", orientation="portrait", module_rows=2, module_columns=4,
                           row_spacing_m=0.04, column_spacing_m=0.02, origin_m=[1, 2, 4.1], tilt_deg=tilt,
                           module_geometry={"width_m": 1.08, "length_m": 1.78})
            _, audit = build_roof_coordinate_audit(house={"meshes": []}, layout={"tables": [profile]}, obstacles=None)
            bounds = audit["pv_tables"][0]["bbox_enu_m"]
            return dict(unit="m", tilt_deg=tilt, slope_span=3.6, low_edge=bounds[2] - 3.75, high_edge=bounds[5] - 3.75)

        triangle_angle = 36.86989764584402
        before, after = measured(12), measured(triangle_angle)
        self.assertAlmostEqual(after["low_edge"], 0.35)
        self.assertAlmostEqual(after["high_edge"], 2.51)
        limits = dict(target_deg=triangle_angle, min_clearance_m=0.35, available_run_m=2.88)
        self.assertAlmostEqual(check_roof_change(before, after, max_height_m=2.51, **limits), 2.51)
        with self.assertRaisesRegex(AssertionError, "exceeds"):
            check_roof_change(before, after, max_height_m=2.509, **limits)
