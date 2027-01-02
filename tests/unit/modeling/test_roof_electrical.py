"""Source checks use known kernel responses; the compiled lane exercises the same cases."""

from dataclasses import replace
import math
import sys
from unittest.mock import Mock, patch

from pvsyst_auto import domain
from pvsyst_auto.modeling import expand_wiring, resolve_fields, solve, validate_electrical
from pvsyst_auto.modeling.project import Field, _local_tables
from pvsyst_auto.modeling.roof import RoofOptions, cluster_roof_orientations, plan_roof_layout
from pvsyst_auto.native.codecs import decode_component
from tests.support.electrical import KernelCase, known_kernel, roof_grid
from tests.support.plant import inverter_sample, panel_sample


DECK = domain.Plane("deck", 10, 0, 48, "survey")
ANNEX = domain.Plane("annex", 15, 90, 24, "annex-survey")
CLEAR = domain.HoldSet(())
INVERTERS = (domain.Inverter("unit", "Inverter", 2),)
OPTIONS = RoofOptions(1, 2, 0, 0, 0, 0, 8, "flush")
BOUNDARY = ((0, 0), (6, 0), (6, 4), (0, 4))


def topology(*, count=12, parallel=2, name="installed"):
    strings = tuple(domain.StringAssignment(f"S{index}", "deck", "Module", count, "unit", 1)
                    for index in range(parallel))
    return domain.Topology(name, strings)


def ledger(circuits, *, purpose="as_built", revision="A", planes=(DECK,), extra=()):
    rows = [
        ("site", "site", "plant", "project", "campus", "declared"),
        ("total", "total_quantity", sum(item.module_count for item in circuits.strings),
         "project", "campus", "declared"),
        ("pan", "equipment", "Module", "module", "Module", "declared"),
        ("ond", "equipment", "Inverter", "inverter", "Inverter", "declared"),
        ("wires", "installed_wiring", circuits.topology_id, "project", "campus", "installed"),
    ]
    rows.extend((model, "equipment", model, kind, model, "declared") for kind, model in extra)
    for plane in planes:
        if isinstance(plane, domain.GeometrySpec):
            key, survey = plane.plane_id, domain.canonical_bytes(plane).decode()
        else:
            key, survey = plane.geometry_fact_id, f"tilt={plane.tilt_deg}"
        rows.append((key, "geometry", survey, "plane", plane.plane_id, "declared"))
    facts = tuple(domain.CandidateFact(
        key, f"line:{index}", "register", revision, field, str(value), value,
        domain.FIELD_SPECS[field].unit, field, condition, subject, scope,
    ) for index, (key, field, value, scope, subject, condition) in enumerate(rows))
    source = domain.Source("register", revision, domain.fingerprint("synthetic", facts), "e" * 64)
    return domain.EvidenceLedger((source,), facts, purpose, "campus", tuple(item.fact_id for item in facts), CLEAR)


def project(circuits, planes=(DECK,)):
    register = ledger(circuits, planes=planes)
    quantity = register.cite("total", "total_quantity").normalized
    intent = domain.PhysicalIntent("plant", "site", "c" * 64, quantity, "total", False)
    equipment = (domain.Equipment("module", "Module", "a" * 64, "pan"),
                 domain.Equipment("inverter", "Inverter", "b" * 64, "ond"))
    return domain.ProjectSpec(register, "ci_roof", intent, planes, equipment,
                              domain.InstalledWiring(circuits, ("wires",)), None, CLEAR)


def components():
    ratings = dict(Technol="mtSiMono", GRef=1000, TRef=25, Voc=45, Vmp=38, ISC=10, Imp=9.5,
                   NCelS=60, RSerie=0.2, RShunt=500, Rp_0=2000, Rp_Exp=5.5, MuISC=5,
                   muGamma=-0.0004, PNom=361, VMaxIEC=1500)
    fields = tuple(domain.NativeField(("pvModule",), key, str(value)) for key, value in ratings.items())
    pan = domain.NativeComponentSnapshot("PAN", "a" * 64, fields, "Module",
                                         operating_current_a=9.5, short_circuit_current_a=10)
    converter = dict(VMppMin=200, VMPPMax=800, VAbsMax=1000, IDCMax=42)
    fields = tuple(domain.NativeField(("pvGInverter", "Converter"), key, str(value))
                   for key, value in converter.items())
    ond = domain.NativeComponentSnapshot("OND", "b" * 64, fields, "Inverter", 2, 2, 20, 25)
    return pan, ond


class LayoutTests(KernelCase):
    def test_projected_translated_pitch_and_azimuth(self):
        plane = replace(DECK, module_capacity=1, tilt_deg=30, azimuth_deg=90)
        shape = ((100, 50), (100, 47), (105, 47), (105, 50))
        quad, = plan_roof_layout(shape, (), plane=plane, options=OPTIONS)
        self.assertAlmostEqual(math.dist(quad[0], quad[1]), 1)
        self.assertAlmostEqual(math.dist(quad[0], quad[3]), 2)
        self.assertAlmostEqual(quad[0][0], 100)
        self.assertAlmostEqual(quad[1][1], 49)
        self.assertAlmostEqual(quad[3][0], 100 + math.sqrt(3))
        self.assertAlmostEqual(quad[3][2], 9)
        with self.assertRaisesRegex(ValueError, "high edge"):
            plan_roof_layout(shape, (), plane=plane, options=replace(OPTIONS, max_high_edge_m=8.99))

    def test_cluster_sections_by_orientation(self):
        planes = (replace(DECK, module_capacity=1), replace(DECK, plane_id="next", module_capacity=1),
                  replace(ANNEX, module_capacity=1))
        shapes = (BOUNDARY, BOUNDARY, tuple((y, -x) for x, y in BOUNDARY))
        layouts = tuple((p, plan_roof_layout(ring, (), plane=p, options=OPTIONS))
                        for p, ring in zip(planes, shapes, strict=True))
        self.assertEqual(cluster_roof_orientations(layouts, tolerance_deg=0.1), (("annex",), ("deck", "next")))

    def test_clustering_rejects_reused_or_malformed_geometry(self):
        plane = replace(DECK, module_capacity=1)
        quad, = plan_roof_layout(BOUNDARY, (), plane=plane, options=OPTIONS)
        for wrong in (replace(plane, tilt_deg=plane.tilt_deg + 2), replace(plane, azimuth_deg=-90)):
            with self.subTest(plane=wrong), self.assertRaisesRegex(ValueError, "orientation"):
                cluster_roof_orientations(((wrong, (quad,)),), tolerance_deg=5)
        for invalid in (quad[:3], (quad[0],) * 4, (*quad[:2], quad[0], quad[3]), (*quad[:3], (1, 2, math.inf))):
            with self.subTest(quad=invalid), self.assertRaises(ValueError):
                cluster_roof_orientations(((plane, (invalid,)),), tolerance_deg=0.5)

    def test_flush_and_raised_second_row_have_different_elevations(self):
        plane = replace(DECK, tilt_deg=30, module_capacity=2)
        shape = ((10, 20), (11, 20), (11, 25), (10, 25))
        for mounting, pitch, elevation in (("flush", 2.5 * math.cos(math.pi / 6), 9.25),
                                           ("raised", math.sqrt(3) + 0.5, 8)):
            options = replace(OPTIONS, mounting=mounting, row_spacing_m=0.5)
            if hasattr(self, "fixture"):
                self.fixture.pack_roof_grid_rs.return_value = [(0, 0, 1, 1, 1), (0, pitch, 1, 1, 1)]
            first, second = plan_roof_layout(shape, (), plane=plane, options=options)
            self.assertAlmostEqual(second[0][1] - first[0][1], pitch)
            self.assertAlmostEqual(second[0][2], elevation)
            self.assertAlmostEqual(second[2][2], elevation + 1)

    def test_flush_exact_depth_keeps_horizontal_clearance(self):
        if hasattr(self, "fixture"):
            self.fixture.pack_roof_grid_rs = roof_grid
        g = domain.GeometrySpec("deck", 2, 4, table_columns=1)
        field = Field("ci_roof", 0, 0, 2, 4, 8, 2, 1, 2, 1, 1, 0, 0)
        plane = replace(DECK, tilt_deg=0, module_capacity=2)
        wide = replace(field, width_m=2.02, depth_m=2)
        self.assertEqual(_local_tables(plane, wide, replace(g, width_m=2.02, depth_m=2)), ((0, 0, 8), (1.02, 0, 8)))
        with self.assertRaisesRegex(ValueError, "maximum 1 modules, target 2 modules"):
            _local_tables(plane, field, g)
        mount = domain.PlaneMount("deck", "portrait", 0, 0, "flush")
        features = domain.DesignFeatures((mount,), (), None, None, (), domain.PhysicalLossSpec())
        design = domain.DetailedDesignSpec("site", "ci_roof", geometry=(g,), features=features)
        (resolved,), _ = resolve_fields(design, module=panel_sample("Module", "1", "2").snapshot,
                                        topology=topology(count=2, parallel=1))
        self.assertAlmostEqual(resolved.pitch_m, 2.02)

    def test_cutout_crossing_a_boundary_and_clearance(self):
        plane = replace(DECK, tilt_deg=0)
        hole = ((2.2, -1), (2.8, -1), (2.8, 1), (2.2, 1))
        options = replace(OPTIONS, cutout_clearance_m=0.25)
        expected = {(0, 0), (4, 0), (5, 0)} | {(column, 2) for column in range(6)}
        if hasattr(self, "fixture"):
            expanded = [(1.95, -1.25), (3.05, -1.25), (3.05, 1.25), (1.95, 1.25)]
            self.fixture.offset_polygon_2d_rs.return_value = expanded
            self.fixture.clip_polygon_2d_rs.return_value = ([expanded], 1.375)
            self.fixture.pack_roof_grid_rs.return_value = [(*point, 1, 1, 1) for point in sorted(expected)]
        quads = plan_roof_layout(BOUNDARY, (hole,), plane=plane, options=options)
        self.assertEqual({quad[0][:2] for quad in quads}, expected)

    def test_cutout_uses_clearance_before_clipping_and_capacity(self):
        hole = ((2, 1), (3, 1), (3, 3), (2, 3))
        expanded = [[1.5, 0.5], [3.5, 0.5], [3.5, 3.5], [1.5, 3.5]]
        kernel = known_kernel()
        kernel.offset_polygon_2d_rs = Mock(return_value=expanded)
        kernel.clip_polygon_2d_rs = Mock(return_value=([expanded], 6))
        with patch.dict(sys.modules, {"pvsyst_auto.native.kernel": kernel}):
            plan_roof_layout(BOUNDARY, (hole,), plane=DECK, options=replace(OPTIONS, cutout_clearance_m=0.5))
        kernel.offset_polygon_2d_rs.assert_called_once_with(hole, 0.5)
        kernel.clip_polygon_2d_rs.assert_called_once_with(BOUNDARY, expanded, "intersection")
        args = kernel.pack_roof_grid_rs.call_args.args
        self.assertEqual(args[1], (tuple(map(tuple, expanded)),))
        self.assertEqual(args[-3:], (False, 1, DECK.module_capacity))

    def test_invalid_geometry_and_unplaceable_planes_fail_closed(self):
        for polygon in ((), ((0, 0), (1, 1), (2, 2)), ((0, 0), (0, 2), (math.nan, 3)),
                        ((0, 0), (1, 2), (0, 0), (1, 3))):
            with self.subTest(polygon=polygon), self.assertRaises(ValueError):
                plan_roof_layout(polygon, (), plane=DECK, options=OPTIONS)
        with self.assertRaisesRegex(ValueError, "vertical"):
            plan_roof_layout(BOUNDARY, (), plane=replace(DECK, tilt_deg=90), options=OPTIONS)
        kernel = known_kernel()
        kernel.pack_roof_grid_rs.return_value = []
        with patch.dict(sys.modules, {"pvsyst_auto.native.kernel": kernel}), self.assertRaisesRegex(ValueError, "fit"):
            plan_roof_layout(BOUNDARY, (), plane=DECK, options=OPTIONS)

    def test_partial_roof_overlap_is_not_extra_capacity(self):
        kernel = known_kernel()
        kernel.pack_roof_grid_rs.return_value = [(0, 0, 1, 1, 1), (0.9, 0, 1, 1, 1)]
        with patch.dict(sys.modules, {"pvsyst_auto.native.kernel": kernel}), self.assertRaisesRegex(ValueError, "overlap"):
            plan_roof_layout(BOUNDARY, (), plane=DECK, options=OPTIONS)

    def test_invalid_roof_options(self):
        for key, value in (("module_width_m", 0), ("row_spacing_m", -1), ("setback_m", math.inf),
                           ("cutout_clearance_m", True), ("mounting", "unselected")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                replace(OPTIONS, **{key: value})


class ElectricalTests(KernelCase):
    def setUp(self):
        super().setUp()
        self.pan, self.ond = components()
        self.spec = project(topology())

    def certified(self, design, **values):
        ledger = design.ledger
        facts = []
        for field, value in values.items():
            spec = domain.FIELD_SPECS[field]
            scope = "mppt" if "mppt" in spec.scopes else spec.scopes[0]
            model = "Module" if scope == "module" else "Inverter"
            facts.append(domain.CandidateFact("cert-" + field, f"line:{len(facts) + 1}", "register", "A", field,
                                              str(value), value, spec.unit, model, spec.conditions[0], "campus", scope))
        ledger = replace(ledger, facts=ledger.facts + tuple(facts),
                         resolved_ids=ledger.resolved_ids + tuple(item.fact_id for item in facts))
        return replace(design, ledger=ledger)

    def test_certificate_in_subject_and_column_merge_before_current_order_check(self):
        spec = self.certified(self.spec, short_circuit_current=19, operating_current=19.5)
        facts = tuple(replace(f, applicability="Inverter", model_column=f.field)
                      if f.field == "short_circuit_current" else f for f in spec.ledger.facts)
        spec = replace(spec, ledger=replace(spec.ledger, facts=facts))
        with self.assertRaisesRegex(ValueError, "merged short-circuit"):
            validate_electrical(spec, INVERTERS, components=components())

    def test_converter_total_samples_union_of_disjoint_module_temperatures(self):
        first, second = topology().strings
        circuits = domain.Topology("mixed", (first, replace(second, module_model="Other", mppt=2)))
        spec = self.certified(project(circuits), cell_min_temperature=0)
        ledger = spec.ledger
        other = replace(ledger.cite("pan", "equipment"), fact_id="other", normalized="Other", applicability="Other")
        hot = replace(ledger.cite("cert-cell_min_temperature", "cell_min_temperature"), fact_id="hot",
                      field="cell_max_temperature", normalized=70, model_column="Other")
        ledger = replace(ledger, facts=ledger.facts + (other, hot), resolved_ids=ledger.resolved_ids + ("other", "hot"))
        extra = replace(spec.equipment[0], model="Other", fact_id="other", sha256="d" * 64)
        spec = replace(spec, ledger=ledger, equipment=(*spec.equipment, extra))
        fields = tuple(replace(f, raw="19.1") if f.key == "IDCMax" else f for f in self.ond.fields)
        parts = (self.pan, replace(self.pan, model="Other", sha256=extra.sha256), replace(self.ond, fields=fields))
        results = validate_electrical(spec, INVERTERS, components=parts)
        failure, = [f for f in results if f.status == "hard_infeasible"]
        self.assertIn("70 degC", failure.detail)
        self.assertIn("converter total", failure.detail)
        self.assertTrue({"hot", "cert-cell_min_temperature"} <= set(failure.evidence_ids))

    def test_per_terminal_and_concurrent_limits_are_not_interchangeable(self):
        for terminal, tracker, excluded in ((11, 22, False), (9, 22, True), (11, 18, True)):
            with self.subTest(terminal=terminal, tracker=tracker):
                spec = self.certified(self.spec, terminal_current=terminal, operating_current=tracker)
                results = validate_electrical(spec, INVERTERS, components=components())
                failures = [item for item in results if item.status == "hard_infeasible"]
                self.assertEqual(bool(failures), excluded)
                for finding in failures:
                    self.assertIn("cert-terminal_current", finding.evidence_ids)
                    self.assertIn("cert-operating_current", finding.evidence_ids)
                    self.assertEqual("terminal" in finding.detail, terminal == 9)

    def test_declared_temperature_endpoints_change_reference_review_to_cited_exclusion(self):
        design = project(topology(count=21))
        spec = self.certified(design, cell_min_temperature=0, cell_max_temperature=70,
                              terminal_short_circuit=10.1, absolute_voltage=990)
        results = validate_electrical(spec, INVERTERS, components=components())
        rejected = [item for item in results if item.status == "hard_infeasible"]
        self.assertTrue(any("Voc" in item.detail and "990 V" in item.detail for item in rejected))
        self.assertTrue(any("terminal short-circuit" in item.detail for item in rejected))
        self.assertTrue(all("cert-cell_min_temperature" in item.evidence_ids for item in rejected))

    def test_single_design_temperature_checks_declared_endpoint_and_reports_missing_bound(self):
        for field, temperature, missing, point in (
            ("cell_min_temperature", 5, "maximum", (40.2, 9.44, 47.1, 9.9)),
            ("cell_max_temperature", 65, "minimum", (33.4, 9.58, 40.6, 10.2)),
        ):
            with self.subTest(field=field):
                kernel = known_kernel()
                matrix = kernel.evaluate_single_diode_matrix_rs
                voltage, current, voc, isc = point
                matrix.return_value.append((voltage * current, voltage, current, voc, isc))
                spec = self.certified(self.spec, **{field: temperature})
                with patch.dict(sys.modules, {"pvsyst_auto.native.kernel": kernel}):
                    results = validate_electrical(spec, INVERTERS, components=components())
                self.assertEqual(matrix.call_args.args[8][-1], (1000, temperature))
                self.assertFalse(any(item.status == "hard_infeasible" for item in results))
                review, = [item for item in results if "missing design cell temperature" in item.detail]
                self.assertEqual(review.status, "review")
                self.assertIn("cert-" + field, review.evidence_ids)
                self.assertTrue(review.detail.endswith("Module " + missing))

    def test_reversed_design_temperatures_or_contradictory_rating_is_not_a_design_exclusion(self):
        for values in ({"cell_min_temperature": 39, "cell_max_temperature": 10},
                       {"mppt_count": 1}, {"open_circuit_voltage": 53}):
            with self.subTest(values=values), self.assertRaisesRegex(ValueError, "cell temperatures|contradicts"):
                validate_electrical(self.certified(self.spec, **values), INVERTERS, components=components())

    def test_valid_installed_tracker_is_cited_and_unmodified(self):
        before = domain.encode_record(self.spec)
        results = validate_electrical(self.spec, INVERTERS, components=(self.ond, self.pan))
        passed, = [item for item in results if item.status == "pass"]
        self.assertEqual(passed.subject, "unit:MPPT:1")
        self.assertEqual(set(passed.evidence_ids), {"pan", "ond", "survey", "wires"})
        self.assertIn("19.0029 A", passed.detail)
        self.assertIn("20 A", passed.detail)
        self.assertFalse(any(item.status == "hard_infeasible" for item in results))
        self.assertEqual(before, domain.encode_record(self.spec))

    def test_solved_gamma_saturation_and_milliamps_are_bound(self):
        kernel = known_kernel()
        with patch.dict(sys.modules, {"pvsyst_auto.native.kernel": kernel}):
            validate_electrical(self.spec, INVERTERS, components=components())
        kernel.solve_pan_stc_mpp_rs.assert_called_once_with(10, 45, 9.5, 38, 60, 0.2, 500)
        args = kernel.simulate_single_diode_pmp_rs.call_args.args
        self.assertEqual(args[:7], (1000, 25, 45, 10, 60, 1.0497700265, -0.0004))
        self.assertEqual(args[-1], 0.005)
        thermal = 1.0497700265 * 60 * 1.380649e-23 * 298.15 / 1.602176634e-19
        expected = (10.004 - 0.09) / (math.exp(45 / thermal) - math.exp(2 / thermal))
        self.assertAlmostEqual(args[-2] / expected, 1)
        matrix = kernel.evaluate_single_diode_matrix_rs.call_args.args
        self.assertEqual(matrix[5:8], (0.005, -0.0004, 60))
        self.assertEqual(matrix[8][-1], (1000, 70))

    def test_missing_failed_or_nonphysical_fit_cannot_pass(self):
        for name, response in (("solve_pan_stc_mpp_rs", None),
                               ("simulate_single_diode_pmp_rs", (1, 2, 3)),
                               ("evaluate_single_diode_matrix_rs", []),
                               ("evaluate_single_diode_matrix_rs", [(math.nan, 1, 2, 3, 4)] * 6)):
            kernel = known_kernel()
            getattr(kernel, name).return_value = response
            with self.subTest(name=name), patch.dict(sys.modules, {"pvsyst_auto.native.kernel": kernel}):
                with self.assertRaises(ValueError):
                    validate_electrical(self.spec, INVERTERS, components=components())

    def test_tracker_terminal_and_current_limits_are_independent(self):
        cases = (("terminals_per_mppt", 1, "terminal count"),
                 ("operating_current_a", 19, "operating current"),
                 ("short_circuit_current_a", 19.99, "short-circuit current"))
        for key, value, message in cases:
            with self.subTest(key=key):
                ond = replace(self.ond, **{key: value, "operating_current_a": 19.5 if key != "operating_current_a" else value})
                results = validate_electrical(self.spec, INVERTERS, components=(self.pan, ond))
                failed, = [item for item in results if item.status == "hard_infeasible"]
                self.assertIn(message, failed.detail)
                self.assertEqual(failed.subject, "unit:MPPT:1")

    def test_total_input_count_and_per_tracker_sockets_have_distinct_scopes(self):
        root = (domain.NativeField(("pvGInverter",), "NbMPPT", "2"),
                domain.NativeField(("pvGInverter",), "NbInputs", "4"))
        ond = replace(self.ond, fields=(*self.ond.fields, *root))
        results = validate_electrical(self.spec, INVERTERS, components=(self.pan, ond))
        self.assertTrue(any(item.status == "pass" for item in results))
        for total in ("-4", "0", "2", "3", "4.1", "6"):
            bad = replace(ond, fields=(*self.ond.fields, root[0], replace(root[1], raw=total)))
            with self.subTest(total=total), self.assertRaisesRegex(ValueError, "NbInputs"):
                validate_electrical(self.spec, INVERTERS, components=(self.pan, bad))
        for declared in ("0", "1", "3"):
            port = domain.NativeField(("pvGInverter",), "NbInputsMain", declared)
            bad = replace(ond, fields=(*ond.fields, port))
            with self.subTest(declared=declared), self.assertRaisesRegex(ValueError, "NbInputs"):
                validate_electrical(self.spec, INVERTERS, components=(self.pan, bad))

    def test_decoded_eight_tracker_totals_are_checked_against_actual_strings(self):
        inverters = (domain.Inverter("unit", "Inverter", 8),)
        for total in (16, 8, 15, 2):
            root = ["Model=Inverter", "NbMPPT=8", f"NbInputs={total}", "IMaxMain=20", "IscMaxMain=25"]
            converter = ["VMppMin=200", "VMPPMax=800", "VAbsMax=1000", "IDCMax=42"]
            lines = ["PVObject_=pvGInverter", *root, "Converter=TConverter", *converter,
                     "End of TConverter", "End of pvGInverter"]
            if hasattr(self, "fixture"):
                self.fixture.parse_pvobjects_rs = Mock(return_value=[
                    ("", 1, "pvGInverter", len(lines), [], self.native_fields(root, 1)),
                    ("Converter", 7, "TConverter", 12, [], self.native_fields(converter, 7)),
                ])
            ond = decode_component("\n".join(lines).encode(), kind="OND")
            module, inverter = self.spec.equipment
            spec = replace(self.spec, equipment=(module, replace(inverter, sha256=ond.sha256)))
            with self.subTest(total=total):
                self.assertEqual((ond.operating_current_a, ond.short_circuit_current_a), (20, 25))
                if total % 8:
                    self.assertIsNone(ond.terminals_per_mppt)
                    with self.assertRaisesRegex(ValueError, "NbInputs"):
                        validate_electrical(spec, inverters, components=(self.pan, ond))
                else:
                    self.assertEqual(ond.terminals_per_mppt, total // 8)
                    results = validate_electrical(spec, inverters, components=(self.pan, ond))
                    failures = [item.detail for item in results if item.status == "hard_infeasible"]
                    self.assertEqual(failures, [] if total == 16 else ["terminal count exceeded"])

    @staticmethod
    def native_fields(lines, offset):
        return {line.split("=")[0]: [(index, line.split("=")[1])] for index, line in enumerate(lines, offset)}

    def test_secondary_only_unequal_or_invalid_native_ports_are_not_uniform(self):
        for limits in (dict(IscMaxMain=25, IscMaxSec=12), dict(IMaxSec=10),
                       dict(NbInputsMain=1.5), dict(IDCMaxMain=20, IDCMaxSec=18),
                       dict(NbInputsMain=2, NbInputsSec=1), dict(IMaxDCMain=-2)):
            fields = tuple(domain.NativeField((), key, str(value)) for key, value in limits.items())
            ond = replace(self.ond, fields=(*fields, *self.ond.fields))
            with self.subTest(limits=limits), self.assertRaises(ValueError):
                validate_electrical(self.spec, INVERTERS, components=(self.pan, ond))

    def test_symmetric_native_ceilings_cannot_be_increased_by_summary_values(self):
        fields = (domain.NativeField((), "NbInputsMain", "1"), domain.NativeField((), "NbInputsSec", "1"),
                  domain.NativeField(("Converter",), "IMaxMain", "18"),
                  domain.NativeField(("Converter",), "IscMaxMain", "19"))
        native = tuple(replace(field, path=("Converter",)) for field in self.ond.fields)
        ond = replace(self.ond, fields=(*fields, *native))
        results = validate_electrical(self.spec, INVERTERS, components=(self.pan, ond))
        details = [item.detail for item in results if item.status == "hard_infeasible"]
        self.assertEqual(len(details), 3)
        for label in ("terminal count", "operating current", "short-circuit current"):
            self.assertTrue(any(label in detail for detail in details))

    def test_contradictory_aggregate_and_per_port_ratings_fail_closed(self):
        converter = ("pvGInverter", "Converter")
        for key, value in (("IMaxDC", "20"), ("ModeOper", "Fixed"), ("IDCMax", "42")):
            field = domain.NativeField(converter, key, value)
            ond = replace(self.ond, fields=(*self.ond.fields, field))
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate_electrical(self.spec, INVERTERS, components=(self.pan, ond))
        with self.assertRaisesRegex(ValueError, "short-circuit rating"):
            validate_electrical(self.spec, INVERTERS, components=(self.pan, replace(self.ond, short_circuit_current_a=19)))

    def test_undeclared_converter_total_is_not_zero_capacity(self):
        native = tuple(replace(item, raw="0") if item.key == "IDCMax" else item for item in self.ond.fields)
        ond = replace(self.ond, fields=native)
        results = validate_electrical(self.spec, INVERTERS, components=(self.pan, ond))
        self.assertTrue(any(item.status == "review" and "undeclared converter" in item.detail for item in results))
        self.assertFalse(any(item.status == "hard_infeasible" for item in results))

    def test_mixed_orientations_share_current_without_losing_plane_evidence(self):
        first, second = topology().strings
        spec = project(domain.Topology("mixed", (first, replace(second, plane_id="annex"))), (DECK, ANNEX))
        ond = replace(self.ond, operating_current_a=15)
        results = validate_electrical(spec, INVERTERS, components=(self.pan, ond))
        self.assertTrue(any(item.status == "review" and "mixed orientations" in item.detail for item in results))
        failed, = [item for item in results if item.status == "hard_infeasible"]
        self.assertIn("operating current", failed.detail)
        self.assertTrue({"survey", "annex-survey"} <= set(failed.evidence_ids))

    def test_exact_stc_short_circuit_limit_still_requires_hot_point_review(self):
        ond = replace(self.ond, short_circuit_current_a=20)
        results = validate_electrical(self.spec, INVERTERS, components=(self.pan, ond))
        self.assertFalse(any(item.status == "hard_infeasible" for item in results))
        self.assertTrue(any(item.status == "review" and "tracker current" in item.detail for item in results))

    def test_serialized_gamma_is_not_silently_overridden(self):
        field = domain.NativeField(("pvModule",), "Gamma", "1.04977")
        pan = replace(self.pan, fields=(*self.pan.fields, field))
        kernel = known_kernel()
        with patch.dict(sys.modules, {"pvsyst_auto.native.kernel": kernel}):
            validate_electrical(self.spec, INVERTERS, components=(pan, self.ond))
        self.assertEqual(kernel.evaluate_single_diode_matrix_rs.call_args.args[4], 1.04977)
        bad = replace(pan, fields=(*self.pan.fields, replace(field, raw="-1")))
        with self.assertRaisesRegex(ValueError, "Gamma"):
            validate_electrical(self.spec, INVERTERS, components=(bad, self.ond))

    def test_independent_physical_inverters_and_multiple_planes(self):
        strings = topology().strings
        extra = replace(strings[0], string_id="annex", plane_id="annex", mppt=2)
        other = replace(strings[1], string_id="other", inverter_id="second")
        spec = project(domain.Topology("split", (*strings, extra, other)), (DECK, ANNEX))
        physical = (*INVERTERS, replace(INVERTERS[0], inverter_id="second"))
        results = validate_electrical(spec, physical, components=components())
        trackers = {item.subject for item in results if item.status == "pass"}
        self.assertEqual(trackers, {"unit:MPPT:1", "unit:MPPT:2", "second:MPPT:1"})

    def test_converter_total_is_not_a_per_tracker_rating(self):
        first, second = topology().strings
        spec = project(domain.Topology("split", (first, replace(second, mppt=2))))
        fields = tuple(replace(field, raw="18") if field.key == "IDCMax" else field for field in self.ond.fields)
        ond = replace(self.ond, fields=fields, operating_current_a=10, terminals_per_mppt=1)
        results = validate_electrical(spec, INVERTERS, components=(self.pan, ond))
        self.assertEqual(sum(item.status == "pass" for item in results), 2)
        failed, = [item for item in results if item.status == "hard_infeasible"]
        self.assertEqual(failed.subject, "unit")
        self.assertIn("total operating", failed.detail)

    def test_mppt_voltage_window_and_module_ceiling(self):
        for count in (5, 22):
            results = validate_electrical(project(topology(count=count)), INVERTERS, components=components())
            failed, = [item for item in results if item.status == "hard_infeasible"]
            self.assertIn("6..21", failed.detail)
        fields = tuple(replace(item, raw="530") if item.key == "VMaxIEC" else item for item in self.pan.fields)
        results = validate_electrical(self.spec, INVERTERS, components=(replace(self.pan, fields=fields), self.ond))
        self.assertTrue(any(item.status == "hard_infeasible" and "6..11" in item.detail for item in results))

    def test_temperature_reference_is_not_a_site_design_extreme(self):
        results = validate_electrical(project(topology(count=21)), INVERTERS, components=components())
        self.assertTrue(any(item.status == "review" and "matrix voltage" in item.detail for item in results))
        self.assertFalse(any(item.status == "hard_infeasible" for item in results))

    def test_incompatible_parallel_lengths_are_not_averaged(self):
        first, second = topology().strings
        spec = project(domain.Topology("unequal", (first, replace(second, module_count=11))))
        results = validate_electrical(spec, INVERTERS, components=components())
        self.assertTrue(any(item.status == "hard_infeasible" and "parallel" in item.detail for item in results))

    def test_invalid_physical_inventory_or_unwired_plane(self):
        for inventory in ((), INVERTERS * 2, (domain.Inverter("unit", "Inverter", 3),),
                          (domain.Inverter("another", "Inverter", 2),)):
            with self.subTest(inventory=inventory), self.assertRaises(ValueError):
                validate_electrical(self.spec, inventory, components=components())
        string = replace(topology().strings[0], mppt=3)
        with self.assertRaisesRegex(ValueError, "unknown MPPT"):
            validate_electrical(project(domain.Topology("bad", (string,))), INVERTERS, components=components())
        with self.assertRaisesRegex(ValueError, "unassigned plane"):
            validate_electrical(project(topology(), (DECK, ANNEX)), INVERTERS, components=components())
        with self.assertRaisesRegex(ValueError, "capacity"):
            validate_electrical(project(topology(), (replace(DECK, module_capacity=23),)),
                                INVERTERS, components=components())

    def test_missing_tracker_limits_are_not_guessed(self):
        for key in ("mppt_count", "terminals_per_mppt", "operating_current_a", "short_circuit_current_a"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                ond = replace(self.ond, **{key: None})
                validate_electrical(self.spec, INVERTERS, components=(self.pan, ond))

    def test_digest_identity_and_duplicate_guards(self):
        for snapshots in ((self.pan,), (self.pan, self.pan), (self.pan, replace(self.ond, model="not specified")),
                          (self.pan, replace(self.ond, sha256="d" * 64))):
            with self.subTest(count=len(snapshots)), self.assertRaises(ValueError):
                validate_electrical(self.spec, INVERTERS, components=snapshots)

    def test_missing_wrong_owner_duplicate_or_invalid_native_values(self):
        for key, raw in (("RSerie", "nan"), ("NCelS", "60.5"), ("TRef", "20"), ("MuISC", "5 A"),
                         ("Technol", "mtCIS"), ("PNom", "375"), ("Imp", "9.2"), ("RShunt", None)):
            fields = tuple(replace(item, raw=raw) if item.key == key else item
                           for item in self.pan.fields if item.key != key or raw is not None)
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate_electrical(self.spec, INVERTERS, components=(replace(self.pan, fields=fields), self.ond))
        original = self.ond.fields[0]
        for replacement in ((original, original), (replace(original, path=("Commercial",)),)):
            ond = replace(self.ond, fields=(*replacement, *self.ond.fields[1:]))
            with self.assertRaisesRegex(ValueError, "VMppMin"):
                validate_electrical(self.spec, INVERTERS, components=(self.pan, ond))

    def test_two_models_share_a_plane_and_preserve_physical_ports(self):
        parts = (inverter_sample("Grid", roof=True).snapshot, panel_sample("Module").snapshot,
                 panel_sample("Wide", width="1.2").snapshot, inverter_sample("Inverter").snapshot)
        g = domain.GeometrySpec("deck", 30, 4, table_columns=12)
        mount = domain.PlaneMount("deck", "portrait", 0, 0, "flush")
        arrays = tuple(domain.SubarraySpec(k, "deck", domain.ComponentRef("PAN", pan), domain.ComponentRef("OND", ond),
                                           domain.WiringSpec(12, None, 1)) for k, pan, ond in
                       (("A", "Module", "Inverter"), ("B", "Wide", "Grid")))
        features = domain.DesignFeatures((mount,), (), None, None, arrays, domain.PhysicalLossSpec())
        design = domain.DetailedDesignSpec("campus", "ci_roof", geometry=(g,), total_quantity=24, features=features)
        wires, _ = expand_wiring(design, components=parts)
        book = ledger(wires, purpose="design", planes=(g,), extra=(("module", "Wide"), ("inverter", "Grid")))
        model, _ = solve(design, ledger=book, components=parts, topology=wires, weather_digest="b" * 64, mapped_wind=False)
        self.assertEqual({i.inverter_id: i.model for i in model.inverters}, {"A:INV1": "Inverter", "B:INV1": "Grid"})
        self.assertAlmostEqual(model.spec.intent.plant.tables[1].width_m, 14.4)
        with self.assertRaisesRegex(ValueError, "approved_capacity_kw"):
            expand_wiring(replace(design, approved_capacity_kw=39), components=parts)
        together = replace(features, subarrays=(replace(arrays[0], inverter=arrays[1].inverter), arrays[1]))
        shared = tuple(replace(s, inverter_id="same", mppt=i) for s, i in zip(wires.strings, (1, 3)))
        single = replace(design, features=together, approved_capacity_kw=20,
                         wiring=domain.WiringSpec(topology=domain.Topology("dc", shared)))
        self.assertEqual(expand_wiring(single, components=parts)[0].strings, shared)
        clash = domain.Topology("dc", (shared[0], replace(shared[1], mppt=1)))
        with self.assertRaisesRegex(ValueError, "MPPT"):
            expand_wiring(replace(single, wiring=domain.WiringSpec(topology=clash)), components=parts)

    def test_shared_inverter_with_one_bifacial_face(self):
        pan = panel_sample("Module").snapshot
        fields = tuple(domain.NativeField(("pvModule",), k, v) for k, v in
                       (("Flags", "$00800000"), ("BifacialityFactor", ".75")))
        parts = (replace(pan, fields=pan.fields + fields), panel_sample("Wide", width="1.2").snapshot,
                 inverter_sample("Inverter", roof=True).snapshot)
        rear = domain.BifacialSpec(True, .7500000001, None, .05, .1, None)
        planes = (domain.GeometrySpec("deck", 16, 5, 10, -90, origin_m=(0, 0)),
                  domain.GeometrySpec("annex", 16, 5, 10, 90, origin_m=(10, 16)))
        mounts = tuple(domain.PlaneMount(g.plane_id, "portrait", 0, 0, "flush") for g in planes)
        arrays = []
        for i, (g, module) in enumerate(zip(planes, parts[:2]), 1):
            run = domain.StringAssignment(f"S{i}", g.plane_id, module.model, 12, "INV-1", i)
            wiring = domain.WiringSpec(topology=domain.Topology(g.plane_id, (run,)))
            override = replace(rear, enabled=False) if i == 2 else None
            arrays.append(domain.SubarraySpec(f"A{i}", g.plane_id, domain.ComponentRef("PAN", module.model),
                                              domain.ComponentRef("OND", "Inverter"), wiring, bifacial=override))
        features = domain.DesignFeatures(mounts, (), None, rear, tuple(arrays), domain.PhysicalLossSpec())
        design = domain.DetailedDesignSpec("campus", "ci_roof", geometry=planes, features=features)
        wires, _ = expand_wiring(design, components=parts)
        book = ledger(wires, purpose="design", planes=planes, extra=(("module", "Wide"),))
        model, _ = solve(design, ledger=book, components=parts, topology=wires, weather_digest="b" * 64, mapped_wind=False)
        self.assertEqual(model.inverters, (domain.Inverter("INV-1", "Inverter", 3),))
        self.assertEqual([b.orientation_id for b in model.spec.intent.plant.bifacial], [1])
