"""Cross-lane evidence and source interval boundaries."""

from dataclasses import replace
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
