from __future__ import annotations

import unittest

from gxp_editor.native_capabilities import child_call_templates, native_capabilities
from gxp_editor.node_discovery import NodeDiscoveryError


class NativeCapabilitiesTests(unittest.TestCase):
    def setUp(self):
        self.registry = {"elements": [{"key": "CallAction"}, {"key": "AfterSubmit"}],
                         "save_hook_contract": {"element_key": "AfterSubmit", "status": "supported"}}
        self.design = {"globalVariables": [], "actionData": [
            {"key": "main", "title": "Main", "actionType": "js", "data": []},
            {"key": "worker", "title": "Worker", "actionType": "csharp", "data": [], "inputParams": [
                {"key": "paramB", "title": "first", "type": "string", "required": True},
                {"key": "paramA", "title": "second", "type": "number"},
            ]},
            {"key": "save", "title": "Save", "actionType": "csharp", "data": []},
            {"key": "other", "title": "Other", "actionType": "js", "data": []},
        ]}

    def test_call_slots_keep_native_ids_order_and_require_caller_expression(self):
        result = child_call_templates(self.design, self.registry, group_key="main", query="Worker")
        template = result["items"][0]
        self.assertEqual(["CallAction"], template["element_keys"])
        self.assertEqual({"id": "worker"}, template["selector"]["payload"])
        self.assertEqual([("paramB", "first", 1), ("paramA", "second", 2)], [
            (slot["key"], slot["paramName"], slot["position"]) for slot in template["input_slots"]])
        self.assertEqual(["code"], template["input_slots"][0]["required_from_caller"])

    def test_save_hook_shows_only_zero_input_csharp_groups_when_verified(self):
        result = child_call_templates(self.design, self.registry, group_key="main", element_key="AfterSubmit")
        self.assertEqual(["save"], [item["group_key"] for item in result["items"]])
        self.assertFalse(result["capabilities"]["runtime_verified"])
        self.registry.pop("save_hook_contract")
        self.assertFalse(native_capabilities(self.registry)["before_submit_backend"]["same_batch_target"])
        self.assertEqual([], child_call_templates(self.design, self.registry, group_key="main", element_key="AfterSubmit")["items"])

    def test_exact_caller_and_pagination(self):
        with self.assertRaises(NodeDiscoveryError):
            child_call_templates(self.design, self.registry, group_key="Main")
        result = child_call_templates(self.design, self.registry, group_key="main", limit=1, offset=1)
        self.assertEqual("save", result["items"][0]["group_key"])
        self.assertEqual(2, result["next_offset"])
