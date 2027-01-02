"""Offline round trips from cited survey and hardware records to native bytes."""

from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from functools import lru_cache
from hashlib import sha256
from types import SimpleNamespace

from pvsyst_auto import domain
from pvsyst_auto.intake import Station, parse_features
from pvsyst_auto.modeling import expand_wiring, placement, solve
from pvsyst_auto.native.compiler import compile_field, verify_scene
from pvsyst_auto.native.conversion import _label_site, _validate_site
from pvsyst_auto.native.engine import NativeFiles
from pvsyst_auto.native.materialize import check_inventory
from pvsyst_auto.native.scene import _module_name
from pvsyst_auto.native.session import NativeWorkspaceSession, compile_native_plan
from pvsyst_auto.native.variant import _check_system, blocks, lines, number, own_fields, saved_model, single, site_identifier, value
from tests.support.electrical import SurveyCase
from tests.support.native_fixtures import detailed_field
from tests.support.plant import inverter_sample, panel_sample
from tests.support.workspace import temporary_workspace


class FieldCompilationTests(SurveyCase):
    @classmethod
    def setUpClass(cls):
        cls.station = Station("Harbor Mill", 51.7, -2.2, 19, 0, country="GB")
        site = b"Site=Harbor Mill\nTimeZone=0\nEnd of PVObject pvSite\n"
        cls.sit = b"PVObject_=pvSite\n" + site
        cls.met = (b"PVObject_=pvMeteo\nNomF=Station.MET\nSiteM=Harbor Mill\nTimeShiftTotalMin=0\nPasAccum=60\n"
                   b"DateDebF=01/01/27 00:00\nDateFinF=31/12/27 23:00\nPVObject_SiteMet=pvSite\n" + site
                   + b"End of PVObject pvMeteo\n")
        start = int(datetime(2027, 1, 1, tzinfo=timezone.utc).timestamp())
        stamps = tuple(start + hour * 3600 for hour in range(8760))
        cls.weather = domain.WeatherSeries("8" * 64, stamps, 3600, (415.,) * 8760, (17.,) * 8760)

    def setUp(self):
        super().setUp()
        self.panel = panel_sample("Larch-36")
        self.inverter = inverter_sample("DeltaPort")
        self.geometry = (domain.GeometrySpec("Yard", 12.1, 10, 24, pitch_m=6, elevation_m=0.6,
                                             table_columns=12, module_rows=2),)
        self.limit = None
        self.runs = [(f"line-{i}", "Yard", 12, "K1" if i < 2 else "K2", 1) for i in range(4)]

    def roof(self):
        self.inverter = inverter_sample("DeltaPort", roof=True)
        self.geometry = (
            domain.GeometrySpec("Canal", 12.1, 8.9, 13, -77, elevation_m=7, module_rows=5,
                                table_columns=12, origin_m=(12, 5)),
            domain.GeometrySpec("Loft", 14.1, 5.5, 11, 93, elevation_m=8, module_rows=3,
                                table_columns=14, origin_m=(40, 13)),
        )
        self.runs = []
        for tag in ("K1", "K2"):
            self.runs.extend([(tag + "-a", "Canal", 12, tag, 1), (tag + "-b", "Canal", 12, tag, 2),
                              (tag + "-c", "Loft", 14, tag, 3)])
        self.runs.extend([("K3-a", "Loft", 14, "K3", 1), ("K3-b", "Canal", 12, "K3", 2)])

    def compile(self, parent=None, previous=None, *, wiring_loss=0.012):
        site = domain.SiteSpec(self.station.site, 51.7, -2.2, 19, 0, "GB")
        family = "ci_roof" if len(self.geometry) > 1 else "fixed_ground"
        components = self.panel.snapshot, self.inverter.snapshot
        strings = tuple(domain.StringAssignment(run, plane, components[0].model, quantity, device, tracker)
                        for run, plane, quantity, device, tracker in self.runs)
        topology = domain.Topology("Harbor bus", strings)
        design = domain.DirectDesignSpec("wharf", family, "revision" if parent else "design", site,
                                         self.geometry, domain.WiringSpec(topology=topology),
                                         export_limit_kw=self.limit, wiring_loss=wiring_loss, mismatch=0.008)
        prepared = self.prepare(design, weather=self.weather)
        model, fields = solve(prepared.design, ledger=prepared.ledger, components=components, topology=topology,
                              weather_digest=sha256(self.met).hexdigest(), mapped_wind=False, parent=parent)
        field = fields[0] if len(fields) == 1 else fields
        origins = placement(model, field)
        compiled = compile_field(model, field, origins, self.station, self.weather, self.met, self.sit,
                                 self.panel.data, self.inverter.data, parent_variant=previous)
        return self.roundtrip(model, origins, compiled)

    def roundtrip(self, model, origins, compiled):
        plan = compile_native_plan(model, dependencies=compiled.dependencies, output=compiled.output,
                                   runtime=domain.Runtime("2" * 64, 1), materialization_sha256=compiled.materialization_sha256)
        inputs = dict(compiled.inputs)
        check_inventory(plan, inputs)
        variant = inputs["Field.VC1" if model.spec.parent else "Field.VC0"]
        observed = saved_model(plan, inputs)
        self.assertEqual(observed.topology, model.spec.wiring.topology)
        self.assertEqual(observed.inverters, model.inverters)
        self.assertEqual(observed.losses, model.losses)
        self.assertEqual(observed.saved_sha256, sha256(variant).hexdigest())
        verify_scene(variant, inputs["Field.SHD"], model, origins)
        return SimpleNamespace(plan=plan, inputs=inputs, variant=variant, observed=observed, origins=origins)

    @classmethod
    @lru_cache(maxsize=4)
    def readback(cls, contract, grid):
        stamps = cls.weather.timestamps_utc
        series = tuple(domain.IntervalSeries(key, "W/m2" if key == "GlobInc" else "kWh", stamps, (amount,) * 8760)
                       for key, amount in zip(contract.required_variables, (grid, 4., 5., 0., 0., 415.), strict=True))
        totals = tuple(domain.LossObservation(key, 0, 43800) for key in contract.loss_channels)
        return domain.IntervalReadback(contract.source_sha256, contract.sfi_variables, "gregorian", series, totals)

    def receipt(self, compiled, grid=3.):
        readback = self.readback(compiled.plan.output, grid)
        proofs = (domain.VerificationFinding("saved_model", compiled.observed.saved_sha256, "verified"),
                  domain.VerificationFinding("dependencies", domain.fingerprint("native-inventory", compiled.plan.dependencies), "verified"),
                  domain.VerificationFinding("intervals", domain.fingerprint("native-intervals", "6" * 64, readback), "verified"))
        return domain.NativeReceipt(compiled.plan, "3" * 64, "7" * 64,
                                    (domain.Attempt("dispatch", "success", "4" * 64),), "6" * 64, compiled.observed,
                                    readback, proofs, compiled.plan.model.holds)

    def test_native_grid_control_distinguishes_missing_zero_and_positive(self):
        for limit in (None, 0., 31.625):
            with self.subTest(limit=limit):
                self.limit = limit
                result = self.compile()
                system = single(lines(result.variant), "pvSystem")
                self.assertEqual(value(system, "Flags"), "$00" if limit is None else "$05000000")
                if limit is None:
                    self.assertNotIn(b"PLimGrid", result.variant)
                else:
                    self.assertEqual(float(value(system, "PLimGrid")), limit)
                    intent = result.plan.model.spec.intent
                    self.assertEqual(result.plan.model.spec.ledger.cite(intent.export_fact_id, "export_limit").normalized, limit)
                self.assertEqual(len(result.origins), 2)
                self.assertAlmostEqual(result.origins[0][1] - result.origins[1][1], 6)
                self.assertNotIn(b"MPPTNode Start;", result.variant)

    def test_dc_wiring_resistance_matches_pan_stc_per_subarray(self):
        for multi in (False, True):
            if multi:
                self.roof()
            result = self.compile(wiring_loss=0.015)
            panel = lines(self.panel.data)
            for array in blocks(lines(result.variant), "pvSubArray"):
                expected = (Decimal("0.015") * Decimal(value(array, "NModSerie")) * number(panel, "Vmp") /
                            (Decimal(value(array, "NStringCh")) * number(panel, "Imp")) * Decimal(1000))
                self.assertEqual(value(array, "RSCablageCh"), f"{expected:.3f}")
            self.assertIsNotNone(result.observed)

    def test_invalid_scene_component_names(self):
        for name in ("", " PAN", "PAN ", "A\tB", "A;B"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "invalid scene component name"):
                _module_name(name, 0.992, 1.956)

    def test_routed_subarray_and_inverter_wiring(self):
        self.panel = panel_sample("GCL-P6/72-330", "0.992", "1.956")
        raw = dict(module=self.panel.snapshot.model, inverter="DeltaPort",
                   subarrays=[dict(id=key, plane_id="Yard", wiring=dict(modules_per_string=12, string_count=2))
                              for key in ("A", "B")],
                   losses=dict(dc_wiring_mohm=[
                       dict(subarray_id="A", resistance_mohm=72.125, stc_loss_fraction=.003),
                       dict(subarray_id="2", resistance_mohm=83.25, stc_loss_fraction=.004)],
                       ac_wiring=[dict(inverter_id="B:INV1", length_m=20, material="copper", section_mm2=35),
                                  dict(inverter_id="A:INV1", length_m=41.5, material="aluminium", section_mm2=70,
                                       parallel_runs=2)]))
        features = parse_features(raw, geometry=self.geometry, references=())
        site = domain.SiteSpec(self.station.site, 51.7, -2.2, 19, 0, "GB")
        design = domain.DetailedDesignSpec("wharf", "fixed_ground", site=site, geometry=self.geometry, features=features)
        prepared = self.prepare(design, weather=self.weather)
        parts = self.panel.snapshot, self.inverter.snapshot
        topology, _ = expand_wiring(design, components=parts)
        model, fields = solve(prepared.design, ledger=prepared.ledger, topology=topology, components=parts,
                              weather_digest=sha256(self.met).hexdigest(), mapped_wind=False)
        compiled = compile_field(model, fields, (), self.station, self.weather, self.met, self.sit,
                                 self.panel.data, self.inverter.data)
        result = self.roundtrip(model, (), compiled)
        self.assertIn(b"PanneauPVName=GCL-P6/72-330;0.992;1.956", result.inputs["Field.SHD"])
        rows = lines(result.variant)
        self.assertEqual([value(a, "RSCablageCh") for a in blocks(rows, "pvSubArray")], ["72.125", "83.250"])
        self.assertEqual([r for r in single(rows, "pvCircuit") if r.startswith(("Length=", "StdCrossSect="))],
                         ["Length=20.75 m", "StdCrossSect=ISO60228_70", "Length=20 m", "StdCrossSect=ISO60228_35"])
        self.assertIn("EACOhmL", model.required_observations)
        for old, new in ((b"Length=20.75 m", b"Length=20 m"), (b"RSCablageCh=83.250", b"RSCablageCh=72.125"),
                         (b"TargetLoss=0.003000", b"TargetLoss=0.004000")):
            with self.assertRaises(ValueError):
                saved_model(result.plan, {**result.inputs, "Field.VC0": result.variant.replace(old, new)})

    def test_dc_wiring_resistance_tampering_is_rejected(self):
        result = self.compile(wiring_loss=0.015)
        original = value(blocks(lines(result.variant), "pvSubArray")[0], "RSCablageCh").encode()
        changed = result.variant.replace(b"RSCablageCh=" + original, b"RSCablageCh=0.000", 1)
        with self.assertRaisesRegex(ValueError, "inconsistent DC wiring resistance"):
            saved_model(result.plan, {**result.inputs, "Field.VC0": changed})

    def test_zero_dc_wiring_resistance_roundtrips(self):
        self.panel = panel_sample("GCL-P6/72-330", "0.992", "1.956")
        result = self.compile(wiring_loss=0.0)
        self.assertTrue(all(value(array, "RSCablageCh") == "0.000"
                            for array in blocks(lines(result.variant), "pvSubArray")))
        self.assertIsNotNone(saved_model(result.plan, result.inputs))

    def test_shared_arrays_with_embedded_load_and_battery(self):
        self.inverter = inverter_sample("Grid", roof=True)
        mount = domain.PlaneMount("Yard", "portrait", 0, 0, "fixed")
        arrays = tuple(domain.SubarraySpec(key, "Yard", domain.ComponentRef("PAN", "Larch-36"),
                                           domain.ComponentRef("OND", "Grid"), domain.WiringSpec(12, None, 2),
                                           inverter_group="G") for key in ("A", "B"))
        storage = domain.StorageSpec(series_count=8, parallel_count=2, grid_limit_kw=0)
        features = domain.DesignFeatures((mount,), (), None, None, arrays, domain.PhysicalLossSpec(), storage)
        site = domain.SiteSpec(self.station.site, 51.7, -2.2, 19, 0, "GB")
        design = domain.DetailedDesignSpec("wharf", "fixed_ground", site=site, geometry=self.geometry, features=features)
        ledger = self.prepare(design, weather=self.weather).ledger
        data = b"Model=Cell\nVNomCell=3.2\nNCellSerie=16\nCapNomC10=100\nIMaxCharge=50\nIMaxDischarge=80"
        source = domain.Source("input:battery", "1", sha256(data).hexdigest(), "8" * 64)
        fact = domain.CandidateFact("b", "Model", source.source_id, "1", "equipment", "Cell", "Cell",
                                    "id", "battery", "declared", "Cell", "battery")
        ledger = replace(ledger, sources=ledger.sources + (source,), facts=ledger.facts + (fact,),
                         resolved_ids=ledger.resolved_ids + ("b",))
        ratings = tuple(domain.NativeField((), *line.split("=")) for line in data.decode().splitlines())
        parts = self.panel.snapshot, self.inverter.snapshot, domain.NativeComponentSnapshot("BTR", source.sha256, ratings, "Cell")
        load = domain.LoadSeries("b" * 64, self.weather.timestamps_utc, 3600, (1.,) * 8760)
        model, fields = solve(design, ledger=ledger, topology=expand_wiring(design, components=parts)[0],
                              components=parts, weather_digest=sha256(self.met).hexdigest(), mapped_wind=False, load=load)
        self.assertEqual([a.power_sharing_id for a in model.spec.intent.plant.arrays], [1, 1])
        assets = (("PAN", "Larch-36", self.panel.data), ("OND", "Grid", self.inverter.data), ("BTR", "Cell", data))
        compiled = compile_field(model, fields, (), self.station, self.weather, self.met, self.sit, components=assets, load=load)
        inputs = dict(compiled.inputs)
        plan = compile_native_plan(model, dependencies=compiled.dependencies, output=compiled.output,
                                   runtime=domain.Runtime("2" * 64, 1), materialization_sha256=compiled.materialization_sha256)
        self.assertEqual(saved_model(plan, inputs).topology, model.spec.wiring.topology)
        self.assertEqual(inputs["Battery.BTR"], data)
        self.assertIn(b"viSOC_End,viCL_Chrg,viCL_InvB,viE_User,viEFrGrid,viEDirUse,viE_Miss,", inputs["Field.SFI"])
        rows = lines(inputs["Field.VC0"])
        self.assertEqual(rows.count("PowerSharingInverterId=1"), 2)
        self.assertIn("Day_3112=" + "+w4" * 24, single(rows, "pvLoad"))
        self.assertIn("Strategy=SelfConsumption", single(rows, "pvGridStorage"))
        with self.assertRaises(ValueError):
            _check_system(model.spec.intent, ["Version=8.1.7", "Flags=$00180001"])
        for old, new in ((b"NBattSerie=8", b"NBattSerie=9"), (b"$00180001", b"$00100001"), (b"PLimGrid=0", b"PLimGrid=5"),
                         (b"$15000040", b"$05000000"), (b"SOCChDecl=0.95", b"SOCChDecl=0.75")):
            with self.assertRaises(ValueError):
                saved_model(plan, {**inputs, "Field.VC0": inputs["Field.VC0"].replace(old, new)})

    def test_detailed_field_and_native_inventory(self):
        for wiring in ("dual_mppt", "mixed"):
            model, fields, components = detailed_field(self.met, wiring)
            compiled = compile_field(model, fields, (), self.station, self.weather, self.met, self.sit, components=components)
            result = self.roundtrip(model, (), compiled)
            rows = lines(result.variant)
            arrays = {value(block, "SubArrayId"): block for block in blocks(rows, "pvSubArray")}
            if wiring == "dual_mppt":
                self.assertEqual([value(arrays[i], "NoOrientation") for i in ("3", "5")], ["3", "4"])
            else:
                self.assertEqual([value(own_fields(arrays["3"]), k) for k in ("NoOrientation2", "NStrOrient1", "Flags2")],
                                 ["4", "1", "$0021"])
        self.assertEqual([value(b, "CollectorWidth") for b in blocks(rows, "pvOrient")[:2]], ["3.830", "4.230"])
        tracker = blocks(rows, "pvShdArrayTracking")[0]
        self.assertEqual([value(tracker, k) for k in ("LongShed", "LargShed", "DXModule", "TypeOrigine")],
                         ["3.830000", "6.100000", "1.915000", "2"])
        self.assertEqual(value(single(rows, "pvBiFacial"), "ParamOrigin"), "RegularSheds")
        self.assertEqual([value(b, "NoPairField") for b in blocks(rows, "pvShdArrayDome")], ["5", "4"])
        self.assertEqual(value(single(rows, "pvShdArrayTable"), "PanneauPVName"), "Wide;1.1;2")
        self.assertEqual(NativeFiles.ratings(model, components=components), dict(dc_kwp=22.596, ac_kw=65))
        with temporary_workspace() as work:
            for name, data in compiled.inputs:
                (work.root / name).write_bytes(data)
            imported, inventory, _ = NativeFiles.project(work.root, "Field", "VC0", 2027)
            plan = compile_native_plan(imported, dependencies=inventory.dependencies, output=inventory.output,
                                       runtime=result.plan.runtime, materialization_sha256=inventory.materialization_sha256)
            NativeFiles.validate_project(plan, dict(inventory.inputs))
            self.assertEqual(NativeFiles.capacity(imported, dict(inventory.inputs), inventory.dependencies),
                             NativeFiles.ratings(model, components=components))
        for old, new in ((b"CollectorWidth=4.230", b"CollectorWidth=6.700"), (b"Faces=-1,0,1,2", b"Faces=-1,0,2,1"),
                         (b"PanneauPVName=Wide;", b"PanneauPVName= Wide;"),
                         (b"Point_3=0.0,8.0", b"Point_3=0.0,9.0")):
            with self.subTest(old=old), self.assertRaises(ValueError):
                verify_scene(result.variant.replace(old, new), result.inputs["Field.SHD"].replace(old, new), model, ())

    def test_saved_limit_and_signed_interval_exceedance_on_reuse(self):
        self.limit = 3.5
        result = self.compile()
        for initial, replacement in ((b"PLimGrid=3.5", b"PLimGrid=60"), (b"$05000000", b"$01000000")):
            with self.assertRaisesRegex(ValueError, "grid limit"):
                saved_model(result.plan, {**result.inputs, "Field.VC0": result.variant.replace(initial, replacement)})
        with self.assertRaisesRegex(ValueError, "grid export limit exceeded"):
            self.receipt(result, 3.51)
        for grid in (-5., 3.5):
            receipt = self.receipt(result, grid)
            backend = SimpleNamespace(request=lambda *args, **kwargs: nullcontext(SimpleNamespace(replayed=receipt)))
            with self.subTest(grid=grid):
                NativeWorkspaceSession(backend).run(result.plan, request_id="wharf-check",
                                                    original_request_sha256=receipt.original_request_sha256,
                                                    effective_request_sha256=receipt.effective_request_sha256)

    def test_revision_binds_parent_and_compiles_new_geometry(self):
        base = self.compile()
        parent = self.receipt(base)
        self.geometry = (replace(self.geometry[0], tilt_deg=25),)
        self.limit = 0
        child = self.compile(parent, base.variant)
        self.assertEqual(child.plan.model.spec.parent.spec_id, base.plan.model.spec.spec_id)
        self.assertEqual(child.plan.model.spec.intent.export_limit_kw, 0)
        self.assertNotEqual(child.plan.model.model_id, base.plan.model.model_id)

    def test_unicode_station_identifier_and_rounded_coordinates(self):
        name = "上海屋顶"
        self.station = replace(self.station, site=name)
        identifier = site_identifier(name)
        self.assertRegex(identifier, r"^[A-Za-z0-9_-]{1,61}$")
        self.assertNotEqual(identifier, site_identifier("北京屋顶"))
        raw = self.sit.replace(b"Harbor Mill", identifier.encode() + b"\nLatitude=51.71\nLongitude=-2.19\nAltitude=21")
        _validate_site(raw, identifier, 51.7, -2.2, 19, 0)
        with self.assertRaisesRegex(ValueError, "differs"):
            _validate_site(raw, identifier, 51.69, -2.2, 19, 0)
        self.sit = _label_site(raw, name)
        self.met = _label_site(self.met.replace(b"Harbor Mill", identifier.encode()), name)
        self.compile()

    def test_multiple_groups_sharing_physical_inverters_and_non_south_roof(self):
        self.roof()
        result = self.compile()
        self.assertEqual(result.origins, (((-12., -5., 7.),), ((-40., -13., 8.),)))
        self.assertEqual(NativeFiles.ratings(result.plan.model, panel=self.panel.data, inverter=self.inverter.data),
                         dict(dc_kwp=36.822, ac_kw=60))
        rows = lines(result.variant)
        self.assertEqual(value(rows, "Orientations, list of"), "2 TOrientGroup")
        self.assertEqual([value(item, "FieldAzim") for item in blocks(rows, "pvOrient")], ["-77.000000", "93.000000"])
        self.assertEqual(rows.count("InverterNode Start;"), 2)
        self.assertEqual(rows.count("MPPTNode Start;"), 4)
        arrays = blocks(rows, "pvSubArray")
        for key, expected in (("SubArrayId", [1, 2, 3, 4]), ("NModSerie", [12, 14, 14, 12]),
                              ("NStringCh", [4, 2, 1, 1]), ("NInvMPPT", [4, 2, 1, 1]),
                              ("NInverter", [2, 2, 1, 1]), ("PowerSharingInverterId", [1, 1, 3, 3])):
            self.assertEqual([int(value(item, key)) for item in arrays], expected)
        self.assertTrue(all(int(value(own_fields(item), "Flags")[1:], 16) & 0x400 for item in arrays))
        tables = blocks(lines(result.inputs["Field.SHD"]), "pvShdArrayTable")
        self.assertEqual([value(item, "NoOrient") for item in tables], ["1", "2"])
        self.assertEqual([value(item, "NModInHeight") for item in tables], ["5", "3"])

    def test_corrupted_circuit_orientation_and_simultaneously_rewritten_scene_fail(self):
        self.panel = panel_sample("JAM72S30-550/MR (+)")
        self.roof()
        result = self.compile()
        for leader in (b"0", b"999"):
            changed = result.variant.replace(b"PowerSharingInverterId=1", b"PowerSharingInverterId=" + leader)
            with self.assertRaisesRegex(ValueError, "invalid power-sharing leader"):
                saved_model(result.plan, {**result.inputs, "Field.VC0": changed})
        for initial, replacement in ((b"Orientations, list of=2", b"Orientations, list of=1"),
                                     (b"FieldAzim=-77", b"FieldAzim=77"), (b"NInvMPPT=4", b"NInvMPPT=3"),
                                     (b"PowerSharingInverterId=1", b"PowerSharingInverterId=2"),
                                     (b"PNomAC_InMPPT=6.666667", b"PNomAC_InMPPT=20.000000"),
                                     (b"$001A0402", b"$001A0002"), (b"SubArrayId=0", b"SubArrayId=1"),
                                     (b"NModSerie=14", b"NModSerie=12"), (b"TargetLoss=0.012", b"TargetLoss=0.1")):
            changed = result.variant.replace(initial, replacement, 1)
            with self.subTest(initial=initial), self.assertRaises(ValueError):
                saved_model(result.plan, {**result.inputs, "Field.VC0": changed})
        for initial, replacement in ((b"NModInHeight=5", b"NModInHeight=4"), (b"DOrigine=-40", b"DOrigine=-41"),
                                     (b"PanneauPVName=", b"PanneauPVName= "),
                                     (b"NoOrient=2", b"NoOrient=1"), (b"Objects=2,3,", b"Objects=2,2,")):
            changed = result.inputs["Field.SHD"].replace(initial, replacement)
            with self.subTest(initial=initial), self.assertRaises(ValueError):
                verify_scene(result.variant.replace(initial, replacement), changed, result.plan.model, result.origins)
