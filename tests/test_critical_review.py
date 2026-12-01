"""Candidate-only checks and signed local acknowledgment of evidence gaps."""
import copy
import json
import unittest
from unittest.mock import patch

from tests.helpers import baseline, editor_config, transaction
from gxp_editor.approval import (ApprovalError, acknowledge_critical_gaps, approval_is_current, approve_statement,
    critical_gaps, transaction_binding_hash, verify_approvals)
from gxp_editor.hashing import sha256_json, sha256_text
from gxp_editor.logic_review import LogicReviewError, build_business_review, require_write_business_review, validate_business_review
from gxp_editor.review_response import review_page, review_response


def critical_spec(*checks):
    return {"schema_version": 1, "revision": "critical-1", "scope_policy": "strict",
            "requirements": [{"id": "before-save", "text": "Verify the rule before saving",
                              "source_text": "Inspect the candidate ordering", "critical": True,
                              "targets": [{"group_key": "main"}]}], "critical_checks": list(checks)}


def with_review(artifact, spec, before=None):
    desired = {**artifact["desired_design"], "relation_data": {}}
    artifact["business_review"] = build_business_review(review_spec=spec, baseline_design=before or baseline(),
        candidate_design=desired, compiler_binding=artifact["compiler_evidence"]["compiler_binding"])
    artifact["transaction_hash"] = transaction_binding_hash(artifact)
    return artifact


def make_artifact():
    artifact = transaction()
    # The actual blank canvas cannot satisfy the required return locator.
    return with_review(artifact, critical_spec({"id": "return", "requirement_id": "before-save", "kind": "control",
        "control": "return", "target": {"group_key": "main", "node_key": "exit", "element_key": "ExitAction"}}))


def pending_artifact(artifact=None, before=None):
    artifact = transaction() if artifact is None else artifact
    spec = critical_spec()
    spec["scenarios"] = {"schema_version": 1, "cases": [
        {"id": name, "requirement_ids": ["before-save"], "steps": [{"kind": "call_group", "group_key": "main"}]}
        for name in ("first", "second")]}
    # Preserve the fixture's real baseline and non-UI approval hash contract.
    return with_review(artifact, spec, before)


class CriticalReviewTests(unittest.TestCase):
    def test_missing_native_control_blocks_instead_of_asking_for_acceptance(self):
        artifact = make_artifact()
        report = artifact["business_review"]
        self.assertTrue(report["candidate_gate"]["blocked"])
        self.assertEqual(report["critical_review"]["checks"][0]["status"], "failed")
        self.assertEqual(review_response(report, "plan")["critical_review"]["state"], "blocked")
        with self.assertRaises(LogicReviewError):
            require_write_business_review(artifact)

    def test_order_and_generated_literal_shape_are_recomputed_from_the_candidate(self):
        keys = lambda node, element: {"group_key": "main", "node_key": node, "element_key": element}
        node = lambda key, element: {"key": key, "elementKey": element, "depth": []}
        canvas = {"actionData": [{"key": "main", "actionType": "js",
                                  "data": [node("one", "ExitAction"), node("two", "ContinueLoop")]}], "globalVariables": []}
        source = "function(){return {main:function(){return false;}}}"
        mapping = {"schema_version": 1, "source_sha256": sha256_text(source), "canvas_sha256": sha256_json(canvas),
                   "ranges": [{**keys("one", "ExitAction"), "start": source.index("return false"), "end": source.index("return false")+13}]}
        binding = {"compiler_binding_sha256": "b" * 64}
        checks = [
            {"id": "order", "requirement_id": "before-save", "kind": "before", "target": keys("one", "ExitAction"),
             "following": keys("two", "ContinueLoop")},
            {"id": "shape", "requirement_id": "before-save", "kind": "return_shape", "target": keys("one", "ExitAction"),
             "expected_shape": "boolean"},
        ]
        for shape in ("boolean", "string"):
            checks[1]["expected_shape"] = shape
            spec = critical_spec(*checks)
            scenarios = {"schema_version": 1, "spec_sha256": sha256_json({"schema_version": 1, "cases": []}),
                         "candidate_source_sha256": sha256_text(source), "baseline_source_sha256": sha256_text(source),
                         "cases": [], "runner_version": "3", "execution_mapping": mapping,
                         "coverage_compiler_sha256": binding["compiler_binding_sha256"]}
            desired = {"data": json.dumps(canvas), "js_code": source, "relation_data": {}}
            review = build_business_review(review_spec=spec, baseline_design=desired, candidate_design=desired,
                                           compiler_binding=binding, scenario_report=scenarios)
            self.assertEqual(review["candidate_gate"]["blocked"], shape == "string")
            self.assertEqual(review["critical_review"]["checks"][0]["status"], "passed")
            self.assertFalse(review["runtime_verified"])
            validate_business_review(review, candidate_design=desired)

    def test_mapped_return_short_circuits_same_path_but_not_next_branch(self):
        control = {"group_key": "main", "node_key": "stop", "element_key": "ExitAction"}
        following = {"group_key": "main", "node_key": "later", "element_key": "ExitAction"}
        spec = critical_spec({"id": "short-circuit", "requirement_id": "before-save", "kind": "short_circuits",
                              "target": control, "following": following, "control": "return"})
        binding = {"compiler_binding_sha256": "b" * 64}
        for separate_branch in (False, True):
            first, second = "return false;", "return true;"
            body = f"if (flag) {{ {first} }} {second}" if separate_branch else f"{first} {second}"
            source = f"function(){{return {{main:function(flag){{ {body} }}}}}}"
            canvas = {"actionData": [{"key": "main", "actionType": "js", "data": [
                {"key": "stop", "elementKey": "ExitAction", "depth": ["condition"] if separate_branch else []},
                {"key": "later", "elementKey": "ExitAction", "depth": []}]}], "globalVariables": []}
            desired = {"data": json.dumps(canvas), "js_code": source, "relation_data": {}}
            mapping = {"schema_version": 1, "source_sha256": sha256_text(source), "canvas_sha256": sha256_json(canvas),
                       "ranges": [{**node, "start": source.index(stmt), "end": source.index(stmt) + len(stmt)}
                                  for node, stmt in ((control, first), (following, second))]}
            scenarios = {"schema_version": 1, "spec_sha256": sha256_json({"schema_version": 1, "cases": []}),
                         "candidate_source_sha256": sha256_text(source), "baseline_source_sha256": sha256_text(source),
                         "cases": [], "runner_version": "3", "execution_mapping": mapping,
                         "coverage_compiler_sha256": binding["compiler_binding_sha256"]}
            review = build_business_review(review_spec=spec, baseline_design=desired, candidate_design=desired,
                                           compiler_binding=binding, scenario_report=scenarios)
            self.assertEqual(review["critical_review"]["checks"][0]["status"], "unverified" if separate_branch else "passed")

    def test_critical_acknowledgments_are_individual_and_bound_to_sql_signature(self):
        artifact = pending_artifact()
        ids = [gap["gap_id"] for gap in critical_gaps(artifact)]
        self.assertEqual(len(ids), 2)
        self.assertEqual(artifact["business_review"]["status"], "unverified")
        report = artifact["business_review"]
        summary = review_response(report, "plan")["critical_review"]
        self.assertEqual(summary["state"], "pending_human_acknowledgment")
        self.assertEqual(review_page(report, section="critical_gaps", item_id=ids[0])["items"][0]["gap_id"], ids[0])
        config = editor_config()
        statement = artifact["statements"][0]
        with patch("gxp_editor.approval.approval_secret", return_value="fixture-key"):
            with self.assertRaisesRegex(ApprovalError, "signed local"):
                approve_statement(config, artifact, statement["id"])
            with self.assertRaisesRegex(ApprovalError, "each displayed"):
                acknowledge_critical_gaps(config, artifact, ids[:1])
            acknowledge_critical_gaps(config, artifact, ids)
            for item in artifact["statements"]:
                approve_statement(config, artifact, item["id"])
            verify_approvals(config, artifact)
            self.assertTrue(approval_is_current(artifact, statement))
            tampered = copy.deepcopy(artifact)
            tampered["critical_acknowledgments"][ids[0]]["signature"] = "0" * 64
            with self.assertRaisesRegex(ApprovalError, "does not match"):
                verify_approvals(config, tampered)
            rebound = copy.deepcopy(artifact)
            rebound["transaction_id"] = "another-transaction"
            rebound["transaction_hash"] = transaction_binding_hash(rebound)
            with self.assertRaisesRegex(ApprovalError, "does not match"):
                verify_approvals(config, rebound)
            expired = copy.deepcopy(artifact)
            expired["critical_acknowledgments"][ids[0]]["expires_at"] = "2000-01-01T00:00:00"
            expired["approvals"][statement["id"]]["critical_ack_sha256"] = sha256_json(expired["critical_acknowledgments"])
            self.assertFalse(approval_is_current(expired, statement))
            with self.assertRaisesRegex(ApprovalError, "expired"):
                verify_approvals(config, expired)
            malformed = copy.deepcopy(artifact)
            malformed["critical_acknowledgments"] = []
            malformed["approvals"][statement["id"]]["critical_ack_sha256"] = sha256_json([])
            self.assertFalse(approval_is_current(malformed, statement))
