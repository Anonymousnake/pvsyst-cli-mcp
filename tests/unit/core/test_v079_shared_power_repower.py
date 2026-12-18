"""Native shared-parent sizing, allocation limits, and atomic rejection."""
import unittest

from pvsyst_auto.project.circuit import inventory, resize_capacity, resize_shared_group
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.pvobject import root_block
from tests.unit.core.test_grid import ARRAY, grid_text


def fixture(group_id=0):
    arrays, ports = [], []
    for i, name in enumerate(("Array A", "Array B"), start=1):
        arr = ARRAY.replace("Array A", name).replace("SubArrayId=1", f"SubArrayId={i}")
        arr = arr.replace("NInverter=2", "NInverter=1").replace(
            "NInvMPPT=1", f"NInvMPPT=1\nVersion=8.1.0\nFlags=$001E0502\nGInverter=Shared.OND\n"
            f"PowerSharingInverterId={group_id}\nPNomAC_InMPPT=25.00")
        arrays.append(arr)
        owner = f"SubArrayId={i}\nSubArrayName={name}\n"
        ports.append("MPPTNode Start;\nNElements=1\n" + owner + "Children=Start\n"
                     + "StringNode Start;\nNElements=6\n" + owner + "StringNode End;\nChildren=End\nMPPTNode End;\n")
    parent = ("InverterNode Start;\nNElements=1\nSubArrayId=0\nSubArrayName=Array A; Array B\nChildren=Start\n"
              + "".join(ports) + "Children=End\nInverterNode End;\n")
    return grid_text(parent, "".join(arrays)).replace("\n", "\r\n").splitlines(keepends=True)


class SharedPowerSizingTests(unittest.TestCase):
    def setUp(self):
        self.lines = fixture()
        self.arrays = VariantStore._sections(self.lines)[0]

    def apply(self, updates, **kwargs):
        return resize_shared_group(self.lines, self.arrays, 0, updates, **kwargs)

    def test_complete_group_resizes_physical_parent_once_and_roundtrips(self):
        update = {"NInverter": 2, "NModSerie": 14}
        result = self.apply({1: {**update, "NStringCh": 8}, 2: {**update, "NStringCh": 12}})
        self.assertEqual(result["mppt_inputs_after"], 4)
        parsed = "".join(self.lines).encode("utf-8").decode().splitlines(keepends=True)
        arrays = VariantStore._sections(parsed)[0]
        grid = inventory(parsed, arrays)
        self.assertIs(grid["counts_valid"], True)
        self.assertEqual(grid["totals"], {"inverters": 2, "explicit_mppt_inputs": 4, "strings": 20})
        for i in arrays:
            root = root_block(parsed, arrays[i])
            for k, expected in {"PNomAC_InMPPT": "25.00", "PowerSharingInverterId": "0",
                                "Flags": "$001E0502", "GInverter": "Shared.OND", "NModSerie": "14",
                                "NStringCh": "8" if i == 1 else "12", "NInverter": "2",
                                "NInvMPPT": "2"}.items():
                self.assertEqual(root.one(k)[1], expected)

    def test_partial_strings_series_preserves_sibling(self):
        a, b = self.arrays[2]
        original = self.lines[a:b + 1]
        self.apply({1: {"NModSerie": 15, "NStringCh": 3}})
        self.assertEqual(self.lines[a:b + 1], original)
        self.assertEqual(inventory(self.lines, self.arrays)["totals"]["strings"], 9)

    def test_group_rejections_do_not_mutate_any_bytes(self):
        for updates, why in (
            ({1: {"NInverter": 2}}, "all siblings"),
            ({1: {"GInverter": "New.OND"}}, "all siblings"),
            ({1: {"NInverter": 2}, 2: {"NInverter": 1}}, "same physical"),
            ({1: {"NInvMPPT": 2}, 2: {"NInvMPPT": 1}}, "exceed physical capacity"),
            ({1: {"NStringCh": 0}}, "Invalid NStringCh"),
        ):
            with self.subTest(updates=updates):
                original = list(self.lines)
                with self.assertRaisesRegex(ValueError, why):
                    self.apply(updates)
                self.assertEqual(self.lines, original)
        original = list(self.lines)
        with self.assertRaisesRegex(ValueError, "physical capacity"):
            self.apply({1: {"NModSerie": 15}}, inverter_nb_mppt=1)
        self.assertEqual(self.lines, original)

    def test_inconsistent_source_counts_rejected(self):
        a, b = self.arrays[2]
        self.lines[a:b + 1] = [s.replace("NInverter=1", "NInverter=2") for s in self.lines[a:b + 1]]
        original = self.lines.copy()
        with self.assertRaisesRegex(ValueError, "consistent physical counts"):
            self.apply({2: {"NStringCh": 4}})
        self.assertEqual(original, self.lines)

    def test_spare_ports_do_not_authorize_more_ac_power(self):
        original = list(self.lines)
        with self.assertRaisesRegex(ValueError, "exceeds existing physical AC allocation"):
            self.apply({1: {"NInvMPPT": 2}, 2: {"NInvMPPT": 1}}, inverter_nb_mppt=3)
        self.assertEqual(self.lines, original)

    def test_nonzero_group_uses_shared_member_transaction(self):
        lines = fixture(7)
        arrays = VariantStore._sections(lines)[0]
        summary = resize_capacity(lines, arrays, 2, target_strings=4)
        self.assertIn("shared_parent_line", summary)
        self.assertEqual(inventory(lines, arrays)["totals"], {"inverters": 1, "explicit_mppt_inputs": 2, "strings": 10})
        original = lines.copy()
        with self.assertRaisesRegex(ValueError, "all siblings"):
            resize_capacity(lines, arrays, 2, target_inverters=2)
        self.assertEqual(lines, original)
