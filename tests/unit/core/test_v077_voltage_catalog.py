"""The legacy maximum must never substitute for a requested certification."""
import tempfile
import unittest
from pathlib import Path

from pvsyst_auto.components.store import ComponentStore


class VoltageCatalog(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name) / "ComposPV" / "PVmodules"
        self.folder.mkdir(parents=True)
        self.store = ComponentStore(directory.name)
        self.add("dual.PAN", "VMaxIEC=1500\nVMaxUL=1000")

    def add(self, name, voltages):
        (self.folder / name).write_text(
            "PVObject_=pvModule\nPVObject_Commercial=pvCommercial\nManufacturer=PV\nModel=Test\n"
            f"End of PVObject pvCommercial\n{voltages}\nEnd of PVObject pvModule\n", encoding="utf8")

    def names(self, standard, threshold=1500):
        page = self.store.list("PAN", voltage_standard=standard, min_system_voltage_v=threshold)
        return [item["name"] for item in page["items"]]

    def test_single(self):
        self.assertEqual(self.names(None), ["dual.PAN"])
        self.assertEqual(self.names("IEC"), ["dual.PAN"])
        self.assertEqual(self.names("UL"), [])
        self.assertEqual(self.names("UL", 1000), ["dual.PAN"])
        with self.assertRaises(ValueError):
            self.names("other")

    def test_bulk_and_missing(self):
        self.add("iec.PAN", "VMaxIEC=1500")
        self.add("ul.PAN", "VMaxUL=1500")
        self.add("unknown.PAN", "VMaxUL=NaN")
        self.assertEqual(self.names(None), ["dual.PAN", "iec.PAN", "ul.PAN"])
        self.assertEqual(self.names("IEC"), ["dual.PAN", "iec.PAN"])
        self.assertEqual(self.names("UL"), ["ul.PAN"])
        self.assertEqual(self.names("UL", 0), ["dual.PAN", "ul.PAN"])

    def test_bulk_parity(self):
        self.add("iec.PAN", "VMaxIEC=1500")
        for item in self.store.list("PAN")["items"]:
            raw = (self.folder / item["name"]).read_text(encoding="utf8")
            specs = item["specs"]
            self.assertEqual(specs, self.store._extract_specs("PAN", raw))
            self.assertEqual(specs, self.store.inspect("PAN", item["name"])["specs"])
            self.assertEqual(specs["v_max_iec"], 1500)
            self.assertEqual(specs["vmax_v"], 1500)
            self.assertEqual(specs["max_system_voltage_v"], 1500)
            self.assertEqual(specs.get("v_max_ul"), 1000 if item["name"] == "dual.PAN" else None)
