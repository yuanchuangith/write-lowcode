from __future__ import annotations

import json
import subprocess
import sys
import uuid
from functools import wraps
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from .approval import load_artifact, save_artifact
from .action_context import action_context, publication_target, queue_publication_targets, publication_details, saved_publication_evidence
from .backup import BackupStore
from .compiler import CompilerBridge, CompilerError
from .baseline_comparison import compare_baseline, require_baseline_match, BaselineComparisonError
from .telemetry import stage, add_external, timed
from .config import ConfigurationError, approval_secret, default_config_path, load_config, runtime_root
from .db import EditorDatabase
from .hashing import canonical_json, design_content_hash, relation_snapshot_hash, sha256_json, sha256_text
from .handoff_store import environment_scope
from .target_binding import TargetBindingError, current_project, check_project, draft_evidence, project_pin, verify_expected_target
from .repository import EditorRepository, RepositoryError, _flag
from .runtime_validation import RuntimeCsharpValidator
from .state import ACTIVE_STATES, StateError, StateStore, saved_verification, assert_session_database_scope
from .review_response import evidence_summary, review_page, review_response
from .post_write import look_graph_review
from .workflow_guidance import approval_launch_guidance, batch_prepare_guidance, write_status_guidance
from .transaction import TransactionPlanError, build_transaction_artifact, validate_transaction_artifact, principal_verification
from .reference_repair import build_repair, inspection_projection, scan_references
from .recovery import archive_edit_session, recover_session
from .logic_review import (
    build_business_review, normalize_review_spec, plan_binding_hash,
    require_write_business_review, validate_business_review,
)
from .logic_scenarios import LogicScenarioRunner
from .review_targets import (native_alias_bindings, resolve_review_targets, requirements_spec,
                             only_invalid_locator_corrections, explicit_parameter_scope_issues)
from .planning_limits import planning_limits
from .multilingual import normalize_multilingual_entries, validate_multilingual_bindings


_COMPONENT_REQUEST = ContextVar("gxp_editor_component_request", default=None)


def component_request(method):
    """Reuse components only within one tool request, including nested helpers."""
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        current = _COMPONENT_REQUEST.get()
        if current is not None and current["owner"] is self:
            return method(self, *args, **kwargs)
        token = _COMPONENT_REQUEST.set({"owner": self})
        try:
            return method(self, *args, **kwargs)
        finally:
            _COMPONENT_REQUEST.reset(token)
    return wrapped


class EditorServiceError(RuntimeError):
    pass


class EditorService:
    def __init__(self, conversation_id: str = ""):
        if not isinstance(conversation_id, str) or len(conversation_id) > 128:
            raise EditorServiceError("对话标记无效。")
        self._conversation_id = conversation_id
        self.state = StateStore()

    @property
    def conversation_id(self) -> str:
        return getattr(self, "_conversation_id", "")

    def _owned_session(self, session_id: str, *, include_baseline: bool = True,
                       check_database: bool = True) -> dict[str, Any]:
        try:
            session = self.state.get_session(session_id) if include_baseline else self.state.get_session(session_id, include_baseline=False)
        except StateError as exc:
            raise self._evidence_error("session_not_found", "未找到编辑会话。请传 begin_edit_session 返回的 session_id。",
                                       self._active_session_read()) from exc
        if session.get("conversation_id", "") != self.conversation_id:
            raise self._evidence_error("session_owned_by_other_dialogue",
                                       "此流程已归其他对话，当前对话不能操作。", self._active_session_read())
        if check_database:
            config = self._components()[0].database if session.get("database_scope") else None
            assert_session_database_scope(session, config)
            pinned = (session.get("baseline") or {}).get("evidence_binding")
            if pinned and config is not None:
                check_project(project_pin(pinned), current_project(config))
        return session

    def _active_session_read(self):
        return {"next_read": {"tool": "editor_status", "arguments": {
            "conversation_id": self.conversation_id, "workflow_only": True}}}

    def inspect_edit_workflow(self, session_id="", *, session=None):
        """Return owned local state without probing a database, compiler or window."""
        if session is None:
            if session_id:
                session = self._owned_session(session_id, include_baseline=False, check_database=False)
            else:
                session = self.state.active_session(self.conversation_id)
        base = {"read_only": True, "write_executed": False, "session": self._session_summary(session)}
        if session is None:
            return {**base, "workflow_phase": "no_active_session", "next_read": None}
        arguments = {"conversation_id": self.conversation_id}
        state = session["state"]
        transaction_id = session.get("transaction_id")
        tx_state = self.state.get_transaction(transaction_id)["state"] if transaction_id else ""
        if tx_state in {"executing", "awaiting_approval"}:
            tool, selector = "get_write_status", {"transaction_id": transaction_id}
        elif state == "closed_unverified" or tx_state in {"failed", "saved_state_pending"}:
            tool, selector = "recover_edit_session", {"session_id": session["id"]}
        elif tx_state == "saved":
            tool, selector = "get_write_status", {"transaction_id": transaction_id}
        elif state in {"locked", "planned"}:
            tool, selector = "find_edit_nodes", {"session_id": session["id"]}
        else:
            tool, selector = "", {}
        return {**base, "workflow_phase": state, "transaction_state": tx_state or None,
                "next_read": {"tool": tool, "arguments": arguments | selector} if tool else None}

    @staticmethod
    def _session_summary(session: dict[str, Any] | None) -> dict[str, Any] | None:
        if session is None:
            return None
        return {key: session.get(key) for key in ("id", "state", "action_code", "action_name", "design_id", "ref_id", "transaction_id", "conversation_id", "owner_revision")}

    @staticmethod
    def _evidence_error(code, message, details=None):
        error = EditorServiceError(message)
        error.code, error.details = code, details or {}
        return error

    def _baseline_snapshot(self, session, repository, *, artifact=None, require=True):
        """Read the draft and complete relation set in the same bounded DB view."""
        current, relations, read_error = None, None, None
        try:
            with repository.database.read_session() as db_session:
                current = repository.load_draft_by_id(session["design_id"], session=db_session)
                relations = repository._relations(session["design_id"], db_session)
        except Exception:
            read_error = "current_snapshot_unavailable"
        comparison = compare_baseline(session.get("baseline"), current, relations, artifact=artifact,
            expected_identity={"design_id": session["design_id"], "ref_id": session["ref_id"]},
            read_error=read_error, session_id=session["id"], backup_id=session.get("backup_id", ""))
        if require:
            try:
                require_baseline_match(comparison)
            except BaselineComparisonError as exc:
                raise self._evidence_error(exc.code, str(exc), exc.details) from exc
        return current, relations, comparison

    def _require_compiler_binding(self, session, binding, message):
        if binding.get("compiler_binding_sha256") != session.get("compiler_hash"):
            raise self._evidence_error("compiler_binding_changed", message,
                {"session_id": session["id"], "backup_id": session.get("backup_id"),
                 "expected_sha256": session.get("compiler_hash"),
                 "current_sha256": binding.get("compiler_binding_sha256"),
                 "next_step": "Inspect cancellation scope, confirm cancellation, then create a new plan from the current draft."})

    def create_conversation(self, label: str = "") -> dict[str, str]:
        return self.state.create_conversation(label)

    def create_edit_queue(self) -> dict[str, Any]:
        return {"queue_id": self.state.create_edit_queue(self.conversation_id),
                "conversation_id": self.conversation_id, "write_executed": False}

    def get_edit_queue(self, queue_id: str) -> dict[str, Any]:
        items = self.state.edit_queue(queue_id, self.conversation_id)
        graph_reviews = []
        for item in items:
            if (item["conversation_id"] == self.conversation_id
                    and item["owner_revision"] == item["queued_owner_revision"] and item.get("transaction_id")):
                review = self._graph_review(item, {"id": item["transaction_id"],
                    "session_id": item["id"], "state": item.get("transaction_state")})
                if review:
                    graph_reviews.append(review)
        return {"queue_id": queue_id, "items": [
            {**self._session_summary(item), "position": item["position"], "plan_id": item.get("plan_id"),
             "plan_status": item.get("plan_status"), "transaction_state": item.get("transaction_state"),
             "owned": item["conversation_id"] == self.conversation_id and item["owner_revision"] == item["queued_owner_revision"],
             "action_context": item["action_context"]} for item in items],
                **publication_details(queue_publication_targets(items, self.conversation_id)),
                "look_graph_reviews": graph_reviews,
                "pending_graph_review_count": sum(item["review_required"] for item in graph_reviews),
                "write_executed": False}

    def attach_edit_session(self, session_id: str, *, queue_id: str = "") -> dict[str, Any]:
        from contextlib import ExitStack
        from .execution_lock import approval_window_lock, execution_lock
        from .process_check import assert_approval_process_stopped
        if not self.conversation_id:
            raise EditorServiceError("接手前请创建当前对话的 conversation_id。")
        session = self.state.get_session(session_id, include_baseline=False)
        assert_session_database_scope(session)
        with ExitStack() as locks:
            queue_locks = sorted({value for value in (session.get("queue_id", ""), queue_id) if value})
            if queue_locks:
                from .execution_lock import approval_queue_lock
                for active_queue in queue_locks:
                    locks.enter_context(approval_queue_lock(active_queue))
            if session.get("transaction_id"):
                transactions = self.state.session_transactions(session_id)
                transaction = next((row for row in transactions if row["id"] == session["transaction_id"]), None)
                lock_path = transaction["artifact_path"] if transaction else runtime_root() / "transactions" / f"{session['transaction_id']}.json"
                locks.enter_context(approval_window_lock(lock_path))
                locks.enter_context(execution_lock(lock_path))
                assert_approval_process_stopped(session["transaction_id"])
            current = self.state.get_session(session_id, include_baseline=False)
            if current.get("transaction_id") != session.get("transaction_id"):
                raise EditorServiceError("审批流程已变化，请重新接手。")
            attached = self.state.transfer_session(session_id, self.conversation_id,
                expected_owner=session.get("conversation_id", ""), expected_revision=session.get("owner_revision", 0),
                expected_transaction_id=session.get("transaction_id"), executor_idle=True, queue_id=queue_id)
        # Transfer has already succeeded. A failed diagnostic must not pretend
        # ownership was left unchanged or prevent handling an obsolete flow.
        try:
            diagnostic_session = self.state.get_session(session_id)
        except Exception:
            diagnostic_session = attached
        try:
            _, _, comparison = self._baseline_snapshot(diagnostic_session, self._components()[2], require=False)
        except Exception:
            comparison = compare_baseline(expected_identity={"design_id": attached["design_id"], "ref_id": attached["ref_id"]},
                session_id=session_id, backup_id=attached.get("backup_id", ""), read_error="current_snapshot_unavailable")
        # A stale baseline with no work needs only normal empty-session closure,
        # not a cancellation/approval round. Completion rechecks this atomically.
        if comparison["status"] == "stale":
            try:
                snapshot = self.state.cancellation_snapshot(session_id, conversation_id=self.conversation_id)
                checkpoint = self.state.review_spec_checkpoint(session_id, conversation_id=self.conversation_id,
                    owner_revision=attached["owner_revision"])
                if snapshot["session"]["state"] == "locked" and not snapshot["plans"] and not snapshot["transactions"] and not checkpoint:
                    comparison["minimum_next_step"] = {"tool": "finish_edit_session",
                        "arguments": {"session_id": session_id, "conversation_id": self.conversation_id},
                        "instruction": "Finish this empty local session without cancellation, then back up the current draft. No save is being verified."}
            except StateError:
                pass  # Transfer succeeded; changed ownership still blocks the next call.
        return {"attached": True, "session_id": session_id, "conversation_id": self.conversation_id,
                "queue_id": attached.get("queue_id", ""),
                "owner_revision": attached["owner_revision"], "transaction_id": attached.get("transaction_id"),
                "session": self._session_summary(attached), "write_executed": False,
                "baseline_status": "current" if comparison["status"] == "match" else comparison["status"],
                "baseline_checked_at": comparison["checked_at"], "baseline_comparison": comparison}

    def _components(self):
        request = _COMPONENT_REQUEST.get()
        if request is not None and request["owner"] is self and "components" in request:
            return request["components"]
        config = load_config()
        database = EditorDatabase(config.database)
        components = (
            config,
            database,
            EditorRepository(database),
            CompilerBridge(config),
            RuntimeCsharpValidator(config),
        )
        if request is not None and request["owner"] is self:
            request["components"] = components
        return components

    @staticmethod
    def _runtime_validation_evidence(
        runtime_validator: RuntimeCsharpValidator,
        action_code: str,
        csharp_code: str,
    ) -> dict[str, Any]:
        try:
            with stage("runtime.csharp_validation"):
                evidence = dict(runtime_validator.validate(action_code, csharp_code))
        except Exception as exc:
            evidence = {
                "available": getattr(exc, "code", "") == "compilation_failed",
                "success": False,
                "compilation_succeeded": False,
                "production_compatible": False,
                "source_mode": runtime_validator.runtime.source_mode,
                "target_framework": runtime_validator.runtime.target_framework,
                "zero_backend_mode": True,
                "csharp_sha256": sha256_text(csharp_code),
                "diagnostics": list(getattr(exc, "diagnostics", [])),
                "failure_kind": getattr(exc, "code", "checker_unavailable"),
                "warning": f"Local C# validation failed: {exc}",
            }
        finally:
            add_external(getattr(runtime_validator, "last_performance", None))
        evidence["advisory_only"] = False
        evidence["runtime_compatibility_verified"] = bool(
            evidence.get("available") and evidence.get("success") and evidence.get("compilation_succeeded") is True
            and evidence.get("production_compatible") and not evidence.get("reference_conflicts")
            and evidence.get("source_mode") == "deployment_snapshot"
        )
        if not evidence["runtime_compatibility_verified"] and not evidence.get("warning"):
            evidence["warning"] = (
                "Local C# compiled with assembly reference conflicts; production compatibility is unverified."
                if evidence.get("reference_conflicts") else
                "No candidate C# compilation was required; production behavior remains unverified."
                if not csharp_code.strip() else
                "Local C# compilation passed against development references. Production compatibility "
                "still requires matching deployment references and runtime acceptance."
            )
        return evidence

    @staticmethod
    def _require_candidate_csharp_validation(csharp_code: str, evidence: dict[str, Any]) -> None:
        if csharp_code.strip() and not (evidence.get("available") is True and evidence.get("success") is True):
            reason = evidence.get("warning") or evidence.get("failure_kind") or "C# compilation did not succeed"
            raise EditorServiceError("Candidate C# validation did not pass; no approval can be created. " + str(reason))

    @component_request
    def editor_status(
        self, *, runtime_artifacts: dict[str, Any] | None = None, probe_runtime: bool = True,
    ) -> dict[str, Any]:
        return self._readiness_status(runtime_artifacts=runtime_artifacts, probe_runtime=probe_runtime)

    @component_request
    @timed("readiness.status")
    def _readiness_status(
        self, *, runtime_artifacts: dict[str, Any] | None = None, probe_runtime: bool = True,
        defer_compiler: bool = False,
    ) -> dict[str, Any]:
        """Prepare may defer its compiler scan until after draft/relation IO.

        This helper never grants write readiness without that scan. The public
        status endpoint always verifies all gates.
        """
        result: dict[str, Any] = {
            "planning_limits": planning_limits(),
            "configured": False,
            "planning_ready": False,
            "noncompiler_write_ready": False,
            "write_ready": False,
            "production_ready": False,
            "runtime_compatibility_verified": False,
            "conversation_id": self.conversation_id,
            "active_session": self._session_summary(self.state.active_session(self.conversation_id)),
            "gates": {},
        }
        try:
            config, database, repository, compiler, runtime_validator = self._components()
            result["configured"] = True
            result["config_path"] = str(default_config_path())
            result["frontend_repo"] = str(config.frontend_repo)
            result["backend_repo"] = str(config.backend_repo)
            result["source_repositories"] = {
                "frontend": {"path": str(config.frontend_repo), "role": "readonly_source_and_canvas_compiler"},
                "backend": {"path": str(config.backend_repo), "role": "readonly_source_evidence", "compiler_binding": False},
            }
            result["account_mode"] = config.database.account_mode
        except Exception as exc:
            result["gates"]["configuration"] = {"ready": False, "error": str(exc)}
            return result

        try:
            result["database"] = database.status()
            result["gates"]["database"] = {"ready": True}
        except Exception as exc:
            result["gates"]["database"] = {"ready": False, "error": str(exc)}
            return result
        try:
            approval_secret(config)
            result["gates"]["human_approval_key"] = {"ready": True}
        except Exception as exc:
            result["gates"]["human_approval_key"] = {"ready": False, "error": str(exc)}
        try:
            indexes = repository.index_status()
            index_ready = all(item["ready"] for item in indexes.values())
            result["indexes"] = indexes
            result["gates"]["indexes"] = {"ready": index_ready}
        except Exception as exc:
            result["gates"]["indexes"] = {"ready": False, "error": str(exc)}
        try:
            grants = repository.grant_status(
                account_mode=config.database.account_mode,
                expected_grants_sha256=config.database.expected_grants_sha256,
            )
            result["grants"] = grants
            result["gates"]["least_privilege"] = {
                "ready": bool(grants["safe"]),
                "account_mode": config.database.account_mode,
                "dedicated_least_privilege": bool(grants["dedicated_safe"]),
                "shared_account_warning": bool(grants["shared_account_warning"]),
                "privileged_shared_override": bool(grants["privileged_shared_override"]),
                "fingerprint_configured": bool(grants["fingerprint_configured"]),
                "fingerprint_matches": bool(grants["fingerprint_matches"]),
            }
        except Exception as exc:
            result["gates"]["least_privilege"] = {"ready": False, "error": str(exc)}
        try:
            if defer_compiler:
                registry, binding = None, None
            else:
                registry, binding = compiler.registry_and_binding()
            if defer_compiler:
                result["gates"]["compiler"] = {"ready": False, "deferred": True, "blocking": True}
            else:
                self._set_compiler_status(result, registry, binding)
        except Exception as exc:
            result["gates"]["compiler"] = {"ready": False, "error": str(exc)}
        result["noncompiler_write_ready"] = all(bool(result["gates"].get(name, {}).get("ready"))
            for name in ("database", "human_approval_key", "indexes", "least_privilege"))
        try:
            if runtime_artifacts is not None:
                runtime_status = dict(runtime_artifacts)
            elif probe_runtime:
                runtime_status = dict(runtime_validator.status())
            else:
                runtime_status = {
                    "available": False,
                    "production_compatible": False,
                    "probe_skipped": True,
                    "zero_backend_mode": True,
                }
            runtime_verified = False  # A status probe verifies no candidate or deployed action.
            runtime_status["reference_snapshot_available"] = bool(runtime_status.get("available"))
            runtime_status["advisory_only"] = True
            runtime_status["runtime_compatibility_verified"] = runtime_verified
            if not runtime_verified:
                runtime_status["warning"] = (
                    "SDK/reference availability does not validate a candidate. Nonblank candidate C# must "
                    "compile before approval; production compatibility requires deployment evidence."
                )
            result["runtime_validation"] = runtime_status
            result["runtime_compatibility_verified"] = runtime_verified
            result["gates"]["runtime_snapshot"] = {
                "ready": bool(runtime_status.get("available")),
                "blocking": False,
                "candidate_compilation_required": True,
                "advisory": True,
                "probe_skipped": bool(runtime_status.get("probe_skipped")),
                "runtime_compatibility_verified": runtime_verified,
                "warning": runtime_status.get("warning"),
            }
        except Exception as exc:
            warning = (
                f"Local C# checker is unavailable: {exc}. Nonblank candidate C# must pass "
                "compilation before a plan or approval can be created."
            )
            result["runtime_validation"] = {
                "available": False,
                "success": False,
                "production_compatible": False,
                "source_mode": runtime_validator.runtime.source_mode,
                "target_framework": runtime_validator.runtime.target_framework,
                "zero_backend_mode": True,
                "advisory_only": True,
                "runtime_compatibility_verified": False,
                "warning": warning,
            }
            result["gates"]["runtime_snapshot"] = {
                "ready": False,
                "blocking": False,
                "candidate_compilation_required": True,
                "advisory": True,
                "runtime_compatibility_verified": False,
                "warning": warning,
            }
        result["planning_ready"] = all(
            bool(result["gates"].get(name, {}).get("ready"))
            for name in (
                "database",
                "human_approval_key",
                "compiler",
            )
        )
        result["write_ready"] = result["planning_ready"] and all(
            bool(result["gates"].get(name, {}).get("ready"))
            for name in ("indexes", "least_privilege")
        )
        result["draft_write_ready"] = result["write_ready"]
        result["production_ready"] = False
        result["production_readiness_reason"] = (
            "Production readiness requires matching deployment references, manual publication "
            "and runtime acceptance evidence; draft write readiness does not establish it."
        )
        return result

    @staticmethod
    def _set_compiler_status(result, registry, binding):
        from .native_capabilities import native_capabilities

        result["compiler"] = {**binding, "element_count": len(registry.get("elements") or []),
                              "supported_operations": registry.get("supported_operations") or []}
        result["native_capabilities"] = native_capabilities(registry)
        result["gates"]["compiler"] = {"ready": True, "blocking": True,
            "source_provenance_verified": True, "canvas_validation_required": True, "code_generation_required": True}

    @staticmethod
    def _database_safety_binding(config, repository: EditorRepository, *, verified_grants=None,
                                 require_language_insert: bool = False) -> dict[str, Any]:
        # Only pass the immediately preceding readiness result within this request.
        if (verified_grants is None or require_language_insert
                and verified_grants.get("language_insert_required") is not True):
            grants = repository.grant_status(
                account_mode=config.database.account_mode,
                expected_grants_sha256=config.database.expected_grants_sha256,
                require_language_insert=require_language_insert,
            )
        else:
            grants = verified_grants
        if not grants["safe"]:
            raise EditorServiceError(
                "Database account safety gate is not ready: "
                + json.dumps(grants, ensure_ascii=False)
            )
        principal = grants.get("authenticated_principal")
        if grants.get("principal_verified") is not True or not isinstance(principal, str) or not principal:
            raise EditorServiceError("Authenticated database principal is unavailable; no new approval can be created")
        return {
            "authenticated_principal": principal,
            "database_scope": environment_scope(config.database),
            "account_mode": config.database.account_mode,
            "grants_sha256": grants["grants_sha256"],
            "shared_account": config.database.account_mode != "dedicated",
            "privileged_shared_override": config.database.account_mode == "shared_unrestricted",
        }

    @staticmethod
    def _element_keys(data_json: dict[str, Any]) -> set[str]:
        keys: set[str] = set()
        for action in data_json.get("actionData") or []:
            for node in action.get("data") or []:
                if node.get("elementKey"):
                    keys.add(str(node["elementKey"]))
        return keys

    @staticmethod
    def _compiler_design(draft: dict[str, Any]) -> dict[str, Any]:
        data = dict(draft["data_json"])
        data.update(
            {
                "refId": str(draft["ref_id"]),
                "id": str(draft["id"]),
                "name": str(draft.get("name") or ""),
                "code": str(draft.get("code") or ""),
                "describe": str(draft.get("describe") or ""),
                "isPublish": False,
                "version": int(draft.get("version") or 0),
            }
        )
        data.setdefault("actionData", [])
        data.setdefault("globalVariables", [])
        return data

    @staticmethod
    def _desired_hashes(desired: dict[str, Any]) -> dict[str, str]:
        return {
            "data_sha256": sha256_text(str(desired.get("data") or "")),
            "js_sha256": sha256_text(str(desired.get("js_code") or "")),
            "csharp_sha256": sha256_text(str(desired.get("csharp_code") or "")),
            "relation_sha256": sha256_json(desired.get("relation_data")),
        }

    @staticmethod
    def _baseline_codegen_artifacts(draft: dict[str, Any]) -> dict[str, Any]:
        """Read only saved artifacts from this session's immutable snapshot."""
        relations = {}
        for row in draft.get("relations") or []:
            if row.get("isDeleted", 0) != 0:
                continue
            key = str(row.get("action_data_id") or "")
            if not key or key in relations:
                raise EditorServiceError("Saved relation data has a missing or duplicate node identity")
            relations[key] = row.get("data")
        return {"js_code": str(draft.get("js_code") or ""),
                "csharp_code": str(draft.get("csharp_code") or ""), "relation_data": relations}

    @classmethod
    def _candidate_design(cls, baseline: dict[str, Any], desired: dict[str, Any]) -> dict[str, Any]:
        try:
            parsed = json.loads(str(desired.get("data") or ""))
        except json.JSONDecodeError as exc:
            raise EditorServiceError(f"Candidate ActionDesign data is invalid JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise EditorServiceError("Candidate ActionDesign data must be a JSON object")
        candidate = dict(baseline)
        candidate["data_json"] = parsed
        return cls._compiler_design(candidate)

    @staticmethod
    def _compiler_binding_matches(expected: dict[str, Any], actual: dict[str, Any]) -> bool:
        return isinstance(expected, dict) and expected == actual

    def begin_edit_session(self, identifier: str, *, queue_id: str = "", handoff_ref: dict | None = None,
                           response_detail: str = "full", expected_binding: dict | None = None) -> dict[str, Any]:
        return self._begin_response(self._begin_session(identifier, repair=False, queue_id=queue_id,
            handoff_ref=handoff_ref, response_detail=response_detail, expected_binding=expected_binding), response_detail)

    def begin_reference_repair_session(self, identifier: str, *, queue_id: str = "", response_detail: str = "full") -> dict[str, Any]:
        return self._begin_response(self._begin_session(identifier, repair=True, queue_id=queue_id,
            response_detail=response_detail), response_detail)

    @staticmethod
    def _begin_response(result: dict[str, Any], detail: str) -> dict[str, Any]:
        if detail == "full" or result.get("blocked"):
            return result
        result = dict(result)
        for field in ("validation", "handoff"):
            if isinstance(result.get(field), dict):
                result[field] = evidence_summary(result[field])
        diagnostics = result.get("canvas_diagnostics", [])
        if diagnostics:
            result["canvas_diagnostic_count"] = len(diagnostics)
            result["canvas_diagnostics"] = [evidence_summary(row) for row in diagnostics[:3]]
        result["response_detail"] = "summary"
        return result

    @component_request
    def _begin_session(self, identifier: str, *, repair: bool, queue_id: str = "", handoff_ref: dict | None = None,
                       response_detail: str = "full", expected_binding: dict | None = None) -> dict[str, Any]:
        if response_detail not in {"summary", "full"}:
            raise EditorServiceError("response_detail must be summary or full")
        if queue_id:
            self.state.edit_queue(queue_id, self.conversation_id)
        active = self.state.active_session(self.conversation_id)
        same_target_retry = bool(active and active.get("state") in {"locked", "planned", "awaiting_approval"}
                                 and identifier in {active.get("ref_id"), active.get("design_id"), active.get("action_code")})
        if active and not same_target_retry and not (queue_id and active.get("queue_id") == queue_id):
            return {
                "blocked": True,
                "active_session_id": active["id"],
                "active_session_state": active["state"],
                "error_code": "existing_edit_workflow",
                **self._active_session_read(),
                "message": "当前对话已有编辑流程。先查看本地状态，再继续原流程或使用已有的取消入口。",
            }
        config, _, repository, compiler, runtime_validator = self._components()
        project_target = current_project(config.database)
        check_project(expected_binding, project_target)
        known_platform = {key: project_target[key] for key in ("app_id", "site_out_id") if project_target.get(key)}
        mismatched = [key for key, value in known_platform.items() if (expected_binding or {}).get(key, value) != value]
        if mismatched:
            raise TargetBindingError("预期页面不属于已选项目的应用或站点。", mismatched)
        application_id = known_platform.get("app_id") or (expected_binding or {}).get("app_id", "")
        if active:
            assert_session_database_scope(active, config.database)
        with stage("database.load_draft"):
            draft = repository.load_draft_by_identifier(identifier, **({"application_id": application_id} if application_id else {}))
        observed = draft_evidence(draft, project_target)
        if (draft.get("metadata") or {}).get("action_type") == "form":
            # Form ownership comes from inbiz_page.AppId. cpm_app_id belongs
            # to the separate cpm_apps business-module catalog.
            draft_app = str(observed.get("app_id") or "")
            if application_id and not draft_app:
                raise TargetBindingError("目标表单的页面应用归属未核实，不能用业务模块标识替代。", ("app_id",))
        else:
            draft_app = str(draft.get("cpm_app_id") or observed.get("app_id") or "")
        if application_id and draft_app and draft_app != application_id:
            raise TargetBindingError("目标草稿不属于已选项目的应用。", ("app_id",))
        verify_expected_target(expected_binding, observed, repository)
        handoff = None
        edit_context = None
        evidence_candidates = None
        if handoff_ref is not None:
            from .handoff_import import inspect_handoff, unavailable_handoff
            from .handoff_store import HandoffError
            try:
                handoff = inspect_handoff(handoff_ref, draft, config.database)
            except (HandoffError, OSError, ValueError, TypeError, KeyError) as exc:
                return unavailable_handoff(exc)
            if handoff["status"] not in {"matched", "diagnosis_only"}:
                return {"blocked": True, "session_created": False, "plan_created": False,
                        "write_executed": False, "handoff_status": handoff["status"], "handoff": handoff,
                        "next_step": handoff["next_step"]}
        elif not repair:
            from .handoff_import import discover_handoffs
            evidence_candidates = discover_handoffs(draft, config.database)
        occupied = self.state.target_session(str(draft["id"]), str(draft["ref_id"]))
        if occupied:
            if occupied.get("conversation_id") == self.conversation_id:
                return {**self._reuse_edit_session(occupied["id"], draft, compiler, repair=repair,
                                                 queue_id=queue_id, handoff=handoff,
                                                 evidence_candidates=evidence_candidates, response_detail=response_detail),
                        "evidence_binding": observed}
            same_scope = occupied.get("database_scope") in {"", None, project_target["database_scope"]}
            return {"blocked": True,
                    **({"active_session_id": occupied["id"]} if same_scope else {}),
                    "error_code": "target_owned_by_other_dialogue" if same_scope else "target_occupied_in_another_project",
                    "owner_workflow": {"label": occupied.get("owner_label") if same_scope else None,
                                       "state": occupied["state"], "opened_at": occupied.get("created_at"),
                                       "same_database": same_scope},
                    **self._active_session_read(),
                    **({"takeover": {"tool": "attach_edit_session", "requires_explicit_user_request": True,
                        "arguments": {"session_id": occupied["id"], "conversation_id": self.conversation_id,
                                      **({"queue_id": queue_id} if queue_id else {})}}} if same_scope else {}),
                    "message": "草稿已有独立流程，请查看现有流程状态。" if same_scope else "其他项目存在同标识的编辑流程，请在原项目处理。"}
        registry = compiler.describe_registry()
        supported = {str(item["key"]) for item in registry.get("elements") or [] if item.get("supported", True)}
        used = self._element_keys(draft["data_json"])
        unknown = sorted(used - supported)
        if unknown:
            raise EditorServiceError("Compiler coverage is incomplete for elementKey: " + ", ".join(unknown))
        compiler_design = self._compiler_design(draft)
        if handoff is not None and handoff["status"] == "matched":
            from .edit_context import build_edit_context
            # Build bounded target evidence before acquiring local occupancy.
            try:
                edit_context = build_edit_context(compiler_design, registry, handoff["targets"],
                    response_detail=response_detail, bounded=response_detail == "summary")
            except (ValueError, TypeError, KeyError) as exc:
                from .handoff_import import unavailable_handoff
                return unavailable_handoff(exc)
        validation = {} if repair else compiler.validate_design(compiler_design)
        try:
            runtime_artifacts = (runtime_validator.status() if str(draft.get("csharp_code") or "").strip()
                                 else runtime_validator.no_source_evidence())
        except Exception as exc:
            runtime_artifacts = {"available": False, "zero_backend_mode": True, "error": str(exc)}
        with stage("backup.create"):
            backup = BackupStore(integrity_key=approval_secret(config)).create(
                draft,
                {
                    "bridge_sha256": registry["bridge_sha256"],
                    "compiler_binding": compiler.compiler_binding(),
                    "registry_hash": registry.get("registry_hash"),
                    "rule_source_sha256": registry.get("rule_source_sha256"),
                    "frontend_version": registry.get("frontend_version"),
                    "elements": sorted(used),
                    "validation": validation.get("validation"),
                    "session_mode": "reference_repair" if repair else "edit",
                },
                runtime_artifacts,
            )
        report = None
        if repair:
            # Backup the original bytes before inspecting or projecting any binding.
            report = scan_references(compiler_design, registry)
            compiler.validate_design(inspection_projection(compiler_design, report))
        # Finish fallible readiness reads before acquiring local draft occupancy.
        status = self.editor_status(runtime_artifacts=runtime_artifacts)
        if not status.get("gates", {}).get("compiler", {}).get("ready"):
            raise EditorServiceError("Compiler readiness changed before session creation: "
                                     + json.dumps(status.get("gates", {}).get("compiler"), ensure_ascii=False))
        # editor_status just checked the source after backup/projection and database
        # work. Its binding is safe for adjacent consumers until the next IO.
        binding = {key: value for key, value in status["compiler"].items()
                   if key not in {"element_count", "supported_operations"}}
        check_project(project_target, current_project(config.database))
        draft["evidence_binding"] = observed
        session = self.state.create_session(
            draft,
            backup["backup_id"],
            binding["compiler_binding_sha256"],
            session_mode="reference_repair" if repair else "edit",
            conversation_id=self.conversation_id,
            queue_id=queue_id,
            database_scope=environment_scope(config.database),
        )
        if edit_context is not None and response_detail == "summary":
            edit_context = self._sign_context_guards(edit_context, session, config)
            edit_context = self._page_handoff_context(edit_context, session, handoff["targets"], config)
        return {
            "session_id": session["id"],
            "queue_id": queue_id or None,
            "session_marker": session["id"],
            "conversation_id": self.conversation_id,
            "owner_revision": session.get("owner_revision", 0),
            "ref_id": session["ref_id"],
            "design_id": session["design_id"],
            "action_code": session["action_code"],
            "action_name": session["action_name"],
            "action_context": action_context(draft),
            "evidence_binding": observed,
            "backup_id": backup["backup_id"],
            "backup_manifest": backup["files"],
            "baseline_content_hash": draft["content_hash"],
            "compiler_hash": binding["compiler_binding_sha256"],
            "compiler_binding": binding,
            "element_keys": sorted(used),
            "validation": validation.get("validation"),
            "planning_ready": status["planning_ready"],
            "canvas_diagnostics": validation.get("canvas_diagnostics", []),
            "write_ready": status["write_ready"],
            "production_ready": status["production_ready"],
            "failed_gates": {name: gate for name, gate in status["gates"].items() if not gate.get("ready")},
            "session_mode": session.get("session_mode", "edit"),
            **({"handoff": handoff} if handoff is not None else {}),
            **({"edit_context": {**edit_context,
                "session_id": session["id"], "backup_id": backup["backup_id"],
                "baseline_content_hash": draft["content_hash"], "compiler_binding": binding,
                "write_executed": False}} if edit_context is not None else {}),
            **({"evidence_candidates": evidence_candidates} if evidence_candidates is not None else {}),
            "supported_operations": registry.get("supported_operations") or [],
            "native_capabilities": status.get("native_capabilities") or {},
            "planning_limits": planning_limits(),
            "source_repositories": status.get("source_repositories") or {},
            "readiness_snapshot": {key: status[key] for key in
                ("planning_ready", "write_ready", "production_ready", "gates") if key in status},
            **({"reference_summary": report["summary"], "original_canvas_validated": False,
                "structure_validated": True, "candidate_validation_required": True} if report is not None else {}),
        }

    def _reuse_edit_session(self, session_id, draft, compiler, *, repair, queue_id, handoff,
                            evidence_candidates=None, response_detail="full"):
        """A retry resumes the owned flow; it never grants or transfers approval."""
        session = self._owned_session(session_id)
        failure = {"blocked": True, "session_reused": False, "session_created": False,
                   "active_session_id": session_id, "write_executed": False,
                   "handling_options": self._handling_options(session)}
        if (session["state"] not in {"locked", "planned", "awaiting_approval"}
                or session.get("queue_id", "") != queue_id
                or session.get("session_mode", "edit") != ("reference_repair" if repair else "edit")
                or str(draft["id"]) != session["design_id"] or str(draft["ref_id"]) != session["ref_id"]):
            return {**failure, "reason_code": "session_retry_mismatch",
                    "message": "现有流程的目标、模式、队列或状态与本次请求不同，请检查现有会话后继续。"}
        _, _, repository, _, _ = self._components()
        _, _, comparison = self._baseline_snapshot(session, repository, require=False)
        if comparison["status"] != "match":
            return {**failure, "reason_code": "session_baseline_changed",
                    "baseline_comparison": comparison,
                    "message": "草稿或关系已变化，现有流程需要核对结果；未创建新会话或继承审批。"}
        if handoff is not None and handoff["status"] == "matched":
            registry, binding = compiler.registry_and_binding()
        else:
            binding = compiler.compiler_binding()
        if binding["compiler_binding_sha256"] != session["compiler_hash"]:
            return {**failure, "reason_code": "session_compiler_changed",
                    "message": "现有流程的编译器绑定已变化，请先处理旧流程，再建立新基线。"}
        next_tool = ("get_write_status" if session["state"] == "awaiting_approval" else
                     "plan_reference_repairs" if repair else "plan_canvas_patch")
        result = {"session_id": session_id, "session_marker": session_id, "session_reused": True,
                  "session_created": False, "conversation_id": self.conversation_id,
                  "owner_revision": session.get("owner_revision", 0), "state": session["state"],
                  "queue_id": queue_id or None, "session_mode": session.get("session_mode", "edit"),
                  "ref_id": session["ref_id"], "design_id": session["design_id"],
                  "action_code": session["action_code"], "action_name": session["action_name"],
                  "backup_id": session["backup_id"], "baseline_content_hash": draft["content_hash"],
                  "compiler_binding": binding, "compiler_hash": session["compiler_hash"],
                  "plan_id": session.get("plan_id"), "transaction_id": session.get("transaction_id"),
                  "next_tool": next_tool, "write_executed": False, "approval_granted": False}
        if evidence_candidates is not None:
            result["evidence_candidates"] = evidence_candidates
        if handoff is not None:
            result["handoff"] = handoff
        if handoff is not None and handoff["status"] == "matched":
            from .edit_context import build_edit_context
            context = build_edit_context(self._compiler_design(session["baseline"]), registry, handoff["targets"],
                                         response_detail=response_detail, bounded=response_detail == "summary")
            if response_detail == "summary":
                config = self._components()[0]
                context = self._sign_context_guards(context, session, config)
                context = self._page_handoff_context(context, session, handoff["targets"], config)
            result.update(handoff=handoff, edit_context=context)
        latest = self._owned_session(session_id, include_baseline=False)
        if (latest.get("owner_revision", 0) != session.get("owner_revision", 0)
                or latest["state"] != session["state"] or latest.get("plan_id") != session.get("plan_id")
                or latest.get("transaction_id") != session.get("transaction_id")):
            return {**failure, "reason_code": "session_changed_during_retry",
                    "message": "会话在核对期间变化，请读取当前状态后继续。"}
        return result

    def inspect_component_contract(self, component_type: str) -> dict[str, Any]:
        """Read compiled event signatures; this does not verify a page instance."""
        if not isinstance(component_type, str) or not component_type.strip():
            raise EditorServiceError("component_type is required")
        _, _, _, compiler, _ = self._components()
        return compiler.describe_component_contract(component_type)

    @component_request
    def find_edit_nodes(self, session_id: str, *, kind: str = "nodes", query: str = "", group_key: str = "",
                        element_key: str = "", offset: int = 0, limit: int = 30, cursor: str = "") -> dict[str, Any]:
        from .node_discovery import (MAX_DISCOVERY_BYTES, bound_discovery, discovery_cursor_offset,
                                     discovery_cursor_value, find_baseline_nodes)
        state_only = self._owned_session(session_id, include_baseline=False, check_database=False)
        if state_only["state"] not in {"locked", "planned", "awaiting_approval"}:
            state = self.inspect_edit_workflow(session=state_only)
            raise self._evidence_error("session_not_active", "Node discovery requires an active edit session", state)
        if group_key == "*":
            raise self._evidence_error("exact_group_required", "请指定真实分组键，或省略 group_key 查询所有分组。")
        if cursor and offset:
            raise self._evidence_error("invalid_node_discovery", "续页请只传 cursor，保持原有筛选条件。")
        session = self._owned_session(session_id)
        config, _, repository, compiler, _ = self._components()
        current, current_relations, comparison = self._baseline_snapshot(session, repository)
        registry, binding = compiler.registry_and_binding()
        self._require_compiler_binding(session, binding, "Frontend compiler binding changed; node discovery is stale")
        request = {"session_id": session_id, "conversation_id": self.conversation_id,
                   "kind": kind, "query": query, "group_key": group_key, "element_key": element_key, "limit": limit}
        context = {"session_id": session_id, "owner_revision": session.get("owner_revision", 0),
                   "baseline_content_hash": session["baseline"]["content_hash"],
                   "relation_sha256": relation_snapshot_hash(current_relations), "compiler_hash": session["compiler_hash"]}
        cursor_scope = {"context": context, "request": request}
        secret = approval_secret(config) if cursor else None
        if cursor:
            offset = discovery_cursor_offset(secret, cursor_scope, cursor)
        design = self._compiler_design(session["baseline"])
        if kind == "child_call_templates":
            from .native_capabilities import child_call_templates
            result = child_call_templates(design, registry, query=query, group_key=group_key,
                                          element_key=element_key, offset=offset, limit=limit)
        else:
            result = find_baseline_nodes(design, registry, kind=kind, query=query, group_key=group_key,
                                         element_key=element_key, offset=offset, limit=limit, page_transport=False)
        latest = self._owned_session(session_id, include_baseline=False)
        if latest.get("owner_revision", 0) != session.get("owner_revision", 0) or latest["state"] not in {"locked", "planned", "awaiting_approval"}:
            raise EditorServiceError("Session ownership changed while discovering nodes")

        def wrap(page):
            nonlocal secret
            continuation = page["next_offset"]
            if continuation is not None:
                secret = secret or approval_secret(config)
                next_cursor = discovery_cursor_value(secret, cursor_scope, continuation)
            else:
                next_cursor = None
            return {**page, "session_id": session_id, "backup_id": session["backup_id"],
                    "design_id": session["design_id"], "baseline_content_hash": context["baseline_content_hash"],
                    "compiler_binding": binding, "write_executed": False, "context_binding": context,
                    "next_cursor": next_cursor,
                    "next_read": {"tool": "find_edit_nodes", "arguments": {**request, "cursor": next_cursor}}
                        if next_cursor else None}

        return bound_discovery(result, byte_budget=MAX_DISCOVERY_BYTES - 1024, wrap=wrap)

    def _sign_context_guards(self, context: dict[str, Any], session: dict[str, Any], config) -> dict[str, Any]:
        from .edit_guards import create_guard_ref, parameter_value
        design = self._compiler_design(session["baseline"])
        secret = approval_secret(config)
        for node in context["nodes"]:
            for row in node["edit_options"]["parameter_operations"]:
                operation = row["template"]
                value = parameter_value(design, node["group_key"], node["node_key"], operation["path"], operation.get("item_key"))
                operation["guard_ref"] = create_guard_ref(session, self.conversation_id, operation, value, secret)
                row.pop("expected_old_value_ref", None)
                row["required_inputs"] = ["value"]
            for descriptor in node.get("parameters", []):
                descriptor["read_value"]["arguments"]["session_id"] = session["id"]
                descriptor["read_value"]["arguments"]["conversation_id"] = self.conversation_id
            if "full_context" in node:
                node["full_context"]["arguments"]["session_id"] = session["id"]
                node["full_context"]["arguments"]["conversation_id"] = self.conversation_id
        context["context_binding"] = {"session_id": session["id"], "owner_revision": session.get("owner_revision", 0),
            "baseline_content_hash": session["baseline"]["content_hash"],
            "relation_sha256": relation_snapshot_hash(session["baseline"].get("relations") or []),
            "compiler_hash": session["compiler_hash"]}
        return context

    def _page_handoff_context(self, context, session, targets, config):
        from .edit_context import bound_context_page, context_page_cursor, EditContextError
        request = {"targets": targets, "parameter_paths": None, "response_detail": "summary",
                   "operation_cursor": 0, "include_context": None, "include_visible_variables": False,
                   "variable_offset": 0}
        binding = {**context["context_binding"], "conversation_id": self.conversation_id, "request_sha256": sha256_json(request)}
        secret = approval_secret(config)
        arguments = {"session_id": session["id"], "conversation_id": self.conversation_id}
        try:
            page = bound_context_page(context, (0, 0, 0),
                lambda value: context_page_cursor("", binding, secret, position=value), arguments)
        except EditContextError:
            page = {"read_only": True, "nodes": [], "context_binding": context["context_binding"],
                    "context_page": {"complete": False, "next_read": {"tool": "inspect_edit_context", "arguments": arguments}}}
        next_read = page["context_page"]["next_read"]
        if next_read:
            next_read["arguments"].update(targets=targets, response_detail="summary")
            next_read.pop("reuse_request_arguments", None)
        return page

    @component_request
    def inspect_edit_context(self, session_id: str, targets: list[dict[str, str]], *, operation_cursor: int = 0,
                             include_context: bool | None = None, response_detail: str = "full",
                             parameter_paths: list[str] | None = None, include_visible_variables: bool = False,
                             variable_offset: int = 0, page_cursor: str = "") -> dict[str, Any]:
        from .edit_context import EditContextError, bound_context_page, build_edit_context, context_page_cursor
        state_only = self._owned_session(session_id, include_baseline=False, check_database=False)
        if state_only["state"] not in {"locked", "planned", "awaiting_approval"}:
            raise self._evidence_error("session_not_active", "Target inspection requires an active edit session",
                                       self.inspect_edit_workflow(session=state_only))
        if isinstance(targets, list) and any(isinstance(target, dict) and (
                target.get("group_key") == "*" or target.get("node_key") == "*") for target in targets):
            raise self._evidence_error("exact_node_required", "请从节点发现结果选择分组和节点键。", {
                "next_read": {"tool": "find_edit_nodes", "arguments": {
                    "session_id": session_id, "conversation_id": self.conversation_id}}})
        session = self._owned_session(session_id)
        config, _, repository, compiler, _ = self._components()
        current, current_relations, comparison = self._baseline_snapshot(session, repository)
        registry, binding = compiler.registry_and_binding()
        self._require_compiler_binding(session, binding, "Frontend compiler binding changed; target contracts are stale")
        context_binding = {"session_id": session_id, "owner_revision": session.get("owner_revision", 0),
            "baseline_content_hash": session["baseline"]["content_hash"],
            "relation_sha256": relation_snapshot_hash(current_relations), "compiler_hash": session["compiler_hash"]}
        request = {"targets": targets, "parameter_paths": parameter_paths, "response_detail": response_detail,
                   "operation_cursor": operation_cursor, "include_context": include_context,
                   "include_visible_variables": include_visible_variables, "variable_offset": variable_offset}
        bounded = include_context is None and (response_detail == "summary" or parameter_paths is not None
            or any(isinstance(target, dict) and "parameter_paths" in target for target in targets))
        if page_cursor and not bounded:
            raise EditContextError("page_cursor requires summary or focused full context",
                                   reason_code="stale_edit_context_cursor")
        cursor_binding = {**context_binding, "conversation_id": self.conversation_id, "request_sha256": sha256_json(request)}
        secret = approval_secret(config) if bounded else None
        position = context_page_cursor(page_cursor, cursor_binding, secret) or (operation_cursor, 0, 0)
        result = build_edit_context(self._compiler_design(session["baseline"]), registry, targets,
                                    operation_cursor=position[0], include_context=include_context,
                                    response_detail=response_detail, parameter_paths=parameter_paths,
                                    include_visible_variables=include_visible_variables, variable_offset=variable_offset,
                                    bounded=bounded)
        if result["context_detail"] == "summary":
            result = self._sign_context_guards(result, session, config)
        # Ownership may change while native source checks are running.
        latest = self._owned_session(session_id, include_baseline=False)
        if latest.get("owner_revision", 0) != session.get("owner_revision", 0):
            raise EditorServiceError("Session ownership changed while reading the edit context")
        response = {**result, "session_id": session_id, "backup_id": session["backup_id"],
                "design_id": session["design_id"], "baseline_content_hash": session["baseline"]["content_hash"],
                "compiler_binding": binding, "write_executed": False}
        response["context_binding"] = context_binding
        if bounded:
            return bound_context_page(response, position,
                lambda value: context_page_cursor("", cursor_binding, secret, position=value),
                {"session_id": session_id, "conversation_id": self.conversation_id})
        if len(json.dumps(response, ensure_ascii=False).encode("utf-8")) > 1024 * 1024:
            error = EditorServiceError("Edit context exceeds 1 MiB; request fewer target nodes or include_context=false")
            error.details = {"phase": "edit_context", "reason_code": "edit_context_response_limit",
                             "max_output_bytes": 1024 * 1024,
                             "next_step": "Request fewer targets or include_context=false; no parameter or guard was truncated."}
            raise error
        return response

    @component_request
    def read_edit_value(self, session_id: str, group_key: str, node_key: str, path: str, *,
                        item_key: dict[str, Any] | None = None, offset: int = 0,
                        max_output_bytes: int = 16384) -> dict[str, Any]:
        from .edit_guards import create_guard_ref, parameter_value
        from .value_transport import value_page
        if type(max_output_bytes) is not int or not 4096 <= max_output_bytes <= 65536:
            raise EditorServiceError("max_output_bytes must be between 4096 and 65536")
        if group_key == "*" or node_key == "*":
            raise self._evidence_error("exact_node_required", "参数读取需要精确分组键和节点键。", {
                "next_read": {"tool": "find_edit_nodes", "arguments": {
                    "session_id": session_id, "conversation_id": self.conversation_id}}})
        if path.startswith(("/paramsValue/inputParams/", "/paramsValue/outputParams/")):
            self._owned_session(session_id, include_baseline=False, check_database=False)
            corrected = path.removeprefix("/paramsValue")
            raise self._evidence_error("parameter_path_requires_relative_root", "Write 参数路径从 /inputParams 或 /outputParams 开始。", {
                "next_read": {"tool": "read_edit_value", "arguments": {
                    "session_id": session_id, "conversation_id": self.conversation_id, "group_key": group_key,
                    "node_key": node_key, "path": corrected, "item_key": item_key,
                    "offset": offset, "max_output_bytes": max_output_bytes}}})
        # The inspection performs the complete native canvas validation and all
        # ownership, live draft, relation and compiler checks on every page.
        context = self.inspect_edit_context(session_id, [{"group_key": group_key, "node_key": node_key}],
            response_detail="summary", parameter_paths=[path])
        session = self._owned_session(session_id)
        if session.get("owner_revision", 0) != context["context_binding"]["owner_revision"]:
            raise EditorServiceError("Session ownership changed while reading a value")
        node = context["nodes"][0]
        value = parameter_value(self._compiler_design(session["baseline"]), group_key, node_key, path, item_key)
        operation = {"operation": "set_array_item" if item_key is not None else "set_parameter",
            "action_group_key": group_key, "target_node_key": node_key, "expected_element_key": node["element_key"],
            "path": path, **({"item_key": item_key} if item_key is not None else {})}
        metadata = {"session_id": session_id, "group_key": group_key, "node_key": node_key, "path": path,
            "item_key": item_key, "context_binding": context["context_binding"],
            "guard_ref": create_guard_ref(session, self.conversation_id, operation, value, approval_secret(self._components()[0])),
            "read_only": True, "write_executed": False}
        overhead = len(json.dumps(metadata, ensure_ascii=False).encode("utf-8")) + 1024
        if max_output_bytes - overhead < 1024:
            raise EditorServiceError("Byte budget is too small for this target's exact binding; request a larger max_output_bytes")
        page = value_page(value, offset=offset, max_output_bytes=max_output_bytes - overhead)
        latest = self._owned_session(session_id, include_baseline=False)
        if (latest.get("owner_revision", 0) != session.get("owner_revision", 0)
                or latest["state"] not in {"locked", "planned", "awaiting_approval"}):
            raise EditorServiceError("Session ownership or active state changed while reading a value")
        result = {**metadata, **page, "max_output_bytes": max_output_bytes}
        if not page.get("complete"):
            from .evidence_guidance import guidance
            result.update(guidance("value_incomplete", "complete_old_value",
                next_read={"tool": "read_edit_value", "arguments": {
                    "session_id": session_id, "conversation_id": self.conversation_id,
                    "group_key": group_key, "node_key": node_key, "path": path,
                    "item_key": item_key, "offset": page.get("next_offset"),
                    "max_output_bytes": max_output_bytes}} if page.get("next_offset") is not None else None,
                can_continue=("signed_guard_reference",), stop_reason="required_value_fragment_unread"
                if page.get("next_offset") is not None else "verify_fragment_assembly"))
        return result

    def read_plan_review(self, plan_id: str, *, section="summary", offset=0, limit=10, item_id="", detail="full",
                         field_path="", value_offset=0, max_output_bytes=16384):
        plan = self.state.get_plan(plan_id)
        session = self._owned_session(plan["session_id"])
        artifact = load_artifact(plan["artifact_path"])
        self._validate_plan_review(plan, session, artifact)
        report = artifact["business_review"]
        if section == "operations":
            from .plan_revision import operation_page
            if artifact.get("planning_protocol") != "composable_v1":
                raise EditorServiceError("旧计划没有完整操作记录，请用原入口重新规划。")
            if item_id:
                raise EditorServiceError("操作记录按 offset/index 定位，不使用 item_id。")
            page = operation_page(artifact["operations"], plan_id, offset=offset, limit=limit, detail=detail,
                                  field_path=field_path or None, value_offset=value_offset,
                                  max_output_bytes=max_output_bytes, conversation_id=self.conversation_id)
        else:
            page = review_page(report, section, offset, limit, item_id, detail=detail, field_path=field_path,
                               value_offset=value_offset, max_output_bytes=max_output_bytes,
                               plan_id=plan_id, conversation_id=self.conversation_id)
        latest = self._owned_session(session["id"], include_baseline=False)
        if latest.get("owner_revision", 0) != session.get("owner_revision", 0):
            raise EditorServiceError("Session ownership changed while reading the plan report")
        return {"plan_id": plan_id, "report_sha256": report["review_sha256"], "read_only": True,
                "current_plan": latest.get("plan_id") == plan_id,
                **page, "write_executed": False}

    def plan_canvas_patch(
        self, session_id: str, operations: list[dict[str, Any]], review_spec: dict[str, Any] | None = None,
        *, response_detail: str = "full", generation_mode: str = "full", append_to_plan_id: str = "",
        expected_binding: dict | None = None, multilingual_entries: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        session = self._owned_session(session_id)
        if session.get("session_mode", "edit") != "edit":
            raise EditorServiceError("Reference repair sessions require plan_reference_repairs")
        if expected_binding is not None:
            config, _, repository, _, _ = self._components()
            project_target = current_project(config.database)
            check_project(expected_binding, project_target)
            verify_expected_target(expected_binding, draft_evidence(session["baseline"], project_target), repository)
        return self._plan_patch(session_id, operations, review_spec=review_spec, response_detail=response_detail,
                                generation_mode=generation_mode, append_to_plan_id=append_to_plan_id,
                                multilingual_entries=multilingual_entries)

    def inspect_reference_repairs(self, session_id: str, *, offset: int = 0, limit: int = 30) -> dict[str, Any]:
        if offset < 0 or not 1 <= limit <= 100:
            raise EditorServiceError("Use offset >= 0 and limit between 1 and 100")
        _, report, _ = self._reference_report(session_id)
        return {"session_id": session_id, "summary": report["summary"],
                "issues": report["issues"][offset:offset + limit], "offset": offset,
                "next_offset": offset + limit if offset + limit < len(report["issues"]) else None,
                "write_executed": False}

    def revise_canvas_plan(self, plan_id: str, *, replacements=None, review_spec=None,
                           response_detail="summary", review_spec_update=None, multilingual_entries=None) -> dict[str, Any]:
        from .plan_revision import revise_operations
        plan = self.state.get_plan(plan_id)
        session = self._owned_session(plan["session_id"])
        if (session.get("plan_id") != plan_id or session["state"] not in {"locked", "planned"}
                or session.get("session_mode", "edit") != "edit" or plan.get("status") not in {"ready", "blocked"}):
            raise EditorServiceError("只能修订当前对话中尚未审批的最新画布计划。")
        artifact = load_artifact(plan["artifact_path"])
        self._validate_plan_review(plan, session, artifact)
        if artifact.get("planning_protocol") != "composable_v1":
            raise EditorServiceError("旧计划没有完整操作记录，请用原入口重新规划。")
        if review_spec_update is not None:
            if review_spec is not None:
                raise EditorServiceError("review_spec 与 review_spec_update 只能提供一个。")
            from .plan_revision import revise_review_spec
            checkpoint = self.state.review_spec_checkpoint(session["id"], conversation_id=self.conversation_id,
                                                           owner_revision=session.get("owner_revision", 0))
            base_spec = checkpoint["spec"] if checkpoint else requirements_spec(artifact["business_review"])
            review_spec = revise_review_spec(base_spec, review_spec_update)
        operations = revise_operations(artifact["operations"], replacements)
        return self._plan_patch(session["id"], operations, review_spec=review_spec, response_detail=response_detail,
                                generation_mode=artifact.get("generation_mode", "full"), revised_from_plan_id=plan_id,
                                multilingual_entries=multilingual_entries)

    def _reference_report(self, session_id: str):
        session = self._owned_session(session_id)
        if session.get("session_mode") != "reference_repair" or session["state"] not in {"locked", "planned"}:
            raise EditorServiceError("A locked or planned reference repair session is required")
        _, _, repository, compiler, _ = self._components()
        self._baseline_snapshot(session, repository)
        registry, binding = compiler.registry_and_binding()
        self._require_compiler_binding(session, binding, "Frontend compiler binding changed after the repair session began")
        design = self._compiler_design(session["baseline"])
        return design, scan_references(design, registry), compiler

    @component_request
    def plan_reference_repairs(
        self, session_id: str, choices: list[dict[str, str]] | None = None,
        review_spec: dict[str, Any] | None = None, *, response_detail: str = "full",
    ) -> dict[str, Any]:
        design, report, _ = self._reference_report(session_id)
        repaired = build_repair(design, report, [] if choices is None else choices)
        if repaired["blocked"]:
            return {"session_id": session_id, "blocked": True, "summary": report["summary"],
                    "unresolved": repaired["unresolved"], "plan_created": False, "write_executed": False}
        return self._plan_patch(session_id, repaired["operations"], repaired=repaired, review_spec=review_spec,
                                response_detail=response_detail)

    def _resolve_review_spec(self, session: dict[str, Any], supplied: dict[str, Any] | None, *, operations=()) -> tuple[dict[str, Any], str]:
        previous = None
        checkpoint = self.state.review_spec_checkpoint(session["id"], conversation_id=self.conversation_id,
                                                       owner_revision=session.get("owner_revision", 0))
        if checkpoint is not None:
            previous = checkpoint["spec"]
        elif session.get("plan_id"):
            old_plan = self.state.get_plan(session["plan_id"])
            try:
                old_artifact = load_artifact(old_plan["artifact_path"])
            except (OSError, ValueError) as exc:
                error = EditorServiceError("旧计划没有独立要求记录且候选文件不可读；请确认取消旧计划后，以完整修改范围和场景建立新会话。")
                error.details = {"phase": "review_requirements", "reason_code": "legacy_review_spec_unavailable",
                                 "session_id": session["id"], "plan_id": session["plan_id"],
                                 "next_step": "inspect_session_cancellation; confirmed cancel; begin_edit_session with original complete scope"}
                raise error from exc
            if old_artifact.get("business_review") is not None:
                self._validate_plan_review(old_plan, session, old_artifact)
                previous = requirements_spec(old_artifact["business_review"])
            elif old_plan.get("new_hash") != sha256_json(old_artifact.get("hashes")):
                raise EditorServiceError("已有计划的业务验收证据被移除或损坏，不能清空预期后重试。")
        if supplied is None and previous is not None:
            if "scope_policy" not in previous:
                raise EditorServiceError("旧计划未声明修改范围策略，请提交新的验收规则后重新规划。")
            spec = previous
        else:
            spec = normalize_review_spec(supplied)
        if previous is not None and sha256_json(spec) != sha256_json(previous):
            if spec.get("revision") == previous.get("revision"):
                raise EditorServiceError("修改验收规则或场景时必须提供新的 revision。")
            old_rules = {item["id"]: {field: item.get(field) for field in ("text", "targets", "critical")} for item in previous.get("requirements", [])}
            new_rules = {item["id"]: {field: item.get(field) for field in ("text", "targets", "critical")} for item in spec.get("requirements", [])}
            old_cases = {item["id"]: item for item in previous["scenarios"]["cases"]}
            new_cases = {item["id"]: item for item in spec["scenarios"]["cases"]}
            changed_existing_cases = any(
                case_id not in new_cases or any(
                    sha256_json(old_case.get(field)) != sha256_json(new_cases[case_id].get(field))
                    for field in ("environment", "steps", "expect", "requirement_ids")
                ) for case_id, old_case in old_cases.items()
            )
            old_assertions = {item["id"]: item for item in previous.get("canvas_assertions", [])}
            new_assertions = {item["id"]: item for item in spec.get("canvas_assertions", [])}
            changed_existing_assertions = any(
                assertion_id not in new_assertions or sha256_json(assertion) != sha256_json(new_assertions[assertion_id])
                for assertion_id, assertion in old_assertions.items()
            )
            old_critical = {item["id"]: item for item in previous.get("critical_checks", [])}
            new_critical = {item["id"]: item for item in spec.get("critical_checks", [])}
            changed_existing_assertions |= any(new_critical.get(key) != check for key, check in old_critical.items())
            new_write_scopes = {item["id"]: item for item in spec.get("write_scope_checks", [])}
            changed_existing_assertions |= any(canonical_json(new_write_scopes.get(item["id"])) != canonical_json(item)
                                               for item in previous.get("write_scope_checks", []))
            old_comments = {item["id"]: item for item in previous.get("comment_blocks", [])}
            new_comments = {item["id"]: item for item in spec.get("comment_blocks", [])}
            changed_existing_comments = any(new_comments.get(key) != value for key, value in old_comments.items())
            changed_scope_policy = spec.get("scope_policy") != previous.get("scope_policy", "manual_review")
            locator_correction = (old_rules != new_rules and only_invalid_locator_corrections(
                previous, spec, self._compiler_design(session["baseline"]), operations))
            if ((old_rules != new_rules and not locator_correction) or changed_existing_cases
                    or changed_existing_assertions or changed_existing_comments or changed_scope_policy):
                old_sources = {str(item.get("source_text") or "").strip() for item in previous.get("requirements", [])}
                new_sources = {str(item.get("source_text") or "").strip() for item in spec.get("requirements", [])}
                change_source = str(spec.get("change_source_text") or "").strip()
                previous_change_source = str(previous.get("change_source_text") or "").strip()
                if not (change_source and change_source != previous_change_source) and not (new_sources - old_sources - {""}):
                    raise EditorServiceError("修改或移除业务预期、已有场景、画布断言或注释要求时必须附新的用户依据 source_text 或 change_source_text。")
        checkpoint_sha = self.state.save_review_spec_checkpoint(session["id"], spec,
            expected_sha256=checkpoint["sha256"] if checkpoint else None,
            conversation_id=self.conversation_id, owner_revision=session.get("owner_revision", 0))
        return spec, checkpoint_sha

    @staticmethod
    def _validate_plan_review(plan: dict[str, Any], session: dict[str, Any], artifact: dict[str, Any]) -> None:
        if not isinstance(artifact.get("business_review"), dict):
            raise EditorServiceError("此计划缺少业务验收证据，请重新生成计划。")
        if plan.get("new_hash") != plan_binding_hash(artifact):
            raise EditorServiceError("计划或业务验收报告已变化，请重新生成计划。")
        if "candidate_evidence_hash" in artifact:
            from .planning_reuse import candidate_evidence_hash
            if artifact["candidate_evidence_hash"] != candidate_evidence_hash(artifact):
                raise EditorServiceError("候选生成或编译证据已变化，请重新生成计划。")
        if artifact.get("base_content_hash") != session["baseline"]["content_hash"] or plan.get("base_hash") != artifact.get("base_content_hash"):
            raise EditorServiceError("业务验收的修改前版本与会话备份不一致。")
        if "action_context" in artifact and artifact["action_context"] != action_context(session["baseline"]):
            raise EditorServiceError("计划的表单或动作归属与会话备份不一致，请重新生成计划。")
        if "multilingual_entries" in artifact:
            try:
                entries = normalize_multilingual_entries(artifact["multilingual_entries"])
                validate_multilingual_bindings(entries, session["baseline"].get("data"),
                                               (artifact.get("desired") or {}).get("data"))
            except (TypeError, ValueError) as exc:
                raise EditorServiceError("计划中的多语言词条与画布绑定不一致，请重新生成计划。") from exc
        coverage = artifact["business_review"].get("scenarios", {}).get("execution_mapping")
        if coverage is not None and coverage != (artifact.get("event_binding_validation") or {}).get("execution_coverage"):
            raise EditorServiceError("节点执行覆盖与独立原生复核不一致，请重新生成计划。")
        validate_business_review(
            artifact["business_review"], baseline_design=session["baseline"],
            candidate_design=artifact.get("desired"), compiler_binding=artifact.get("compiler_binding"),
        )
        if "target_bindings" in artifact["business_review"]:
            if native_alias_bindings(artifact.get("diff", [])) != artifact["business_review"]["target_bindings"]:
                raise EditorServiceError("业务审查的目标身份与原生生成记录不一致。")

    @component_request
    def _plan_patch(
        self, session_id: str, operations: list[dict[str, Any]], *, repaired=None,
        review_spec: dict[str, Any] | None = None, response_detail: str = "full", generation_mode: str = "full",
        append_to_plan_id: str = "", revised_from_plan_id: str = "",
        multilingual_entries: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        if response_detail not in {"summary", "full"}:
            raise EditorServiceError("response_detail must be summary or full")
        if generation_mode not in ("full", "incremental", "auto"):
            raise EditorServiceError("generation_mode must be full, incremental, or auto")
        if type(append_to_plan_id) is not str:
            raise EditorServiceError("append_to_plan_id must be a plan id")
        config, _, repository, compiler, runtime_validator = self._components()
        session = self._owned_session(session_id)
        if session["state"] not in {"locked", "planned"}:
            raise StateError(f"Session state {session['state']!r} cannot be planned")
        if revised_from_plan_id and session.get("plan_id") != revised_from_plan_id:
            raise EditorServiceError("原计划已被替换，请读取当前 plan_id 后再修订。")
        current, current_relations, comparison = self._baseline_snapshot(session, repository)
        added_operation_count = len(operations) if type(operations) is list else 0
        prior_artifact = None
        if append_to_plan_id:
            if repaired is not None or session.get("plan_id") != append_to_plan_id:
                raise EditorServiceError("只能向当前会话的最新画布计划追加操作，请读取当前 plan_id 后重试。")
            prior_plan = self.state.get_plan(append_to_plan_id)
            prior_artifact = load_artifact(prior_plan["artifact_path"])
            self._validate_plan_review(prior_plan, session, prior_artifact)
            if prior_artifact.get("planning_protocol") != "composable_v1":
                raise EditorServiceError("旧计划未绑定完整操作清单，请先用新版重新规划后追加。")
            if type(operations) is not list or not operations:
                raise EditorServiceError("追加批次必须包含操作。")
            operations = prior_artifact["operations"] + operations
        elif session.get("plan_id"):
            prior_plan = self.state.get_plan(session["plan_id"])
            if prior_plan.get("status") in {"ready", "blocked"}:
                prior_artifact = load_artifact(prior_plan["artifact_path"])
                self._validate_plan_review(prior_plan, session, prior_artifact)
        if multilingual_entries is None and prior_artifact is not None:
            multilingual_entries = prior_artifact.get("multilingual_entries")
        elif multilingual_entries is not None and prior_artifact is not None:
            prior_entries = normalize_multilingual_entries(prior_artifact.get("multilingual_entries"))
            requested_entries = normalize_multilingual_entries(multilingual_entries)
            requested_keys = {entry["key"] for entry in requested_entries}
            if not {entry["key"] for entry in prior_entries}.issubset(requested_keys):
                raise EditorServiceError("当前未审批计划中的多语言新词条必须继续保留；请在完整词条列表中修订翻译。")
            multilingual_entries = requested_entries
        else:
            multilingual_entries = normalize_multilingual_entries(multilingual_entries)
        multilingual_entries = normalize_multilingual_entries(multilingual_entries)
        guarded = type(operations) is list and any(type(op) is dict and "guard_ref" in op for op in operations)
        if guarded:
            from .edit_guards import expand_guard_operations
            registry, binding = compiler.registry_and_binding()
            self._require_compiler_binding(session, binding, "Frontend compiler source or bridge changed after the edit session began")
            operations = expand_guard_operations(session, self.conversation_id, self._compiler_design(session["baseline"]),
                                                  operations, approval_secret(config))
        if repaired is None:
            CompilerBridge.preflight_operations(self._compiler_design(session["baseline"]), operations)
        spec, checkpoint_sha = self._resolve_review_spec(session, review_spec, operations=operations)
        if repaired is None and type(operations) is list and operations and CompilerBridge.guarded_no_changes(
                self._compiler_design(session["baseline"]), operations):
            return self._no_changes_response(session)
        if repaired is None:
            scope_issues = explicit_parameter_scope_issues(spec, operations)
            if scope_issues:
                raise CompilerError("直接参数修改超出已声明范围，尚未调用原生编译器。", details={
                    "phase": "operations.preflight", "reason_code": "operation_scope_mismatch",
                    "issues": scope_issues[:8], "issue_count": len(scope_issues), "refresh_scope": "submitted_operations"})
        if not guarded:
            registry, binding = compiler.registry_and_binding()
        self._require_compiler_binding(session, binding, "Frontend compiler source or bridge changed after the edit session began")
        generation_baseline = {
            "baseline_design": self._compiler_design(session["baseline"]),
            "baseline_artifacts": self._baseline_codegen_artifacts(session["baseline"]),
        }
        from .planning_reuse import candidate_evidence_hash, reuse_planned_candidate
        with stage("planning.reuse_candidate"):
            reused_candidate = reuse_planned_candidate(self, session, current, compiler, runtime_validator,
                operations, generation_mode, repaired, actual_binding=binding)
        result = reused_candidate["result"] if reused_candidate else (
            compiler.compile_reference_repair(repaired, **generation_baseline) if repaired is not None else
            compiler.compile_patch(generation_baseline["baseline_design"], operations,
                                   baseline_artifacts=generation_baseline["baseline_artifacts"], generation_mode=generation_mode))
        if result.get("no_change") is True:
            return self._no_changes_response(session)
        from .constant_query_evidence import check_constant_queries
        with stage("query.constant_evidence"):
            constant_query_evidence = check_constant_queries(
                config, generation_baseline["baseline_artifacts"]["csharp_code"], result["csharp_code"])
        if constant_query_evidence.get("failed"):
            raise CompilerError("新增或修改的 C# 查询 JSON 使用了当前引用中不存在的运算符。请核对原生运算符。", details={
                "phase": "query_operand_preflight", "reason_code": "unsupported_constant_query_operator",
                **constant_query_evidence})
        compiler_evidence = reused_candidate["compiler_evidence"] if reused_candidate else compiler.verify_compiled_result(
            result, **generation_baseline, generation_mode=generation_mode)
        if not self._compiler_binding_matches(binding, compiler_evidence["compiler_binding"]):
            raise EditorServiceError("Compiler binding changed while the canvas patch was being generated")
        design = result["design"]
        from .query_operand_evidence import check_query_operands
        with stage("query.operand_evidence"):
            query_operand_evidence = check_query_operands(config, generation_baseline["baseline_design"], design)
        if query_operand_evidence.get("failed"):
            raise CompilerError("原生查询按每个占位符读取文本。数组可能被展开或转换为类型名，请传入该筛选条件接受的文本值。", details={
                "phase": "query_operand_preflight", "reason_code": "query_operand_array_stringification",
                **query_operand_evidence})
        data_text = json.dumps(
            {
                "actionData": design.get("actionData") or [],
                "globalVariables": design.get("globalVariables") or [],
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        desired = {
            "data": data_text,
            "js_code": result["js_code"],
            "csharp_code": result["csharp_code"],
            "relation_data": result["relation_data"],
        }
        if multilingual_entries:
            try:
                validate_multilingual_bindings(multilingual_entries, session["baseline"].get("data"), desired["data"])
                application_id = action_context(session["baseline"]).get("application_id")
                if not application_id:
                    raise ValueError("The selected draft has no verified application id")
                with repository.database.read_session() as db_session:
                    repository.check_multilingual_entries(
                        multilingual_entries, application_id=application_id, session=db_session)
            except (TypeError, ValueError, RepositoryError) as exc:
                raise EditorServiceError(f"多语言新增预校验未通过：{exc}") from exc
        runtime_validation = reused_candidate["runtime_validation"] if reused_candidate else self._runtime_validation_evidence(
            runtime_validator, str(current.get("code") or ""), desired["csharp_code"])
        self._require_candidate_csharp_validation(desired["csharp_code"], runtime_validation)
        target_bindings = native_alias_bindings(result.get("diff") or [])
        resolved_spec = normalize_review_spec(resolve_review_targets(spec, target_bindings, design))
        with stage("review.scenarios"):
            execution_mapping = compiler_evidence.get("event_binding_validation", {}).get("execution_coverage")
            scenario_report = LogicScenarioRunner(config).run_pair(
                str(session["baseline"].get("js_code") or ""), desired["js_code"], resolved_spec["scenarios"],
                **({"candidate_coverage": execution_mapping, "compiler_binding": binding}
                   if execution_mapping is not None else {}),
            )
        with stage("review.business_checks"):
            business_review = build_business_review(
                review_spec=resolved_spec, baseline_design=session["baseline"], candidate_design=desired,
                compiler_binding=binding, scenario_report=scenario_report,
                **({"source_spec": spec, "target_bindings": target_bindings} if resolved_spec != spec else {}),
            )
        plan_artifact = {
            "planning_protocol": "composable_v1",
            "session_id": session_id,
            "action_context": action_context(session["baseline"]),
            "base_content_hash": current["content_hash"],
            "compiler_hash": binding["compiler_binding_sha256"],
            "compiler_binding": binding,
            "registry_hash": registry.get("registry_hash"),
            "rule_source_sha256": registry.get("rule_source_sha256"),
            "frontend_version": registry.get("frontend_version"),
            "operations": operations,
            "desired": desired,
            "validation": compiler_evidence["validation"],
            "generation_mode": generation_mode,
            **({"generation_selection": compiler_evidence["generation_selection"]} if compiler_evidence.get("generation_selection") else {}),
            **({"generation": compiler_evidence["generation"]} if compiler_evidence.get("generation") else {}),
            **({"interface_metadata": compiler_evidence["interface_metadata"]} if compiler_evidence.get("interface_metadata") else {}),
            "event_binding_validation": compiler_evidence.get("event_binding_validation"),
            "code_generation_complete": compiler_evidence["code_generation_complete"],
            "generated_code_consistency_verified": compiler_evidence["generated_code_consistency_verified"],
            "runtime_validation": runtime_validation,
            "diff": result.get("diff") or [],
            "hashes": self._desired_hashes(desired),
            "reference_repairs": result.get("reference_repairs") or [],
            "business_review": business_review,
        }
        if multilingual_entries:
            plan_artifact["multilingual_entries"] = multilingual_entries
        plan_artifact["candidate_evidence_hash"] = candidate_evidence_hash(plan_artifact)
        new_hash = plan_binding_hash(plan_artifact)
        plan_dir = runtime_root() / "plans"
        plan_dir.mkdir(parents=True, exist_ok=True)
        artifact_path = plan_dir / f"{uuid.uuid4().hex}.json"
        artifact_path.write_text(json.dumps(plan_artifact, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        plan_id = self.state.create_plan(
            session_id,
            str(artifact_path),
            current["content_hash"],
            new_hash,
            binding["compiler_binding_sha256"],
            conversation_id=self.conversation_id,
            owner_revision=session.get("owner_revision", 0),
            initial_status="blocked" if business_review["status"] == "failed" else "ready",
            expected_plan_id=session.get("plan_id"),
            expected_review_checkpoint=checkpoint_sha,
        )
        return {
            "plan_id": plan_id,
            "session_id": session_id,
            "operation_count": len(operations),
            "added_operation_count": added_operation_count,
            "appended_to_plan_id": append_to_plan_id or None,
            "revised_from_plan_id": revised_from_plan_id or None,
            "candidate_reused": reused_candidate is not None,
            "candidate_reused_from_plan_id": reused_candidate["reused_from_plan_id"] if reused_candidate else None,
            "review_reexecuted": True,
            "review_spec_revision": spec.get("revision"),
            "review_spec_sha256": checkpoint_sha,
            "planning_limits": planning_limits(),
            "action_context": plan_artifact["action_context"],
            **({"diff": plan_artifact["diff"]} if response_detail == "full" else {"diff_count": len(plan_artifact["diff"])}),
            "validation": plan_artifact["validation"] if response_detail == "full" else evidence_summary(plan_artifact["validation"]),
            "event_binding_validation": plan_artifact["event_binding_validation"] if response_detail == "full" else evidence_summary(plan_artifact["event_binding_validation"]),
            "runtime_validation": plan_artifact["runtime_validation"] if response_detail == "full" else evidence_summary(plan_artifact["runtime_validation"]),
            "compiler_binding": binding,
            "code_generation_complete": True,
            **({"interface_metadata": plan_artifact["interface_metadata"]} if plan_artifact.get("interface_metadata") else {}),
            "generated_code_consistency_verified": plan_artifact["generated_code_consistency_verified"],
            **({"generation_selection": plan_artifact["generation_selection"] if response_detail == "full" else
                self._generation_summary(plan_artifact["generation_selection"])} if plan_artifact.get("generation_selection") else {}),
            **({"generation": plan_artifact["generation"] if response_detail == "full" else
                self._generation_summary(plan_artifact["generation"])} if plan_artifact.get("generation") else {}),
            "baseline_diagnostics": plan_artifact["event_binding_validation"].get("baseline_diagnostics", [])[:5],
            "baseline_diagnostic_count": len(plan_artifact["event_binding_validation"].get("baseline_diagnostics", [])),
            "unreachable_diagnostics": plan_artifact["event_binding_validation"].get("unreachable_diagnostics", [])[:5],
            "unreachable_diagnostic_count": len(plan_artifact["event_binding_validation"].get("unreachable_diagnostics", [])),
            "event_parameter_diagnostics": [{"binding_node_key": check["binding_node_key"],
                "target_group_key": check["target_group_key"], "issues": check["parameter_issues"]}
                for check in plan_artifact["event_binding_validation"].get("checks", []) if check.get("parameter_issues")][:5],
            "event_binding_diagnostics": [check for check in plan_artifact["event_binding_validation"].get("checks", []) if check.get("binding_issue")][:5],
            "event_binding_diagnostic_count": sum(bool(check.get("binding_issue")) for check in plan_artifact["event_binding_validation"].get("checks", [])),
            "canvas_diagnostics": plan_artifact["event_binding_validation"].get("canvas_diagnostics", [])[:5],
            "canvas_diagnostic_count": len(plan_artifact["event_binding_validation"].get("canvas_diagnostics", [])),
            "hashes": plan_artifact["hashes"],
            "write_executed": False,
            **({"reference_repairs": plan_artifact["reference_repairs"]} if response_detail == "full" else
               {"reference_repair_count": len(plan_artifact["reference_repairs"])}),
            **review_response(business_review, plan_id, response_detail, conversation_id=self.conversation_id),
            **({"query_operand_evidence": query_operand_evidence} if query_operand_evidence else {}),
            **({"constant_query_evidence": constant_query_evidence} if constant_query_evidence else {}),
            "ready_for_approval": business_review["status"] != "failed",
            "blocked_reasons": ["业务验收未通过，请按 review_issues 查看配置、范围、场景或编排可读性问题。"] if business_review["status"] == "failed" else [],
        }

    @staticmethod
    def _generation_summary(value):
        if type(value) is dict:
            return {key: EditorService._generation_summary(item) for key, item in value.items()}
        if type(value) is list:
            return {"count": len(value), "preview": value[:5], "complete": len(value) <= 5}
        return value

    def _no_changes_response(self, session):
        self.state.finish_no_changes(session["id"], conversation_id=self.conversation_id,
                                     owner_revision=session.get("owner_revision", 0))
        latest = self._owned_session(session["id"], include_baseline=False)
        released = latest["state"] not in ACTIVE_STATES
        existing = self.state.get_plan(latest["plan_id"]) if latest.get("plan_id") else None
        return {"session_id": session["id"], "no_changes": True, "plan_created": False,
                "ready_for_approval": False, "write_executed": False,
                "session_released": released, "state": latest["state"],
                "next_action": "report_no_changes" if released else "preserve_existing_work",
                **({"next_read": {"tool": "read_plan_review", "arguments": {
                    "plan_id": existing["id"], "conversation_id": self.conversation_id,
                    "section": "summary", "detail": "summary"}}} if existing else {}),
                "existing_plan_id": existing["id"] if existing else None,
                "existing_plan_status": existing["status"] if existing else None,
                "message": "目标身份和原值已核对，全部参数与原值相同，本次无需新计划或审批。" +
                           ("新建的空操作会话已结束并释放。" if released else
                            "先前计划或流程仍保留，本次调用未替换或取消它。")}

    def open_plan_review(self, plan_id: str, *, response_detail: str = "full") -> dict[str, Any]:
        """Open an immutable plan report without creating or approving a transaction."""
        from .ui_launch import inspect_window_startup, launch_window, recover_stalled_window
        if response_detail not in {"summary", "full"}:
            raise EditorServiceError("response_detail must be summary or full")
        plan = self.state.get_plan(plan_id)
        session = self._owned_session(plan["session_id"])
        artifact = load_artifact(plan["artifact_path"])
        self._validate_plan_review(plan, session, artifact)
        report = artifact["business_review"]
        review_dir = runtime_root() / "plan-reviews"
        review_dir.mkdir(parents=True, exist_ok=True)
        snapshot = {
            "plan_id": plan_id, "business_review": report,
            "action_context": action_context(session["baseline"]),
            "before": session["baseline"].get("data_json") or json.loads(session["baseline"]["data"]),
            "after": json.loads(artifact["desired"]["data"]), "validation": artifact.get("validation"),
        }
        snapshot_sha = sha256_json(snapshot)
        review_path = review_dir / f"{plan_id}-{snapshot_sha}.json"
        try:
            existing_snapshot = load_artifact(review_path)
        except (OSError, ValueError):
            existing_snapshot = None
        if existing_snapshot != snapshot:
            save_artifact(review_path, snapshot)
        plugin_root = Path(__file__).resolve().parents[2]
        python = Path(sys.executable)
        pythonw = python.with_name("pythonw.exe")
        launch_key = f"plan-review:{plan_id}:{snapshot_sha}:{self.conversation_id}:{session.get('owner_revision', 0)}"
        try:
            startup = inspect_window_startup(launch_key)
            recovery = {}
            if startup.get("startup_status") in {"startup_timeout", "heartbeat_timeout"}:
                recovery = recover_stalled_window(launch_key, startup["startup_id"])
            opened = launch_window(executable=pythonw if pythonw.exists() else python,
                script=plugin_root / "scripts" / "approval_app.py", arguments=["--plan-review", str(review_path)],
                cwd=plugin_root, launch_key=launch_key, recovery_kind="nonwriting", recovery_artifact_path=review_path)
            window = {"review_window_opened": opened.get("window_opened", False),
                      "review_window_starting": opened.get("window_starting", False), "window_startup": opened,
                      **({"window_recovery": recovery} if recovery else {}),
                      **({"review_window_error": opened["window_error"]} if opened.get("window_error") else {})}
        except OSError as exc:
            window = {"review_window_opened": False, "review_window_error": str(exc)}
        return {
            "plan_id": plan_id, **review_response(report, plan_id, response_detail, conversation_id=self.conversation_id),
            **({key: artifact.get(key) for key in ("diff", "reference_repairs", "validation",
                "event_binding_validation", "runtime_validation", "compiler_binding")}
               if response_detail == "full" else {}),
            "ready_for_approval": plan["status"] == "ready" and session.get("plan_id") == plan_id,
            "action_context": action_context(session["baseline"]),
            "read_only": True, "write_executed": False, **window,
        }

    def _approval_queue_id(self, session: dict[str, Any]) -> str:
        queue_id = session.get("queue_id") or ""
        if queue_id:
            try:
                items = self.state.edit_queue(queue_id, self.conversation_id)
            except (StateError, ValueError, TypeError):
                items = []
            if not any(item["id"] == session["id"] and item["queued_owner_revision"] == session.get("owner_revision", 0)
                       for item in items):
                queue_id = ""
        return queue_id

    def _approval_launch_key(self, session: dict[str, Any], transaction_id: str) -> str:
        queue_id = self._approval_queue_id(session)
        return (f"approval-queue:{queue_id}:{self.conversation_id}" if queue_id else
                f"approval:{transaction_id}:{self.conversation_id}:{session.get('owner_revision', 0)}")

    @staticmethod
    def _handling_options(session: dict[str, Any]) -> dict[str, Any]:
        return {"session_id": session.get("id"), "inspect_tool": "inspect_session_cancellation",
                "cancel_unexecuted_tool": "cancel_unexecuted_session", "local_release_tool": "release_local_session",
                "requires_user_confirmation": True,
                "message": "先查看具体处理范围。可取消未执行审批；结果不明或无法核对时，可经确认保留数据并释放本地流程。"}

    @staticmethod
    def _approval_launch_response(result: Any) -> dict[str, Any]:
        if not isinstance(result, dict):
            result = {"window_opened": False, "window_starting": False, "window_error": "未收到窗口启动回执。"}
        return {"approval_window_opened": result.get("window_opened") is True,
                "approval_window_starting": result.get("window_starting") is True,
                "window_startup": result,
                **({"approval_window_error": result["window_error"]} if result.get("window_error") else {}),
                **({"already_open": True} if result.get("already_open") else {})}

    @timed("approval.preflight")
    def _approval_preflight(self, transaction, session, artifact):
        """Read-only applicability check; the writer still repeats every final gate."""
        config, _, repository, compiler, _ = self._components()
        try:
            diagnostic_session = self.state.get_session(session["id"])
        except (ValueError, TypeError):
            diagnostic_session = session
        _, _, comparison = self._baseline_snapshot(diagnostic_session, repository, artifact=artifact)
        binding = artifact["database_safety"]
        request = _COMPONENT_REQUEST.get()
        invariant = request.get("approval_preflight_invariants") if request is not None else None
        grants = invariant.get("grants") if invariant is not None else None
        require_language_insert = bool(artifact.get("expected_language_rows"))
        if grants is None or (require_language_insert and grants.get("language_insert_required") is not True):
            grants = repository.grant_status(account_mode=config.database.account_mode,
                expected_grants_sha256=config.database.expected_grants_sha256,
                require_language_insert=require_language_insert)
            if invariant is not None:
                invariant["grants"] = grants
        if (not grants.get("safe") or binding.get("account_mode") != config.database.account_mode
                or binding.get("grants_sha256") != grants.get("grants_sha256")):
            raise self._evidence_error("database_safety_changed", "Database account or grants changed; create a new plan")
        principal = principal_verification(binding, grants.get("authenticated_principal"))
        from .handoff_store import environment_scope
        if binding.get("database_scope") and binding["database_scope"] != environment_scope(config.database):
            raise self._evidence_error("database_scope_changed", "Database target changed; create a new plan")
        evidence = artifact.get("compiler_evidence") or {}
        if transaction["kind"] == "write":
            actual = invariant.get("compiler_binding") if invariant is not None else None
            if actual is None:
                actual = compiler.compiler_binding()
                if invariant is not None:
                    invariant["compiler_binding"] = actual
            expected = evidence.get("compiler_binding")
            if (not self._compiler_binding_matches(expected, actual)
                    or actual.get("compiler_binding_sha256") != session.get("compiler_hash")):
                raise self._evidence_error("compiler_binding_changed", "Compiler binding changed; create a new plan")
        checkpoint = self.state.review_spec_checkpoint(session["id"], conversation_id=self.conversation_id,
            owner_revision=session.get("owner_revision", 0))
        if transaction["kind"] == "write" and checkpoint and sha256_json(checkpoint["spec"]) != sha256_json(requirements_spec(artifact["business_review"])):
            raise self._evidence_error("review_requirements_changed", "Review requirements changed; create a new plan")
        plan = self.state.get_plan(transaction["plan_id"]) if transaction.get("plan_id") else None
        if transaction["kind"] == "write" and plan and (session.get("plan_id") != plan["id"] or artifact.get("plan_id") != plan["id"]):
            raise self._evidence_error("approval_pointer_changed", "Current plan changed during approval")
        return {"baseline_comparison": comparison, "principal_verification": principal, "read_only": True}

    @component_request
    @timed("approval.launch")
    def _launch_approval(self, transaction_id: str, *, owner_revision: int | None = None,
                         approval_fingerprint: str | None = None, expected_queue_transactions: set[str] | None = None) -> dict[str, Any]:
        from contextlib import ExitStack
        from .execution_lock import approval_queue_lock, approval_window_lock, execution_lock
        from .ui_launch import launch_window
        from .queue_protocol import queue_snapshot, reserve_launch, release_launch, TOKEN_ENV, GENERATION_ENV, ISOLATED_ENV
        transaction = self.state.get_transaction(transaction_id)
        session = self._owned_session(transaction["session_id"], include_baseline=False)
        revision = session.get("owner_revision", 0)
        if owner_revision is not None and owner_revision != revision:
            raise EditorServiceError("会话归属已变化，原请求不能打开审批。")
        queue_id = self._approval_queue_id(session)
        if expected_queue_transactions is not None and not queue_id:
            raise self._evidence_error("approval_queue_scope_mismatch", "候选不再属于本次审批队列。")
        reservation, queue_view, extra_env, checked_artifacts = None, None, None, {}
        isolated_candidates = {}
        if not queue_id and approval_fingerprint is None:
            approved = load_artifact(transaction["artifact_path"])
            validate_transaction_artifact(approved)
            require_write_business_review(approved)
            self._approval_preflight(transaction, session, approved)
            approval_fingerprint = sha256_json(approved)
        if queue_id:
            from .ui_launch import inspect_window_startup
            startup = inspect_window_startup(self._approval_launch_key(session, transaction_id))
            if startup.get("process_state") == "alive" or startup.get("window_opened") or startup.get("window_starting"):
                if expected_queue_transactions is not None:
                    raise self._evidence_error("batch_queue_window_active", "已有审批窗口；不要把它当成本次目标的审批窗口。")
                return startup
            if startup.get("startup_status") != "not_started" and startup.get("process_state") != "exited":
                raise self._evidence_error("queue_process_unknown", "Queue process identity is unknown; reconcile it before reopening")
            queue_view = queue_snapshot(self.state, queue_id, self.conversation_id)
            if expected_queue_transactions is not None:
                pending_ids = {item["transaction_id"] for item in queue_view["items"] if item.get("transaction_state") == "awaiting_approval"}
                if pending_ids != expected_queue_transactions:
                    raise self._evidence_error("approval_queue_scope_mismatch", "待审候选已变化；本次未打开审批窗口。")
            # Reuse server and compiler invariants within this one queue launch.
            # Each candidate's live draft comparison and the writer's final gates run independently.
            _COMPONENT_REQUEST.get()["approval_preflight_invariants"] = {}
            for item in queue_view["items"]:
                if item["conversation_id"] != self.conversation_id or item["owner_revision"] != item["queued_owner_revision"]:
                    continue
                if item.get("transaction_state") == "awaiting_approval":
                    from .candidate_safety import candidate_fingerprint, pending_candidate
                    candidate_tx = self.state.get_transaction(item["transaction_id"])
                    with execution_lock(candidate_tx["artifact_path"]):
                        candidate_tx, candidate_session, candidate = pending_candidate(
                            self.state, item["transaction_id"], self.conversation_id, queue_id=queue_id,
                            owner_revision=item["queued_owner_revision"], artifact_path=item["artifact_path"])
                        fingerprint = candidate_fingerprint(candidate_tx["artifact_path"])
                        try:
                            validate_transaction_artifact(candidate)
                            require_write_business_review(candidate)
                            self._approval_preflight(candidate_tx, candidate_session, candidate)
                        except Exception:
                            # Retain the pending approval; quarantine only its UI
                            # review after proving the writer has not claimed it.
                            pending_candidate(self.state, item["transaction_id"], self.conversation_id,
                                queue_id=queue_id, owner_revision=item["queued_owner_revision"],
                                artifact_path=item["artifact_path"])
                            isolated_candidates[item["transaction_id"]] = "candidate_preflight_failed"
                        if candidate_fingerprint(candidate_tx["artifact_path"]) != fingerprint:
                            raise self._evidence_error("queue_candidate_changed", "Queue candidate changed during preflight")
                        checked_artifacts[candidate_tx["artifact_path"]] = (fingerprint, item)
            _COMPONENT_REQUEST.get().pop("approval_preflight_invariants", None)
        # Lock order: queue lifetime probe -> transaction window -> execution ->
        # short SQLite control. No business reads or user waits under control.
        with ExitStack() as locks:
            if queue_id:
                locks.enter_context(approval_queue_lock(queue_id))
                for item in sorted(queue_view["items"], key=lambda row: row.get("artifact_path") or ""):
                    if item.get("artifact_path"):
                        locks.enter_context(approval_window_lock(item["artifact_path"]))
                        locks.enter_context(execution_lock(item["artifact_path"]))
            else:
                locks.enter_context(approval_window_lock(transaction["artifact_path"]))
                locks.enter_context(execution_lock(transaction["artifact_path"]))
            latest = self._owned_session(session["id"], include_baseline=False)
            current_tx = self.state.get_transaction(transaction_id)
            candidate = load_artifact(current_tx["artifact_path"])
            if (current_tx["state"] != "awaiting_approval" or latest.get("transaction_id") != transaction_id
                    or latest.get("owner_revision", 0) != revision or candidate.get("execution_started") or candidate.get("executed")):
                raise EditorServiceError("审批状态已变化；请核对结果，不能再次执行。")
            if (candidate.get("transaction_id") != transaction_id or candidate.get("session_id") != session["id"]
                    or candidate.get("design_id") != session["design_id"]
                    or approval_fingerprint is not None and sha256_json(candidate) != approval_fingerprint):
                raise self._evidence_error("approval_artifact_changed", "Approval artifact changed during preflight")
            if queue_id:
                for artifact_path, (expected_hash, item) in checked_artifacts.items():
                    pending_candidate(self.state, item["transaction_id"], self.conversation_id,
                        queue_id=queue_id, owner_revision=item["queued_owner_revision"], artifact_path=artifact_path)
                    if candidate_fingerprint(artifact_path) != expected_hash:
                        raise self._evidence_error("queue_candidate_changed", "Queue candidate changed during preflight")
                reservation = reserve_launch(self.state, queue_id, self.conversation_id, queue_view,
                    previous_exited={"generation": startup.get("queue_generation"),
                        "launch_token_sha256": startup.get("queue_launch_token_sha256")}
                        if startup.get("process_state") == "exited" else False)
                extra_env = {TOKEN_ENV: reservation["launch_token"], GENERATION_ENV: str(reservation["generation"])}
                if isolated_candidates:
                    extra_env[ISOLATED_ENV] = json.dumps(isolated_candidates, separators=(",", ":"))
        plugin_root = Path(__file__).resolve().parents[2]
        script = plugin_root / "scripts" / "approval_app.py"
        python = Path(sys.executable)
        pythonw = python.with_name("pythonw.exe")
        executable = pythonw if pythonw.exists() else python
        arguments = ["--queue", queue_id, self.conversation_id] if queue_id else [transaction_id, self.conversation_id, str(revision)]
        result = launch_window(executable=executable, script=script, arguments=arguments, cwd=plugin_root,
                             launch_key=self._approval_launch_key(session, transaction_id),
                             recovery_kind="queue" if queue_id else "approval",
                             recovery_artifact_path=None if queue_id else transaction["artifact_path"], extra_env=extra_env,
                             timeout_seconds=0.25, return_pending=True)
        if reservation and (result.get("process_state") == "exited" or result.get("reason_code") in {
                "ui_host_required", "plugin_runtime_path_missing", "plugin_runtime_resource_changed", "ui_host_isolation_unverified"}):
            release_launch(self.state, reservation)
        return result

    def _try_launch_approval(self, transaction_id: str, *, owner_revision: int | None = None,
                             approval_fingerprint: str | None = None, expected_queue_transactions: set[str] | None = None) -> dict[str, Any]:
        from .execution_lock import ApprovalWindowBusyError
        try:
            kwargs = {"owner_revision": owner_revision}
            if approval_fingerprint is not None:
                kwargs["approval_fingerprint"] = approval_fingerprint
            if expected_queue_transactions is not None:
                kwargs["expected_queue_transactions"] = expected_queue_transactions
            result = self._launch_approval(transaction_id, **kwargs)
            response = self._approval_launch_response(result)
            return {**response, **approval_launch_guidance(transaction_id, self.conversation_id, response)}
        except ApprovalWindowBusyError as exc:
            if expected_queue_transactions is not None:
                return {"approval_window_opened": False, "approval_window_starting": False,
                        "reason_code": "batch_queue_window_active", "approval_window_error": "已有审批窗口；本次未打开新窗口。"}
            from .ui_launch import inspect_window_startup
            transaction = self.state.get_transaction(transaction_id)
            session = self._owned_session(transaction["session_id"], include_baseline=False)
            result = inspect_window_startup(self._approval_launch_key(session, transaction_id))
            response = self._approval_launch_response(result)
            return {**response, "already_open": True, "message": str(exc),
                    **({"approval_window_error": "已有窗口占用，但未确认其可用；请关闭原审批窗口后处理旧流程。"}
                       if not response["approval_window_opened"] and not response["approval_window_starting"] else {})}
        except (OSError, RuntimeError) as exc:
            return {"approval_window_opened": False, "approval_window_starting": False, "approval_window_error": str(exc),
                    "reason_code": getattr(exc, "code", "approval_reopen_unavailable"), "error_details": getattr(exc, "details", {}),
                    "message": ("审批记录已保留；先核对队列目标，不要重开旧窗口。" if expected_queue_transactions is not None else
                                "审批记录已创建，窗口未能启动；可调用 reopen_approval 重开或取消未执行审批。")}

    def _check_approval_action(self, session, expected_ref_id):
        if not expected_ref_id or expected_ref_id != session["ref_id"]:
            raise self._evidence_error("approval_target_mismatch",
                "候选不属于当前要改的动作，不能提交审批。请用当前目标的计划，不要沿用旧计划。",
                {"expected_action_ref_id": expected_ref_id, "candidate_action_ref_id": session["ref_id"],
                 "candidate_action_code": session["action_code"]})

    def _check_approval_queue_scope(self, view, expected_plans):
        unexpected = [item["transaction_id"] for item in view["items"] if item.get("transaction_state") == "awaiting_approval"
                      and item["plan_id"] not in expected_plans]
        if unexpected:
            raise self._evidence_error("approval_queue_scope_mismatch",
                "队列待审内容与本次选定目标不符；旧审批保留，不要重开旧窗口。",
                {"queue_id": view["queue_id"], "unexpected_transaction_ids": unexpected})

    @component_request
    def prepare_write_batch(self, queue_id: str, plan_ids: list[str], *, response_detail: str = "full",
                            expected_action_ref_ids: dict[str, str] | None = None) -> dict[str, Any]:
        """Freeze each selected action before opening the queue's single review window.

        Preparation is resumable, not an atomic database transaction. A failed
        action leaves earlier pending artifacts intact and opens no window.
        """
        from .candidate_safety import pending_candidate
        from .execution_lock import approval_queue_lock, execution_lock
        from .queue_protocol import queue_snapshot

        if response_detail not in {"summary", "full"}:
            raise EditorServiceError("response_detail must be summary or full")
        if (not isinstance(plan_ids, list) or not plan_ids
                or any(not isinstance(value, str) or not value for value in plan_ids)
                or len(set(plan_ids)) != len(plan_ids)):
            raise EditorServiceError("plan_ids must contain distinct nonempty current plan IDs")
        if expected_action_ref_ids is not None and set(expected_action_ref_ids) != set(plan_ids):
            raise EditorServiceError("expected_action_ref_ids 必须为本批每个 plan_id 指定当前目标的 RefId。")
        self.state.edit_queue(queue_id, self.conversation_id)
        results, prepared, failure = [], [], None
        # A live queue must never discover an unfinished preparation batch.
        # Keep the lifetime lock until every selected artifact is frozen.
        with approval_queue_lock(queue_id):
            view = queue_snapshot(self.state, queue_id, self.conversation_id)
            if view["launch_state"] in {"reserved", "active"}:
                raise self._evidence_error("batch_queue_window_active",
                    "Close or reconcile the existing queue approval window before preparing a batch")
            if expected_action_ref_ids is not None:
                self._check_approval_queue_scope(view, set(plan_ids))
            members = {item["id"]: item for item in view["items"]}
            selected = []
            # Reject stale, foreign and duplicate-session inputs before creating
            # even the first transaction. Every normal write gate still runs.
            for plan_id in plan_ids:
                plan = self.state.get_plan(plan_id)
                session = self._owned_session(plan["session_id"])
                member = members.get(session["id"])
                if (not member or session.get("queue_id") != queue_id
                        or member["conversation_id"] != self.conversation_id
                        or member["queued_owner_revision"] != session.get("owner_revision", 0)
                        or session.get("plan_id") != plan_id):
                    raise EditorServiceError("Every batch plan must be the current owned plan in this queue")
                if any(item[1]["id"] == session["id"] for item in selected):
                    raise EditorServiceError("A batch can contain only one current plan per action")
                if expected_action_ref_ids is not None:
                    self._check_approval_action(session, expected_action_ref_ids[plan_id])
                if not ((session["state"] == "planned" and plan["status"] in {"ready", "blocked"})
                        or (session["state"] == "awaiting_approval" and plan["status"] == "frozen")):
                    raise EditorServiceError("Batch plans must be ready for preparation or already pending approval")
                selected.append((plan, session))
            for plan, session in selected:
                plan_id = plan["id"]
                try:
                    if session["state"] == "awaiting_approval":
                        transaction = self.state.get_transaction(session["transaction_id"])
                        with execution_lock(transaction["artifact_path"]):
                            transaction, latest, artifact = pending_candidate(self.state, transaction["id"],
                                self.conversation_id, queue_id=queue_id,
                                owner_revision=session.get("owner_revision", 0), artifact_path=transaction["artifact_path"])
                            if (transaction["kind"] != "write" or transaction.get("plan_id") != plan_id
                                    or latest.get("plan_id") != plan_id):
                                raise EditorServiceError("Only this plan's current unexecuted approval can be reused")
                            validate_transaction_artifact(artifact)
                            require_write_business_review(artifact)
                            self._approval_preflight(transaction, session, artifact)
                        result = {"transaction_id": transaction["id"], "state": "awaiting_approval",
                                  "statement_count": len(artifact["statements"]), "transaction_reused": True,
                                  "approval_deferred": True, "approval_window_opened": False,
                                  "approval_window_starting": False, "write_executed": False}
                    else:
                        result = self.prepare_write(plan_id, response_detail=response_detail, _defer_approval=True)
                    result = {"plan_id": plan_id, "session_id": session["id"], **result}
                    results.append(result)
                    if not result.get("transaction_id"):
                        failure = {"plan_id": plan_id, "reason_code": "batch_plan_blocked",
                                   "message": "This plan did not pass preparation; no batch approval window was opened"}
                        break
                    prepared.append(result)
                except Exception as exc:
                    failure = {"plan_id": plan_id, "reason_code": getattr(exc, "code", "batch_preparation_failed"),
                               "message": str(exc), "error_details": getattr(exc, "details", {})}
                    results.append({"plan_id": plan_id, "session_id": session["id"], "blocked": True,
                                    "write_executed": False, **failure})
                    break
        complete = failure is None
        scope = {"expected_queue_transactions": {item["transaction_id"] for item in prepared}} if expected_action_ref_ids is not None else {}
        window = (self._try_launch_approval(prepared[0]["transaction_id"], **scope) if complete else
                  {"approval_window_opened": False, "approval_window_starting": False})
        pending_ids = {item["plan_id"] for item in prepared}
        return {"queue_id": queue_id, "conversation_id": self.conversation_id, "items": results,
                "batch_prepared": complete, "blocked": not complete, "prepared_count": len(prepared),
                "requested_count": len(plan_ids), "transaction_ids": [item["transaction_id"] for item in prepared],
                "remaining_plan_ids": [value for value in plan_ids if value not in pending_ids],
                "failure": failure, "approval_deferred": not complete,
                "statement_count": sum(item["statement_count"] for item in prepared), **window,
                "approval_granted": False, "write_executed": False, "manual_publication_required": True,
                **batch_prepare_guidance(queue_id, self.conversation_id, complete=complete, startup=window)}

    @component_request
    def prepare_write(self, plan_id: str, *, response_detail: str = "full", _defer_approval: bool = False,
                      expected_action_ref_id: str | None = None) -> dict[str, Any]:
        if response_detail not in {"summary", "full"}:
            raise EditorServiceError("response_detail must be summary or full")
        plan = self.state.get_plan(plan_id)
        session = self._owned_session(plan["session_id"])
        if expected_action_ref_id is not None:
            self._check_approval_action(session, expected_action_ref_id)
            if session.get("queue_id"):
                from .queue_protocol import queue_snapshot
                view = queue_snapshot(self.state, session["queue_id"], self.conversation_id)
                if view["launch_state"] in {"reserved", "active"}:
                    raise self._evidence_error("batch_queue_window_active", "已有队列审批窗口；本次未准备新审批。")
                self._check_approval_queue_scope(view, {plan_id})
        artifact = load_artifact(plan["artifact_path"])
        self._validate_plan_review(plan, session, artifact)
        if plan["status"] == "blocked" or artifact["business_review"]["status"] == "failed":
            return {
                "plan_id": plan_id, **review_response(artifact["business_review"], plan_id, response_detail, conversation_id=self.conversation_id),
                "ready_for_approval": False, "approval_window_opened": False, "write_executed": False,
                "blocked_reasons": ["业务验收未通过，请按复核结果修正配置、范围、场景或编排可读性问题。"],
            }
        if "scope_policy" not in artifact["business_review"]["spec"]:
            raise EditorServiceError("旧计划缺少修改范围策略，只可查看；请重新生成计划后审批。")
        if "readability" not in artifact["business_review"]:
            raise EditorServiceError("旧计划缺少编排可读性检查，只可查看；请重新生成计划后审批。")
        if "business_rule_review" not in artifact["business_review"]:
            raise EditorServiceError("旧计划缺少业务规则人工确认清单，只可查看；请重新生成计划后审批。")
        checkpoint = self.state.review_spec_checkpoint(session["id"], conversation_id=self.conversation_id,
                                                      owner_revision=session.get("owner_revision", 0))
        if checkpoint is not None and sha256_json(checkpoint["spec"]) != sha256_json(requirements_spec(artifact["business_review"])):
            raise EditorServiceError("已确认要求已变化；旧计划只可查看，请按当前要求重新生成计划。")
        status = self._readiness_status(probe_runtime=False, defer_compiler=True)
        if not status["noncompiler_write_ready"]:
            raise EditorServiceError("Database write safety gates are not ready: " + json.dumps(status["gates"], ensure_ascii=False))
        config, _, repository, compiler, runtime_validator = self._components()
        database_safety = self._database_safety_binding(
            config, repository, verified_grants=status.get("grants"),
            require_language_insert=bool(artifact.get("multilingual_entries")))
        pinned = session["baseline"].get("evidence_binding")
        if pinned:
            database_safety["project_binding"] = project_pin(pinned)
        if plan["status"] != "ready" or session["state"] != "planned" or session.get("plan_id") != plan_id:
            raise EditorServiceError("Only the current ready plan can enter approval")
        current, current_relations, comparison = self._baseline_snapshot(session, repository)
        if plan.get("base_hash") != artifact.get("base_content_hash") or current["content_hash"] != artifact.get("base_content_hash"):
            raise self._evidence_error("draft_baseline_changed", "Draft changed after the plan was generated", comparison)
        reusable_plan = artifact.get("planning_protocol") == "composable_v1"
        if reusable_plan and session.get("session_mode") != "reference_repair":
            registry, binding = None, compiler.verify_binding(artifact["compiler_binding"])
        else:
            registry, binding = compiler.registry_and_binding()
        if (
            plan.get("compiler_hash") != artifact.get("compiler_hash")
            or session.get("compiler_hash") != artifact.get("compiler_hash")
            or binding["compiler_binding_sha256"] != artifact.get("compiler_hash")
            or not self._compiler_binding_matches(artifact.get("compiler_binding"), binding)
        ):
            raise self._evidence_error("compiler_binding_changed", "Frontend compiler source, rules, registry, or bridge changed after planning", {"session_id": session["id"], "backup_id": session.get("backup_id")})
        desired = artifact.get("desired")
        if not isinstance(desired, dict):
            raise EditorServiceError("Plan artifact is missing the desired ActionDesign")
        hashes = self._desired_hashes(desired)
        if artifact.get("hashes") != hashes or plan.get("new_hash") != plan_binding_hash(artifact):
            raise EditorServiceError("Candidate design or generated-code hashes changed after planning")
        candidate_design = self._candidate_design(session["baseline"], desired)
        if session.get("session_mode") == "reference_repair":
            if scan_references(candidate_design, registry)["summary"]["total"]:
                raise EditorServiceError("Candidate still contains invalid structured variable references")
            repair_report = scan_references(self._compiler_design(session["baseline"]), registry)
            repairs = artifact.get("reference_repairs") or []
            rebuilt = build_repair(self._compiler_design(session["baseline"]), repair_report, [
                {"repair_id": item["repair_id"], "candidate_id": item["candidate_id"]}
                for item in repairs if item.get("selection") == "confirmed"
            ])
            if rebuilt["blocked"] or rebuilt["repairs"] != repairs:
                raise EditorServiceError("Reference repair provenance changed after planning")
            expected_nodes = {(g["key"], n["key"]): n for g in rebuilt["design"]["actionData"] for n in g["data"]}
            actual_nodes = {(g["key"], n["key"]): n for g in candidate_design["actionData"] for n in g["data"]}
            affected = {(item["group_key"], item["node_key"]) for item in repairs}
            for key in affected:
                node = expected_nodes[key]
                params = node["paramsValue"]
                output = (params.get("outputParams") or {}).get("variableName")
                if node["elementKey"] == "SetVariable" and isinstance(output, dict) and output.get("paramTypes") == "custom":
                    # Native generateActionData synchronizes this declared output type.
                    output["dataType"] = params["inputParams"]["variableType"]
            if set(expected_nodes) != set(actual_nodes) or any(
                expected_nodes[key]["paramsValue"] != actual_nodes[key]["paramsValue"]
                for key in expected_nodes
            ):
                raise EditorServiceError("Candidate parameters differ from the recorded reference repairs")
        if reusable_plan:
            compiler_evidence = {key: artifact[key] for key in (
                "compiler_binding", "validation", "event_binding_validation", "code_generation_complete",
                "generated_code_consistency_verified", "interface_metadata", "generation", "generation_selection")
                if key in artifact}
        else:
            compiler_evidence = compiler.verify_candidate_artifact(
                candidate_design, desired, baseline_design=self._compiler_design(session["baseline"]),
                **({"baseline_artifacts": self._baseline_codegen_artifacts(session["baseline"])}
                   if artifact.get("generation") or artifact.get("generation_selection") else {}),
                generation_mode=artifact.get("generation_mode", "full"))
        if (
            compiler_evidence.get("validation") != artifact.get("validation")
            or compiler_evidence.get("event_binding_validation") != artifact.get("event_binding_validation")
            or compiler_evidence.get("interface_metadata") != artifact.get("interface_metadata")
            or compiler_evidence.get("generation") != artifact.get("generation")
            or compiler_evidence.get("generation_selection") != artifact.get("generation_selection")
            or compiler_evidence.get("generated_code_consistency_verified") is not True
            or artifact.get("generated_code_consistency_verified") is not True
            or not compiler_evidence.get("code_generation_complete")
            or not self._compiler_binding_matches(compiler_evidence.get("compiler_binding"), binding)
            or artifact.get("code_generation_complete") is not True
        ):
            raise EditorServiceError("Candidate canvas validation or generated-code evidence is no longer valid")
        runtime_validation = None
        reuse_runtime = getattr(runtime_validator, "reuse_evidence", None)
        if reusable_plan and callable(reuse_runtime):
            with stage("runtime.reuse_build"):
                runtime_validation = reuse_runtime(artifact["runtime_validation"], desired["csharp_code"])
        if runtime_validation is None:
            runtime_validation = self._runtime_validation_evidence(
                runtime_validator, str(current.get("code") or ""), desired["csharp_code"])
        self._require_candidate_csharp_validation(desired["csharp_code"], runtime_validation)
        transaction_id = uuid.uuid4().hex
        transaction_artifact = build_transaction_artifact(
            transaction_id=transaction_id,
            session_id=session["id"],
            plan_id=plan_id,
            kind="write",
            baseline={**current, "metadata": session["baseline"].get("metadata") or {}},
            desired_design=desired,
            current_relations=current_relations,
            desired_relations=desired["relation_data"],
            database_safety=database_safety,
            runtime_validation=runtime_validation,
            compiler_evidence={
                "compiler_binding": binding,
                "validation": compiler_evidence["validation"],
                "event_binding_validation": compiler_evidence.get("event_binding_validation"),
                "code_generation_complete": True,
                "generated_code_consistency_verified": compiler_evidence["generated_code_consistency_verified"],
                **({"generation": compiler_evidence["generation"]} if compiler_evidence.get("generation") else {}),
                **({"generation_selection": compiler_evidence["generation_selection"]} if compiler_evidence.get("generation_selection") else {}),
                "hashes": hashes,
                **({"interface_metadata": compiler_evidence["interface_metadata"]} if compiler_evidence.get("interface_metadata") else {}),
                "reference_repairs": artifact.get("reference_repairs") or [],
            },
            business_review=artifact["business_review"],
            multilingual_entries=artifact.get("multilingual_entries"),
        )
        require_write_business_review(transaction_artifact)
        if transaction_artifact.get("expected_language_rows"):
            try:
                application_id = action_context(session["baseline"]).get("application_id")
                with repository.database.read_session() as db_session:
                    repository.check_multilingual_entries(
                        artifact["multilingual_entries"], application_id=application_id, session=db_session)
                    repository.check_multilingual_targets(transaction_artifact["statements"], db_session)
            except (RepositoryError, ValueError, TypeError) as exc:
                raise EditorServiceError(f"多语言审批预校验未通过：{exc}") from exc
        tx_dir = runtime_root() / "transactions"
        tx_dir.mkdir(parents=True, exist_ok=True)
        tx_path = tx_dir / f"{transaction_id}.json"
        save_artifact(tx_path, transaction_artifact)
        self.state.create_transaction(session["id"], plan_id, "write", str(tx_path), transaction_id=transaction_id,
                                      conversation_id=self.conversation_id, owner_revision=session.get("owner_revision", 0),
                                      expected_review_checkpoint=checkpoint["sha256"] if checkpoint is not None else None)
        scope = {"expected_queue_transactions": {transaction_id}} if expected_action_ref_id is not None and session.get("queue_id") else {}
        approval_window = ({"approval_window_opened": False, "approval_window_starting": False,
                            "approval_deferred": True} if _defer_approval else
                           self._try_launch_approval(transaction_id, owner_revision=session.get("owner_revision", 0), **scope))
        review = review_response(artifact["business_review"], plan_id, response_detail, conversation_id=self.conversation_id)
        if "next_read" in review and approval_window.get("workflow_phase") in {"starting", "awaiting_human"}:
            review["review_next_read"] = review.pop("next_read")
        return {
            "transaction_id": transaction_id,
            "state": "awaiting_approval",
            "queue_id": session.get("queue_id") or None,
            "statement_count": len(transaction_artifact["statements"]),
            **approval_window,
            "handling_options": self._handling_options(session),
            "write_executed": False,
            "runtime_validation": runtime_validation if response_detail == "full" else evidence_summary(runtime_validation),
            "compiler_evidence": compiler_evidence if response_detail == "full" else {
                "code_generation_complete": compiler_evidence["code_generation_complete"],
                "generated_code_consistency_verified": compiler_evidence["generated_code_consistency_verified"],
                "compiler_binding_sha256": binding["compiler_binding_sha256"],
                "validation": evidence_summary(compiler_evidence["validation"]),
                "event_binding_validation": evidence_summary(compiler_evidence.get("event_binding_validation")),
            },
            "manual_publication_required": True,
            **review,
        }

    def _graph_review(self, session: dict[str, Any], transaction: dict[str, Any]) -> dict[str, Any] | None:
        if look_graph_review(session, transaction) is None:
            return None
        return look_graph_review(session, transaction, self.state.graph_review(transaction["id"]))

    def record_graph_review(self, transaction_id: str, outcome: str, *, expected_revision: int = 0,
                            proposal_sha256: str = "", graph_revision: int | None = None,
                            reconsider_declined: bool = False) -> dict[str, Any]:
        transaction = self.state.get_transaction(transaction_id)
        session = self._owned_session(transaction["session_id"], include_baseline=False, check_database=False)
        self.state.record_graph_review(transaction_id, outcome, conversation_id=self.conversation_id,
            expected_revision=expected_revision, proposal_sha256=proposal_sha256, graph_revision=graph_revision,
            reconsider_declined=reconsider_declined)
        # Re-read ownership and the pointer after the atomic metadata update.
        session = self._owned_session(session["id"], include_baseline=False, check_database=False)
        return {"transaction_id": transaction_id, "look_graph_review": self._graph_review(session, transaction),
                "consent_granted": False, "graph_write_executed": False, "write_executed": False}

    def get_write_status(self, transaction_id: str) -> dict[str, Any]:
        from .ui_launch import inspect_window_startup
        from .execution_evidence import execution_evidence
        transaction = self.state.get_transaction(transaction_id)
        session = self._owned_session(transaction["session_id"], include_baseline=False, check_database=False)
        artifact_error = None
        try:
            artifact = load_artifact(transaction["artifact_path"])
            if not isinstance(artifact, dict):
                raise ValueError("审批文件不是有效对象")
        except (OSError, ValueError) as exc:
            artifact = {}
            artifact_error = str(exc)
        validation_error = artifact_error
        if validation_error is None:
            try:
                validate_transaction_artifact(artifact)
                require_write_business_review(artifact)
            except Exception as exc:
                validation_error = str(exc)
        context = artifact.get("action_context")
        saved = saved_verification(session, transaction)
        publication_targets = []
        if (session.get("transaction_id") == transaction_id and transaction["state"] == "saved"
                and session["state"] == "finished"):
            publication_evidence = None
            if saved and validation_error is None:
                try:
                    baseline = self.state.get_session(session["id"]).get("baseline")
                except (OSError, StateError, ValueError):
                    baseline = None
                publication_evidence = saved_publication_evidence(session, transaction, artifact, saved, baseline)
            publication_targets.append(publication_target(context if isinstance(context, dict) else None, session,
                                                          evidence=publication_evidence))
        window_startup = inspect_window_startup(self._approval_launch_key(session, transaction_id))
        evidence = execution_evidence(transaction, artifact if validation_error is None else None,
                                      self.state.execution_observation(transaction_id))
        evidence["last_observed_matches"] = {"baseline": evidence.get("current_matches_baseline"),
                                             "candidate": evidence.get("current_matches_candidate")}
        evidence.update({"current_draft_rechecked": False, "current_matches_baseline": None,
                         "current_matches_candidate": None,
                         "verification_scope": "historical_committed_snapshot" if evidence["executed"] else "historical_snapshot_only"})
        return {
            **evidence,
            "transaction_id": transaction_id,
            "kind": transaction["kind"],
            "state": transaction["state"],
            "message": transaction["message"],
            "artifact_available": artifact_error is None,
            "artifact_error": artifact_error,
            "artifact_valid": validation_error is None,
            "artifact_validation_error": validation_error,
            "handling_available": True,
            "handling_options": self._handling_options(session),
            "window_startup": window_startup,
            **write_status_guidance(transaction, session, window_startup, artifact_valid=validation_error is None,
                                    conversation_id=self.conversation_id),
            "statement_count": len(artifact["statements"]) if isinstance(artifact.get("statements"), list) else 0,
            "approved_count": len(artifact["approvals"]) if isinstance(artifact.get("approvals"), dict) else 0,
            "verified": (session.get("transaction_id") == transaction_id
                         and transaction["state"] == "saved"
                         and session["state"] in {"verified", "finished"}),
            "session_state": session["state"],
            "saved_verification": saved,
            "session_released": session["state"] not in {"locked", "planned", "awaiting_approval", "saved", "saved_state_pending", "verified", "restore_pending"},
            "conversation_id": self.conversation_id,
            "session_marker": transaction["session_id"],
            "retry_requires_new_plan": transaction["state"] in {"failed_no_write", "rolled_back", "closed_unverified"} or session["state"] == "closed_unverified",
            "old_content_hash": artifact.get("old_content_hash"),
            "new_content_hash": artifact.get("new_content_hash"),
            **publication_details(publication_targets),
            "manual_publication_required": bool(publication_targets),
            "look_graph_review": self._graph_review(session, transaction),
        }

    @component_request
    def reopen_approval(self, transaction_id: str, *, owner_revision: int | None = None) -> dict[str, Any]:
        transaction = self.state.get_transaction(transaction_id)
        session = self._owned_session(transaction["session_id"], include_baseline=False)
        if owner_revision is not None and session.get("owner_revision", 0) != owner_revision:
            raise EditorServiceError("会话归属已变化，原窗口不能重新打开审批。")
        failure = {"transaction_id": transaction_id, "approval_window_opened": False,
                   "approval_window_starting": False, "write_executed": False,
                   "handling_options": self._handling_options(session)}
        if (transaction["state"] != "awaiting_approval" or session.get("transaction_id") != transaction_id
                or session["state"] not in {"awaiting_approval", "restore_pending"}):
            return {**failure, "reason_code": "approval_not_pending",
                    "approval_window_error": "只有当前尚未执行的审批可以重新打开；请检查状态并选择取消或结果核对。"}
        try:
            artifact = load_artifact(transaction["artifact_path"])
            validate_transaction_artifact(artifact)
            require_write_business_review(artifact)
            if (artifact.get("transaction_id") != transaction_id
                    or artifact.get("session_id") != transaction["session_id"]
                    or artifact.get("design_id") != session.get("design_id")):
                raise EditorServiceError("审批文件与当前事务或会话身份不匹配。")
            if artifact.get("execution_started") or artifact.get("executed"):
                return {**failure, "reason_code": "execution_result_uncertain",
                        "approval_window_error": "此审批已有执行标记，不能重复打开执行；请核对结果或经确认释放本地流程。"}
        except Exception as exc:
            return {**failure, "reason_code": "approval_artifact_unavailable",
                    "approval_window_error": str(exc), "retry_requires_new_plan": True}
        try:
            preflight = self._approval_preflight(transaction, session, artifact)
        except Exception as exc:
            return {**failure, "reason_code": getattr(exc, "code", "approval_preflight_unknown"),
                    "preflight_status": "unknown" if not getattr(exc, "code", None) or getattr(exc, "code", "") == "baseline_evidence_unavailable" else "stale",
                    "approval_window_error": str(exc), "error_details": getattr(exc, "details", {}),
                    "execution_enabled": False, "retry_requires_new_plan": True}
        from .ui_launch import inspect_window_startup, recover_stalled_window
        launch_key = self._approval_launch_key(session, transaction_id)
        startup = inspect_window_startup(launch_key)
        recovery = {}
        if startup.get("startup_status") in {"startup_timeout", "heartbeat_timeout"}:
            if self._approval_queue_id(session):
                return {**failure, "reason_code": "stalled_queue_recovery_refused",
                        "approval_window_error": "队列仍存活或身份未核实；确认无执行后请明确关闭原窗口，再按流程恢复。"}
            def verify_unexecuted(bound_path):
                latest_tx = self.state.get_transaction(transaction_id)
                latest = self._owned_session(session["id"], include_baseline=False)
                if (latest_tx["state"] != "awaiting_approval" or latest.get("transaction_id") != transaction_id
                        or latest.get("owner_revision", 0) != session.get("owner_revision", 0)
                        or Path(latest_tx["artifact_path"]).resolve() != bound_path.resolve()):
                    return False
                candidate = load_artifact(bound_path)
                return (candidate.get("transaction_id") == transaction_id
                        and candidate.get("session_id") == session["id"]
                        and not candidate.get("execution_started") and not candidate.get("executed"))
            recovery = recover_stalled_window(launch_key, startup["startup_id"], verify_unexecuted=verify_unexecuted)
            if not recovery.get("window_recovered"):
                return {**failure, "reason_code": "stalled_window_recovery_refused", "window_recovery": recovery,
                        "approval_window_error": recovery.get("window_error", "窗口恢复未完成，请检查当前流程状态。")}
        window = self._try_launch_approval(transaction_id, owner_revision=session.get("owner_revision", 0),
            approval_fingerprint=sha256_json(artifact))
        return {**failure, **window, "preflight": preflight, **({"window_recovery": recovery} if recovery else {})}

    def recover_edit_session(self, session_id: str) -> dict[str, Any]:
        from .execution_lock import ExecutionBusyError
        session = self._owned_session(session_id, include_baseline=False)
        try:
            return recover_session(session_id, state=self.state, conversation_id=self.conversation_id,
                                   owner_revision=session.get("owner_revision", 0))
        except Exception as exc:
            return {"session_id": session_id, "outcome": "recovery_blocked", "verified": False,
                    "session_released": False, "business_data_written": False,
                    "reason_code": "executor_busy" if isinstance(exc, ExecutionBusyError) else "recovery_unavailable",
                    "error": str(exc), "handling_options": self._handling_options(session)}

    @component_request
    def rollback_last_write(self, identifier: str, transaction_id: str | None = None) -> dict[str, Any]:
        from .execution_evidence import draft_target_state
        if not self.conversation_id:
            raise EditorServiceError("一键回滚前请创建当前对话的 conversation_id。")
        status = self.editor_status()
        if not status["write_ready"]:
            raise EditorServiceError("Database restore safety gates are not ready")
        config, _, repository, _, _ = self._components()
        current_identity = repository.load_draft_by_identifier(identifier)
        design_id = str(current_identity.get("id") or "")
        ref_id = str(current_identity.get("ref_id") or "")
        scope = environment_scope(config.database)
        source = self.state.latest_write_for_target(design_id, ref_id, scope, transaction_id)
        if not source:
            raise EditorServiceError("未找到此动作在当前数据库环境中仍可回滚的 Write 保存记录。")
        session, previous = source
        if session.get("transaction_id") != previous["id"]:
            existing = self.state.get_transaction(session["transaction_id"])
            if existing["kind"] == "restore":
                artifact = load_artifact(existing["artifact_path"])
                validate_transaction_artifact(artifact)
                context = artifact.get("rollback_context") or {}
                if context.get("source_transaction_id") == previous["id"]:
                    if session.get("conversation_id") != self.conversation_id:
                        attached = self.attach_edit_session(session["id"])
                        if attached.get("transaction_id") != existing["id"]:
                            raise EditorServiceError("回滚流程已变化，请重新读取当前状态。")
                    return {**self.get_write_status(existing["id"]), "existing_rollback": True,
                            "runtime_copy_restored": False, "manual_publication_required": True}
        receipt = saved_verification(session, previous)
        if (session.get("state") != "finished" or previous.get("state") != "saved" or not receipt
                or session.get("queue_id")):
            raise EditorServiceError("最近一次 Write 保存尚未完成核验，或属于多动作队列；先处理原流程，不会回退到更旧版本。")
        assert_session_database_scope(session, config.database)
        active = self.state.target_session(design_id, ref_id)
        if active and active["id"] != session["id"]:
            raise EditorServiceError(f"此动作已有其他编辑会话（{active['id']}），先完成该会话再回滚。")
        owned = self.state.active_session(self.conversation_id)
        if owned and owned["id"] != session["id"]:
            raise EditorServiceError(f"当前对话还有未结束的编辑会话（{owned['id']}），先处理后再回滚。")
        with repository.database.read_session() as database_session:
            current = repository.load_draft_by_id(design_id, session=database_session)
            relations = repository._relations(design_id, database_session)
        if (draft_target_state(current, design_id, ref_id) != "active_unpublished"
                or current.get("content_hash") != receipt["content_hash"]
                or relation_snapshot_hash(relations) != receipt["relation_hash"]):
            raise self._evidence_error("rollback_saved_snapshot_changed",
                "当前草稿或关联已偏离最近一次 Write 保存；请检查当前版本，未覆盖任何内容。")
        backup = BackupStore(integrity_key=approval_secret(config)).load(ref_id, session["backup_id"])
        baseline = backup["design.json"]
        if (backup["manifest"].get("design_id") != design_id
                or baseline.get("content_hash") != session["baseline"].get("content_hash")
                or relation_snapshot_hash(backup.get("relations.json") or [])
                != relation_snapshot_hash(session["baseline"].get("relations") or [])):
            raise EditorServiceError("Write 前的签名备份与本地会话基线不一致，已停止回滚。")
        if session.get("conversation_id") != self.conversation_id:
            if session.get("queue_id"):
                raise EditorServiceError("最近一次 Write 属于审批队列，请在原队列中处理；一键回滚暂不接手队列成员。")
            attached = self.attach_edit_session(session["id"])
            session["owner_revision"] = attached["owner_revision"]
            session["conversation_id"] = self.conversation_id
        rollback_context = {
            "schema_version": 1,
            "source_session_id": session["id"],
            "source_transaction_id": previous["id"],
            "source_backup_id": session["backup_id"],
            "source_saved_at": previous.get("updated_at") or receipt["verified_at"],
            "source_content_hash": receipt["content_hash"],
            "source_relation_hash": receipt["relation_hash"],
            "current_snapshot": {
                key: current.get(key) for key in ("id", "ref_id", "is_publish", "isDeleted", "data",
                    "js_code", "csharp_code", "last_modification_time", "content_hash")
            } | {"relations": relations},
            "runtime_copy_restored": False,
            "manual_publication_required": True,
        }
        result = self.prepare_restore(session["id"], session["backup_id"], rollback_context=rollback_context)
        return {**result, "rollback_target": {"action_name": session["action_name"],
                    "action_code": session["action_code"], "source_saved_at": rollback_context["source_saved_at"]},
                "runtime_copy_restored": False,
                "message": "已准备一次确认即可执行的草稿回滚。运行版未修改；草稿恢复后仍需在平台发布才会影响运行。"}

    @component_request
    def prepare_restore(self, session_id: str, backup_id: str, *, rollback_context: dict[str, Any] | None = None) -> dict[str, Any]:
        session = self._owned_session(session_id)
        active = self.state.active_session(self.conversation_id)
        if active and active["id"] != session_id:
            return {"blocked": True, "write_executed": False, "error_code": "existing_edit_workflow",
                    "active_session_id": active["id"], "active_session_state": active["state"],
                    **self._active_session_read()}
        target_session = self.state.target_session(session["design_id"], session["ref_id"])
        if target_session and target_session["id"] != session_id:
            raise EditorServiceError(f"此动作已有其他编辑会话（{target_session['id']}），先完成该会话再回滚。")
        status = self.editor_status()
        if not status["write_ready"]:
            raise EditorServiceError("Database restore safety gates are not ready")
        config, _, repository, _, runtime_validator = self._components()
        database_safety = self._database_safety_binding(config, repository)
        pinned = session["baseline"].get("evidence_binding")
        if pinned:
            database_safety["project_binding"] = project_pin(pinned)
        if session["state"] not in {"saved", "saved_state_pending", "verified", "finished"}:
            raise EditorServiceError(f"Session state {session['state']!r} cannot start a restore")
        if backup_id != session["backup_id"]:
            raise EditorServiceError("Restore is limited to the immutable backup created by this session")
        backup = BackupStore(integrity_key=approval_secret(config)).load(session["ref_id"], backup_id)
        with repository.database.read_session() as db_session:
            current = repository.load_draft_by_id(session["design_id"], session=db_session)
            current_relations = repository._relations(session["design_id"], db_session)
        if _flag(current.get("is_publish")) or _flag(current.get("isDeleted")):
            raise EditorServiceError("The target is no longer an active unpublished draft")
        if str(current.get("id") or "") != session["design_id"] or str(current.get("ref_id") or "") != session["ref_id"]:
            raise EditorServiceError("Current draft identity does not match the restore session")
        if str(backup["manifest"].get("design_id") or "") != session["design_id"]:
            raise EditorServiceError("Backup design identity does not match the active session")
        finished_receipt = None
        if session["state"] == "finished":
            previous = self.state.get_transaction(session["transaction_id"]) if session.get("transaction_id") else None
            finished_receipt = saved_verification(session, previous) if previous else None
            if (not finished_receipt or current.get("is_publish") is None or current.get("isDeleted") is None
                    or design_content_hash(current) != finished_receipt["content_hash"]
                    or relation_snapshot_hash(current_relations) != finished_receipt["relation_hash"]):
                raise self._evidence_error("restore_saved_snapshot_changed",
                    "Current draft no longer matches this completed save; inspect the current draft before restoring")
        original = backup["design.json"]
        runtime_validation = self._runtime_validation_evidence(
            runtime_validator,
            str(original.get("code") or current.get("code") or ""),
            str(original.get("csharp_code") or ""),
        )
        transaction_id = uuid.uuid4().hex
        transaction_artifact = build_transaction_artifact(
            transaction_id=transaction_id,
            session_id=session_id,
            plan_id=None,
            kind="restore",
            baseline={**current, "metadata": session["baseline"].get("metadata") or {}},
            desired_design={
                "data": original["data"],
                "js_code": original.get("js_code") or "",
                "csharp_code": original.get("csharp_code") or "",
                "last_modification_time": original["last_modification_time"],
            },
            current_relations=current_relations,
            desired_relations=backup["relations.json"],
            database_safety=database_safety,
            runtime_validation=runtime_validation,
            rollback_context=rollback_context,
        )
        tx_dir = runtime_root() / "transactions"
        tx_dir.mkdir(parents=True, exist_ok=True)
        tx_path = tx_dir / f"{transaction_id}.json"
        save_artifact(tx_path, transaction_artifact)
        self.state.create_transaction(session_id, None, "restore", str(tx_path), transaction_id=transaction_id,
                                      conversation_id=self.conversation_id, owner_revision=session.get("owner_revision", 0),
                                      expected_finished_save=finished_receipt)
        approval_window = self._try_launch_approval(transaction_id, owner_revision=session.get("owner_revision", 0))
        return {
            "transaction_id": transaction_id,
            "session_id": session_id,
            "state": "awaiting_approval",
            "statement_count": len(transaction_artifact["statements"]),
            "rollback_confirmation_required": rollback_context is not None,
            "write_executed": False,
            "approval_granted": False,
            **approval_window,
            "runtime_validation": runtime_validation,
            "manual_publication_required": True,
        }

    def verify_saved_draft(self, session_id: str) -> dict[str, Any]:
        from .execution_lock import execution_lock

        session = self._owned_session(session_id)
        if not session.get("transaction_id"):
            raise EditorServiceError("Session has no write or restore transaction")
        transaction = self.state.get_transaction(session["transaction_id"])
        if transaction["state"] in {"executing", "failed", "saved_state_pending"}:
            result = self.recover_edit_session(session_id)
            if result["outcome"] != "saved":
                return result
        # Do not race the approval worker's automatic post-commit completion.
        with execution_lock(transaction["artifact_path"]):
            return self._verify_saved_draft(session_id)

    @staticmethod
    def _saved_publication_target(session, transaction, receipt):
        baseline = session["baseline"]
        publication_evidence = None
        if receipt:
            try:
                artifact = load_artifact(transaction["artifact_path"])
                validate_transaction_artifact(artifact)
                require_write_business_review(artifact)
                publication_evidence = saved_publication_evidence(session, transaction, artifact, receipt, baseline)
            except (OSError, TransactionPlanError, ValueError, TypeError, KeyError):
                pass
        return publication_target(action_context(baseline), session, evidence=publication_evidence)

    def _verify_saved_draft(self, session_id: str) -> dict[str, Any]:
        from .execution_evidence import draft_target_state, execution_evidence
        session = self._owned_session(session_id)
        transaction = self.state.get_transaction(session["transaction_id"])
        observation = self.state.execution_observation(transaction["id"])
        evidence = execution_evidence(transaction, observation=observation)
        receipt = saved_verification(session, transaction)
        if receipt:
            evidence["last_observed_matches"] = {"baseline": evidence.get("current_matches_baseline"),
                                                 "candidate": evidence.get("current_matches_candidate")}
            evidence.update(current_matches_baseline=None, current_matches_candidate=None)
            return {**evidence, "verified": True, "design_id": session["design_id"], "ref_id": session["ref_id"],
                    "content_hash": receipt["content_hash"], "relation_hash": receipt["relation_hash"],
                    "saved_verification": receipt, "current_draft_rechecked": False,
                    "verification_scope": "historical_committed_snapshot" if evidence["executed"] else "historical_snapshot_only",
                    "session_released": True, "transaction_kind": transaction["kind"],
                    "runtime_finalized": False, "manual_publication_required": True,
                    "look_graph_review": self._graph_review(session, transaction),
                    **publication_details([self._saved_publication_target(session, transaction, receipt)])}
        if session["state"] == "finished" and transaction["state"] == "saved":
            return {**evidence, "verified": True, "session_released": True, "design_id": session["design_id"],
                    "ref_id": session["ref_id"], "verification_scope": "previously_finished_session",
                    "current_draft_rechecked": False, "runtime_finalized": False,
                    "manual_publication_required": True,
                    "look_graph_review": self._graph_review(session, transaction),
                    **publication_details([action_context(session["baseline"])])}
        _, _, repository, _, _ = self._components()
        if transaction["state"] != "saved":
            raise EditorServiceError(f"Transaction is not fully saved: {transaction['state']}")
        artifact = load_artifact(transaction["artifact_path"])
        validate_transaction_artifact(artifact)
        if artifact["session_id"] != session_id or artifact["design_id"] != session["design_id"]:
            raise EditorServiceError("Saved transaction identity does not match the session")
        with repository.database.write_transaction(
            isolation_level="REPEATABLE READ" if artifact.get("expected_language_rows") else "READ COMMITTED",
        ) as database_session:
            current = repository.load_draft_by_id(session["design_id"], for_update=True, session=database_session)
            target_state = draft_target_state(current, session["design_id"], session["ref_id"])
            if target_state != "active_unpublished":
                raise self._evidence_error("current_draft_identity_unverified" if target_state == "unknown" else "draft_baseline_changed",
                    "Saved target is no longer a verified active unpublished draft", {"session_id": session_id, "target_state": target_state})
            if current["content_hash"] != artifact["new_content_hash"]:
                raise EditorServiceError("Saved draft hash does not match the approved transaction")
            relations = repository._relations(session["design_id"], database_session, for_update=True)
            relation_hash = relation_snapshot_hash(relations)
            if relation_hash != artifact["expected_relation_hash"]:
                raise EditorServiceError("Saved relation snapshot does not match the approved transaction")
            language_rows = repository.language_rows(artifact.get("expected_language_rows") or [], database_session)
            if language_rows != artifact.get("expected_language_rows", []):
                raise EditorServiceError("Saved multilingual rows do not match the approved transaction")
        evidence = execution_evidence(transaction, artifact, observation)
        evidence.update({"verification_scope": "current_draft_snapshot", "current_matches_candidate": True,
                         "current_matches_baseline": current["content_hash"] == artifact["old_content_hash"]
                         and relation_hash == artifact.get("old_relation_hash") and not language_rows,
                         "multilingual_rows_match_candidate": language_rows == artifact.get("expected_language_rows", []),
                         "content_hash": current["content_hash"], "relation_hash": relation_hash,
                         "design_id": session["design_id"]})
        self.state.record_execution_observation(transaction["id"], evidence)
        self.state.update_session(session_id, "verified", conversation_id=self.conversation_id,
                                  owner_revision=session.get("owner_revision", 0), expected_states=("saved", "verified"),
                                  expected_transaction_id=transaction["id"])
        return {
            **evidence,
            "verified": True,
            "design_id": session["design_id"],
            "ref_id": session["ref_id"],
            "content_hash": current["content_hash"],
            "relation_hash": relation_hash,
            "current_draft_rechecked": True,
            "transaction_kind": transaction["kind"],
            "runtime_finalized": False,
            "runtime_mode": "existing_backend_lazy_compile_after_manual_publish",
            "manual_publication_required": True,
        }

    def finish_edit_session(self, session_id: str) -> dict[str, Any]:
        from .execution_evidence import execution_evidence
        session = self._owned_session(session_id)
        if session["state"] in {"locked", "finished"} and self.state.finish_no_changes(
                session_id, conversation_id=self.conversation_id, owner_revision=session.get("owner_revision", 0),
                require_no_checkpoint=True):
            return {"session_id": session_id, "finished": True, "session_released": True,
                    "completion_kind": "empty_session", "empty_session": True,
                    "executed": False, "write_executed": False, "verified": False,
                    "current_draft_rechecked": False, **publication_details([]),
                    "backups_retained": True, "audit_retained": True,
                    "message": "空编辑会话已结束并释放本地占用；没有计划、审批或保存，不代表业务草稿已验证。"}
        if session["state"] not in {"verified", "finished"}:
            raise EditorServiceError("Session must be verified before it can be finished")
        transaction = self.state.get_transaction(session["transaction_id"]) if session.get("transaction_id") else {}
        observation = self.state.execution_observation(transaction["id"]) if transaction else None
        evidence = execution_evidence(transaction, observation=observation)
        if session["state"] == "verified":
            if (transaction.get("state") == "saved" and isinstance(observation, dict)
                    and observation.get("content_hash") and observation.get("relation_hash")):
                self.state.finish_verified_save(transaction["id"], content_hash=observation["content_hash"],
                    relation_hash=observation["relation_hash"], conversation_id=self.conversation_id,
                    owner_revision=session.get("owner_revision", 0))
            else:
                self.state.update_session(session_id, "finished", conversation_id=self.conversation_id,
                                          owner_revision=session.get("owner_revision", 0), expected_states=("verified",),
                                          expected_transaction_id=session.get("transaction_id"))
        completed = {**session, "state": "finished"}
        if transaction and session["state"] == "verified":
            transaction = self.state.get_transaction(transaction["id"])
        saved = saved_verification(completed, transaction) if transaction else None
        evidence["last_observed_matches"] = {"baseline": evidence.get("current_matches_baseline"),
                                             "candidate": evidence.get("current_matches_candidate")}
        evidence.update({"current_draft_rechecked": False, "current_matches_baseline": None,
                         "current_matches_candidate": None,
                         "verification_scope": "historical_committed_snapshot" if evidence["executed"] else "historical_snapshot_only"})
        return {
            **evidence,
            "finished": True,
            "look_graph_review": self._graph_review(completed, transaction),
            **publication_details([self._saved_publication_target(completed, transaction, saved)]),
            "manual_publication_required": True,
            "action_code": session["action_code"],
            "action_name": session["action_name"],
            "ref_id": session["ref_id"],
            "message": (
                "Draft data and relations were verified. No backend endpoint, Redis key, DLL, or PDB was changed by "
                "the editor. Inspect the canvas in ActionDesign and publish manually if accepted; the existing "
                "publish path clears its cache and the existing runtime lazily compiles C# on first use."
            ),
        }

    def inspect_session_cancellation(self, session_id: str) -> dict[str, Any]:
        snapshot = self.state.cancellation_snapshot(session_id, conversation_id=self.conversation_id)
        session = snapshot["session"]
        try:
            self.state._require_chat_cancellable(snapshot)
            reason = None
        except StateError as exc:
            reason = str(exc)
        release_available = session["state"] in ACTIVE_STATES
        local_release = {"available": release_available,
                "fingerprint": sha256_json({"release_local_session": snapshot["fingerprint"]}) if release_available else None,
                "requires_user_confirmation": release_available, "requires_idle_executor": True,
                "reason": None if release_available else "会话已经结束，无需释放。",
                "meaning": "保留数据库当前内容，只归档并释放本地流程；不核对或标记保存成功。旧审批不能复用。",
                "backup_id": session["backup_id"],
                "transactions": [{key: row[key] for key in ("id", "kind", "state")} for row in snapshot["transactions"]]}
        return {"session_id": session_id, "action_name": session["action_name"], "action_code": session["action_code"],
                "session_state": session["state"], "cancellable": reason is None, "reason": reason,
                "plans": [{key: row[key] for key in ("id", "status")} for row in snapshot["plans"]
                          if row["status"] in {"ready", "blocked", "frozen"}],
                "approvals": [{key: row[key] for key in ("id", "state")} for row in snapshot["transactions"]
                              if row["state"] == "awaiting_approval"],
                "cancellation_fingerprint": snapshot["fingerprint"] if reason is None else None,
                "requires_user_confirmation": reason is None, "write_executed": False,
                "local_release": local_release,
                "message": "取消会使以上未执行计划和审批失效并释放本地会话；保留当前业务数据、备份和历史记录。"}

    def release_local_session(self, session_id: str, recovery_fingerprint: str, user_confirmation: str) -> dict[str, Any]:
        if (not isinstance(user_confirmation, str) or not user_confirmation.strip() or len(user_confirmation) > 2000
                or not isinstance(recovery_fingerprint, str) or len(recovery_fingerprint) != 64):
            raise EditorServiceError("先展示本地释放范围与未核验含义，再取得用户明确确认；需要确认原文和对应指纹。")
        snapshot = self.state.cancellation_snapshot(session_id, conversation_id=self.conversation_id)
        if sha256_json({"release_local_session": snapshot["fingerprint"]}) != recovery_fingerprint:
            raise EditorServiceError("会话、计划或审批已变化，请重新展示释放范围并取得用户确认。")
        session = snapshot["session"]
        result = archive_edit_session(session_id, state=self.state, conversation_id=self.conversation_id,
            owner_revision=session["owner_revision"], expected_snapshot=session,
            expected_fingerprint=snapshot["fingerprint"], user_confirmation=user_confirmation)
        return {**result, "write_executed": False, "backups_retained": True, "audit_retained": True,
                "retry_requires_new_plan": True,
                "message": "已按用户确认保留当前数据并释放本地流程。原执行结果未核验，旧审批不能再执行。"}

    def cancel_unexecuted_session(self, session_id: str, cancellation_fingerprint: str, user_confirmation: str) -> dict[str, Any]:
        from contextlib import ExitStack
        from .execution_lock import execution_lock
        if (not isinstance(user_confirmation, str) or not user_confirmation.strip() or len(user_confirmation) > 2000
                or not isinstance(cancellation_fingerprint, str) or len(cancellation_fingerprint) != 64):
            raise EditorServiceError("先展示具体取消范围，再取得用户明确同意；需要确认原文和对应的取消指纹。")
        snapshot = self.state.cancellation_snapshot(session_id, conversation_id=self.conversation_id)
        if snapshot["fingerprint"] != cancellation_fingerprint:
            raise EditorServiceError("会话、计划或审批已变化，请重新展示取消范围并取得用户确认。")
        self.state._require_chat_cancellable(snapshot)
        with ExitStack() as locks:
            for transaction in snapshot["transactions"]:
                if transaction["state"] == "awaiting_approval":
                    locks.enter_context(execution_lock(transaction["artifact_path"]))
            self.state.abort_session(session_id, conversation_id=self.conversation_id,
                                     owner_revision=snapshot["session"]["owner_revision"],
                                     expected_fingerprint=cancellation_fingerprint, user_confirmation=user_confirmation)
        return {"session_id": session_id, "cancelled": True, "session_released": True,
                "write_executed": False, "backups_retained": True, "audit_retained": True,
                "message": "已按用户确认取消未执行计划和审批并释放本地会话；业务数据和备份保留。旧审批不能再执行。"}

    def abort_edit_session(self, session_id: str) -> dict[str, Any]:
        from .ui_launch import launch_window
        session = self._owned_session(session_id, include_baseline=False, check_database=False)
        if session["state"] not in {"locked", "planned", "awaiting_approval", "restore_pending", "saved", "saved_state_pending", "verified"}:
            raise EditorServiceError("会话已经结束，无需释放占用。")
        plugin_root = Path(__file__).resolve().parents[2]
        python = Path(sys.executable)
        pythonw = python.with_name("pythonw.exe")
        try:
            startup = launch_window(executable=pythonw if pythonw.exists() else python,
                script=plugin_root / "scripts" / "abort_session_app.py",
                arguments=[session_id, self.conversation_id, str(session.get("owner_revision", 0))], cwd=plugin_root,
                launch_key=f"session-handling:{session_id}:{self.conversation_id}:{session.get('owner_revision', 0)}")
        except OSError as exc:
            startup = {"window_opened": False, "window_starting": False, "startup_status": "failed", "window_error": str(exc)}
        return {"aborted": False, "session_id": session_id,
                "confirmation_window_opened": startup.get("window_opened") is True,
                "confirmation_window_starting": startup.get("window_starting") is True,
                "window_startup": startup, "handling_options": self._handling_options(session),
                "message": "请选择继续处理或释放本地流程；窗口打不开时可先查看聊天取消或本地释放范围。"}
