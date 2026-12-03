from __future__ import annotations

import json
import unittest

from gxp_editor.critical_review import _result
from gxp_editor.logic_review import build_business_review


def node(key, element, depth):
    return {"key": key, "elementKey": element, "depth": depth}


def target(item):
    return {"group_key": "main", "node_key": item["key"], "element_key": item["elementKey"]}


def order(first, following):
    return {"id": "order", "requirement_id": "critical", "kind": "before",
            "target": target(first), "following": target(following)}


class CriticalOrderBoundaryTests(unittest.TestCase):
    def test_native_end_markers_are_not_siblings_of_the_previous_branch(self):
        # Native index.tsx records the incoming depth before endMarker pops it.
        # Else/ElseIf/Catch/Finally then push their own branch for later nodes.
        for element in ("ElseIfCondition", "Else", "IfEnd", "LoopEnd", "SyncLockEnd",
                        "Catch", "Finally", "EndTry"):
            with self.subTest(element=element):
                first = node("check", "ExitAction", ["previous-branch"])
                boundary = node("boundary", element, ["previous-branch"])
                canvas = {"actionData": [{"key": "main", "data": [first, boundary]}]}
                self.assertEqual(("unverified", "order_target_is_native_control_boundary"),
                                 _result(order(first, boundary), canvas, {}, b"", {}))

    def test_native_depth_transition_identifies_source_defined_boundaries(self):
        for after in ([], ["boundary"]):
            with self.subTest(after=after):
                first = node("check", "ExitAction", ["old"])
                boundary = node("boundary", "SourceDefinedBoundary", ["old"])
                last = node("later", "SetVariable", after)
                canvas = {"actionData": [{"key": "main", "data": [first, boundary, last]}]}
                self.assertEqual(("unverified", "order_target_is_native_control_boundary"),
                                 _result(order(first, boundary), canvas, {}, b"", {}))

    def test_real_statement_siblings_keep_order_and_reversed_order_checks(self):
        first = node("first", "SetVariable", ["branch"])
        following = node("following", "SetVariableValue", ["branch"])
        canvas = {"actionData": [{"key": "main", "data": [first, following]}]}
        self.assertEqual(("passed", "same_branch_canvas_order"),
                         _result(order(first, following), canvas, {}, b"", {}))
        self.assertEqual(("failed", "candidate_canvas_order_reversed"),
                         _result(order(following, first), canvas, {}, b"", {}))

    def test_business_review_retains_a_gap_instead_of_passing_the_false_sibling_order(self):
        first = node("check", "ExitAction", ["if"])
        fallback = node("fallback", "ElseIfCondition", ["if"])
        canvas = {"actionData": [{"key": "main", "actionType": "js", "data": [
            node("if", "IfCondition", []), first, fallback,
            node("other", "ExitAction", ["fallback"]), node("end", "IfEnd", ["fallback"])
        ]}], "globalVariables": []}
        spec = {"schema_version": 1, "revision": "boundary-1", "scope_policy": "strict",
                "requirements": [{"id": "critical", "text": "Check before fallback evaluation",
                    "source_text": "Check before fallback evaluation", "critical": True,
                    "targets": [{"group_key": "main"}]}],
                "critical_checks": [order(first, fallback)]}
        desired = {"data": json.dumps(canvas), "relation_data": {},
                   "js_code": "function(){return {main:function(flag,other){if(flag){return false;}else if(other){return true;}}}}"}
        review = build_business_review(review_spec=spec, baseline_design=desired, candidate_design=desired,
                                       compiler_binding={"compiler_binding_sha256": "b" * 64})
        critical = review["critical_review"]
        self.assertEqual("unverified", critical["checks"][0]["status"])
        self.assertTrue(any(gap["kind"] == "configuration" and gap["evidence_id"] == "order"
                            for gap in critical["gaps"]))
        self.assertFalse(review["runtime_verified"])


if __name__ == "__main__":
    unittest.main()
