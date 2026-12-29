"""Known electrical and roof responses for source-only unit tests."""

import math
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


def known_kernel():
    voltage, current = 37.9942176, 9.50144835
    stc = (voltage * current, voltage, current)
    samples = [(voltage, current, 45, 10), (35, 1.8, 42, 2), (37, 4.7, 44, 5),
               (40.8, 9.43, 47.63, 9.88), (35.1, 9.56, 42.3, 10.12), (32.82, 9.59, 40.03, 10.22)]
    matrix = [(volts * amps, volts, amps, voc, isc) for volts, amps, voc, isc in samples]
    return SimpleNamespace(
        solve_pan_stc_mpp_rs=Mock(return_value=(voltage, current, 1.0497700265)),
        simulate_single_diode_pmp_rs=Mock(return_value=stc),
        evaluate_single_diode_matrix_rs=Mock(return_value=matrix),
        check_polygons_self_intersecting_rs=Mock(return_value=[False]),
        clip_polygon_2d_rs=Mock(),
        offset_polygon_2d_rs=Mock(),
        pack_roof_grid_rs=Mock(return_value=[(0, 0, 1, 1, 1)]),
        cluster_pvc_orientations_rs=Mock(return_value=[([0, 1],), ([2],)]),
    )


class KernelCase(unittest.TestCase):
    def setUp(self):
        try:
            from pvsyst_auto.native import kernel
        except ModuleNotFoundError as error:
            if error.name != "pvsyst_auto._core_rs":
                raise
            self.fixture = known_kernel()
            replacement = patch.dict(sys.modules, {"pvsyst_auto.native.kernel": self.fixture})
            replacement.start()
            self.addCleanup(replacement.stop)
        else:
            self.assertEqual(kernel.KERNEL_ABI, 1)


def ground_rows(parcel, cutouts, azimuth, pitch, width, spacing, setback, depth, slope, rise, limit):
    """One table across the synthetic yard or bay, including the undersized bay."""
    columns, rows = {(12.1, 10): (limit, 2), (12.1, 2.8): (12, 1),
                     (16.1, 2.8): (16, 1), (8.2, 2.8): (8, 1)}[parcel[2]]
    span = columns * width
    return [(index + 1, 1, columns, span, span / 2, depth + index * pitch) for index in range(rows)]


def table_corners(specs):
    tables = []
    for _, centre, front, low, span, length, tilt, *_ in specs:
        back = front - length * math.cos(math.radians(tilt))
        high = low + length * math.sin(math.radians(tilt))
        left, right = centre - span / 2, centre + span / 2
        tables.append(((left, front, low), (right, front, low), (right, back, high), (left, back, high)))
    return tables


def roof_grid(parcel, exclusions, setback, width, depth, spacing, pitch, rotated, grouping, capacity):
    columns, rows = {2: (1, 2), 12: (12, 1), 16: (16, 1), 42: (14, 3), 60: (12, 5)}[capacity]
    return [(column * width, row * pitch, 1, 1, 1) for row in range(rows) for column in range(columns)]


class SurveyCase(KernelCase):
    def setUp(self):
        super().setUp()
        if hasattr(self, "fixture"):
            self.fixture.plan_ground_polygon_layout_rs = ground_rows
            self.fixture.batch_table_corners_3d_rs = table_corners
            self.fixture.pack_roof_grid_rs = roof_grid
