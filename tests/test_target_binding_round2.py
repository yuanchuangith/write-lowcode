from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from gxp_editor.handoff_store import environment_scope
from gxp_editor.hashing import sha256_text
from gxp_editor.repository import EditorRepository
from gxp_editor.service import EditorService
from gxp_editor.target_binding import TargetBindingError, check_project, current_project, draft_evidence, verify_expected_target


class TargetBindingTests(TestCase):
    def setUp(self):
        self.config = SimpleNamespace(host="write.invalid", port=3306, database="synthetic")
        self.scope = environment_scope(self.config)
        self.project = {"database_scope": self.scope}
        self.draft = {"id": "draft", "ref_id": "action", "data": "{}", "metadata": {
            "action_type": "form", "application_id": "one-app", "page_record_id": "page", "page_route": "training"}}

    @contextmanager
    def session_entry(self, draft):
        service = object.__new__(EditorService)
        service.state = Mock()
        service.state.active_session.return_value = None
        service.state.target_session.return_value = {"id": "owned-session", "conversation_id": ""}
        repository = Mock()
        repository.load_draft_by_identifier.return_value = draft
        with patch.object(service, "_components", return_value=(
                SimpleNamespace(database=self.config), Mock(), repository, Mock(), Mock())), \
             patch("gxp_editor.service.current_project", return_value=dict(self.project, app_id="one-app")), \
             patch("gxp_editor.handoff_import.discover_handoffs", return_value=[]), \
             patch.object(service, "_reuse_edit_session", return_value={"session_id": "owned-session"}) as reuse:
            yield service, repository, reuse

    def test_form_module_identity_is_not_compared_with_the_platform_application(self):
        self.draft["cpm_app_id"] = "training-module"
        with self.session_entry(self.draft) as (service, repository, reuse):
            result = service.begin_edit_session("ACTION", expected_binding=dict(self.project, app_id="one-app"))
        self.assertEqual("owned-session", result["session_id"])
        self.assertEqual("one-app", result["evidence_binding"]["app_id"])
        self.assertEqual("training-module", self.draft["cpm_app_id"])
        repository.load_draft_by_identifier.assert_called_once_with("ACTION", application_id="one-app")
        reuse.assert_called_once()

    def test_form_page_in_another_platform_application_is_rejected_without_expected_binding(self):
        self.draft["metadata"]["application_id"] = "another-app"
        self.draft["cpm_app_id"] = "one-app"
        with self.session_entry(self.draft) as (service, _, reuse):
            with self.assertRaises(TargetBindingError) as captured:
                service.begin_edit_session("ACTION")
        self.assertEqual(["app_id"], captured.exception.details["mismatched_fields"])
        reuse.assert_not_called()
        service.state.create_session.assert_not_called()

    def test_form_missing_page_application_cannot_fall_back_to_module_identity(self):
        self.draft["metadata"].pop("application_id")
        self.draft["cpm_app_id"] = "one-app"
        with self.session_entry(self.draft) as (service, _, reuse):
            with self.assertRaises(TargetBindingError) as captured:
                service.begin_edit_session("ACTION")
        self.assertEqual(["app_id"], captured.exception.details["mismatched_fields"])
        reuse.assert_not_called()
        service.state.create_session.assert_not_called()

    def test_public_action_without_module_keeps_its_existing_project_binding(self):
        self.draft["metadata"] = {"action_type": "public"}
        self.draft["cpm_app_id"] = ""
        with self.session_entry(self.draft) as (service, _, reuse):
            result = service.begin_edit_session("ACTION")
        self.assertEqual("one-app", result["evidence_binding"]["app_id"])
        self.assertEqual("", self.draft["cpm_app_id"])
        reuse.assert_called_once()

    def test_different_database_fails_before_loading_business_target(self):
        service = object.__new__(EditorService)
        service.state = Mock()
        service.state.active_session.return_value = None
        repository = Mock()
        with patch.object(service, "_components", return_value=(
                SimpleNamespace(database=self.config), Mock(), repository, Mock(), Mock())), patch(
                    "gxp_editor.service.current_project", return_value=self.project):
            with self.assertRaises(TargetBindingError) as captured:
                service.begin_edit_session("ACTION", expected_binding={"database_scope": "a" * 64})
        self.assertEqual(["database_scope"], captured.exception.details["mismatched_fields"])
        repository.load_draft_by_identifier.assert_not_called()
        service.state.create_session.assert_not_called()

    def test_same_route_in_different_application_and_published_drift_reject(self):
        observed = draft_evidence(self.draft, self.project)
        repository = Mock()
        with self.assertRaises(TargetBindingError) as captured:
            verify_expected_target({"app_id": "another-app", "route": "training"}, observed, repository)
        self.assertEqual(["app_id"], captured.exception.details["mismatched_fields"])
        repository.current_published_fingerprint.assert_not_called()
        published = {"artifact_role": "published", "design_id": "published", "data_sha256": sha256_text("old")}
        repository.current_published_fingerprint.return_value = {"design_id": "published", "data_sha256": sha256_text("new")}
        with self.assertRaises(TargetBindingError) as captured:
            verify_expected_target(published, observed, repository)
        self.assertEqual(["data_sha256"], captured.exception.details["mismatched_fields"])

    def test_known_wrong_application_fails_before_loading_draft(self):
        service = object.__new__(EditorService)
        service.state = Mock()
        service.state.active_session.return_value = None
        repository = Mock()
        with patch.object(service, "_components", return_value=(
                SimpleNamespace(database=self.config), Mock(), repository, Mock(), Mock())), patch(
                    "gxp_editor.service.current_project", return_value=dict(self.project, app_id="current-app")):
            with self.assertRaises(TargetBindingError) as captured:
                service.begin_edit_session("ACTION", expected_binding=dict(self.project, app_id="other-app"))
        self.assertEqual(["app_id"], captured.exception.details["mismatched_fields"])
        repository.load_draft_by_identifier.assert_not_called()

    def test_compare_uses_managed_activation_for_same_database(self):
        context = SimpleNamespace(managed=True, database_scope=self.scope, project_id=self.scope,
            environment="test", profile_revision="rev", activation_id="current", platform_binding={"app_id": "app"})
        with patch("gxp_project_context.context.get_context", return_value=context):
            observed = current_project(self.config)
        with self.assertRaises(TargetBindingError):
            check_project(dict(observed, activation_id="previous"), observed)
        self.assertEqual("test", observed["environment"])

    def test_form_lookup_filters_app_before_limiting_duplicate_action_codes(self):
        repository = EditorRepository(Mock())
        database_session = Mock()
        row = {"action_type": "form", "ref_id": "correct-ref", "action_code": "ACTION", "page_id": "same-route"}
        database_session.query.side_effect = [[], [], [], [row]]
        with patch.object(repository, "_page_context", return_value={"application_id": "one-app"}):
            result = repository.resolve_action("ACTION", database_session, application_id="one-app")
        form_query = database_session.query.call_args
        self.assertEqual("correct-ref", result["ref_id"])
        self.assertIn("page.AppId=%s", form_query.args[0].split("LIMIT")[0])
        self.assertEqual(("form", "ACTION", "one-app"), form_query.args[1])
