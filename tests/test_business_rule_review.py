"""Human consent is derived from actual behavior, not claimed requirements."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch

from tests.helpers import baseline, transaction
from gxp_editor.business_rule_review import derive_business_rule_review
from gxp_editor import business_rule_review
from gxp_editor.hashing import sha256_json
from gxp_editor.logic_review import build_business_review, validate_business_review, LogicReviewError, require_write_business_review
from gxp_editor.review_response import review_page, review_response
from gxp_editor.logic_scenarios import RUNNER_VERSION
from gxp_editor.hashing import sha256_text
from tests.scenario_evidence import passed_receipt

FRONTEND = Path(os.environ.get("GXP_TEST_FRONTEND_REPO", r"G:\hoyi\updateComponents\gxp2.components"))


def node(key, kind="IfCondition", **inputs):
    return {"key": key, "elementKey": kind, "paramsValue": {"inputParams": inputs, "outputParams": {}}}


def canvas(nodes, *children):
    return {"actionData": [{"key": "main", "actionType": "js", "data": nodes}, *children], "globalVariables": []}


def background_canvas(nodes, *children):
    return canvas([node("schedule", "SetTimeout", actionName={"value": "worker"})],
                  {"key": "worker", "actionType": "js", "data": nodes}, *children)


def design(value):
    return baseline(data=json.dumps(value))


def spec():
    return {"schema_version": 1, "revision": "one", "scope_policy": "strict", "requirements": [
        {"id": "rule", "text": "保留其他行为", "source_text": "assistant claims user agreed",
         "targets": [{"group_key": "main"}]}], "scenarios": {"schema_version": 1, "cases": []}}


class BusinessRuleReviewTests(unittest.TestCase):
    def test_throw_review_indexes_each_target_group_once(self):
        groups = {key: {"actionType": "js", "data": [
            node(f"value-{index}", "SetVariable", variableValue={"paramTypes": "custom", "code": "rows"})
            for index in range(600)] + [node("failure", "ThrowError"), node("note", "CustomExt")]}
            for key in ("first", "second")}
        targets = {(key, item["key"]) for key, group in groups.items() for item in group["data"]
                   if item["elementKey"] != "CustomExt"}
        with patch.object(business_rule_review, "_nodes", wraps=business_rule_review._nodes) as indexes:
            findings = business_rule_review._throw_checks(groups, targets, None)
        self.assertEqual(2, indexes.call_count)
        self.assertEqual({("first", "failure"): "throw_expression", ("second", "failure"): "throw_expression"}, findings)
        with patch.object(business_rule_review, "_node", side_effect=AssertionError("Indexing must not project parameters")):
            indexed = business_rule_review._nodes(groups["first"])
        self.assertNotIn("note", indexed)
        self.assertIs(groups["first"]["data"][0], indexed["value-0"])

    def derive(self, before, after):
        return derive_business_rule_review(design(before), design(after), spec(), frontend_root=FRONTEND)

    def test_same_authorized_target_and_claimed_source_do_not_skip_consent(self):
        before = canvas([node("check", count=1)])
        after = canvas([node("check", count=2)])
        review = self.derive(before, after)
        self.assertEqual("pending_confirmation", review["status"])
        self.assertEqual(1, review["pending_confirmation_count"])
        row = review["changes"][0]
        self.assertEqual(["rule"], row["requirement_ids"])
        self.assertNotIn("confirmed", row)
        self.assertEqual(1, row["before"]["paramsValue"]["inputParams"]["count"])
        self.assertEqual(2, row["after"]["paramsValue"]["inputParams"]["count"])

    def test_unchanged_rules_display_and_comments_need_no_new_consent(self):
        before = canvas([node("check", count=1)])
        after = copy.deepcopy(before)
        after["actionData"][0]["title"] = "Friendly group"
        after["actionData"][0]["data"][0].update(title="Friendly node", description="native description")
        after["actionData"][0]["data"].insert(0, node("note", "CustomExt", content="why"))
        self.assertEqual("not_required", self.derive(before, after)["status"])

    def test_deleted_guard_exit_filters_state_and_timing_are_real_changes(self):
        for kind, old, new in (("IfCondition", {"condition": 1}, {"condition": 2}),
                               ("GetData", {"filter": []}, {"filter": ["active"]}),
                               ("UpdateData", {"state": "pending"}, {"state": "completed"}),
                               ("CallAction", {"isAsync": False}, {"isAsync": True}),
                               ("ExitAction", {}, {"value": "failed"})):
            with self.subTest(kind=kind):
                self.assertEqual(1, self.derive(canvas([node("n", kind, **old)]), canvas([node("n", kind, **new)]))["pending_confirmation_count"])
        self.assertEqual(1, self.derive(canvas([node("guard")]), canvas([]))["pending_confirmation_count"])

    def test_unknown_expression_and_boolean_number_change_are_not_equivalence(self):
        for old, new in ((True, 1), ("external(old)", "external(new)")):
            with self.subTest(old=old):
                self.assertEqual(1, self.derive(canvas([node("n", value=old)]), canvas([node("n", value=new)]))["pending_confirmation_count"])

    def test_post_completion_throw_and_new_child_reachability_are_blocked(self):
        child = {"key": "child", "data": [node("throw", "ThrowError", errorMessage="failed")]}
        before = background_canvas([node("done", "FlowIsComplate"), node("end", "IfEnd")], child)
        after = copy.deepcopy(before)
        after["actionData"][1]["data"].insert(1, node("call", "CallAction", actionName={"value": "child"}))
        review = self.derive(before, after)
        self.assertEqual("blocked", review["status"])
        blocked = [row for row in review["changes"] if row["status"] == "blocked"]
        self.assertEqual("throw", blocked[0]["node_key"])
        self.assertEqual("child", blocked[0]["group_key"])
        direct = background_canvas([node("done", "FlowIsComplate"), node("throw", "ThrowError"), node("end", "IfEnd")])
        self.assertEqual(1, self.derive(background_canvas([]), direct)["blocked_count"])

    def test_async_without_completion_and_else_branch_are_not_blanket_blocked(self):
        after = canvas([node("call", "CallAction", isAsync=True, actionName={"value": "child"})],
                       {"key": "child", "data": [node("throw", "ThrowError")]})
        self.assertEqual(0, self.derive(canvas([]), after)["blocked_count"])
        otherwise = canvas([node("done", "FlowIsComplate"), node("else", "Else"),
                            node("throw", "ThrowError"), node("end", "IfEnd")])
        self.assertEqual(0, self.derive(canvas([]), otherwise)["blocked_count"])

    def test_foreground_completed_state_guard_preserves_synchronous_fail_fast(self):
        after = canvas([node("done", "FlowIsComplate"), node("throw", "ThrowError"), node("end", "IfEnd")])
        review = self.derive(canvas([]), after)
        self.assertEqual(0, review["blocked_count"])
        self.assertEqual("pending_confirmation", review["status"])
        throw = next(row for row in review["changes"] if row["node_key"] == "throw")
        self.assertEqual([{"background": False, "workflow_completed": True}], throw["execution_context"]["native_paths"])

    def test_native_async_boundary_in_an_event_group_does_not_need_a_main_call(self):
        before = background_canvas([])
        before["actionData"][0]["key"] = "external_event"
        after = copy.deepcopy(before)
        after["actionData"][1]["data"] = [node("done", "FlowIsComplate"), node("throw", "ThrowError"), node("end", "IfEnd")]
        self.assertEqual(1, self.derive(before, after)["blocked_count"])

    @unittest.skipUnless(shutil.which("node") and (FRONTEND / "package.json").is_file(), "Existing Babel parser required")
    def test_custom_throw_is_blocked_but_string_template_and_comment_text_are_not(self):
        for code, blocked in (("(() => {throw (new Error('bad'));})()", 1), ('"throw new Error"', 0),
                              ("`throw (new Error('text'))`", 0), ("1 /* throw new Error('text') */", 0)):
            after = background_canvas([node("done", "FlowIsComplate"), node("value", "SetVariable", variableValue={"paramTypes": "custom", "code": code}), node("end", "IfEnd")])
            self.assertEqual(blocked, self.derive(canvas([]), after)["blocked_count"])

    @unittest.skipUnless(shutil.which("dotnet"), "Existing Roslyn SDK required")
    def test_csharp_rethrow_parenthesized_throw_and_verbatim_text_use_roslyn(self):
        for code, blocked in (("throw;", 1), ("throw (new Exception());", 1), ('@"throw new Exception()"', 0),
                              ('"""throw new Exception()"""', 0), ('$"throw {1}"', 0)):
            after = background_canvas([node("done", "FlowIsComplate"), node("value", "SetVariable", variableValue={"paramTypes": "custom", "code": code}), node("end", "IfEnd")])
            after["actionData"][1]["actionType"] = "csharp"
            with self.subTest(code=code):
                self.assertEqual(blocked, self.derive(canvas([]), after)["blocked_count"])

    def test_existing_throw_is_blocked_when_reordered_but_not_when_untouched(self):
        before = background_canvas([node("done", "FlowIsComplate"), node("first", "SetVariable"),
                         node("throw", "ThrowError"), node("end", "IfEnd")])
        self.assertEqual("not_required", self.derive(before, before)["status"])
        after = copy.deepcopy(before)
        after["actionData"][1]["data"][1:3] = list(reversed(after["actionData"][1]["data"][1:3]))
        self.assertEqual(1, self.derive(before, after)["blocked_count"])

    def test_bound_report_is_rederived_even_without_callers_baseline(self):
        template = transaction()
        before = design(canvas([node("check", count=1)]))
        candidate = {"data": json.dumps(canvas([node("check", count=2)])), "js_code": "", "csharp_code": "", "relation_data": {}}
        review = build_business_review(review_spec=spec(), baseline_design=before, candidate_design=candidate,
                                       compiler_binding=template["compiler_evidence"]["compiler_binding"])
        self.assertEqual("pending_confirmation", review["business_rule_review"]["status"])
        self.assertFalse(review["candidate_gate"]["blocked"])
        summary = review_response(review, "plan")
        self.assertEqual(1, summary["business_rule_review"]["pending_confirmation_count"])
        row = review_page(review, "business_rules")["items"][0]
        self.assertEqual("check", row["node_key"])
        review["business_rule_review"]["changes"] = []
        review["business_rule_review"]["pending_confirmation_count"] = 0
        review["business_rule_review"]["status"] = "not_required"
        review["review_sha256"] = sha256_json({k: v for k, v in review.items() if k != "review_sha256"})
        with self.assertRaisesRegex(LogicReviewError, "业务规则变更清单"):
            validate_business_review(review, candidate_design=candidate)

    def test_passing_scenarios_and_omitted_critical_flag_do_not_grant_consent(self):
        template = transaction()
        before = design(canvas([node("check", count=1)]))
        candidate = {"data": json.dumps(canvas([node("check", count=2)])), "js_code": "candidate-js", "csharp_code": "", "relation_data": {}}
        rule = spec()
        case = {"id": "normal", "requirement_ids": ["rule"],
                "steps": [{"kind": "call_group", "group_key": "main", "args": []}], "expect": {"last_return": "ok"}}
        rule["scenarios"]["cases"] = [case]
        passed = passed_receipt(case["expect"])
        passed["trace"] = [{"api": "group.main"}]
        scenarios = {"schema_version": 1, "runner_version": RUNNER_VERSION, "spec_sha256": sha256_json(rule["scenarios"]),
                     "baseline_source_sha256": sha256_text(before["js_code"]), "candidate_source_sha256": sha256_text(candidate["js_code"]),
                     "cases": [{"id": "normal", "requirement_ids": ["rule"], "expected": case["expect"],
                                "baseline": copy.deepcopy(passed), "candidate": passed}]}
        review = build_business_review(review_spec=rule, baseline_design=before, candidate_design=candidate,
            compiler_binding=template["compiler_evidence"]["compiler_binding"], scenario_report=scenarios)
        self.assertEqual("passed", review["status"])
        self.assertEqual("pending_confirmation", review["business_rule_review"]["status"])
        self.assertEqual(1, review["business_rule_review"]["pending_confirmation_count"])

    def test_proved_async_completion_error_blocks_the_existing_candidate_gate(self):
        template = transaction()
        before = design(background_canvas([]))
        after = background_canvas([node("done", "FlowIsComplate"), node("throw", "ThrowError"), node("end", "IfEnd")])
        candidate = {"data": json.dumps(after), "js_code": "", "csharp_code": "", "relation_data": {}}
        rule = spec()
        rule["requirements"][0]["targets"] = [{"group_key": "worker"}]
        review = build_business_review(review_spec=rule, baseline_design=before, candidate_design=candidate,
                                       compiler_binding=template["compiler_evidence"]["compiler_binding"])
        self.assertEqual("failed", review["status"])
        self.assertTrue(review["candidate_gate"]["blocked"])
        self.assertEqual(1, review["summary"]["business_rules_blocked"])

    def test_legacy_write_missing_business_consent_evidence_requires_replan(self):
        artifact = transaction()
        artifact["business_review"].pop("business_rule_review")
        with self.assertRaisesRegex(LogicReviewError, "重新生成计划"):
            require_write_business_review(artifact)


if __name__ == "__main__":
    unittest.main()
