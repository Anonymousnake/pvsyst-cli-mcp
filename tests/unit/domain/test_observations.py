"""Cross-lane evidence and source interval boundaries."""

from dataclasses import replace
from typing import get_args
import unittest

from pvsyst_auto import domain


class ObservationTests(unittest.TestCase):
    def test_batch_preserves_conflicting_sources_but_not_dangling_citations(self):
        source = domain.Source("sheet", "a", "1" * 64, "2" * 64)
        fact = domain.CandidateFact("cell", "page:2", "sheet", "a", "rated_power", "0.4 kW",
                                    400, "W", "M", "STC", "M", "module")
        batch = domain.ExtractionBatch((source,), (fact,))
        alt = replace(fact, fact_id="other", revision="b", normalized=410, raw="410 W")
        revisions = (replace(source, revision="b"), source)
        self.assertEqual(replace(batch, sources=revisions, facts=(fact, alt)).sources[0], source)
        for invalid in ((alt,), (fact, fact), [fact]):
            with self.assertRaises(ValueError):
                replace(batch, facts=invalid)
        for name in ("operating_voltage", "open_circuit_voltage"):
            self.assertEqual(replace(fact, field=name, unit="V", raw="38 V", normalized=38).normalized, 38)

    def test_component_has_no_implicit_tracker_or_current_values(self):
        field = domain.NativeField(("Inverter",), "NbInputs", "3")
        snapshot = domain.NativeComponentSnapshot("OND", "a" * 64, (field,), terminals_per_mppt=3)
        self.assertIsNone(snapshot.mppt_count)
        self.assertIsNone(snapshot.operating_current_a)
        for invalid in (dict(kind="PAN"), dict(mppt_count=True), dict(fields=()),
                        dict(operating_current_a=float("nan")), dict(short_circuit_current_a=-1)):
            with self.assertRaises(ValueError):
                replace(snapshot, **invalid)
        with self.assertRaises(ValueError):
            domain.encode_record(snapshot)

    def test_sfi_channels_keep_units_and_observed_zero_without_clipping_denominator(self):
        energy = ("E_Grid", "EOutInv", "EArray", "IL_Imax", "IL_Pmax", "EGrdLim", "ShdElec",
                  "EACOhmL", "EMVTrfL", "EHVTrfL", "EMVOhmL", "EHVOhmL",
                  "E_User", "EFrGrid", "EDirUse", "E_Miss", "EBatCh", "EBatDis", "CL_Chrg", "CL_InvB")
        irradiance = ("GlobInc", "GlobShd", "GlobSlg", "SlgLoss", "GlobBak", "GlobHrz")
        units = {**dict.fromkeys(energy, "kWh"), **dict.fromkeys(irradiance, "W/m2"),
                 "WindVel": "m/s", "T_Amb": "degC", "PhiAng": "deg", "PlTilt": "deg", "SOC_End": "frac"}
        names = {key: "vi" + key for key in units}
        names["EACOhmL"] = "viEAcOhmL"
        self.assertEqual(set(get_args(domain.Variable)), units.keys())
        self.assertEqual(domain.VARIABLE_UNITS, units)
        self.assertEqual(domain.VARIABLE_TO_SFI, names)
        self.assertEqual(domain.SFI_TO_VARIABLE, {sfi: key for key, sfi in names.items()})
        keys = tuple(k for k in units if k not in ("IL_Imax", "IL_Pmax", "EArray"))
        output = domain.OutputContract("a" * 64, keys, "gregorian", 0, 3600, 1, True)
        series = tuple(domain.IntervalSeries(k, units[k], (0,), (-45 if k == "PhiAng" else 0,)) for k in keys)
        observed = domain.IntervalReadback(output.source_sha256, tuple(names[k] for k in keys),
                                           output.calendar, series, ())
        output.validate(observed)
        with self.assertRaisesRegex(ValueError, "required_channel_missing"):
            output.validate(replace(observed, series=series[:-1]))
        for key, value in (("GlobSlg", -1), ("EACOhmL", -1), ("PhiAng", -91), ("PlTilt", -1)):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "inconsistent_results"):
                domain.IntervalSeries(key, units[key], (0,), (value,))

    def test_interval_columns_distinguish_absence_from_zero(self):
        axis = ("b" * 64, (0, 900), 900)
        weather = domain.WeatherSeries(*axis, (0, 30), (-2, 0))
        self.assertNotEqual(weather, replace(weather, wind_m_s=(0, 0)))
        load = domain.LoadSeries(*axis, (0, 4))
        for series in (weather, load):
            for stamps in ((), (0, 0), (0, 1800), (0, 900, 1800)):
                with self.assertRaises(ValueError):
                    replace(series, timestamps_utc=stamps)
        for wind in ((1,), (-1, 1), (1, float("inf")), [1, 1]):
            with self.assertRaises(ValueError):
                replace(weather, wind_m_s=wind)
        with self.assertRaises(ValueError):
            replace(load, load_kw=(0, -1))
