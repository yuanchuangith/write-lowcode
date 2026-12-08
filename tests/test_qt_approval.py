"""Exercise human-only approval and the real Qt worker lifecycle without a database."""
from __future__ import annotations

import copy
import importlib.util
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PySide6.QtCore import QCoreApplication, QEvent, QRect, QThread, QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QCheckBox, QDialog, QDialogButtonBox, QLabel, QToolButton

from tests.helpers import PLUGIN_ROOT, baseline, editor_config, relation, runtime_validation, transaction
from gxp_editor.execution_lock import ApprovalWindowBusyError, approval_window_lock
from gxp_editor.hashing import relation_snapshot_hash
from gxp_editor.transaction import build_transaction_artifact


class QtApprovalInteractionTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        spec = importlib.util.spec_from_file_location("qt_approval_interactions", PLUGIN_ROOT / "scripts/approval_app.py")
        self.app = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.app)
        self.artifact = transaction()
        self.state = Mock()
        self.path = Path(self.folder.name) / "approval.json"
        self.state.get_transaction.return_value = {"artifact_path": str(self.path), "state": "awaiting_approval", "session_id": self.artifact["session_id"]}
        self.session = {"id": self.artifact["session_id"], "action_name": "示例动作", "baseline": baseline(),
                        "conversation_id": "review", "owner_revision": 1, "transaction_id": "test", "state": "awaiting_approval"}
        self.state.get_session.return_value = self.session
        for target, value in (("load_config", editor_config()), ("StateStore", self.state), ("load_artifact", self.artifact),
                              ("save_artifact", None), ("execute_approved_transaction", {"state": "saved"}),
                              ("messagebox", Mock())):
            patcher = patch.object(self.app, target, return_value=value) if target != "messagebox" else patch.object(self.app, target, value)
            setattr(self, target, patcher.start())
            self.addCleanup(patcher.stop)
        secret = patch("gxp_editor.approval.approval_secret", return_value="test-secret")
        secret.start()
        self.addCleanup(secret.stop)
        self.window = self.app.ApprovalWindow("test", "review", 1)
        self.window.qt_app.setQuitOnLastWindowClosed(False)
        self.addCleanup(self.dispose_window, self.window)

    @staticmethod
    def dispose_window(window):
        window.close()
        window.root.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def wait_for_approval(self, window=None):
        window = window or self.window
        deadline = time.monotonic() + 30
        while window._approval_busy and time.monotonic() < deadline:
            QTest.qWait(10)
        self.assertFalse(window._approval_busy)

    def approve_current(self):
        self.window.approve_current()
        self.wait_for_approval()

    def execute_current(self):
        self.window.execute()
        self.wait_for_approval()

    def test_preview_never_signs_or_executes(self):
        original = copy.deepcopy(self.artifact)
        self.window.notebook.setCurrentIndex(1)
        self.window.copy_sql()
        self.window.navigate(1)
        self.assertEqual(self.artifact, original)
        self.messagebox.askyesno.assert_not_called()
        self.save_artifact.assert_not_called()
        self.execute_approved_transaction.assert_not_called()

    def use_business_rule_change(self):
        from tests.test_business_rule_approval import native_rule_artifact
        self.window.close()
        self.artifact, before = native_rule_artifact()
        self.session["baseline"] = before
        self.load_artifact.return_value = self.artifact
        self.window = self.app.ApprovalWindow("test", "review", 1)
        self.addCleanup(self.dispose_window, self.window)
        self.window.root.show()
        self.window.qt_app.processEvents()
        return self.window.business_rules.confirm_all

    def test_business_rule_checkbox_precedes_sql_approval_in_same_window(self):
        box = self.use_business_rule_change()
        row = self.artifact["business_review"]["business_rule_review"]["changes"][0]
        labels = [item.text() for item in self.window.business_rules.details.currentWidget().findChildren(QLabel)]
        self.assertIn(row["change_summary"], labels)
        self.assertFalse(any("助手提供" in text or "影响与待核对" in text for text in labels))
        details = self.window.business_rules.findChild(QToolButton)
        self.assertIsNotNone(details)
        QTest.mouseClick(details, Qt.MouseButton.LeftButton)
        labels = [item.text() for item in self.window.business_rules.details.currentWidget().findChildren(QLabel)]
        self.assertIn("原行为 · 岗位数量大于 0", labels)
        self.assertIn("拟改行为 · 岗位数量等于 1", labels)
        self.assertIn("需求依据：请核对岗位条件的变化", labels)
        self.assertFalse(box.isChecked())
        self.assertIs(self.window.notebook.currentWidget(), self.window.business_rules)
        self.assertFalse(self.window.approve_button.isEnabled())
        self.approve_current()
        self.assertFalse(self.artifact["approvals"])
        self.assertNotIn("business_rule_confirmations", self.artifact)
        QTest.mouseClick(box, Qt.MouseButton.LeftButton)
        self.assertTrue(self.window.approve_button.isEnabled())
        self.assertNotIn("business_rule_confirmations", self.artifact)
        QTest.mouseClick(self.window.approve_button, Qt.MouseButton.LeftButton)
        self.wait_for_approval()
        self.app.verify_approvals(editor_config(), self.artifact)
        self.assertTrue(self.artifact["business_rule_confirmations"])
        self.assertFalse(box.isEnabled())
        self.assertTrue(self.window.execute_button.isEnabled())
        self.messagebox.askyesno.assert_not_called()
        self.execute_approved_transaction.assert_not_called()

    def test_expired_rule_confirmation_requires_fresh_selection(self):
        box = self.use_business_rule_change()
        box.setChecked(True)
        self.approve_current()
        receipt = next(iter(self.artifact["business_rule_confirmations"].values()))
        receipt["expires_at"] = "2000-01-01T00:00:00"
        self.window.render()
        self.assertTrue(box.isEnabled())
        self.assertFalse(box.isChecked())
        self.assertFalse(self.window.approve_button.isEnabled())
        self.assertFalse(self.window.execute_button.isEnabled())

    def test_rule_selections_update_buttons_without_revalidating_or_rebuilding_preview(self):
        box = self.use_business_rule_change()
        with patch.object(self.app, "require_write_business_review") as validate, patch.object(
                self.window.text, "setPlainText") as render_sql:
            box.setChecked(True)
            self.assertTrue(self.window.approve_button.isEnabled())
            box.setChecked(False)
            self.assertFalse(self.window.approve_button.isEnabled())
            validate.assert_not_called()
            render_sql.assert_not_called()
        self.assertNotIn("business_rule_confirmations", self.artifact)
        self.assertFalse(self.artifact["approvals"])

    def test_single_approval_validation_keeps_the_ui_event_loop_responsive(self):
        box = self.use_business_rule_change()
        box.setChecked(True)
        entered, release = threading.Event(), threading.Event()
        original = self.window._validate_current
        ticks = []
        pulse = QTimer(self.window.root)
        pulse.timeout.connect(lambda: ticks.append(True))
        pulse.start(5)
        self.addCleanup(pulse.stop)

        def validate():
            self.assertIsNot(QThread.currentThread(), self.window.qt_app.thread())
            entered.set()
            if not release.wait(2):
                raise RuntimeError("offline validation timed out")
            return original()

        with patch.object(self.window, "_validate_current", side_effect=validate):
            self.window.approve_current()
            self.assertTrue(entered.wait(1))
            QTest.qWait(35)
            self.assertTrue(ticks)
            self.assertTrue(self.window._approval_busy)
            self.assertFalse(self.window.approve_button.isEnabled())
            self.assertFalse(self.artifact["approvals"])
            release.set()
            self.wait_for_approval()
        self.app.verify_approvals(editor_config(), self.artifact)
        self.execute_approved_transaction.assert_not_called()

    def test_approval_completion_and_idle_refresh_do_not_revalidate_on_the_ui_thread(self):
        box = self.use_business_rule_change()
        box.setChecked(True)
        original = self.app.require_write_business_review

        def checked_off_ui(artifact):
            self.assertIsNot(QThread.currentThread(), self.window.qt_app.thread())
            return original(artifact)

        with patch.object(self.app, "require_write_business_review", side_effect=checked_off_ui):
            self.approve_current()
            with patch.object(self.app, "approval_is_current", side_effect=AssertionError("UI hashed the candidate")):
                self.window.refresh_approval_state()
        self.assertTrue(self.window.execute_button.isEnabled())

    def test_single_save_validation_keeps_the_ui_event_loop_responsive(self):
        self.approve_current()
        entered, release = threading.Event(), threading.Event()
        original = self.window._validate_current
        ticks = []
        pulse = QTimer(self.window.root)
        pulse.timeout.connect(lambda: ticks.append(True))
        pulse.start(5)
        self.addCleanup(pulse.stop)
        self.messagebox.askyesno.return_value = False

        def validate():
            self.assertIsNot(QThread.currentThread(), self.window.qt_app.thread())
            entered.set()
            if not release.wait(2):
                raise RuntimeError("offline save validation timed out")
            return original()

        with patch.object(self.window, "_validate_current", side_effect=validate):
            self.window.execute()
            self.assertTrue(entered.wait(1))
            QTest.qWait(35)
            self.assertTrue(ticks)
            self.assertFalse(self.window.execute_button.isEnabled())
            release.set()
            self.wait_for_approval()
        self.messagebox.askyesno.assert_called_once()
        self.execute_approved_transaction.assert_not_called()
        self.assertFalse(self.window._executing)
        self.app.verify_approvals(editor_config(), self.artifact)

    @unittest.skipUnless(os.environ.get("GXP_TEST_APPROVAL_ARTIFACT"), "Provide a retained read-only artifact for size replay")
    def test_retained_large_approval_completion_uses_display_snapshot_only(self):
        path = Path(os.environ["GXP_TEST_APPROVAL_ARTIFACT"])
        retained = json.loads(path.read_text(encoding="utf-8"))
        state_path = path.parent.parent / "state" / "editor.sqlite3"
        with sqlite3.connect(state_path.as_uri() + "?mode=ro", uri=True) as db:
            old = json.loads(db.execute("SELECT baseline_json FROM sessions WHERE id=?",
                                       (retained["session_id"],)).fetchone()[0])
        retained["execution_started"] = False
        retained["executed"] = False
        for field in ("approvals", "business_rule_confirmations", "critical_acknowledgments"):
            for receipt in (retained.get(field) or {}).values():
                receipt["expires_at"] = "2099-01-01T00:00:00"
        self.artifact.clear()
        self.artifact.update(retained)
        self.session["baseline"] = old
        snapshot = {"transaction_hash": retained["transaction_hash"], "review_error": "",
                    "states": tuple(True for _ in retained["statements"]),
                    "confirmed": [row["id"] for row in retained["business_review"]["business_rule_review"]["changes"]]}
        with patch.object(self.window, "_read_display_state", return_value=snapshot):
            self.window._show_transaction()
        ticks = []
        pulse = QTimer(self.window.root)
        pulse.timeout.connect(lambda: ticks.append(True))
        pulse.start(5)
        self.addCleanup(pulse.stop)
        with patch.object(self.window, "_dispose_approval_worker"), patch.object(
                self.app, "require_write_business_review", side_effect=AssertionError("UI rechecked the report")), patch.object(
                self.app, "approval_is_current", side_effect=AssertionError("UI hashed the candidate")), patch.object(
                self.app, "verify_business_rule_confirmations", side_effect=AssertionError("UI verified signatures")):
            started = time.monotonic()
            self.window._single_approval_complete(snapshot)
            self.window.refresh_approval_state()
            elapsed = time.monotonic() - started
            QTest.qWait(20)
        self.assertTrue(ticks)
        self.assertTrue(self.window.execute_button.isEnabled())
        self.assertGreaterEqual(len(snapshot["confirmed"]), 900)
        print(f"retained approval display replay: {path.stat().st_size} bytes, {len(snapshot['confirmed'])} rules, {elapsed:.3f}s")
        self.save_artifact.assert_not_called()
        self.execute_approved_transaction.assert_not_called()

    def test_first_screen_does_not_wait_for_preview_metadata_and_result_updates_on_ui_thread(self):
        self.window.close()
        entered, release = threading.Event(), threading.Event()
        def metadata(config, expected):
            self.assertIsNot(QThread.currentThread(), self.window.qt_app.thread())
            entered.set()
            release.wait(2)
            return {"Test": {"key": "Test"}}, "metadata ready"
        self.addCleanup(release.set)
        with patch.object(self.app, "preview_registry_metadata", side_effect=metadata), \
             patch.object(self.app.ApprovalWindow, "load_preview_registry", side_effect=AssertionError("No synchronous metadata")):
            started = time.monotonic()
            self.window = self.app.ApprovalWindow("test", "review", 1)
            self.addCleanup(self.dispose_window, self.window)
            self.assertLess(time.monotonic() - started, 1)
            self.window.root.show()
            self.window.qt_app.processEvents()
            self.assertTrue(entered.wait(0.5))
            self.assertTrue(self.window.root.isVisible())
            self.assertFalse(self.window.component_review.registry)
            observed_threads = []
            original = self.window.component_review.registry_note.setText
            def record(text):
                observed_threads.append(QThread.currentThread())
                original(text)
            with patch.object(self.window.component_review.registry_note, "setText", side_effect=record):
                release.set()
                deadline = time.monotonic() + 1
                while not self.window.component_review.registry and time.monotonic() < deadline:
                    QTest.qWait(10)
            self.assertEqual(self.window.component_review.registry_note.text(), "metadata ready")
            self.assertTrue(observed_threads)
            self.assertTrue(all(thread is self.window.qt_app.thread() for thread in observed_threads))
        self.assertFalse(self.artifact["approvals"])
        self.execute_approved_transaction.assert_not_called()

    def test_small_window_keeps_action_buttons_visible_and_clickable(self):
        self.use_multiple_statements()
        self.window.header.setText("一个很长的业务动作名称" * 12)
        for count, (width, height) in enumerate(((640, 420), (850, 620)), 1):
            with self.subTest(width=width, height=height):
                self.window.root.resize(width, height)
                self.window.root.show()
                self.window.qt_app.processEvents()
                for button in (self.window.close_button, self.window.approve_button, self.window.execute_button):
                    rect = button.rect()
                    origin = button.mapTo(self.window.root, rect.topLeft())
                    self.assertGreaterEqual(origin.x(), 0)
                    self.assertGreaterEqual(origin.y(), 0)
                    self.assertLessEqual(origin.x() + button.width(), self.window.root.width())
                    self.assertLessEqual(origin.y() + button.height(), self.window.root.height())
                    center = button.mapTo(self.window.root, rect.center())
                    self.assertIs(self.window.root.childAt(center), button)
                self.messagebox.askyesno.reset_mock()
                QTest.mouseClick(self.window.approve_button, Qt.MouseButton.LeftButton)
                self.wait_for_approval()
                self.messagebox.askyesno.assert_not_called()
                self.assertEqual(len(self.artifact["approvals"]), count)
        self.assertEqual(self.save_artifact.call_count, 2)
        self.execute_approved_transaction.assert_not_called()

    def test_initial_window_fits_scaled_desktop_and_taskbar_work_area(self):
        # 1024x768 at 125% scaling gives about 819x614 logical pixels.
        available = QRect(20, 30, 819, 614)
        screen = Mock()
        screen.availableGeometry.return_value = available
        with patch.object(self.window.root, "screen", return_value=screen):
            self.window.root.fit_to_screen()
            self.window.root.show()
            self.window.qt_app.processEvents()
            self.assertTrue(available.contains(self.window.root.frameGeometry()))
            self.assertFalse(self.window.root.isMaximized())

    def test_human_approval_enables_execution_but_does_not_execute(self):
        self.approve_current()
        self.assertEqual(len(self.artifact["approvals"]), 1)
        self.save_artifact.assert_called_once()
        self.execute_approved_transaction.assert_not_called()
        self.assertTrue(self.window.execute_button.isEnabled())
        self.assertFalse(self.window.approve_button.isEnabled())
        self.messagebox.askyesno.assert_not_called()

    def test_single_approval_collects_every_critical_gap_before_signing(self):
        from tests.test_critical_review import pending_artifact

        pending_artifact(self.artifact, self.session["baseline"])
        self.window.render()
        seen = []

        def review(dialog):
            confirm = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok)
            boxes = dialog.findChildren(QCheckBox)
            self.assertEqual(len(boxes), 2)
            self.assertFalse(confirm.isEnabled())
            boxes[0].setChecked(True)
            self.assertFalse(confirm.isEnabled())
            seen.append(dialog.windowTitle())
            if len(seen) == 1:
                return QDialog.DialogCode.Rejected
            boxes[1].setChecked(True)
            self.assertTrue(confirm.isEnabled())
            return QDialog.DialogCode.Accepted

        with patch.object(QDialog, "exec", new=review):
            self.approve_current()
            self.save_artifact.assert_not_called()
            self.approve_current()
        self.assertEqual(self.save_artifact.call_count, 1, self.messagebox.showerror.call_args_list)
        self.app.verify_approvals(editor_config(), self.artifact)
        self.execute_approved_transaction.assert_not_called()

    def use_multiple_statements(self):
        self.artifact.clear()
        self.artifact.update(transaction(current_relations=[relation()], desired_relations={"new-node": "{}"}))
        self.window.render()
        self.assertEqual(len(self.artifact["statements"]), 3)

    def use_rollback(self):
        self.enterContext(patch("gxp_editor.approval.verify_rollback_source"))
        original_canvas = {"actionData": [{"key": "main", "title": "主动作", "actionType": "js", "data": [
            {"key": "value", "title": "设置操作名称", "elementKey": "SetVariable", "paramsValue": {
                "inputParams": {"variableValue": "修改前名称"}}},
        ]}], "globalVariables": []}
        current_canvas = copy.deepcopy(original_canvas)
        current_canvas["actionData"][0]["data"][0]["paramsValue"]["inputParams"]["variableValue"] = "当前错误名称"
        original = baseline(data=json.dumps(original_canvas, ensure_ascii=False),
                            js_code='function main() { return ["修改前名称"]; }', csharp_code="")
        current = baseline(data=json.dumps(current_canvas, ensure_ascii=False),
                           js_code='function main() { return {returnValue: ["当前错误名称"]}; }', csharp_code="",
                           last_modification_time="2026-12-04 10:37:43.430")
        current_relations = [relation(data='{"operation":"current"}')]
        rollback_context = {
            "schema_version": 1, "source_session_id": "a" * 32,
            "source_transaction_id": "b" * 32, "source_backup_id": "c" * 32,
            "source_saved_at": "2026-12-04T10:36:00",
            "source_content_hash": current["content_hash"],
            "source_relation_hash": relation_snapshot_hash(current_relations),
            "current_snapshot": {key: current[key] for key in (
                "id", "ref_id", "is_publish", "isDeleted", "data", "js_code", "csharp_code",
                "last_modification_time", "content_hash")} | {"relations": current_relations},
            "runtime_copy_restored": False, "manual_publication_required": True,
        }
        artifact = build_transaction_artifact(
            transaction_id="test", session_id="a" * 32, plan_id=None, kind="restore", baseline=current,
            desired_design={key: original[key] for key in ("data", "js_code", "csharp_code", "last_modification_time")},
            current_relations=current_relations, desired_relations=[relation(data='{"operation":"original"}')],
            database_safety=transaction()["database_safety"], runtime_validation=runtime_validation(""),
            rollback_context=rollback_context,
        )
        self.window.close()
        self.artifact.clear()
        self.artifact.update(artifact)
        self.session.update(id=artifact["session_id"], baseline=original, state="restore_pending")
        self.state.get_transaction.return_value["session_id"] = artifact["session_id"]
        self.window = self.app.ApprovalWindow("test", "review", 1)
        self.addCleanup(self.dispose_window, self.window)
        self.assertGreater(len(self.artifact["statements"]), 1)
        return current, original

    def test_rollback_one_click_signs_all_fixed_statements_and_accepts_writer_completion(self):
        self.use_rollback()
        self.window.root.show()
        self.window.qt_app.processEvents()
        self.assertEqual(self.window.execute_button.text(), "确认并回滚草稿")
        self.assertTrue(self.window.approve_button.isHidden())
        self.assertTrue(self.window.execute_button.isEnabled())
        self.assertFalse(self.artifact["approvals"])

        def execute(transaction_id):
            self.assertEqual(transaction_id, "test")
            self.app.verify_approvals(editor_config(), self.artifact)
            return {"state": "saved", "verified": True, "session_released": True,
                    "saved_verification": {"scope": "committed_draft_snapshot"}, "runtime_finalized": False}

        self.execute_approved_transaction.side_effect = execute
        with patch("gxp_editor.service.EditorService", side_effect=AssertionError("Writer already verified and released")):
            QTest.mouseClick(self.window.execute_button, Qt.MouseButton.LeftButton)
            self.wait_for_approval()
            deadline = time.monotonic() + 3
            while self.window._executing and time.monotonic() < deadline:
                QTest.qWait(10)
            self.window.worker.wait(1000)
        self.assertFalse(self.window._executing)
        self.assertFalse(self.window._review_blocked)
        self.assertEqual(set(self.artifact["approvals"]), {item["id"] for item in self.artifact["statements"]})
        self.assertTrue(all(item["expected_rows"] == 1 for item in self.artifact["statements"]))
        self.save_artifact.assert_called_once()
        self.execute_approved_transaction.assert_called_once_with("test")
        self.messagebox.askyesno.assert_not_called()
        self.messagebox.showerror.assert_not_called()
        self.messagebox.showinfo.assert_called_once()
        self.assertEqual(self.messagebox.showinfo.call_args.args[0], "草稿已回滚")
        self.assertIn("已发布运行版没有改动", self.messagebox.showinfo.call_args.args[1])
        self.assertFalse(self.window.root.isVisible())

    def test_rollback_preview_compares_current_snapshot_with_pre_edit_backup(self):
        current, original = self.use_rollback()
        self.assertEqual(self.window.component_review.canvases,
                         {"before": json.loads(current["data"]), "after": json.loads(original["data"])})
        self.assertEqual(self.window.code_review.sources["before"]["js_code"], current["js_code"])
        self.assertEqual(self.window.code_review.sources["after"]["js_code"], original["js_code"])
        self.assertNotEqual(self.window.code_review.sources["before"], self.window.code_review.sources["after"])
        self.assertEqual(len(self.window.component_review.items), 1)
        self.assertIn("运行版不变", self.window.progress.text())
        self.execute_approved_transaction.assert_not_called()
        self.save_artifact.assert_not_called()

    def test_each_click_approves_one_row_and_continues_in_same_window(self):
        self.use_multiple_statements()
        shell = self.window.root
        shell.show()
        self.window.qt_app.processEvents()
        statements = self.artifact["statements"]
        self.assertTrue(all(item["expected_rows"] == 1 for item in statements))
        for index, statement in enumerate(statements):
            with self.subTest(index=index):
                self.assertEqual(self.window.index, index)
                self.assertIn("批准最后一条" if index == 2 else "继续下一条", self.window.approve_button.text())
                QTest.mouseClick(self.window.approve_button, Qt.MouseButton.LeftButton)
                self.wait_for_approval()
                self.assertEqual(set(self.artifact["approvals"]), {item["id"] for item in statements[:index + 1]})
                self.assertEqual(self.save_artifact.call_count, index + 1)
                self.assertIs(self.window.root, shell)
                self.assertTrue(shell.isVisible())
                self.assertEqual(self.window.statement_list.currentRow(), min(index + 1, 2))
                self.assertEqual(self.window.execute_button.isEnabled(), index == 2)
                self.messagebox.askyesno.assert_not_called()
                self.execute_approved_transaction.assert_not_called()
        self.assertFalse(self.window.approve_button.isEnabled())
        self.assertIn("请确认保存草稿", self.window.progress.text())
        self.messagebox.askyesno.return_value = False
        self.execute_current()
        self.execute_approved_transaction.assert_not_called()
        self.assertTrue(shell.isVisible())

    def test_continuation_skips_current_approvals(self):
        self.use_multiple_statements()
        middle = self.artifact["statements"][1]
        approved = copy.deepcopy(self.app.approve_statement(editor_config(), self.artifact, middle["id"]))
        self.window.render()
        self.messagebox.askyesno.return_value = True
        self.approve_current()
        self.assertEqual(self.window.index, 2)
        self.assertEqual(self.artifact["approvals"][middle["id"]], approved)
        self.assertEqual(len(self.artifact["approvals"]), 2)
        self.assertIn("批准最后一条", self.window.approve_button.text())
        self.execute_approved_transaction.assert_not_called()

    def test_continuation_returns_to_an_earlier_expired_approval(self):
        self.use_multiple_statements()
        statements = self.artifact["statements"]
        for statement in statements[:2]:
            self.app.approve_statement(editor_config(), self.artifact, statement["id"])
        self.window.select_statement(2)
        self.artifact["approvals"][statements[0]["id"]]["expires_at"] = "2000-01-01T00:00:00"
        self.window.refresh_approval_state()
        self.messagebox.askyesno.return_value = True
        self.approve_current()
        self.assertEqual(self.window.index, 0)
        self.assertEqual(self.window.statement_list.currentRow(), 0)
        self.assertFalse(self.window.execute_button.isEnabled())
        self.approve_current()
        self.assertTrue(self.window.execute_button.isEnabled())
        self.assertEqual(self.save_artifact.call_count, 2)
        self.execute_approved_transaction.assert_not_called()

    def test_already_approved_current_item_is_not_signed_again(self):
        self.approve_current()
        original = copy.deepcopy(self.artifact)
        self.approve_current()
        self.assertEqual(self.window.index, 0)
        self.assertEqual(self.artifact, original)
        self.save_artifact.assert_called_once()
        self.messagebox.askyesno.assert_not_called()
        self.execute_approved_transaction.assert_not_called()

    def test_double_click_approves_only_the_displayed_statement(self):
        self.use_multiple_statements()
        self.window.root.show()
        self.window.qt_app.processEvents()
        button = self.window.approve_button
        QTest.mousePress(button, Qt.MouseButton.LeftButton)
        QTest.mouseRelease(button, Qt.MouseButton.LeftButton)
        QTest.mouseDClick(button, Qt.MouseButton.LeftButton)
        QTest.mouseRelease(button, Qt.MouseButton.LeftButton)
        self.wait_for_approval()
        self.assertEqual(set(self.artifact["approvals"]), {self.artifact["statements"][0]["id"]})
        self.assertEqual(self.window.index, 1)
        self.save_artifact.assert_called_once()
        self.messagebox.askyesno.assert_not_called()
        self.execute_approved_transaction.assert_not_called()

    def test_reopening_resumes_at_pending_or_expired_statement(self):
        self.use_multiple_statements()
        statements = self.artifact["statements"]
        for index in (0, 2):
            self.app.approve_statement(editor_config(), self.artifact, statements[index]["id"])
        for expected_index in (1, 0):
            with self.subTest(expected_index=expected_index):
                if expected_index == 0:
                    self.artifact["approvals"][statements[0]["id"]]["expires_at"] = "2000-01-01T00:00:00"
                self.window.close()
                original = copy.deepcopy(self.artifact)
                self.window = self.app.ApprovalWindow("test", "review", 1)
                self.addCleanup(self.dispose_window, self.window)
                self.assertEqual(self.window.index, expected_index)
                self.assertEqual(self.window.statement_list.currentRow(), expected_index)
                self.assertEqual(self.artifact, original)
        self.save_artifact.assert_not_called()
        self.execute_approved_transaction.assert_not_called()

    def test_transferred_owner_before_click_blocks_signature(self):
        self.session["owner_revision"] += 1
        self.approve_current()
        self.assertFalse(self.artifact.get("approvals"))
        self.save_artifact.assert_not_called()
        self.assertFalse(self.window.execute_button.isEnabled())
        self.assertFalse(self.window.approve_button.isEnabled())
        self.messagebox.askyesno.assert_not_called()

    def test_execute_requires_all_approvals_even_when_called_directly(self):
        self.execute_current()
        self.execute_approved_transaction.assert_not_called()
        self.messagebox.showerror.assert_called_once()

    def use_shared_account(self):
        self.artifact.clear()
        self.artifact.update(transaction(database_safety={
            "account_mode": "shared_restricted", "grants_sha256": "c" * 64,
            "shared_account": True, "privileged_shared_override": False,
        }))
        self.window.render()
        self.approve_current()
        self.messagebox.askyesno.assert_not_called()

    def test_shared_account_save_cancel_uses_one_prompt_and_never_executes(self):
        self.use_shared_account()
        original = copy.deepcopy(self.artifact)
        self.messagebox.askyesno.return_value = False
        self.execute_current()
        self.messagebox.askyesno.assert_called_once()
        title, prompt = self.messagebox.askyesno.call_args.args
        self.assertIn("保存草稿", title)
        self.assertIn("共享数据库账户", prompt)
        self.assertIn("其他客户端", prompt)
        self.assertEqual(self.artifact, original)
        self.assertFalse(self.window._executing)
        self.execute_approved_transaction.assert_not_called()

    def test_shared_account_save_accept_uses_one_prompt_and_one_worker(self):
        self.use_shared_account()
        self.messagebox.askyesno.return_value = True
        worker = Mock()
        with patch.object(self.app, "ExecutionThread", return_value=worker) as create_worker:
            self.execute_current()
            self.messagebox.askyesno.assert_called_once()
            self.assertIn("共享数据库账户", self.messagebox.askyesno.call_args.args[1])
            create_worker.assert_called_once_with("test", self.window.root)
            worker.start.assert_called_once()
            self.assertTrue(self.window._executing)
        self.window._executing = False

    def test_unverified_worker_result_keeps_window_for_recovery(self):
        self.execute_approved_transaction.return_value = {
            "state": "saved", "verified": False, "session_released": False, "verification_error": "read failed",
        }
        self.messagebox.askyesno.return_value = True
        self.approve_current()
        self.window.root.show()
        self.execute_current()
        deadline = time.monotonic() + 3
        while self.window._executing and time.monotonic() < deadline:
            QTest.qWait(10)
        self.window.worker.wait(1000)
        self.assertTrue(self.window._review_blocked)
        self.assertTrue(self.window.root.isVisible())
        self.messagebox.showinfo.assert_not_called()
        self.messagebox.showerror.assert_called_once()
        with self.assertRaises(ApprovalWindowBusyError):
            with approval_window_lock(self.path):
                self.fail("Unverified save was released by the window")

    def test_worker_keeps_window_locked_and_delivers_result_on_gui_thread(self):
        release = threading.Event()
        started = threading.Event()
        def execute(_):
            started.set()
            release.wait(3)
            return {"state": "saved", "verified": True, "session_released": True, "runtime_finalized": False}
        self.execute_approved_transaction.side_effect = execute
        result_threads = []
        self.messagebox.showinfo.side_effect = lambda *args, **kwargs: result_threads.append(QThread.currentThread())
        self.messagebox.askyesno.return_value = True
        self.approve_current()
        self.window.root.show()
        self.execute_current()
        try:
            self.assertTrue(started.wait(1))
            self.assertFalse(self.window.execute_button.isEnabled())
            self.window.root.close()
            self.assertTrue(self.window.root.isVisible())
            with self.assertRaises(ApprovalWindowBusyError):
                with approval_window_lock(self.path):
                    self.fail("Executing window released its lock")
        finally:
            release.set()
            deadline = time.monotonic() + 3
            while self.window._executing and time.monotonic() < deadline:
                QTest.qWait(10)
            self.window.worker.wait(1000)
        self.assertFalse(self.window._executing)
        self.assertEqual(result_threads, [self.window.qt_app.thread()])
        self.assertFalse(self.window.root.isVisible())
        with approval_window_lock(self.path):
            pass

    def test_component_preview_preserves_nested_nodes_and_full_parameters(self):
        from gxp_editor.qt_review_ui import ComponentReview
        before = {"actionData": [{"key": "main", "title": "主动作", "data": [
            {"key": "condition", "title": "条件", "elementKey": "IfCondition", "paramsValue": {}},
            {"key": "set", "title": "赋值", "elementKey": "SetVariable", "depth": ["condition"],
             "paramsValue": {"inputParams": {"value": "原值"}}},
        ]}], "globalVariables": []}
        after = copy.deepcopy(before)
        after["actionData"][0]["data"][1]["paramsValue"]["inputParams"]["value"] = "新值" * 500
        original = copy.deepcopy(after)
        preview = ComponentReview()
        preview.render(before, after)
        entry = preview.lookup["after"][("main", "set")]
        self.assertEqual(entry.parent().text(0), "条件")
        self.assertEqual(preview.selected_change["kind"], "修改")
        preview.open_details()
        detail = preview.dialogs[0]
        texts = detail.findChildren(self.app.QPlainTextEdit)
        self.assertTrue(any("新值" * 500 in view.toPlainText() for view in texts))
        self.assertEqual(after, original)
        detail.close()
        preview.close()
        preview.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_failed_no_write_releases_window_but_uncertain_outcome_stays_blocked(self):
        for outcome in ("failed_no_write", "failed"):
            with self.subTest(outcome=outcome):
                if outcome == "failed":
                    self.state.get_transaction.return_value["state"] = "awaiting_approval"
                    self.window = self.app.ApprovalWindow("test", "review", 1)
                    self.addCleanup(self.dispose_window, self.window)
                self.window.root.show()
                self.window.worker = Mock()
                self.window._executing = True
                self.state.get_transaction.return_value["state"] = outcome
                self.window._execution_failure("模拟连接错误")
                self.assertFalse(self.window._executing)
                self.assertFalse(self.window.execute_button.isEnabled())
                self.assertEqual(self.window.root.isVisible(), outcome == "failed")
                if outcome == "failed":
                    with self.assertRaises(ApprovalWindowBusyError):
                        with approval_window_lock(self.path):
                            self.fail("Uncertain outcome released its review window")
                else:
                    with approval_window_lock(self.path):
                        pass

    def test_history_preview_has_no_approval_or_execution_path(self):
        spec = importlib.util.spec_from_file_location("qt_history_preview", PLUGIN_ROOT / "scripts/preview_saved_approval.py")
        viewer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(viewer)
        original = copy.deepcopy(self.artifact)
        window = viewer.SavedApprovalPreview({"id": "history", "session_id": "session-1", "action_name": "历史动作"}, self.artifact, baseline())
        try:
            window.approve_current()
            self.wait_for_approval(window)
            window.execute()
            window.navigate(1)
            self.assertFalse(window.approve_button.isEnabled())
            self.assertFalse(window.execute_button.isEnabled())
            self.assertEqual(self.artifact, original)
        finally:
            self.dispose_window(window)


if __name__ == "__main__":
    unittest.main()
