"""One human confirmation for the business-rule changes in an approval batch."""
from __future__ import annotations

import json

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox, QHBoxLayout, QListWidget, QScrollArea, QSplitter, QStackedWidget,
    QSizePolicy, QToolButton, QVBoxLayout, QWidget,
)

from .approval import ApprovalError, business_rule_changes
from .component_preview import plain_description
from .qt_theme import label, text_view


class BusinessRuleConsent(QWidget):
    changed = Signal()

    def __init__(self, entries, parent=None):
        super().__init__(parent)
        self._blocked = False
        self._history = False
        self._rows = []
        self._row_indexes = {}
        self._transaction_keys = {}
        self._selected = set()
        self._signed = set()
        self._current_index = -1

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        self.summary = label(wrap=True)
        layout.addWidget(self.summary)

        self.confirm_all = QCheckBox("我已确认本批次列出的全部业务规则变更。")
        self.confirm_all.toggled.connect(self._selection_changed)
        self.confirm_all.hide()
        layout.addWidget(self.confirm_all, 0, Qt.AlignmentFlag.AlignLeft)

        splitter = QSplitter()
        self.list = QListWidget()
        self.list.setMinimumWidth(320)
        self.details = QStackedWidget()
        self.list.currentRowChanged.connect(self._show_row)
        splitter.addWidget(self.list)
        splitter.addWidget(self.details)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        layout.addWidget(splitter, 1)

        self._entries = {entry["transaction_id"]: entry for entry in entries}
        for entry in entries:
            transaction_id = entry["transaction_id"]
            self._transaction_keys[transaction_id] = []
            try:
                rows = business_rule_changes(entry["artifact"])
            except ApprovalError as exc:
                self._blocked = True
                self._rows.append({"entry": entry, "error": str(exc)})
                self.list.addItem(f"{entry['title']} · 需要重新规划")
                continue
            for row in rows:
                self._add_row(entry, row)

        self.has_content = bool(self.list.count())
        self.confirm_all.setVisible(bool(self._row_indexes))
        if self.has_content:
            self.list.setCurrentRow(0)
        self._update_summary()

    def _add_row(self, entry, row):
        key = (entry["transaction_id"], row["id"])
        blocked = row["status"] == "blocked"
        title = row.get("title") or row.get("kind") or "业务行为变更"
        summary = row.get("change_summary") or row.get("reason") or "请核对这项行为变化。"
        scope = row.get("write_scope")
        if scope:
            if scope.get("delete_mode") == "physical":
                title += " · 物理删除"
            summary = "\n".join(filter(None, (row.get("explanation"), scope["reason"])))
        self._blocked |= blocked
        self._row_indexes[key] = len(self._rows)
        self._transaction_keys[key[0]].append(key)
        self._rows.append({"entry": entry, "row": row, "key": key, "title": title,
                           "summary": summary, "blocked": blocked})
        prefix = "禁止 · " if blocked else ""
        description = f"{prefix}{entry['title']} · {title}"
        self.list.addItem(description)
        self.list.item(self.list.count() - 1).setToolTip(description)

    def _show_row(self, index):
        if index < 0 or index == self._current_index:
            return
        previous = self.details.currentWidget()
        if previous is not None:
            self.details.removeWidget(previous)
            previous.deleteLater()
        self._current_index = index
        item = self._rows[index]
        page = QWidget()
        layout = QVBoxLayout(page)
        if "error" in item:
            layout.addWidget(label(item["error"], wrap=True))
        else:
            self._build_detail(layout, item)
        self.details.addWidget(page)
        self.details.setCurrentWidget(page)

    def _build_detail(self, outer_layout, item):
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        body = QWidget()
        layout = QVBoxLayout(body)
        layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        scroll.setWidget(body)
        outer_layout.addWidget(scroll, 1)

        entry, row = item["entry"], item["row"]
        title = label(item["title"], wrap=True)
        location = " / ".join(str(value) for value in (
            entry["title"], row.get("group_title") or row.get("group_key"),
            row.get("node_title") or row.get("node_key"), row.get("field_path")) if value)
        location_label = label(location, "muted", wrap=True)
        summary = label(item["summary"], wrap=True)
        for detail_label in (title, location_label, summary):
            detail_label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
            layout.addWidget(detail_label)
        reason = row.get("reason") or "此项变更禁止放行，请修正候选。"
        if item["blocked"] and reason not in item["summary"].splitlines():
            blocked = label(reason, wrap=True)
            blocked.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
            layout.addWidget(blocked)

        evidence_button = QToolButton()
        evidence_button.setText("查看原值、拟改值和确认依据")
        evidence_button.setCheckable(True)
        layout.addWidget(evidence_button, 0, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        evidence = QWidget()
        evidence_layout = QVBoxLayout(evidence)
        evidence_layout.setContentsMargins(0, 0, 0, 0)
        evidence.hide()
        layout.addWidget(evidence, 1)
        evidence_button.toggled.connect(lambda expanded: self._toggle_evidence(
            evidence_button, evidence, evidence_layout, row, expanded))

    @staticmethod
    def _toggle_evidence(button, evidence, layout, row, expanded):
        if expanded and layout.count() == 0:
            comparison = QSplitter()
            for caption, present, value, description in (
                    ("原行为", row["before_present"], row.get("before"), row.get("before_description")),
                    ("拟改行为", row["after_present"], row.get("after"), row.get("after_description"))):
                column = QWidget()
                content = QVBoxLayout(column)
                content.setContentsMargins(0, 0, 0, 0)
                native_text = plain_description({"description": description})
                content.addWidget(label(caption + (" · " + native_text if native_text else ""), wrap=True))
                raw = json.dumps(value, ensure_ascii=False, indent=2) if present else "（不存在）"
                content.addWidget(text_view(raw), 1)
                comparison.addWidget(column)
            layout.addWidget(comparison, 1)
            source = row.get("source_text")
            if source:
                layout.addWidget(label("需求依据：" + source, "muted", wrap=True))
        evidence.setVisible(expanded)
        button.setText("收起详细对比" if expanded else "查看原值、拟改值和确认依据")

    def _selection_changed(self, checked):
        if self._history or (checked and self._blocked):
            with QSignalBlocker(self.confirm_all):
                self.confirm_all.setChecked(self.is_complete())
            return
        keys = {key for values in self._transaction_keys.values() for key in values}
        if checked:
            self._selected.update(keys - self._signed)
        else:
            self._selected.difference_update(keys - self._signed)
        self._update_summary()
        self.changed.emit()

    def _update_summary(self):
        if self._blocked:
            self.summary.setText("本批包含禁止放行或无效的业务规则变更，请修正候选后重新规划。")
        elif self._row_indexes:
            actions = list(dict.fromkeys(
                self._entries[transaction_id]["title"] for transaction_id, keys in self._transaction_keys.items()
                if keys))
            names = "、".join(actions)
            self.summary.setText(f"本批有 {len(self._row_indexes)} 项业务规则变更，涉及：{names}。")
        else:
            self.summary.setText("本批没有新增业务规则变更。")
        self._sync_confirmation()

    def _sync_confirmation(self):
        complete = self.is_complete()
        with QSignalBlocker(self.confirm_all):
            self.confirm_all.setChecked(complete)
            self.confirm_all.setEnabled(bool(self._row_indexes) and not self._blocked
                                        and not self._history and bool(set(self._row_indexes) - self._signed))

    def is_complete(self):
        return (not self._blocked and all(key in self._selected or key in self._signed
                                          for key in self._row_indexes))

    def selected_ids(self, transaction_id):
        return [key[1] for key in self._transaction_keys.get(transaction_id, ())
                if key in self._selected or key in self._signed]

    def set_signed(self, transaction_id, identifiers):
        """Show only locally verified, unexpired receipts as already confirmed."""
        requested = {(transaction_id, identifier) for identifier in identifiers}
        current = {key for key in requested if key in self._row_indexes
                   and not self._rows[self._row_indexes[key]]["blocked"]}
        prior = {key for key in self._signed if key[0] == transaction_id}
        for key in prior - current:
            self._selected.discard(key)
        self._signed.difference_update(prior)
        self._signed.update(current)
        self._selected.update(current)
        self._update_summary()

    def show_history(self, artifact):
        """Display saved receipts without creating or renewing any consent."""
        self._history = True
        transaction_id = artifact["transaction_id"]
        recorded = artifact.get("business_rule_confirmations") or {}
        current = {(tx, identifier) for tx, identifier in self._row_indexes
                   if tx == transaction_id and identifier in recorded
                   and not self._rows[self._row_indexes[tx, identifier]]["blocked"]}
        self._selected.difference_update(self._row_indexes)
        self._signed = current
        self._selected.update(current)
        self._sync_confirmation()
        self.confirm_all.setEnabled(False)
        self.summary.setText(f"历史记录：{len(current)}/{len(self._row_indexes)} 项业务规则变更留有人工确认回执。")
