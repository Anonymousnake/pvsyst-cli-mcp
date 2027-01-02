"""Direct physical design, from minimal typed inputs through placement."""

from collections import Counter
from dataclasses import replace
import math
from unittest.mock import patch

from pvsyst_auto import domain
from pvsyst_auto.intake import Document
from pvsyst_auto.intake.design import _storage
from pvsyst_auto.modeling import evidence_holds, expand_wiring, placement, resolve_fields, resolve_scene, solve
from pvsyst_auto.modeling.storage import resolve_storage
from tests.support.electrical import SurveyCase, known_kernel
from tests.support.plant import inverter_sample, panel_sample


class ProjectOptionsTests(SurveyCase):
    def setUp(self):
        super().setUp()
        self.panel = panel_sample("Mono")
        self.inverter = inverter_sample("Grid")
        self.plane = domain.GeometrySpec(width_m=12, depth_m=14, tilt_deg=15)
        site = domain.SiteSpec("Hill", 36, 110, 30, 480)
        self.design = domain.DirectDesignSpec("site", "fixed_ground", site=site, geometry=(self.plane,),
                                              wiring=domain.WiringSpec(modules_per_string=12, string_count=3))

    def expand(self, design):
        return expand_wiring(design, module=self.panel.snapshot, inverter=self.inverter.snapshot)

    def plan(self, design, documents=()):
        prepared = self.prepare(design, documents=documents)
        topology, _ = self.expand(prepared.design)
        return solve(prepared.design, ledger=prepared.ledger, components=(prepared.module, prepared.inverter),
                     topology=topology, weather_digest=prepared.weather.source_sha256, mapped_wind=True)

    def test_full_mppt_loading_and_declared_total_conflict(self):
        wiring = domain.WiringSpec(modules_per_string=12, strings_per_mppt=2, inverter_count=2)
        design = replace(self.design, wiring=wiring)
        topology, origins = self.expand(design)
        self.assertEqual(Counter(s.inverter_id for s in topology.strings), {"INV1": 2, "INV2": 2})
        kinds = {p.parameter: p.kind for p in origins}
        self.assertEqual(kinds["wiring.modules_per_string"], "user_assumption")
        self.assertEqual(kinds["wiring.total_modules"], "system_default")
        with self.assertRaisesRegex(ValueError, "47.*48"):
            self.expand(replace(design, total_quantity=47))

    def test_shared_bank_packs_compatible_strings_without_mixing_owners(self):
        self.inverter = inverter_sample("Grid", roof=True)
        mount = domain.PlaneMount("plane-1", "portrait", 0, 0, "fixed")
        arrays = tuple(domain.SubarraySpec(key, "plane-1", domain.ComponentRef("PAN", "Mono"),
                                           domain.ComponentRef("OND", "Grid"), domain.WiringSpec(12, 2, 2, 1),
                                           inverter_group="G") for key in ("A", "B"))
        features = domain.DesignFeatures((mount,), (), None, None, arrays, domain.PhysicalLossSpec())
        design = domain.DetailedDesignSpec("site", "fixed_ground", geometry=(self.plane,), features=features,
                                           approved_capacity_kw=20)
        runs = self.expand(design)[0].strings
        self.assertEqual({s.inverter_id for s in runs}, {"G:INV1"})
        self.assertEqual({s.mppt for s in runs}, {1, 2, 3})
        self.assertTrue({s.mppt for s in runs[:2]}.isdisjoint(s.mppt for s in runs[2:]))
        third = replace(arrays[0], id="C", wiring=domain.WiringSpec(12, 1, 1))
        with self.assertRaisesRegex(ValueError, "converter"):
            self.expand(replace(design, features=replace(features, subarrays=arrays + (third,))))

    def test_shared_inverter_reserves_stronger_port_for_larger_array(self):
        ond = self.inverter.snapshot
        ratings = dict(NbMPPT=2, NbInputs=6, IMaxMain=33, IMaxSec=20, IscMax=48)
        fields = tuple(replace(f, raw="53") if f.key == "IDCMax" else f for f in ond.fields if len(f.path) == 2)
        fields += tuple(domain.NativeField(("pvGInverter",), k, str(v)) for k, v in ratings.items())
        inverter = replace(ond, fields=fields, mppt_count=2, operating_current_a=20, mppt_limits=((3, 33, 48), (3, 20, 48)))
        mount = domain.PlaneMount("plane-1", "portrait", 0, 0, "fixed")
        arrays = tuple(domain.SubarraySpec(key, "plane-1", domain.ComponentRef("PAN", "Mono"),
                                           domain.ComponentRef("OND", "Grid"), domain.WiringSpec(12, string_count=n),
                                           inverter_group="G") for key, n in (("A", 2), ("B", 3)))
        features = domain.DesignFeatures((mount,), (), None, None, arrays, domain.PhysicalLossSpec())
        design = domain.DetailedDesignSpec("site", "fixed_ground", geometry=(self.plane,), features=features,
                                           approved_capacity_kw=20)
        topology, _ = expand_wiring(design, module=self.panel.snapshot, inverter=inverter)
        self.assertEqual([s.mppt for s in topology.strings], [2, 2, 1, 1, 1])

    def test_storage_sizing_limits_and_dispatch(self):
        fields = dict(VNomCell="3.2", NCellSerie="16", NBlockParall="2", CapaRef="100",
                      IMaxCharge="25", IMaxDischarge="100")
        btr = domain.NativeComponentSnapshot("BTR", "a" * 64, tuple(
            domain.NativeField((), key, raw) for key, raw in fields.items()), "Bank")
        spec = domain.StorageSpec(strategy="power_shift", energy_kwh=20, discharge_start_hour=18, discharge_end_hour=0)
        bank = resolve_storage(spec, btr, load=None, battery_file="Battery.BTR")
        self.assertEqual((bank.series_count, bank.parallel_count, bank.nominal_energy_kwh), (2, 1, 20.48))
        self.assertEqual((bank.max_charge_kw, bank.discharging_power_kw), (5.12, 10.24))
        self.assertEqual((bank.charging_pv_fraction, bank.discharging_strategy), (.5, "MinMaxHour"))
        with self.assertRaisesRegex(ValueError, "conflicting export_limit_kw and storage.grid_limit_kw"):
            resolve_storage(replace(spec, grid_limit_kw=5), btr, load=None, battery_file="Battery.BTR", export_limit_kw=0)
        with self.assertRaisesRegex(ValueError, "ceiling"):
            resolve_storage(replace(spec, max_charge_kw=6), btr, load=None, battery_file="Battery.BTR")
        with self.assertRaisesRegex(ValueError, "8760h"):
            resolve_storage(domain.StorageSpec(energy_kwh=50), btr, load=None, battery_file="Battery.BTR")
        with self.assertRaisesRegex(ValueError, "PeakShaving"):
            resolve_storage(replace(spec, strategy="peak_shaving"), btr, battery_file="Battery.BTR",
                            load=domain.LoadSeries("a" * 64, (0,), 3600, (1.,)))

    def test_weak_grid_outages_are_preflighted_and_resolved(self):
        fields = dict(VNomCell="3.2", NCellSerie="16", NBlockParall="2", CapaRef="100",
                      IMaxCharge="25", IMaxDischarge="100")
        btr = domain.NativeComponentSnapshot("BTR", "a" * 64,
            tuple(domain.NativeField((), key, raw) for key, raw in fields.items()), "Bank")
        load = domain.LoadSeries("b" * 64, tuple(range(0, 8760 * 3600, 3600)), 3600, (1.,) * 8760)
        with self.assertRaisesRegex(ValueError, "non-empty storage.unavailability_periods"):
            resolve_storage(domain.StorageSpec(strategy="weak_grid", energy_kwh=20), btr,
                            load=load, battery_file="Battery.BTR")
        periods = [{"start_hour": 2, "duration_hours": 14}, {"date_beg": "02-01 03:00", "duration_hours": 4.0}]
        spec = _storage({"strategy": "weak_grid", "energy_kwh": 20, "unavailability_periods": periods}, ())
        self.assertEqual(spec.unavailability_periods, (domain.GridOutage(2, 14), domain.GridOutage(747, 4)))
        bank = resolve_storage(spec, btr, load=load, battery_file="Battery.BTR")
        self.assertEqual(bank.unavailability_periods, spec.unavailability_periods)
        with self.assertRaisesRegex(ValueError, "at least 18 outage hours"):
            resolve_storage(domain.StorageSpec(strategy="weak_grid", energy_kwh=20,
                                               unavailability_periods=(domain.GridOutage(2, 4),)),
                            btr, load=load, battery_file="Battery.BTR")
        with self.assertRaisesRegex(ValueError, "requires weak_grid"):
            resolve_storage(_storage({"strategy": "self_consumption", "energy_kwh": 20,
                                      "unavailability_periods": periods}, ()), btr,
                            load=load, battery_file="Battery.BTR")

    def test_port_distribution_respects_converter_total_and_fixed_device_count(self):
        self.inverter = inverter_sample("Grid", roof=True)
        wiring = domain.WiringSpec(modules_per_string=12, string_count=5)
        design = replace(self.design, wiring=wiring)
        topology, _ = self.expand(design)
        self.assertEqual(len({s.inverter_id for s in topology.strings}), 2)
        self.assertEqual(len({(s.inverter_id, s.mppt) for s in topology.strings}), 5)
        with self.assertRaisesRegex(ValueError, "capacity 4"):
            self.expand(replace(design, wiring=replace(wiring, inverter_count=1)))

    def test_target_kwp_respects_voltage_window_and_exact_quantity(self):
        design = replace(self.design, wiring=domain.WiringSpec(target_kwp=8.6))
        topology, origins = self.expand(design)
        self.assertEqual(sum(s.module_count for s in topology.strings), 23)
        self.assertTrue(all(7 <= s.module_count <= 23 for s in topology.strings))
        self.assertIn(("wiring.modules_per_string", "system_default"), {(p.parameter, p.kind) for p in origins})
        exact = replace(design, wiring=domain.WiringSpec(), total_quantity=43)
        model, fields = self.plan(exact)
        self.assertEqual(model.spec.intent.module_count, 43)
        self.assertEqual(len(placement(model, fields)), 43)
        with self.assertRaisesRegex(ValueError, "minimum"):
            self.expand(replace(exact, total_quantity=4))

    def test_two_single_tracker_inverters_need_uneven_loading_near_target(self):
        for target, expected in ((91, 91), (94, 94), (133, 132)):
            wiring = domain.WiringSpec(target_kwp=target * 361 / 1000, inverter_count=2)
            topology, _ = self.expand(replace(self.design, wiring=wiring))
            self.assertEqual(sum(s.module_count for s in topology.strings), expected)
            for device in ("INV1", "INV2"):
                lengths = [s.module_count for s in topology.strings if s.inverter_id == device]
                self.assertTrue(1 <= len(lengths) <= 3 and len(set(lengths)) == 1)

    def test_declared_cold_cell_bound_checks_both_pan_curves(self):
        kernel = known_kernel()
        kernel.evaluate_single_diode_matrix_rs.return_value.append((42.5 * 9.4, 42.5, 9.4, 49.25, 9.8))
        panel = self.panel.snapshot
        slope = domain.NativeField(("pvModule",), "muVocSpec", "-135")
        self.panel = self.panel._replace(snapshot=replace(panel, fields=panel.fields + (slope,)))
        wiring = domain.WiringSpec(modules_per_string=22, string_count=1)
        design = replace(self.design, min_cell_c=-15, wiring=wiring)
        with patch.dict("sys.modules", {"pvsyst_auto.native.kernel": kernel}):
            with self.assertRaisesRegex(ValueError, "Voc"):
                self.expand(design)
        with patch.dict("sys.modules", {"pvsyst_auto.native.kernel": known_kernel()}):
            with self.assertRaisesRegex(ValueError, "incomplete single-diode matrix"):
                self.expand(design)

    def test_minimal_geometry_defaults_extra_capacity_and_cited_placement(self):
        topology, _ = self.expand(self.design)
        fields, origins = resolve_fields(self.design, module=self.panel.snapshot, topology=topology)
        field, = fields
        self.assertEqual((field.module_width_m, field.module_length_m, field.wiring_loss, field.mismatch),
                         (1, 1.8, 0.015, 0.02))
        self.assertGreater(field.pitch_m, 1.8 * math.cos(math.radians(15)))
        defaults = {item.parameter for item in origins if item.kind == "system_default"}
        self.assertTrue({"geometry.azimuth_deg", "geometry.pitch_m", "grid.export_limit_kw",
                         "wiring_loss", "mismatch"} <= defaults)
        facts = {item.parameter: item.source for item in origins if item.kind == "document_fact"}
        self.assertEqual(facts["geometry.module_width_m"], "PAN.LargApp")
        self.assertEqual(facts["geometry.module_length_m"], "PAN.LongApp")
        model, result = self.plan(self.design)
        self.assertEqual(result, fields)
        self.assertEqual(len(placement(model, field)), 3)
        for width, depth, columns in ((13, 14, 12), (8, 11, 4)):
            plane = replace(self.plane, width_m=width, depth_m=depth)
            sized, _ = resolve_fields(replace(self.design, geometry=(plane,)), module=self.panel.snapshot,
                                      topology=topology)
            self.assertEqual(sized[0].columns, columns)
        self.assertIn("WindVel", model.required_observations)
        self.assertEqual(model, domain.decode_record(domain.encode_record(model)))
        self.assertFalse(evidence_holds(model.spec.ledger, self.design.scope).holds)
        with self.assertRaisesRegex(ValueError, "survey changed"):
            placement(model, replace(field, pitch_m=3))

    def test_ground_and_roof_capacity_errors_include_maximum_and_target(self):
        for family in ("fixed_ground", "ci_roof"):
            for size, maximum in ((2, 12), (1, 0)):
                plane = replace(self.plane, depth_m=size)
                with self.subTest(family=family, size=size), self.assertRaisesRegex(
                        ValueError, f"maximum {maximum} modules, target 36"):
                    self.plan(replace(self.design, family=family, geometry=(plane,)))

    def test_raised_roof_origins_and_structural_note_are_nonblocking(self):
        plane = replace(self.plane, origin_m=(24, 6), elevation_m=9, pitch_m=4, azimuth_deg=90)
        model, fields = self.plan(replace(self.design, family="ci_roof", geometry=(plane,), wiring_loss=0))
        self.assertFalse(model.holds.holds)
        self.assertTrue(any("structural" in f.detail for f in model.findings if f.status == "review"))
        self.assertEqual(model.losses[0].fraction, 0)
        self.assertAlmostEqual(placement(model, fields)[1][0], -28)
        # Flush ci_roof rows move uphill into native -Y with 0.02 m gap and rising Z (coplanar, no sawtooth).
        flush_plane = replace(self.plane, width_m=15, depth_m=20, tilt_deg=10, azimuth_deg=0, pitch_m=None)
        f_model, f_fields = self.plan(replace(self.design, family="ci_roof", geometry=(flush_plane,)))
        pts = placement(f_model, f_fields)
        self.assertLess(pts[1][1], pts[0][1])
        self.assertAlmostEqual(pts[0][1] - pts[1][1], (1.8 + 0.02) * math.cos(math.radians(10)), places=4)
        self.assertAlmostEqual(pts[1][2] - pts[0][2], (1.8 + 0.02) * math.sin(math.radians(10)), places=4)

    def test_dxf_rings_are_local_to_the_referenced_file(self):
        def drawing(name, width):
            body = ("0 SECTION 2 HEADER 9 $INSUNITS 70 6 0 ENDSEC 0 SECTION 2 ENTITIES 0 LWPOLYLINE "
                    f"8 Deck 90 4 70 1 10 0 20 0 10 {width} 20 0 10 {width} 20 12 10 0 20 12 0 ENDSEC 0 EOF")
            return Document(name, "source", "A", ("\n".join(body.split()) + "\n").encode())

        docs = (drawing("屋面.dxf", 12), drawing("Other.dxf", 3))
        design = replace(self.design, family="ci_roof")
        self.plan(design, docs)
        plane = domain.GeometrySpec(tilt_deg=10, source_file="屋面.dxf", layer="Deck")
        model, _ = self.plan(replace(design, geometry=(plane,)), docs)
        self.assertTrue(model.feasible)
        hole = ((0, 0), (3, 0), (3, 12), (0, 12))
        with self.assertRaisesRegex(ValueError, "share one drawing"):
            self.plan(replace(design, geometry=(replace(plane, exclusions=(hole,)),)), docs)

    def test_export_setpoint_cannot_exceed_declared_connection_capacity(self):
        with self.assertRaisesRegex(ValueError, "export_limit_kw exceeds approved_capacity_kw"):
            self.plan(replace(self.design, approved_capacity_kw=20, export_limit_kw=20.1))

    def test_installed_register_preserved_and_capacity_checked(self):
        doc = Document("register.csv", "installed", "A",
                       b"string,plane,module,count,inverter,mppt\nS1,plane-1,Mono,12,K1,1")
        design = replace(self.design, purpose="as_built", wiring=domain.WiringSpec(), approved_capacity_kw=20)
        model, _ = self.plan(design, (doc,))
        self.assertIsInstance(model.spec.wiring, domain.InstalledWiring)
        self.assertEqual(model.spec.wiring.topology.strings[0].inverter_id, "K1")
        with self.assertRaisesRegex(ValueError, "20 kW.*19 kW"):
            self.plan(replace(design, approved_capacity_kw=19), (doc,))

    def test_landscape_flush_roof_and_sloping_parapet(self):
        g = replace(self.plane, module_rows=2, table_columns=6, elevation_m=8, origin_m=(3, 4))
        mount = domain.PlaneMount(g.plane_id, "landscape", .02, .05, "flush", .8)
        features = domain.DesignFeatures((mount,), (), None, None, (), domain.PhysicalLossSpec())
        design = domain.DetailedDesignSpec("site", "ci_roof", geometry=(g,), wiring=self.design.wiring,
                                           features=features)
        register = self.prepare(replace(self.design, family="ci_roof", geometry=(g,))).ledger
        model, fields = solve(design, ledger=register, components=(self.panel.snapshot, self.inverter.snapshot),
                              topology=self.expand(design)[0], weather_digest="d" * 64, mapped_wind=False)
        plant = model.spec.intent.plant
        table = plant.tables[0]
        self.assertEqual((table.width_m, table.depth_m, len(plant.obstacles)), (10.9, 2.05, 4))
        self.assertEqual(placement(model, fields)[0], (-3, -4, 8))
        # Side-by-side multi-table spacing_x_m=0 adds 0.02 m inter-table clearance to prevent PVsyst penetration.
        g2 = replace(self.plane, width_m=20, depth_m=10, module_rows=2, table_columns=6, tilt_deg=10)
        m2 = domain.PlaneMount(g2.plane_id, "portrait", 0, 0, "flush")
        d2 = domain.DetailedDesignSpec("site", "ci_roof", geometry=(g2,), wiring=self.design.wiring,
                                       features=domain.DesignFeatures((m2,), (), None, None, (), domain.PhysicalLossSpec()))
        r2 = self.prepare(replace(self.design, family="ci_roof", geometry=(g2,))).ledger
        mod2, fld2 = solve(d2, ledger=r2, components=(self.panel.snapshot, self.inverter.snapshot),
                           topology=self.expand(d2)[0], weather_digest="d" * 64, mapped_wind=False)
        pts2 = placement(mod2, fld2)
        self.assertAlmostEqual(abs(pts2[1][0] - pts2[0][0]), 6 * 1.0 + 0.02, places=4)
        self.assertAlmostEqual(max(z for o in plant.obstacles for _, _, z in o.vertices_m),
                               8.8 + 14 * math.tan(math.radians(15)))

    def test_bifacial_tracker_chord_and_dome_pair(self):
        g = replace(self.plane, pitch_m=6, table_columns=6, module_rows=2)
        track = domain.TrackingSpec(central_gap_m=.2)
        mount = domain.PlaneMount(g.plane_id, "portrait", 0, 0, "tracking", tracking=track)
        rear = domain.BifacialSpec(True, None, 0, .05, .1, None)
        features = domain.DesignFeatures((mount,), (), None, rear, (), domain.PhysicalLossSpec())
        design = domain.DetailedDesignSpec("site", "fixed_ground", geometry=(g,), wiring=domain.WiringSpec(12, None, 2),
                                           features=features)
        pan = self.panel.snapshot
        extra = tuple(domain.NativeField(("pvModule",), k, v) for k, v in
                      (("Flags", "$00800000"), ("BifacialityFactor", ".8")))
        parts = replace(pan, fields=pan.fields + extra), inverter_sample("Grid", roof=True).snapshot
        wires, _ = expand_wiring(design, components=parts)
        fields, _ = resolve_fields(design, topology=wires, components=parts)
        plant = resolve_scene(design, fields, wires, parts, ledger=None)
        self.assertAlmostEqual(plant.tables[0].depth_m, 3.8)
        self.assertEqual((plant.bifacial[0].model, plant.bifacial[0].ground_albedo), ("Trackers2D", 0))
        with self.assertRaisesRegex(ValueError, "chord"):
            resolve_fields(replace(design, geometry=(replace(g, pitch_m=3.7),)), topology=wires, components=parts)
        dome = replace(mount, mounting="dome", tracking=None, dome=domain.DomeSpec(.1))
        design = replace(design, features=replace(features, mounts=(dome,), bifacial=None))
        wires, _ = expand_wiring(design, components=parts)
        fields, _ = resolve_fields(design, topology=wires, components=parts)
        pair = resolve_scene(design, fields, wires, parts, ledger=None).tables
        self.assertEqual([t.orientation_id for t in pair], [1, 2])
        origins = [tuple(round(x, 6) for x in t.origin_m) for t in (plant.tables[0], *pair)]
        self.assertEqual(origins, [(-1.9, -6, 2.5), (-3, 0, 0), (-3, 0, 0)])
        self.assertEqual({s.mppt for s in wires.strings}, {1, 2})

        mixed = replace(dome, dome=domain.DomeSpec(wiring="mixed"))
        design = replace(design, features=replace(features, mounts=(mixed,), bifacial=None),
                         wiring=replace(design.wiring, inverter_count=2))
        self.assertEqual(len({s.inverter_id for s in self.expand(design)[0].strings}), 2)
