"""House surface gates and response-only roof provenance, without a native launch."""
from __future__ import annotations

from copy import deepcopy
import json
import math
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from pvsyst_auto._response_compact import compact_house_response
from pvsyst_auto.api import simulation
from pvsyst_auto.api.schemas_scene import HouseTaskRequest
from pvsyst_auto.modeling.patch import compute_house_design_digest
from pvsyst_auto.workflows import house
from pvsyst_auto.workflows.house_auto import hydrate_house_auto_layout
from tests.unit.core.test_mcp_schema_budget import MAX_COMPACT_RESPONSE_BYTES
from tests.unit.workflows.test_roof_auto_layout import _seed_roof_workspace
from tests.unit.workflows.test_v076_roof_audit import AC, L_ROOF, apply


def _bad_vent():
    # The reverse owner must not hide the two same-way uses of edge 0 -> 1.
    return {
        "kind": "mesh", "name": "Bad Vent",
        "vertices": [[x, y, 1.123456789] for x, y in ((0, 0), (1, 0), (1, 1), (0, -1), (0, 1))],
        "triangles": [[0, 1, 2], [1, 0, 3], [0, 1, 4]],
    }


class HousePreflightTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.ws, self.components, self.store, cli = _seed_roof_workspace(Path(temp.name))
        self.cli = Mock(spec_set=cli)
        self.request = {
            "site_name": "RoofSite.SIT", "met_name": "RoofSite.MET",
            "pan_name": "RoofLab_450W.PAN", "ond_name": "RoofInv_50kW.OND",
            "new_project": "Audit.PRJ", "variant_name": "Rotated L", "year": 2024,
            "auto_layout": {
                "mode": "roof_flat_tilted", "roof": {"roof_polygon": deepcopy(L_ROOF)},
                "azimuth_deg": 18.5, "tilt_deg": 15.0, "pitch_m": 2.6, "modules_per_string": 12,
            },
            "obstacles": [deepcopy(AC)], "report_pdf": False,
        }

    def _run(self, request, **kwargs):
        return house.run_house_task(self.store, self.components, self.cli, request=request, **kwargs)

    def _explicit(self):
        return hydrate_house_auto_layout(self.store, self.components, self.request)[0]

    def _files(self):
        return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.ws.rglob("*") if p.is_file()}

    def _blocked(self, request, *, dry_run=False, resume=False):
        before = self._files()
        with (patch.object(house, "_save") as save,
              patch.object(self.store, "create_project") as project,
              patch.object(house, "create_house_pv_scene") as scene):
            result = self._run(request, dry_run=dry_run, confirm=not dry_run, resume=resume)
        self.assertEqual((result["status"], result["stage"]), ("blocked", "scene_topology"), result["issues"])
        save.assert_not_called()
        project.assert_not_called()
        scene.assert_not_called()
        self.assertEqual(self.cli.mock_calls, [])
        self.assertEqual(self._files(), before)
        issue, = result["issues"]
        return issue

    def _check_vent(self, issue, field="obstacles[1]"):
        self.assertEqual(issue["field"], field)
        self.assertEqual(issue["object_name"], "Bad Vent")
        self.assertEqual(issue["reason"], "repeated_oriented_edge")
        self.assertIn(f"{field} Bad Vent: repeated_oriented_edge", issue["message"])
        self.assertEqual(issue["topology"], {
            "object_name": "Bad Vent", "source_path": field, "reason": "repeated_oriented_edge",
            "face_indices": [0, 2],
            "bad_edges": [{"vertices": [0, 1], "coords": _bad_vent()["vertices"][:2], "face_indices": [0, 2]}],
        })

    def _checkpoint(self, request):
        # Stop after the real atomic initialized checkpoint and before any project write.
        with patch.object(self.store, "create_project", side_effect=ValueError("fixture pause")):
            result = self._run(request, dry_run=False, confirm=True, verbose=True)
        self.assertEqual((result["status"], result["phase"]), ("needs_attention", "initialized"))
        self.assertIn("fixture pause", result["issues"])
        self.assertEqual(self.cli.mock_calls, [])
        path = Path(result["artifacts"]["manifest"])
        return result, path, json.loads(path.read_text(encoding="utf-8"))

    def test_new_mesh_gate_precedes_planning_serialization_and_writes(self):
        for req in (self.request, self._explicit()):
            bad = {**req, "obstacles": [*req["obstacles"], _bad_vent()]}
            for dry_run in (True, False):
                with self.subTest(auto="auto_layout" in req, dry_run=dry_run):
                    self._check_vent(self._blocked(bad, dry_run=dry_run))
        explicit = self._explicit()
        meshes = explicit["house"]["meshes"]
        meshes.append({k: v for k, v in _bad_vent().items() if k != "kind"})
        self._check_vent(self._blocked(explicit), f"house.meshes[{len(meshes)-1}]")

    def test_gate_also_checks_six_decimal_welds(self):
        vent = {"kind": "mesh", "name": "Almost touching",
                "vertices": [[1, 1, 1], [2, 1, 1], [1, 2, 1], [0, 1, 1], [1, 0, 1], [1.0000001, 1, 1]],
                "triangles": [[0, 1, 2], [5, 3, 4]]}
        issue = self._blocked({**self._explicit(), "obstacles": [vent]})
        self.assertEqual((issue["reason"], issue["field"]), ("branching_boundary", "obstacles[0]"))

    def test_resume_blocks_bad_request_and_tampered_checkpoint_before_writes(self):
        explicit = self._explicit()
        _, path, saved = self._checkpoint(explicit)
        bad = {**explicit, "obstacles": [*explicit["obstacles"], _bad_vent()]}
        self._check_vent(self._blocked(bad, resume=True))
        saved["request"] = bad
        path.write_text(json.dumps(saved), encoding="utf-8")
        # A checkpoint-only edit and an identically tampered request must both fail.
        self._check_vent(self._blocked(explicit, resume=True))
        self._check_vent(self._blocked(bad, resume=True))
        self._check_vent(self._blocked(bad, dry_run=True, resume=True))

    def test_rotated_api_preview_is_compact_and_reversible(self):
        before = self._files()
        spec = HouseTaskRequest.model_validate(self.request)
        with (patch.object(simulation, "cli", return_value=self.cli),
              patch.object(simulation, "variant_store", return_value=self.store)):
            compact = simulation.pvsyst_run_house_task(spec=spec, dry_run=True)
            full = simulation.pvsyst_run_house_task(spec=spec, dry_run=True, verbose=True)
        self.assertEqual(compact["status"], "ready", compact["issues"])
        self.assertLess(len(json.dumps(compact).encode("utf-8")), MAX_COMPACT_RESPONSE_BYTES)
        self.assertEqual(compact["design_digest"], full["design_digest"])
        frame = compact["coordinate_frame"]
        self.assertEqual(frame["rotation_center_xy"], [80/6, 56/6])
        self.assertEqual((frame["rot_delta_deg"], frame["source_azimuth_deg"], frame["turn_enu_deg"]),
                         (18.5, 198.5, -18.5))
        self.assertTrue(frame["roundtrip_verified"])
        for point in L_ROOF:
            scene = apply(frame["forward"], point)
            self.assertLess(math.dist(point, apply(frame["inverse"], scene)), 1e-6)
        audit = compact["geometry_audit"]
        for group in ("roof_meshes", "obstacles", "pv_tables"):
            sample = audit[group][0]
            complete = full["geometry_audit"][group][0]
            self.assertTrue(complete["edges"])
            self.assertEqual(sample, {k: v for k, v in complete.items() if k != "edges"})
        self.assertEqual(audit["obstacles"][0]["name"], "AC")
        self.assertEqual(audit["counts"]["pv_tables"], len(full["plan"]["tables"]))
        self.assertEqual(self._files(), before)
        self.assertEqual(self.cli.mock_calls, [])

    def test_explicit_scene_uses_source_anchor_without_second_layout_rotation(self):
        request = self._explicit()
        before = deepcopy(request)
        explicit = self._run(request, dry_run=True)
        auto = self._run(self.request, dry_run=True)
        self.assertEqual(explicit["status"], "ready", explicit["issues"])
        frame = explicit["coordinate_frame"]
        self.assertEqual((frame["mode"], frame["rot_delta_deg"], frame["turn_enu_deg"]), ("explicit_scene", 0, -18.5))
        for group in ("roof_meshes", "obstacles", "pv_tables"):
            self.assertEqual(explicit["geometry_audit"][group][0], auto["geometry_audit"][group][0])
        self.assertEqual(request, before)
        self.assertEqual(explicit["design_digest"], auto["design_digest"])
        self.assertLess(len(json.dumps(explicit).encode("utf-8")), MAX_COMPACT_RESPONSE_BYTES)

    def test_verbose_run_and_resume_never_bind_or_save_diagnostics(self):
        request = {**self.request, "scene_import_method": "native", "wiring_mode": "existing"}
        original = deepcopy(request)
        explicit = self._explicit()
        preview = self._run(request, dry_run=True, verbose=True)
        digest = compute_house_design_digest(explicit, preview["plan"])
        stopped, path, saved = self._checkpoint(request)
        self.assertEqual(saved["schema"], 1)
        self.assertEqual(saved["request"], explicit)
        self.assertEqual(set(saved["guards"]), {"site", "met", "pan", "ond"})
        for key in ("coordinate_frame", "geometry_audit"):
            self.assertNotIn(f'"{key}"', path.read_text(encoding="utf-8"))
            self.assertEqual(stopped[key], preview[key])
        before = self._files()
        resumed = self._run(self.request, dry_run=True, resume=True)
        self.assertEqual(resumed["status"], "ready", resumed["issues"])
        self.assertTrue(resumed["coordinate_frame"]["roundtrip_verified"])
        self.assertTrue(resumed["geometry_audit"]["pv_tables"])
        for result in (preview, stopped, saved, resumed):
            self.assertEqual(result["design_digest"], digest)
        self.assertEqual(request, original)
        self.assertEqual(self._files(), before)
        self.assertEqual(self.cli.mock_calls, [])

    def test_large_verbose_audit_compacts_without_mutating_the_input(self):
        full = self._run(self.request, dry_run=True, verbose=True)
        tables = full["geometry_audit"]["pv_tables"]
        tables *= 100
        full["input_handoff"] = {"saved": {"payload": "x" * 20_000}}
        compact = compact_house_response(full)
        self.assertLess(len(json.dumps(compact).encode("utf-8")), MAX_COMPACT_RESPONSE_BYTES)
        self.assertEqual(compact["geometry_audit"]["counts"]["pv_tables"], len(tables))
        self.assertNotIn("edges", compact["geometry_audit"]["pv_tables"][0])
        self.assertTrue(compact_house_response(full, verbose=True)["geometry_audit"]["pv_tables"][0]["edges"])
        self.assertIn("input_handoff", full)
        self.assertIn("tables", full["plan"])
