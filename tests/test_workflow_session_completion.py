"""Session completion and restore guards with temporary local state only."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from threading import Barrier
import tempfile
import unittest
from unittest.mock import Mock, patch

from tests.helpers import baseline, editor_config, runtime_validation
from gxp_editor.approval import load_artifact
from gxp_editor.hashing import design_content_hash, relation_snapshot_hash
from gxp_editor.handoff_store import environment_scope
from gxp_editor.service import EditorService, EditorServiceError
from gxp_editor.state import StateError, StateStore


class _SessionFixture(unittest.TestCase):
    database_scope = ""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = StateStore(self.root / "state.sqlite3")
        self.owner = self.store.create_conversation("synthetic completion")["conversation_id"]
        self.session = self.store.create_session(baseline(csharp_code=""), "c" * 32, "compiler",
                                                 conversation_id=self.owner,
                                                 database_scope=self.database_scope)
        self.service = object.__new__(EditorService)
        self.service.state = self.store
        self.service._conversation_id = self.owner
        self.enterContext(patch("gxp_editor.service.assert_session_database_scope"))

    def finish(self):
        return self.store.finish_no_changes(self.session["id"], conversation_id=self.owner, owner_revision=0)


class SessionCompletionTests(_SessionFixture):
    def test_explicit_finish_releases_empty_session_without_save_claim(self):
        with patch.object(self.service, "_components", side_effect=AssertionError("No business IO")):
            result = self.service.finish_edit_session(self.session["id"])
            repeated = self.service.finish_edit_session(self.session["id"])
        self.assertTrue(result["finished"])
        self.assertTrue(result["session_released"])
        self.assertEqual(result["completion_kind"], "empty_session")
        self.assertFalse(result["verified"])
        self.assertFalse(result["write_executed"])
        self.assertEqual(result["publication_targets"], [])
        self.assertEqual(repeated["completion_kind"], "empty_session")
        self.assertIsNone(self.store.active_session(self.owner))

    def test_finish_does_not_discard_failed_planning_checkpoint(self):
        checkpoint = {"schema_version": 1, "revision": "request-1", "requirements": []}
        self.store.save_review_spec_checkpoint(self.session["id"], checkpoint, expected_sha256=None,
            conversation_id=self.owner, owner_revision=0)
        with self.assertRaises(EditorServiceError):
            self.service.finish_edit_session(self.session["id"])
        self.assertEqual(self.store.get_session(self.session["id"])["state"], "locked")
        self.assertIsNotNone(self.store.review_spec_checkpoint(self.session["id"], conversation_id=self.owner))

    def test_explicit_finish_refuses_existing_plan_and_unknown_execution(self):
        plan = self.store.create_plan(self.session["id"], "plan.json", "old", "new", "compiler", conversation_id=self.owner)
        for state in ("planned", "locked", "saved_state_pending"):
            self.store.update_session(self.session["id"], state, conversation_id=self.owner)
            with self.subTest(state=state), self.assertRaises(EditorServiceError):
                self.service.finish_edit_session(self.session["id"])
        self.assertEqual(self.store.get_plan(plan)["status"], "ready")

    def test_no_changes_releases_fresh_session_and_allows_another_target(self):
        result = self.service._no_changes_response(self.session)
        self.assertTrue(result["no_changes"])
        self.assertTrue(result["session_released"])
        self.assertFalse(result["write_executed"])
        self.assertIsNone(self.store.active_session(self.owner))
        self.assertEqual(self.store.get_session(self.session["id"])["backup_id"], "c" * 32)
        repeated = self.service._no_changes_response(self.session)
        self.assertTrue(repeated["session_released"])
        self.assertEqual(repeated["next_action"], "report_no_changes")
        self.store.create_session(baseline(id="other", ref_id="other-ref"), "next-backup", "compiler",
                                  conversation_id=self.owner)

    def test_no_changes_preserves_existing_plan_even_with_stale_input(self):
        plan = self.store.create_plan(self.session["id"], "plan.json", "old", "new", "compiler",
                                      conversation_id=self.owner)
        result = self.service._no_changes_response(self.session)
        self.assertFalse(result["session_released"])
        self.assertEqual(result["existing_plan_id"], plan)
        self.assertEqual(self.store.get_plan(plan)["status"], "ready")
        self.assertEqual(result["next_read"]["arguments"]["conversation_id"], self.owner)

    def test_no_changes_does_not_release_stale_owner_or_historical_plan(self):
        with self.assertRaises(StateError):
            self.store.finish_no_changes(self.session["id"], conversation_id=self.owner, owner_revision=1)
        self.store.create_plan(self.session["id"], "plan.json", "old", "new", "compiler",
                                conversation_id=self.owner)
        self.store.update_session(self.session["id"], "locked", conversation_id=self.owner, plan_id=None)
        self.assertFalse(self.finish())

    def test_racing_plan_and_no_changes_cannot_discard_work(self):
        barrier = Barrier(2)

        def plan():
            barrier.wait(timeout=5)
            try:
                return self.store.create_plan(self.session["id"], "plan.json", "old", "new", "compiler",
                                               conversation_id=self.owner)
            except StateError:
                return None

        def finish():
            barrier.wait(timeout=5)
            return self.store.finish_no_changes(self.session["id"], conversation_id=self.owner,
                owner_revision=0, require_no_checkpoint=True)

        with ThreadPoolExecutor(max_workers=2) as pool:
            planned = pool.submit(plan)
            completed = pool.submit(finish)
            plan_id, released = planned.result(timeout=10), completed.result(timeout=10)
        self.assertNotEqual(plan_id is not None, released)
        latest = self.store.get_session(self.session["id"])
        self.assertEqual(latest["state"], "finished" if released else "planned")
        self.assertEqual(latest["plan_id"], plan_id)


class FinishedRestoreTests(_SessionFixture):
    database_scope = environment_scope(editor_config().database)

    def setUp(self):
        super().setUp()
        self.current = baseline(js_code="saved-js", csharp_code="")
        self.plan = self.store.create_plan(self.session["id"], "plan.json", "old", "new", "compiler",
                                          conversation_id=self.owner)
        self.tx = self.store.create_transaction(self.session["id"], self.plan, "write", "old.json",
                                                conversation_id=self.owner)
        self.store.update_transaction(self.tx, "saved")
        self.store.update_session(self.session["id"], "saved", conversation_id=self.owner)
        self.receipt = self.store.finish_verified_save(self.tx, content_hash=design_content_hash(self.current),
            relation_hash=relation_snapshot_hash([]), conversation_id=self.owner, owner_revision=0)
        self.session = self.store.get_session(self.session["id"])
        self.repository = Mock()
        self.repository.database.read_session.side_effect = lambda: nullcontext(object())
        self.repository.load_draft_by_id.side_effect = lambda *args, **kwargs: dict(self.current)
        self.repository._relations.return_value = []
        self.enterContext(patch.object(self.service, "_components", return_value=(
            editor_config(), object(), self.repository, object(), object())))
        self.enterContext(patch.object(self.service, "editor_status", return_value={"write_ready": True}))
        self.enterContext(patch.object(self.service, "_database_safety_binding", return_value={
            "account_mode": "dedicated", "grants_sha256": "c" * 64, "shared_account": False,
            "privileged_shared_override": False}))
        self.enterContext(patch.object(self.service, "_runtime_validation_evidence", return_value=runtime_validation("")))
        self.enterContext(patch("gxp_editor.service.approval_secret", return_value="synthetic-key"))
        self.backup = self.enterContext(patch("gxp_editor.service.BackupStore"))
        self.backup.return_value.load.return_value = {
            "manifest": {"design_id": self.session["design_id"]},
            "design.json": baseline(csharp_code=""), "relations.json": []}
        self.enterContext(patch("gxp_editor.service.runtime_root", return_value=self.root))
        self.launch = self.enterContext(patch.object(self.service, "_try_launch_approval", return_value={
            "approval_window_opened": True}))

    def restore(self, **kwargs):
        return self.store.create_transaction(self.session["id"], None, "restore", "restore.json",
            conversation_id=self.owner, owner_revision=0, expected_finished_save=self.receipt, **kwargs)

    def test_finished_save_can_prepare_fresh_human_restore_approval(self):
        result = self.service.prepare_restore(self.session["id"], "c" * 32)
        self.assertTrue(result["approval_window_opened"])
        self.assertNotEqual(result["transaction_id"], self.tx)
        self.assertEqual(self.store.get_transaction(result["transaction_id"])["state"], "awaiting_approval")
        self.assertEqual(self.store.get_session(self.session["id"])["state"], "restore_pending")
        self.assertEqual(self.store.get_transaction(self.tx)["state"], "saved")
        self.repository.load_draft_by_id.assert_called_once()
        self.assertIn("session", self.repository.load_draft_by_id.call_args.kwargs)

    def test_latest_write_lookup_and_one_confirmation_rollback(self):
        self.repository.load_draft_by_identifier.return_value = dict(self.current)
        result = self.service.rollback_last_write("ActionOne")
        self.assertTrue(result["approval_window_opened"])
        self.assertTrue(result["rollback_confirmation_required"])
        self.assertFalse(result["runtime_copy_restored"])
        transaction = self.store.get_transaction(result["transaction_id"])
        artifact = load_artifact(transaction["artifact_path"])
        self.assertEqual(artifact["kind"], "restore")
        self.assertEqual(artifact["rollback_context"]["source_transaction_id"], self.tx)
        self.assertEqual(artifact["rollback_context"]["current_snapshot"]["content_hash"],
                         self.receipt["content_hash"])
        self.assertTrue(self.store.latest_write_for_target(
            self.session["design_id"], self.session["ref_id"], environment_scope(editor_config().database)))
        with patch.object(self.service, "get_write_status", return_value={"state": "awaiting_approval"}) as status:
            repeated = self.service.rollback_last_write("ActionOne")
        self.assertTrue(repeated["existing_rollback"])
        status.assert_called_once_with(result["transaction_id"])
        self.launch.assert_called_once()

    def test_latest_write_rollback_refuses_a_changed_current_snapshot(self):
        self.repository.load_draft_by_identifier.return_value = dict(self.current)
        self.current["js_code"] = "external-change"
        self.current["content_hash"] = design_content_hash(self.current)
        with self.assertRaisesRegex(EditorServiceError, "偏离最近一次 Write 保存"):
            self.service.rollback_last_write("ActionOne")
        self.launch.assert_not_called()

    def test_another_dialogue_reuses_pending_rollback_without_a_second_write(self):
        self.repository.load_draft_by_identifier.return_value = dict(self.current)
        prepared = self.service.rollback_last_write("ActionOne")
        next_owner = self.store.create_conversation("reuse pending rollback")["conversation_id"]
        self.service._conversation_id = next_owner
        with patch("gxp_editor.process_check.assert_approval_process_stopped"), \
                patch.object(self.service, "get_write_status", return_value={"state": "awaiting_approval"}) as status:
            repeated = self.service.rollback_last_write("ActionOne")
        self.assertTrue(repeated["existing_rollback"])
        status.assert_called_once_with(prepared["transaction_id"])
        self.assertEqual(self.store.get_session(self.session["id"])["conversation_id"], next_owner)
        self.assertEqual(len(self.store.session_transactions(self.session["id"])), 2)
        self.launch.assert_called_once()

    def test_another_dialogue_reads_completed_rollback_without_replaying_it(self):
        self.repository.load_draft_by_identifier.side_effect = lambda *args, **kwargs: dict(self.current)
        prepared = self.service.rollback_last_write("ActionOne")
        restored = prepared["transaction_id"]
        self.current = baseline(csharp_code="")
        self.store.update_transaction(restored, "saved")
        self.store.update_session(self.session["id"], "saved", conversation_id=self.owner)
        self.store.finish_verified_save(restored, content_hash=self.current["content_hash"],
            relation_hash=relation_snapshot_hash([]), conversation_id=self.owner, owner_revision=0,
            commit_confirmed=True)
        next_owner = self.store.create_conversation("read completed rollback")["conversation_id"]
        self.service._conversation_id = next_owner
        with patch("gxp_editor.process_check.assert_approval_process_stopped"):
            repeated = self.service.rollback_last_write("ActionOne")
        self.assertTrue(repeated["existing_rollback"])
        self.assertTrue(repeated["verified"])
        self.assertTrue(repeated["session_released"])
        self.assertEqual(repeated["transaction_id"], restored)
        self.assertEqual(len(self.store.session_transactions(self.session["id"])), 2)
        self.launch.assert_called_once()

    def test_latest_lookup_does_not_skip_an_unverified_later_write(self):
        later = self.store.create_session(self.current, "d" * 32, "compiler", conversation_id=self.owner,
                                          database_scope=self.database_scope)
        plan = self.store.create_plan(later["id"], "later-plan.json", "old", "new", "compiler",
                                      conversation_id=self.owner)
        latest = self.store.create_transaction(later["id"], plan, "write", "later.json",
                                              conversation_id=self.owner)
        self.store.update_transaction(latest, "saved_state_pending")
        selected = self.store.latest_write_for_target(self.session["design_id"], self.session["ref_id"],
                                                      self.database_scope)
        self.assertEqual(selected[1]["id"], latest)
        self.assertIsNone(self.store.latest_write_for_target(self.session["design_id"], self.session["ref_id"],
                                                            "f" * 64))
        self.repository.load_draft_by_identifier.return_value = dict(self.current)
        with self.assertRaisesRegex(EditorServiceError, "尚未完成核验"):
            self.service.rollback_last_write("ActionOne")
        self.launch.assert_not_called()

    def test_bad_backup_does_not_transfer_ownership_or_prepare_a_write(self):
        from gxp_editor.backup import BackupError

        new_owner = self.store.create_conversation("rollback backup check")["conversation_id"]
        self.service._conversation_id = new_owner
        self.repository.load_draft_by_identifier.return_value = dict(self.current)
        self.backup.return_value.load.side_effect = BackupError("Backup manifest signature is invalid")
        with self.assertRaisesRegex(BackupError, "signature is invalid"):
            self.service.rollback_last_write("ActionOne")
        self.assertEqual(self.store.get_session(self.session["id"])["conversation_id"], self.owner)
        self.launch.assert_not_called()

    def test_finished_verified_save_can_transfer_to_one_rollback_dialogue(self):
        next_owner = self.store.create_conversation("rollback dialogue")["conversation_id"]
        attached = self.store.transfer_session(self.session["id"], next_owner,
            expected_owner=self.owner, expected_revision=0, expected_transaction_id=self.tx)
        self.assertEqual(attached["conversation_id"], next_owner)
        self.assertEqual(attached["owner_revision"], 1)
        self.assertEqual(attached["state"], "finished")
        with self.assertRaisesRegex(StateError, "其他对话"):
            self.store.transfer_session(self.session["id"], self.owner,
                expected_owner=self.owner, expected_revision=0, expected_transaction_id=self.tx)

    def finish_restore(self):
        restored = self.restore()
        self.store.update_transaction(restored, "saved")
        self.store.update_session(self.session["id"], "saved", conversation_id=self.owner)
        receipt = self.store.finish_verified_save(restored,
            content_hash=self.session["baseline"]["content_hash"], relation_hash=relation_snapshot_hash([]),
            conversation_id=self.owner, owner_revision=0, commit_confirmed=True)
        return restored, receipt

    def test_finished_verified_restore_can_transfer_without_reopening_execution(self):
        restored, receipt = self.finish_restore()
        next_owner = self.store.create_conversation("completed rollback result")["conversation_id"]
        with self.assertRaisesRegex(StateError, "审批流程已变化"):
            self.store.transfer_session(self.session["id"], next_owner,
                expected_owner=self.owner, expected_revision=0, expected_transaction_id=self.tx)
        attached = self.store.transfer_session(self.session["id"], next_owner,
            expected_owner=self.owner, expected_revision=0, expected_transaction_id=restored)
        self.assertEqual(attached["conversation_id"], next_owner)
        self.assertEqual(attached["owner_revision"], 1)
        self.assertEqual(attached["state"], "finished")
        self.assertEqual(attached["transaction_id"], restored)
        self.assertIn(receipt["content_hash"], self.store.get_transaction(restored)["message"])
        with self.assertRaisesRegex(StateError, "其他对话"):
            self.store.transfer_session(self.session["id"], self.owner,
                expected_owner=self.owner, expected_revision=0, expected_transaction_id=restored)

    def test_finished_verified_restore_cannot_join_a_new_queue(self):
        restored, _ = self.finish_restore()
        next_owner = self.store.create_conversation("rollback queue rejection")["conversation_id"]
        queue = self.store.create_edit_queue(next_owner)
        with self.assertRaisesRegex(StateError, "不能加入新的审批队列"):
            self.store.transfer_session(self.session["id"], next_owner,
                expected_owner=self.owner, expected_revision=0, expected_transaction_id=restored,
                queue_id=queue)
        unchanged = self.store.get_session(self.session["id"])
        self.assertEqual(unchanged["conversation_id"], self.owner)
        self.assertEqual(unchanged["owner_revision"], 0)
        self.assertEqual(unchanged["queue_id"], "")
        self.assertEqual(unchanged["state"], "finished")

    def test_finished_restore_refuses_content_relation_identity_or_status_drift(self):
        for change in ({"js_code": "later-js"}, {"id": "other"}, {"ref_id": "other-ref"},
                       {"is_publish": 1}, {"isDeleted": 1}, {"is_publish": None}):
            with self.subTest(change=change), patch.dict(self.current, change):
                with self.assertRaises(EditorServiceError):
                    self.service.prepare_restore(self.session["id"], "c" * 32)
        self.repository._relations.return_value = [{"id": "new-relation"}]
        with self.assertRaises(EditorServiceError):
            self.service.prepare_restore(self.session["id"], "c" * 32)
        self.launch.assert_not_called()
        self.assertEqual(len(self.store.session_transactions(self.session["id"])), 1)

    def test_finished_restore_requires_receipt_and_atomic_exclusive_occupancy(self):
        with self.assertRaisesRegex(StateError, "verified save receipt"):
            self.store.create_transaction(self.session["id"], None, "restore", "restore.json",
                                          conversation_id=self.owner)
        other = self.store.create_session(baseline(id="other", ref_id="other-ref"), "backup2", "compiler",
                                            conversation_id=self.owner)
        with self.assertRaisesRegex(StateError, "Another edit session"):
            self.restore()
        self.store.finish_no_changes(other["id"], conversation_id=self.owner, owner_revision=0)
        self.assertTrue(self.restore())

    def test_finished_restore_rejects_later_saved_edit_history(self):
        later = self.store.create_session(self.current, "new-backup", "compiler", conversation_id=self.owner,
                                          database_scope=self.database_scope)
        plan = self.store.create_plan(later["id"], "later-plan.json", "a", "b", "compiler",
                                       conversation_id=self.owner)
        tx = self.store.create_transaction(later["id"], plan, "write", "later.json", conversation_id=self.owner)
        self.store.update_transaction(tx, "saved")
        self.store.update_session(later["id"], "saved", conversation_id=self.owner)
        self.store.finish_verified_save(tx, content_hash=self.receipt["content_hash"],
            relation_hash=self.receipt["relation_hash"], conversation_id=self.owner, owner_revision=0)
        with self.assertRaisesRegex(StateError, "later saved editing session"):
            self.restore()

    def test_finished_restore_ignores_later_saved_edit_in_another_database(self):
        later = self.store.create_session(self.current, "other-database-backup", "compiler",
                                          conversation_id=self.owner, database_scope="f" * 64)
        plan = self.store.create_plan(later["id"], "later-plan.json", "a", "b", "compiler",
                                       conversation_id=self.owner)
        tx = self.store.create_transaction(later["id"], plan, "write", "later.json", conversation_id=self.owner)
        self.store.update_transaction(tx, "saved")
        self.store.update_session(later["id"], "saved", conversation_id=self.owner)
        self.store.finish_verified_save(tx, content_hash=self.receipt["content_hash"],
            relation_hash=self.receipt["relation_hash"], conversation_id=self.owner, owner_revision=0)
        restored = self.restore()
        self.assertEqual(self.store.get_transaction(restored)["state"], "awaiting_approval")
        self.assertEqual(self.store.get_session(self.session["id"])["state"], "restore_pending")

    def test_cancelling_restore_retains_prior_save_and_can_finish(self):
        self.restore()
        self.store.abort_session(self.session["id"], conversation_id=self.owner)
        session = self.store.get_session(self.session["id"])
        self.assertEqual(session["transaction_id"], self.tx)
        self.assertEqual(session["state"], "saved")
        self.store.finish_verified_save(self.tx, content_hash=self.receipt["content_hash"],
            relation_hash=self.receipt["relation_hash"], conversation_id=self.owner, owner_revision=0)
        self.assertIsNone(self.store.active_session(self.owner))
