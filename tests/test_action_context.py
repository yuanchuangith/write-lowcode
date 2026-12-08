"""Resolve/display the actual edit target without guessing a form by its name."""
from copy import deepcopy
import unittest
from unittest.mock import Mock

from PySide6.QtWidgets import QTabWidget

from tests.helpers import baseline, transaction
from tests.test_logic_flow import sample
from gxp_editor.action_context import action_context, context_details, publication_notice, publication_target, queue_publication_targets, publication_details, saved_publication_evidence
from gxp_editor.action_context_ui import ActionContextBanner
from gxp_editor.approval import transaction_binding_hash
from gxp_editor.hashing import sha256_text
from gxp_editor.logic_review_ui import LogicReview
from gxp_editor.qt_review_ui import ComponentReview
from gxp_editor.qt_theme import application
from gxp_editor.repository import EditorRepository
from gxp_editor.transaction import TransactionPlanError, validate_transaction_artifact


def form_baseline():
    return baseline(metadata={"action_type": "form", "action_name": "初始化申请", "action_code": "ActionOne",
        "page_id": "training/request", "form_name": "岗位培训申请", "page_route": "training/request",
        "page_record_id": "page-1", "application_id": "app-1", "page_resolution": "resolved"})


class ActionContextTests(unittest.TestCase):
    def test_snapshot_identifies_form_action_and_exact_target(self):
        context = action_context(form_baseline())
        self.assertEqual(context["form_name"], "岗位培训申请")
        self.assertEqual((context["ref_id"], context["design_id"]), ("ref-1", "design-1"))
        self.assertIn("training/request", context_details(context))
        self.assertIn("ActionOne", context_details(context))

    def test_public_action_never_claims_a_single_owner_form(self):
        draft = form_baseline()
        draft["metadata"]["action_type"] = "public"
        context = action_context(draft)
        self.assertEqual(context["form_name"], "")
        self.assertEqual(context["page_id"], "")
        self.assertIn("多个表单", context_details(context))

    def test_legacy_action_does_not_invent_a_form(self):
        context = action_context(baseline())
        self.assertEqual(context["form_name"], "")
        self.assertIn("待确认", context_details(context))

    def test_publication_list_deduplicates_completed_actions_and_excludes_other_states(self):
        item = {"conversation_id": "owner", "owner_revision": 0, "queued_owner_revision": 0,
                "transaction_state": "saved", "state": "finished", "action_context": action_context(form_baseline())}
        targets = queue_publication_targets([
            item, dict(item), dict(item, state="saved"), dict(item, state="closed_unverified"),
            dict(item, transaction_state="failed"), dict(item, owner_revision=1),
            dict(item, conversation_id="other")], "owner")
        self.assertEqual(len(targets), 1)
        self.assertIn("ActionOne", publication_notice(targets))
        public = dict(targets[0], action_type="public", form_name="不可误报所属表单")
        self.assertIn("公共动作", publication_notice([public]))
        self.assertNotIn("不可误报所属表单", publication_notice([public]))

    def test_publication_identity_uses_saved_session_when_artifact_belongs_to_another_action(self):
        target = publication_target(action_context(form_baseline()), {
            "design_id": "another-design", "ref_id": "another-ref",
            "action_name": "已保存动作", "action_code": "SavedAction"})
        self.assertEqual(target["design_id"], "another-design")
        self.assertEqual(target["action_code"], "SavedAction")
        self.assertNotIn("form_name", target)

    def test_delivery_notice_uses_saved_top_level_identity_and_deduplicates(self):
        target = action_context(form_baseline())
        result = publication_details([target, dict(target)])
        self.assertEqual(result["publication_targets"], [target])
        self.assertIn("初始化申请（ActionOne）", result["publication_notice"])
        self.assertIn("岗位培训申请", result["publication_notice"])
        self.assertEqual(publication_details([]), {"publication_targets": [], "publication_notice": ""})

    def test_delivery_does_not_merge_actions_from_different_applications(self):
        target = action_context(form_baseline())
        other = dict(target, application_id="other-app")
        self.assertEqual(len(publication_details([target, other])["publication_targets"]), 2)

    def test_publication_receipt_requires_verified_save_and_matching_destination(self):
        scope = "a" * 64
        session = {"id": "session", "design_id": "draft", "ref_id": "action", "database_scope": scope}
        tx = {"id": "tx", "kind": "write"}
        artifact = {"transaction_id": "tx", "session_id": "session", "design_id": "draft", "ref_id": "action",
                    "database_safety": {"database_scope": scope}, "desired_design": {"data": "中文", "csharp_code": ""},
                    "old_content_hash": "old", "new_content_hash": "new", "expected_relation_hash": "relations"}
        verified = {"content_hash": "new", "relation_hash": "relations"}
        before = {"content_hash": "old", "data": "old data", "csharp_code": ""}
        receipt = saved_publication_evidence(session, tx, artifact, verified, before)
        self.assertEqual(sha256_text("中文"), receipt["saved"]["data_sha256"])
        self.assertEqual(sha256_text("old data"), receipt["before"]["data_sha256"])
        self.assertEqual(receipt, publication_target({}, session, evidence=receipt)["expected_saved"])
        self.assertIsNone(saved_publication_evidence(session, tx, artifact, None, before))
        self.assertIsNone(saved_publication_evidence(dict(session, database_scope="b" * 64), tx, artifact, verified, before))
        self.assertIsNone(saved_publication_evidence(session, tx, artifact, dict(verified, relation_hash="other"), before))

    def test_page_lookup_is_exact_and_parameterized(self):
        session = Mock()
        identifier = "x' OR 1=1 --"
        session.query.return_value = [{"page_record_id": "p-1", "form_name": "表单甲", "page_route": identifier}]
        context = EditorRepository._page_context(identifier, session)
        sql, params = session.query.call_args.args
        self.assertNotIn(identifier, sql)
        self.assertEqual(params["page_id"], identifier)
        self.assertEqual(context["form_name"], "表单甲")

    def test_ambiguous_missing_and_denied_catalog_never_choose_a_form(self):
        for rows, status in (([], "missing"), ([{"form_name": "甲"}, {"form_name": "乙"}], "ambiguous")):
            session = Mock()
            session.query.return_value = rows
            result = EditorRepository._page_context("page", session)
            self.assertEqual(result["page_resolution"], status)
            self.assertNotIn("form_name", result)
        session.query.side_effect = RuntimeError("private connection details")
        self.assertEqual(EditorRepository._page_context("page", session), {"page_resolution": "unavailable"})

    def test_duplicate_route_resolves_only_one_child_page_of_a_group(self):
        session = Mock()
        session.query.side_effect = [[], [
            {"page_record_id": "group-id", "page_out_id": "group-out", "page_route": "training",
             "application_id": "app-1", "site_out_id": "site-1", "is_group": 1,
             "parent_id": None, "form_name": "Training"},
            {"page_record_id": "page-id", "page_out_id": "page-out", "page_route": "training",
             "application_id": "app-1", "site_out_id": "site-1", "is_group": 0,
             "parent_id": "group-out", "form_name": "Training"},
        ]]
        result = EditorRepository._page_context("training", session)
        self.assertEqual(result["page_record_id"], "page-id")
        self.assertEqual(result["page_resolution"], "resolved")

    def test_exact_page_identity_takes_precedence_over_a_duplicate_route(self):
        session = Mock()
        session.query.side_effect = [
            [{"page_record_id": "exact-id", "page_out_id": "exact-out", "page_route": "other-route",
              "application_id": "app-1", "site_out_id": "site-1", "is_group": 1,
              "form_name": "Exact page"}],
        ]
        result = EditorRepository._page_context("exact-out", session)
        self.assertEqual(result["page_record_id"], "exact-id")
        self.assertEqual(result["page_resolution"], "resolved")
        self.assertEqual(session.query.call_count, 1)

    def test_duplicate_route_with_wrong_parent_or_owner_stays_ambiguous(self):
        rows = [
            {"page_record_id": "group-id", "page_out_id": "group-out", "page_route": "training",
             "application_id": "app-1", "site_out_id": "site-1", "is_group": 1,
             "form_name": "Training"},
            {"page_record_id": "page-id", "page_out_id": "page-out", "page_route": "training",
             "application_id": "app-1", "site_out_id": "site-1", "is_group": 0,
             "parent_id": "another-group", "form_name": "Training"},
        ]
        for field, value in (("parent_id", "another-group"), ("application_id", "app-2"), ("site_out_id", "site-2")):
            candidate = [dict(row) for row in rows]
            candidate[1][field] = value
            session = Mock()
            session.query.side_effect = [[], candidate]
            self.assertEqual(EditorRepository._page_context("training", session), {"page_resolution": "ambiguous"})

    def test_unresolved_translation_key_is_not_presented_as_a_form_name(self):
        session = Mock()
        session.query.return_value = [{"form_name": "{multilingual}global.Form1"}]
        self.assertEqual(EditorRepository._page_context("page", session)["form_name"], "")

    def test_resolve_action_enriches_only_form_catalog_identity(self):
        repository = EditorRepository(Mock())
        session = Mock()
        def query(sql, params, **kwargs):
            if "FROM inbiz_page page" in sql:
                return [{"page_record_id": "page-1", "form_name": "表单甲", "page_route": "route-1"}]
            if "FROM `cpm_bizflows`" in sql:
                return [{"ref_id": "ref-1", "action_type": "form", "page_id": "route-1", "action_code": "ACT", "action_name": "初始化"}]
            return []
        session.query.side_effect = query
        metadata = repository.resolve_action("ACT", session)
        self.assertEqual(metadata["form_name"], "表单甲")
        self.assertEqual(metadata["page_id"], "route-1")

    def test_new_identity_is_bound_and_old_artifacts_remain_readable(self):
        artifact = transaction()
        artifact["action_context"]["form_name"] = "其他表单"
        with self.assertRaisesRegex(TransactionPlanError, "metadata hash"):
            validate_transaction_artifact(artifact)
        del artifact["action_context"]
        artifact["transaction_hash"] = transaction_binding_hash(artifact)
        validate_transaction_artifact(artifact)

    def test_rebinding_context_to_another_target_is_rejected(self):
        artifact = transaction()
        artifact["action_context"]["design_id"] = "another-design"
        artifact["transaction_hash"] = transaction_binding_hash(artifact)
        with self.assertRaisesRegex(TransactionPlanError, "context"):
            validate_transaction_artifact(artifact)


class ContextQtTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = application()

    def test_identity_visible_and_copy_includes_exact_action_and_page(self):
        context = action_context(form_baseline())
        original = deepcopy(context)
        banner = ActionContextBanner(context)
        self.addCleanup(banner.close)
        banner.set_group("main", "页面初始化")
        self.assertEqual(banner.form_label.text(), "岗位培训申请")
        self.assertEqual(banner.action_label.text(), "初始化申请")
        banner.copy_button.click()
        text = self.app.clipboard().text()
        for expected in ("岗位培训申请", "training/request", "ActionOne", "design-1", "main"):
            self.assertIn(expected, text)
        self.assertEqual(context, original)

    def test_group_tracks_flow_canvas_and_tab_switch(self):
        before, after, report, _, _ = sample()
        after["actionData"].append({"key": "other", "title": "保存按钮", "data": [
            {"key": "other-node", "title": "其他节点", "elementKey": "SetVariable", "paramsValue": {}}]})
        notebook = QTabWidget()
        self.addCleanup(notebook.close)
        logic, components = LogicReview(), ComponentReview()
        notebook.addTab(logic, "验收")
        notebook.addTab(components, "画布")
        banner = ActionContextBanner(action_context(form_baseline()))
        self.addCleanup(banner.close)
        banner.bind_reviews(notebook, logic, components)
        components.render(before, after)
        logic.set_report(report, before=before, after=after)
        self.assertEqual(banner.group_label.text(), "初始化")
        notebook.setCurrentWidget(components)
        components.select_canvas_node("other", "other-node")
        self.assertEqual(banner.group_label.text(), "保存按钮")
        notebook.setCurrentWidget(logic)
        self.assertEqual(banner.group_label.text(), "初始化")


if __name__ == "__main__":
    unittest.main()
