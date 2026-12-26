"""Direct-run date guard: decisive MET evidence only, before any native launch."""
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import RLock
import unittest
from unittest.mock import Mock, patch

from pvsyst_auto.api import context, simulation
from pvsyst_auto.weather import _met_calendar, preparation
from pvsyst_auto.workflows import _simulation_weather as weather


class DirectMetDatesTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name).resolve()
        for folder in ("Projects", "Meteo", "Results"):
            (self.ws / folder).mkdir()
        self.saved = self.ws / "Meteo" / "Saved_2025.MET"
        self.override = self.ws / "Meteo" / "Override.MET"
        self.declare("01/01/90 00:00", "31/12/90 23:00")
        self.declare("01/01/2021 00:00", "31/12/2021 23:00", self.override)
        (self.ws / "Projects" / "Demo.VC0").write_text(
            f"PVObject_MeteoSimul=pvMeteo\n  NomF={self.saved.name}\nEnd of PVObject pvMeteo\n",
            encoding="utf8",
        )

    def declare(self, begin, end, path=None):
        (path or self.saved).write_text(
            f"PVObject_=pvMeteo\n  DateDebF={begin}\n  DateFinF={end}\nEnd of PVObject pvMeteo\n",
            encoding="utf8",
        )

    def check(self, name="", **kw):
        weather.check_run_weather(self.ws, "Demo.PRJ", "VC0", name, **kw)

    def test_generic_uses_header_not_filename_or_annual_compatibility(self):
        self.check(start_date="1990.01.01", end_date="90.12.31")
        self.assertEqual(preparation.inspect_met_calendar(self.saved, 2025)["coverage"], "generic_reference")
        with self.assertRaises(ValueError) as error:
            self.check(start_date="2025.01.01")
        for text in ("start_date", "2025.01.01", self.saved.name, "1990-01-01", "1990-12-31", "omit", "MM.DD"):
            self.assertIn(text, str(error.exception))

    def test_override_beats_saved_and_two_digit_year_matches_native(self):
        self.check(self.override.name, start_date="21.01.01", end_date="2021.12.31")
        self.assertEqual(preparation.inspect_met_calendar(self.override, 2021)["coverage"], "declared")
        with self.assertRaisesRegex(ValueError, "Override.MET"):
            self.check(self.override.name, end_date="1990.12.31")
        with self.assertRaisesRegex(ValueError, "Saved_2025.MET"):
            self.check(start_date="21.01.01")
        for short, year in (("68", 2068), ("69", 1969)):
            self.declare(f"01/01/{year} 00:00", f"31/12/{year} 23:00")
            self.check(start_date=f"{short}.01.01")
            with self.assertRaises(ValueError):
                self.check(end_date="21.01.01")

    def test_partial_summer_inclusive_and_each_endpoint_independent(self):
        self.declare("15/06/21 01:00", "31/08/21 22:55")
        self.assertEqual(preparation.inspect_met_calendar(self.saved, 2021)["coverage"], "insufficient")
        with patch.object(_met_calendar, "read_object_prefix", wraps=_met_calendar.read_object_prefix) as read:
            self.check(start_date="2021.06.15", end_date="21.08.31")
            read.assert_called_once_with(self.saved)
        self.check(start_date="21.07.01")
        self.check(end_date="2021.08.01")
        self.check(start_date="01.01", end_date="2021.07.03")
        for start, end, bad in (
            ("21.06.14", None, "start_date"),
            (None, "2021.09.01", "end_date"),
            ("06.01", "21.09.01", "end_date"),
            ("2021.06.16", "2021.09.15", "end_date"),
            ("2021.09.01", "12.31", "start_date"),
        ):
            with self.subTest(start=start, end=end), self.assertRaisesRegex(ValueError, bad):
                self.check(start_date=start, end_date=end)





    def public_run(self, current, **kwargs):
        with (patch.object(context, "cli", return_value=current),
              patch.object(simulation, "cli", return_value=current),
              patch.object(simulation, "variant_store")):
            return simulation.pvsyst_run_simulation(project="Demo.PRJ", variant="VC0", **kwargs)
