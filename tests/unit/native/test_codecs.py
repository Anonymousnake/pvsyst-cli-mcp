"""Source-only checks for the native byte boundaries and W1 result projections."""

from dataclasses import FrozenInstanceError
from hashlib import sha256
from struct import pack
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from pvsyst_auto.domain import NativeComponentSnapshot, NativeField
from pvsyst_auto.native.codecs import decode_component, decode_sfi_csv
from pvsyst_auto.native.pvobject import PVField, PVObject, parse_pvobjects


class NativeProjectionTests(unittest.TestCase):
    def setUp(self):
        self.objects = Mock()
        self.columnar = Mock()
        kernel = SimpleNamespace(parse_pvobjects_rs=self.objects, parse_sfi_csv_columnar=self.columnar)
        replacement = patch.dict(sys.modules, {"pvsyst_auto.native.kernel": kernel})
        replacement.start()
        self.addCleanup(replacement.stop)

    def test_bytes_and_kind_guards_precede_kernel_use(self):
        for data in (None, "text", bytearray(b"mutable"), b"", b"a\x00b"):
            with self.subTest(data=data):
                with self.assertRaises(ValueError):
                    parse_pvobjects(data)
                with self.assertRaises(ValueError):
                    decode_component(data, kind="PAN")
                with self.assertRaises(ValueError):
                    decode_sfi_csv(data)
        for kind in (None, [], "", "pan", " PAN", "VC1", "MET"):
            with self.subTest(kind=kind), self.assertRaisesRegex(ValueError, "unsupported_component"):
                decode_component(b"not a component", kind=kind)
        self.objects.assert_not_called()
        self.columnar.assert_not_called()

    def test_invalid_native_encoding_is_not_replaced(self):
        for data in (b"\xff\xfe", b"\xef\xbb\xbfComment=\xe9", b"X=1\n\xef\xbb\xbfX=2", b"Model=\xef\xbf\xbd"):
            with self.assertRaisesRegex(ValueError, "encoding"):
                parse_pvobjects(data)
            with self.assertRaisesRegex(ValueError, "encoding"):
                decode_component(data, kind="PAN")
        self.objects.assert_not_called()

    def test_immutable_facade_and_snapshot_recover_global_source_order(self):
        text = ("PVObject_=pvProject\nFlags=1\nPrintSettings=TPrintSettings\nFlags=2\nEndTags\n"
                "Version=8.1\nFlags=3\nEnd of pvProject")
        data = text.encode("utf-8-sig")
        outer = {"Flags": [(1, "1"), (6, "3")], "Version": [(5, "8.1")]}
        self.objects.return_value = [
            ("", 1, "pvProject", 8, [], outer),
            ("PrintSettings", 3, "TPrintSettings", 5, [], {"Flags": [(3, "2")]}),
        ]
        root, settings = parse_pvobjects(data)
        self.objects.assert_called_once_with(text, True)
        self.assertEqual(root, PVObject("", 1, "pvProject", 8, (
            PVField(2, "Flags", "1"), PVField(6, "Version", "8.1"), PVField(7, "Flags", "3"))))
        self.assertEqual(settings.fields, (PVField(4, "Flags", "2"),))
        with self.assertRaises(FrozenInstanceError):
            root.fields[0].raw = "changed"
        snapshot = decode_component(data, kind="PRJ")
        outer["Flags"].clear()
        self.assertEqual(root.fields[-1].raw, "3")
        self.assertEqual(snapshot, NativeComponentSnapshot("PRJ", sha256(data).hexdigest(), (
            NativeField(("pvProject",), "Flags", "1"),
            NativeField(("pvProject", "PrintSettings"), "Flags", "2"),
            NativeField(("pvProject",), "Version", "8.1"),
            NativeField(("pvProject",), "Flags", "3"),
        )))

    def test_kernel_problems_and_absent_objects_cannot_be_promoted(self):
        for result in ([], [("", 1, "pvModule", 3, ["unsupported curve"], {"Imp": [(1, "5")]})]):
            self.objects.return_value = result
            data = b"PVObject_=pvModule\nImp=5\nEnd of pvModule"
            with self.assertRaises(ValueError):
                parse_pvobjects(data)
            with self.assertRaises(ValueError):
                decode_component(data, kind="PAN")

    def inverter(self, *assignments):
        grouped = {}
        for index, assignment in enumerate(assignments, start=1):
            key, raw = assignment.split("=", 1)
            grouped.setdefault(key, []).append((index, raw))
        text = "\n".join(("PVObject_=pvGInverter", *assignments, "End of pvGInverter"))
        self.objects.return_value = [("", 1, "pvGInverter", len(assignments) + 2, [], grouped)]
        return decode_component(text.encode(), kind="OND")

    def test_tracker_terminal_and_current_declarations_are_independent(self):
        cases = (
            ("NbInputs=3", (None, None, None, None)),
            ("NbMPPT=12", (12, None, None, None)),
            ("IMaxDC=26.1", (None, None, 26.1, None)),
            ("IscMaxMain=45", (None, None, None, 45.0)),
            ("IDCMax=0.000", (None, None, None, None)),
            ("NbMSInterne=6", (None, None, None, None)),
        )
        for assignment, expected in cases:
            with self.subTest(assignment=assignment):
                snapshot = self.inverter(assignment)
                self.assertIsNone(snapshot.model)
                self.assertEqual((snapshot.mppt_count, snapshot.terminals_per_mppt,
                                  snapshot.operating_current_a, snapshot.short_circuit_current_a), expected)

    def test_equal_observations_are_not_deduplicated_or_reformatted(self):
        snapshot = self.inverter("NbMPPT=012", "NbInputs=24", "NbMPPT=12.0", "IMaxDC=2.5e1", "IMaxDC=25.00")
        self.assertEqual((snapshot.mppt_count, snapshot.terminals_per_mppt), (12, 2))
        self.assertEqual(snapshot.operating_current_a, 25.0)
        self.assertEqual(tuple(field.raw for field in snapshot.fields), ("012", "24", "12.0", "2.5e1", "25.00"))

    def test_conflicting_summary_is_not_first_or_last_wins(self):
        for declarations in (("NbMPPT=12", "NbMPPT=3"), ("NbInputs=2", "NbInputs=3"),
                             ("IMaxDC=20", "IMaxDC=30"), ("IscMaxMain=30", "IscMaxSec=25"),
                             ("IMaxDC=20", "IMaxDC=20.00000000000000001"),
                             ("Model=one", "Model=two"), ("IMaxMain=20", "IMaxSec=25")):
            with self.subTest(declarations=declarations), self.assertRaisesRegex(ValueError, "conflicting"):
                self.inverter(*declarations)

    def test_reject_invalid_ratings_even_when_another_value_is_usable(self):
        for raw in ("0", "-1", "1_0", "2.00000000000000001", "inf", "two"):
            with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, "invalid_count"):
                self.inverter("NbInputs=2", f"NbMPPT={raw}")
        for raw in ("-2", "1_2", "12 A", "12,5", "nan", "inf", "1e999", "1e-999"):
            with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, "invalid_current"):
                self.inverter("IscMax=40", f"IDCMax={raw}")

    def test_secondary_limits_require_the_corresponding_main_rating(self):
        for base in ("IMax", "IMaxDC", "IDCMax", "IscMax"):
            with self.subTest(base=base), self.assertRaisesRegex(ValueError, "unpaired_current"):
                self.inverter("IDCMax=200", f"{base}Sec=22")
            snapshot = self.inverter(f"{base}Main=22", f"{base}Sec=22.0")
            expected = (None, 22.0) if base == "IscMax" else (22.0, None)
            self.assertEqual((snapshot.operating_current_a, snapshot.short_circuit_current_a), expected)

    def test_column_buffers_exclude_time_and_keep_order_and_precision(self):
        data = b"metadata\n Date,WindVel,E_Grid\r\n, m/s ,kWh\r\n1/1/24 0:0,0.125,-3.25\r\n"
        self.columnar.return_value = (["Date", "WindVel", "E_Grid"], [pack("<d", 0.125), pack("<d", -3.25)],
                                      1, 1704067200, None, None)
        self.assertEqual(decode_sfi_csv(data), (("WindVel", "E_Grid"), ("m/s", "kWh"), ((0.125,), (-3.25,))))
        self.columnar.assert_called_once_with(data, True, True)

    def test_no_fallback_or_invented_samples_on_invalid_columnar_result(self):
        data = b"date;E_Grid\n;kWh\n1/1/24 0:0;1\n"
        for buffers in (None, [], [b""], [pack("<d", float("nan"))], [pack("<2d", 1, 2)]):
            self.columnar.return_value = None if buffers is None else (["date", "E_Grid"], buffers, 1, 0, None, None)
            with self.subTest(buffers=buffers), self.assertRaises(ValueError):
                decode_sfi_csv(data)

    def test_returned_channels_must_match_the_source_in_order(self):
        data = b"date;E_Grid;EArray\n;kWh;kWh\n1/1/24 0:0;1;2\n"
        for names in (("EArray", "E_Grid"), ("E_Grid", "IL_Pmax"), ("E_Grid", "WindVel")):
            self.columnar.return_value = (["date", *names], [pack("<d", 1), pack("<d", 2)], 1, 0, None, None)
            with self.subTest(names=names), self.assertRaisesRegex(ValueError, "sfi_header"):
                decode_sfi_csv(data)
