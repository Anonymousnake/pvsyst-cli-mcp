"""Source-only checks for the native byte boundaries and W1 result projections."""

from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
from hashlib import sha256
from math import exp
from pathlib import Path
from struct import pack
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import pvsyst_auto.domain as domain
from pvsyst_auto.domain import NativeComponentSnapshot, NativeField
from pvsyst_auto.native import catalog, variant
from pvsyst_auto.native.codecs import decode_component, decode_sfi_csv
from pvsyst_auto.native.pvobject import PVField, PVObject, parse_pvobjects
from pvsyst_auto.native.storage import render_grid_storage_block, render_load_block, system_storage_fields, verify_storage_readback
from pvsyst_auto.native.windows import _check_exit, _simulation_detail

def _weak_fixture():
    start = int(datetime(2027, 1, 1, tzinfo=timezone.utc).timestamp())
    weather = SimpleNamespace(cadence_seconds=3600, timestamps_utc=tuple(start + i * 3600 for i in range(8760)))
    station = SimpleNamespace(offset=0)
    load = domain.LoadSeries("b" * 64, weather.timestamps_utc, 3600, (1.,) * 8760)
    storage = domain.ResolvedStorage("Bank", "B.BTR", 1, 1, 400, 10, 8, "WeakGrid", "PVAvailable",
                                    "Immediate", 1, 1, .1, .95, .5, .1, 97, 96, 97, 96, has_load=True,
                                    unavailability_periods=(domain.GridOutage(0, 20),))
    return storage, station, weather, load


class NativeProjectionTests(unittest.TestCase):
    def setUp(self):
        self.objects = Mock()
        self.columnar = Mock()
        kernel = SimpleNamespace(parse_pvobjects_rs=self.objects, parse_sfi_csv_columnar=self.columnar)
        replacement = patch.dict(sys.modules, {"pvsyst_auto.native.kernel": kernel})
        replacement.start()
        self.addCleanup(replacement.stop)

    def test_battery_root_model_without_commercial_object(self):
        self.objects.return_value = [("", 1, "pvBattery", 3, [], {"Model": [(1, "Bank")]})]
        data = b"PVObject_=pvBattery\nModel=Bank\nEnd of pvBattery"
        self.assertEqual(decode_component(data, kind="BTR").model, "Bank")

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

    def test_weak_grid_unavailability_roundtrip_and_tamper(self):
        storage, station, weather, load = _weak_fixture()
        grid = render_grid_storage_block(storage, station=station, weather=weather)
        self.assertTrue(any(line.strip() == "PVObject_GridUnavail=pvUnavail" for line in grid))
        self.assertTrue(any(line.strip() == "Day_0101=" + "+0" * 20 + "+G8" * 4 for line in grid))
        body = [line.strip() for line in [*render_load_block(load, station, weather), *grid]]
        system = ["Flags=$10000040", *system_storage_fields(storage, "B.BTR")]
        verify_storage_readback(storage, body, system, 0x00080000)
        tampered = list(body)
        day = next(i for i in range(body.index("PVObject_GridUnavail=pvUnavail"), len(body)
                   ) if body[i].startswith("Day_0101="))
        tampered[day] = tampered[day].replace("+0", "+G8", 1)
        with self.assertRaises(ValueError):
            verify_storage_readback(storage, tampered, system, 0x00080000)
        start, end = body.index("PVObject_GridUnavail=pvUnavail"), body.index("End of PVObject pvUnavail")
        with self.assertRaises(ValueError):
            verify_storage_readback(storage, body[:start] + body[end + 1:], system, 0x00080000)

    def test_native_diagnostic_fallbacks_are_scoped_and_sanitized(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = (f"|Norm|PVsystCLI|CMD INPUT|run-simulation -w:{root} -p:A.PRJ\n"
                    "|Err|PVsystCLI|CMD OUTPUT|Simulation cannot be run.\n"
                    f"|Err|PVsystCLI|CMD OUTPUT|Grid storage: The grid Unavailability profile is not well defined. {root}/x\n"
                    f"|Norm|PVsystCLI|CMD INPUT|run-simulation -w:{root}2 -p:A.PRJ\n"
                    "|Err|TSimulation||later").encode()
            detail = _simulation_detail(data, root)
            self.assertIn("Simulation cannot be run.", detail)
            self.assertIn("Grid storage: The grid", detail)
            transcript = f"Simulation done in 1s\nGrid storage: The grid Unavailability profile is not well defined. {root}/x".encode()
            with self.assertRaisesRegex(ValueError, r"Grid storage:.*\[path\]") as error:
                _check_exit("run-simulation", 0, transcript, root, 0)
            self.assertNotIn(str(root), str(error.exception))

    def test_returned_channels_must_match_the_source_in_order(self):
        data = b"date;E_Grid;EArray\n;kWh;kWh\n1/1/24 0:0;1;2\n"
        for names in (("EArray", "E_Grid"), ("E_Grid", "IL_Pmax"), ("E_Grid", "WindVel")):
            self.columnar.return_value = (["date", *names], [pack("<d", 1), pack("<d", 2)], 1, 0, None, None)
            with self.subTest(names=names), self.assertRaisesRegex(ValueError, "sfi_header"):
                decode_sfi_csv(data)


class CatalogTests(unittest.TestCase):
    def test_pan_calibration_inputs_and_fitted_parameters(self):
        plate = ("Panel", "Lab", 580, 51.5, 14.1, 43.3, 13.4, 2.278, 1.134)
        matrix = [[1000, 25, 580, 43.3, 13.4], [200, 25, 113], [1000, 50, 536, 41]]
        params = (0.0, 300, 900, 6.5, 1.01, -0.0003, 1e-11)
        fit = Mock(return_value=(params, (), 7, True, []))
        kernel = SimpleNamespace(calibrate_low_light_200_rs=Mock(return_value=(1.1, 0.21, 1e-11, -2.5, 0)),
                                 calibrate_mu_gamma_rs=Mock(return_value=(-0.0006, -0.3)),
                                 fit_single_diode_iec61853_lm_rs=fit)
        with patch.dict(sys.modules, {"pvsyst_auto.native.kernel": kernel}):
            low = catalog.build_pan_text(*plate, rel_eff_200_pct=-2.5)
            self.assertIn("RSerie=0.21\n  Gamma=1.1\n  muGamma=-0.0006", low)
            pan = catalog.build_pan_text(*plate, iec61853_matrix=matrix)
            self.assertEqual(fit.call_args.kwargs, {"mu_pmp_pct_per_c": -0.3})
            self.assertEqual(fit.call_args.args[-1][1:], [(200, 25, 113, None, None), (1000, 50, 536, 41, None)])
            self.assertIn("RShunt=300\n  Rp_0=900\n  Rp_Exp=6.5\n  RSerie=0", pan)
            fit.return_value = (params, (), 80, False, [])
            with self.assertRaisesRegex(ValueError, "converge"):
                catalog.build_pan_text(*plate, iec61853_matrix=matrix)
        for invalid in ([[19, 25, 1]] * 3, [[1501, 25, 1]] * 3, [[200, -41, 1]] * 3, [[200, 25, 1]] * 201):
            with self.subTest(point=invalid[0], rows=len(invalid)):
                self.assertRaises(ValueError, catalog._matrix_points, invalid)
        for options in (dict(rel_eff_200_pct=6), dict(iec61853_matrix=matrix[:2]),
                        dict(iec61853_matrix=matrix[:2] + [[500, 25, float("nan")]]),
                        dict(rel_eff_200_pct=0, iec61853_matrix=matrix)):
            self.assertRaises(ValueError, catalog.build_pan_text, *plate, **options)

    def test_three_voltage_converter_with_thermal_limits(self):
        ratings = dict(vmin_mppt_v=400, vmax_mppt_v=900, vmax_abs_v=1000, imax_mppt_a=50)
        estimated = catalog.build_ond_text("Grid", "Lab", 10, **ratings, pmax_kw=12, p_seuil_w=500,
                                           three_voltage_voltages=(450, 600, 850))
        self.assertIn("DataSource=Nameplate, estimated three-voltage efficiency curves", estimated)
        for tag in ("ProfilPIO", "ProfilPIOV1", "ProfilPIOV2", "ProfilPIOV3"):
            profile = estimated.split(f"{tag}=TCubicProfile")[1].split("End of TCubicProfile")[0]
            self.assertIn(",12000\n", profile)
        curve = ((30, 0), (500, 450), (5000, 4850), (10300, 10000))
        ond = catalog.build_ond_text("Grid", "Lab", 10, **ratings, night_loss_w=0, p_seuil_w=30,
                                     effic_euro_pct=98, tan_phi_min=-0.4, tan_phi_max=0.5,
                                     three_voltage_voltages=[450, 600, 850], three_voltage_curves={"ProfilPIOV2": curve},
                                     tp_lim1_c=55, p_lim1_kw=8, tp_lim_abs_c=70, p_lim_abs_kw=0)
        for field in ("Flags=$00081560", "VNomEff=450.0,600.0,850.0,", "EfficMaxV=98.150,98.500,98.050,",
                      "EfficEuroV=97.650,98.000,97.550,", "TanPhiMin=-0.4", "TanPhiMax=0.5",
                      "TPLimAbs=70.0", "PLim1=8.000", "PLimAbs=0.000"):
            self.assertIn(field, ond)
        self.assertIn("DataSource=Nameplate, three-voltage efficiency curves", ond)
        self.assertEqual(ond.count("ProfilPIOV"), 3)
        self.assertEqual(ond.count("Point_4=10300,10000"), 2)
        with TemporaryDirectory() as tmp:
            file = Path(tmp, "grid.OND")
            file.write_text(ond, encoding="utf-8")
            inv = SimpleNamespace(**catalog.inspect_component_file(file))
            self.assertEqual((inv.night_loss_w, inv.p_seuil_w, inv.effic_euro_pct, inv.warnings), (0, 30, 98, []))
        for options in (dict(three_voltage_voltages=[500, 450, 800]), dict(p_lim1_kw=7, p_lim_abs_kw=8)):
            self.assertRaises(ValueError, catalog.build_ond_text, "Grid", "Lab", 10, **ratings, **options)

    def test_battery_module_and_catalog(self):
        with TemporaryDirectory() as tmp:
            file = Path(tmp, "bank.BTR").resolve()
            file.write_text(catalog.build_btr_text("Rack", "Lab", n_cells_s=240, energy_kwh=76.8,
                                                   n_cells_p=2, cycle_life_80dod=5000), encoding="utf-8")
            pack = SimpleNamespace(**catalog.inspect_component_file(file))
            self.assertEqual((pack.n_cells_s, pack.n_blocks_s, pack.n_cells_p, pack.warnings), (24, 10, 2, []))
            self.assertEqual((pack.capacity_ah, pack.cycle_life_80dod, pack.lifetime_years_20c), (100, 5000, 15))
            for kind in ("components", "batteries"):
                item, = catalog.search_catalog(tmp, kind, query="rack", extra_roots=[])
                self.assertEqual(item["kind"], "battery")
                self.assertAlmostEqual(item["energy_kwh"], 76.8)
            self.assertEqual(catalog.resolve_component_path(tmp, "Rack", "BTR", extra_roots=[]), file)
        self.assertRaises(ValueError, catalog.build_btr_text, "Rack", "Lab", n_cells_s=29, capacity_ah=100)

    def test_discovery_order_and_scoped_search(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            work, env, user, profile, builtin = (base / part for part in (
                "work", "env", "custom", "Documents/PVsyst8.0_Data", "app/DataRO/PVsyst8.1_Data"))
            ini = base / "PVsyst/8.1/Admin/PVsyst.ini"
            for folder in (work / ".pvsyst", env, user / "Meteo", profile, builtin, ini.parent):
                folder.mkdir(parents=True)
            ini.write_text(f"[System]\nDataPath={user}\n", encoding="utf-16-le")
            for item in (user / "Meteo/weather.csv", work / "a.csv", work / ".pvsyst/a.sit", builtin / "P.VCA"):
                item.touch()
            with patch.dict("os.environ", dict(LOCALAPPDATA=tmp, USERPROFILE=tmp, PVSYST_DATA_PATH=str(env),
                                               PVSYST_CLI=str(base / "app/PVsystCLI.exe")), clear=True):
                self.assertEqual(catalog.discover_pvsyst_roots(work), (work, env, user, profile, builtin))
                self.assertEqual(catalog.discover_pvsyst_roots(work, extra_roots=[env, work, env]), (work, env))
                self.assertEqual([r["name"] for r in catalog.search_catalog(work, "sites")], ["weather.csv"])
                self.assertEqual(catalog.search_catalog(work, "variants", project="p.prj")[0]["source"], "pvsyst_builtin")

    def test_nameplate_model_delimiter_and_secondary_ratings(self):
        with self.assertRaisesRegex(ValueError, "model.*;"):
            catalog.build_pan_text("P;1", "Lab", 580, 51.5, 14.1, 43.3, 13.4, 2.278, 1.134)
        plate = dict(model="Dual", manufacturer="Lab", pnom_kw=15, vmin_mppt_v=200, vmax_mppt_v=800,
                     vmax_abs_v=1000, imax_mppt_a=33, imax_mppt_secondary_a=18, mppt_count=2)
        with self.assertRaisesRegex(ValueError, "model.*;"):
            catalog.build_ond_text(**dict(plate, model="Dual;1"))
        for bad in (dict(mppt_count=3), dict(terminals_secondary=0), dict(isc_max_mppt_secondary_a=17)):
            self.assertRaises(ValueError, catalog.build_ond_text, **dict(plate, **bad))
        with self.assertRaisesRegex(ValueError, "imax_total_a"):
            catalog.normalize_nameplate("OND", dict(plate, imax_total_a=66))

    def test_nameplates_and_component_references(self):
        with TemporaryDirectory() as tmp, TemporaryDirectory() as other:
            work, library = Path(tmp).resolve(), Path(other).resolve()
            panel, inverter, copy = work / "ComposPV/PVModules/a.pan", library / "b.OND", library / "copy.PAN"
            panel.parent.mkdir(parents=True)
            plate = ("LR-580", "Longi", 580, 51.5, 14.1, 43.3, 13.4, 2.278, 1.134)
            pan = catalog.build_pan_text(*plate)
            iam = variant.single(variant.lines(pan.encode()), "pvIAM")
            self.assertIn("IAMMode=FresnelAR", iam)
            self.assertIn("Point_9=90.0,0.00000", iam)
            plain = catalog.build_pan_text(*plate, iam_mode="Fresnel")
            self.assertIn("IAMMode=FresnelSmooth", plain)
            self.assertIn("Point_4=60.0,0.94763", plain)
            self.assertRaises(ValueError, catalog.build_pan_text, *plate, iam_mode="unknown")
            for points in ([[0, 1], [0, 0.8], [90, 0]], [[1, 1], [90, 0]], [[0, 1], [80, 0]],
                           [[0, 1.1], [90, 0]], [[0, 1], [90, float("nan")]], [[0, 1], [90]]):
                self.assertRaises(ValueError, catalog.build_pan_text, *plate, iam_profile=points)
            ond = catalog.build_ond_text("SG250", "Sun", 250, vmin_mppt_v=500, vmax_mppt_v=1200, vmax_abs_v=1500,
                                         imax_mppt_a=30, isc_max_mppt_a=45, mppt_count=12)
            values = dict(line.strip().split("=", 1) for line in pan.splitlines() if "=" in line)
            rs, rsh, gamma = (float(values[key]) for key in ("RSerie", "RShunt", "Gamma"))
            thermal = gamma * 72 * 1.380649e-23 * 298.15 / 1.602176634e-19
            gap = 51.5 - 43.3 - 13.4 * rs
            peak = (14.1 - (51.5 - 14.1 * rs) / rsh) / (1 - exp((14.1 * rs - 51.5) / thermal))
            self.assertAlmostEqual(peak * (1 - exp(-gap / thermal)) + gap / rsh, 13.4)
            panel.write_text(pan, encoding="utf-8")
            copy.write_bytes(panel.read_bytes())
            inverter.write_text(ond.replace("Model=", "End of series=0\n    Model="), encoding="utf-8")
            (work / "broken.OND").write_bytes(b"PVObject_=pvGInverter\nModel=SG250")
            pv, inv = (SimpleNamespace(**catalog.inspect_component_file(file)) for file in (panel, inverter))
            self.assertEqual(pv.warnings, [])
            self.assertTrue(pv.data_source.startswith("Nameplate,"))
            self.assertEqual((pv.length_m, pv.cells_series, pv.temp_coeff_voc_pct_per_c), (2.278, 72, -0.26))
            self.assertEqual((inv.imax_mppt_a, inv.imax_total_a, inv.terminals_per_mppt, inv.warnings), (30, 360, 2, []))
            module, = catalog.search_catalog(work, "components", query="LONGI 580", extra_roots=[library])
            self.assertEqual((module["path"], module["rated_power_w"]), ("ComposPV/PVModules/a.pan", 580))
            entry, = catalog.search_catalog(work, "inverters", extra_roots=[library])
            self.assertEqual((entry["path"], entry["mppt_count"], entry["source"]), (str(inverter), 12, "pvsyst_user"))
            self.assertEqual(catalog.resolve_component_path(work, entry["path"], "OND", extra_roots=[]), inverter)
            for ref in ("lr-580", panel.name, panel, module["path"]):
                self.assertEqual(catalog.resolve_component_path(work, ref, "PAN", extra_roots=[library]), panel)
            copy.write_text(pan.replace("Longi", "Other"), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "ambiguous") as error:
                catalog.resolve_component_path(work, "LR-580", "module", extra_roots=[library])
            self.assertEqual(str(error.exception).splitlines()[1:], [str(panel), str(copy)])
            self.assertRaises(ValueError, catalog.resolve_component_path, work, "../b.OND", "OND", extra_roots=[])
            with self.assertRaisesRegex(ValueError, "Pmax"):
                catalog.build_pan_text("X", "Y", 650, 51.5, 14.1, 43.3, 13.4, 2.278, 1.134)
            # Inspect-aligned aliases, technology/depth/tolerance fields, central inverter NbInputs, clean errors.
            norm_pan = catalog.normalize_nameplate("PAN", dict(
                model="Poly275", manufacturer="Q", pmax_w=275, voc_v=38.7, isc_a=9.3, vmp_v=31.4, imp_a=8.76,
                length_m=1.67, width_m=1.0, cells_series=60, thickness_m=0.032, technology="Si-poly",
                pnom_tol_low_pct=0.0, pnom_tol_up_pct=3.0))
            poly_file = work / "poly.PAN"
            poly_file.write_text(catalog.build_pan_text(**norm_pan), encoding="utf-8")
            poly = SimpleNamespace(**catalog.inspect_component_file(poly_file))
            self.assertEqual((poly.technology, poly.cells_series, poly.depth_m,
                              poly.pnom_tol_low_pct, poly.pnom_tol_up_pct, poly.warnings),
                             ("Si-poly", 60, 0.032, 0.0, 3.0, []))
            norm_ond = catalog.normalize_nameplate("OND", dict(
                model="Central250", manufacturer="SMA", pnom_kw=250, vmin_mppt_v=330, vmax_mppt_v=600,
                vmax_abs_v=600, imax_total_a=800, mppt_count=1))
            central = catalog.build_ond_text(**norm_ond)
            self.assertIn("NbInputs=160\n", central)
            with self.assertRaisesRegex(ValueError, "unknown PAN nameplate"):
                catalog.normalize_nameplate("PAN", dict(norm_pan, bogus_key=1))
            with self.assertRaisesRegex(ValueError, "missing required OND nameplate"):
                catalog.normalize_nameplate("OND", dict(model="OnlyModel"))
