"""Native dome VC0 binding and IAM regressions, using in-memory project bytes."""
from __future__ import annotations

from contextlib import contextmanager
import re
import unittest
from pathlib import Path
from unittest.mock import patch

from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.energy.dc import replace_iam_model
from pvsyst_auto.project.synthesize import synthesize_project_text, synthesize_variant_text
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.scene.dome import synthesize_ground_dome_shading


def _variant(mixed=True):
    planes = [{"id": i, "pair_orientation_id": j, "field_type": ft, "tilt_deg": 10, "azimuth_deg": az}
              for i, j, ft, az in ((1, 2, "Dome", 90), (2, 1, "DomeBackfaces", -90))]
    common = {"n_mod_serie": 12, "independent_mppt": False}
    arrays = ([dict(common, orientation_id=1, orientation_id_2=2, n_str_orient_1=43, n_string_ch=86)]
              if mixed else [dict(common, subarray_id=i, orientation_id=i, n_string_ch=43) for i in (1, 2)])
    scene = synthesize_ground_dome_shading(shed_count=43, module_columns=12)
    return synthesize_variant_text(variant_comment="1032 module ground dome", site_body=["NomF=Dome.SIT"], meteo_lines=["  PVObject_MeteoSimul=pvMeteo", "    NomF=Weather.MET", "  End of PVObject pvMeteo"],
                                   orientations=planes, subarrays=arrays, shading_lines=scene)


@contextmanager
def _store(vc0):
    store = VariantStore(Path.cwd(), ComponentStore(Path.cwd()))
    prj = synthesize_project_text(project_comment="Dome", met_name="Weather.MET", site_body=["NomF=Dome.SIT"])
    data = {Path("Dome.PRJ"): prj.encode(), Path("Dome.VC0"): vc0.encode()}
    with patch.object(store, "_path", side_effect=lambda p, v=None: Path(p).with_suffix("." + (v or "PRJ"))), \
            patch.object(store, "_read", side_effect=data.__getitem__):
        yield store


def _inspect(vc0):
    with _store(vc0) as store:
        return store.inspect_parameters("Dome.PRJ", "VC0")


class DomeVC0ReadbackTests(unittest.TestCase):
    def assert_verified(self, result, array_ids):
        binding = result["shading_scene"]["pv_bindings"]
        self.assertEqual(binding["issues"], [])
        self.assertEqual(binding["status"], "verified")
        self.assertFalse(binding["native_consumption_verified"])
        self.assertFalse(binding["source_geometry_verified"])
        self.assertEqual([(g["orientation_id"], g["scene_module_count"], g["electrical_module_count"],
                           g["subarray_ids"]) for g in binding["groups"]],
                         [(1, 516, 516, array_ids[0]), (2, 516, 516, array_ids[1])])
        self.assertEqual([t["module_count"] for t in binding["tables"]], [516, 516])

    def test_mixed_synthesized(self):
        text = _variant()
        self.assertIn("Flags2=$0021", text)
        result = _inspect(text)
        self.assertEqual(result["subarrays"][0]["iam"]["effective"], "component")
        self.assertNotIn("issue", result["subarrays"][0]["iam"])
        self.assert_verified(result, ([1], [1]))

    def test_no_stored_iam_and_edit_round_trip(self):
        text, n = re.subn(r"(?ms)^ +PVObject_IAM=pvIAM\r\n.*?^ +End of PVObject pvIAM\r\n", "", _variant())
        self.assertEqual(n, 1)
        self.assertEqual(_inspect(text)["subarrays"][0]["iam"],
                         {"effective": "component", "stored_model": None, "stored_ashrae_b0": None})
        lines = text.splitlines(keepends=True)
        for change, effective, expected in (({"mode": "ashrae", "ashrae_b0": 0.05}, "ashrae", "$0001"),
                                            ({"mode": "component"}, "component", "$0021")):
            bounds = VariantStore._sections(lines)[0][1]
            replace_iam_model(lines, bounds, change)
            self.assertIn("Flags2=" + expected + "\r\n", "".join(lines))
            result = _inspect("".join(lines))
            self.assertEqual(result["subarrays"][0]["iam"],
                             {"effective": effective, "stored_model": "Ashrae", "stored_ashrae_b0": 0.05})
            self.assert_verified(result, ([1], [1]))

    def test_public_inspection_and_project_handoff(self):
        from pvsyst_auto.api.engineering import pvsyst_project_handoff
        from pvsyst_auto.api.projects import pvsyst_get_variant_parameters

        with _store(_variant()) as store, patch("pvsyst_auto.api.context.variant_store", return_value=store), \
                patch("pvsyst_auto.api.engineering.variant_store", return_value=store):
            params = pvsyst_get_variant_parameters("Dome.PRJ", "VC0")
            handoff = pvsyst_project_handoff("Dome.PRJ", "VC0")
        self.assert_verified(params, ([1], [1]))
        self.assertNotEqual(handoff["status"], "blocked", handoff["issues"])
        self.assertEqual(handoff["saved"]["shading_scene"]["pv_bindings"], params["shading_scene"]["pv_bindings"])
        self.assertEqual(handoff["saved"]["subarrays"][0]["iam"], params["subarrays"][0]["iam"])

    def test_separate_subarrays(self):
        text = _variant(mixed=False)
        self.assertEqual(text.count("Flags2=$0020"), 2)
        result = _inspect(text)
        self.assertEqual([s["iam"]["effective"] for s in result["subarrays"]], ["component", "component"])
        self.assert_verified(result, ([1], [2]))

    def test_counts_and_unequal_string_split(self):
        for old, new, expected in (("NElemChamps=43", "NElemChamps=42", [(504, 516), (516, 516)]),
                                   ("NStrOrient1=43", "NStrOrient1=41", [(516, 492), (516, 540)])):
            with self.subTest(old=old):
                binding = _inspect(_variant().replace(old, new, 1))["shading_scene"]["pv_bindings"]
                self.assertEqual(binding["status"], "needs_review")
                self.assertTrue(any("scene module count" in s and "electrical module count" in s for s in binding["issues"]))
                self.assertEqual([(g["scene_module_count"], g["electrical_module_count"]) for g in binding["groups"]], expected)

    def test_multiple_pairs_do_not_hide_offsetting_count_errors(self):
        base = _variant()
        start = base.index("      PVObject_1=pvShdArrayDome")
        end = base.index("    End of ListeObjets", start)
        first = base[start:end].replace("NElemChamps=43", "NElemChamps=20")
        second = base[start:end].replace("NElemChamps=43", "NElemChamps=23")
        for old, new in ((1, 3), (2, 4)):
            for key in ("PVObject_", "NoObjCreated=", "NoPairField="):
                second = second.replace(key + str(old), key + str(new))
        def binding(a, b):
            text = (base[:start] + a + b + base[end:]).replace("list of=2 TShdObject", "list of=4 TShdObject")
            return _inspect(text)["shading_scene"]["pv_bindings"]
        self.assertEqual(binding(first, second)["status"], "verified")
        result = binding(first.replace("NElemChamps=20", "NElemChamps=21", 1),
                         second.replace("NElemChamps=23", "NElemChamps=22", 1))
        self.assertEqual(result["status"], "needs_review")
        self.assertTrue(all(g["scene_module_count"] == g["electrical_module_count"] for g in result["groups"]))
        self.assertTrue(any("paired dome module grids differ" in msg for msg in result["issues"]))

    def test_pairing_and_unsupported_mixtures(self):
        for old, new in (("NoPairField=2", "NoPairField=1"), ("IsMainField=False", "IsMainField=True"),
                         ("NoPairOrient=1", "NoPairOrient=2"), ("NoOrient=2\r\n      Panneau", "NoOrient=1\r\n      Panneau"),
                         ("PVObject_2=pvShdArrayDome", "PVObject_2=pvShdArrayTracker"),
                         ("PVObject_2=pvShdArrayDome", "PVObject_2=pvShdArrayTable"),
                         ("Flags2=$0021", "Flags2=$0020")):
            with self.subTest(old=old):
                text = _variant()
                self.assertIn(old, text)
                result = _inspect(text.replace(old, new, 1))["shading_scene"]["pv_bindings"]
                self.assertEqual(result["status"], "unsupported")
                self.assertTrue(result["issues"])

    def test_unknown_iam_flags_and_missing_orientation_still_rejected(self):
        for text in (_variant().replace("$0021", "$0022"), _variant().replace("$0021", "$0040"),
                     _variant().replace("      NoOrientation2=2\r\n", "")):
            lines = text.splitlines(keepends=True)
            bounds = VariantStore._sections(lines)[0][1]
            self.assertRegex(_inspect(text)["subarrays"][0]["iam"]["issue"], "Require the verified subarray Flags2")
            with self.assertRaisesRegex(ValueError, "Require the verified subarray Flags2"):
                replace_iam_model(lines, bounds, {"mode": "component"})
