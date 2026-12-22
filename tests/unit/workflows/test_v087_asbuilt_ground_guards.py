"""As-built ground wiring and historical evidence must not be inferred from a snapshot."""
from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pvsyst_auto.components.store import ComponentStore, electrical_inventory
from pvsyst_auto.modeling._ground_design import resolve_generic_ground_design
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.workflows._handover_files import AssetChanged, Workspace
from pvsyst_auto.workflows._handover_inputs import Inventory, collect_run
from pvsyst_auto.workflows._input_resolution import _resolve_wiring
from pvsyst_auto.workflows.design_facts import resolve_design_facts
from tests._fixtures import init_full_workspace
from tests.unit.core.test_bifacial_utility import UTILITY_OND, UTILITY_PAN


class GroundGuards(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = init_full_workspace(Path(tmp.name))
        for name, data in (("ComposPV/PVmodules/Lab.PAN", UTILITY_PAN), ("ComposPV/Inverters/Lab.OND", UTILITY_OND)):
            (self.ws / name).write_text(data, encoding="utf-8")
        self.store = VariantStore(self.ws, ComponentStore(self.ws))

    def resolve(self, purpose, series, target=None, ond_text=UTILITY_OND):
        spec = dict(scope="ground_sheds", purpose=purpose, target_dc_kw=target,
                    subarrays=[dict(n_mod_serie=series, n_string_ch=2, n_inv_mppt=2)])
        pan = dict(name="Lab.PAN", electrical=electrical_inventory("PAN", UTILITY_PAN))
        ond = dict(name="Lab.OND", electrical=electrical_inventory("OND", ond_text))
        return resolve_generic_ground_design(self.store, spec=spec, pan_info=pan, ond_info=ond)

    def test_hot_and_cold_mppt_limits_as_built_only(self):
        for series in (4, 23):
            with self.subTest(series=series):
                solved, _, diags, _ = self.resolve("as_built", series)
                self.assertIsNone(solved)
                self.assertIn("outside the MPPT window", diags[0].message)
                solved, _, diags, _ = self.resolve("new_design", series)
                self.assertIsNotNone(solved, diags)

    def test_missing_mppt_limit_cannot_mask_hot_voltage_violation(self):
        ond_text = UTILITY_OND.replace("    VMPPMax=1000\n", "")
        solved, _, diags, _ = self.resolve("as_built", 4, ond_text=ond_text)
        self.assertIsNone(solved)
        self.assertIn("Cannot verify the MPPT window", diags[0].message)
        self.assertIsNotNone(self.resolve("new_design", 4, ond_text=ond_text)[0])

    def test_declared_target_disagreement_and_tolerance(self):
        # 16 series x 2 strings x 440 W = 14.080 kWp.
        target = 15.488
        solved, _, diags, _ = self.resolve("as_built", 16, target)
        self.assertIsNone(solved)
        self.assertEqual(diags[0].message, "As-built subarrays total DC (14.080 kWp) disagrees with declared "
                         "target_dc_kw (15.488 kWp); reconcile drawings before simulation")
        for purpose, declared in (("new_design", target), ("as_built", 14.13), ("as_built", 14.03)):
            with self.subTest(purpose=purpose, declared=declared):
                solved, _, diags, _ = self.resolve(purpose, 16, declared)
                self.assertIsNotNone(solved, diags)
                self.assertEqual(solved.capacity_plan["installed_dc_kw"], 14.08)
        self.assertIsNone(self.resolve("as_built", 16, 14.131)[0])


class SourceGuards(unittest.TestCase):
    def test_source_wiring_requires_purpose_before_search(self):
        with patch("pvsyst_auto.workflows._input_resolution.solve_wiring") as search:
            with self.assertRaisesRegex(ValueError, "Document-backed wiring search requires an explicit purpose"):
                _resolve_wiring(None, {}, {}, {"sources": [{"id": "drawing"}]})
            search.assert_not_called()

    def test_no_sources_default_and_explicit_document_purposes(self):
        for sources, top, wiring, expected in (([], {}, {}, "new_design"),
                                               ([1], {}, {"purpose": "as_built"}, "as_built"),
                                               ([1], {"purpose": "new_design"}, {}, "new_design")):
            spec = dict(module={"file_name": "Lab.PAN"}, inverter={"file_name": "Lab.OND"}, **top)
            report = dict(sources=sources, topology={}, issues=[], questions=[])
            with patch("pvsyst_auto.workflows._input_resolution.solve_wiring",
                       return_value={"issues": ["no plan"], "recommended": None}) as search:
                _resolve_wiring(None, spec, wiring, report)
                self.assertEqual(search.call_args.kwargs["wiring"]["purpose"], expected)

    def extract(self, text):
        return resolve_design_facts(Path("."), {"design_sources": {
            "sources": [{"id": "schedule", "kind": "single_line", "text": text}]}})

    def test_unqualified_capacity_requires_clarification(self):
        for text in ("光伏装机容量：10 MW", "光伏装机容量：10 kW", "光伏装机容量：10 W",
                     "|field|value|unit|\n|光伏装机容量|10|MW|"):
            with self.subTest(text=text):
                spec, report = self.extract(text)
                self.assertNotIn("target_dc_kw", spec)
                self.assertNotIn("target_dc_kw", report["resolved"])
                self.assertIn("module STC DC (MWp), inverter nameplate AC (MWac), or grid export limit",
                              str(report["issues"]))

    def test_qualified_capacity_preserved(self):
        for text in ("光伏装机容量：10 MWp", "直流容量：10 MW", "DC capacity: 10 MW"):
            with self.subTest(text=text):
                spec, report = self.extract(text)
                self.assertEqual(spec.get("target_dc_kw"), 10000, report)


class HistoricalBinding(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = init_full_workspace(Path(tmp.name))
        self.data = {
            "Projects/Guard.PRJ": b"PVObject_=pvProject\nEnd of PVObject pvProject\n",
            "Projects/Guard.VC1": b"PVObject_=pvVCalcul\nEnd of PVObject pvVCalcul\n",
            "Results/Guard.csv": b"Project;Guard.PRJ\nSimulation variant;Guard.VC1\ndate;x\n",
        }
        for path, data in self.data.items():
            (self.ws / path).write_bytes(data)
        self.result = dict(working_project="Guard.PRJ", working_variant="VC1", artifacts={"csv": "Guard.csv"})

    def collect(self):
        inventory = Inventory(Workspace(self.ws))
        identity, *_ = collect_run(inventory, self.result, {})
        return identity, {r["relative"]: r for r in inventory.coverage if r.get("relative") in self.data}

    def test_missing_hashes_remain_included_not_verified(self):
        identity, rows = self.collect()
        self.assertEqual(identity["historical_binding_status"], "historical_binding_unavailable")
        self.assertEqual(identity["historical_binding_missing"], sorted(self.data))
        self.assertEqual({r["state"] for r in rows.values()}, {"included"})
        self.assertEqual({r["binding"] for r in rows.values()}, {"workspace_snapshot"})

    def test_partial_all_matching_and_stale_hashes(self):
        self.result["working_files"] = {Path(p).name: hashlib.sha256(v).hexdigest()
                                        for p, v in self.data.items() if p.startswith("Projects/")}
        partial, _ = self.collect()
        self.assertEqual(partial["historical_binding_status"], "historical_binding_unavailable")
        self.assertEqual(partial["historical_binding_missing"], ["Results/Guard.csv"])
        self.result["metrics"] = {"sha256": hashlib.sha256(self.data["Results/Guard.csv"]).hexdigest()}
        verified, rows = self.collect()
        self.assertEqual(verified["historical_binding_status"], "verified_run_hashes")
        self.assertEqual(verified["historical_binding_missing"], [])
        self.assertEqual({r["binding"] for r in rows.values()}, {"recorded_sha256"})
        self.result["metrics"]["sha256"] = "0" * 64
        with self.assertRaisesRegex(AssetChanged, "differs from the run record"):
            self.collect()
