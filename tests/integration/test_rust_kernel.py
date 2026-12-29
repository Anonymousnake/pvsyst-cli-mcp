"""Exercise the required compiled kernel against independent physical cases."""

import inspect
import json
import math
import struct
import sys
import unittest
from datetime import datetime, timezone
from importlib import reload
from importlib.machinery import ExtensionFileLoader
from pathlib import Path
from unittest.mock import patch

from pvsyst_auto.native import kernel


class KernelSurfaceTests(unittest.TestCase):
    def test_ledger_and_compiled_namespace_agree_exactly(self):
        ledger_path = Path(__file__).resolve().parents[2] / "docs/v2/capability-ledger.json"
        ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
        exports = ledger["rust_exports"]
        core = {row["name"] for row in exports if row["bucket"] == "A"}
        maintenance = {row["name"] for row in exports if row["bucket"] == "B"}
        retired = {row["name"] for row in exports if row["bucket"] == "C"}
        self.assertEqual(len(exports), 71)
        self.assertEqual(len(core | maintenance | retired), 71)
        self.assertEqual(len(retired), 40)
        self.assertEqual(len(core), 27)
        self.assertEqual(maintenance, {
            "dispatch_tou_peak_shaving_rs", "dispatch_dc_coupled_rs",
            "sweep_bess_batch_rs", "route_manhattan_3d_batch_rs",
        })
        expected = core | maintenance | {"TerrainGridIndex", "KERNEL_ABI"}
        compiled = sys.modules["pvsyst_auto._core_rs"]
        self.assertIsInstance(compiled.__loader__, ExtensionFileLoader)
        origin = Path(compiled.__spec__.origin).resolve(strict=True)
        self.assertEqual(origin, Path(compiled.__file__).resolve(strict=True))
        self.assertEqual(origin.parent, Path(kernel.__file__).resolve().parents[2])
        self.assertTrue(retired.isdisjoint(vars(compiled)))
        for module in (compiled, kernel):
            self.assertEqual({name for name in vars(module) if not name.startswith("__")}, expected)
            self.assertIs(type(module.KERNEL_ABI), int)
            self.assertEqual(module.KERNEL_ABI, 1)
        self.assertCountEqual(kernel.__all__, expected)
        for name in expected:
            self.assertIs(getattr(kernel, name), getattr(compiled, name), name)
        for name in core | maintenance:
            self.assertTrue(inspect.isbuiltin(getattr(kernel, name)), name)
        self.assertEqual(kernel.TerrainGridIndex.__module__, compiled.__name__)
        self.assertEqual({name for name in vars(kernel.TerrainGridIndex) if not name.startswith("_")},
                         {"sample", "sample_batch"})

    def test_abi_mismatch_fails_closed_without_a_release_version_check(self):
        compiled = sys.modules["pvsyst_auto._core_rs"]
        try:
            for invalid in (0, 2, True, 1.0, "1"):
                with self.subTest(abi=invalid), patch.object(compiled, "KERNEL_ABI", invalid):
                    with self.assertRaisesRegex(ImportError, "Unsupported PV kernel ABI"):
                        reload(kernel)
            with patch.object(compiled, "__version__", "unrelated", create=True):
                self.assertIs(reload(kernel).TerrainGridIndex, compiled.TerrainGridIndex)
        finally:
            reload(kernel)


class KernelCodecTests(unittest.TestCase):
    def test_sfi_columns_and_calendar(self):
        header = b"\xef\xbb\xbfdate;E_Grid;IL_Pmax\r\n;kWh;kWh\r\n"
        rows = b"28/02/24 23:45;1.25;0\r\n29/02/24 00:00;2.5;0.25\r\n"
        parsed = kernel.parse_sfi_csv_columnar(header + rows, True, True)
        names, buffers, count, start, step, explicit = parsed
        epoch = int(datetime(2024, 2, 28, 23, 45, tzinfo=timezone.utc).timestamp())
        self.assertEqual(names, ["date", "E_Grid", "IL_Pmax"])
        self.assertEqual((count, start, step, explicit), (2, epoch, 900, None))
        self.assertEqual([struct.unpack("<2d", block) for block in buffers], [(1.25, 2.5), (0, 0.25)])
        irregular = kernel.parse_sfi_csv_columnar(header + rows + b"29/02/24 00:30;5;0\n", True, True)
        self.assertIsNone(irregular[4])
        self.assertEqual(struct.unpack("<3q", irregular[5]), (epoch, epoch + 900, epoch + 2700))
        with self.assertRaises(ValueError):
            kernel.parse_sfi_csv_columnar(header + b"29/02/23 00:00;1;0\n", True, True)

    def test_pvobject_retains_duplicate_values_and_source_lines(self):
        text = "PVObject_Module=pvModule\r\nIsc=9.5\r\nIsc=10\r\nEnd of PVObject pvModule"
        [(path, first, kind, last, problems, fields)] = kernel.parse_pvobjects_rs(text)
        self.assertEqual((path, first, kind, last, problems), ("", 1, "pvModule", 4, []))
        self.assertEqual(fields, {"Isc": [(1, "9.5"), (2, "10")]})
        for index, value in fields["Isc"]:
            self.assertEqual(text.splitlines()[index], f"Isc={value}")
        with self.assertRaises(ValueError):
            kernel.parse_pvobjects_rs("End of PVObject pvModule")

    def test_strict_sfi_rejects_missing_and_nonfinite_observations(self):
        prefix = b"date;E_Grid;IL_Pmax\n;kWh;kWh\n01/01/24 00:00;2.0"
        for suffix in (b"", b";", b";  ", b";nan", b";-Inf", b";1e999", b";invalid"):
            with self.subTest(suffix=suffix), self.assertRaisesRegex(ValueError, "IL_Pmax"):
                kernel.parse_sfi_csv_columnar(prefix + suffix + b"\n", True, True)
        missing = kernel.parse_sfi_csv_columnar(prefix + b";\n", True, False)
        self.assertTrue(math.isnan(struct.unpack("<d", missing[1][1])[0]))

    def test_dxf_point_and_closed_chain(self):
        text = "0\nSECTION\n2\nENTITIES\n0\nPOINT\n8\nRoof\n10\n1.5\n20\n2\n30\n3\n0\nENDSEC\n0\nEOF\n"
        _, _, entities = kernel.parse_dxf_document_rs(text)
        self.assertEqual(len(entities), 1)
        self.assertEqual(entities[0]["type"], "POINT")
        self.assertEqual(entities[0]["layer"], "Roof")
        self.assertEqual([entities[0][axis] for axis in "xyz"], [1.5, 2, 3])
        with self.assertRaises(ValueError):
            kernel.parse_dxf_document_rs(text.replace("1.5", "NaN"))
        vertices = [(0, 0, 0), (4, 0, 0), (4, 3, 0), (0, 3, 0)]
        normal = (0, 0, 1)
        chains = [(vertices[:3], normal), ([vertices[0], vertices[3], vertices[2]], normal)]
        [(loop, extrusion)] = kernel.stitch_open_loops_rs(chains)
        self.assertCountEqual(loop, vertices)
        self.assertEqual(extrusion, normal)


class KernelGeometryTests(unittest.TestCase):
    def test_nonfinite_geometry_and_weather_never_look_like_a_clear_site(self):
        roof = [(0, 0), (4, 0), (4, 3), (0, 3)]
        invalid = roof[:2] + [(math.inf, 3)]
        for parcel, setback, cutouts in ((invalid, 0, []), (roof, math.nan, []), (roof, 1, [invalid])):
            with self.subTest(parcel=parcel, setback=setback, cutouts=cutouts), self.assertRaises(ValueError):
                kernel.usable_rects_for_parcel_rs(parcel, setback, cutouts, True)
        with self.assertRaises(ValueError):
            kernel.stitch_open_loops_rs([], tol=math.nan)
        with self.assertRaises(ValueError):
            kernel.stitch_open_loops_rs([([(0, 0, 0), (1, math.nan, 0)], (0, 0, 1))])
        for global_flux, diffuse in ((math.nan, 0), (800, math.inf)):
            with self.assertRaises(ValueError):
                kernel.raycast_scene_annual_shading_rs(0, [global_flux], [diffuse], [], [])

    def test_terrain_binding_rejects_empty_or_invalid_meshes_and_queries(self):
        vertices = [(0, 0, 0), (4, 0, 4), (0, 3, 6)]
        for triangles in ([], [(0, 0, 1)], [(0, 1, 3)]):
            with self.subTest(triangles=triangles), self.assertRaises(ValueError):
                kernel.TerrainGridIndex(vertices, triangles)
        with self.assertRaises(ValueError):
            kernel.TerrainGridIndex(vertices[:2] + [(0, 3, math.nan)], [(0, 1, 2)])
        index = kernel.TerrainGridIndex(vertices, [(0, 2, 1)])
        height, normal = index.sample(1, 1)
        self.assertAlmostEqual(height, 3)
        self.assertGreater(normal[2], 0)
        with self.assertRaises(ValueError):
            index.sample_batch([(0, 0), (0, math.inf)])

    def test_concave_roof_area_and_boundaries(self):
        roof = [(0, 0), (6, 0), (6, 2), (3, 2), (3, 4), (0, 4)]
        triangles = kernel.triangulate_polygon_2d_rs(roof)
        self.assertEqual(len(triangles), len(roof) - 2)
        areas = []
        for indices in triangles:
            (ax, ay), (bx, by), (cx, cy) = [roof[index] for index in indices]
            areas.append(((bx - ax) * (cy - ay) - (cx - ax) * (by - ay)) / 2)
        self.assertGreater(min(areas), 0)
        self.assertEqual(sum(areas), 18)
        self.assertCountEqual(kernel.convex_hull_2d_rs(roof), roof[:3] + roof[4:])
        bow_tie = [(0, 0), (3, 2), (0, 2), (3, 0)]
        self.assertEqual(kernel.check_polygons_self_intersecting_rs([roof, bow_tie]), [False, True])
        rectangles = [(3, 6, 2, 4), (2, 4, 2, 3)]
        self.assertEqual(kernel.batch_rect_overlaps_polygons_rs(rectangles, [roof]), [False, True])

    def test_layout_counts_setbacks_and_exclusions(self):
        parcel = [(0, 0), (8, 0), (8, 6), (0, 6)]
        cutout = [(3, 1), (5, 1), (5, 3), (3, 3)]
        self.assertEqual(kernel.usable_rects_for_parcel_rs(parcel, 1, [], True), [(1, 1, 7, 5)])
        enlarged = kernel.offset_polygon_2d_rs(parcel, 1)
        self.assertCountEqual(map(tuple, enlarged), [(-1, -1), (9, -1), (9, 7), (-1, 7)])
        _, remaining = kernel.clip_polygon_2d_rs(parcel, cutout, "difference")
        self.assertAlmostEqual(remaining, 44)
        blocks = kernel.pack_roof_grid_rs(parcel, [cutout], 1, 2, 2, 0, 2, False, None, 50)
        self.assertEqual(sum(block[4] for block in blocks), 5)
        rows = kernel.plan_ground_polygon_layout_rs(parcel, [], 0, 2, 2, 0, 1, 2, 0, 0)
        self.assertEqual([row[2:4] for row in rows], [(3, 6), (3, 6)])

    def test_fixed_table_inclination_and_rejected_kind(self):
        dimensions = (10, 20, 2, 6, 4, 30, 0, 0, 0, 0, False)
        [corners] = kernel.batch_table_corners_3d_rs([(0, *dimensions)])
        self.assertEqual(corners[:2], [(7, 20, 2), (13, 20, 2)])
        self.assertAlmostEqual(corners[2][1], 20 - 2 * math.sqrt(3))
        self.assertAlmostEqual(corners[2][2], 4)
        with self.assertRaises(ValueError):
            kernel.batch_table_corners_3d_rs([(1, *dimensions)])

    def test_pvc_translation_and_circular_azimuth(self):
        vertices = [(0, 0, 0), (3, 0, 0), (3, 2, 0), (0, 2, 0)]
        geometry = (vertices, [(0, 1, 2), (0, 2, 3)])
        transform = [1, 0, 0, 4, 0, 1, 0, -2, 0, 0, 1, 7, 0, 0, 0, 1]
        [(quad, normal)] = kernel.extract_pvc_top_quads_rs([geometry], [(0, transform)])
        self.assertCountEqual(quad, [(4, -2, 7), (7, -2, 7), (7, 0, 7), (4, 0, 7)])
        self.assertEqual(normal, (0, 0, 1))
        [cluster] = kernel.cluster_pvc_orientations_rs(
            [20, 20], [179, -179], [1, 1], [0, 0], [3, 4], [6, 8], 3,
        )
        self.assertCountEqual(cluster[0], [0, 1])
        self.assertAlmostEqual(abs(cluster[2]), 180)
        self.assertEqual(cluster[4:7], (7, 14, 2))

    def test_terrain_plane_and_both_cable_bend_orders(self):
        vertices = [(0, 0, 1), (10, 0, 11), (0, 10, 21)]
        triangles = kernel.triangulate_2d_rs(vertices)
        self.assertEqual(len(triangles), 1)
        index = kernel.TerrainGridIndex(vertices, triangles)
        height, normal = index.sample(2, 3)
        self.assertAlmostEqual(height, 9)
        for actual, coefficient in zip(normal, (-1, -2, 1), strict=True):
            self.assertAlmostEqual(actual, coefficient / math.sqrt(6))
        samples = index.sample_batch([(3, 0), (0, 4)])
        self.assertEqual([round(sample[0], 9) for sample in samples], [4, 9])
        segments = [(0, 0, 1, 3, 4, 12, order) for order in (True, False)]
        segments.append((0, 0, 1, 3, 0, 5, False))
        routes = kernel.route_manhattan_3d_batch_rs(segments, index)
        self.assertEqual(routes[0][0], [(0, 0, 1), (3, 0, 4), (3, 4, 12)])
        self.assertEqual(routes[1][0], [(0, 0, 1), (0, 4, 9), (3, 4, 12)])
        for _, length in routes[:2]:
            self.assertAlmostEqual(length, math.hypot(3, 3) + math.hypot(4, 8))
        self.assertEqual(routes[2], ([(0, 0, 1), (3, 0, 5)], 5))
        with self.assertRaises(ValueError):
            kernel.route_manhattan_3d_batch_rs([(0, 0, 0, math.nan, 1, 2, True)])

    def test_occlusion_excludes_self_and_counts_blocked_samples(self):
        blocker = ((-2, -2, 1), (2, -2, 1), (0, 2, 1), 9)
        samples = [((0, 0, 0), 9), ((0, 0, 0), 1), ((5, 5, 0), 1)]
        shade = kernel.raycast_bvh_shading_rs([blocker], samples, [(0, 0, 1), (0, 0, -1)])
        self.assertEqual(shade, [1 / 3, 1.0])
        table = ((0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0), 1)
        cover = ((-100, -100, 1), (100, -100, 1), (0, 100, 1))
        for obstacles, expected in (([], 0), ([cover], 100)):
            losses, _, overall = kernel.raycast_scene_annual_shading_rs(
                0, [0] * 12 + [800], [0] * 13, [table], obstacles,
            )
            self.assertEqual(losses, [expected])
            self.assertEqual(overall, expected)


def reference_mpp(irradiance, temperature, gamma, series, saturation, mu_gamma):
    """Solve d(VI)/dU = 0 in junction voltage U, without a terminal-current iteration."""
    ratio = irradiance / 1000
    kelvin = temperature + 273.15
    ideality = gamma + mu_gamma * (temperature - 25)
    thermal = 60 * ideality * 1.380649e-23 * kelvin / 1.602176634e-19
    activation = 1.12 * 60 / thermal * (kelvin / 298.15 - 1)
    dark = saturation * (kelvin / 298.15) ** 3 * math.exp(activation)
    source = ratio * (10 * (1 + series / 500) + 0.005 * (temperature - 25))
    shunt = 2000 + 1500 * math.expm1(-5.5 * ratio) / -math.expm1(-5.5)
    low, high = 0, 45
    for _ in range(70):
        junction = (low + high) / 2
        current = source - dark * math.expm1(junction / thermal) - junction / shunt
        derivative = -dark * math.exp(junction / thermal) / thermal - 1 / shunt
        if current + (junction - 2 * series * current) * derivative > 0:
            low = junction
        else:
            high = junction
    voltage = junction - series * current
    return voltage * current, voltage, current


class KernelPhysicsTests(unittest.TestCase):
    def test_horizon_cardinals_and_irradiance_limits(self):
        terrain = [(100, 0, 100), (0, -100, 100 / math.sqrt(3)), (0, 1, 30)]
        horizon, used = kernel.extract_dem_horizon_360_rs(terrain, 0, 0, 0, earth_curvature=False)
        self.assertEqual(used, 2)
        self.assertEqual(dict(horizon)[-90], 45)
        self.assertEqual(dict(horizon)[0], 30)
        self.assertEqual(horizon[0][1], horizon[-1][1])
        diffuse, direct, clearness, night, high = kernel.erbs_decompose_weather_rs([8] + [0] * 11 + [1200], 0)
        self.assertEqual((night, high, diffuse[0], direct[0]), (1, 0, 8, 0))
        self.assertGreater(clearness[12], 0.8)
        self.assertAlmostEqual(diffuse[12], 0.165 * 1200)
        self.assertGreater(direct[12], 1000)

    def test_diode_maximum_against_analytic_power_derivative(self):
        thermal = 60 * 1.380649e-23 * 298.15 / 1.602176634e-19
        saturation = (10 - 45 / 500) / math.expm1(45 / thermal)
        expected = reference_mpp(1000, 25, 1, 0, saturation, 0)
        _, voltage, current = expected
        point = kernel.simulate_single_diode_pmp_rs(1000, 25, 45, 10, 60, 1, 0, 0, 500, 500, 0, saturation, 0)
        matrix = kernel.evaluate_single_diode_matrix_rs(10, 45, 0, 500, 1, 0, 0, 60, [(1000, 25), (0, 25)])
        for result in (point, matrix[0][:3]):
            for actual, reference in zip(result, expected, strict=True):
                self.assertAlmostEqual(actual, reference, delta=1e-5)
        self.assertEqual(matrix[1], (0, 0, 0, 0, 0))
        fitted = kernel.solve_pan_stc_mpp_rs(10, 45, current, voltage, 60, 0, 500)
        for actual, reference in zip(fitted, (voltage, current, 1), strict=True):
            self.assertAlmostEqual(actual, reference, delta=1e-5)

    def test_calibrations_against_synthetic_operating_points(self):
        thermal = 1.02 * 60 * 1.380649e-23 * 298.15 / 1.602176634e-19
        saturation = (10 - 45 / 500) / math.expm1(45 / thermal)
        conditions = [(1000, 25), (200, 25), (1000, 50), (600, 35)]
        points = [
            (sun, temp, *reference_mpp(sun, temp, 1.02, 0.25, saturation, -0.0004))
            for sun, temp in conditions
        ]
        _, _, power, voltage, current = points[0]
        _, errors, _, _, residuals = kernel.fit_single_diode_iec61853_lm_rs(
            45, 10, voltage, current, 60, 0.005, points,
        )
        self.assertEqual(len(residuals), len(points))
        self.assertLess(max(map(abs, (*errors, *residuals))), 1e-4)
        target = 100 * (points[2][2] / power - 1) / 25
        coefficient, achieved = kernel.calibrate_mu_gamma_rs(
            target, 45, 10, 60, 1.02, 0.25, 500, 2000, 5.5, saturation, 0.005,
        )
        self.assertAlmostEqual(coefficient, -0.0004, delta=1e-5)
        self.assertAlmostEqual(achieved, target, delta=1e-4)
        ideality, series, dark, _, _ = kernel.calibrate_low_light_200_rs(
            -2.5, 45, 10, 38, 9, 60, 500, 2000, 5.5, 0.005,
        )
        low_power, _, _ = reference_mpp(200, 25, ideality, series, dark, -0.0004)
        self.assertAlmostEqual(100 * (low_power / (0.2 * 38 * 9) - 1), -2.5, delta=0.02)

    def test_invalid_calibration_evidence_is_rejected(self):
        with self.assertRaises(ValueError):
            kernel.evaluate_single_diode_matrix_rs(10, 45, 0, 500, 1, 0, 0, 60, [(math.nan, 25)])
        self.assertIsNone(kernel.solve_pan_stc_mpp_rs(10, math.inf, 9, 38, 60, 0, 500))
        with self.assertRaises(ValueError):
            kernel.calibrate_low_light_200_rs(20, 45, 10, 38, 9, 60, 500, 800, 5.5, 0)
        with self.assertRaises(ValueError):
            kernel.calibrate_mu_gamma_rs(-0.4, 45, 10, 60, 1, 0.2, 500, 800, 5.5, math.nan, 0)
        with self.assertRaises(ValueError):
            kernel.fit_single_diode_iec61853_lm_rs(45, 10, 38, 9, 60, 0.005, [])


class KernelStorageTests(unittest.TestCase):
    def setUp(self):
        self.inputs = dict(
            dt=0.5, day_keys=[1, 1], weekends=[0, 0], months=[1, 1], hours=[12, 13],
            pv_kw=[12, 0], load_kw=[2, 8], has_load=True, soc_min_f=0, soc_max_f=1,
            soc_init_f=0, reserve_f=0, rte=0.81, peak_limit_cfg=2, max_daily_cycles=None,
            margin=1, has_dc=False, sc_ratio_no_load=0, win_flags=bytes(624),
            base_month_peaks=[0] * 13, max_load=8,
        )

    def test_half_hour_ac_sweep_preserves_candidate_order_and_losses(self):
        actual, peaks = kernel.dispatch_tou_peak_shaving_rs(
            **self.inputs, bess_kwh=5, pcs_kw=10, allow_grid_ch=False,
        )
        draw = 3 / math.sqrt(0.81)
        self.assertEqual(actual, [0, 1, 6, 5, 3, draw, 5, 0, draw])
        self.assertEqual(peaks, [0, 2] + [0] * 11)
        candidates = [(5, 10, 3, False), (0, 0, 0, False), (5, 10, 0, False)]
        sweep = kernel.sweep_bess_batch_rs(**self.inputs, candidates=candidates)
        self.assertEqual(sweep[0], (actual, peaks))
        self.assertEqual(sweep[1], ([5, 4, 1, 0, 0, 0, 0, 0, 0], [0, 8] + [0] * 11))
        self.assertEqual(sweep[2][0][:5], [0, 0, 6, 5, 4])

    def test_grid_charge_respects_weekend_window_and_monthly_limit(self):
        windows = bytearray(624)
        windows[48 + 24 + 12] = 1
        self.inputs.update(pv_kw=[0, 0], load_kw=[1, 1], weekends=[1, 0], win_flags=bytes(windows),
                           has_dc=True, base_month_peaks=[0, 3] + [0] * 11, margin=0.5)
        energy, peaks = kernel.dispatch_tou_peak_shaving_rs(
            **self.inputs, bess_kwh=5, pcs_kw=10, allow_grid_ch=True,
        )
        self.assertEqual(energy[7], 0.25)
        self.assertEqual(peaks[1], 1.5)

    def test_dc_clipping_recovery_and_inverter_ceiling(self):
        self.inputs.update(dt=1, rte=1, load_kw=[8, 6])
        energy, peaks = kernel.dispatch_dc_coupled_rs(
            **self.inputs, clipped_kw=[2, 0], bess_kwh=6, pcs_kw=8, dc_dc_eff=1,
            inv_eff=1, ac_limit_kw=8, allow_grid_ch=False, strat_code=0,
        )
        self.assertEqual(energy, [0, 0, 14, 6, 6, 6, 6, 6, 6, 0, 6])
        self.assertEqual(peaks, [0] * 13)

    def test_invalid_series_and_unsupported_strategies_fail_closed(self):
        for change in ({"hours": [12]}, {"load_kw": [0, math.inf]}, {"months": [0, 1]},
                       {"win_flags": bytes(623)}, {"pv_kw": b"short"}, {"soc_init_f": 1.1},
                       {"soc_init_f": math.nan}, {"soc_min_f": 0.2, "reserve_f": 0.2},
                       {"rte": math.inf}, {"pv_kw": struct.pack("=2d", math.nan, 0)}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                kernel.dispatch_tou_peak_shaving_rs(
                    **(self.inputs | change), bess_kwh=5, pcs_kw=10, allow_grid_ch=False,
                )
        for strategy in (1, 2, 4):
            with self.subTest(strategy=strategy), self.assertRaises(ValueError):
                kernel.sweep_bess_batch_rs(**self.inputs, candidates=[(5, 10, strategy, True)])
        with self.assertRaises(ValueError):
            kernel.dispatch_dc_coupled_rs(
                **self.inputs, clipped_kw=[0, math.nan], bess_kwh=6, pcs_kw=8, dc_dc_eff=1,
                inv_eff=1, ac_limit_kw=8, allow_grid_ch=False, strat_code=0,
            )
