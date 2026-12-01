"""Match Look evidence and edited bytes to the actual configured destination."""
from __future__ import annotations

import re

from .handoff_store import environment_scope
from .hashing import sha256_text


PROJECT_FIELDS = ("database_scope", "project_id", "environment", "activation_id", "profile_revision")
PAGE_FIELDS = ("app_id", "site_out_id", "page_id", "page_out_id", "route")
BOUND_FIELDS = (*PROJECT_FIELDS, *PAGE_FIELDS, "action_ref_id", "design_id", "data_sha256", "csharp_sha256")
CONTEXT_FIELDS = {"source_kind", "artifact_role", "data_version_id", "refresh_generation",
                  "snapshot_generation", "component_key", "event", "event_name", "observed_at", "matched_by"}


class TargetBindingError(ValueError):
    code = "evidence_binding_mismatch"

    def __init__(self, reason, fields=()):
        super().__init__(reason)
        self.details = {"reason_code": self.code, "mismatched_fields": list(fields), "phase": "target_binding",
                        "next_step": "在同一项目读取目标页面和当前动作版本，带回新的 evidence_binding。"}


def current_project(database_config):
    from gxp_project_context.context import get_context

    scope = environment_scope(database_config)
    context = get_context(role="write")
    observed = {"database_scope": scope}
    if context is not None and context.managed:
        if context.database_scope != scope:
            raise TargetBindingError("当前连接与已选项目不一致。", ("database_scope",))
        observed.update({key: getattr(context, key) for key in PROJECT_FIELDS if key != "database_scope"})
        platform = context.platform_binding
        observed.update({key: platform[key] for key in ("app_id", "site_out_id") if platform.get(key)})
    return observed


def project_pin(binding):
    return {key: binding[key] for key in PROJECT_FIELDS if key in binding}


def check_project(expected, actual):
    if expected is None:
        return
    if (not isinstance(expected, dict) or set(expected) - set(BOUND_FIELDS) - CONTEXT_FIELDS
            or not all(isinstance(value, str) and 0 < len(value) <= 512 for value in expected.values())
            or not re.fullmatch(r"[a-f0-9]{64}", expected.get("database_scope", ""))):
        raise TargetBindingError("预期绑定须来自同一数据库的精确证据。")
    if expected.get("artifact_role") not in {None, "draft", "published"}:
        raise TargetBindingError("请选择当前动作副本或精确页面证据。", ("artifact_role",))
    assert_equal(expected, actual, PROJECT_FIELDS)


def assert_equal(expected, actual, fields):
    changed = [key for key in fields if key in expected and expected[key] != actual.get(key)]
    if changed:
        raise TargetBindingError("证据与当前编辑目标不一致，需先重新定位。", changed)


def draft_evidence(draft, project):
    metadata = draft.get("metadata") or {}
    observed = {**project, "action_ref_id": str(draft["ref_id"]), "design_id": str(draft["id"]),
                "data_sha256": sha256_text(str(draft.get("data") or "")), "source_kind": "database_design",
                "csharp_sha256": sha256_text(str(draft.get("csharp_code") or "")),
                "artifact_role": "draft"}
    if metadata.get("action_type") == "form":
        # The confirmed application must own this exact form.
        observed.pop("app_id", None)
        observed.update({key: str(metadata[source]) for key, source in [
            ("app_id", "application_id"), ("page_id", "page_record_id"),
            ("page_out_id", "page_out_id"), ("route", "page_route")] if metadata.get(source)})
    return observed


def verify_expected_target(expected, actual, repository):
    if expected is None:
        return
    assert_equal(expected, actual, (*PAGE_FIELDS, "action_ref_id"))
    fields = ("design_id", "data_sha256", "csharp_sha256")
    if not any(key in expected for key in fields):
        return
    if expected.get("artifact_role") == "published":
        current = repository.current_published_fingerprint(actual["action_ref_id"])
        assert_equal(expected, current or {}, fields)
    else:
        assert_equal(expected, actual, fields)
