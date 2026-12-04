from __future__ import annotations

import copy
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from tests.helpers import baseline, editor_config, relation, runtime_validation, transaction
from gxp_editor.approval import (ApprovalError, approval_is_current, approve_rollback_batch,
                                 approve_statement, transaction_binding_hash, verify_approvals)
from gxp_editor.backup import BackupStore
from gxp_editor.hashing import relation_snapshot_hash
from gxp_editor.handoff_store import environment_scope
from gxp_editor.state import StateStore
from gxp_editor.transaction import build_transaction_artifact, validate_transaction_artifact


class ApprovalTests(unittest.TestCase):
    def test_expired_approval_can_be_refreshed(self):
        artifact = transaction()
        config = editor_config()
        statement = artifact['statements'][0]
        with patch('gxp_editor.approval.approval_secret', return_value='test-secret'):
            approve_statement(config, artifact, statement['id'])
            self.assertTrue(approval_is_current(artifact, statement))
            artifact['approvals'][statement['id']]['expires_at'] = (datetime.now() - timedelta(seconds=1)).isoformat()
            self.assertFalse(approval_is_current(artifact, statement))
            approve_statement(config, artifact, statement['id'])
            verify_approvals(config, artifact)
    def setUp(self):
        self.config = editor_config()
        self.secret = patch("gxp_editor.approval.approval_secret", return_value="test-secret")
        self.secret.start()
        self.addCleanup(self.secret.stop)

    def approve_all(self, artifact):
        for statement in artifact["statements"]:
            approve_statement(self.config, artifact, statement["id"])

    def rollback_artifact(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("gxp_editor.backup.runtime_root", return_value=root))
        store = StateStore(root / "state.sqlite3")
        self.enterContext(patch("gxp_editor.state.StateStore", return_value=store))
        original = baseline(last_modification_time="2026-07-20 07:00:00.111", relations=[relation()])
        manifest = BackupStore(integrity_key="test-secret").create(original, {})
        edit = store.create_session(original, manifest["backup_id"], "compiler",
                                    database_scope=environment_scope(self.config.database))
        plan = store.create_plan(edit["id"], "plan.json", "old", "new", "compiler")
        source = store.create_transaction(edit["id"], plan, "write", "source.json")
        current = baseline(js_code="new-js", csharp_code="new-csharp")
        store.update_transaction(source, "saved")
        store.update_session(edit["id"], "saved")
        receipt = store.finish_verified_save(source, content_hash=current["content_hash"],
            relation_hash=relation_snapshot_hash([]), conversation_id="", owner_revision=0, commit_confirmed=True)
        context = {
            "schema_version": 1,
            "source_session_id": edit["id"],
            "source_transaction_id": source,
            "source_backup_id": manifest["backup_id"],
            "source_saved_at": receipt["verified_at"],
            "source_content_hash": current["content_hash"],
            "source_relation_hash": relation_snapshot_hash([]),
            "current_snapshot": {
                key: current.get(key) for key in ("id", "ref_id", "is_publish", "isDeleted", "data",
                    "js_code", "csharp_code", "last_modification_time", "content_hash")
            } | {"relations": []},
            "runtime_copy_restored": False,
            "manual_publication_required": True,
        }
        artifact = build_transaction_artifact(
            transaction_id="rollback", session_id=edit["id"], plan_id=None, kind="restore", baseline=current,
            desired_design={key: original[key] for key in ("data", "js_code", "csharp_code", "last_modification_time")},
            current_relations=[], desired_relations=original["relations"],
            database_safety=transaction()["database_safety"], runtime_validation=runtime_validation(original["csharp_code"]),
            rollback_context=context,
        )
        store.create_transaction(edit["id"], None, "restore", str(root / "rollback.json"),
                                 transaction_id="rollback", expected_finished_save=receipt)
        self.rollback_root, self.rollback_store, self.rollback_current = root, store, current
        return artifact

    def test_every_statement_requires_approval(self):
        artifact = transaction()
        with self.assertRaisesRegex(ApprovalError, "has not been approved"):
            verify_approvals(self.config, artifact)

    def test_parameter_tampering_invalidates_approval(self):
        artifact = transaction()
        self.approve_all(artifact)
        artifact["statements"][0]["params"][0] = "tampered"
        with self.assertRaisesRegex(ApprovalError, "changed after approval"):
            verify_approvals(self.config, artifact)

    def test_signature_is_bound_to_transaction(self):
        artifact = transaction()
        self.approve_all(artifact)
        copied = copy.deepcopy(artifact)
        copied["transaction_id"] = "another-transaction"
        with self.assertRaisesRegex(ApprovalError, "metadata changed|signature is invalid"):
            verify_approvals(self.config, copied)

    def test_expired_approval_is_rejected(self):
        artifact = transaction()
        self.approve_all(artifact)
        approval = next(iter(artifact["approvals"].values()))
        approval["expires_at"] = (datetime.now() - timedelta(seconds=1)).isoformat(timespec="seconds")
        with self.assertRaisesRegex(ApprovalError, "Approval expired"):
            verify_approvals(self.config, artifact)

    def test_one_confirmation_approves_every_signed_rollback_statement(self):
        artifact = self.rollback_artifact()
        approve_rollback_batch(self.config, artifact)
        self.assertEqual(len(artifact["approvals"]), len(artifact["statements"]))
        verify_approvals(self.config, artifact)

    def test_single_confirmation_is_not_available_to_normal_write(self):
        with self.assertRaisesRegex(ApprovalError, "limited to verified rollback"):
            approve_rollback_batch(self.config, transaction())

    def test_rollback_preview_snapshot_is_bound_to_the_approved_current_draft(self):
        artifact = self.rollback_artifact()
        artifact["rollback_context"]["current_snapshot"]["js_code"] = "changed-after-approval-preview"
        artifact["transaction_hash"] = transaction_binding_hash(artifact)
        with self.assertRaisesRegex(Exception, "Rollback source snapshot"):
            validate_transaction_artifact(artifact)

    def test_rollback_source_session_must_match_the_transaction(self):
        artifact = self.rollback_artifact()
        artifact["rollback_context"]["source_session_id"] = "a" * 32
        artifact["transaction_hash"] = transaction_binding_hash(artifact)
        with self.assertRaisesRegex(Exception, "Rollback confirmation binding"):
            validate_transaction_artifact(artifact)

    def test_self_consistent_changed_target_cannot_use_single_confirmation(self):
        artifact = self.rollback_artifact()
        desired = {**artifact["desired_design"], "js_code": "different-code",
                   "last_modification_time": artifact["desired_last_modification_time"]}
        changed = build_transaction_artifact(
            transaction_id=artifact["transaction_id"], session_id=artifact["session_id"], plan_id=None,
            kind="restore", baseline=self.rollback_current, desired_design=desired,
            current_relations=[], desired_relations=artifact["expected_relation_rows"],
            database_safety=artifact["database_safety"], runtime_validation=runtime_validation(desired["csharp_code"]),
            rollback_context=artifact["rollback_context"],
        )
        with self.assertRaisesRegex(ApprovalError, "target differs from its signed original backup"):
            approve_rollback_batch(self.config, changed)
        self.assertFalse(changed["approvals"])

    def test_changed_relation_target_cannot_use_single_confirmation(self):
        artifact = self.rollback_artifact()
        changed = build_transaction_artifact(
            transaction_id=artifact["transaction_id"], session_id=artifact["session_id"], plan_id=None,
            kind="restore", baseline=self.rollback_current,
            desired_design={**artifact["desired_design"], "last_modification_time": artifact["desired_last_modification_time"]},
            current_relations=[], desired_relations=[], database_safety=artifact["database_safety"],
            runtime_validation=artifact["runtime_validation"], rollback_context=artifact["rollback_context"],
        )
        with self.assertRaisesRegex(ApprovalError, "target differs from its signed original backup"):
            approve_rollback_batch(self.config, changed)
        self.assertFalse(changed["approvals"])

    def test_wrong_backup_identity_is_rejected_before_signing(self):
        artifact = self.rollback_artifact()
        artifact["rollback_context"]["source_backup_id"] = "c" * 32
        artifact["transaction_hash"] = transaction_binding_hash(artifact)
        with self.assertRaisesRegex(ApprovalError, "verified Write save"):
            approve_rollback_batch(self.config, artifact)
        self.assertFalse(artifact["approvals"])

    def test_signature_verification_rechecks_backup_hmac_before_execution(self):
        artifact = self.rollback_artifact()
        approve_rollback_batch(self.config, artifact)
        path = (self.rollback_root / "backups" / artifact["ref_id"]
                / artifact["rollback_context"]["source_backup_id"] / "manifest.json")
        manifest = json.loads(path.read_text(encoding="utf-8"))
        manifest["manifest_hmac_sha256"] = "0" * 64
        path.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(ApprovalError, "manifest signature is invalid"):
            verify_approvals(self.config, artifact)


if __name__ == "__main__":
    unittest.main()
