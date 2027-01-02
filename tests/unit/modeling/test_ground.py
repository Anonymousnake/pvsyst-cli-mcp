"""Fixed-shed geometry and shading, independent of a compiled extension."""

from dataclasses import replace
import math
import sys
import unittest
from unittest.mock import Mock, patch

from pvsyst_auto import domain
from pvsyst_auto.modeling.ground import GroundOptions, plan_ground_layout
from pvsyst_auto.modeling.project import _field, _local_tables
from pvsyst_auto.modeling.scene import _positions, rack_sizes
from pvsyst_auto.modeling.shading import annual_shading, directional_shading
from pvsyst_auto.modeling.wiring import Circuit
from tests.support.electrical import SurveyCase
from tests.support.plant import panel_sample


class GroundLayoutTests(unittest.TestCase):
    parcel = ((0, 0), (8, 0), (8, 7), (0, 7))
    cutout = ((3, 0), (5, 0), (5, 7), (3, 7))
    options = GroundOptions(30, 0, 3, 1, 2, 1, 0.5, setback_m=1)

    def test_closed_polygon_exclusions_projection_rise_and_corner_frame(self):
        kernel = Mock()
        front = 1 + math.sqrt(3)
        kernel.plan_ground_polygon_layout_rs.return_value = [(1, 1, 2, 2, 2, front)]
        corners = [(1, front, 0.5), (3, front, 0.5), (3, 1, 1.5), (1, 1, 1.5)]
        kernel.batch_table_corners_3d_rs.return_value = [corners]
        with patch.dict(sys.modules, {"pvsyst_auto.native.kernel": kernel}):
            tables = plan_ground_layout((*self.parcel, self.parcel[0]), (self.cutout,), options=self.options)
        self.assertEqual(tables, (tuple(corners),))
        args = kernel.plan_ground_polygon_layout_rs.call_args.args
        self.assertEqual(args[:7], (self.parcel, (self.cutout,), 0, 3, 1, 0, 1))
        self.assertAlmostEqual(args[7], math.sqrt(3))
        self.assertAlmostEqual(args[9], 1.0)
        kernel.batch_table_corners_3d_rs.assert_called_once_with(((0, 2, front, 0.5, 2, 2, 30, 0, 0, 0, 0, False),))

    def test_landscape_rows_gaps_slope_and_column_limit(self):
        options = replace(self.options, module_orientation="landscape", module_rows=2, spacing_y_m=0.1,
                          spacing_x_m=0.02, base_slope_deg=-10, max_table_columns=2)
        self.assertAlmostEqual(options.shed_depth_m, 2.1)
        self.assertEqual(options.cell_width_m, 2)
        self.assertAlmostEqual(options.projected_depth_m, 2.1 * math.cos(math.radians(30)))
        kernel = Mock()
        kernel.plan_ground_polygon_layout_rs.return_value = [(1, 1, 3, 6.04, 4, 3)]
        with patch.dict(sys.modules, {"pvsyst_auto.native.kernel": kernel}), self.assertRaisesRegex(ValueError, "column"):
            plan_ground_layout(self.parcel, (), options=options)
        self.assertEqual(kernel.plan_ground_polygon_layout_rs.call_args.args[-1], 2)

    def test_nonphysical_options_rejected_before_dispatch(self):
        for changes in ({"pitch_m": 1.7}, {"module_width_m": -1}, {"module_rows": True}, {"module_rows": 0},
                        {"max_table_columns": 0}, {"max_table_columns": True}, {"spacing_x_m": -1},
                        {"spacing_y_m": -1}, {"ground_clearance_m": -0.1}, {"setback_m": -0.1},
                        {"tilt_deg": 90}, {"azimuth_deg": 200}, {"base_slope_deg": 46},
                        {"module_length_m": math.inf}, {"pitch_m": math.nan}, {"module_orientation": "either"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                replace(self.options, **changes)

    def test_invalid_boundary_and_exclusions(self):
        for polygon in ((), ((0, 0), (1, 0), (2, 0)), ((0, 0), (1, 1), (2, 0), (0, 0), (0, 3)),
                        ((0, 0), (6, 4), (0, 4), (4, 0)), ((0, 0), (math.nan, 1), (1, 0)),
                        ((0, 0), (2, 0), (1, 0), (1, 1)), ((0, 0), (0, 1), (True, 0))):
            with self.subTest(polygon=polygon):
                with self.assertRaises(ValueError):
                    plan_ground_layout(polygon, (), options=self.options)
                with self.assertRaises(ValueError):
                    plan_ground_layout(self.parcel, (polygon,), options=self.options)

    def test_refuse_empty_or_incomplete_native_layout(self):
        kernel = Mock()
        with patch.dict(sys.modules, {"pvsyst_auto.native.kernel": kernel}):
            kernel.plan_ground_polygon_layout_rs.return_value = []
            with self.assertRaisesRegex(ValueError, "no tables fit"):
                plan_ground_layout(self.parcel, (self.parcel,), options=self.options)
            kernel.batch_table_corners_3d_rs.assert_not_called()
            kernel.plan_ground_polygon_layout_rs.return_value = [(1, 1, 2, 2, 2, 3)]
            for corners in ([], [[(1, 1, 0)] * 4], [[(1, 1, math.inf)] * 4]):
                kernel.batch_table_corners_3d_rs.return_value = corners
                with self.assertRaises(ValueError):
                    plan_ground_layout(self.parcel, (), options=self.options)

    def test_notch_crossing_and_wholly_enclosed_exclusion_are_not_silently_accepted(self):
        notch = ((0, 0), (8, 0), (8, 6), (0, 6), (0, 0.4), (5, 0.4), (5, 0.25), (0, 0.25))
        island = ((0.3, 0.3), (0.4, 0.3), (0.4, 0.4), (0.3, 0.4))
        options = replace(self.options, tilt_deg=0, setback_m=0, max_table_columns=2)
        kernel = Mock()
        kernel.plan_ground_polygon_layout_rs.return_value = [(1, 1, 2, 2, 1, 2)]
        quad = ((0, 2, 0.5), (2, 2, 0.5), (2, 0, 0.5), (0, 0, 0.5))
        kernel.batch_table_corners_3d_rs.return_value = [quad]
        with patch.dict(sys.modules, {"pvsyst_auto.native.kernel": kernel}):
            with self.assertRaisesRegex(ValueError, "crosses parcel"):
                plan_ground_layout(notch, (), options=options)
            for exclusion in (self.parcel, island, island[::-1]):
                with self.assertRaisesRegex(ValueError, "overlaps exclusion"):
                    plan_ground_layout(self.parcel, (exclusion,), options=options)
            self.assertEqual(plan_ground_layout(self.parcel[::-1], (), options=options), (quad,))

    def test_native_repeated_or_misplaced_quads_are_not_additional_capacity(self):
        options = replace(self.options, tilt_deg=0)
        kernel = Mock()
        row = (1, 1, 2, 2, 2, 3)
        quad = ((1, 3, 0.5), (3, 3, 0.5), (3, 1, 0.5), (1, 1, 0.5))
        with patch.dict(sys.modules, {"pvsyst_auto.native.kernel": kernel}):
            kernel.plan_ground_polygon_layout_rs.return_value = [row, (1, 2, 2, 2, 2, 3)]
            kernel.batch_table_corners_3d_rs.return_value = [quad, quad]
            with self.assertRaisesRegex(ValueError, "overlapping"):
                plan_ground_layout(self.parcel, (), options=options)
            kernel.plan_ground_polygon_layout_rs.return_value = [row]
            kernel.batch_table_corners_3d_rs.return_value = [quad[::-1]]
            with self.assertRaisesRegex(ValueError, "orientation"):
                plan_ground_layout(self.parcel, (), options=options)

    def test_setback_and_native_inventory_are_checked_independently(self):
        options = replace(self.options, tilt_deg=0)
        kernel = Mock()
        kernel.batch_table_corners_3d_rs.return_value = [[(0, 3, 0.5), (2, 3, 0.5), (2, 1, 0.5), (0, 1, 0.5)]]
        with patch.dict(sys.modules, {"pvsyst_auto.native.kernel": kernel}):
            kernel.plan_ground_polygon_layout_rs.return_value = [(1, 1, 2, 2, 1, 3)]
            with self.assertRaisesRegex(ValueError, "setback"):
                plan_ground_layout(self.parcel, (), options=options)
            for row in ((1, 1, True, 1, 1, 3), (1, 1, 1, 2, 1, 3), (1, 1, 2, 2, math.nan, 3), (1, 1)):
                kernel.plan_ground_polygon_layout_rs.return_value = [row]
                with self.subTest(row=row), self.assertRaises(ValueError):
                    plan_ground_layout(self.parcel, (), options=options)


class TablePlacementTests(SurveyCase):
    def test_split_rows_reserve_only_internal_gaps(self):
        panel = panel_sample("Mono", "0.992", "1.956").snapshot

        def place(width, series=13, columns=None):
            g = domain.GeometrySpec("yard", width, 15, 30, pitch_m=6, table_columns=columns)
            design = domain.DirectDesignSpec("site", "fixed_ground", geometry=(g,))
            strings = tuple(domain.StringAssignment(str(i), "yard", "Mono", series, "inv", i + 1) for i in range(4))
            circuit = Circuit("array", "yard", panel, None, strings)
            field = _field(design, g, (circuit,), None)
            self.assertEqual(field.columns, 4)
            return _local_tables(domain.Plane("yard", 30, 0, circuit.module_count, "survey"), field, g)

        for width, per_row in ((25, 6), (23.908, 6), (23.85, 5)):
            points = place(width)
            first = [x for x, y, _ in points if y == points[0][1]]
            self.assertEqual((len(points), len(first)), (13, per_row))
            for left, right in zip(first, first[1:]):
                self.assertAlmostEqual(right - left - 3.968, 0.02)
        with self.assertRaisesRegex(ValueError, "maximum 60 modules, target 64 modules"):
            place(23.85, series=16, columns=4)

    def test_detailed_zero_gap_requires_one_bay_per_row(self):
        g = domain.GeometrySpec("yard", 6, 5, pitch_m=3)
        mount = domain.PlaneMount("yard", "portrait", 0, 0, "fixed")
        strings = (domain.StringAssignment("s", "yard", "Mono", 9, "inv", 1),)
        circuit = Circuit("array", "yard", panel_sample("Mono").snapshot, None, strings)
        (rack,), _ = rack_sizes(g, mount, (circuit,), 6, 5, "fixed_ground")
        self.assertEqual(rack.columns, 1)  # Two 3-column tables would touch.
        bays = [((rack, 1),)] * 2
        narrow = replace(g, width_m=2, depth_m=2)
        with self.assertRaisesRegex(ValueError, "insufficient space"):
            _positions(narrow, mount, narrow, bays)
        blocked = replace(narrow, depth_m=5, exclusions=(((0, 0), (1, 0), (1, 5), (0, 5)),))
        self.assertEqual([(x, y) for _, x, y, *_ in _positions(blocked, mount, blocked, bays)], [(1, 0), (1, 3)])


class ShadingTests(unittest.TestCase):
    table = ((0, 0, 0), (2, 0, 0), (2, 2, 0), (0, 2, 0))
    cover = ((-5, -5, 2), (5, -5, 2), (0, 6, 2))

    @classmethod
    def setUpClass(cls):
        cls.weather = domain.WeatherSeries("a" * 64, tuple(range(0, 8760 * 3600, 3600)), 3600,
                                           (800,) * 8760, (20,) * 8760, (100,) * 8760)

    def test_annual_percent_is_not_fraction_and_tables_are_distinct(self):
        kernel = Mock()
        other = tuple((west + 3, south, height) for west, south, height in self.table)
        kernel.raycast_scene_annual_shading_rs.return_value = ([50, 0], [[0.5] * 24, [0] * 24], 25)
        with patch.dict(sys.modules, {"pvsyst_auto.native.kernel": kernel}):
            result = annual_shading((self.table, other), self.weather, latitude_deg=35, obstacles=(self.cover,))
        self.assertEqual(result, 0.25)
        kernel.raycast_scene_annual_shading_rs.assert_called_once_with(
            35, self.weather.ghi_w_m2, self.weather.dhi_w_m2,
            ((*self.table, 0), (*other, 1)), (self.cover,), 5, True,
        )

    def test_directional_samples_share_only_their_own_object_id(self):
        kernel = Mock()
        kernel.raycast_bvh_shading_rs.return_value = [0.4]
        with patch.dict(sys.modules, {"pvsyst_auto.native.kernel": kernel}):
            result = directional_shading((self.table,), ((0, 0, 2),), obstacles=(self.cover,))
        self.assertEqual(result, (0.4,))
        triangles, samples, directions = kernel.raycast_bvh_shading_rs.call_args.args
        self.assertEqual([triangle[-1] for triangle in triangles], [-1, 0, 0])
        self.assertEqual(samples[0], ((1, 1, 0.002), 0))
        self.assertEqual(len(samples), 5)
        self.assertEqual(directions, [(0, 0, 1)])

    def test_degenerate_scene_and_rays_fail_before_dispatch(self):
        for ray in ((0, 0, 0), (0, 1, 0), (0, 0, -1), (math.inf, 0, 1), (0, 1)):
            with self.subTest(ray=ray), self.assertRaises(ValueError):
                directional_shading((self.table,), (ray,), obstacles=())
        for tables in ((), (self.table, self.table[::-1]), ((self.table[0],) * 4,),
                       (((0, 0, 0), (1, 1, 0), (0, 1, 0), (1, 0, 0)),),
                       ((*self.table[:3], (0, 2, 1)),), ((*self.table[:3], (0, 2, math.nan)),)):
            with self.subTest(tables=tables), self.assertRaises(ValueError):
                annual_shading(tables, self.weather, latitude_deg=35, obstacles=())
        with self.assertRaisesRegex(ValueError, "degenerate"):
            annual_shading((self.table,), self.weather, latitude_deg=35, obstacles=(((0, 1, 1),) * 3,))

    def test_incomplete_or_diffuse_only_weather_is_not_zero_loss(self):
        short = domain.WeatherSeries("b" * 64, (0,), 3600, (100,), (20,), (20,))
        night = tuple(800 if hour % 24 == 0 else 0 for hour in range(8760))
        for weather in (short, replace(self.weather, dhi_w_m2=None),
                        replace(self.weather, dhi_w_m2=(900,) * 8760),
                        replace(self.weather, dhi_w_m2=self.weather.ghi_w_m2),
                        replace(self.weather, ghi_w_m2=night, dhi_w_m2=(0,) * 8760),
                        replace(self.weather, timestamps_utc=tuple(stamp + 3600 for stamp in self.weather.timestamps_utc))):
            with self.assertRaises(ValueError):
                annual_shading((self.table,), weather, latitude_deg=35, obstacles=())
        with self.assertRaisesRegex(ValueError, "latitude"):
            annual_shading((self.table,), self.weather, latitude_deg=90, obstacles=())

    def test_reject_incomplete_or_out_of_bounds_native_shading(self):
        kernel = Mock()
        with patch.dict(sys.modules, {"pvsyst_auto.native.kernel": kernel}):
            for result in (None, ([], [], 0), ([5], [[0] * 23], 5), ([5], [[0] * 24], 101),
                           ([math.nan], [[0] * 24], 5), ([5], [[0] * 24], 0), ([0], [[math.nan] * 24], 0)):
                kernel.raycast_scene_annual_shading_rs.return_value = result
                with self.assertRaises(ValueError):
                    annual_shading((self.table,), self.weather, latitude_deg=35, obstacles=())
            kernel.raycast_bvh_shading_rs.return_value = [-0.01]
            with self.assertRaisesRegex(ValueError, "fraction"):
                directional_shading((self.table,), ((0, 0, 1),), obstacles=())

    def test_sparse_daylight_clear_and_covered_are_valid_endpoints(self):
        flux = tuple(500 if hour == 12 else 0 for hour in range(8760))
        weather = replace(self.weather, ghi_w_m2=flux, dhi_w_m2=(0,) * 8760)
        kernel = Mock()
        with patch.dict(sys.modules, {"pvsyst_auto.native.kernel": kernel}):
            for fraction in (0, 1):
                obstacles = (self.cover,) if fraction else ()
                percent = 100 * fraction
                kernel.raycast_scene_annual_shading_rs.return_value = ([percent], [[fraction] * 24], percent)
                result = annual_shading((self.table,), weather, latitude_deg=35, obstacles=obstacles)
                self.assertEqual(result, fraction)
            with self.assertRaisesRegex(ValueError, "incident beam"):
                annual_shading((self.table,), weather, latitude_deg=89, obstacles=())
            self.assertEqual(kernel.raycast_scene_annual_shading_rs.call_count, 2)
