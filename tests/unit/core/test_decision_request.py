import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from threading import RLock
from types import SimpleNamespace
from unittest.mock import Mock, patch

from pvsyst_auto.api import engineering
from pvsyst_auto.api.schemas_decision import parse_request


def request():
    basis = dict(source_id="permit", locator="clause 4", sha256="a" * 64)
    trial = dict(candidate_id="rack", changes={"tilt": 2}, permitted_dependencies=[], basis=basis)
    return dict(
        study_id="roof", objective="net_grid_kwh", signal="tilt", locked_constraints=[],
        authorized_variables=[trial], max_native_simulations=1, uncertainty_pct=0.5,
        uncertainty_basis=basis, grid_evidence=None, baseline_receipt="base.run.json",
    )


class DecisionRequestTests(unittest.TestCase):
    def test_strict_closed_request_keeps_missing_evidence(self):
        raw = request()
        self.assertEqual(parse_request(raw), raw)
        trial = raw["authorized_variables"][0]
        for invalid in (
            {"max_native_simulations": True}, {"max_native_simulations": 1.0}, {"unknown": None},
            {"uncertainty_pct": float("inf")}, {"uncertainty_pct": "0.5"}, {"uncertainty_pct": False},
            {"uncertainty_pct": Decimal("0.5")},
            {"baseline_receipt": "../base.json"}, {"expected_plan_sha256": "A" * 64},
            {"uncertainty_basis": dict(trial["basis"], locator=" ")},
            {"authorized_variables": [trial, trial]}, {"authorized_variables": [dict(trial, candidate_id="base")]},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                parse_request({**raw, **invalid})
        for changes in (
            {}, {"tilt": None}, {"tilt": 2, "pitch_m": 3}, {"tilt": float("nan")},
            {"components": {"ond_name": "a.OND", "pan_name": "b.PAN"}},
            {"subarray_sizing": [{"n_inverter": 1}]}, {"subarray_sizing": [{"subarray_id": 1, "n_inverter": 1.0}]},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                parse_request(dict(raw, authorized_variables=[dict(trial, changes=changes)]))

    def test_feasibility_cannot_enqueue_a_nested_decision(self):
        spec = engineering.FeasibilityStudyRequest(study_name="nested", design={"decision": request()})
        with self.assertRaisesRegex(ValueError, "decision"):
            engineering.pvsyst_run_feasibility_study(spec, dry_run=False, confirm=True, background=True)

    def test_revision_preview_preserves_invalid_receipt_name_without_reacquisition(self):
        raw = request()
        first = raw["authorized_variables"][0]
        first["changes"] = {"subarray_sizing": [dict(subarray_id=1, n_inverter=3, n_inv_mppt=1)]}
        raw["authorized_variables"].append(dict(first, candidate_id="steeper", changes={"tilt": 3}))
        spec = engineering.EngineeringRevisionRequest(
            source_project="Roof.PRJ", source_variant="VC0", new_project="Study.PRJ", new_variant="VC1",
            year=2020, nominal_dc_power_kw=25, objective="Check tilt", power_source="sheet",
            changes=first["changes"], declarations=None, decision=raw,
        )
        preflight = ["grid_unproven"]
        check = Mock(return_value=preflight)
        load = Mock(side_effect=ValueError("unbound"))
        save = Mock()
        preview = {"stage": "preflight", "issues": []}

        def run(store, cli, *, execute, baseline, request, outer, **options):
            check.assert_called_once_with(request=request)
            self.assertIs(options["preflight"], preflight)
            self.assertIsNone(baseline)
            self.assertEqual(request["baseline_receipt"], "base.run.json")
            self.assertIsNone(outer["declarations"])
            self.assertEqual(outer["changes"], first["changes"])
            self.assertNotIn("decision", outer)
            self.assertEqual(execute("Study_d02.PRJ", "VC1", {"tilt": 3}, True), (preview, None))
            return {"candidates": [], "blockers": preflight}

        modules = {
            "pvsyst_auto.engineering._decision_economics": SimpleNamespace(check_terms=check),
            "pvsyst_auto.engineering.decision": SimpleNamespace(adjudicate=Mock(return_value={"summary": "stop"})),
            "pvsyst_auto.workflows._decision_run": SimpleNamespace(run_study=run),
            "pvsyst_auto.workflows._run_receipt": SimpleNamespace(load_receipt=load, save_receipt=save),
            "pvsyst_auto.workflows._decision_delivery": SimpleNamespace(save_ledger=save),
        }
        with tempfile.TemporaryDirectory() as root, patch.dict(sys.modules, modules):
            store = SimpleNamespace(workspace=Path(root), lock=RLock())
            with (patch.object(engineering, "variant_store", return_value=store), patch.object(engineering, "cli"),
                  patch("pvsyst_auto.workflows.revision.run_engineering_task", return_value=preview) as revise):
                response = engineering.pvsyst_run_engineering_task.tool_definition[1](spec)
        self.assertEqual(response, {"decision": {"summary": "stop"}, "decision_manifest": None})
        self.assertEqual(revise.call_args.kwargs["changes"], {"tilt": 3})
        self.assertNotIn("decision", revise.call_args.kwargs)
        load.assert_called_once_with(store, manifest_name="base.run.json")
        save.assert_not_called()
