"""Direct physical design, from minimal typed inputs through placement."""

from collections import Counter
from dataclasses import replace
import math
from unittest.mock import patch

from pvsyst_auto import domain
from pvsyst_auto.intake import Document
from pvsyst_auto.modeling import evidence_holds, expand_wiring, placement, resolve_fields, solve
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
        self.assertAlmostEqual(placement(model, fields)[1][0], 28)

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
