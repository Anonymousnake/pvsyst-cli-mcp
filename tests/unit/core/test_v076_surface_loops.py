"""Authored meshes and native geometry must agree on oriented surface boundaries."""
from __future__ import annotations

import json
import math
import unittest
from unittest.mock import patch

from pvsyst_auto.scene import _surface_topology as topology, author, mapping
from pvsyst_auto.scene._surface_topology import SceneValidationError, surface_loops, validate_scene_surfaces
from tests._fixtures import roof_mesh
from tests.unit.core import test_obstacles as fixtures


def _prism(*, flipped=False):
    # A fan over a serrated outline; the flipped face has two same-way seams.
    outline = [(0, 0), (6, 0), (6, 3), (4, 2.5), (3, 3), (2, 2.5), (0, 3)]
    n = len(outline)
    vertices = [[x, y, z] for z in (0, 1.123456789) for x, y in outline]
    top = [[n, n + i, n + i + 1] for i in range(1, n - 1)]
    if flipped:
        top[2].reverse()
    bottom = [[0, i + 1, i] for i in range(1, n - 1)]
    sides = []
    for i in range(n):
        j = (i + 1) % n
        sides.extend([[i, j, j + n], [i, j + n, i + n]])
    return {"name": "WingHang", "vertices": vertices, "triangles": top + bottom + sides}


def _sheet(name="RackPlane_01"):
    return {"name": name, "vertices": [[0, 0, 1], [1, 0, 1], [0, 1, 1]], "triangles": [[0, 1, 2]]}


class SurfaceLoopTests(unittest.TestCase):
    def test_flipped_serrated_prism_reports_both_original_seams(self):
        prism = _prism(flipped=True)
        with self.assertRaises(SceneValidationError) as ctx:
            validate_scene_surfaces({"kind": "mesh", "meshes": [_sheet(), prism]})
        exc = ctx.exception
        self.assertIsInstance(exc, ValueError)
        self.assertEqual((exc.object_name, exc.source_path), ("WingHang", "house.meshes[1]"))
        self.assertEqual(exc.reason, "repeated_oriented_edge")
        self.assertEqual(exc.face_indices, (1, 2, 3))
        self.assertEqual({tuple(e["vertices"]) for e in exc.bad_edges}, {(10, 7), (7, 11)})
        for edge in exc.bad_edges:
            self.assertEqual(edge["coords"], [prism["vertices"][i] for i in edge["vertices"]])
        data = exc.to_dict()
        self.assertEqual(json.loads(json.dumps(data, allow_nan=False)), data)
        self.assertEqual(data["face_indices"], [1, 2, 3])

    def test_same_way_cannot_hide_behind_reverse_cancellation(self):
        points = [[0, 0, 0], [1, 0, 0], [1, 1, 0], [0, -1, 0], [0, 1, 0]]
        with self.assertRaises(SceneValidationError) as ctx:
            surface_loops(points, [[0, 1, 2], [1, 0, 3], [0, 1, 4]], [], {})
        self.assertEqual(ctx.exception.reason, "repeated_oriented_edge")
        self.assertEqual(ctx.exception.face_indices, (0, 2))
        self.assertEqual(ctx.exception.bad_edges[0]["vertices"], [0, 1])

    def test_bow_tie_at_welded_vertex_keeps_all_incident_edges(self):
        points = [[0, 0, 0], [1, 0, 0], [0, 1, 0], [-1, 0, 0], [0, -1, 0], [0, 0, 0]]
        faces = [[0, 1, 2], [5, 3, 4]]
        raw = {"name": "Bow", "vertices": points, "faces": faces}
        with self.assertRaises(SceneValidationError) as ctx:
            validate_scene_surfaces(None, [{"kind": "tree"}, {"kind": "box"}, {"kind": "cylinder"}, raw])
        exc = ctx.exception
        self.assertEqual((exc.object_name, exc.source_path, exc.reason), ("Bow", "obstacles[3]", "branching_boundary"))
        self.assertEqual(exc.face_indices, (0, 1))
        self.assertEqual({tuple(e["vertices"]) for e in exc.bad_edges}, {(0, 1), (2, 0), (5, 3), (4, 5)})
        for edge in exc.bad_edges:
            self.assertEqual(edge["coords"], [points[i] for i in edge["vertices"]])

    def test_duplicate_coordinates_preserve_each_original_index_pair(self):
        points = [[0, 0, 0], [2, 0, 0], [0, 2, 0], [0, -1, 0], [0, 0, 0], [2, 0, 0]]
        faces = [[0, 1, 2], [4, 5, 3]]
        with self.assertRaises(SceneValidationError) as ctx:
            mapping._same_mesh(points, faces, points, faces)
        self.assertEqual([e["vertices"] for e in ctx.exception.bad_edges], [[0, 1], [4, 5]])
        with self.assertRaises(SceneValidationError) as ctx:
            surface_loops(points, faces, [], {}, original_indices=[10, 11, 12, 13, 14, 15])
        self.assertEqual([e["vertices"] for e in ctx.exception.bad_edges], [[10, 11], [14, 15]])
        self.assertTrue(all(e["coords"] == points[:2] for e in ctx.exception.bad_edges))

    def test_bad_faces_and_collapsed_loop(self):
        for reason, points in [
            ("degenerate_face", [[0, 0, 0], [1, 0, 0], [2, 0, 0]]),
            ("degenerate_face", [[0, 0, 0], [1, 0, 0], [0, 0, 0]]),
            ("non_planar_face", [[0, 0, 0], [1, 0, 0], [1, 1, 1], [0, 1, 0]]),
            ("collapsed_boundary", [[0, 0, 0], [1, 0, 0], [1, 0.000001, 0], [0, 0.000001, 0]]),
        ]:
            with self.subTest(reason=reason), self.assertRaises(SceneValidationError) as ctx:
                surface_loops(points, [list(range(len(points)))], [], {})
            exc = ctx.exception
            self.assertEqual((exc.reason, exc.face_indices), (reason, (0,)))
            self.assertEqual(len(exc.bad_edges), len(points))

    def test_open_boundary_reports_chain_without_requiring_solid(self):
        # A closed input face always supplies balanced degrees. Exercise a
        # broken residual chain at the edge-walk boundary, not an open sheet.
        part = _sheet()
        trace = topology._Source(part["vertices"], part["triangles"], None, part["name"], "house.meshes[0]")
        with self.assertRaises(SceneValidationError) as ctx:
            topology._boundary_loops(part["vertices"], {(0, 1): (0, 0), (1, 2): (0, 1)}, trace)
        self.assertEqual(ctx.exception.reason, "open_boundary")
        self.assertEqual([e["vertices"] for e in ctx.exception.bad_edges], [[0, 1], [1, 2]])

    def test_ambiguous_plane_and_independent_objects(self):
        parts = []
        for i, z in enumerate((0, 3e-5, 1.5e-5)):
            part = _sheet(f"Face{i}")
            for point in part["vertices"]:
                point[2] = z
            parts.append(part)
        self.assertEqual(validate_scene_surfaces({"kind": "mesh", "meshes": parts})["validated_mesh_count"], 3)
        planes, buckets = [], {}
        with self.assertRaises(SceneValidationError) as ctx:
            for part in parts:
                surface_loops(part["vertices"], part["triangles"], planes, buckets)
        self.assertEqual(ctx.exception.reason, "ambiguous_coincident_planes")

    def test_sheet_obstacle_and_retriangulated_prism(self):
        prism = _prism()
        house = {"kind": "mesh", "meshes": [_sheet()]}
        self.assertEqual(validate_scene_surfaces(house, [{"kind": "mesh", **prism}, {"kind": "tree"}]),
                         {"validated_mesh_count": 2, "validated_objects": ["RackPlane_01", "WingHang"]})
        self.assertEqual(validate_scene_surfaces(None), {"validated_mesh_count": 0, "validated_objects": []})
        points, faces = prism["vertices"], prism["triangles"]
        alternate = faces[:10] + [[0, 1, 7], [1, 8, 7]] + faces[12:]
        self.assertEqual(mapping._same_mesh(points, faces, points, alternate), 0)
        self.assertEqual(mapping._same_mesh(points, faces, points, [list(range(7, 14))] + faces[5:]), 0)
        self.assertEqual(mapping._surface_loops(points, faces, [], {}), surface_loops(points, faces, [], {}))
        moved = [[x, y, z + 3e-5] for x, y, z in points]
        self.assertIsNone(mapping._same_mesh(points, faces, moved, faces))
        self.assertEqual((mapping.COORD_TOL, mapping.NORMAL_TOL), (2e-5, 1e-7))

    def test_early_profile_rejections_keep_legacy_codes_and_exact_corners(self):
        mesh = _sheet()
        mesh["vertices"][2] = [2.123456789, 0, 1]
        with self.assertRaises(author.SceneValidationError) as ctx:
            author.house_profile({"kind": "mesh", "meshes": [mesh]})
        diag, = ctx.exception.diagnostics
        self.assertEqual((diag["code"], diag["reason"]), ("triangle_geometry", "degenerate_face"))
        self.assertEqual(diag["bad_edges"][1]["coords"][1], mesh["vertices"][2])
        duplicate = _sheet()
        duplicate["triangles"] *= 2
        with self.assertRaises(author.SceneValidationError) as ctx:
            author.obstacle_profiles([{"kind": "mesh", **duplicate}])
        diag, = ctx.exception.diagnostics
        self.assertEqual((diag["code"], diag["source_path"], diag["reason"]),
                         ("obstacle_invalid", "obstacles[0]", "repeated_oriented_edge"))
        self.assertEqual(diag["face_indices"], [0, 1])

    def test_real_author_preflight_no_serialization_or_files(self):
        fixture = fixtures.ObstaclePipelineTests()
        self.addCleanup(fixture.doCleanups)
        ws, components, store = fixture._setup_ws()
        roof = roof_mesh("MainRoof", 0, 0, 25)
        request = dict(project="Demo.PRJ", variant="VC0", output_name="Invalid.pvc2", module_geometry=fixtures.MG,
                       house={"kind": "mesh", "meshes": [roof]},
                       layout={"tables": [{"name": f"Row{i}", "roof_mesh": "MainRoof", "module_rows": 2,
                                           "module_columns": 6, "orientation": "landscape", "row_spacing_m": 0,
                                           "column_spacing_m": 0, "origin_m": [1, y, y * math.tan(math.radians(25)) + 0.3]}
                                          for i, y in enumerate((1, 6))]})
        valid = author.create_house_pv_scene(store, components, dry_run=True, **request)
        self.assertEqual(valid["status"], "ready", valid)
        bad = _prism(flipped=True)
        before = {p: p.read_bytes() if p.is_file() else None for p in ws.rglob("*")}
        with patch.object(author, "build_scene", wraps=author.build_scene) as build:
            for dry_run in (True, False):
                for path, changes in [("house.meshes[1]", {"house": {"kind": "mesh", "meshes": [roof, bad]}}),
                                      ("obstacles[0]", {"obstacles": [{"kind": "mesh", **bad}]})]:
                    with self.subTest(dry_run=dry_run, path=path):
                        out = author.create_house_pv_scene(store, components, dry_run=dry_run, **{**request, **changes})
                        self.assertEqual((out["status"], out["stage"], out["artifacts"]), ("blocked", "preflight", {}))
                        diag, = out["diagnostics"]
                        self.assertEqual((diag["object_name"], diag["source_path"], diag["reason"]),
                                         ("WingHang", path, "repeated_oriented_edge"))
                        self.assertEqual(diag["bad_edges"][0]["coords"][0][2], 1.123456789)
                        self.assertEqual(before, {p: p.read_bytes() if p.is_file() else None for p in ws.rglob("*")})
            # Only the six-decimal profile welds these two distinct vertices.
            almost = {"kind": "mesh", "name": "Almost",
                      "vertices": [[1, 0, 0], [2, 0, 0], [1, 1, 0], [1.0000001, 0, 0], [0, 0, 0], [1, -1, 0]],
                      "triangles": [[0, 1, 2], [3, 4, 5]]}
            self.assertEqual(validate_scene_surfaces(None, [almost])["validated_mesh_count"], 1)
            out = author.create_house_pv_scene(store, components, dry_run=False, obstacles=[almost], **request)
            diag, = out["diagnostics"]
            self.assertEqual(diag["reason"], "branching_boundary")
            self.assertIn(almost["vertices"][3], [pt for e in diag["bad_edges"] for pt in e["coords"]])
            self.assertEqual(before, {p: p.read_bytes() if p.is_file() else None for p in ws.rglob("*")})
            build.assert_not_called()
