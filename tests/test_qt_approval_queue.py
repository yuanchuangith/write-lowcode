"""Use real SQLite/artifacts/Qt workers; all execution stays offline."""
from __future__ import annotations

import copy
import importlib.util
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PySide6.QtCore import QCoreApplication, QEvent, QThread, QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QCheckBox, QDialog, QDialogButtonBox

from tests.helpers import PLUGIN_ROOT, baseline, editor_config, transaction
from gxp_editor.approval import load_artifact, save_artifact, transaction_binding_hash, verify_approvals
from gxp_editor.execution_lock import ApprovalWindowBusyError, approval_window_lock
from gxp_editor.state import StateStore
from gxp_editor.service import EditorService
from gxp_editor.logic_review import plan_binding_hash


class QtApprovalQueueTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.state = StateStore(self.root / "state.sqlite3")
        self.owner = self.state.create_conversation()["conversation_id"]
        self.queue = self.state.create_edit_queue(self.owner)
        self.config = editor_config()
        spec = importlib.util.spec_from_file_location("approval_queue_interactions", PLUGIN_ROOT / "scripts/approval_app.py")
        self.app = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.app)
        for target, kwargs in (
            ("gxp_editor.config.runtime_root", {"return_value": self.root}),
            ("gxp_editor.approval.approval_secret", {"return_value": "offline-test-secret"}),
        ):
            patcher = patch(target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)
        for target, kwargs in (("load_config", {"return_value": self.config}), ("StateStore", {"return_value": self.state}),
                               ("messagebox", {"new": Mock()}), ("execute_approved_transaction", {"side_effect": self.save_offline})):
            patcher = patch.object(self.app, target, **kwargs)
            setattr(self, target, patcher.start())
            self.addCleanup(patcher.stop)
        self.first = self.add_action(1)
        self.second = self.add_action(2)
        self.window = self.open_window()
        self.messagebox.askyesno.return_value = True

    def add_action(self, number, *, rule_changes=False):
        draft = baseline(id=f"design-{number}", ref_id=f"ref-{number}", code=f"Action{number}", metadata={
            "form_name": f"表单{number}", "action_name": f"动作{number}", "action_code": f"Action{number}"})
        if rule_changes:
            from tests.test_business_rule_approval import native_rule_artifact
            _, draft = native_rule_artifact(before=draft)
        session = self.state.create_session(draft, "backup", "compiler", conversation_id=self.owner, queue_id=self.queue)
        plan = self.state.create_plan(session["id"], "plan.json", "old", "new", "compiler", conversation_id=self.owner)
        path = self.root / f"transaction-{number}.json"
        tx = self.state.create_transaction(session["id"], plan, "write", str(path), conversation_id=self.owner)
        artifact = transaction(draft=draft)
        if rule_changes:
            artifact, _ = native_rule_artifact(artifact, draft)
        artifact.update(transaction_id=tx, session_id=session["id"], plan_id=plan)
        artifact["transaction_hash"] = transaction_binding_hash(artifact)
        save_artifact(path, artifact)
        return tx

    def add_planned_action(self, number):
        draft = baseline(id=f"planned-design-{number}", ref_id=f"planned-ref-{number}", code=f"Planned{number}", metadata={
            "form_name": f"表单{number}", "action_name": f"动作{number}", "action_code": f"Planned{number}"})
        session = self.state.create_session(draft, "backup", "compiler", conversation_id=self.owner, queue_id=self.queue)
        desired = transaction(draft=draft)["desired_design"]
        envelope = {"session_id": session["id"], "base_content_hash": draft["content_hash"], "desired": desired,
                    "compiler_binding": {}, "hashes": {}, "business_review": {}}
        path = self.root / f"planned-{number}.json"
        save_artifact(path, envelope)
        plan = self.state.create_plan(session["id"], str(path), draft["content_hash"], plan_binding_hash(envelope),
                                      "compiler", conversation_id=self.owner)
        return session["id"], plan

    def choose_queue_row(self, index):
        self.window.queue_choices.showPopup()
        self.window.qt_app.processEvents()
        view = self.window.queue_choices.view()
        model_index = view.model().index(index, 0)
        view.scrollTo(model_index)
        self.window.qt_app.processEvents()
        QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=view.visualRect(model_index).center())
        self.window.qt_app.processEvents()

    def prepare_planned_action(self, selected, plan):
        draft = self.state.get_session(selected)["baseline"]
        path = self.root / f"prepared-{selected}.json"
        tx = self.state.create_transaction(selected, plan, "write", str(path), conversation_id=self.owner)
        artifact = transaction(draft=draft)
        artifact.update(transaction_id=tx, session_id=selected, plan_id=plan)
        artifact["transaction_hash"] = transaction_binding_hash(artifact)
        save_artifact(path, artifact)
        return tx

    def open_window(self):
        window = self.app.ApprovalQueueWindow(self.queue, self.owner)
        window.qt_app.setQuitOnLastWindowClosed(False)
        window.root.show()
        window.qt_app.processEvents()
        self.addCleanup(self.dispose, window)
        return window

    @staticmethod
    def dispose(window):
        window.close()
        window.root.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def artifact(self, tx):
        return load_artifact(self.state.get_transaction(tx)["artifact_path"])

    def save_offline(self, tx):
        artifact = self.artifact(tx)
        verify_approvals(self.config, artifact)
        self.state.claim_transaction(tx)
        self.state.update_transaction(tx, "saved")
        self.state.update_session(artifact["session_id"], "saved", conversation_id=self.owner)
        self.state.finish_verified_save(
            tx, content_hash=artifact["new_content_hash"], relation_hash=artifact["expected_relation_hash"],
            conversation_id=self.owner, owner_revision=0,
        )
        return {"state": "saved", "verified": True, "session_released": True, "runtime_finalized": False}

    def approve_current(self):
        self.window.approve_current()
        self.wait_for_approval()

    def execute_current(self):
        self.window.execute()
        self.wait_for_approval()

    def execute_batch(self):
        self.window.execute_selected()
        self.wait_for_approval()

    def save_current(self):
        self.approve_current()
        self.execute_current()
        deadline = time.monotonic() + 3
        while self.window._executing and time.monotonic() < deadline:
            QTest.qWait(10)
        self.assertFalse(self.window._executing)

    def approve_batch(self, *, selected=None, review=None):
        selected = selected or {self.first, self.second}
        self.window._batch_selected = set(selected)
        self.window._update_batch_choices()
        with patch.object(self.app.BatchApprovalDialog, "exec", review or (lambda dialog: QDialog.DialogCode.Accepted)):
            self.window.approve_selected()
            self.wait_for_approval()

    def wait_for_approval(self):
        deadline = time.monotonic() + 30
        while self.window._approval_busy and time.monotonic() < deadline:
            QTest.qWait(10)
        self.assertFalse(self.window._approval_busy)

    def wait_for_batch(self):
        deadline = time.monotonic() + 10
        while self.window._executing and time.monotonic() < deadline:
            QTest.qWait(10)
        self.assertFalse(self.window._executing)

    def test_batch_review_shows_every_sql_parameter_and_target_but_cancel_signs_nothing(self):
        texts = []
        def reject(dialog):
            texts.append(dialog.details.toPlainText())
            with self.assertRaises(ApprovalWindowBusyError):
                with approval_window_lock(self.state.get_transaction(self.second)["artifact_path"]):
                    self.fail("Other approval window entered the reviewed batch")
            return QDialog.DialogCode.Rejected
        self.approve_batch(review=reject)
        self.assertIn("Action1", self.window.batch_choices.item(0).text())
        self.assertIn("Action2", self.window.batch_choices.item(1).text())
        self.assertIn("Action1", texts[0])
        self.assertIn("Action2", texts[0])
        for tx in (self.first, self.second):
            artifact = self.artifact(tx)
            self.assertIn(tx, texts[0])
            self.assertIn(artifact["design_id"], texts[0])
            for statement in artifact["statements"]:
                self.assertIn(self.app.render_full_sql(statement), texts[0])
                self.assertIn(self.app.parameter_details(statement), texts[0])
            self.assertFalse(artifact["approvals"])
        self.execute_approved_transaction.assert_not_called()

    def test_batch_preparation_and_signing_leave_the_ui_event_loop_responsive(self):
        self.window._batch_selected = {self.first, self.second}
        self.window._update_batch_choices()
        original_freeze = self.window._freeze_batch
        original_sign = self.window._sign_batch
        entered, release = threading.Event(), threading.Event()
        ticks = []
        pulse = QTimer(self.window.root)
        pulse.timeout.connect(lambda: ticks.append(True))
        pulse.start(5)
        self.addCleanup(pulse.stop)

        def slow_freeze(*args, **kwargs):
            self.assertIsNot(QThread.currentThread(), self.window.qt_app.thread())
            entered.set()
            if not release.wait(2):
                raise RuntimeError("offline preparation timed out")
            return original_freeze(*args, **kwargs)

        def sign(*args, **kwargs):
            self.assertIsNot(QThread.currentThread(), self.window.qt_app.thread())
            return original_sign(*args, **kwargs)

        def review(dialog):
            self.assertIs(QThread.currentThread(), self.window.qt_app.thread())
            return QDialog.DialogCode.Accepted

        with patch.object(self.window, "_freeze_batch", side_effect=slow_freeze), patch.object(
                self.window, "_sign_batch", side_effect=sign), patch.object(self.app.BatchApprovalDialog, "exec", review):
            self.window.approve_selected()
            self.assertTrue(entered.wait(1))
            self.assertTrue(self.window._approval_busy)
            QTest.qWait(35)
            self.assertTrue(ticks)
            self.assertFalse(self.window.batch_approve_button.isEnabled())
            self.assertFalse(self.window.queue_choices.isEnabled())
            self.assertFalse(self.artifact(self.first)["approvals"])
            release.set()
            self.wait_for_approval()
        for transaction_id in (self.first, self.second):
            verify_approvals(self.config, self.artifact(transaction_id))
        self.execute_approved_transaction.assert_not_called()

    def test_batch_save_preparation_keeps_the_ui_responsive_and_cancel_preserves_approvals(self):
        self.approve_batch()
        self.messagebox.askyesno.return_value = False
        original = self.window._prepare_batch_save
        entered, release = threading.Event(), threading.Event()
        ticks = []
        pulse = QTimer(self.window.root)
        pulse.timeout.connect(lambda: ticks.append(True))
        pulse.start(5)
        self.addCleanup(pulse.stop)

        def prepare(*args, **kwargs):
            self.assertIsNot(QThread.currentThread(), self.window.qt_app.thread())
            entered.set()
            if not release.wait(2):
                raise RuntimeError("offline save preparation timed out")
            return original(*args, **kwargs)

        with patch.object(self.window, "_prepare_batch_save", side_effect=prepare):
            self.window.execute_selected()
            self.assertTrue(entered.wait(1))
            QTest.qWait(35)
            self.assertTrue(ticks)
            self.assertFalse(self.window.batch_execute_button.isEnabled())
            release.set()
            self.wait_for_approval()
        self.assertFalse(self.window._executing)
        self.execute_approved_transaction.assert_not_called()
        for transaction_id in (self.first, self.second):
            verify_approvals(self.config, self.artifact(transaction_id))

    def test_critical_candidate_requires_each_checkbox_and_never_signs_partial_batch(self):
        from tests.test_critical_review import pending_artifact
        tx = self.state.get_transaction(self.first)
        before = self.state.get_session(tx["session_id"])["baseline"]
        artifact = pending_artifact(self.artifact(self.first), before)
        save_artifact(tx["artifact_path"], artifact)

        def one_only(dialog):
            boxes = list(dialog.critical_checks.values())
            confirm = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok)
            self.assertEqual(len(boxes), 2)
            self.assertFalse(confirm.isEnabled())
            boxes[0].setChecked(True)
            self.assertFalse(confirm.isEnabled())
            return QDialog.DialogCode.Accepted

        self.approve_batch(review=one_only)
        self.assertEqual(self.artifact(self.first)["approvals"], {})
        self.assertEqual(self.artifact(self.second)["approvals"], {})

        def every_gap(dialog):
            for box in dialog.critical_checks.values():
                box.setChecked(True)
            confirm = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok)
            self.assertTrue(confirm.isEnabled())
            return QDialog.DialogCode.Accepted

        self.approve_batch(review=every_gap)
        for transaction_id in (self.first, self.second):
            verify_approvals(self.config, self.artifact(transaction_id))
        self.execute_approved_transaction.assert_not_called()

    def test_batch_selection_signs_only_selected_actions_and_not_late_arrival(self):
        self.window.batch_select_all.setChecked(True)
        self.assertEqual(self.window._batch_selected, {self.first, self.second})
        self.window.batch_choices.item(1).setCheckState(Qt.CheckState.Unchecked)
        self.assertEqual(self.window._batch_selected, {self.first})
        late = []
        def accept(dialog):
            late.append(self.add_action(3))
            self.assertFalse(self.artifact(self.first)["approvals"])
            return QDialog.DialogCode.Accepted
        self.approve_batch(selected={self.first}, review=accept)
        verify_approvals(self.config, self.artifact(self.first))
        self.assertFalse(self.artifact(self.second)["approvals"])
        self.assertFalse(self.artifact(late[0])["approvals"])
        self.window.refresh_approval_state()
        self.assertEqual(self.window._batch_selected, {self.first})
        self.assertFalse(self.window.batch_select_all.isChecked())
        self.assertTrue(self.window.execute_button.isEnabled())
        self.execute_approved_transaction.assert_not_called()

    def test_batch_uses_one_explicit_business_rule_consent_for_all_selected_actions(self):
        third, fourth = self.add_action(3, rule_changes=True), self.add_action(4, rule_changes=True)

        def unchecked(dialog):
            self.assertEqual(len(dialog.business_rules.findChildren(QCheckBox)), 1)
            confirm = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok)
            self.assertFalse(confirm.isEnabled())
            return QDialog.DialogCode.Accepted

        self.approve_batch(selected={third, fourth}, review=unchecked)
        for tx in (third, fourth):
            self.assertFalse(self.artifact(tx)["approvals"])
            self.assertNotIn("business_rule_confirmations", self.artifact(tx))

        def all_rules(dialog):
            dialog.business_rules.confirm_all.setChecked(True)
            self.assertTrue(dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok).isEnabled())
            return QDialog.DialogCode.Accepted

        self.approve_batch(selected={third, fourth}, review=all_rules)
        for tx in (third, fourth):
            artifact = self.artifact(tx)
            verify_approvals(self.config, artifact)
            self.assertTrue(artifact["business_rule_confirmations"])
        self.assertFalse(self.artifact(self.first)["approvals"])
        self.assertFalse(self.artifact(self.second)["approvals"])
        self.execute_approved_transaction.assert_not_called()

    def test_batch_changed_snapshot_blocks_all_signatures_after_confirmation(self):
        def changed(dialog):
            artifact = self.artifact(self.second)
            artifact["created_at"] = "2000-01-01T00:00:00"
            artifact["transaction_hash"] = transaction_binding_hash(artifact)
            save_artifact(self.state.get_transaction(self.second)["artifact_path"], artifact)
            return QDialog.DialogCode.Accepted
        self.approve_batch(review=changed)
        self.assertFalse(self.artifact(self.first)["approvals"])
        self.assertFalse(self.artifact(self.second)["approvals"])
        self.messagebox.showerror.assert_called_once()
        self.execute_approved_transaction.assert_not_called()

    def test_batch_transferred_action_blocks_all_signatures_after_confirmation(self):
        def transfer(dialog):
            other = self.state.create_conversation()["conversation_id"]
            self.state.transfer_session(self.artifact(self.second)["session_id"], other, expected_owner=self.owner,
                                        expected_revision=0, expected_transaction_id=self.second)
            return QDialog.DialogCode.Accepted
        self.approve_batch(review=transfer)
        self.assertFalse(self.artifact(self.first)["approvals"])
        self.assertFalse(self.artifact(self.second)["approvals"])
        self.messagebox.showerror.assert_called_once()
        self.execute_approved_transaction.assert_not_called()

    def test_batch_save_requires_separate_confirmation_and_keeps_approval_on_cancel(self):
        self.approve_batch()
        for tx in (self.first, self.second):
            verify_approvals(self.config, self.artifact(tx))
        self.assertTrue(self.window.batch_execute_button.isEnabled())
        self.execute_approved_transaction.assert_not_called()
        self.messagebox.askyesno.return_value = False
        self.execute_batch()
        self.execute_approved_transaction.assert_not_called()
        self.assertFalse(self.window._executing)
        for tx in (self.first, self.second):
            verify_approvals(self.config, self.artifact(tx))

    def test_batch_save_executes_only_frozen_selection_in_order_and_stays_open(self):
        self.approve_batch()
        shell = self.window.root
        late = []
        def confirm(*args, **kwargs):
            late.append(self.add_action(3))
            return True
        self.messagebox.askyesno.side_effect = confirm
        self.execute_batch()
        self.wait_for_batch()
        self.assertEqual([call.args[0] for call in self.execute_approved_transaction.call_args_list], [self.first, self.second])
        self.assertIs(self.window.root, shell)
        self.assertTrue(shell.isVisible())
        self.assertFalse(self.window._queue_stopped)
        self.assertEqual(self.window.transaction_id, late[0])
        self.assertFalse(self.artifact(late[0])["approvals"])
        self.assertIn("2/2", self.window.queue_result.text())
        self.assertIn("Action1", self.window.queue_result.text())
        self.assertIn("Action2", self.window.queue_result.text())

    def test_batch_save_rejects_unsigned_selection(self):
        self.window.batch_select_all.setChecked(True)
        self.execute_batch()
        self.execute_approved_transaction.assert_not_called()
        self.messagebox.askyesno.assert_not_called()
        self.messagebox.showerror.assert_called_once()

    def test_batch_save_stops_on_unverified_or_unreleased_first_save(self):
        self.approve_batch()
        for verified, released in ((False, True), (True, False)):
            with self.subTest(verified=verified, released=released):
                # No state mutation: each incomplete writer response must stop immediately.
                self.execute_approved_transaction.return_value = {"state": "saved", "verified": verified, "session_released": released}
                self.execute_approved_transaction.side_effect = None
                self.execute_batch()
                self.wait_for_batch()
                self.assertTrue(self.window._queue_stopped)
                self.assertEqual(self.execute_approved_transaction.call_count, 1)
                self.assertEqual(self.execute_approved_transaction.call_args.args[0], self.first)
                self.assertIn("0/2", self.window.queue_result.text())
                self.assertIn("剩余 2", self.window.queue_result.text())
                self.window.close()
                self.window = self.open_window()
                self.window.batch_select_all.setChecked(True)
                self.execute_approved_transaction.reset_mock()

    def test_batch_failure_stops_later_actions_and_retains_previous_saves(self):
        third = self.add_action(3)
        self.window.refresh_approval_state()
        self.approve_batch(selected={self.first, self.second, third})
        def fail_second(tx):
            if tx == self.second:
                raise RuntimeError("offline simulated failure")
            return self.save_offline(tx)
        self.execute_approved_transaction.side_effect = fail_second
        self.execute_batch()
        self.wait_for_batch()
        self.assertEqual([call.args[0] for call in self.execute_approved_transaction.call_args_list], [self.first, self.second])
        self.assertTrue(self.window._queue_stopped)
        self.assertEqual(self.state.get_transaction(self.first)["state"], "saved")
        self.assertEqual(self.state.get_transaction(third)["state"], "awaiting_approval")
        self.assertIn("1/3", self.window.queue_result.text())
        self.assertIn("剩余 2", self.window.queue_result.text())
        self.assertIn("Action1", self.window.queue_result.text())
        self.assertNotIn("Action2", self.window.queue_result.text())
        with self.assertRaises(ApprovalWindowBusyError):
            with approval_window_lock(self.state.get_transaction(self.second)["artifact_path"]):
                self.fail("Stopped batch released its uncertain action window lock")

    def test_save_advances_to_next_form_in_same_shell_without_carrying_approval(self):
        shell = self.window.root
        self.assertEqual(self.window.transaction_id, self.first)
        self.approve_current()
        self.assertEqual(self.window.transaction_id, self.first)
        self.execute_approved_transaction.assert_not_called()
        self.assertFalse(self.artifact(self.second)["approvals"])
        self.execute_current()
        deadline = time.monotonic() + 3
        while self.window._executing and time.monotonic() < deadline:
            QTest.qWait(10)
        self.assertIs(self.window.root, shell)
        self.assertTrue(shell.isVisible())
        self.assertEqual(self.window.transaction_id, self.second)
        self.assertIn("表单2", shell.windowTitle())
        self.assertIn("动作2", shell.windowTitle())
        self.assertIn("已保存 1/2", self.window.queue_progress.text())
        self.assertFalse(self.window.execute_button.isEnabled())
        self.assertFalse(self.artifact(self.second)["approvals"])
        self.execute_approved_transaction.assert_called_once_with(self.first)
        self.assertEqual(self.state.get_session(self.state.get_transaction(self.first)["session_id"])["state"], "finished")

    def test_unverified_save_stops_queue_before_next_approval(self):
        def save_without_verification(tx):
            self.state.claim_transaction(tx)
            self.state.update_transaction(tx, "saved")
            self.state.update_session(self.state.get_transaction(tx)["session_id"], "saved", conversation_id=self.owner)
            return {"state": "saved", "verified": False, "session_released": False}
        self.execute_approved_transaction.side_effect = save_without_verification
        self.save_current()
        self.assertTrue(self.window._queue_stopped)
        self.assertEqual(self.window.transaction_id, self.first)
        self.assertFalse(self.artifact(self.second)["approvals"])
        self.window.close()
        self.window = self.open_window()
        self.assertTrue(self.window._queue_stopped)
        self.assertFalse(self.artifact(self.second)["approvals"])

    def test_empty_queue_stays_open_and_picks_up_later_preparation(self):
        self.save_current()
        self.save_current()
        shell = self.window.root
        self.assertFalse(self.window._active_review)
        self.assertTrue(shell.isVisible())
        self.assertIn("已保存 2/2", self.window.queue_progress.text())
        waiting_page = shell.centralWidget()
        self.window.refresh_approval_state()
        self.assertIs(shell.centralWidget(), waiting_page)
        third = self.add_action(3)
        self.window.refresh_approval_state()
        self.assertIs(self.window.root, shell)
        self.assertTrue(self.window._active_review)
        self.assertEqual(self.window.transaction_id, third)
        self.assertFalse(self.artifact(third)["approvals"])
        self.assertEqual(self.execute_approved_transaction.call_count, 2)

    def test_publication_list_accumulates_and_survives_reopening(self):
        self.assertNotIn("重新发布以下动作", self.window.queue_result.text())
        self.save_current()
        self.assertIn("动作1（Action1） · 表单1", self.window.queue_result.text())
        self.assertNotIn("Action2", self.window.queue_result.text())
        self.save_current()
        self.assertIn("动作1（Action1） · 表单1", self.window.queue_result.text())
        self.assertIn("动作2（Action2） · 表单2", self.window.queue_result.text())
        self.window.close()
        self.window = self.open_window()
        self.assertIn("动作1（Action1） · 表单1", self.window.queue_result.text())
        self.assertIn("动作2（Action2） · 表单2", self.window.queue_result.text())
        service = object.__new__(EditorService)
        service._conversation_id = self.owner
        service.state = self.state
        targets = service.get_edit_queue(self.queue)["publication_targets"]
        self.assertEqual([target["action_code"] for target in targets], ["Action1", "Action2"])

    def test_later_unverified_save_keeps_only_previous_publication_target(self):
        self.save_current()
        def save_without_verification(tx):
            self.state.claim_transaction(tx)
            self.state.update_transaction(tx, "saved")
            self.state.update_session(self.state.get_transaction(tx)["session_id"], "saved", conversation_id=self.owner)
            return {"state": "saved", "verified": False, "session_released": False}
        self.execute_approved_transaction.side_effect = save_without_verification
        self.save_current()
        self.assertTrue(self.window._queue_stopped)
        self.assertIn("动作1（Action1）", self.window.queue_result.text())
        self.assertNotIn("Action2", self.window.queue_result.text())
        self.window.close()
        self.window = self.open_window()
        self.assertTrue(self.window._queue_stopped)
        self.assertIn("动作1（Action1）", self.window.queue_result.text())
        self.assertNotIn("Action2", self.window.queue_result.text())

    def test_navigation_and_reopen_only_show_pending_without_signing(self):
        original = copy.deepcopy(self.artifact(self.second))
        self.window._select_queue_item(1)
        self.assertEqual(self.window.transaction_id, self.second)
        self.assertEqual(self.artifact(self.second), original)
        self.window._select_queue_item(0)
        self.approve_current()
        signed = copy.deepcopy(self.artifact(self.first))
        self.window.close()
        self.window = self.open_window()
        self.assertEqual(self.window.transaction_id, self.first)
        self.assertEqual(self.artifact(self.first), signed)
        self.assertTrue(self.window.execute_button.isEnabled())
        self.execute_approved_transaction.assert_not_called()

    def test_saved_and_planned_rows_can_be_clicked_without_signing_or_executing(self):
        self.save_current()
        planned_session, _ = self.add_planned_action(3)
        self.window.refresh_approval_state()
        unchanged_second = copy.deepcopy(self.artifact(self.second))
        saved_first = copy.deepcopy(self.artifact(self.first))
        self.choose_queue_row(0)
        self.assertEqual(self.window.queue_choices.currentData(), saved_first["session_id"])
        self.assertIn("已保存", self.window.badge.text())
        self.assertGreaterEqual(self.window.queue_details.count(), 2)
        self.assertFalse(self.window.approve_button.isEnabled())
        self.assertFalse(self.window.execute_button.isEnabled())
        self.approve_current()
        self.execute_current()
        self.choose_queue_row(2)
        self.assertEqual(self.window.queue_choices.currentData(), planned_session)
        self.assertIn("尚未提交审批", self.window.progress.text())
        self.assertGreaterEqual(self.window.queue_details.count(), 2)
        self.assertFalse(self.window._active_review)
        self.approve_current()
        self.execute_current()
        self.assertEqual(self.state.session_transactions(planned_session), [])
        self.assertEqual(self.artifact(self.first), saved_first)
        self.assertEqual(self.artifact(self.second), unchanged_second)
        self.execute_approved_transaction.assert_called_once_with(self.first)
        self.choose_queue_row(1)
        self.assertTrue(self.window._active_review)
        self.assertEqual(self.window.transaction_id, self.second)

    def test_open_popup_is_not_reset_by_timer_refresh_or_new_rows(self):
        picker = self.window.queue_choices
        picker.showPopup()
        self.window.qt_app.processEvents()
        view = picker.view()
        view.setCurrentIndex(view.model().index(1, 0))
        resets = Mock()
        picker.model().modelReset.connect(resets)
        self.add_action(3)
        QTest.qWait(1100)
        self.assertTrue(view.isVisible())
        self.assertEqual(view.currentIndex().row(), 1)
        resets.assert_not_called()
        self.assertEqual(picker.count(), 2)
        QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=view.visualRect(view.currentIndex()).center())
        self.window.qt_app.processEvents()
        self.assertEqual(self.window.transaction_id, self.second)
        self.assertEqual(self.window.queue_choices.count(), 3)
        self.assertFalse(self.artifact(self.second)["approvals"])
        self.execute_approved_transaction.assert_not_called()

    def test_planned_rows_without_transactions_keep_distinct_selection(self):
        third, _ = self.add_planned_action(3)
        fourth, _ = self.add_planned_action(4)
        self.window.refresh_approval_state()
        self.choose_queue_row(2)
        self.assertEqual(self.window.queue_choices.currentData(), third)
        self.window.refresh_approval_state()
        self.assertEqual(self.window.queue_choices.currentData(), third)
        self.choose_queue_row(3)
        self.assertEqual(self.window.queue_choices.currentData(), fourth)
        self.assertIn("Planned4", self.window.queue_choices.currentText())
        self.assertFalse(self.window.execute_button.isEnabled())
        self.assertEqual(self.state.session_transactions(third), [])
        self.assertEqual(self.state.session_transactions(fourth), [])

    def test_selected_plan_follows_its_new_approval_after_readonly_refresh(self):
        selected, plan = self.add_planned_action(3)
        self.window.refresh_approval_state()
        self.choose_queue_row(2)
        tx = self.prepare_planned_action(selected, plan)
        self.window.refresh_approval_state()
        self.assertTrue(self.window._active_review)
        self.assertEqual(self.window.transaction_id, tx)
        self.assertEqual(self.window.queue_choices.currentData(), selected)
        self.assertFalse(self.window.execute_button.isEnabled())
        self.assertFalse(self.artifact(tx)["approvals"])
        self.execute_approved_transaction.assert_not_called()

    def test_readonly_popup_keeps_choice_until_new_approval_can_be_shown(self):
        selected, plan = self.add_planned_action(3)
        self.window.refresh_approval_state()
        self.choose_queue_row(2)
        picker = self.window.queue_choices
        page = self.window.root.centralWidget()
        picker.showPopup()
        self.window.qt_app.processEvents()
        tx = self.prepare_planned_action(selected, plan)
        self.window.refresh_approval_state()
        self.assertIs(self.window.queue_choices, picker)
        self.assertIs(self.window.root.centralWidget(), page)
        self.assertTrue(picker.view().isVisible())
        self.assertFalse(self.window._active_review)
        picker.hidePopup()
        self.window.refresh_approval_state()
        self.assertTrue(self.window._active_review)
        self.assertEqual(self.window.transaction_id, tx)
        self.assertFalse(self.artifact(tx)["approvals"])
        self.execute_approved_transaction.assert_not_called()

    def test_readonly_state_change_during_popup_is_rendered_after_close(self):
        selected, _ = self.add_planned_action(3)
        self.window.refresh_approval_state()
        self.choose_queue_row(2)
        picker = self.window.queue_choices
        picker.showPopup()
        self.window.qt_app.processEvents()
        other = self.state.create_conversation()["conversation_id"]
        self.state.transfer_session(selected, other, expected_owner=self.owner, expected_revision=0,
                                    expected_transaction_id=None)
        self.window.refresh_approval_state()
        self.assertIs(self.window.queue_choices, picker)
        self.assertTrue(picker.view().isVisible())
        self.assertIn("尚未提交审批", self.window.progress.text())
        picker.hidePopup()
        self.window.refresh_approval_state()
        self.assertIn("已转交", self.window.badge.text())
        self.assertEqual(self.window.queue_choices.currentData(), selected)
        self.assertEqual(self.window.queue_details.count(), 1)
        self.assertFalse(self.window.execute_button.isEnabled())
        self.execute_approved_transaction.assert_not_called()

    def test_uncertain_failure_stops_queue_and_keeps_transaction_locked(self):
        def fail(tx):
            self.state.claim_transaction(tx)
            self.state.update_transaction(tx, "failed", "unknown commit result")
            raise RuntimeError("unknown commit result")
        self.execute_approved_transaction.side_effect = fail
        self.save_current()
        self.assertTrue(self.window._queue_stopped)
        self.assertEqual(self.window.transaction_id, self.first)
        self.assertFalse(self.window.execute_button.isEnabled())
        self.assertFalse(self.artifact(self.second)["approvals"])
        self.window._select_queue_item(1)
        self.assertEqual(self.window.transaction_id, self.first)
        with self.assertRaises(ApprovalWindowBusyError):
            with approval_window_lock(self.state.get_transaction(self.first)["artifact_path"]):
                self.fail("Uncertain action lock was released")

    def test_corrupt_next_artifact_cannot_show_stale_review_or_approve(self):
        path = self.state.get_transaction(self.second)["artifact_path"]
        artifact = self.artifact(self.second)
        artifact["desired_design"]["js_code"] = "tampered"
        save_artifact(path, artifact)
        self.save_current()
        self.assertFalse(self.window._queue_stopped)
        self.assertFalse(self.window._active_review)
        self.assertIn(self.second, self.window._isolated_candidates)
        self.assertFalse(self.window.retry_candidates_button.isHidden())
        self.approve_current()
        self.execute_current()
        self.assertFalse(self.artifact(self.second)["approvals"])
        self.execute_approved_transaction.assert_called_once_with(self.first)

    def test_bad_unexecuted_candidate_is_isolated_and_healthy_later_action_continues(self):
        third = self.add_action(3)
        path = Path(self.state.get_transaction(self.second)["artifact_path"])
        original = path.read_text(encoding="utf-8")
        path.write_text("{broken json", encoding="utf-8")
        self.save_current()
        self.assertFalse(self.window._queue_stopped)
        self.assertTrue(self.window._active_review)
        self.assertEqual(self.window.transaction_id, third)
        self.assertIn(self.second, self.window._isolated_candidates)
        self.assertFalse(self.artifact(third)["approvals"])
        with approval_window_lock(path):
            pass  # Isolation does not retain the failed candidate's window lock.
        path.write_text(original, encoding="utf-8")
        self.window._retry_isolated_candidates()
        self.assertEqual(self.window.transaction_id, self.second)
        self.assertNotIn(self.second, self.window._isolated_candidates)
        self.assertFalse(self.artifact(self.second)["approvals"])
        self.execute_approved_transaction.assert_called_once_with(self.first)

    def test_execution_started_artifact_cannot_be_isolated_as_corrupt(self):
        path = self.state.get_transaction(self.second)["artifact_path"]
        artifact = self.artifact(self.second)
        artifact["execution_started"] = True
        artifact["desired_design"]["js_code"] = "corrupt"
        save_artifact(path, artifact)
        self.save_current()
        self.assertTrue(self.window._queue_stopped)
        self.assertNotIn(self.second, self.window._isolated_candidates)
        self.execute_approved_transaction.assert_called_once_with(self.first)

    def test_transferred_pending_action_is_visible_but_not_reviewed(self):
        other = self.state.create_conversation()["conversation_id"]
        session = self.artifact(self.second)["session_id"]
        self.state.transfer_session(session, other, expected_owner=self.owner, expected_revision=0, expected_transaction_id=self.second)
        self.save_current()
        self.assertFalse(self.window._active_review)
        self.assertIn("已转交", self.window.queue_choices.itemText(1))
        self.assertFalse(self.artifact(self.second)["approvals"])

    def test_busy_next_window_is_waited_for_then_resumed(self):
        with approval_window_lock(self.state.get_transaction(self.second)["artifact_path"]):
            self.save_current()
            self.assertFalse(self.window._active_review)
            self.assertTrue(self.window._waiting_for_lock)
        self.window.refresh_approval_state()
        self.assertEqual(self.window.transaction_id, self.second)
        self.assertTrue(self.window._active_review)
        self.assertFalse(self.artifact(self.second)["approvals"])

    def test_queue_window_is_unique_and_small_layout_keeps_buttons_reachable(self):
        with self.assertRaises(ApprovalWindowBusyError):
            self.app.ApprovalQueueWindow(self.queue, self.owner)
        self.window.root.resize(640, 420)
        self.window.qt_app.processEvents()
        for button in (self.window.approve_button, self.window.execute_button, self.window.close_button):
            point = button.mapTo(self.window.root, button.rect().center())
            self.assertIs(self.window.root.childAt(point), button)
        QTest.mouseClick(self.window.approve_button, Qt.MouseButton.LeftButton)
        self.wait_for_approval()
        self.assertEqual(len(self.artifact(self.first)["approvals"]), 1)
        self.messagebox.askyesno.assert_not_called()
        self.execute_approved_transaction.assert_not_called()


if __name__ == "__main__":
    unittest.main()
