from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from pvsyst_auto.domain import Dependency, OutputContract
from pvsyst_auto.native.materialize import guard_path, materialization_digest, relative
from pvsyst_auto.native.outputs import emit_sfi, validate_readback
from pvsyst_auto.native.readback import intervals
from pvsyst_auto.native.windows import protect_profile


class ExportContractTests(unittest.TestCase):
    def setUp(self):
        self.contract = OutputContract("a" * 64, ("E_Grid", "WindVel", "EArray", "IL_Imax", "IL_Pmax"),
                                       "gregorian", 1735689600, 3600, 2, True)
        self.csv = (b"PVsyst simulation\ndate;EArray;IL_Imax;WindVel;E_Grid;IL_Pmax\n;kWh;kWh;m/s;kWh;kWh\n"
                    b"01/01/25 01:00;2;0;2.5;1.5;0.1\n01/01/25 02:00;3;0;4;2.9;0\n")

    def parse(self, data, **overrides):
        parameters = dict(contract=self.contract, source_sha256=self.contract.source_sha256,
                          sfi=emit_sfi(self.contract), utc_offset_minutes=60)
        parameters.update(overrides)
        return intervals(data, **parameters)

    def test_native_sfi_selection_is_exact_and_wind_is_not_automatic(self):
        raw = emit_sfi(self.contract)
        self.assertIn(b"PVObject_=pvSimulFile\n", raw)
        self.assertIn(b"VarIdentWr=viE_Grid,viWindVel,viEArray,viIL_Imax,viIL_Pmax,\n", raw)
        self.assertEqual(raw.count(b"viWindVel"), 1)
        self.assertIn(b"TypeValW=Hour\n", raw)
        calm = replace(self.contract, mapped_wind=False, required_variables=("E_Grid",), cadence_seconds=900)
        self.assertNotIn(b"WindVel", emit_sfi(calm))
        self.assertIn(b"TypeValW=SubHour\n", emit_sfi(calm))
        with self.assertRaisesRegex(ValueError, "cadence"):
            emit_sfi(replace(calm, cadence_seconds=4000))

    def test_local_standard_time_and_observed_zero(self):
        result = self.parse(self.csv)
        self.assertEqual(result.series[0].timestamps_utc, (1735689600, 1735693200))
        self.assertEqual(result.series[2].samples, (2.5, 4))
        self.assertTrue(result.loss_totals[0].observed_zero)
        self.assertEqual(result.loss_totals[1].loss_kwh, 0.1)
        self.assertEqual(result.loss_totals[0].denominator_kwh, 5)
        with self.assertRaisesRegex(ValueError, "inconsistent_results"):
            bad = replace(result.loss_totals[1], loss_kwh=0.5)
            validate_readback(self.contract, replace(result, loss_totals=(result.loss_totals[0], bad)))

    def test_rejects_bad_units_coverage_timestamps_and_samples(self):
        for old, new in ((b"m/s", b"km/h"), (b"m/s", b""), (b"WindVel", b"EArray"),
                         (b"02:00", b"01:00"), (b"02:00", b"02:01"), (b"2.5", b"NaN"),
                         (b"2.5", b"1e999"), (b"2.5", b"-1"), (b"2.5;", b""),
                         (b";0.1", b";-1"), (b";0.1", b";10"), (b"01/01/25", b"01/01/26")):
            with self.subTest(old=old, new=new), self.assertRaises(ValueError):
                self.parse(self.csv.replace(old, new))
        with self.assertRaisesRegex(ValueError, "missing_coverage"):
            self.parse(self.csv.rsplit(b"\n", 2)[0])
        with self.assertRaisesRegex(ValueError, "inconsistent_results"):
            self.parse(self.csv.replace(b";2;0;", b";0;0;").replace(b";3;0;", b";0;0;"))

    def test_missing_duplicate_or_wrong_source_sfi(self):
        for token in (b"", b"viWindVel,viWindVel,", b"viT_Amb,"):
            with self.subTest(token=token), self.assertRaises(ValueError):
                self.parse(self.csv, sfi=emit_sfi(self.contract).replace(b"viWindVel,", token))
        with self.assertRaisesRegex(ValueError, "source binding"):
            self.parse(self.csv, source_sha256="b" * 64)

    def test_no_leap_cannot_silently_relabel_leap_day(self):
        contract = replace(self.contract, calendar="no_leap", start_utc=1709164800)
        with self.assertRaisesRegex(ValueError, "calendar mismatch"):
            self.parse(self.csv.replace(b"01/01/25", b"29/02/24"), contract=contract)


class WorkspaceTests(unittest.TestCase):
    def test_layout_and_digest_bind_role_path_and_bytes(self):
        pan = Dependency("PAN", "Demo.PAN", sha256(b"module").hexdigest(), True)
        self.assertEqual(relative(pan), "ComposPV/PVmodules/Demo.PAN")
        self.assertNotEqual(materialization_digest((pan,)), materialization_digest((replace(pan, name="B.PAN"),)))
        for name in ("../Demo.PAN", "CON.PAN", "Demo.OND", "Projects/Demo.PAN", "bad?.PAN", "x.PAN "):
            with self.subTest(name=name), self.assertRaises(ValueError):
                relative(replace(pan, name=name))

    def test_linked_file_is_not_an_isolated_dependency(self):
        with TemporaryDirectory() as temporary:
            source = Path(temporary) / "a.txt"
            source.write_bytes(b"original")
            target = source.with_name("b.txt")
            target.hardlink_to(source)
            with self.assertRaisesRegex(ValueError, "unsafe native file"):
                guard_path(target)

    def test_profile_selection_restored_without_rolling_back_other_fields(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            ini = root / "PVsystCLI.ini"
            ini.write_bytes(b"[System]\nDataPath=old\nOther=before\n[Working]\nProject=old\n")
            with self.assertRaises(TimeoutError):
                with protect_profile(ini, root):
                    ini.write_bytes(f"[System]\nDataPath={root}\nOther=after\n[Working]\nProject=temp\n".encode())
                    raise TimeoutError()
            self.assertEqual(ini.read_bytes(), b"[System]\nDataPath=old\nOther=after\n[Working]\nProject=old\n")
            self.assertFalse(ini.with_suffix(".ini.pending").exists())

    def test_unrelated_selection_conflict_keeps_recovery_evidence(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            ini = root / "PVsystCLI.ini"
            ini.write_bytes(b"[System]\nDataPath=old\n")
            with self.assertRaisesRegex(ValueError, "foreign workspace"):
                with protect_profile(ini, root):
                    ini.write_bytes(b"[System]\nDataPath=unrelated\n")
            with self.assertRaisesRegex(ValueError, "pending profile"):
                with protect_profile(ini, root):
                    self.fail("pending profile must prevent dispatch")

    def test_first_run_removes_transient_selection_not_new_unrelated_settings(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            ini = root / "PVsystCLI.ini"
            with protect_profile(ini, root):
                ini.write_bytes(f"[System]\nDataPath={root}\n".encode())
            self.assertFalse(ini.exists())
            with protect_profile(ini, root):
                ini.write_bytes(f"[System]\nDataPath={root}\nOther=preserve\n".encode())
            self.assertEqual(ini.read_bytes(), b"[System]\nOther=preserve\n")
