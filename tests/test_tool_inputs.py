"""Exercise actual MCP validation without constructing editor/database services."""
import asyncio
import unittest
from unittest.mock import patch

from tests.test_conversation_tools import SERVER


class ToolInputTests(unittest.TestCase):
    def test_large_composable_plan_reaches_service_without_count_caps(self):
        operation = {"operation": "append_node", "action_group_key": "@child", "node_alias": "first",
                     "element_key": "SetVariable", "input_params": {}, "output_params": {}}
        review = {"schema_version": 1, "revision": "r1", "requirements": [{"id": "r", "text": "Create values",
                  "source_text": "Create values", "targets": [{"group_key": "@child"}]}],
                  "scenarios": {"schema_version": 1, "cases": [{"id": f"case{i}",
                  "steps": [{"kind": "call_group", "group_key": "@child"}] * 11} for i in range(21)]}}
        with patch.object(SERVER, "service") as factory:
            factory.return_value.plan_canvas_patch.return_value = {"ready_for_approval": True, "operation_count": 101}
            self.call("plan_canvas_patch", {"session_id": "s", "operations": [operation] * 101,
                      "review_spec": review, "append_to_plan_id": "current-plan"})
            self.assertEqual(len(factory.return_value.plan_canvas_patch.call_args.args[1]), 101)
            self.assertEqual(factory.return_value.plan_canvas_patch.call_args.kwargs["append_to_plan_id"], "current-plan")

    def call(self, name, arguments):
        return asyncio.run(SERVER.mcp.call_tool(name, arguments))

    def test_guarded_and_explicit_null_values_reach_service_unchanged(self):
        base = {"operation": "set_parameter", "action_group_key": "g", "target_node_key": "n",
                "expected_element_key": "DataFilter", "path": "/inputParams/filter", "value": None}
        for guard in ({"guard_ref": "signed-token"}, {"expected_old_value": None}):
            operation = {**base, **guard}
            with self.subTest(guard=guard), patch.object(SERVER, "service") as factory:
                factory.return_value.plan_canvas_patch.return_value = {"write_executed": False}
                self.call("plan_canvas_patch", {"session_id": "s", "operations": [operation]})
                args = factory.return_value.plan_canvas_patch.call_args.args
                self.assertEqual([operation], args[1])

    def test_generated_branch_alias_maps_reach_service_without_coercion(self):
        operation = {"operation": "append_node", "action_group_key": "g", "element_key": "Try", "node_alias": "guard",
                     "generated_node_aliases": {"Catch": "caught", "Finally": "cleanup", "EndTry": "endGuard"}}
        with patch.object(SERVER, "service") as factory:
            factory.return_value.plan_canvas_patch.return_value = {"write_executed": False}
            self.call("plan_canvas_patch", {"session_id": "s", "operations": [operation]})
            self.assertEqual(factory.return_value.plan_canvas_patch.call_args.args[1], [operation])
        for value in (None, [], {"Catch": 123}, {"Catch": " "}, {" ": "caught"}):
            with self.subTest(value=value), patch.object(SERVER, "service") as factory:
                with self.assertRaises(Exception):
                    self.call("plan_canvas_patch", {"session_id": "s", "operations": [{**operation, "generated_node_aliases": value}]})
                factory.assert_not_called()

    def test_invalid_operations_never_construct_a_service(self):
        base = {"operation": "set_parameter", "action_group_key": "g", "target_node_key": "n",
                "expected_element_key": "DataFilter", "path": "/inputParams/filter", "value": None}
        invalid = [base, {**base, "guard_ref": "token", "expected_old_value": None},
                   {**base, "guard_ref": "token", "js_code": "injected"},
                   {**base, "guard_ref": "token", "operation": "execute_sql"},
                   {**base, "guard_ref": "token", "target_node_key": 123}]
        for operation in invalid:
            with self.subTest(operation=operation), patch.object(SERVER, "service") as factory:
                with self.assertRaises(Exception):
                    self.call("plan_canvas_patch", {"session_id": "s", "operations": [operation]})
                factory.assert_not_called()

    def test_review_spec_preserves_missing_and_null_expectations(self):
        review = {"schema_version": 1, "revision": "r1", "requirements": [{
            "id": "r", "text": "Keep the result empty", "source_text": "Keep the result empty",
            "targets": [{"group_key": "main"}]}], "scenarios": {"schema_version": 1, "cases": [{
                "id": "empty", "steps": [{"kind": "call_group", "group_key": "main"}],
                "expect": {"last_return": None}}]}}
        with patch.object(SERVER, "service") as factory:
            factory.return_value.plan_canvas_patch.return_value = {"write_executed": False}
            self.call("plan_canvas_patch", {"session_id": "s", "operations": [], "review_spec": review})
            self.assertEqual(review, factory.return_value.plan_canvas_patch.call_args.kwargs["review_spec"])
        for broken in ({**review, "scope_policy": "ignore"},
                       {**review, "scenarios": {"schema_version": 1, "cases": [{"id": "bad", "steps": []}]}}):
            with patch.object(SERVER, "service") as factory:
                with self.assertRaises(Exception):
                    self.call("plan_canvas_patch", {"session_id": "s", "operations": [], "review_spec": broken})
                factory.assert_not_called()

    def test_call_group_arguments_are_positional_arrays(self):
        review = {"schema_version": 1, "revision": "r1", "requirements": [],
                  "scope_policy": "manual_review", "scenarios": {"schema_version": 1, "cases": [{
                      "id": "array-return", "steps": [{"kind": "call_group", "group_key": "main",
                                                            "args": {"data": []}}],
                      "expect": {"last_return": []}}]}}
        with patch.object(SERVER, "service") as factory:
            with self.assertRaises(Exception) as caught:
                self.call("plan_canvas_patch", {"session_id": "s", "operations": [], "review_spec": review})
            factory.assert_not_called()
        self.assertIn("1 validation error", str(caught.exception))
        self.assertIn("call_group.args", str(caught.exception))
        self.assertNotIn("emit_event", str(caught.exception))
        for payload in ({"data": []}, [], [{"id": "row-one"}]):
            review["scenarios"]["cases"][0]["steps"][0]["args"] = [payload]
            with self.subTest(payload=payload), patch.object(SERVER, "service") as factory:
                factory.return_value.plan_canvas_patch.return_value = {"write_executed": False}
                self.call("plan_canvas_patch", {"session_id": "s", "operations": [], "review_spec": review})
                forwarded = factory.return_value.plan_canvas_patch.call_args.kwargs["review_spec"]
                self.assertEqual(forwarded, review)

    def test_scenario_steps_validate_only_their_kind(self):
        from pydantic import TypeAdapter, ValidationError
        from gxp_editor.tool_inputs import ScenarioStep

        adapter = TypeAdapter(ScenarioStep)
        with self.assertRaises(ValidationError) as caught:
            adapter.validate_python({"kind": "emit_event", "component_id": "table",
                                     "event_name": "click", "args": {"id": "button"}})
        self.assertEqual([(error["loc"], error["type"]) for error in caught.exception.errors()],
                         [(("emit_event", "args"), "list_type")])
        for step, error_type in (({}, "union_tag_not_found"), ({"kind": "eval"}, "union_tag_invalid")):
            with self.subTest(step=step), self.assertRaises(ValidationError) as caught:
                adapter.validate_python(step)
            self.assertEqual([error["type"] for error in caught.exception.errors()], [error_type])

    def test_exact_types_and_legacy_empty_options_are_not_coerced(self):
        review = {"schema_version": 1, "revision": "r", "requirements": [],
                  "scope_policy": "manual_review", "scenarios": {"schema_version": 1, "cases": []}}
        invalid = [{**review, "schema_version": value} for value in (True, 1.0)]
        invalid += [{**review, "scenarios": {"schema_version": True, "cases": []}}]
        invalid += [{**review, "scenarios": {"schema_version": 1, "cases": [{"id": "x",
            "steps": [{"kind": "read_metadata"}], "expect": {"last_return_undefined": 1}}]}}]
        for spec in invalid:
            with self.subTest(spec=spec), patch.object(SERVER, "service") as factory:
                with self.assertRaises(Exception):
                    self.call("plan_canvas_patch", {"session_id": "s", "operations": [], "review_spec": spec})
                factory.assert_not_called()
        operations = [{"operation": "create_action_group", "group_alias": "a", "group_title": "A",
                       "action_type": "js", "event_contract": None},
                      {"operation": "bind_component_event", "action_group_key": "a", "component_id": "c",
                       "component_type": "Button", "event_name": "click", "target_action_group_key": "b",
                       "target_node_key": None, "position": ""},
                      {"operation": "set_array_item", "action_group_key": "g", "target_node_key": "n",
                       "expected_element_key": "DataFilter", "path": "/inputParams/rows",
                       "item_key": {"field": "id", "value": 1.0}, "expected_old_value": {}, "value": {}}]
        with patch.object(SERVER, "service") as factory:
            factory.return_value.plan_canvas_patch.return_value = {"write_executed": False}
            self.call("plan_canvas_patch", {"session_id": "s", "operations": operations})
            forwarded = factory.return_value.plan_canvas_patch.call_args.args[1]
            self.assertEqual(operations, forwarded)
            self.assertIs(type(forwarded[2]["item_key"]["value"]), float)

    def test_limits_and_enums_reject_before_service_construction(self):
        for name, arguments in [
            ("find_edit_nodes", {"session_id": "s", "limit": 101}),
            ("find_edit_nodes", {"session_id": "s", "offset": -1}),
            ("inspect_edit_context", {"session_id": "s", "targets": [{"group_key": "g"}]}),
            ("read_plan_review", {"plan_id": "p", "section": "sql"}),
            ("read_plan_review", {"plan_id": "p", "max_output_bytes": 65537}),
            ("prepare_write", {"plan_id": "p", "response_detail": "all"}),
            ("prepare_write_batch", {"queue_id": "q", "plan_ids": [], "conversation_id": "owner"}),
            ("prepare_write_batch", {"queue_id": "q", "plan_ids": ["p"]}),
            ("prepare_write_batch", {"queue_id": "q", "plan_ids": ["p"], "conversation_id": "owner", "response_detail": "all"}),
        ]:
            with self.subTest(name=name, arguments=arguments), patch.object(SERVER, "service") as factory:
                with self.assertRaises(Exception):
                    self.call(name, arguments)
                factory.assert_not_called()

    def test_public_schema_describes_operations_and_review_shapes(self):
        tool = next(t for t in asyncio.run(SERVER.mcp.list_tools()) if t.name == "plan_canvas_patch")
        self.assertIn("declared parameter order", tool.description)
        self.assertIn("[[]]", tool.description)
        schema = tool.inputSchema
        operation = schema["properties"]["operations"]["items"]
        self.assertGreater(len(operation["anyOf"]), 2)
        definitions = schema["$defs"]
        guarded = definitions["SetParameterGuarded"]
        self.assertIn("guard_ref", guarded["required"])
        self.assertNotIn("expected_old_value", guarded["properties"])
        self.assertFalse(guarded["additionalProperties"])
        self.assertIn("requirements", definitions["ReviewSpec"]["required"])
        step = definitions["ScenarioCase"]["properties"]["steps"]["items"]
        self.assertEqual(step["discriminator"]["propertyName"], "kind")
        self.assertEqual(set(step["discriminator"]["mapping"]),
                         {"call_group", "emit_event", "set_inputs", "read_metadata"})
        arguments = definitions["CallGroup"]["properties"]["args"]
        self.assertIn("positional", arguments["description"].lower())
        self.assertIn("[[]]", arguments["description"])
        self.assertIn("[{\"data\":[]}]", arguments["description"])
        self.assertEqual(arguments["examples"], [[], [[]], [[{"id": "row-one"}]], [{"data": []}]])
        event_arguments = definitions["EmitEvent"]["properties"]["args"]
        self.assertEqual(event_arguments["description"], arguments["description"])


if __name__ == "__main__":
    unittest.main()
