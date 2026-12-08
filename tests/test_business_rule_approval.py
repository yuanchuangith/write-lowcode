"""Separate human business-rule consent from scenario evidence and SQL approval."""
from __future__ import annotations

import copy
import hashlib
import hmac
import json
import unittest
from unittest.mock import patch

from tests.helpers import baseline, editor_config, transaction
from gxp_editor.approval import (ApprovalError, approval_is_current, approve_statement,
    business_rule_changes, confirm_business_rules, transaction_binding_hash,
    verify_approvals, verify_business_rule_confirmations)
from gxp_editor.hashing import canonical_json, sha256_json, sha256_text
from gxp_editor.logic_review import build_business_review
from gxp_editor.transaction import build_transaction_artifact


def native_rule_artifact(artifact=None, before=None):
    """A bound native before/after report for approval-window integration tests."""
    before = copy.deepcopy(before or baseline())
    old_canvas = {"actionData": [{"key": "main", "title": "取消培训", "actionType": "csharp", "data": [
        {"key": "checkPosition", "title": "岗位数量判断", "elementKey": "IfCondition",
         "description": "<span>岗位数量大于 <b>0</b></span>",
         "paramsValue": {"inputParams": {"condition": "position.Count > 0"}, "outputParams": {}}},
        {"key": "end", "elementKey": "IfEnd", "paramsValue": {"inputParams": {}, "outputParams": {}}}]}],
        "globalVariables": []}
    before = baseline(**{**before, "data": json.dumps(old_canvas)})
    artifact = transaction(draft=before) if artifact is None else artifact
    candidate = copy.deepcopy(old_canvas)
    candidate["actionData"][0]["data"][0]["paramsValue"]["inputParams"]["condition"] = "position.Count == 1"
    candidate["actionData"][0]["data"][0]["description"] = "<span>岗位数量等于 <b>1</b></span>"
    artifact["desired_design"]["data"] = json.dumps(candidate)
    desired = {**artifact["desired_design"], "relation_data": {}}
    evidence = artifact["compiler_evidence"]
    evidence["hashes"]["data_sha256"] = sha256_text(desired["data"])
    evidence["validation"].update(action_count=1, node_count=2)
    review = build_business_review(
        review_spec={"schema_version": 1, "revision": "position-rule", "scope_policy": "strict",
            "requirements": [{"id": "matrix-revision", "text": "将岗位数量从至少一项改为恰好一项，请核实多岗位计划的处理。", "source_text": "请核对岗位条件的变化",
                              "targets": [{"group_key": "main"}]}]},
        baseline_design=before, candidate_design=desired, compiler_binding=evidence["compiler_binding"])
    return build_transaction_artifact(transaction_id=artifact["transaction_id"], session_id=artifact["session_id"],
        plan_id=artifact["plan_id"], kind="write", baseline=before, desired_design=desired,
        current_relations=[], desired_relations={}, database_safety=artifact["database_safety"],
        runtime_validation=artifact["runtime_validation"], compiler_evidence=evidence,
        business_review=review), before


def rule_artifact(artifact=None, *, blocked=False):
    """An approval consumer fixture; detector behavior is tested independently."""
    artifact = transaction() if artifact is None else artifact
    row = {"id": "position-cardinality", "kind": "condition", "title": "岗位数量判断",
           "reason": "这项改动会将多岗位计划排除出后置处理。",
           "status": "blocked" if blocked else "pending_confirmation",
           "group_key": "cancelTraining", "node_key": "checkPosition", "field_path": "paramsValue/inputParams/condition",
           "before_present": True, "after_present": True,
           "before": "position.Count > 0", "after": "position.Count == 1",
           "requirement_ids": ["matrix-revision"], "source_text": "已确认（助手自行填写，不能当授权）"}
    artifact["business_review"]["business_rule_review"] = {
        "schema_version": 1, "status": "blocked" if blocked else "pending_confirmation",
        "changes": [row], "pending_confirmation_count": 0 if blocked else 1,
        "blocked_count": 1 if blocked else 0,
    }
    artifact["transaction_hash"] = transaction_binding_hash(artifact)
    return artifact


class BusinessRuleApprovalTests(unittest.TestCase):
    def setUp(self):
        self.config = editor_config()
        self.enterContext(patch("gxp_editor.approval.approval_secret", return_value="offline-business-rule-key"))
        self.artifact = rule_artifact()

    def approve_all(self, artifact):
        for statement in artifact["statements"]:
            approve_statement(self.config, artifact, statement["id"])

    def test_source_text_or_passed_tests_never_replace_human_consent(self):
        self.artifact["business_review"]["status"] = "passed"
        self.artifact["transaction_hash"] = transaction_binding_hash(self.artifact)
        self.assertFalse(approval_is_current(self.artifact, self.artifact["statements"][0]))
        with self.assertRaisesRegex(ApprovalError, "人工统一确认"):
            self.approve_all(self.artifact)
        for supplied in ([], ["some-other-rule"], ["position-cardinality", "position-cardinality"]):
            with self.subTest(supplied=supplied), self.assertRaisesRegex(ApprovalError, "统一确认本批全部"):
                confirm_business_rules(self.config, self.artifact, supplied)
        self.assertEqual(self.artifact["approvals"], {})

    def test_large_rule_confirmation_reads_secret_once_per_operation_without_changing_receipts(self):
        review = self.artifact["business_review"]["business_rule_review"]
        original = review["changes"][0]
        review["changes"] = [dict(copy.deepcopy(original), id=f"rule-{index}") for index in range(1200)]
        review["pending_confirmation_count"] = len(review["changes"])
        self.artifact["transaction_hash"] = transaction_binding_hash(self.artifact)
        identifiers = [row["id"] for row in review["changes"]]
        with patch("gxp_editor.approval.approval_secret", return_value="one-operation-key") as secret:
            confirm_business_rules(self.config, self.artifact, identifiers)
            self.assertEqual(1, secret.call_count)
            secret.reset_mock()
            verify_business_rule_confirmations(self.config, self.artifact)
            self.assertEqual(1, secret.call_count)
        first = review["changes"][0]
        receipt = self.artifact["business_rule_confirmations"][first["id"]]
        payload = canonical_json({"purpose": "business_rule_confirmation_v1", "rule_id": first["id"],
            "rule_sha256": sha256_json(first), "transaction_id": self.artifact["transaction_id"],
            "transaction_hash": self.artifact["transaction_hash"],
            "candidate_content_hash": self.artifact.get("new_content_hash"), "expires_at": receipt["expires_at"]})
        self.assertEqual(receipt["signature"], hmac.new(
            b"one-operation-key", payload.encode(), hashlib.sha256).hexdigest())
        self.artifact["business_rule_confirmations"][identifiers[-1]]["signature"] = "invalid"
        with patch("gxp_editor.approval.approval_secret", return_value="one-operation-key"):
            with self.assertRaises(ApprovalError):
                verify_business_rule_confirmations(self.config, self.artifact)

    def test_rule_consent_and_each_sql_are_separate_signed_decisions(self):
        confirm_business_rules(self.config, self.artifact, ["position-cardinality"])
        self.assertFalse(self.artifact["approvals"])
        verify_business_rule_confirmations(self.config, self.artifact)
        self.approve_all(self.artifact)
        verify_approvals(self.config, self.artifact)
        self.assertTrue(approval_is_current(self.artifact, self.artifact["statements"][0]))
        self.assertNotIn("critical_acknowledgments", self.artifact)
        self.assertIn("business_rule_confirmations_sha256", next(iter(self.artifact["approvals"].values())))

    def test_receipt_tampering_expiry_and_cross_candidate_copy_are_rejected(self):
        confirm_business_rules(self.config, self.artifact, ["position-cardinality"])
        self.approve_all(self.artifact)
        for mutation in ("signature", "expiry", "candidate", "transaction", "rule", "receipt_set"):
            with self.subTest(mutation=mutation):
                changed = copy.deepcopy(self.artifact)
                receipt = changed["business_rule_confirmations"]["position-cardinality"]
                if mutation == "signature":
                    receipt["signature"] = "0" * 64
                elif mutation == "expiry":
                    receipt["expires_at"] = "2000-01-01T00:00:00"
                elif mutation == "candidate":
                    changed["new_content_hash"] = "c" * 64
                elif mutation == "transaction":
                    changed["transaction_id"] = "another-batch-member"
                elif mutation == "rule":
                    changed["business_review"]["business_rule_review"]["changes"][0]["after"] = "position.Count == 0"
                else:
                    changed["business_rule_confirmations"]["extra"] = receipt
                changed["transaction_hash"] = transaction_binding_hash(changed)
                with self.assertRaises(ApprovalError):
                    verify_business_rule_confirmations(self.config, changed)
                with self.assertRaises(ApprovalError):
                    self.approve_all(changed)
                with self.assertRaises(ApprovalError):
                    verify_approvals(self.config, changed)

    def test_reconfirmation_invalidates_previous_sql_signatures(self):
        confirm_business_rules(self.config, self.artifact, ["position-cardinality"])
        self.approve_all(self.artifact)
        self.assertTrue(self.artifact["approvals"])
        confirm_business_rules(self.config, self.artifact, ["position-cardinality"])
        self.assertEqual(self.artifact["approvals"], {})

    def test_changed_candidate_cannot_reuse_stored_transaction_binding(self):
        confirm_business_rules(self.config, self.artifact, ["position-cardinality"])
        self.artifact["desired_design"]["csharp_code"] = "changed after rule confirmation"
        with self.assertRaisesRegex(ApprovalError, "候选内容已改变"):
            self.approve_all(self.artifact)

    def test_missing_or_blocked_evidence_cannot_be_accepted(self):
        old = copy.deepcopy(self.artifact)
        del old["business_review"]["business_rule_review"]
        old["transaction_hash"] = transaction_binding_hash(old)
        with self.assertRaisesRegex(ApprovalError, "重新生成计划"):
            self.approve_all(old)
        blocked = rule_artifact(blocked=True)
        with self.assertRaisesRegex(ApprovalError, "禁止项"):
            confirm_business_rules(self.config, blocked, ["position-cardinality"])
        with self.assertRaisesRegex(ApprovalError, "禁止项"):
            self.approve_all(blocked)

    def test_no_rule_change_and_restore_keep_existing_approval_path(self):
        for artifact in (transaction(), transaction(kind="restore", desired_relations=[])):
            with self.subTest(kind=artifact["kind"]):
                self.assertEqual(business_rule_changes(artifact), [])
                self.approve_all(artifact)
                verify_approvals(self.config, artifact)
                self.assertNotIn("business_rule_confirmations", artifact)


if __name__ == "__main__":
    unittest.main()
