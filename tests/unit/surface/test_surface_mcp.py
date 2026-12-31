"""Request, evidence projection and SDK discovery boundaries."""

import json
import unittest
from unittest.mock import Mock

from mcp import Client
from pydantic import ValidationError

from pvsyst_auto.domain import ConflictRecord, Hold, HoldSet, NeedsVerification, Recommended, Tie, Withheld
from pvsyst_auto.surface import OPERATIONS, REGISTRY, invoke, schemas, serialize
from pvsyst_auto.surface.mcp_server import SERVER_INSTRUCTIONS, create_server
from scripts import arch_report


class RequestTests(unittest.TestCase):
    def setUp(self):
        self.service = Mock()
        self.service.invoke.return_value = {"status": "ok", "holds": HoldSet(()), "conflicts": ()}

    def assert_invalid(self, name, arguments):
        with self.subTest(name=name, arguments=arguments):
            result = invoke(self.service, name, arguments)
            self.assertEqual(result["status"], "invalid")
            self.assertTrue(result["message"])
            self.service.invoke.assert_not_called()

    def test_unknown_names_fields_and_untyped_payloads_fail_closed(self):
        for name in ("pv_audit", "pv_prepare_series", "pv_size", "status", "pv_plan_run"):
            self.assert_invalid(name, {})
        for operation in OPERATIONS:
            self.assert_invalid(operation.name, {"payload": "{}"})
        for arguments in (None, [], "{}", {"detail": "brief"}, {"action": 123}):
            self.assert_invalid("pv_status", arguments)

    def test_source_binding_is_exclusive_and_nonempty(self):
        for arguments in ({}, {"sources": []}, {"sources": [" "]}, {"sources": "source"},
                          {"sources": [{"path": "file"}]}, {"evidence_id": "e" * 63},
                          {"sources": ["doc"], "evidence_id": "a" * 64}):
            self.assert_invalid("pv_inspect", arguments)
        self.assert_invalid("pv_results", {"study_id": "a" * 64, "run_id": "a" * 64})
        self.assert_invalid("pv_results", {})

    def test_duplicate_references_and_control_characters_never_reach_service(self):
        source_shape = schemas.Inspect.model_json_schema()["properties"]["sources"]["items"]
        for value in ("\x00", "file\nother", "site\x7f", "\tfile", "file\r", "file\n"):
            self.assertRegex(value, source_shape["not"]["pattern"])
            self.assert_invalid("pv_inspect", {"sources": [value]})
            self.assert_invalid("pv_execute", {"plan_sha256": "a" * 64, "request_id": value})
        self.assert_invalid("pv_inspect", {"sources": ["drawing", "drawing"]})
        self.assert_invalid("pv_plan_comparison", {
            "case_id": "case", "authority_id": "owner", "budget": 2, "evidence_id": "b" * 64,
            "candidate_ids": ["same", "same"], "policy_id": "c" * 64,
        })
        self.assert_invalid("pv_verify", {
            "mode": "plan_replay", "artifact": "package", "run_ids": ["e" * 64, "e" * 64],
            "budget": 2, "authority_id": "owner", "case_id": "case",
        })
        result = invoke(self.service, "pv_status", {"unexpected\nfield": "private"})
        self.assertEqual(result["status"], "invalid")
        self.assertNotIn("unexpected", result["message"])
        self.service.invoke.assert_not_called()

    def test_direct_run_cannot_be_budgeted_changed_or_implicitly_approved(self):
        binding = {"project": "roof", "variant": "VC0", "year": 2025, "evidence_id": "c" * 64, "request_id": "one"}
        self.assert_invalid("pv_run", binding)
        for approval in (0, 1, False, 1.0, None, "true", "yes"):
            self.assert_invalid("pv_run", dict(binding, allow_single_launch=approval))
        approved = dict(binding, allow_single_launch=True)
        for override in ({"budget": 1}, {"changes": []}, {"year": True}, {"year": "2025"},
                         {"force": True}, {"variant": ["VC0", "VC1"]}, {"request_id": " "}):
            self.assert_invalid("pv_run", approved | override)
        self.assert_invalid("pv_run", schemas.Run.model_construct(**binding))
        result = invoke(self.service, "pv_run", schemas.Run(**approved))
        self.assertEqual(result["status"], "ok")
        self.service.invoke.assert_called_once_with("pv_run", **approved)

    def test_replay_requires_one_target_and_never_accepts_budget_or_launch_set(self):
        replay = {"artifact": "package", "mode": "replay", "request_id": "one", "run_id": "a" * 64}
        self.assert_invalid("pv_verify", replay)
        approved = dict(replay, allow_single_launch=True)
        for override in ({"budget": 0}, {"run_ids": ["b" * 64]}, {"workspace": "existing"}, {"mode": "integrity"},
                         {"mode": "plan_replay"}, {"run_id": None}, {"allow_single_launch": 1}):
            self.assert_invalid("pv_verify", approved | override)
        self.assert_invalid("pv_verify", {"mode": "reference", "artifact": "package"})
        invoke(self.service, "pv_verify", approved)
        self.service.invoke.assert_called_once_with("pv_verify", **approved)

    def test_verify_checks_values_even_when_model_field_tracking_is_incomplete(self):
        offline = {"mode": "integrity", "artifact": "package"}
        direct = dict(offline, mode="replay", run_id="a" * 64, request_id="one", allow_single_launch=True)
        for valid, extra in ((offline, {"allow_single_launch": True}), (direct, {"budget": 2}),
                             (direct, {"run_ids": ["b" * 64]})):
            forged = schemas.Verify.model_construct(_fields_set=set(valid), **valid, **extra)
            self.assert_invalid("pv_verify", forged)
        self.assert_invalid("pv_verify", dict(offline, allow_single_launch=None))

    def test_verify_modes_round_trip_without_inactive_fields_or_implicit_starts(self):
        modes = {
            "integrity": {}, "audit": {}, "reference": {"reference": "independent"},
            "replay": {"run_id": "a" * 64, "request_id": "one", "allow_single_launch": True},
            "plan_replay": {"case_id": "case", "authority_id": "owner", "run_ids": ["b" * 64], "budget": 1},
        }
        schema = schemas.Verify.model_json_schema()
        self.assertEqual(set(schema["properties"]["mode"]["enum"]), set(modes))
        for mode, values in modes.items():
            with self.subTest(mode=mode):
                expected = dict(values, mode=mode, artifact="package", detail="compact")
                request = schemas.Verify.model_validate(expected)
                self.assertEqual(json.loads(request.model_dump_json()), expected)
                self.assertEqual(schemas.Verify.model_validate_json(request.model_dump_json()), request)
                branch, = [item for item in schema["oneOf"] if item["properties"]["mode"]["const"] == mode]
                self.assertEqual(set(branch["required"]), {"mode", *values})
                self.assertTrue(all(branch["properties"][key] is False for key in schema["properties"].keys() - expected.keys()))

    def test_preview_and_execute_are_disjoint(self):
        design = {"family": "ci_roof", "purpose": "design", "sources": ["survey"], "case_id": "one",
                  "authority_id": "owner", "budget": 2}
        for override in ({"allow_single_launch": True}, {"execute": True}, {"plan_sha256": "e" * 64},
                         {"budget": -1}, {"budget": "1"}, {"budget": True}, {"baseline_run_id": "f" * 64}):
            self.assert_invalid("pv_plan_design", design | override)
        for digest in ("A" * 64, "x" * 64, "f" * 63, "f" * 65, "f" * 64 + "\n", True, None):
            self.assert_invalid("pv_execute", {"plan_sha256": digest})
        self.assert_invalid("pv_execute", {"plan_sha256": "a" * 64, "budget": 2})
        self.assert_invalid("pv_execute", {})
        invoke(self.service, "pv_execute", {"plan_sha256": "e" * 64})
        self.service.invoke.assert_called_once_with("pv_execute", plan_sha256="e" * 64)

    def test_revision_changes_are_closed_records(self):
        base = {"project": "p", "variant": "v", "year": 2024, "case_id": "c", "authority_id": "owner",
                "budget": 1, "sources": ["survey"]}
        change = {"key": "equipment", "authorization_id": "permit", "change_sha256": "f" * 64}
        for changes in ([], [change, change], [dict(change, other=1)], [{"key": "equipment"}], [dict(change, key="invented")],
                        [dict(change, change_sha256="bad")], [json.dumps(change)]):
            self.assert_invalid("pv_plan_revision", dict(base, changes=changes))

    def test_missing_restrictions_and_service_failures_are_not_retried(self):
        self.service.invoke.side_effect = [{"status": "ok", "conflicts": ()}, ValueError("private path")]
        for count in (1, 2):
            result = invoke(self.service, "pv_status", {})
            self.assertEqual(result["status"], "error")
            self.assertNotIn("private path", str(result))
            self.assertEqual(self.service.invoke.call_count, count)

    def test_unusable_continuations_fail_closed(self):
        for status, fields in (("pending", {}), ("planned", {"required_starts": 1}),
                               ("planned", {"plan_sha256": "f" * 64}),
                               ("planned", {"plan_sha256": "invalid", "required_starts": 1})):
            with self.subTest(status=status, fields=fields):
                reply = dict(status=status, holds=HoldSet(()), conflicts=(), **fields)
                with self.assertRaises(ValidationError):
                    serialize(reply, "compact")


class ProjectionTests(unittest.TestCase):
    def test_reply_rejects_inconsistent_decision_metadata_without_rejudging_it(self):
        empty = HoldSet(())
        restriction = Hold("recommendation_restricted", "scope", "project", ("recommend",), ("doc",), "Survey")
        reply = {"status": "ok", "scope": "roof", "holds": empty, "conflicts": (),
                 "outcome": Recommended("one", "roof", 1, holds=empty)}
        for override in ({"holds": HoldSet((restriction,))}, {"scope": "ground"}, {"status": "withheld"},
                         {"status": "pending", "job_id": "job"}, {"outcome": Withheld(("doc",))}):
            with self.subTest(override=override), self.assertRaises(ValidationError):
                serialize(reply | override, "compact")

    def test_tie_and_needs_verification_remain_distinct_without_winners(self):
        for outcome in (Tie(("one", "two"), 0.25), NeedsVerification(("two",), 1)):
            reply = dict(status="ok", outcome=outcome, holds=HoldSet(()), conflicts=(), permitted_uses=("compare",))
            compact = serialize(reply, "compact")
            self.assertEqual(compact, serialize(reply, "full"))
            self.assertEqual(compact["outcome"]["type"], type(outcome).__name__)
            self.assertNotIn("selected_id", compact["outcome"])
            self.assertEqual(compact["permitted_uses"], ["compare"])

    def test_only_supplementary_tables_can_disappear(self):
        hold = Hold("quotation_restricted", "rate", "commercial", ("quote",), ("schedule",), "Obtain rate")
        holds = HoldSet((hold,))
        conflict = ConflictRecord("grid", "grid_authority", ("grid-a",), ("construct", "quote"), "Cite consent")
        reply = {
            "status": "ok", "evidence_id": "d" * 64, "scope": "roof", "remedy": "Obtain rate",
            "conflicts": (conflict,), "holds": holds, "outcome": Recommended("option-a", "roof", 1.0, holds=holds),
            "tables": ({"title": "intervals", "columns": ("kWh",), "rows": ((12.5,),)},),
        }
        self.assertNotIn("missing_inputs", serialize(dict(reply, missing_inputs=None), "compact"))
        gap = dict(key="rate", category="fact", required_for=("quote",), ask_user="Supply the tariff.")
        with self.assertRaises(ValidationError):
            schemas.MissingInput(**dict(gap, required_for=()))
        reply["missing_inputs"] = (gap,)
        compact = serialize(reply, "compact")
        self.assertEqual(compact["missing_inputs"], [dict(gap, required_for=["quote"])])
        full = serialize(reply, "full")
        self.assertEqual(full.pop("tables")[0]["rows"], [[12.5]])
        self.assertEqual(compact, full)
        self.assertEqual(compact["conflicts"][0]["conflict_code"], "grid_authority")
        self.assertEqual(compact["conflicts"][0]["affected_actions"], ["construct", "quote"])
        self.assertEqual(compact["conflicts"][0]["remedy"], "Cite consent")
        self.assertEqual(compact["holds"][0]["prohibited_uses"], ["quote"])
        self.assertEqual(compact["outcome"]["selected_id"], "option-a")
        self.assertEqual(compact["outcome"]["type"], "Recommended")
        self.assertEqual(compact["evidence_id"], "d" * 64)
        self.assertEqual(compact["scope"], "roof")
        self.assertEqual(compact["remedy"], "Obtain rate")

    def test_withheld_does_not_sprout_a_selected_id(self):
        reply = {"status": "withheld", "outcome": Withheld(("readback",)), "holds": HoldSet(()), "conflicts": ()}
        for detail in ("compact", "full"):
            result = serialize(reply, detail)
            self.assertEqual(result["outcome"], {"type": "Withheld", "required_evidence": ["readback"]})
            self.assertNotIn("selected_id", result)
        with self.assertRaises(ValidationError):
            serialize(dict(reply, selected_id="unexpected"), "compact")


class SdkTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_default_listing_respects_frozen_policy(self):
        service = Mock()
        service.invoke.return_value = dict(status="ok", holds=HoldSet(()), conflicts=())
        async with Client(create_server(service)) as client:
            self.assertEqual(client.instructions, SERVER_INSTRUCTIONS)
            listing = await client.list_tools()
            checklist = {"action": "checklist"}
            design = dict(checklist, family="ci_roof", purpose="design")
            partial = dict(design, evidence_id="a" * 64)
            for name, args in (("pv_inspect", dict(checklist, sources=["survey"])),
                               ("pv_plan_design", dict(design, budget=0)),
                               ("pv_plan_design", dict(partial, sources=["survey"])),
                               ("pv_plan_design", dict(partial, action="preview"))):
                self.assertTrue((await client.call_tool(name, args)).is_error)
            service.invoke.assert_not_called()
            for name, args in (("pv_inspect", checklist), ("pv_plan_design", design), ("pv_plan_design", partial)):
                self.assertFalse((await client.call_tool(name, args)).is_error)
                service.invoke.assert_called_with(name, **args)
            preview = dict(partial, case_id="case", authority_id="owner", budget=0)
            del preview["action"]
            await client.call_tool("pv_plan_design", dict(preview, action="preview"))
            service.invoke.assert_called_with("pv_plan_design", **preview)
        wire = listing.model_dump_json(by_alias=True, exclude_none=True).encode("utf-8")
        measured = arch_report.evaluate_mcp(json.loads(wire))
        policy = arch_report.load_policy()["mcp"]
        self.assertEqual(measured["findings"], [])
        self.assertEqual(measured["tools"], policy["tools"])
        self.assertEqual(list(REGISTRY), policy["tools"])
        self.assertEqual(len(OPERATIONS), 16)
        self.assertEqual(len(wire), measured["bytes"])
        self.assertLessEqual(len(wire), 25_500)
        self.assertLessEqual(measured["schema_depth"], 8)
        for tool in listing.tools:
            self.assertEqual(tool.input_schema, REGISTRY[tool.name].request.model_json_schema())
            self.assertIs(tool.input_schema["additionalProperties"], False)
            self.assert_closed_objects(tool.input_schema)
            for field in tool.input_schema["properties"].values():
                shape = field["anyOf"][0] if "anyOf" in field else field
                if "$ref" in shape:
                    shape = tool.input_schema["$defs"][shape["$ref"].split("/")[-1]]
                if "oneOf" in shape:
                    self.assertEqual([item["$ref"] for item in shape["oneOf"]],
                                     ["#/$defs/BindSubmission", "#/$defs/ReviewSubmission"])
                elif shape["type"] == "array":
                    self.assertEqual(shape["minItems"], 1)
                    self.assertIs(shape["uniqueItems"], True)

    def assert_closed_objects(self, node):
        if isinstance(node, dict):
            if node.get("type") == "object":
                self.assertIs(node["additionalProperties"], False)
            for child in node.values():
                self.assert_closed_objects(child)
        elif isinstance(node, list):
            for child in node:
                self.assert_closed_objects(child)

    async def test_sdk_invalid_request_and_runtime_error_return_structured_errors(self):
        service = Mock()
        service.invoke.side_effect = RuntimeError("private")
        async with Client(create_server(service)) as client:
            invalid = await client.call_tool("pv_execute", {"plan_sha256": "wrong"})
            self.assertTrue(invalid.is_error)
            self.assertEqual(invalid.structured_content["status"], "invalid")
            service.invoke.assert_not_called()
            failure = await client.call_tool("pv_status", {})
            self.assertTrue(failure.is_error)
            self.assertEqual(failure.structured_content["status"], "error")
            self.assertNotIn("private", failure.content[0].text)
            service.invoke.assert_called_once_with("pv_status")
