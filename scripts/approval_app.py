"""Local Qt review application; SQL approval and execution remain human actions."""
from __future__ import annotations

import copy
from contextlib import ExitStack
from datetime import datetime
import json
import sys
import threading
from pathlib import Path
from typing import Any

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_ROOT / "mcp"))

from gxp_editor.ui_launch import register_window_process, report_window_heartbeat
register_window_process()
report_window_heartbeat(phase="loading_artifact")

from PySide6.QtCore import QObject, QSignalBlocker, QThread, QTimer, Qt, Signal, Slot
from shiboken6 import isValid
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFrame, QHBoxLayout, QListWidget, QListWidgetItem,
    QMainWindow, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton,
    QScrollArea, QSplitter, QTabWidget, QVBoxLayout, QWidget,
)
from gxp_editor.approval import (
    ApprovalError, acknowledge_critical_gaps, approval_is_current, approve_rollback_batch,
    approve_statement, critical_gaps, load_artifact, save_artifact, verify_approvals,
    verify_critical_acknowledgments,
    business_rule_changes, confirm_business_rules, verify_business_rule_confirmations,
)
from gxp_editor.business_rule_consent_ui import BusinessRuleConsent
from gxp_editor.action_context import action_context, context_summary, publication_notice, publication_target, queue_publication_targets
from gxp_editor.action_context_ui import ActionContextBanner
from gxp_editor.approval_display import (
    STATEMENT_LABELS, canvas_change_summary, execution_result_message, parameter_details,
    reference_repair_summary, generation_review_summary, render_full_sql, statement_scope,
)
from gxp_editor.compiler import CompilerBridge
from gxp_editor.component_preview import component_changes
from gxp_editor.config import load_config
from gxp_editor.candidate_safety import pending_candidate
from gxp_editor.execution_lock import ApprovalWindowBusyError, approval_queue_lock, approval_window_lock, execution_lock
from gxp_editor.hashing import sha256_text
from gxp_editor.qt_review_ui import CodeReview, ComponentReview
from gxp_editor.logic_review import plan_binding_hash, require_write_business_review, validate_business_review
from gxp_editor.logic_review_ui import LogicReview
from gxp_editor.qt_theme import application, label, text_view
from gxp_editor.single_row_checker import SingleRowCheckError
from gxp_editor.state import StateError, StateStore
from gxp_editor.transaction import TransactionPlanError, validate_transaction_artifact
from gxp_editor.writer import execute_approved_transaction
from gxp_editor.ui_launch import managed_window_launch, report_window_startup, report_window_heartbeat


class MessageBoxes:
    @staticmethod
    def showinfo(title, text, parent=None):
        application()
        QMessageBox.information(parent, title, text)

    @staticmethod
    def showerror(title, text, parent=None):
        application()
        QMessageBox.critical(parent, title, text)

    @staticmethod
    def askyesno(title, text, parent=None):
        application()
        return QMessageBox.question(
            parent, title, text, QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) == QMessageBox.StandardButton.Yes


messagebox = MessageBoxes()


def _critical_checklist(layout, entries):
    checks = {}
    rows = [(entry, gap) for entry in entries for gap in critical_gaps(entry["artifact"])]
    if not rows:
        return checks
    layout.addWidget(label("以下关键业务缺口仍未验证。逐项阅读后，可签署知悉并继续审阅 SQL。", wrap=True))
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    content = QWidget()
    column = QVBoxLayout(content)
    for entry, gap in rows:
        rule = next(rule for rule in entry["artifact"]["business_review"]["requirements"] if rule["id"] == gap["requirement_id"])
        evidence = label(f"{entry['title']} · {gap['requirement_id']} / {gap['evidence_id']}\n"
                         f"{rule['text']}\n{gap['reason']}", wrap=True)
        evidence.setTextFormat(Qt.TextFormat.PlainText)
        column.addWidget(evidence)
        check = QCheckBox("我已阅读这一项，了解对应业务结果仍待验证。")
        column.addWidget(check)
        checks[entry["transaction_id"], gap["gap_id"]] = check
    scroll.setWidget(content)
    layout.addWidget(scroll, 1)
    return checks


def _collect_critical_acknowledgments(parent, artifact, title):
    dialog = QDialog(parent)
    dialog.setWindowTitle("核对关键业务缺口")
    dialog.resize(700, 480)
    layout = QVBoxLayout(dialog)
    checks = _critical_checklist(layout, [{"artifact": artifact, "transaction_id": artifact["transaction_id"], "title": title}])
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
    confirm = buttons.button(QDialogButtonBox.StandardButton.Ok)
    confirm.setText("确认已阅读各项")
    confirm.setEnabled(False)
    confirm.setAutoDefault(False)
    buttons.button(QDialogButtonBox.StandardButton.Cancel).setDefault(True)
    for item in checks.values():
        item.toggled.connect(lambda: confirm.setEnabled(all(box.isChecked() for box in checks.values())))
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    if dialog.exec() != QDialog.DialogCode.Accepted:
        return None
    return [gap_id for (_, gap_id), box in checks.items() if box.isChecked()]


class ApprovalButton(QPushButton):
    def mouseDoubleClickEvent(self, event):
        # The first click already approves and advances to the next statement.
        # Swallow the second press so that it cannot approve an unread row.
        event.accept()


class ExecutionThread(QThread):
    completed = Signal(object)
    failed = Signal(object)

    def __init__(self, transaction_id, parent=None):
        super().__init__(parent)
        self.transaction_id = transaction_id

    def run(self):
        try:
            self.completed.emit(execute_approved_transaction(self.transaction_id))
        except Exception as exc:
            details = getattr(exc, "details", {})
            self.failed.emit({"message": str(exc), "reason_code": getattr(exc, "code", "execution_error"),
                              "error_details": details if isinstance(details, dict) else {}})


class BatchExecutionThread(QThread):
    completed = Signal(object)

    def __init__(self, entries, validate, state, parent=None):
        super().__init__(parent)
        self.entries = entries
        self.validate = validate
        self.state = state

    def run(self):
        saved = []
        for entry in self.entries:
            try:
                self.validate(entry, approved=True)
            except Exception as exc:
                self.completed.emit({"saved": saved, "failed": entry["transaction_id"], "error": str(exc)})
                return
        for entry in self.entries:
            try:
                self.validate(entry, approved=True)
                result = execute_approved_transaction(entry["transaction_id"])
                if (result.get("state") != "saved" or not result.get("verified") or not result.get("session_released")
                        or self.state.get_transaction(entry["transaction_id"])["state"] != "saved"
                        or self.state.get_session(entry["session_id"])["state"] != "finished"):
                    raise StateError("保存结果尚未完成核验或释放会话，请回到当前对话核对。")
                saved.append(entry["transaction_id"])
            except Exception as exc:
                self.completed.emit({"saved": saved, "failed": entry["transaction_id"], "error": str(exc)})
                return
        self.completed.emit({"saved": saved})


class ApprovalWorkThread(QThread):
    """Run local preparation/signing without touching review widgets."""
    completed = Signal(object)
    failed = Signal(str)
    progress = Signal(str)

    def __init__(self, task, parent=None):
        super().__init__(parent)
        self.task = task

    def run(self):
        try:
            self.completed.emit(self.task(self.progress.emit))
        except Exception as exc:
            self.failed.emit(str(exc))


_DISPLAY_WORKERS = set()


class BatchApprovalDialog(QDialog):
    """An explicit human decision over the complete frozen SQL batch."""

    def __init__(self, entries, parent=None):
        super().__init__(parent)
        self.setWindowTitle("批量审批：核对所选动作的全部 SQL")
        self.resize(960, 720)
        layout = QVBoxLayout(self)
        count = sum(len(entry["artifact"]["statements"]) for entry in entries)
        layout.addWidget(label(f"共 {len(entries)} 个动作、{count} 条 SQL。请核对以下全部目标、SQL 和绑定参数后批准。", wrap=True))
        chunks = []
        for position, entry in enumerate(entries, 1):
            artifact = entry["artifact"]
            chunks.append(f"=== 动作 {position}/{len(entries)}：{entry['title']} ===\n"
                          f"审批事务：{entry['transaction_id']}\nDesign ID：{artifact['design_id']}\n"
                          f"事务 SHA-256：{artifact['transaction_hash']}")
            for index, statement in enumerate(artifact["statements"], 1):
                chunks.append(f"--- SQL {index}/{len(artifact['statements'])} ---\n{statement_scope(statement)}\n\n"
                              f"完整 SQL：\n{render_full_sql(statement)}\n\n模板、绑定参数与目标：\n{parameter_details(statement)}")
        self.details = text_view("\n\n".join(chunks), code=True)
        self.business_rules = BusinessRuleConsent(entries)
        if self.business_rules.has_content:
            tabs = QTabWidget()
            tabs.addTab(self.business_rules, "业务规则变更")
            tabs.addTab(self.details, "全部 SQL 与参数")
            layout.addWidget(tabs, 1)
        else:
            layout.addWidget(self.details, 1)
        self.critical_checks = _critical_checklist(layout, entries)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        confirm = buttons.button(QDialogButtonBox.StandardButton.Ok)
        confirm.setText(f"批准所选 {len(entries)} 个动作的全部 SQL")
        def update_confirm():
            confirm.setEnabled(self.business_rules.is_complete()
                               and all(box.isChecked() for box in self.critical_checks.values()))
        update_confirm()
        confirm.setAutoDefault(False)
        for item in self.critical_checks.values():
            item.toggled.connect(update_confirm)
        self.business_rules.changed.connect(update_confirm)
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setDefault(True)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def critical_acknowledgments(self, transaction_id):
        return [gap for (tx, gap), box in self.critical_checks.items() if tx == transaction_id and box.isChecked()]

    def business_rule_confirmations(self, transaction_id):
        return self.business_rules.selected_ids(transaction_id)


class PreviewMetadataThread(QObject):
    """Only load immutable display metadata here; widgets stay on the UI thread."""
    completed = Signal(object, str, str)
    finished = Signal()

    def __init__(self, config, expected, transaction_id):
        super().__init__()  # Retained until finished, even if its window closes.
        self.config = config
        self.expected = copy.deepcopy(expected)
        self.transaction_id = transaction_id

    def run(self):
        try:
            registry, note = preview_registry_metadata(self.config, self.expected)
            self.completed.emit(registry, note, self.transaction_id)
        finally:
            self.finished.emit()

    def start(self):
        # A daemon metadata reader must not keep a closed UI process alive.
        # It owns no widgets, approvals, execution locks or database connection.
        self.thread = threading.Thread(target=self.run, daemon=True, name="gxp-preview-metadata")
        self.thread.start()


_PREVIEW_WORKERS = set()


def preview_registry_metadata(config, expected):
    if not expected:
        return {}, "未绑定元件标题元数据；按实际参数 Key 展示完整配置。"
    try:
        bridge = CompilerBridge(config)
        if sha256_text(bridge.path.read_text(encoding="utf-8")) != expected.get("bridge_sha256"):
            raise ValueError("bridge changed")
        registry = bridge._call({"command": "describe_registry"}, timeout_seconds=8)
        if (registry.get("command") != "describe_registry"
                or bridge._stable_registry_hash(registry) != expected.get("registry_hash")
                or registry.get("rule_source_sha256") != expected.get("rule_source_sha256")
                or registry.get("frontend_version") != expected.get("frontend_version")):
            raise ValueError("registry changed")
        return {element["key"]: element for element in registry["elements"]}, "配置来自草稿备份与待保存画布；参数名称来自本次审批绑定的真实元件注册表。"
    except Exception:
        return {}, "未能核对元件标题元数据；按实际参数 Key 展示，配置值保持完整。"


class ApprovalShell(QMainWindow):
    def __init__(self, controller):
        super().__init__()
        self.controller = controller
        self.setMinimumSize(640, 420)

    def fit_to_screen(self):
        # availableGeometry already accounts for Windows scaling and the taskbar.
        available = self.screen().availableGeometry()
        width = max(320, available.width() - 48)
        height = max(240, available.height() - 64)
        self.setMinimumSize(min(640, width), min(420, height))
        self.resize(min(1240, width), min(880, height))
        frame = self.frameGeometry()
        frame.moveCenter(available.center())
        self.move(frame.topLeft())

    def closeEvent(self, event):
        if self.controller._executing or getattr(self.controller, "_approval_busy", False):
            self.controller.progress.setText("正在处理审批，请等待当前步骤完成。" if getattr(
                self.controller, "_approval_busy", False) else "事务正在执行，请等待结果。")
            event.ignore()
            return
        self.controller.timer.stop()
        heartbeat = getattr(self.controller, "heartbeat_timer", None)
        if heartbeat is not None:
            heartbeat.stop()
        self.controller._release_window_lock()
        event.accept()


def card():
    frame = QFrame()
    frame.setObjectName("card")
    return frame


class ApprovalWindow(QObject):
    def __init__(self, transaction_id: str, conversation_id: str | None = None, owner_revision: int | None = None):
        super().__init__()
        self.transaction_id = transaction_id
        self.conversation_id = conversation_id
        self.owner_revision = owner_revision
        self.config = load_config()
        self.state = StateStore()
        self.transaction = self.state.get_transaction(transaction_id)
        self.path = Path(self.transaction["artifact_path"])
        self._executing = False
        self._approval_busy = False
        self._window_lock = approval_window_lock(self.path)
        self._window_lock.__enter__()
        try:
            self._initialize()
        except BaseException:
            self.close()
            raise

    def _load_transaction(self):
        self.transaction = self.state.get_transaction(self.transaction_id)
        if self.transaction["state"] != "awaiting_approval":
            raise StateError("该审批已执行或已关闭，请从当前对话核对结果或重新生成计划。")
        self.artifact = load_artifact(self.path)
        validate_transaction_artifact(self.artifact)
        self.session = self.state.get_session(self.artifact["session_id"])
        self._check_owner(self.session)
        self.index = self._next_pending_index() or 0
        self._review_blocked = False

    def _initialize(self):
        report_window_heartbeat(phase="loading_artifact")
        self._load_transaction()
        self.qt_app = application()
        self.root = ApprovalShell(self)
        self.timer = QTimer(self.root)
        self.timer.timeout.connect(self.refresh_approval_state)
        self._initialize_heartbeat()
        self._show_transaction()
        self.root.fit_to_screen()
        self.timer.start(1000)

    def _show_transaction(self):
        self._metadata_request_id = None
        self._canvas_sources = None
        context = self.artifact.get("action_context") or action_context(self.session.get("baseline"))
        title = "GXP 草稿回滚" if self.artifact.get("rollback_context") else "GXP 草稿保存审批"
        self.root.setWindowTitle(f"{title} · {context_summary(context)} · {self.session_marker()}")
        self._build_ui({}, "正在加载元件标题元数据；当前按实际参数 Key 展示完整配置。")
        self.render()
        if self.artifact.get("rollback_context"):
            self.notebook.setCurrentWidget(self.details_tabs)
            self.details_tabs.setCurrentWidget(self.changes_text)
        QTimer.singleShot(0, self._start_preview_metadata)

    def _initialize_heartbeat(self):
        self.heartbeat_timer = QTimer(self.root)
        self.heartbeat_timer.timeout.connect(self._heartbeat)
        self.heartbeat_timer.start(1000)

    def _heartbeat(self):
        report_window_heartbeat(phase="executing" if self._executing else "loading_preview" if getattr(self, "_metadata_pending", False) else "review",
                                executing=self._executing)

    def _start_preview_metadata(self):
        if not isValid(self.root) or not self.root.isVisible() or not getattr(self, "_active_review", True):
            return
        if getattr(self, "_metadata_request_id", None) == self.transaction_id:
            return
        self._metadata_request_id = self.transaction_id
        self._metadata_pending = True
        expected = (self.artifact.get("compiler_evidence") or {}).get("compiler_binding") or {}
        worker = PreviewMetadataThread(self.config, expected, self.transaction_id)
        _PREVIEW_WORKERS.add(worker)
        worker.completed.connect(self._preview_metadata_ready)
        worker.finished.connect(lambda: (_PREVIEW_WORKERS.discard(worker), worker.deleteLater()))
        worker.start()

    @Slot(object, str, str)
    def _preview_metadata_ready(self, registry, note, transaction_id):
        if (not isValid(self.root) or not self.root.isVisible() or self.transaction_id != transaction_id
                or not getattr(self, "_active_review", True)):
            return  # A prior queue item's metadata cannot touch the next item.
        self.component_review.registry = registry
        self._metadata_pending = False
        self.component_review.registry_note.setText(note)
        selected = self.component_review.selected_change
        if selected:
            self.component_review.select_canvas_node(*self.component_review.identity(selected["after"] or selected["before"]))

    def _check_owner(self, session):
        if session.get("transaction_id") != self.transaction_id or session["state"] not in {"awaiting_approval", "restore_pending"}:
            raise StateError("该会话已结束或已有其他审批，原审批窗口不能继续操作。")
        if (self.conversation_id is not None and (session.get("conversation_id") or "") != self.conversation_id
                or self.owner_revision is not None and session.get("owner_revision", 0) != self.owner_revision):
            raise StateError("该审批流程已转交给其他对话。请使用当前归属对话打开。")

    def _build_ui(self, registry, registry_note):
        body = QWidget()
        self.root.setCentralWidget(body)
        shell = QVBoxLayout(body)
        shell.setContentsMargins(0, 0, 0, 0)
        shell.setSpacing(0)
        self.content_scroll = QScrollArea()
        self.content_scroll.setWidgetResizable(True)
        self.content_scroll.setFrameShape(QFrame.Shape.NoFrame)
        content = QWidget()
        page = QVBoxLayout(content)
        page.setContentsMargins(0, 0, 0, 0)
        page.setSpacing(0)
        heading = QVBoxLayout()
        heading.setContentsMargins(16, 10, 16, 8)
        context = self.artifact.get("action_context") or action_context(self.session.get("baseline"))
        self.target_context = ActionContextBanner(context, compact=True)
        self.header = self.target_context.action_label
        toolbar = self.target_context.toolbar
        rollback_context = self.artifact.get("rollback_context")
        title = label("草稿回滚" if rollback_context else "草稿审批")
        title.setStyleSheet("font-size: 20px; font-weight: 700;")
        toolbar.insertWidget(0, title)
        self.approved_metric = label("")
        self.changed_metric = label("")
        metrics = QHBoxLayout()
        metrics.setSpacing(6)
        for value, caption in ((self.approved_metric, "回滚 SQL" if rollback_context else "SQL 审批"),
                               (self.changed_metric, "差异" if rollback_context else "画布")):
            hint = label(caption, "muted")
            hint.setStyleSheet("font-size: 11px;")
            metrics.addWidget(hint)
            value.setStyleSheet("font-weight: 600;")
            metrics.addWidget(value)
        toolbar.insertLayout(toolbar.indexOf(self.target_context.copy_button), metrics)
        notice = label("仅恢复草稿" if rollback_context else "仅保存草稿", "muted")
        notice.setStyleSheet("font-size: 11px;")
        notice.setToolTip("此次仅恢复未发布草稿；运行版不变，需在 GXP 发布后才会生效。"
                          if rollback_context else "此次仅保存未发布草稿，手动发布后才会生效。")
        toolbar.insertWidget(toolbar.indexOf(self.target_context.copy_button), notice)
        self.badge = label("等待审批", "badge")
        self.badge.setStyleSheet("font-size: 11px; padding: 4px 8px;")
        toolbar.insertWidget(toolbar.indexOf(self.target_context.copy_button), self.badge)
        heading.addWidget(self.target_context)
        if rollback_context:
            heading.addWidget(label(
                f"将回滚到 {rollback_context['source_saved_at']} 保存前的草稿版本。"
                "一次确认会批准并执行下方全部单行 SQL；运行版不会改变。",
                "muted", wrap=True))
        page.addLayout(heading)
        workspace = QSplitter(Qt.Orientation.Horizontal)
        sidebar = card()
        side_layout = QVBoxLayout(sidebar)
        side_layout.setContentsMargins(10, 14, 10, 10)
        side_layout.addWidget(label("回滚语句" if rollback_context else "待审批语句", "eyebrow"))
        self.statement_list = QListWidget()
        self.statement_list.setObjectName("statements")
        self.statement_list.setMinimumWidth(160)
        self.statement_list.currentRowChanged.connect(self.select_statement)
        side_layout.addWidget(self.statement_list, 1)
        side_layout.addWidget(label("一次确认会审批并执行全部回滚 SQL\n每条 SQL 仍限定单行" if rollback_context else
                                    "草稿主记录的修改合并审批\n关联记录有额外 SQL 时分别审批\n全部批准后确认保存",
                                    "muted", wrap=True))
        workspace.addWidget(sidebar)
        review = QWidget()
        review_layout = QVBoxLayout(review)
        review_layout.setContentsMargins(0, 0, 0, 0)
        review_layout.setSpacing(10)
        self.notebook = QTabWidget()
        self.notebook.setDocumentMode(True)
        side_titles = {"before": "回滚前 · 当前草稿", "after": "回滚后 · 原备份"} if rollback_context else None
        self.component_review = ComponentReview(registry, registry_note, side_titles=side_titles)
        self.code_review = CodeReview(side_titles=side_titles)
        self.logic_review = LogicReview()
        self.logic_review.navigate_requested.connect(self.navigate_review_target)
        self.notebook.addTab(self.logic_review, "业务逻辑验收")
        rule_entries = [{"artifact": self.artifact, "transaction_id": self.transaction_id,
                         "title": context_summary(context)}] if (
            self.transaction["state"] == "awaiting_approval"
            or "business_rule_review" in (self.artifact.get("business_review") or {})) else []
        self.business_rules = BusinessRuleConsent(rule_entries)
        self.business_rules.changed.connect(self._update_consent_controls)
        if self.business_rules.has_content:
            self.notebook.addTab(self.business_rules, "业务规则变更")
            self.notebook.setCurrentWidget(self.business_rules)
        self.notebook.addTab(self.component_review, "元件预览")
        self.target_context.bind_reviews(self.notebook, self.logic_review, self.component_review)
        self.notebook.addTab(self.code_review, "代码对比")
        sql_page = QWidget()
        sql_layout = QVBoxLayout(sql_page)
        sql_layout.setContentsMargins(14, 14, 14, 14)
        toolbar = QHBoxLayout()
        self.wrap_sql = QCheckBox("自动换行")
        self.wrap_sql.toggled.connect(self.toggle_wrap)
        toolbar.addWidget(self.wrap_sql)
        toolbar.addStretch()
        for title, handler in (("复制完整 SQL", self.copy_sql), ("导出 SQL…", self.export_sql)):
            button = QPushButton(title)
            button.clicked.connect(handler)
            toolbar.addWidget(button)
        sql_layout.addLayout(toolbar)
        self.text = text_view(code=True)
        sql_layout.addWidget(self.text, 1)
        self.notebook.addTab(sql_page, "SQL 语句")
        self.details_tabs = QTabWidget()
        self.changes_text = text_view()
        self.raw_changes_text = text_view(code=True)
        self.params_text = text_view(code=True)
        self.validation_text = text_view()
        for title, view in (
            ("本次改动", self.changes_text), ("原始节点", self.raw_changes_text),
            ("模板与参数", self.params_text), ("校验与指纹", self.validation_text),
        ):
            self.details_tabs.addTab(view, title)
        if rollback_context:
            sql_batch = []
            for index, statement in enumerate(self.artifact["statements"], 1):
                sql_batch.append(f"--- SQL {index}/{len(self.artifact['statements'])} ---\n"
                                 f"{statement_scope(statement)}\n\n完整 SQL：\n{render_full_sql(statement)}\n\n"
                                 f"模板、绑定参数与目标：\n{parameter_details(statement)}")
            self.details_tabs.addTab(text_view("\n\n".join(sql_batch), code=True), "完整回滚 SQL")
        repairs = (self.artifact.get("compiler_evidence") or {}).get("reference_repairs") or []
        if repairs:
            self.details_tabs.addTab(text_view(reference_repair_summary(repairs)), "引用修复来源")
        evidence = self.artifact.get("compiler_evidence") or {}
        if evidence.get("generation") or evidence.get("generation_selection"):
            self.details_tabs.addTab(text_view(generation_review_summary(evidence)), "生成范围与旧问题")
        self.notebook.addTab(self.details_tabs, "审批详情")
        review_layout.addWidget(self.notebook, 1)
        self.summary = text_view()
        self.details_tabs.insertTab(0, self.summary, "当前语句范围")
        workspace.addWidget(review)
        workspace.setStretchFactor(0, 0)
        workspace.setStretchFactor(1, 1)
        workspace.setSizes([215, 970])
        area = QHBoxLayout()
        area.setContentsMargins(16, 0, 16, 8)
        area.addWidget(workspace)
        page.addLayout(area, 1)
        self.content_scroll.setWidget(content)
        shell.addWidget(self.content_scroll, 1)
        footer = QFrame()
        footer.setObjectName("footer")
        footer_layout = QVBoxLayout(footer)
        footer_layout.setContentsMargins(16, 5, 16, 6)
        footer_layout.setSpacing(3)
        status = QHBoxLayout()
        self.progress = label("", "muted", wrap=True)
        self.progress.setMaximumHeight(38)
        status.addWidget(self.progress, 1)
        self.progress_bar = QProgressBar()
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setFixedWidth(110)
        status.addWidget(self.progress_bar)
        footer_layout.addLayout(status)
        actions = QHBoxLayout()
        self.close_button = QPushButton("稍后处理")
        self.close_button.setToolTip("关闭窗口，保留待审批内容，不执行 SQL。")
        self.close_button.clicked.connect(self.close)
        self.approve_button = ApprovalButton("批准当前语句")
        self.approve_button.setObjectName("approve")
        self.approve_button.clicked.connect(self.approve_current)
        self.execute_button = QPushButton("确认并回滚草稿" if rollback_context else "执行并保存草稿")
        self.execute_button.setObjectName("primary")
        self.execute_button.clicked.connect(self.execute)
        actions.addWidget(self.close_button)
        actions.addStretch()
        for button in (self.approve_button, self.execute_button):
            button.setAutoDefault(False)
            actions.addWidget(button)
        footer_layout.addLayout(actions)
        shell.addWidget(footer)

    def _release_window_lock(self):
        lock = self._window_lock
        self._window_lock = None
        if lock is not None:
            lock.__exit__(None, None, None)

    def close(self):
        root = getattr(self, "root", None)
        if root is not None:
            root.close()
        if not self._executing and not getattr(self, "_approval_busy", False):
            self._release_window_lock()

    def select_statement(self, index):
        if getattr(self, "_approval_busy", False):
            return
        if 0 <= index < len(self.artifact["statements"]):
            self.index = index
            self.render(self._display_state_now())

    def navigate_review_target(self, group_key, node_key, field_path=""):
        self.notebook.setCurrentWidget(self.component_review)
        self.component_review.select_canvas_node(group_key, node_key)
        if field_path:
            self.component_review.views.setCurrentWidget(self.component_review.parameters)
            parts = field_path.replace("/", ".").split(".")
            section = next((index for index, part in enumerate(parts) if part in {"inputParams", "outputParams"}), None)
            field = parts[section + 1] if section is not None and len(parts) > section + 1 else parts[-1]
            for index in range(self.component_review.parameters.topLevelItemCount()):
                entry = self.component_review.parameters.topLevelItem(index)
                if entry.data(0, Qt.ItemDataRole.UserRole) == field:
                    self.component_review.parameters.setCurrentItem(entry)
                    self.component_review.parameters.scrollToItem(entry)
                    break

    def navigate(self, direction):
        self.select_statement(max(0, min(len(self.artifact["statements"]) - 1, self.index + direction)))

    def _next_pending_index(self, start=0, *, states=None):
        statements = self.artifact["statements"]
        states = states if states is not None else tuple(approval_is_current(self.artifact, item) for item in statements)
        for offset in range(len(statements)):
            index = (start + offset) % len(statements)
            if not states[index]:
                return index
        return None

    def toggle_wrap(self):
        self.text.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth if self.wrap_sql.isChecked() else QPlainTextEdit.LineWrapMode.NoWrap)

    def copy_sql(self):
        QApplication.clipboard().setText(render_full_sql(self.current()))
        self.progress.setText("已复制当前语句的完整 SQL")

    def export_sql(self):
        path, _ = QFileDialog.getSaveFileName(self.root, "导出当前语句的完整 SQL", f"gxp-{self.transaction_id[:8]}-{self.index + 1}.sql", "SQL 文件 (*.sql);;所有文件 (*)")
        if path:
            try:
                Path(path).write_text(render_full_sql(self.current()) + "\n", encoding="utf-8")
                self.progress.setText("完整 SQL 已导出")
            except OSError as exc:
                messagebox.showerror("导出失败", str(exc), parent=self.root)

    def _read_display_state(self, *, review_checked=False, artifact=None):
        """Compute a display snapshot in the same worker that checked the candidate."""
        artifact = self.artifact if artifact is None else artifact
        error = ""
        if not review_checked:
            try:
                require_write_business_review(artifact)
            except ValueError as exc:
                error = str(exc)
        states = tuple(approval_is_current(artifact, item) for item in artifact["statements"])
        try:
            rows = business_rule_changes(artifact)
        except ApprovalError:
            rows = []
        if self.transaction.get("state") == "awaiting_approval":
            try:
                verify_business_rule_confirmations(self.config, artifact)
                confirmed = [row["id"] for row in rows]
            except ApprovalError:
                confirmed = []
        else:
            # Finished history is display-only; do not load/create secrets or
            # make archived approval visibility depend on current keyring state.
            receipts = artifact.get("business_rule_confirmations") or {}
            confirmed = [row["id"] for row in rows if row["id"] in receipts]
        return {"transaction_hash": artifact["transaction_hash"], "states": states,
                "confirmed": confirmed, "review_error": error}

    def _display_state_now(self):
        """Expiry-only UI hints; actions still validate the full candidate in a worker."""
        snapshot = self._display_state
        if snapshot["transaction_hash"] != self.artifact.get("transaction_hash"):
            return {**snapshot, "states": tuple(False for _ in self.artifact["statements"]),
                    "confirmed": [], "review_error": "候选内容已改变，请重新核对。"}
        now = datetime.now()

        def unexpired(receipt):
            try:
                return datetime.fromisoformat(receipt["expires_at"]) >= now
            except (KeyError, TypeError, ValueError):
                return False

        rule_receipts = self.artifact.get("business_rule_confirmations") or {}
        confirmed = snapshot["confirmed"]
        if confirmed and any(not unexpired(rule_receipts.get(key)) for key in confirmed):
            confirmed = []
        shared_current = (len(confirmed) == len(snapshot["confirmed"])
                          and all(unexpired(row) for row in (self.artifact.get("critical_acknowledgments") or {}).values()))
        approvals = self.artifact.get("approvals") or {}
        states = tuple(prior and shared_current and unexpired(approvals.get(item["id"]))
                       for prior, item in zip(snapshot["states"], self.artifact["statements"]))
        return {**snapshot, "states": states, "confirmed": confirmed}

    def render(self, display_state=None):
        statements = self.artifact["statements"]
        statement = self.current()
        display_state = self._read_display_state() if display_state is None else display_state
        self._display_state = display_state
        states = display_state["states"]
        self._last_approval_state = states
        count = sum(states)
        single_draft_update = len(statements) == 1 and statement["kind"] == "update_design"
        rollback_context = self.artifact.get("rollback_context")
        self.badge.setText("正在保存…" if self._executing else "全部已批准" if all(states) else "等待人工审批")
        self.approved_metric.setText(f"{count} / {len(statements)}")
        self.progress_bar.setRange(0, len(statements))
        self.progress_bar.setValue(count)
        self.progress.setText(
            f"将恢复到 {rollback_context['source_saved_at']} 保存前的草稿；运行版不变。点击一次确认回滚 {len(statements)} 条单行 SQL。"
            if rollback_context else
            f"全部 {len(statements)} 条已批准 · 请确认保存草稿"
            if all(states) else
            "本次草稿更新只需审批一次" if single_draft_update else
            f"当前第 {self.index + 1}/{len(statements)} 条 · 已批准 {count}/{len(statements)} · 每条仅影响 1 行"
        )
        self.approve_button.setText(
            "本条已批准" if states[self.index] else
            "批准本次草稿更新" if single_draft_update else
            "批准本条，继续下一条" if len(statements) - count > 1 else "批准最后一条"
        )
        self.approve_button.setToolTip(
            "点击即批准本次草稿更新，无需再次确认。画布、JS 和 C# 合为一条 SQL；批准后请确认保存。"
            if single_draft_update else
            "点击即批准当前 SQL 及其参数和目标记录，自动切换到下一项；全部批准后确认保存。"
        )
        if rollback_context:
            self.execute_button.setText("确认并回滚草稿")
            self.execute_button.setToolTip("查看本次差异和完整回滚 SQL 后，一次确认即可审批并执行草稿回滚。已发布运行版不会改变。")
        with QSignalBlocker(self.statement_list):
            self.statement_list.clear()
            for index, item in enumerate(statements):
                self.statement_list.addItem(f"{'✓' if states[index] else '○'}  语句 {index + 1}\n{STATEMENT_LABELS.get(item['kind'], item['kind'])}")
            self.statement_list.setCurrentRow(self.index)
        self.summary.setPlainText(statement_scope(statement))
        self.text.setPlainText(render_full_sql(statement))
        self.params_text.setPlainText(parameter_details(statement))
        self.validation_text.setPlainText(json.dumps({
            "事务 ID": self.transaction_id, "会话": self.session_marker(),
            "语句 SHA-256": statement["statement_hash"], "SQL SHA-256": statement["sql_sha256"],
            "Design ID": statement["design_id"], "预计影响行数": statement["expected_rows"],
            "修改前哈希": statement["old_hash"], "修改后哈希": statement["new_hash"],
            "运行引用校验（提示）": self.artifact["runtime_validation"],
            "数据库账户安全": self.artifact["database_safety"],
            "编译与引用校验": (self.artifact.get("compiler_evidence") or {}).get("validation"),
            **({"接口配置来源（草稿快照，未实时查询接口目录）": self.artifact["compiler_evidence"]["interface_metadata"]}
               if (self.artifact.get("compiler_evidence") or {}).get("interface_metadata") else {}),
            "说明": "完整 SQL 为审阅副本，执行使用已签名模板及绑定参数。此次仅保存草稿，需手动发布。本程序不调用后端编辑/发布接口、不修改 Redis 或 DLL/PDB。",
        }, ensure_ascii=False, indent=2))
        rollback_context = self.artifact.get("rollback_context")
        review_baseline = (rollback_context["current_snapshot"] if rollback_context
                           else self.session["baseline"])
        sources = review_baseline["data"], self.artifact["desired_design"]["data"]
        if getattr(self, "_canvas_sources", None) != sources:
            before, after = (json.loads(source) for source in sources)
            changes = component_changes(before, after)
            self.component_review.render(before, after, changes=changes)
            self.logic_review.set_report(self.artifact.get("business_review"), before=before, after=after,
                                         action_context=self.target_context.context)
            self.code_review.set_canvas_context(before, after, changes=changes)
            self.changes_text.setPlainText(canvas_change_summary(before, after, changes=changes))
            self.raw_changes_text.setPlainText(self.change_details(changes))
            self.changed_metric.setText(f"{len(changes)} 项")
            self._canvas_sources = sources
        self.code_review.update_sources(review_baseline, self.artifact["desired_design"])
        ready = self.transaction["state"] == "awaiting_approval" and not self.artifact.get("execution_started") and not self._executing and not self._review_blocked
        if display_state["review_error"]:
            ready = False
            self.progress.setText(f"仅可查看：业务验收证据不足或已过期，请重新规划。{display_state['review_error']}")
        rollback_context = self.artifact.get("rollback_context")
        self.approve_button.setVisible(not rollback_context)
        if self.transaction["state"] == "awaiting_approval":
            self.business_rules.set_signed(self.transaction_id, display_state["confirmed"])
        else:
            self.business_rules.show_history(self.artifact)
            self.business_rules.setEnabled(False)
        self._review_ready = ready
        self._update_consent_controls()

    @Slot()
    def _update_consent_controls(self):
        # Selections are UI state, not a reason to regenerate/revalidate the
        # complete review or replace its SQL and code previews.
        states = self._last_approval_state
        ready = (getattr(self, "_review_ready", False) and not self._executing
                 and not self._review_blocked and not getattr(self, "_approval_busy", False)
                 and self.transaction["state"] == "awaiting_approval")
        rollback_context = self.artifact.get("rollback_context")
        rules_ready = self.business_rules.is_complete()
        if ready and not rules_ready:
            self.progress.setText("请在“业务规则变更”中确认本次变更，再批准 SQL。")
        elif ready and self.business_rules.has_content and not all(states):
            self.progress.setText("业务规则已确认，可以批准本次草稿更新。")
        self.approve_button.setEnabled(ready and rules_ready and not states[self.index])
        self.execute_button.setEnabled(ready if rollback_context else ready and rules_ready and all(states))
        self.close_button.setEnabled(not self._executing and not getattr(self, "_approval_busy", False))

    def refresh_approval_state(self):
        if self._executing or self._approval_busy:
            return
        try:
            self.transaction = self.state.get_transaction(self.transaction_id)
            self._check_owner(self.state.get_session(self.artifact["session_id"], include_baseline=False))
            display_state = self._display_state_now()
            if (display_state["states"] != self._last_approval_state
                    or display_state["confirmed"] != self._display_state["confirmed"]
                    or self.transaction["state"] != "awaiting_approval"):
                self.render(display_state)
        except Exception as exc:
            self._block_review(str(exc))

    def _block_review(self, error):
        self._review_blocked = True
        self.approve_button.setEnabled(False)
        self.execute_button.setEnabled(False)
        self.badge.setText("审批已停止")
        self.progress.setText(error)
        self.timer.stop()

    def _validate_current(self):
        self.transaction = self.state.get_transaction(self.transaction_id)
        self._check_owner(self.state.get_session(self.artifact["session_id"]))
        validate_transaction_artifact(self.artifact)
        require_write_business_review(self.artifact)
        on_disk = load_artifact(self.path)
        validate_transaction_artifact(on_disk)
        require_write_business_review(on_disk)
        if on_disk["transaction_hash"] != self.artifact["transaction_hash"]:
            raise TransactionPlanError("审批内容已改变，请重新生成并检查。")
        if self.transaction["state"] != "awaiting_approval" or on_disk.get("execution_started") or self.artifact.get("execution_started"):
            raise StateError("该事务已经尝试执行或已关闭，必须重新生成事务并逐条审批。")

    def _start_approval_work(self, task, complete, failed):
        self._approval_worker = ApprovalWorkThread(task, self.root)
        self._approval_worker.progress.connect(self._approval_progress)
        self._approval_worker.completed.connect(complete)
        self._approval_worker.failed.connect(failed)
        self._approval_worker.start()

    @Slot(str)
    def _approval_progress(self, text):
        self.progress.setText(text)

    def _dispose_approval_worker(self):
        self._approval_worker.wait()
        self._approval_worker.deleteLater()
        self._approval_worker = None

    def approve_current(self):
        if self._executing or self._review_blocked or self._approval_busy:
            return
        if not self.business_rules.is_complete():
            self.notebook.setCurrentWidget(self.business_rules)
            self.progress.setText("请先确认本次业务规则变更。")
            return
        self._single_statement_id = self.current()["id"]
        self._single_rule_ids = self.business_rules.selected_ids(self.transaction_id)
        self._approval_busy = True
        self.business_rules.setEnabled(False)
        self.timer.stop()
        self._update_consent_controls()
        self.progress.setText("正在核对本次审批，请稍候…")
        self._start_approval_work(self._prepare_current_approval, self._single_approval_prepared,
                                  self._single_approval_failed)

    def _prepare_current_approval(self, progress):
        self._validate_current()
        statement = next(item for item in self.artifact["statements"] if item["id"] == self._single_statement_id)
        if approval_is_current(self.artifact, statement):
            return {"already_approved": True, "display_state": self._read_display_state(review_checked=True)}
        try:
            verify_critical_acknowledgments(self.config, self.artifact)
            needs_acknowledgments = False
        except ApprovalError:
            if not critical_gaps(self.artifact):
                raise
            needs_acknowledgments = True
        return {"needs_acknowledgments": needs_acknowledgments}

    @Slot(object)
    def _single_approval_prepared(self, result):
        self._dispose_approval_worker()
        if result.get("already_approved"):
            self._finish_single_approval()
            self.render(result["display_state"])
            return
        acknowledgments = None
        if result["needs_acknowledgments"]:
            acknowledgments = _collect_critical_acknowledgments(self.root, self.artifact,
                context_summary(self.target_context.context))
            if acknowledgments is None:
                self._finish_single_approval()
                return
        self.progress.setText("正在签署审批，请稍候…")
        statement_id, rule_ids = self._single_statement_id, self._single_rule_ids
        self._start_approval_work(lambda progress: self._sign_current_approval(
            statement_id, rule_ids, acknowledgments), self._single_approval_complete,
            self._single_approval_failed)

    def _sign_current_approval(self, statement_id, rule_ids, acknowledgments):
        with execution_lock(self.path):
            self._validate_current()
            try:
                verify_business_rule_confirmations(self.config, self.artifact)
            except ApprovalError:
                confirm_business_rules(self.config, self.artifact, rule_ids)
            if acknowledgments is not None:
                acknowledge_critical_gaps(self.config, self.artifact, acknowledgments)
            approve_statement(self.config, self.artifact, statement_id)
            save_artifact(self.path, self.artifact)
        return self._read_display_state(review_checked=True)

    @Slot(object)
    def _single_approval_complete(self, display_state):
        self._dispose_approval_worker()
        self._finish_single_approval()
        next_index = self._next_pending_index(self.index + 1, states=display_state["states"])
        if next_index is not None:
            self.index = next_index
        self.render(display_state)

    @Slot(str)
    def _single_approval_failed(self, error):
        self._dispose_approval_worker()
        self._finish_single_approval()
        self._block_review(error)
        messagebox.showerror("已阻止审批", error, parent=self.root)

    def _finish_single_approval(self):
        self._approval_busy = False
        self.business_rules.setEnabled(True)
        self._update_consent_controls()
        if not getattr(self, "_queue_stopped", False):
            self.timer.start(1000)

    def execute(self):
        if self._executing or self._review_blocked or getattr(self, "_approval_busy", False):
            return
        self._approval_busy = True
        self.business_rules.setEnabled(False)
        self.timer.stop()
        self._update_consent_controls()
        self.progress.setText("正在核对保存范围和审批签名，请稍候…")
        self._start_approval_work(self._prepare_execute, self._execute_prepared, self._execute_preflight_failed)

    def _prepare_execute(self, progress):
        self._validate_current()
        rollback = bool(self.artifact.get("rollback_context"))
        if not rollback:
            verify_approvals(self.config, self.artifact)
        return rollback

    @Slot(object)
    def _execute_prepared(self, rollback):
        self._dispose_approval_worker()
        try:
            if not rollback:
                prompt = "SQL 审批已完成。现在将重新锁定并校验草稿，在同一事务中保存全部修改。\n\n保存后仍需在平台手动发布。"
                if self.artifact["database_safety"].get("shared_account"):
                    prompt += "\n\n当前使用共享数据库账户；本插件的限制不能缩小该账户在其他客户端中的权限。"
                if not messagebox.askyesno("执行并保存草稿", prompt + "\n\n确认执行？", parent=self.root):
                    self._finish_single_approval()
                    return
            self.progress.setText("正在复核保存条件，请稍候…")
            self._start_approval_work(self._finalize_execute, self._execute_ready, self._execute_preflight_failed)
        except Exception as exc:
            self._finish_single_approval()
            messagebox.showerror("暂时无法执行", str(exc), parent=self.root)

    def _finalize_execute(self, progress):
        with execution_lock(self.path):
            self._validate_current()
            if self.artifact.get("rollback_context"):
                approve_rollback_batch(self.config, self.artifact)
                save_artifact(self.path, self.artifact)
            else:
                verify_approvals(self.config, self.artifact)
        return self._read_display_state(review_checked=True)

    @Slot(object)
    def _execute_ready(self, display_state):
        self._dispose_approval_worker()
        self._approval_busy = False
        self._executing = True
        self.render(display_state)
        self.progress.setText("正在保存、核验并结束会话，请等待执行结果…")
        self.worker = ExecutionThread(self.transaction_id, self.root)
        self.worker.completed.connect(self._execution_success)
        self.worker.failed.connect(self._execution_failure)
        self.worker.start()

    @Slot(str)
    def _execute_preflight_failed(self, error):
        self._dispose_approval_worker()
        self._finish_single_approval()
        self.render(self._display_state_now())
        messagebox.showerror("暂时无法执行", error, parent=self.root)

    @Slot(object)
    def _execution_success(self, result):
        self.worker.wait()
        self._executing = False
        if result.get("state") != "saved" or not (result.get("verified") and result.get("session_released")):
            self._block_review("草稿已保存，核验收尾未完成，请回到当前对话恢复会话。")
            messagebox.showerror("保存结果待核对", execution_result_message(result), parent=self.root)
            return
        result = {**result, "publication_targets": result.get("publication_targets") or [
            publication_target(self.artifact.get("action_context") or action_context(self.session["baseline"]), self.session)]}
        if self.artifact.get("rollback_context"):
            messagebox.showinfo("草稿已回滚", "草稿和关联已恢复到最近一次 Write 修改前的备份，并已核验。\n"
                "已发布运行版没有改动；要恢复运行效果，还需在 GXP 发布此草稿。", parent=self.root)
        else:
            messagebox.showinfo("执行结果", execution_result_message(result), parent=self.root)
        self.close()

    @Slot(object)
    def _execution_failure(self, error):
        error = error.get("message", "保存未完成") if isinstance(error, dict) else str(error)
        self.worker.wait()
        self._executing = False
        try:
            self.transaction = self.state.get_transaction(self.transaction_id)
            if self.transaction["state"] in {"failed_no_write", "rolled_back"}:
                retained = self.state.get_session(self.transaction["session_id"])["state"] == "saved"
                messagebox.showerror("恢复未完成，已回到原保存状态" if retained else "保存未完成，已释放会话占用", error + ("\n本次恢复未生效，可核对原保存结果或重新发起恢复审批。" if retained else "\n本次未写入或已经回滚，请重新生成计划和审批。"), parent=self.root)
                self.close()
                return
            if self.transaction["state"] == "awaiting_approval":
                with execution_lock(self.path):
                    pending_candidate(self.state, self.transaction_id, self.conversation_id,
                        owner_revision=self.owner_revision, artifact_path=self.path)
                instruction = "保存前校验未通过，未进入执行。原审批仍保留，请回到当前对话取消失效审批并重新规划。"
                self._block_review(instruction)
                messagebox.showerror("保存前校验未通过", error + "\n\n" + instruction, parent=self.root)
                return
            self.artifact = load_artifact(self.path)
            self._block_review("执行结果需要核对，请回到当前对话恢复会话。")
            messagebox.showerror("事务未完成", error, parent=self.root)
        except Exception as exc:
            self._block_review("无法读取执行结果，请回到当前对话恢复会话。")
            messagebox.showerror("结果需要核对", f"{error}\n{exc}", parent=self.root)

    def run(self):
        self.root.fit_to_screen()
        self.root.show()
        QTimer.singleShot(0, lambda: report_window_startup("ready",
            phase="loading_preview" if getattr(self, "_metadata_pending", False) else "review",
            review_ready=not getattr(self, "_metadata_pending", False),
            preview_pending=getattr(self, "_metadata_pending", False)) if self.root.isVisible() else None)
        try:
            self.qt_app.exec()
        except BaseException:
            report_window_startup("failed", error="UI event loop exited with an exception")
            raise
        finally:
            self.close()
            report_window_startup("closed")

    def session_marker(self) -> str:
        parts = []
        if self.session.get("conversation_id"):
            parts.append(f"对话 {self.session['conversation_id']}")
        if self.session.get("id"):
            parts.append(f"会话 {self.session['id'][:8]}")
        parts.append(f"审批 {self.transaction_id[:8]}")
        return " · ".join(parts)

    def load_preview_registry(self) -> tuple[dict[str, Any], str]:
        """Read display titles from the exact bridge bound to this approval.

        Missing metadata falls back to actual parameter keys; display metadata
        never changes the signed artifact or controls approval readiness.
        """
        expected = (self.artifact.get("compiler_evidence") or {}).get("compiler_binding") or {}
        return preview_registry_metadata(self.config, expected)

    def change_details(self, changes=None) -> str:
        if changes is None:
            before = json.loads(self.session["baseline"]["data"])
            after = json.loads(self.artifact["desired_design"]["data"])
            changes = component_changes(before, after)
        chunks = []
        for item in changes:
            side = item["after"] or item["before"]
            node = side["node"]
            old = item["before"]["node"] if item["before"] else None
            new = item["after"]["node"] if item["after"] else None
            chunks.append(f"{item['kind']} · {side['group']} · 第 {side['line']} 行 · {node.get('title') or node['elementKey']}\n节点：{node.get('key', 'globalVariables')}\n修改前：\n{json.dumps(old, ensure_ascii=False, indent=2)}\n修改后：\n{json.dumps(new, ensure_ascii=False, indent=2)}")
        return "\n\n".join(chunks) or "画布节点未发生变更。"

    def current(self) -> dict[str, Any]:
        return self.artifact["statements"][self.index]


class ApprovalQueueWindow(ApprovalWindow):
    """Keep one shell open while reviewing independently signed action transactions."""

    def __init__(self, queue_id: str, conversation_id: str):
        QObject.__init__(self)
        self.queue_id = queue_id
        self.conversation_id = conversation_id
        self.config = load_config()
        self.state = StateStore()
        self._executing = False
        self._window_lock = None
        self._queue_lock = None
        self._active_review = False
        self._waiting_for_lock = False
        self._queue_stopped = False
        self._batch_selected = set()
        self._batch_expanded = False
        self._batch_locks = None
        self._approval_busy = False
        self._approval_locks = None
        self._batch_approval_states = {}
        self._batch_hint_worker = None
        self._isolated_candidates = {}
        self._last_queue_result = ""
        self._selected_session_id = None
        self._readonly_selection = False
        self._readonly_item_snapshot = None
        self._queue_items = self.state.edit_queue(queue_id, conversation_id)
        lock = approval_queue_lock(queue_id)
        lock.__enter__()
        self._queue_lock = lock
        try:
            import os
            from gxp_editor.queue_protocol import claim_window, ISOLATED_ENV
            claim_window(self.state, self.queue_id, self.conversation_id)
            isolated = json.loads(os.environ.get(ISOLATED_ENV, "{}"))
            if (not isinstance(isolated, dict) or len(isolated) > 256
                    or any(not isinstance(key, str) or len(key) > 128
                           or value != "candidate_preflight_failed" for key, value in isolated.items())):
                raise StateError("队列候选隔离提示无效，请在当前对话重新核对队列。")
            for item in self._queue_items:
                if item.get("transaction_id") in isolated and self._item_owned(item):
                    with execution_lock(item["artifact_path"]):
                        pending_candidate(self.state, item["transaction_id"], self.conversation_id,
                            queue_id=self.queue_id, owner_revision=item["queued_owner_revision"],
                            artifact_path=item["artifact_path"])
                    self._isolated_candidates[item["transaction_id"]] = "保存前校验未通过；原审批仍保留，请在当前对话取消失效审批并重新规划。"
            self.qt_app = application()
            self.root = ApprovalShell(self)
            self.timer = QTimer(self.root)
            self.timer.timeout.connect(self.refresh_approval_state)
            self._initialize_heartbeat()
            self._advance_queue()
            self.root.fit_to_screen()
            if not self._queue_stopped:
                self.timer.start(1000)
        except BaseException:
            self.close()
            raise

    def _release_window_lock(self):
        ApprovalWindow._release_window_lock(self)
        batch_locks = getattr(self, "_batch_locks", None)
        self._batch_locks = None
        if batch_locks is not None:
            batch_locks.close()
        approval_locks = getattr(self, "_approval_locks", None)
        self._approval_locks = None
        if approval_locks is not None:
            approval_locks.close()
        lock = self._queue_lock
        self._queue_lock = None
        if lock is not None:
            try:
                import os
                from gxp_editor.queue_protocol import release_launch, TOKEN_ENV, GENERATION_ENV
                generation = os.environ.get(GENERATION_ENV, "0")
                if generation.isdigit() and int(generation) > 0:
                    release_launch(self.state, {"queue_id": self.queue_id, "generation": int(generation),
                        "launch_token": os.environ.get(TOKEN_ENV, "")})
            finally:
                lock.__exit__(None, None, None)

    def _item_owned(self, item):
        return (item["conversation_id"] == self.conversation_id
                and item["owner_revision"] == item["queued_owner_revision"])

    def _item_status(self, item):
        if not self._item_owned(item):
            return "已转交"
        if item.get("transaction_id") in self._isolated_candidates:
            return "候选不可读，待修复重试"
        state = item.get("transaction_state") or item["state"]
        if item.get("plan_status") == "blocked" and state == "planned":
            return "验收不符合，待修正"
        return {"locked": "待规划", "planned": "待提交审批", "awaiting_approval": "待审批",
                "saved": "已保存", "verified": "已核对", "finished": "已完成", "aborted": "已取消",
                "cancelled": "已取消", "failed_no_write": "失败，未写入", "rolled_back": "失败，已回滚",
                "executing": "执行结果待核对", "failed": "执行结果待核对",
                "saved_state_pending": "保存结果待核对", "closed_unverified": "已关闭，未验证"}.get(state, state)

    def _queue_banner(self):
        banner = card()
        layout = QVBoxLayout(banner)
        layout.setContentsMargins(16, 8, 16, 8)
        self.queue_progress = label("", "eyebrow", wrap=True)
        layout.addWidget(self.queue_progress)
        self.queue_choices = QComboBox()
        self._queue_choices_snapshot = None
        self.queue_choices.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.queue_choices.setMinimumContentsLength(20)
        self.queue_choices.setMaxVisibleItems(12)
        layout.addWidget(self.queue_choices)
        batch_actions = QHBoxLayout()
        self.batch_expand_button = QPushButton("选择批量动作")
        self.batch_expand_button.setCheckable(True)
        self.batch_expand_button.setChecked(self._batch_expanded)
        self.batch_expand_button.toggled.connect(self._toggle_batch_choices)
        self.batch_select_all = QCheckBox("全选待审批动作")
        self.batch_select_all.toggled.connect(self._select_all_batch)
        self.batch_approve_button = QPushButton("批量审批")
        self.batch_approve_button.clicked.connect(self.approve_selected)
        self.batch_execute_button = QPushButton("批量保存")
        self.batch_execute_button.clicked.connect(self.execute_selected)
        for widget in (self.batch_expand_button, self.batch_select_all, self.batch_approve_button, self.batch_execute_button):
            batch_actions.addWidget(widget)
        layout.addLayout(batch_actions)
        self.batch_choices = QListWidget()
        self.batch_choices.setMaximumHeight(88)
        self.batch_choices.setVisible(self._batch_expanded)
        self._batch_choices_snapshot = None
        self.batch_choices.itemChanged.connect(self._batch_choice_changed)
        layout.addWidget(self.batch_choices)
        self.queue_result = label(self._last_queue_result or "每个动作分别审批和保存；已保存的动作不会随下一项失败回滚。", "muted", wrap=True)
        layout.addWidget(self.queue_result)
        self.queue_choices.activated.connect(self._select_queue_item)
        self.retry_candidates_button = QPushButton("重试已隔离候选")
        self.retry_candidates_button.clicked.connect(self._retry_isolated_candidates)
        layout.addWidget(self.retry_candidates_button)
        self._update_queue_banner()
        return banner

    def _update_queue_banner(self):
        items = self._queue_items
        pending_ids = {item.get("transaction_id") for item in items
                       if self._item_owned(item) and item.get("transaction_state") == "awaiting_approval"}
        self._isolated_candidates = {key: value for key, value in self._isolated_candidates.items() if key in pending_ids}
        saved = sum(self._item_owned(item) and item.get("transaction_state") == "saved" for item in items)
        position = next((index + 1 for index, item in enumerate(items)
                         if item["id"] == self._selected_session_id), None)
        self.queue_progress.setText(f"多表单连续审批 · {'动作 ' + str(position) + '/' + str(len(items)) + ' · ' if position else ''}已保存 {saved}/{len(items)}")
        rows = []
        for item in items:
            code = item.get("action_code") or item["action_context"].get("action_code") or "编号待确认"
            title = f"{item['position']}. {context_summary(item['action_context'])}（{code}） · {self._item_status(item)} · {item['id'][:8]}"
            reason = self._isolated_candidates.get(item.get("transaction_id"), "")
            rows.append((item["id"], title, title + ("\n" + reason if reason else "")))
        # Never reset the model under an open popup, even if new rows arrive.
        # Item data holds session identity, so the displayed row remains stable.
        if not self.queue_choices.view().isVisible():
            with QSignalBlocker(self.queue_choices):
                if rows != self._queue_choices_snapshot:
                    self.queue_choices.clear()
                    for session_id, title, tooltip in rows:
                        self.queue_choices.addItem(title, session_id)
                        self.queue_choices.setItemData(self.queue_choices.count() - 1, tooltip, Qt.ItemDataRole.ToolTipRole)
                    self._queue_choices_snapshot = rows
                self.queue_choices.setCurrentIndex(self.queue_choices.findData(self._selected_session_id)
                                                   if self._selected_session_id else -1)
        self.queue_choices.setEnabled(not self._executing and not self._queue_stopped and not self._approval_busy)
        self.retry_candidates_button.setVisible(bool(self._isolated_candidates))
        self.retry_candidates_button.setEnabled(not self._executing and not self._queue_stopped)
        self._update_batch_choices()
        notice = publication_notice(queue_publication_targets(items, self.conversation_id))
        isolated_note = (f"已隔离 {len(self._isolated_candidates)} 个未执行候选，其余动作可继续审批。失效审批请在当前对话取消后重新规划；新审批会自动加入队列。临时读取问题可点击重试。"
                         if self._isolated_candidates else "")
        self.queue_result.setText("\n\n".join(part for part in (self._last_queue_result, isolated_note, notice) if part)
                                 or "每个动作分别审批和保存；已保存的动作不会随下一项失败回滚。")

    def _toggle_batch_choices(self, expanded):
        self._batch_expanded = expanded
        self.batch_choices.setVisible(expanded)

    def _select_all_batch(self, checked):
        self._batch_selected = ({item["transaction_id"] for item in self._batch_candidates()} if checked else set())
        self._update_batch_choices()

    def _batch_choice_changed(self, row):
        transaction_id = row.data(Qt.ItemDataRole.UserRole)
        if row.checkState() == Qt.CheckState.Checked:
            self._batch_selected.add(transaction_id)
        else:
            self._batch_selected.discard(transaction_id)
        self._update_batch_choices()

    def _batch_candidates(self):
        return [item for item in self._queue_items if self._item_owned(item)
                and item.get("transaction_state") == "awaiting_approval"
                and item.get("transaction_id") not in self._isolated_candidates]

    def _update_batch_choices(self):
        candidates = self._batch_candidates()
        self._batch_selected.intersection_update(item["transaction_id"] for item in candidates)
        rows = [(item["transaction_id"], f"{context_summary(item['action_context'])}"
                 f"（{item.get('action_code') or item['action_context'].get('action_code') or '编号待确认'}） · {item['id'][:8]}")
                for item in candidates]
        with QSignalBlocker(self.batch_choices):
            if rows != self._batch_choices_snapshot:
                self.batch_choices.clear()
                for transaction_id, title in rows:
                    row = QListWidgetItem(title)
                    row.setData(Qt.ItemDataRole.UserRole, transaction_id)
                    row.setFlags(row.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                    self.batch_choices.addItem(row)
                self._batch_choices_snapshot = rows
            for index in range(self.batch_choices.count()):
                row = self.batch_choices.item(index)
                row.setCheckState(Qt.CheckState.Checked if row.data(Qt.ItemDataRole.UserRole) in self._batch_selected
                                  else Qt.CheckState.Unchecked)
        with QSignalBlocker(self.batch_select_all):
            self.batch_select_all.setChecked(bool(candidates) and len(self._batch_selected) == len(candidates))
        ready = not self._executing and not self._queue_stopped and not self._approval_busy
        self.batch_choices.setEnabled(ready)
        self.batch_expand_button.setEnabled(ready)
        self.batch_select_all.setEnabled(ready and bool(candidates))
        self.batch_expand_button.setText(f"选择批量动作（{len(self._batch_selected)}/{len(candidates)}）")
        self.batch_approve_button.setEnabled(ready and bool(self._batch_selected))
        approved = ready and bool(self._batch_selected)
        for item in candidates:
            if approved and item["transaction_id"] in self._batch_selected:
                approved = self._batch_save_hint(item)
        self.batch_execute_button.setEnabled(ready and approved)

    def _batch_save_hint(self, item):
        """Cache only the button hint; signing/saving always validates afresh."""
        transaction_id = item["transaction_id"]
        path = Path(item["artifact_path"])
        version = None
        try:
            stat = path.stat()
            version = (str(path), stat.st_mtime_ns, stat.st_size)
            prior = self._batch_approval_states.get(transaction_id)
            if prior and prior[0] == version:
                return prior[1] and prior[2] > datetime.now()
            self._start_batch_hint_check()
            return False
        except Exception:
            if version is not None:
                self._batch_approval_states[transaction_id] = (version, False, datetime.min)
            return False

    def _start_batch_hint_check(self):
        if self._batch_hint_worker is not None:
            return
        candidates = [(item["transaction_id"], Path(item["artifact_path"])) for item in self._batch_candidates()
                      if item["transaction_id"] in self._batch_selected]
        worker = ApprovalWorkThread(lambda progress: self._read_batch_hints(candidates))
        self._batch_hint_worker = worker
        _DISPLAY_WORKERS.add(worker)
        worker.completed.connect(self._batch_hints_ready)
        worker.finished.connect(lambda: (_DISPLAY_WORKERS.discard(worker), worker.deleteLater()))
        worker.start()

    def _read_batch_hints(self, candidates):
        hints = {}
        for transaction_id, path in candidates:
            try:
                stat = path.stat()
                version = (str(path), stat.st_mtime_ns, stat.st_size)
            except OSError:
                continue
            try:
                artifact = load_artifact(path)
                verify_approvals(self.config, artifact)
                receipts = [*artifact.get("approvals", {}).values(),
                            *artifact.get("business_rule_confirmations", {}).values(),
                            *artifact.get("critical_acknowledgments", {}).values()]
                expires = min(datetime.fromisoformat(row["expires_at"]) for row in receipts)
                hints[transaction_id] = (version, True, expires)
            except Exception:
                hints[transaction_id] = (version, False, datetime.min)
        return hints

    @Slot(object)
    def _batch_hints_ready(self, hints):
        self._batch_hint_worker = None
        if not isValid(self.root):
            return
        self._batch_approval_states.update(hints)
        self._update_batch_choices()

    def _validate_batch_entry(self, entry, *, approved=False):
        """Only immutable metadata/state here; also runs on the save worker."""
        with execution_lock(entry["path"]):
            return self._validate_batch_entry_locked(entry, approved=approved)

    def _validate_batch_entry_locked(self, entry, *, approved=False):
        from gxp_editor.queue_protocol import validate_window
        validate_window(self.state, self.queue_id, self.conversation_id)
        transaction, session, artifact = pending_candidate(self.state, entry["transaction_id"], self.conversation_id,
            queue_id=self.queue_id, owner_revision=entry["owner_revision"], artifact_path=entry["path"])
        validate_transaction_artifact(artifact)
        require_write_business_review(artifact)
        if (session["id"] != entry["session_id"] or artifact["transaction_hash"] != entry["artifact"]["transaction_hash"]
                or artifact["design_id"] != entry["artifact"]["design_id"]
                or artifact["plan_id"] != transaction["plan_id"]):
            raise StateError("批量审批内容或归属已改变，请重新选择并核对。")
        if approved:
            verify_approvals(self.config, artifact)
        return artifact

    def _freeze_batch(self, locks, *, selected_ids=None, progress=None):
        from gxp_editor.queue_protocol import validate_window
        validate_window(self.state, self.queue_id, self.conversation_id)
        items = self.state.edit_queue(self.queue_id, self.conversation_id)
        selected_ids = set(self._batch_selected if selected_ids is None else selected_ids)
        selected = [item for item in items if self._item_owned(item)
                    and item.get("transaction_state") == "awaiting_approval"
                    and item.get("transaction_id") not in self._isolated_candidates
                    and item.get("transaction_id") in selected_ids]
        if not selected or {item["transaction_id"] for item in selected} != selected_ids:
            raise StateError("所选动作状态已改变，请重新选择。")
        entries = []
        for index, item in enumerate(selected, 1):
            if progress:
                progress(f"正在准备批量审批 {index}/{len(selected)}：{context_summary(item['action_context'])}")
            path = Path(item["artifact_path"])
            if self._window_lock is None or path.resolve() != self.path.resolve():
                locks.enter_context(approval_window_lock(path))
            entry = {"transaction_id": item["transaction_id"], "session_id": item["id"],
                     "owner_revision": item["queued_owner_revision"], "path": path,
                     "title": f"{context_summary(item['action_context'])}"
                     f"（{item.get('action_code') or item['action_context'].get('action_code') or '编号待确认'}） · {item['id'][:8]}",
                     "artifact": load_artifact(path)}
            entry["artifact"] = self._validate_batch_entry(entry)
            entries.append(entry)
        return entries

    def approve_selected(self):
        if self._executing or self._queue_stopped or self._approval_busy:
            return
        self.timer.stop()
        self._approval_busy = True
        self._approval_locks = ExitStack()
        self.progress.setText("正在准备批量审批，请稍候…")
        if self._active_review:
            self.business_rules.setEnabled(False)
            self._update_consent_controls()
        self._update_queue_banner()
        selected_ids = frozenset(self._batch_selected)
        self._start_approval_work(lambda progress: self._freeze_batch(
            self._approval_locks, selected_ids=selected_ids, progress=progress), self._batch_review_ready,
                                  self._batch_approval_failed)

    @Slot(object)
    def _batch_review_ready(self, entries):
        self._dispose_approval_worker()
        try:
            self.progress.setText("请在批量审批窗口核对并确认本批变更。")
            dialog = BatchApprovalDialog(entries, self.root)
            if dialog.exec() != QDialog.DialogCode.Accepted:
                self._finish_batch_approval()
                return
            # Read widgets on the UI thread. Only frozen IDs and artifacts go
            # to the signing worker, which revalidates the entire batch first.
            decisions = {entry["transaction_id"]: {
                "rules": dialog.business_rule_confirmations(entry["transaction_id"]),
                "gaps": dialog.critical_acknowledgments(entry["transaction_id"])} for entry in entries}
            self.progress.setText("正在复核并签署本批审批，请稍候…")
            self._start_approval_work(lambda progress: self._sign_batch(entries, decisions, progress),
                                      self._batch_approval_complete, self._batch_approval_failed)
        except Exception as exc:
            messagebox.showerror("无法批量审批", str(exc), parent=self.root)
            self._finish_batch_approval()

    def _sign_batch(self, entries, decisions, progress):
        with ExitStack() as execution_locks:
            for entry in entries:
                execution_locks.enter_context(execution_lock(entry["path"]))
            artifacts = []
            for index, entry in enumerate(entries, 1):
                progress(f"正在复核审批 {index}/{len(entries)}：{entry['title']}")
                artifacts.append(self._validate_batch_entry_locked(entry))
            for entry, artifact in zip(entries, artifacts):
                decision = decisions[entry["transaction_id"]]
                confirm_business_rules(self.config, artifact, decision["rules"])
                acknowledge_critical_gaps(self.config, artifact, decision["gaps"])
            for index, (entry, artifact) in enumerate(zip(entries, artifacts), 1):
                progress(f"正在签署审批 {index}/{len(entries)}：{entry['title']}")
                for statement in artifact["statements"]:
                    approve_statement(self.config, artifact, statement["id"])
                save_artifact(entry["path"], artifact)
        hints = {}
        for entry, artifact in zip(entries, artifacts):
            stat = entry["path"].stat()
            version = (str(entry["path"]), stat.st_mtime_ns, stat.st_size)
            receipts = [*artifact.get("approvals", {}).values(),
                        *artifact.get("business_rule_confirmations", {}).values(),
                        *artifact.get("critical_acknowledgments", {}).values()]
            expires = min(datetime.fromisoformat(row["expires_at"]) for row in receipts)
            hints[entry["transaction_id"]] = (version, True, expires)
        return {"count": len(entries), "hints": hints, "artifacts": {
            entry["transaction_id"]: artifact for entry, artifact in zip(entries, artifacts)},
            "display_states": {entry["transaction_id"]: self._read_display_state(
                artifact=artifact, review_checked=True) for entry, artifact in zip(entries, artifacts)}}

    @Slot(object)
    def _batch_approval_complete(self, result):
        self._dispose_approval_worker()
        self._batch_approval_states.update(result["hints"])
        self._last_queue_result = f"已批量批准 {result['count']} 个动作。请另行确认批量保存草稿。"
        self._finish_batch_approval()
        if self._active_review:
            self.artifact = result["artifacts"].get(self.transaction_id) or self.artifact
            self.render(result["display_states"].get(self.transaction_id) or self._display_state_now())
        self._update_queue_banner()

    @Slot(str)
    def _batch_approval_failed(self, error):
        self._dispose_approval_worker()
        self._finish_batch_approval()
        messagebox.showerror("无法批量审批", error, parent=self.root)

    def _finish_batch_approval(self):
        locks = self._approval_locks
        self._approval_locks = None
        if locks is not None:
            locks.close()
        self._approval_busy = False
        self._queue_items = self.state.edit_queue(self.queue_id, self.conversation_id)
        if self._active_review:
            self.business_rules.setEnabled(True)
            self._update_consent_controls()
        self._update_queue_banner()
        if not self._queue_stopped:
            self.timer.start(1000)

    def execute_selected(self):
        if self._executing or self._queue_stopped or self._approval_busy:
            return
        self.timer.stop()
        self._approval_busy = True
        self._approval_locks = ExitStack()
        if self._active_review:
            self.business_rules.setEnabled(False)
            self._update_consent_controls()
        self._update_queue_banner()
        self.progress.setText("正在核对批量保存范围和审批签名，请稍候…")
        selected_ids = frozenset(self._batch_selected)
        self._start_approval_work(lambda progress: self._prepare_batch_save(selected_ids, progress),
                                  self._batch_save_ready, self._batch_save_failed)

    def _prepare_batch_save(self, selected_ids, progress):
        entries = self._freeze_batch(self._approval_locks, selected_ids=selected_ids, progress=progress)
        for index, entry in enumerate(entries, 1):
            progress(f"正在核对保存签名 {index}/{len(entries)}：{entry['title']}")
            self._validate_batch_entry(entry, approved=True)
        return entries

    @Slot(object)
    def _batch_save_ready(self, entries):
        self._dispose_approval_worker()
        try:
            names = "\n".join(f"{index}. {entry['title']}（{entry['transaction_id'][:8]}）" for index, entry in enumerate(entries, 1))
            shared = any(entry["artifact"]["database_safety"].get("shared_account") for entry in entries)
            risk = "\n\n其中有动作使用共享数据库账户；本插件的限制不能缩小该账户在其他客户端中的权限。" if shared else ""
            if not messagebox.askyesno("确认批量保存草稿",
                    f"仅保存以下 {len(entries)} 个已批准动作：\n{names}\n\n"
                    "各动作分别提交事务；遇到失败或核验未完成即停止，之前已保存的动作保留。\n"
                    "保存后仍需在平台手动发布。确认执行？" + risk, parent=self.root):
                self._finish_batch_approval()
                return
            self._batch_locks = self._approval_locks.pop_all()
            self._approval_locks.close()
            self._approval_locks = None
            self._approval_busy = False
            self._executing = True
            self._batch_total = len(entries)
            self.approve_button.setEnabled(False)
            self.execute_button.setEnabled(False)
            self.close_button.setEnabled(False)
            self._update_queue_banner()
            self.progress.setText(f"正在按顺序保存所选 {len(entries)} 个动作，请等待核验结果…")
            self.worker = BatchExecutionThread(entries, self._validate_batch_entry, self.state, self.root)
            self.worker.completed.connect(self._batch_execution_complete)
            self.worker.start()
        except Exception as exc:
            self._executing = False
            if self._batch_locks is not None:
                self._batch_locks.close()
                self._batch_locks = None
            self._finish_batch_approval()
            messagebox.showerror("无法批量保存", str(exc), parent=self.root)

    @Slot(str)
    def _batch_save_failed(self, error):
        self._dispose_approval_worker()
        self._finish_batch_approval()
        messagebox.showerror("无法批量保存", error, parent=self.root)

    @Slot(object)
    def _batch_execution_complete(self, result):
        self.worker.wait()
        self.worker.deleteLater()
        self._executing = False
        saved = len(result["saved"])
        self._last_queue_result = f"本批次已核验保存 {saved}/{self._batch_total} 个动作。"
        if result.get("failed"):
            self._queue_stopped = True
            self._last_queue_result += f"剩余 {self._batch_total - saved} 个动作已停止；之前保存的结果保留。"
            self._queue_items = self.state.edit_queue(self.queue_id, self.conversation_id)
            self._show_waiting(self._last_queue_result + "\n" + result["error"] + "\n请回到当前对话核对后重新打开队列。")
            messagebox.showerror("批量保存已停止", self.progress.text(), parent=self.root)
            # Retain window locks until close, including any uncertain transaction.
            return
        locks = self._batch_locks
        self._batch_locks = None
        locks.close()
        self._advance_queue()
        if not self._queue_stopped:
            self.timer.start(1000)

    def _retry_isolated_candidates(self):
        if self._executing or self._queue_stopped or self._approval_busy:
            return
        self._isolated_candidates.clear()
        self._advance_queue()

    def _build_ui(self, registry, registry_note):
        super()._build_ui(registry, registry_note)
        self.root.centralWidget().layout().insertWidget(0, self._queue_banner())
        self.execute_button.setText("执行并保存本动作")

    def _show_waiting(self, message):
        self._active_review = False
        body = QWidget()
        layout = QVBoxLayout(body)
        layout.addWidget(self._queue_banner())
        self.badge = label("队列已暂停" if self._queue_stopped else "等待下一动作", "badge")
        layout.addWidget(self.badge)
        self.progress = label(message, "muted", wrap=True)
        layout.addWidget(self.progress)
        layout.addStretch()
        self.approve_button = QPushButton("等待审批内容")
        self.execute_button = QPushButton("等待审批内容")
        self.approve_button.setEnabled(False)
        self.execute_button.setEnabled(False)
        self.close_button = QPushButton("关闭窗口，保留队列")
        self.close_button.clicked.connect(self.close)
        layout.addWidget(self.close_button)
        self.root.setCentralWidget(body)
        self.root.setWindowTitle("GXP 多表单连续审批 · " + self.queue_id[:8])

    def _show_queue_item(self, item):
        """Selection is viewing; it never prepares, signs or executes a plan."""
        self._selected_session_id = item["id"]
        self._readonly_selection = True
        self._readonly_item_snapshot = copy.deepcopy(item)
        self._review_blocked = True
        self._metadata_request_id = None
        self._metadata_pending = False
        ApprovalWindow._release_window_lock(self)
        status = self._item_status(item)
        if not self._item_owned(item):
            message = "此记录已转交其他对话，仅显示队列状态；请使用当前归属对话查看。"
        elif item.get("transaction_id") in self._isolated_candidates:
            message = self._isolated_candidates[item["transaction_id"]]
        elif item.get("transaction_state") == "saved":
            message = "草稿已保存。当前展示保存时的本地快照，可切换查看其他记录。"
        elif item.get("state") == "planned":
            message = ("此动作已有计划，尚未提交审批。可先查看候选；在当前对话提交此计划后，窗口会自动切换到审批内容。"
                       if item.get("plan_status") != "blocked" else "此计划验收未通过，请在当前对话修正后重新提交审批。")
        else:
            message = "当前记录仅供查看；可在当前对话继续规划或核对其状态。"
        self._show_waiting(message)
        self.badge.setText(status + " · 只读查看")
        self.approve_button.setText("当前记录仅供查看")
        self.execute_button.setText("当前状态不可保存")
        self.root.setWindowTitle("GXP 队列记录 · " + context_summary(item["action_context"]) + " · " + status)
        details = QTabWidget()
        self.queue_details = details
        context = item["action_context"]
        record_text = (f"动作：{context_summary(context)}\n"
                       f"动作编号：{item.get('action_code') or context.get('action_code') or '待确认'}\n"
                       f"状态：{status}\n\n会话：{item['id']}\n"
                       f"计划：{item.get('plan_id') or '尚未生成'}\n"
                       f"审批事务：{item.get('transaction_id') or '尚未提交'}")
        details.addTab(text_view(record_text), "记录信息")
        self.root.centralWidget().layout().insertWidget(3, details, 1)
        if not self._item_owned(item):
            return
        try:
            session = self.state.get_session(item["id"])
            before = json.loads(session["baseline"]["data"])
            if item.get("transaction_id"):
                record = self.state.get_transaction(item["transaction_id"])
                artifact = load_artifact(record["artifact_path"])
                if artifact.get("session_id") != item["id"] or artifact.get("transaction_id") != record["id"]:
                    raise StateError("审批快照与队列记录不一致。")
                validate_transaction_artifact(artifact)
                desired = artifact["desired_design"]
            elif item.get("plan_id"):
                plan = self.state.get_plan(item["plan_id"])
                artifact = load_artifact(plan["artifact_path"])
                if plan.get("session_id") != item["id"] or plan.get("new_hash") != plan_binding_hash(artifact):
                    raise StateError("候选计划与队列记录不一致。")
                desired = artifact["desired"]
            else:
                return
            preview = ComponentReview({}, "只读本地快照；查看不会提交审批或执行保存。")
            preview.render(before, json.loads(desired["data"]))
            preview.trees["after"].headerItem().setText(0, "保存时的草稿快照" if item.get("transaction_state") == "saved"
                                                      else "计划候选 · 未执行")
            details.addTab(preview, "元件预览")
            details.setCurrentWidget(preview)
        except Exception as exc:
            details.addTab(text_view("本地快照暂不可读，队列状态仍可查看：\n" + str(exc)), "快照读取说明")

    def _advance_queue(self, transaction_id=None):
        if self._executing or self._queue_stopped or self._approval_busy:
            return
        self._readonly_selection = False
        self._selected_session_id = None
        from gxp_editor.queue_protocol import validate_window
        validate_window(self.state, self.queue_id, self.conversation_id)
        self._queue_items = self.state.edit_queue(self.queue_id, self.conversation_id)
        self._waiting_for_lock = False
        uncertain = next((item for item in self._queue_items if self._item_owned(item)
                          and (item.get("transaction_state") in {"executing", "failed", "saved_state_pending"}
                               or item.get("transaction_state") == "saved" and item["state"] != "finished")), None)
        if uncertain:
            self._queue_stopped = True
            self._show_waiting(f"{context_summary(uncertain['action_context'])} 的执行结果需要核对，请在当前对话恢复该会话后重新打开队列。")
            self.timer.stop()
            return
        pending = [item for item in self._queue_items if self._item_owned(item)
                   and item.get("transaction_state") == "awaiting_approval"
                   and item.get("transaction_id") not in self._isolated_candidates]
        item = next((item for item in pending if transaction_id is None or item["transaction_id"] == transaction_id), None)
        ApprovalWindow._release_window_lock(self)
        if item is None:
            self._show_waiting("当前没有待审批动作。窗口会保持打开；同一队列新增审批内容后会自动显示，无需重新打开。")
            return
        self.transaction_id = item["transaction_id"]
        self._selected_session_id = item["id"]
        self.owner_revision = item["queued_owner_revision"]
        self.transaction = self.state.get_transaction(self.transaction_id)
        self.path = Path(self.transaction["artifact_path"])
        lock = approval_window_lock(self.path)
        try:
            lock.__enter__()
        except ApprovalWindowBusyError:
            self._waiting_for_lock = True
            self._show_waiting("下一个动作已有独立审批窗口。关闭该窗口后，本队列会自动继续。")
            return
        self._window_lock = lock
        try:
            self._load_transaction()
            if (self.artifact["transaction_id"] != self.transaction_id
                    or self.artifact["session_id"] != item["id"]
                    or self.artifact["design_id"] != item["design_id"]
                    or self.session.get("queue_id") != self.queue_id):
                raise StateError("队列动作与审批文件身份不一致，请重新规划。")
            self._active_review = True
            self._show_transaction()
        except Exception as exc:
            # A corrupt candidate is not evidence of an uncertain database write.
            # The writer must claim state under this same execution lock first.
            try:
                with execution_lock(self.path):
                    pending_candidate(self.state, self.transaction_id, self.conversation_id,
                        queue_id=self.queue_id, owner_revision=self.owner_revision, artifact_path=self.path)
                    self._isolated_candidates[self.transaction_id] = str(exc)[:1000]
                ApprovalWindow._release_window_lock(self)
                # At most one iteration per queue item; isolated IDs are excluded.
                self._advance_queue()
            except Exception as recovery_error:
                self._queue_stopped = True
                self._show_waiting(f"审批队列已停止，执行结果需要核对：{recovery_error}")
                self.timer.stop()

    def _select_queue_item(self, index):
        if self._executing or self._queue_stopped or self._approval_busy:
            return
        if 0 <= index < self.queue_choices.count():
            session_id = self.queue_choices.itemData(index)
            self._queue_items = self.state.edit_queue(self.queue_id, self.conversation_id)
            item = next((item for item in self._queue_items if item["id"] == session_id), None)
            if item is None:
                self._update_queue_banner()
                return
            if (self._item_owned(item) and item.get("transaction_state") == "awaiting_approval"
                    and item.get("transaction_id") not in self._isolated_candidates):
                self._advance_queue(item["transaction_id"])
            else:
                self._show_queue_item(item)

    def refresh_approval_state(self):
        if self._executing or self._queue_stopped or self._approval_busy:
            return
        try:
            if self._active_review:
                super().refresh_approval_state()
                if self._review_blocked:
                    return
                if self.transaction["state"] != "awaiting_approval":
                    self._advance_queue()
                    return
                self._queue_items = self.state.edit_queue(self.queue_id, self.conversation_id)
                self._update_queue_banner()
            else:
                items = self.state.edit_queue(self.queue_id, self.conversation_id)
                if self._readonly_selection:
                    selected = next((item for item in items if item["id"] == self._selected_session_id), None)
                    self._queue_items = items
                    if self.queue_choices.view().isVisible():
                        self._update_queue_banner()
                    elif (selected and self._item_owned(selected) and selected.get("transaction_state") == "awaiting_approval"
                            and selected.get("transaction_id") not in self._isolated_candidates):
                        self._advance_queue(selected["transaction_id"])
                    elif selected and selected != self._readonly_item_snapshot:
                        self._show_queue_item(selected)
                    else:
                        self._update_queue_banner()
                elif items != self._queue_items or self._waiting_for_lock:
                    self._advance_queue()
        except Exception as exc:
            self._block_review(str(exc))

    def _block_review(self, error):
        # Reviewing never writes. If the state still proves no execution attempt,
        # isolate the candidate instead of trapping unrelated queue actions.
        if not self._executing and self._active_review:
            try:
                with execution_lock(self.path):
                    pending_candidate(self.state, self.transaction_id, self.conversation_id,
                        queue_id=self.queue_id, owner_revision=self.owner_revision, artifact_path=self.path)
                    self._isolated_candidates[self.transaction_id] = str(error)[:1000]
                ApprovalWindow._release_window_lock(self)
                self._advance_queue()
                return
            except Exception:
                pass
        self._queue_stopped = True
        super()._block_review(error)
        self._update_queue_banner()

    def approve_current(self):
        if self._active_review and not self._queue_stopped:
            from gxp_editor.queue_protocol import validate_window
            validate_window(self.state, self.queue_id, self.conversation_id)
            super().approve_current()

    def execute(self):
        if self._active_review and not self._queue_stopped:
            from gxp_editor.queue_protocol import validate_window
            validate_window(self.state, self.queue_id, self.conversation_id)
            super().execute()
            self._update_queue_banner()

    @Slot(object)
    def _execution_success(self, result):
        self.worker.wait()
        self._executing = False
        self.worker.deleteLater()
        if (result.get("state") != "saved" or not result.get("verified") or not result.get("session_released")
                or self.state.get_transaction(self.transaction_id)["state"] != "saved"
                or self.state.get_session(self.transaction["session_id"])["state"] != "finished"):
            self._block_review("保存结果需要核对，请在当前对话恢复该会话。")
            return
        self._last_queue_result = "草稿已保存并核验，编辑会话已结束。以下已完成动作需要重新发布后生效。"
        self._advance_queue()
        if not self._queue_stopped:
            self.timer.start(1000)

    @Slot(object)
    def _execution_failure(self, error):
        error = error.get("message", "保存未完成") if isinstance(error, dict) else str(error)
        self.worker.wait()
        self._executing = False
        self.worker.deleteLater()
        try:
            transaction = self.state.get_transaction(self.transaction_id)
            if transaction["state"] in {"failed_no_write", "rolled_back"}:
                messagebox.showerror("当前动作未保存", error + "\n本动作未写入或已经回滚，队列将继续显示其他待审批动作。", parent=self.root)
                self._last_queue_result = f"上一动作未保存：{self.session['action_name']}。{error}"
                self._advance_queue()
                if not self._queue_stopped:
                    self.timer.start(1000)
                return
            if transaction["state"] == "awaiting_approval":
                with execution_lock(self.path):
                    pending_candidate(self.state, self.transaction_id, self.conversation_id,
                        queue_id=self.queue_id, owner_revision=self.owner_revision, artifact_path=self.path)
                instruction = "保存前校验未通过，未进入执行。原审批仍保留，请在当前对话取消失效审批并重新规划；其他动作可继续审批。"
                self._last_queue_result = instruction
                self._block_review(instruction + "\n" + error)
                messagebox.showerror("保存前校验未通过", error + "\n\n" + instruction, parent=self.root)
                if not self._queue_stopped:
                    self.timer.start(1000)
                return
            self._block_review("执行结果需要核对，请在当前对话恢复该会话。" + error)
        except Exception as exc:
            self._block_review(f"无法读取保存结果：{error}；{exc}")


class PlanReviewWindow(QMainWindow):
    """File-backed plan evidence; deliberately has no approval/execution controller."""

    def __init__(self, envelope: dict[str, Any]):
        self.qt_app = application()
        super().__init__()
        if not isinstance(envelope, dict) or not isinstance(envelope.get("business_review"), dict):
            raise ValueError("文件缺少业务验收报告。")
        validate_business_review(envelope["business_review"])
        before, after = envelope.get("before"), envelope.get("after")
        if not all(isinstance(value, dict) and isinstance(value.get("actionData"), list) for value in (before, after)):
            raise ValueError("计划报告缺少完整的修改前后画布。")
        context = envelope.get("action_context") or {}
        self.setWindowTitle("GXP 业务计划 · " + context_summary(context))
        body = QWidget()
        layout = QVBoxLayout(body)
        layout.addWidget(label("业务计划审阅", "title"))
        layout.addWidget(label("先核对需求、前后规则和场景结果。此窗口只展示计划文件。", "muted", wrap=True))
        self.target_context = ActionContextBanner(context)
        layout.addWidget(self.target_context)
        self.notebook = QTabWidget()
        self.logic_review = LogicReview()
        self.component_review = ComponentReview({}, "来源：本次计划中的草稿备份与候选画布；参数按实际 Key 展示。")
        self.notebook.addTab(self.logic_review, "业务逻辑验收")
        self.notebook.addTab(self.component_review, "元件预览")
        self.target_context.bind_reviews(self.notebook, self.logic_review, self.component_review)
        self.logic_review.set_report(envelope["business_review"], before=before, after=after, action_context=context)
        self.component_review.render(before, after)
        self.logic_review.navigate_requested.connect(self.navigate_review_target)
        layout.addWidget(self.notebook, 1)
        close = QPushButton("关闭审阅")
        close.clicked.connect(self.close)
        layout.addWidget(close, alignment=Qt.AlignmentFlag.AlignRight)
        self.setCentralWidget(body)
        available = self.screen().availableGeometry()
        self.resize(min(1240, max(320, available.width() - 48)), min(880, max(240, available.height() - 64)))
        frame = self.frameGeometry()
        frame.moveCenter(available.center())
        self.move(frame.topLeft())
        self.heartbeat_timer = QTimer(self)
        self.heartbeat_timer.timeout.connect(lambda: report_window_heartbeat(phase="plan_review"))
        self.heartbeat_timer.start(1000)

    def navigate_review_target(self, group_key, node_key, field_path=""):
        ApprovalWindow.navigate_review_target(self, group_key, node_key, field_path)

    def run(self):
        self.show()
        QTimer.singleShot(0, lambda: report_window_startup("ready", phase="plan_review", review_ready=True,
            preview_pending=False) if self.isVisible() else None)
        try:
            self.qt_app.exec()
        except BaseException:
            report_window_startup("failed", error="UI event loop exited with an exception")
            raise
        finally:
            report_window_startup("closed")


def main() -> int:
    if len(sys.argv) == 4 and sys.argv[1] == "--queue":
        try:
            ApprovalQueueWindow(sys.argv[2], sys.argv[3]).run()
        except ApprovalWindowBusyError as exc:
            report_window_startup("already_open", error=str(exc))
            return 2  # The existing queue window picks up newly prepared actions.
        except Exception as exc:
            report_window_startup("failed", error=str(exc))
            if not managed_window_launch():
                messagebox.showerror("连续审批窗口无法打开", str(exc))
            return 1
        return 0
    if len(sys.argv) == 3 and sys.argv[1] == "--plan-review":
        try:
            envelope = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
            PlanReviewWindow(envelope).run()
        except Exception as exc:
            report_window_startup("failed", error=str(exc))
            if not managed_window_launch():
                messagebox.showerror("业务计划报告无法打开", str(exc))
            return 1
        return 0
    if len(sys.argv) not in {2, 4}:
        raise SystemExit("Usage: approval_app.py <transaction_id> [conversation_id owner_revision] | --queue <queue_id> <conversation_id> | --plan-review <report.json>")
    try:
        ApprovalWindow(
            sys.argv[1], sys.argv[2] if len(sys.argv) == 4 else "",
            int(sys.argv[3]) if len(sys.argv) == 4 else None,
        ).run()
    except ApprovalWindowBusyError as exc:
        report_window_startup("already_open", error=str(exc))
        if not managed_window_launch():
            messagebox.showinfo("审批窗口已打开", str(exc))
        return 2
    except StateError as exc:
        report_window_startup("failed", error=str(exc))
        if not managed_window_launch():
            messagebox.showerror("审批会话不可用", str(exc))
        return 1
    except (TransactionPlanError, SingleRowCheckError) as exc:
        report_window_startup("failed", error=str(exc))
        if not managed_window_launch():
            messagebox.showerror("修改已被检查器阻止", str(exc))
        return 1
    except Exception as exc:
        report_window_startup("failed", error=str(exc))
        if not managed_window_launch():
            messagebox.showerror("审批窗口未能打开", f"{exc}\n\n请在当前对话调用 abort_edit_session 打开处理窗口；可取消未执行审批，或保留数据并释放本地流程。")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

