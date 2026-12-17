"""Regression coverage for native variant transactions and strict MCP inputs."""
from pathlib import Path
import unittest
from unittest.mock import patch

from pydantic import ValidationError

from pvsyst_auto.api import projects
from pvsyst_auto.api.schemas_design import DesignDimensionsSpec
from pvsyst_auto.api.schemas_repower import DCCablingUpdates
from pvsyst_auto.api.schemas_scene import BifacialUpdates
from pvsyst_auto.project import bifacial, synthesize
from pvsyst_auto.project.variants import VariantStore


class VariantHygieneTests(unittest.TestCase):
    def setUp(self):
        pair = synthesize.synthesize_project_and_variant(variant_comment="Original")
        self.project = pair["prj_text"].encode()
        self.variant = pair["vc0_text"]

    def edit(self, text, **kwargs):
        """Exercise the public transaction, capturing candidate bytes instead of writing."""
        store = VariantStore(Path.cwd(), components=None)
        with (
            patch.object(store, "_path", side_effect=[Path("Case.PRJ"), Path("Case.VC0")]),
            patch.object(store, "_read", side_effect=[self.project, text.encode()]),
            patch.object(store, "_replace_checked", return_value="backup") as write,
        ):
            result = store.update_parameters("Case.PRJ", "VC0", **kwargs)
        candidate = write.call_args.args[2].decode() if write.called else text
        return result, candidate

    def test_rename_and_noop_control_preserve_results_but_real_edit_invalidates(self):
        cache = ("  VarList, list of=1 TVarSimul\r\n    VarSimul_1=E_Grid\r\n"
                 "      ValMonth=1.5,2.25\r\n    End of VarSimul=E_Grid\r\n  End of the List VarList\r\n")
        end = "End of PVObject pvVCalcul"
        warm = self.variant.replace(end, cache + end)
        for controls in ({}, {"ageing_enabled": False}):
            with self.subTest(controls=controls):
                result, edited = self.edit(warm, variant_name="New", **controls)
                self.assertNotIn("derived_cache", result)
                self.assertEqual(edited, warm.replace("Comment=Original", "Comment=New", 1))
        result, edited = self.edit(warm, variant_name="New", main_array_updates={"UFactor": 24})
        self.assertTrue(result["derived_cache"]["var_list_removed"])
        self.assertTrue(result["derived_cache"]["root_simulation_bit_cleared"])
        self.assertNotIn("VarList", edited)
        self.assertIn("UFactor=24.000", edited)

    def test_economics_removal_rejects_explicit_fields_even_defaults(self):
        for extra in ({"capex_total": 1}, {"capex_total": None}, {"annual_opex": 0}, {"currency": "USD"}):
            with self.subTest(extra=extra):
                with self.assertRaisesRegex(ValidationError, "no additional keys"):
                    projects.NativeEconomicsUpdates(mode="none", **extra)
                with self.assertRaisesRegex(ValueError, "no additional keys"):
                    self.edit(self.variant, native_economics_updates={"mode": "none", **extra})
        with patch.object(projects, "variant_call") as call:
            projects.pvsyst_update_variant_parameters(
                "Case.PRJ", "VC0", native_economics_updates=projects.NativeEconomicsUpdates(mode="none"),
            )
        self.assertEqual(call.call_args.args[-1], {"mode": "none"})

    def test_currency_echo_matches_serialized_code(self):
        for raw, expected in ((" eur ", "EUR"), ("", "USD")):
            with self.subTest(currency=raw):
                result, edited = self.edit(self.variant, native_economics_updates={"currency": raw, "capex_total": 100})
                self.assertEqual(result["native_economics"]["currency"], expected)
                self.assertIn(f"Currency={expected}\r\n", edited)

    def test_ageing_preserves_custom_flags_horizon_and_p50(self):
        text = synthesize.synthesize_project_and_variant(
            horizon={"mode": "points", "points": [[-180, 4], [-60, 10], [60, 9], [180, 4]]},
            p50_p90={"meteo_annual_variab_pct": 3.8},
        )["vc0_text"].replace("Flags2=$082A", "Flags2=$182A")
        update = {"simulation_year": 10, "annual_module_degradation_percent": 0.5}
        result, mounted = self.edit(text, ageing_updates=update)
        self.assertTrue(result["ageing"]["mounted"])
        self.assertIn("Flags2=$0010182A", mounted)
        _, disabled = self.edit(mounted, ageing_enabled=False)
        self.assertEqual(disabled, mounted.replace("Flags2=$0010182A", "Flags2=$182A"))
        self.assertIn("PVObject_Horizon=pvHorizon", disabled)
        self.assertIn("P50_P90=TP50_P90", disabled)

    def test_ageing_rejects_malformed_flags_and_non_grid_variants(self):
        for kwargs in ({"ageing_enabled": False},
                       {"ageing_updates": {"simulation_year": 3, "annual_module_degradation_percent": 0.4}}):
            for old, new, message in (
                ("Flags=$00100400", "Flags=bad", "main-array Flags"),
                ("Flags2=$082A", "Flags2=bad", "Flags2"),
                ("SystemType=Grid", "SystemType=Battery", "Grid variant"),
            ):
                with self.subTest(control=kwargs, field=old), self.assertRaisesRegex(ValueError, message):
                    self.edit(self.variant.replace(old, new), **kwargs)


class SchemaAndRenderingTests(unittest.TestCase):
    def test_shared_strict_numeric_and_extra_policy(self):
        for model, field, valid, args in (
            (BifacialUpdates, "ground_albedo", 0.4, {}),
            (DesignDimensionsSpec, "length_m", 10, {"width_m": 12}),
            (DCCablingUpdates, "value", 2, {"mode": "percent"}),
        ):
            with self.subTest(model=model.__name__):
                model(**args, **{field: valid})
                for invalid in (True, str(valid), float("inf"), float("nan")):
                    with self.assertRaises(ValidationError):
                        model(**args, **{field: invalid})
                with self.assertRaises(ValidationError):
                    model(**args, **{field: valid}, unsupported=1)

    def test_render_once_and_validate_public_inputs(self):
        with patch.object(synthesize, "_normalize_orientation", wraps=synthesize._normalize_orientation) as norm:
            synthesize.synthesize_project_and_variant()
            self.assertEqual(norm.call_count, 1)
        with self.assertRaises(ValueError):
            synthesize.synthesize_orientation_block({"tilt_deg": 95})
        with self.assertRaises(ValueError):
            bifacial.render_bifacial_block({"ground_albedo": -1})

        lines = [line + "\n" for line in synthesize.synthesize_orientation_block({})]
        with patch.object(bifacial, "normalize_bifacial_spec", wraps=bifacial.normalize_bifacial_spec) as norm:
            bifacial.replace_bifacial(lines, (0, len(lines) - 1), {"ground_albedo": 0.4})
            self.assertEqual(norm.call_count, 1)
        original = "".join(lines)
        bifacial.replace_bifacial(lines, (0, len(lines) - 1), {"ground_albedo": 0.6})
        self.assertEqual("".join(lines), original.replace("GroundAlbedo=0.400", "GroundAlbedo=0.600"))
