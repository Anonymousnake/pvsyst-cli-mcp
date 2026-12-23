"""Unit tests for Wave 5 CdTe thin-film PAN synthesis, legacy 72-cell full-cell detection, and artifact SHA-256 hashes."""
from __future__ import annotations

import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from pvsyst_auto._response_compact import compact_component_response
from pvsyst_auto.components.builder import build_sourced_component
from pvsyst_auto.components.source_evidence import cited_pan_technology
from pvsyst_auto.components.store import ComponentStore


def _decl(field: str, value: float, unit: str, excerpt: str, *, source_id: str = "ds",
          val_text: str | None = None, unit_text: str | None = None) -> dict:
    return {
        "field": field,
        "value": value,
        "unit": unit,
        "source_id": source_id,
        "excerpt": excerpt,
        "source_value_text": val_text if val_text is not None else str(value),
        "source_unit_text": unit if unit_text is None else unit_text,
    }


def _fs395_payload(material_phrase: str = "CdTe thin-film", *, include_temp_coeffs: bool = True,
                   model: str = "FS-395-PLUS") -> tuple[dict, list[dict]]:
    body = (
        f"First Solar {model} {material_phrase} photovoltaic module. "
        "PNom 95 W, Vmp 45.8 V, Imp 2.08 A, Voc 58.0 V, ISC 2.29 A, "
        "Width 600 mm, Height 1200 mm, Depth 6.8 mm, Weight 12 kg, "
        "muPmpReq -0.29 %/degC, muVocSpec -0.28 %/degC, MuISC 0.04 %/degC, VMaxIEC 1000 V."
    )
    sources = {
        "ds": {
            "kind": "manufacturer",
            "title": f"First Solar {model} Datasheet",
            "locator": f"{model}.pdf",
            "model": model,
            "text": body,
        }
    }
    decls = [
        _decl("PNom", 95, "W", "PNom 95 W"),
        _decl("Vmp", 45.8, "V", "Vmp 45.8 V"),
        _decl("Imp", 2.08, "A", "Imp 2.08 A"),
        _decl("Voc", 58.0, "V", "Voc 58.0 V"),
        _decl("ISC", 2.29, "A", "ISC 2.29 A"),
        _decl("Width", 600, "mm", "Width 600 mm"),
        _decl("Height", 1200, "mm", "Height 1200 mm"),
        _decl("Depth", 6.8, "mm", "Depth 6.8 mm"),
        _decl("Weight", 12, "kg", "Weight 12 kg"),
        _decl("VMaxIEC", 1000, "V", "VMaxIEC 1000 V"),
    ]
    if include_temp_coeffs:
        decls.extend([
            _decl("muPmpReq", -0.29, "pct_per_degC", "muPmpReq -0.29 %/degC", unit_text="%/degC"),
            _decl("muVocSpec", -0.28, "pct_per_degC", "muVocSpec -0.28 %/degC", unit_text="%/degC"),
            _decl("MuISC", 0.04, "pct_per_degC", "MuISC 0.04 %/degC", unit_text="%/degC"),
        ])
    return sources, decls


class Wave5CdTeAndLegacyPanTests(unittest.TestCase):
    def test_fs395_cdte_preview_creation_and_artifact_hashes(self):
        sources, decls = _fs395_payload()
        with TemporaryDirectory() as td:
            store = ComponentStore(Path(td))
            preview = build_sourced_component(
                store,
                component_type="PAN",
                new_name="FirstSolar_FS395.PAN",
                manufacturer="First Solar",
                model="FS-395-PLUS",
                sources=sources,
                declarations=decls,
                dry_run=True,
                verbose=False,
            )
            self.assertEqual(preview["status"], "needs_review", preview.get("issues"))
            self.assertEqual(preview["issues"], [])
            self.assertTrue(preview["synthesized"])
            self.assertEqual(preview["defaulted_fields"]["NCelS"]["value"], 68)
            self.assertIn("CdTe thin-film", preview["defaulted_fields"]["NCelS"]["reason"])
            self.assertEqual(preview["defaulted_fields"]["NCelP"]["value"], 1)
            self.assertEqual(preview["defaulted_fields"]["NDiode"]["value"], 1)
            self.assertNotIn("component_sha256", preview["artifacts"])
            self.assertNotIn("source_record_sha256", preview["artifacts"])

            blocked_ack = build_sourced_component(
                store,
                component_type="PAN",
                new_name="FirstSolar_FS395.PAN",
                manufacturer="First Solar",
                model="FS-395-PLUS",
                sources=sources,
                declarations=decls,
                dry_run=False,
                acknowledge_inherited_model=False,
                verbose=False,
            )
            self.assertEqual(blocked_ack["status"], "blocked")
            self.assertFalse(blocked_ack["component_created"])
            self.assertNotIn("component_sha256", blocked_ack["artifacts"])
            self.assertNotIn("source_record_sha256", blocked_ack["artifacts"])
            meta = preview["synthesized_metadata"]
            self.assertEqual(meta["cell_technology"], "cdte")
            self.assertEqual(meta["cell_technology_source"], "technol=mtCdTe")
            self.assertEqual(meta["iam_mode"], "Ashrae")
            self.assertFalse(meta["single_diode"]["fallback"])
            self.assertFalse(meta["single_diode"]["gamma_window_fallback"])
            self.assertTrue(0.95 <= meta["single_diode"]["Gamma"] <= 1.45)

            created = build_sourced_component(
                store,
                component_type="PAN",
                new_name="FirstSolar_FS395.PAN",
                manufacturer="First Solar",
                model="FS-395-PLUS",
                sources=sources,
                declarations=decls,
                dry_run=False,
                acknowledge_inherited_model=True,
                verbose=False,
            )
            self.assertTrue(created["component_created"], created.get("issues"))
            self.assertEqual(created["stage"], "created")
            pan_path = Path(created["artifacts"]["component"])
            manifest_path = Path(created["artifacts"]["source_record"])
            self.assertTrue(pan_path.is_file())
            self.assertTrue(manifest_path.is_file())

            # BLIND-024b: both component and source-record SHA-256 digests exposed in compact verbose=False response
            pan_bytes = pan_path.read_bytes()
            manifest_bytes = manifest_path.read_bytes()
            expected_pan_sha = hashlib.sha256(pan_bytes).hexdigest()
            expected_manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
            self.assertEqual(created["artifacts"]["component_sha256"], expected_pan_sha)
            self.assertEqual(created["artifacts"]["source_record_sha256"], expected_manifest_sha)

            pan_text = pan_bytes.decode("utf-8")
            for token in (
                "Technol=mtCdTe",
                "NCelS=68",
                "NCelP=1",
                "NDiode=1",
                "D2MuTau=0.0",
                "SubModuleLayout=slInLength",
                "IAMMode=Ashrae",
                "B0_IAM=0.050",
            ):
                self.assertIn(token, pan_text)

            inspected = store.inspect("PAN", "FirstSolar_FS395.PAN")
            self.assertEqual(inspected["structural_errors"], [])
            self.assertEqual(inspected["known_value_errors"], [])
            self.assertEqual(inspected["warnings"], [])
            self.assertEqual(inspected["electrical"]["fields"]["Technol"]["value"], "mtCdTe")
            self.assertEqual(inspected["source_evidence"]["classification"], "exact_model_reconstruction")
            self.assertEqual(inspected["source_evidence"]["field_status"]["Technol"], "cited_exact_model")

            # Verify verbose=True creation also preserves both SHA-256 hashes in artifacts
            created_v = build_sourced_component(
                store,
                component_type="PAN",
                new_name="FirstSolar_FS395_V.PAN",
                manufacturer="First Solar",
                model="FS-395-PLUS",
                sources=sources,
                declarations=decls,
                dry_run=False,
                acknowledge_inherited_model=True,
                verbose=True,
            )
            self.assertTrue(created_v["component_created"], created_v.get("issues"))
            self.assertEqual(
                created_v["artifacts"]["component_sha256"],
                hashlib.sha256(Path(created_v["artifacts"]["component"]).read_bytes()).hexdigest(),
            )
            self.assertEqual(
                created_v["artifacts"]["source_record_sha256"],
                hashlib.sha256(Path(created_v["artifacts"]["source_record"]).read_bytes()).hexdigest(),
            )

    def test_cdte_defaults_when_temp_coeffs_omitted_and_material_synonyms(self):
        for phrase in ("CdTe", "CdS/CdTe", "mtCdTe", "cadmium telluride", "cadmium-telluride", "碲化镉"):
            with self.subTest(phrase=phrase), TemporaryDirectory() as td:
                sources, decls = _fs395_payload(phrase, include_temp_coeffs=False)
                res = build_sourced_component(
                    ComponentStore(Path(td)),
                    component_type="PAN",
                    new_name="FS395_Min.PAN",
                    manufacturer="First Solar",
                    model="FS-395-PLUS",
                    sources=sources,
                    declarations=decls,
                    dry_run=True,
                    verbose=True,
                )
                self.assertEqual(res["issues"], [], res)
                defaults = res["defaulted_fields"]
                self.assertEqual(defaults["NCelS"]["value"], 68)
                self.assertEqual(defaults["NCelP"]["value"], 1)
                self.assertEqual(defaults["NDiode"]["value"], 1)
                self.assertAlmostEqual(defaults["muPmpReq"]["value"], -0.29)
                self.assertAlmostEqual(defaults["muVocSpec"]["value"], round(-0.28 * 58.0 * 10.0, 2))
                for key in ("NCelS", "NCelP", "NDiode", "muPmpReq", "muVocSpec"):
                    self.assertIn("CdTe thin-film", defaults[key]["reason"])
                self.assertEqual(res["source_evidence"]["field_status"]["Technol"], "cited_exact_model")

    def test_series6_high_voltage_cdte_derives_256_cells(self):
        model = "FS-6420"
        body = (
            f"First Solar Series 6 {model} Cadmium Telluride thin-film module. "
            "PNom 420 W, Vmp 179.0 V, Imp 2.35 A, Voc 218.0 V, ISC 2.54 A, "
            "Width 1232 mm, Height 2009 mm, Depth 49 mm, Weight 34.5 kg, "
            "muPmpReq -0.32 %/degC, muVocSpec -0.28 %/degC, MuISC 0.04 %/degC, VMaxIEC 1500 V."
        )
        sources = {
            "ds": {
                "kind": "manufacturer",
                "title": "First Solar Series 6 FS-6420 Datasheet",
                "locator": "FS-6420.pdf",
                "model": model,
                "text": body,
            }
        }
        decls = [
            _decl("PNom", 420, "W", "PNom 420 W"),
            _decl("Vmp", 179.0, "V", "Vmp 179.0 V"),
            _decl("Imp", 2.35, "A", "Imp 2.35 A"),
            _decl("Voc", 218.0, "V", "Voc 218.0 V"),
            _decl("ISC", 2.54, "A", "ISC 2.54 A"),
            _decl("Width", 1232, "mm", "Width 1232 mm"),
            _decl("Height", 2009, "mm", "Height 2009 mm"),
            _decl("Depth", 49, "mm", "Depth 49 mm"),
            _decl("Weight", 34.5, "kg", "Weight 34.5 kg"),
            _decl("muPmpReq", -0.32, "pct_per_degC", "muPmpReq -0.32 %/degC", unit_text="%/degC"),
            _decl("muVocSpec", -0.28, "pct_per_degC", "muVocSpec -0.28 %/degC", unit_text="%/degC"),
            _decl("MuISC", 0.04, "pct_per_degC", "MuISC 0.04 %/degC", unit_text="%/degC"),
            _decl("VMaxIEC", 1500, "V", "VMaxIEC 1500 V"),
        ]
        with TemporaryDirectory() as td:
            res = build_sourced_component(
                ComponentStore(Path(td)),
                component_type="PAN",
                new_name="FirstSolar_FS6420.PAN",
                manufacturer="First Solar",
                model=model,
                sources=sources,
                declarations=decls,
                dry_run=True,
                verbose=True,
            )
            self.assertEqual(res["issues"], [], res)
            self.assertEqual(res["defaulted_fields"]["NCelS"]["value"], 256)
            self.assertEqual(res["defaulted_fields"]["NCelP"]["value"], 1)
            self.assertEqual(res["defaulted_fields"]["NDiode"]["value"], 1)
            self.assertIn("Technol=mtCdTe", res["diff"])
            self.assertIn("NCelS=256", res["diff"])
            self.assertIn("SubModuleLayout=slInLength", res["diff"])
            self.assertIn("IAMMode=Ashrae", res["diff"])
            self.assertIn("B0_IAM=0.050", res["diff"])
            self.assertFalse(res["synthesized_metadata"]["single_diode"]["fallback"])

            # Explicit NCelS on CdTe overrides Voc/0.85 derivation and is not marked defaulted
            sources_exp = {"ds": {**sources["ds"], "text": body + " NCelS 250 cells."}}
            decls_exp = [*decls, _decl("NCelS", 250, "cells", "NCelS 250 cells")]
            res_exp = build_sourced_component(
                ComponentStore(Path(td)),
                component_type="PAN",
                new_name="FirstSolar_FS6420_Exp.PAN",
                manufacturer="First Solar",
                model=model,
                sources=sources_exp,
                declarations=decls_exp,
                dry_run=True,
                verbose=True,
            )
            self.assertEqual(res_exp["issues"], [], res_exp)
            self.assertNotIn("NCelS", res_exp["defaulted_fields"])
            self.assertIn("NCelS=250", res_exp["diff"])

    def test_material_conflict_unsupported_and_cis_still_blocked(self):
        def _prov(source_id: str = "ds", model: str = "FS-395-PLUS", match: bool = True) -> list[dict]:
            return [{"kind": "manufacturer", "sourceID": source_id, "model": model, "reference_match": match}]

        # Conflicting silicon + CdTe or CIS + CdTe must return (None, [])
        for conflict in (
            "Monocrystalline silicon and CdTe hybrid module",
            "Polycrystalline CdTe thin-film",
            "TOPCon CdTe tandem",
            "CIGS and CdTe thin-film",
        ):
            with self.subTest(conflict=conflict):
                srcs = {"ds": {"title": "FS-395-PLUS", "text": conflict}}
                self.assertEqual(cited_pan_technology(_prov(), srcs, "FS-395-PLUS"), (None, []))

        # Two separate sources disagreeing (mono vs CdTe)
        srcs_split = {
            "s1": {"title": "Spec A", "text": "Monocrystalline silicon module"},
            "s2": {"title": "Spec B", "text": "CdTe thin-film module"},
        }
        prov_split = _prov("s1") + _prov("s2")
        self.assertEqual(cited_pan_technology(prov_split, srcs_split, "FS-395-PLUS"), (None, []))

        # Unsupported semiconductors remain blocked
        for blocked_text in (
            "Amorphous silicon thin-film",
            "非晶硅薄膜组件",
            "Perovskite tandem solar module",
            "GaAs high-efficiency cell",
            "Unverified semiconductor photovoltaic module",
            "CdTe and perovskite tandem",
        ):
            with self.subTest(blocked_text=blocked_text):
                srcs = {"ds": {"title": "FS-395-PLUS", "text": blocked_text}}
                self.assertEqual(cited_pan_technology(_prov(), srcs, "FS-395-PLUS"), (None, []))

        # Non-exact-model CdTe mention must not fall back to mtSiMono
        for text in ("cadmium telluride module", "碲化镉组件", "CdTe thin-film"):
            with self.subTest(non_exact=text):
                srcs = {"ds": {"title": "Brochure", "text": text}}
                self.assertEqual(cited_pan_technology(_prov(match=False), srcs, "FS-395-PLUS"), (None, []))

        # Preflight message mentions CdTe thin-film on conflict
        sources, decls = _fs395_payload("monocrystalline silicon and CdTe")
        with TemporaryDirectory() as td:
            blocked = build_sourced_component(
                ComponentStore(Path(td)),
                component_type="PAN",
                new_name="Conflict.PAN",
                manufacturer="First Solar",
                model="FS-395-PLUS",
                sources=sources,
                declarations=decls,
                dry_run=True,
            )
            self.assertEqual(blocked["status"], "blocked")
            self.assertEqual(blocked["issues"][0]["field"], "Technol")
            self.assertIn("CdTe thin-film", blocked["issues"][0]["message"])

        # CIS/CIGS must remain blocked via CISSynthesisBlocked
        cis_sources, cis_decls = _fs395_payload("CIGS thin-film", model="SF170-S")
        with TemporaryDirectory() as td:
            cis_blocked = build_sourced_component(
                ComponentStore(Path(td)),
                component_type="PAN",
                new_name="SolarFrontier_SF170.PAN",
                manufacturer="Solar Frontier",
                model="SF170-S",
                sources=cis_sources,
                declarations=cis_decls,
                dry_run=True,
            )
            self.assertEqual(cis_blocked["status"], "blocked")
            self.assertEqual(cis_blocked["issues"][0]["field"], "Technol")
            self.assertIn("CIS/CIGS", cis_blocked["issues"][0]["message"])
            self.assertIn("synthesis_diagnostics", cis_blocked)

    def test_legacy_72_cell_poly_and_modern_half_cut_ncelp_heuristic(self):
        def _run_pan(*, manufacturer: str, model: str, material: str, pnom: float, vmp: float,
                     imp: float, voc: float, isc: float, ncels: int | None = 72,
                     width_mm: float = 992, height_mm: float = 1956, cell_technology: str = "auto") -> dict:
            ncels_txt = f", NCelS {ncels} cells" if ncels is not None else ""
            body = (
                f"{manufacturer} {model} {material} module. "
                f"PNom {pnom} W, Vmp {vmp} V, Imp {imp} A, Voc {voc} V, ISC {isc} A, "
                f"Width {width_mm} mm, Height {height_mm} mm{ncels_txt}."
            )
            sources = {
                "ds": {
                    "kind": "manufacturer",
                    "title": f"{manufacturer} {model} Datasheet",
                    "locator": f"{model}.pdf",
                    "model": model,
                    "text": body,
                }
            }
            decls = [
                _decl("PNom", pnom, "W", f"PNom {pnom} W"),
                _decl("Vmp", vmp, "V", f"Vmp {vmp} V"),
                _decl("Imp", imp, "A", f"Imp {imp} A"),
                _decl("Voc", voc, "V", f"Voc {voc} V"),
                _decl("ISC", isc, "A", f"ISC {isc} A"),
                _decl("Width", width_mm, "mm", f"Width {width_mm} mm"),
                _decl("Height", height_mm, "mm", f"Height {height_mm} mm"),
            ]
            if ncels is not None:
                decls.append(_decl("NCelS", ncels, "cells", f"NCelS {ncels} cells"))
            with TemporaryDirectory() as td:
                return build_sourced_component(
                    ComponentStore(Path(td)),
                    component_type="PAN",
                    new_name="Case.PAN",
                    manufacturer=manufacturer,
                    model=model,
                    sources=sources,
                    declarations=decls,
                    cell_technology=cell_technology,
                    dry_run=True,
                    verbose=True,
                )

        # Lubi LE24P325: 72-cell full-cell poly-Si (325 W, ISC=9.06 A) -> NCelP=1, slInLength
        lubi = _run_pan(
            manufacturer="Lubi", model="LE24P325", material="polycrystalline silicon",
            pnom=325, vmp=37.4, imp=8.70, voc=45.6, isc=9.06, ncels=72,
        )
        self.assertEqual(lubi["issues"], [], lubi)
        self.assertEqual(lubi["defaulted_fields"]["NCelP"]["value"], 1)
        self.assertIn("legacy full-cell", lubi["defaulted_fields"]["NCelP"]["reason"])
        self.assertIn("NCelP=1", lubi["diff"])
        self.assertIn("SubModuleLayout=slInLength", lubi["diff"])

        # 72-cell full-cell mono-Si 350 W with ISC < 10.5 A -> NCelP=1, slInLength
        mono_72_full = _run_pan(
            manufacturer="SunWorld", model="SW350M", material="monocrystalline silicon",
            pnom=350, vmp=38.5, imp=9.10, voc=47.2, isc=9.60, ncels=72,
        )
        self.assertEqual(mono_72_full["issues"], [], mono_72_full)
        self.assertEqual(mono_72_full["defaulted_fields"]["NCelP"]["value"], 1)
        self.assertIn("SubModuleLayout=slInLength", mono_72_full["diff"])

        # 72-cell poly-Si 380 W (<= 385 W even with ISC >= 10.5 A) -> NCelP=1, slInLength
        poly_380 = _run_pan(
            manufacturer="PolySolar", model="PS380P", material="polycrystalline silicon",
            pnom=380, vmp=39.0, imp=9.75, voc=47.8, isc=10.60, ncels=72,
        )
        self.assertEqual(poly_380["issues"], [], poly_380)
        self.assertEqual(poly_380["defaulted_fields"]["NCelP"]["value"], 1)
        self.assertIn("SubModuleLayout=slInLength", poly_380["diff"])

        # Modern 550 W / 72-cell half-cut mono-Si (ISC=13.9 A) -> NCelP=2, slTwinHalfCells
        modern_550 = _run_pan(
            manufacturer="LONGi", model="LR5-72HPH-550M", material="monocrystalline silicon",
            pnom=550, vmp=41.95, imp=13.12, voc=49.80, isc=13.90, ncels=72, width_mm=1134, height_mm=2278,
        )
        self.assertEqual(modern_550["issues"], [], modern_550)
        self.assertEqual(modern_550["defaulted_fields"]["NCelP"]["value"], 2)
        self.assertIn("NCelP=2", modern_550["diff"])
        self.assertIn("SubModuleLayout=slTwinHalfCells", modern_550["diff"])

        # Modern 380 W / 72-cell mono-Si with high ISC (>= 10.5 A) -> NCelP=2, slTwinHalfCells
        modern_380_hi_isc = _run_pan(
            manufacturer="ModernSolar", model="MS380M", material="monocrystalline silicon",
            pnom=380, vmp=37.2, imp=10.22, voc=44.8, isc=10.80, ncels=72,
        )
        self.assertEqual(modern_380_hi_isc["issues"], [], modern_380_hi_isc)
        self.assertEqual(modern_380_hi_isc["defaulted_fields"]["NCelP"]["value"], 2)
        self.assertIn("SubModuleLayout=slTwinHalfCells", modern_380_hi_isc["diff"])

        # Model half-cut hints (or NCelS >= 96) override legacy heuristic even at <= 385 W / poly
        for hint_model in ("JKM370M-60HL4", "CS3U-375P-HC", "Mod-144-370", "Poly-Half-Cut-330"):
            with self.subTest(hint_model=hint_model):
                hc = _run_pan(
                    manufacturer="HintCo", model=hint_model, material="polycrystalline silicon",
                    pnom=330, vmp=37.4, imp=8.83, voc=45.6, isc=9.25, ncels=72,
                )
                self.assertEqual(hc["issues"], [], hc)
                self.assertEqual(hc["defaulted_fields"]["NCelP"]["value"], 2)
                self.assertIn("SubModuleLayout=slTwinHalfCells", hc["diff"])

        high_ncels = _run_pan(
            manufacturer="CellCo", model="CC-380M", material="monocrystalline silicon",
            pnom=380, vmp=55.5, imp=6.85, voc=66.8, isc=7.25, ncels=108,
        )
        self.assertEqual(high_ncels["issues"], [], high_ncels)
        self.assertEqual(high_ncels["defaulted_fields"]["NCelP"]["value"], 2)
        self.assertIn("SubModuleLayout=slTwinHalfCells", high_ncels["diff"])

        # Legacy 120W 36-cell module with "120W" in model name is NOT falsely treated as 120 half-cut cells
        legacy_120w = _run_pan(
            manufacturer="ClassicSolar", model="CS-120W", material="polycrystalline silicon",
            pnom=120, vmp=17.5, imp=6.86, voc=21.6, isc=7.45, ncels=36, width_mm=670, height_mm=1190,
        )
        self.assertEqual(legacy_120w["issues"], [], legacy_120w)
        self.assertEqual(legacy_120w["defaulted_fields"]["NCelP"]["value"], 1)
        self.assertIn("SubModuleLayout=slInLength", legacy_120w["diff"])

    def test_compact_component_response_preserves_artifact_hashes(self):
        payload = {
            "status": "needs_review",
            "stage": "created",
            "dry_run": False,
            "component_created": True,
            "artifacts": {
                "component": "/tmp/FS395.PAN",
                "source_record": "/tmp/FS395.PAN.sources.json",
                "component_sha256": "a" * 64,
                "source_record_sha256": "b" * 64,
            },
            "diff": "+line\n" * 50,
            "inherited_fields": {"root": {"Technol": ["mtCdTe"]}},
        }
        for verbose in (False, True):
            with self.subTest(verbose=verbose):
                out = compact_component_response(payload, dry_run=False, verbose=verbose)
                self.assertEqual(out["artifacts"]["component_sha256"], "a" * 64)
                self.assertEqual(out["artifacts"]["source_record_sha256"], "b" * 64)


if __name__ == "__main__":
    unittest.main()
