from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from pvsyst_auto import bootstrap
from pvsyst_auto import domain
from pvsyst_auto.domain import (ACLossTarget, Dependency, Inverter, NativeComponentSnapshot, NativeField,
                                OutputContract, StringAssignment, Topology)
from pvsyst_auto.intake import Station
from pvsyst_auto.modeling.effects import _ac_power, _equivalent_cable, _stc_power
from pvsyst_auto.native import materialize
from pvsyst_auto.native.cli import Simulation
from pvsyst_auto.native.engine import NativeFiles, _check_power, patch_variant_wiring
from pvsyst_auto.native.materialize import guard_path, materialization_digest, read_regular, relative
from pvsyst_auto.native.effects import main_fields, project_albedo, verify_effects, wrap_transformers
from pvsyst_auto.native.outputs import emit_sfi, validate_readback
from pvsyst_auto.native.readback import intervals
from pvsyst_auto.native.receipt import Launch, journal
from pvsyst_auto.native.windows import _check_exit, profile_queue, protect_profile
from tests.support.native_fixtures import detailed_field
from tests.support.offline_engine import OfflineEngine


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

    def test_extended_ac_channel_uses_native_case_and_power_conversion(self):
        contract = replace(self.contract, cadence_seconds=1800,
                           required_variables=self.contract.required_variables + ("EACOhmL",))
        data = (b"date;E_Grid;WindVel;EArray;IL_Imax;IL_Pmax;EACOhmL\n"
                b";kWh;m/s;kWh;kWh;kWh;kW\n"
                b"01/01/25 01:00;1;2.5;2;0;0;4\n"
                b"01/01/25 01:30;1;4;2;0;0;2\n")
        result = self.parse(data, contract=contract, sfi=emit_sfi(contract))
        self.assertIn(b"viEAcOhmL", emit_sfi(contract))
        self.assertEqual(next(item for item in result.series if item.variable == "EACOhmL").samples, (2, 1))

    def test_storage_units(self):
        contract = replace(self.contract, required_variables=("EBatCh", "SOC_End"), mapped_wind=False, cadence_seconds=900)
        for unit, a, b in (("frac", 0.29, 0.5), ("%", 29, 50)):
            data = f"date;EBatCh;SOC_End\n;kW;{unit}\n01/01/25 01:00;8;{a}\n01/01/25 01:15;4;{b}\n".encode()
            energy, soc = self.parse(data, contract=contract, sfi=emit_sfi(contract)).series
            self.assertEqual((energy.unit, energy.samples, soc.unit, soc.samples), ("kWh", (2, 1), "frac", (0.29, 0.5)))

    def test_embedded_load_references(self):
        variant = (b"PVObject_UserNeeds=pvLoad\n  HourlyLoad=THourlyParams\n    PathName=UserHourlyParams\n"
                   b"    FileName=Load.csv\n  End of THourlyParams\nEnd of PVObject pvLoad\n"
                   b"BatteryFile=Battery.BTR\nFileName=External.csv")
        self.assertEqual(materialize._references(variant, "variant").keys(), {"battery.btr", "external.csv"})

    def check_power(self, *, count=1, **channels):
        spec = SimpleNamespace(intent=SimpleNamespace(export_limit_kw=None))
        model = SimpleNamespace(spec=spec, inverters=tuple(Inverter(str(i), "Grid", 1) for i in range(count)))
        dep = Dependency("OND", "Grid.OND", "a" * 64, True)
        plan = SimpleNamespace(model=model, output=self.contract, dependencies=(dep,))
        series = tuple(domain.IntervalSeries(k, "kWh", (0, 3600), v) for k, v in channels.items())
        _check_power(plan, {dep.name: b"Model=Grid\nPMaxOUT=15"}, SimpleNamespace(series=series))

    def test_storage_production_with_only_grid_imports(self):
        self.check_power(E_Grid=(-0.2, -0.1), EOutInv=(0, 0), EArray=(0, 2), EBatCh=(0, 2))

    def test_inverter_clipping_tolerance_preserves_export_balance(self):
        self.check_power(E_Grid=(15, 15), EOutInv=(15.027, 15.075))
        for count, ac, export in ((1, 15.2, 15), (1, 15, 15.002), (0, 0.001, 0.001)):
            with self.subTest(ac=ac, export=export), self.assertRaisesRegex(ValueError, "inconsistent_results: AC excess"):
                self.check_power(count=count, E_Grid=(0, export), EOutInv=(0, ac))

    def test_optional_pdf_and_battery_inventory(self):
        files = (("PRJ", "A.PRJ", b"project"), ("variant", "A.VC0", b"BatteryFile=Cell.BTR"),
                 ("MET", "A.MET", b"PVObject_=pvMeteo"), ("SFI", "A.SFI", emit_sfi(self.contract)),
                 ("BTR", "Cell.BTR", b"PVObject_=pvBattery\nProfile=curve"))
        deps = tuple(Dependency(role, name, sha256(data).hexdigest(), True) for role, name, data in files)
        plan = SimpleNamespace(output=self.contract, dependencies=deps, materialization_sha256=materialization_digest(deps))
        self.assertEqual(relative(deps[-1]), "ComposPV/Batteries/Cell.BTR")
        with TemporaryDirectory() as tmp:
            sim = Simulation(Path(tmp) / "data", plan)
            materialize.create_workspace(sim.workspace)
            for dep, (_, _, data) in zip(deps, files):
                materialize.write_input(sim.workspace, dep, data)
            args, path = sim.arguments(), f"-rpf:{sim.pdf_report}"
            self.assertFalse(any(arg.startswith(("-rl:", "-rp:", "-rpf:")) for arg in args))
            self.assertEqual(replace(sim, pdf=domain.PdfReportSpec()).arguments(), args + ["-rl:zh", path])
            spec = domain.PdfReportSpec("en", ("cover", "results"))
            self.assertEqual(replace(sim, pdf=spec).arguments(), args + ["-rl:en", "-rp:cover,results", path])
            sim.result.write_bytes(self.csv)
            for data in (None, b"", b"wrong"):
                if data is not None:
                    sim.pdf_report.write_bytes(data)
                with self.assertRaisesRegex(ValueError, "invalid or missing official PDF report"):
                    materialize.inventory(sim.workspace, plan, completed=True, expect_pdf=True)
            (sim.workspace / "ComposPV/Batteries/Battery.Fav").touch()
            sim.pdf_report.write_bytes(b"%PDF-1.4")
            materialize.inventory(sim.workspace, plan, completed=True, expect_pdf=True)
            sim.result.unlink()
            sim.pdf_report.unlink()
            extra = sim.workspace / "UserHourly/Extra.csv"
            extra.write_bytes(b"extra")
            with self.assertRaisesRegex(ValueError, r"phase=seal, completed=True, expect_pdf=False, missing=\['UserHourly/Intervals.csv'\], extra=\['UserHourly/Extra.csv'\]"):
                materialize.inventory(sim.workspace, plan, completed=True, phase="seal")
            sim.result.write_bytes(self.csv)
            sim.pdf_report.write_bytes(b"%PDF-1.4")
            extra.unlink()
            probe = sim.workspace / ("a" * 32)
            probe.touch()
            with patch.object(materialize.time, "sleep", side_effect=lambda _: probe.unlink()):
                materialize.inventory(sim.workspace, plan, completed=True, expect_pdf=True)
            extra.write_bytes(b"extra")
            with self.assertRaisesRegex(ValueError, r"extra=\['UserHourly/Extra.csv'\]"):
                materialize.inventory(sim.workspace, plan, completed=True, expect_pdf=True, phase="seal")

    def test_effects_use_native_fields_per_component_model_and_verify_tolerance(self):
        pan = (NativeComponentSnapshot("PAN", "a" * 64, (NativeField(("p",), "PNom", "400"),), "A"),
               NativeComponentSnapshot("PAN", "b" * 64, (NativeField(("p",), "PNom", "600"),), "B"))
        ond = (NativeComponentSnapshot("OND", "c" * 64, tuple(NativeField(("o",), k, v) for k, v in
                    (("PNomConv", "10"), ("VOutConv", "400"), ("MonoTri", "Tri"), ("INomAC", "14"))), "IA"),
               NativeComponentSnapshot("OND", "d" * 64, tuple(NativeField(("o",), k, v) for k, v in
                    (("PNomConv", "20"), ("VOutConv", "230"), ("MonoTri", "Mono"), ("INomAC", "87"))), "IB"))
        components = pan + ond
        topology = Topology("t", (StringAssignment("s1", "p", "A", 2, "i1", 1), StringAssignment("s2", "p", "B", 3, "i2", 1)))
        inverters = (Inverter("i1", "IA", 1), Inverter("i2", "IB", 1))
        self.assertAlmostEqual(_stc_power(SimpleNamespace(target_kwp=None), topology, components), 2.6)
        self.assertEqual(_ac_power(inverters, components, 0), 30)
        first = _equivalent_cable(ACLossTarget(0.01), inverters[0], components)
        second = _equivalent_cable(ACLossTarget(0.01), inverters[1], components)
        self.assertNotEqual(first[0].length_m, second[0].length_m)
        effects = domain.ResolvedEffects()
        main = "\n".join(main_fields(effects, flags="$00100400", flags2="$0"))
        verify_effects(effects, project=project_albedo(effects),
                       main=main.replace("UFactor=20.0", "UFactor=20.000"), arrays={}, circuit=b"")
        with self.assertRaises(ValueError):
            verify_effects(effects, project=project_albedo(effects), main=main.replace("UFactor=20.0", "UFactor=21.0"),
                           arrays={}, circuit=b"")
        mv = domain.TransformerSpec(1, 20, 63, None, None, 0.0015, 0.01, False, None)
        hv = domain.TransformerSpec(1, 110, 63, None, None, 0.001, 0.008, False, None)
        combo = domain.ResolvedEffects(
            domain.PhysicalLossSpec(soiling=0.05, transformers=domain.Transformers(mv, hv)),
            (), (domain.ResolvedTransformer("mv", 63, 50, 48.6, 0.075, 0.00154, 0.00972, 0.0015, 0.01),
                 domain.ResolvedTransformer("hv", 63, 48.6, 48.6, 0.0486, 0.001, 0.008, iron_loss_kw=0.0486, copper_loss_kw=0.65)))
        combo_main = "\n".join(main_fields(combo, flags="$00100400", flags2="$082A"))
        self.assertIn("Flags=$00580400", combo_main)
        verify_effects(combo, project=project_albedo(combo), main=combo_main, arrays={},
                       circuit="\n".join(wrap_transformers(combo, ())))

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


class ImportedProjectTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        station = Station("Harbor Mill", 51.7, -2.2, 19, 0)
        weather = SimpleNamespace(timestamps_utc=range(1735689600, 1767225600, 3600), cadence_seconds=3600, wind_m_s=None)
        met, sit = OfflineEngine(self.root).convert(station, weather)
        model, fields, parts = detailed_field(met, "mixed")
        compiled = NativeFiles.compile(model, fields, (), station, weather, met, sit, components=parts)
        for name, data in compiled.inputs:
            (self.root / name).write_bytes(data)
        self.variant = self.root / "Field.VC0"
        self.storage = self.variant.read_bytes().replace(
            b"End of PVObject pvSystem", b"BatteryFile=Battery.BTR\r\nEnd of PVObject pvSystem\r\n"
            b"PVObject_UserNeeds=pvLoad\r\nEnd of PVObject pvLoad\r\n"
            b"PVObject_GridStorage=pvGridStorage\r\nEnd of PVObject pvGridStorage")

    def project(self, **options):
        model, compiled, record = NativeFiles.project(self.root, "Field", "VC0", None, **options)
        plan = domain.NativeExecutionPlan(model, compiled.dependencies, compiled.materialization_sha256,
                                          domain.Runtime("2" * 64, 1), compiled.output)
        inputs = dict(compiled.inputs)
        NativeFiles.validate_project(plan, inputs)
        return plan, inputs, record

    def test_import_storage_and_load(self):
        self.variant.write_bytes(self.storage)
        data = b"PVObject_=pvBattery\nModel=Cell\nEnd of PVObject pvBattery"
        materialize.write_input(self.root, Dependency("BTR", "Battery.BTR", materialize.digest(data), True), data)
        plan, inputs, record = self.project()
        dep = materialize.one(plan, "BTR")
        cell, = (item for item in plan.model.spec.equipment if item.kind == "battery")
        self.assertEqual((dep.name, cell.model, cell.sha256), ("Battery.BTR", "Cell", dep.sha256))
        self.assertIn(b"viEBatCh,viEBatDis,viSOC_End,viCL_Chrg,viCL_InvB,viE_User,viEFrGrid,viEDirUse", inputs["Export.SFI"])
        self.assertIn("ACWireLength=0", " ".join(record["unverified_items"]))

    def test_import_pv_only(self):
        plan, _, _ = self.project()
        self.assertFalse(materialize.many(plan, "BTR"))
        self.assertEqual(plan.output.required_variables, ("E_Grid", "EOutInv", "EArray", "IL_Imax", "IL_Pmax", "GlobInc"))

    def test_import_routed_wiring(self):
        head, marker, rest = self.variant.read_bytes().partition(b"InverterNode Start;")
        original = head + marker + rest.replace(b"NElements=1", b"NElements=2", 1)
        for key in (b"NStringCh", b"NStrOrient1", b"NInverter"):
            original = original.replace(key + b"=1", key + b"=2", 1)
        self.variant.write_bytes(original)
        ratings = NativeFiles.inspect_project_electrical(self.root, "Field", "VC0")
        self.assertEqual(ratings.pop("subarrays")[0], dict(subarray_id=1, orientation_id=1, modules_per_string=12,
                                                         parallel_strings=2, module_count=24))
        self.assertEqual(ratings, dict(pan_model="Base", pan_vmp_v=38., pan_imp_a=9.5, pan_pmax_w=361.,
                                       ac_power_kw=15., ac_voltage_v=400., inverter_count=5))
        overrides = dict(dc_by_subarray_mohm={1: (12.5, .001), 2: (25, .002), 3: (37.5, .003), 4: (50, .004)},
                         ac_by_inverter=[(80, "copper", 50, 2), (42, "copper", 35, 1), (30, "aluminium", 70, 1),
                                         (60, "copper", 95, 1), (90, "copper", 120, 3)])
        plan, inputs, record = self.project(wiring_overrides=overrides)
        patched = inputs["Field.VC0"]
        self.assertEqual(self.variant.read_bytes(), original)
        self.assertEqual(plan.model.losses[0].fraction, .002333)  # Subarrays 1 and 3 each have two strings.
        self.assertIn(b"viEAcOhmL", inputs["Export.SFI"])
        self.assertEqual(record["unverified_items"], ["Native project has no additional export limit"])
        fields = [row.strip().partition("=") for row in patched.decode("utf-8-sig").splitlines()]
        self.assertEqual([v for k, _, v in fields if k == "RSCablageCh"], ["12.500", "25.000", "37.500", "50.000"])
        self.assertEqual([v for k, _, v in fields if k == "ACWireLength"], ["40.0", "40.0", "30.0", "60.0", "30.0"])
        self.assertIn(b"Flags=$00300400", patched)
        self.assertEqual(patched.count(b"InverterNode Start;"), 5)
        self.assertEqual([v for k, _, v in fields if k == "Length"], ["40 m", "42 m", "30 m", "60 m", "30 m"])
        self.assertIn(b"Material=Aluminium", patched)
        self.assertEqual(patch_variant_wiring(patched, **overrides), patched)
        plain_patch = patch_variant_wiring(original.removeprefix(b"\xef\xbb\xbf").replace(b"\r\n", b"\n"), **overrides)
        self.assertEqual(patched, plain_patch.decode().replace("\n", "\r\n").encode("utf-8-sig"))
        with self.assertRaisesRegex(ValueError, "SubArrayId"):
            patch_variant_wiring(original, dc_by_subarray_mohm={9: (1, .001)})
        grouped = patch_variant_wiring(original, ac_by_inverter=overrides["ac_by_inverter"][:4])
        self.assertEqual(grouped.count(b"InverterNode Start;"), 4)
        with self.assertRaisesRegex(ValueError, "InverterNode"):
            patch_variant_wiring(original, ac_by_inverter=overrides["ac_by_inverter"][:-2])

    def test_missing_imported_battery(self):
        plan, inputs, _ = self.project()
        self.variant.write_bytes(self.storage)
        ref = r"Battery\.BTR referenced by Field\.VC0 \((?:pvSystem\.)?BatteryFile\).*ComposPV/Batteries"
        with self.assertRaisesRegex(ValueError, "missing native file " + ref):
            NativeFiles.project(self.root, "Field", "VC0", None)
        inputs["Field.VC0"] = self.storage
        deps = tuple(replace(d, sha256=materialize.digest(inputs[d.name])) for d in plan.dependencies)
        plan = replace(plan, dependencies=deps, materialization_sha256=materialization_digest(deps))
        with self.assertRaisesRegex(ValueError, "unbound transitive dependency: " + ref):
            materialize.check_inventory(plan, inputs)


class WorkspaceTests(unittest.TestCase):
    def test_missing_csv_reports_only_current_simulation_error(self):
        with TemporaryDirectory() as tmp, patch("pvsyst_auto.native.windows.profile_ini") as profile:
            root = Path(tmp)
            profile.return_value = root / "PVsystCLI.ini"
            (root / "runErr.log").write_text(
                f"|Norm|PVsystCLI|CMD INPUT|run-simulation -w:{root}2 -p:A.PRJ\n|Err|TSimulation||stale\n"
                f"|Norm|PVsystCLI|CMD INPUT|run-simulation -w:{root} -p:A.PRJ\n"
                f"|Err|TSimulation|SimulInit ERR|Time shift 62 minutes {'a' * 64} C:\\private file\n", encoding="utf8")
            with self.assertRaisesRegex(ValueError, r"Time shift 62 minutes \[internal\] \[path\]$"):
                _check_exit("run-simulation", 0, b"Simulation done in 1s", root, 0)

    def test_native_provider_requires_one_factory_and_absolute_executable(self):
        with patch.object(bootstrap, "distribution") as distribution, patch.dict(bootstrap.os.environ, {}, clear=True):
            package = distribution.return_value
            package.locate_file.return_value = bootstrap.__file__
            root = Path(bootstrap.__file__).parent
            for count, env in ((1, {}), (1, {"ProgramFiles": "."}), (1, {"PVSYST_CLI": "cli.exe", "ProgramFiles": str(root)}),
                               (0, {"ProgramFiles": str(root)}), (2, {"ProgramFiles": str(root)})):
                package.entry_points.select.return_value = (package.factory,) * count
                with patch.dict(bootstrap.os.environ, env):
                    self.assertIsInstance(bootstrap._provider(root), bootstrap.OfflineProvider)
            package.factory.load.assert_not_called()
            package.entry_points.select.return_value = (package.factory,)
            with patch.dict(bootstrap.os.environ, {"ProgramFiles": str(root)}):
                self.assertIs(bootstrap._provider(root), package.factory.load.return_value.return_value)

    def test_native_workspace_isolated_from_project_sync(self):
        root, local = Path.cwd() / "workspace", Path.cwd() / "localapp"
        env = {"LOCALAPPDATA": str(local)}
        with patch.object(bootstrap.os, "name", "nt"), patch.dict(bootstrap.os.environ, env, clear=True):
            actual = bootstrap._native_workspace(root)
        digest = sha256(str(root).casefold().encode("utf-8")).hexdigest()[:16]
        self.assertEqual(actual, local / "pvsyst-cli-mcp/native-runs" / digest)
        override = root / "override"
        with patch.dict(bootstrap.os.environ, {"PVSYST_NATIVE_WORKSPACE": str(override)}, clear=True):
            self.assertEqual(bootstrap._native_workspace(root), override)

    def test_recovery_requires_matching_idle_profile(self):
        with TemporaryDirectory() as temporary, self.assertLogs("pvsyst_auto.native.receipt"):
            ini = Path(temporary) / "PVsystCLI.ini"
            with journal(ini.parent / "native-session") as db:
                def reserve(case):
                    return Launch(db, case, None, case, "plan", "original", "effective")

                with profile_queue(ini, 1):
                    reserve("A").started()
                with profile_queue(ini.with_name("other.ini"), 1), self.assertRaisesRegex(ValueError, "matching profile"):
                    reserve("A")
                with profile_queue(ini, 1):
                    reserve("B")
                    with self.assertRaisesRegex(ValueError, "active reservation"):
                        reserve("B")
                    self.assertEqual(reserve("A").prior[0].status, "post_start_failure")
                with profile_queue(ini, 1):
                    self.assertEqual(reserve("B").prior[0].status, "pre_start_failure")

    def test_layout_and_digest_bind_role_path_and_bytes(self):
        pan = Dependency("PAN", "Demo.PAN", sha256(b"module").hexdigest(), True)
        self.assertEqual(relative(pan), "ComposPV/PVmodules/Demo.PAN")
        self.assertNotEqual(materialization_digest((pan,)), materialization_digest((replace(pan, name="B.PAN"),)))
        for name in ("../Demo.PAN", "CON.PAN", "Demo.OND", "Projects/Demo.PAN", "bad?.PAN", "x.PAN "):
            with self.subTest(name=name), self.assertRaises(ValueError):
                relative(replace(pan, name=name))

    def test_native_reads_accept_regular_aliases_and_cloud_files_within_bounds(self):
        with TemporaryDirectory() as temporary:
            source = Path(temporary) / "a.txt"
            source.write_bytes(b"original")
            target = source.with_name("b.txt")
            target.hardlink_to(source)
            self.assertEqual(read_regular(target, within=source.parent), b"original")
            cloud = SimpleNamespace(st_mode=source.stat().st_mode, st_nlink=0, st_dev=1, st_ino=0,
                                    st_file_attributes=0x400, st_reparse_tag=0x9000001A, st_size=8, st_mtime_ns=1)
            with patch.object(Path, "lstat", return_value=cloud), patch("os.fstat", return_value=cloud):
                self.assertEqual(read_regular(target), b"original")
                cloud.st_reparse_tag = 0xA000000C
                self.assertRaisesRegex(ValueError, "linked native path", guard_path, target)
            root = source.parent
            junction = SimpleNamespace(st_mode=root.stat().st_mode, st_reparse_tag=0xA0000003)
            with patch.object(Path, "lstat", side_effect=[root.stat(), junction]):
                self.assertRaisesRegex(ValueError, "linked native path", guard_path, root / "dir/a.txt", within=root)
            self.assertRaises(ValueError, guard_path, source.parent / ".." / source.name, within=source.parent)

    def test_profile_selection_restored_without_rolling_back_other_fields(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            ini = root / "PVsystCLI.ini"
            ini.write_bytes(b"[System]\nDataPath=old\nOther=before\n[Working]\nProject=old\n")
            with self.assertRaises(TimeoutError), protect_profile(ini, root):
                ini.write_bytes(f"[System]\nDataPath={root}\nOther=after\n[Working]\nProject=temp\n".encode())
                raise TimeoutError()
            self.assertEqual(ini.read_bytes(), b"[System]\nDataPath=old\nOther=after\n[Working]\nProject=old\n")
            self.assertFalse(ini.with_suffix(".ini.pending").exists())

    def test_interrupted_profile_restores_only_when_idle_with_a_readable_backup(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            ini = root / "PVsystCLI.ini"
            original = b"[System]\nDataPath=old\n"
            ini.write_bytes(original)
            with self.assertRaisesRegex(ValueError, "foreign workspace"), protect_profile(ini, root):
                ini.write_bytes(b"[System]\nDataPath=unrelated\n")
            pending = ini.with_suffix(".ini.pending")
            backup = pending.read_bytes()
            with patch("pvsyst_auto.native.windows._cli_running", return_value=True):
                with self.assertRaisesRegex(ValueError, "is running"), protect_profile(ini, root):
                    self.fail("external process must prevent dispatch")
            with self.assertLogs("pvsyst_auto.native.windows"), protect_profile(ini, root):
                self.assertEqual(ini.read_bytes(), original)
            self.assertFalse(pending.exists())
            for damaged in (b"", b"present\n", b"present\n\0", backup.replace(b"old", b"bad")):
                pending.write_bytes(damaged)
                with self.assertRaisesRegex(ValueError, "damaged"), protect_profile(ini, root):
                    self.fail("damaged backup must prevent dispatch")
                self.assertEqual((ini.read_bytes(), pending.read_bytes()), (original, damaged))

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
