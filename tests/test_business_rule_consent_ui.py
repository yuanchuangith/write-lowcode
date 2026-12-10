"""One batch checkbox keeps rule consent quick without hiding exact evidence."""
from __future__ import annotations

import time
import unittest

from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QCheckBox, QLabel, QPlainTextEdit, QToolButton

from gxp_editor.business_rule_consent_ui import BusinessRuleConsent
from gxp_editor.qt_theme import application


def entry(transaction_id, count, *, blocked_index=None):
    changes = [{
        "id": f"rule-{index}", "status": "blocked" if index == blocked_index else "pending_confirmation",
        "title": f"更新周期培训资料 / 变更 {index + 1}", "group_key": "main", "node_key": f"node-{index}",
        "before_present": True, "after_present": True,
        "before": {"value": index}, "after": {"value": index + 1},
        "before_description": "保留周期日期", "after_description": "按周期差平移日期",
        "change_summary": "调整周期日期的计算方式", "explanation": "在原有周期上更新，不从现在重算。",
        "impact": "请核对日期为空及部分条目失败的处理。", "source_text": "保留原有周期，失败留错后继续。",
    } for index in range(count)]
    blocked = int(blocked_index is not None)
    return {"transaction_id": transaction_id, "title": f"动作 {transaction_id}", "artifact": {
        "kind": "write", "business_review": {"business_rule_review": {
            "schema_version": 1, "changes": changes, "pending_confirmation_count": count - blocked,
            "blocked_count": blocked, "status": "blocked" if blocked else "pending_confirmation" if count else "not_required",
        }}}}


class BusinessRuleConsentTests(unittest.TestCase):
    def setUp(self):
        self.app = application()
        self.app.setQuitOnLastWindowClosed(False)

    def widget(self, entries):
        result = BusinessRuleConsent(entries)
        result.resize(1100, 720)
        result.show()
        self.app.processEvents()
        self.addCleanup(self.dispose, result)
        return result

    @staticmethod
    def dispose(widget):
        widget.close()
        widget.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_one_checkbox_confirms_or_clears_all_1200_rules_across_actions(self):
        started = time.monotonic()
        widget = self.widget([entry("first", 600), entry("second", 600)])
        self.assertEqual(len(widget.findChildren(QCheckBox)), 1)
        self.assertEqual(widget.details.count(), 1)
        self.assertEqual(len(widget.findChildren(QPlainTextEdit)), 0)
        self.assertFalse(widget.is_complete())
        self.assertEqual(widget.selected_ids("first"), [])
        changed = QSignalSpy(widget.changed)

        QTest.mouseClick(widget.confirm_all, Qt.MouseButton.LeftButton)
        self.assertEqual(len(widget.selected_ids("first")), 600)
        self.assertEqual(len(widget.selected_ids("second")), 600)
        self.assertTrue(widget.is_complete())
        self.assertEqual(changed.count(), 1)

        widget.list.setCurrentRow(600)
        self.app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.assertEqual(widget.details.count(), 1)
        self.assertEqual(len(widget.findChildren(QPlainTextEdit)), 0)
        QTest.mouseClick(widget.confirm_all, Qt.MouseButton.LeftButton)
        self.assertEqual(widget.selected_ids("first"), [])
        self.assertEqual(widget.selected_ids("second"), [])
        self.assertFalse(widget.is_complete())
        self.assertEqual(changed.count(), 2)
        print(f"1200-rule batch confirmation and detail switching: {time.monotonic() - started:.3f}s")

    def test_summary_is_short_and_full_before_after_values_are_available_on_demand(self):
        widget = self.widget([entry("first", 1)])
        labels = [child.text() for child in widget.details.currentWidget().findChildren(QLabel)]
        self.assertEqual(widget.summary.text(), "本批有 1 项业务规则变更，涉及：动作 first。")
        self.assertTrue(any("调整周期日期的计算方式" in value for value in labels))
        self.assertFalse(any("助手提供" in value or "影响与待核对" in value for value in labels))
        self.assertEqual(len(widget.findChildren(QPlainTextEdit)), 0)
        button = widget.findChild(QToolButton)
        self.assertIsNotNone(button)
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        labels = [child.text() for child in widget.details.currentWidget().findChildren(QLabel)]
        self.assertTrue(any("原行为" in value for value in labels))
        self.assertTrue(any("拟改行为" in value for value in labels))
        self.assertTrue(any("需求依据：保留原有周期" in value for value in labels))
        self.assertEqual(len(widget.findChildren(QPlainTextEdit)), 2)

    def test_blocked_rule_disables_the_single_confirmation_for_the_whole_batch(self):
        widget = self.widget([entry("blocked", 2, blocked_index=1), entry("ready", 2)])
        self.assertEqual(len(widget.findChildren(QCheckBox)), 1)
        self.assertTrue(widget.confirm_all.isVisible())
        self.assertFalse(widget.confirm_all.isEnabled())
        widget.confirm_all.setChecked(True)
        self.assertFalse(widget.confirm_all.isChecked())
        self.assertEqual(widget.selected_ids("ready"), [])
        self.assertEqual(widget.selected_ids("blocked"), [])
        self.assertFalse(widget.is_complete())

    def test_scope_and_intended_behavior_are_visible_without_opening_raw_evidence(self):
        target = entry("retire", 1)
        rule = target["artifact"]["business_review"]["business_rule_review"]["changes"][0]
        rule["explanation"] = "只作废 A，B 继续使用原组号。"
        rule["write_scope"] = {"status": "passed", "reason": "写入条件命中 A，未命中同组的 B。"}
        widget = self.widget([target])
        visible = "\n".join(child.text() for child in widget.details.findChildren(QLabel) if child.isVisible())
        self.assertIn(rule["explanation"], visible)
        self.assertIn(rule["write_scope"]["reason"], visible)
        self.assertFalse(widget.is_complete())

    def test_valid_signed_receipts_are_fixed_and_expiry_requires_fresh_selection(self):
        widget = self.widget([entry("first", 2), entry("second", 1)])
        QTest.mouseClick(widget.confirm_all, Qt.MouseButton.LeftButton)
        widget.set_signed("first", ["rule-0", "rule-1"])
        self.assertEqual(widget.selected_ids("first"), ["rule-0", "rule-1"])
        QTest.mouseClick(widget.confirm_all, Qt.MouseButton.LeftButton)
        self.assertEqual(widget.selected_ids("first"), ["rule-0", "rule-1"])
        self.assertEqual(widget.selected_ids("second"), [])
        self.assertFalse(widget.is_complete())

        widget.set_signed("first", [])
        self.assertEqual(widget.selected_ids("first"), [])
        self.assertFalse(widget.is_complete())
        QTest.mouseClick(widget.confirm_all, Qt.MouseButton.LeftButton)
        self.assertEqual(widget.selected_ids("first"), ["rule-0", "rule-1"])
        self.assertEqual(widget.selected_ids("second"), ["rule-0"])
        self.assertTrue(widget.is_complete())

    def test_history_is_read_only_and_zero_changes_need_no_checkbox(self):
        widget = self.widget([entry("first", 2)])
        widget.show_history({"transaction_id": "first", "business_rule_confirmations": {"rule-0": {}}})
        self.assertFalse(widget.confirm_all.isEnabled())
        self.assertFalse(widget.confirm_all.isChecked())
        self.assertEqual(widget.selected_ids("first"), ["rule-0"])
        widget.confirm_all.setChecked(True)
        self.assertEqual(widget.selected_ids("first"), ["rule-0"])

        empty = self.widget([entry("empty", 0)])
        self.assertFalse(empty.has_content)
        self.assertFalse(empty.confirm_all.isVisible())
        self.assertTrue(empty.is_complete())
        self.assertFalse(any(box.isVisible() for box in empty.findChildren(QCheckBox)))

    def test_invalid_review_evidence_blocks_without_offering_confirmation(self):
        widget = self.widget([{"transaction_id": "bad", "title": "动作 bad", "artifact": {
            "kind": "write", "business_review": {}}}])
        self.assertTrue(widget.has_content)
        self.assertFalse(widget.is_complete())
        self.assertFalse(widget.confirm_all.isVisible())
        self.assertFalse(any(box.isVisible() for box in widget.findChildren(QCheckBox)))


if __name__ == "__main__":
    unittest.main()
