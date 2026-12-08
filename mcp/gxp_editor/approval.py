from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .config import EditorConfig, approval_secret
from .hashing import canonical_json, normalized_relation_rows, sha256_json
from .single_row_checker import check_statement_list


class ApprovalError(RuntimeError):
    pass


def statement_hash(statement: dict[str, Any]) -> str:
    return sha256_json(
        {
            "id": statement["id"],
            "sql": statement["sql"],
            "params": statement["params"],
            "expected_rows": statement["expected_rows"],
            "design_id": statement["design_id"],
            "old_hash": statement["old_hash"],
            "new_hash": statement["new_hash"],
        }
    )


def transaction_binding_hash(artifact: dict[str, Any]) -> str:
    binding = {
            "transaction_id": artifact.get("transaction_id"),
            "session_id": artifact.get("session_id"),
            "plan_id": artifact.get("plan_id"),
            "kind": artifact.get("kind"),
            "design_id": artifact.get("design_id"),
            "ref_id": artifact.get("ref_id"),
            "action_code": artifact.get("action_code"),
            "old_content_hash": artifact.get("old_content_hash"),
            "new_content_hash": artifact.get("new_content_hash"),
            "baseline_last_modification_time": artifact.get("baseline_last_modification_time"),
            "desired_last_modification_time": artifact.get("desired_last_modification_time"),
            "desired_design": artifact.get("desired_design"),
            "expected_relation_rows": artifact.get("expected_relation_rows"),
            "expected_relation_hash": artifact.get("expected_relation_hash"),
            "database_safety": artifact.get("database_safety"),
            "runtime_validation": artifact.get("runtime_validation"),
            "compiler_evidence": artifact.get("compiler_evidence"),
            "statement_hashes": [item.get("statement_hash") for item in artifact.get("statements") or []],
            "created_at": artifact.get("created_at"),
        }
    # Keep old signed artifacts verifiable; new snapshots bind recovery evidence.
    if "old_relation_hash" in artifact:
        binding["old_relation_hash"] = artifact["old_relation_hash"]
    if "business_review" in artifact:
        binding["business_review"] = artifact["business_review"]
    if "action_context" in artifact:
        binding["action_context"] = artifact["action_context"]
    if "rollback_context" in artifact:
        binding["rollback_context"] = artifact["rollback_context"]
    # Earlier signed transactions predate language inserts. Bind both the
    # reviewed translation rows and insert statements when this field exists.
    if "expected_language_rows" in artifact:
        binding["expected_language_rows"] = artifact["expected_language_rows"]
    if "multilingual_entries" in artifact:
        binding["multilingual_entries"] = artifact["multilingual_entries"]
    return sha256_json(binding)


def approval_is_current(artifact: dict[str, Any], statement: dict[str, Any]) -> bool:
    approval = (artifact.get("approvals") or {}).get(statement["id"]) or {}
    try:
        now = datetime.now()
        if (datetime.fromisoformat(approval["expires_at"]) < now
                or approval.get("statement_hash") != statement_hash(statement)
                or approval.get("transaction_hash") != artifact.get("transaction_hash")
                or artifact.get("transaction_hash") != transaction_binding_hash(artifact)):
            return False
        rules = business_rule_changes(artifact)
        if any(row["status"] == "blocked" for row in rules):
            return False
        if rules:
            receipts = artifact.get("business_rule_confirmations")
            if (not isinstance(receipts, dict) or set(receipts) != {row["id"] for row in rules}
                    or approval.get("business_rule_confirmations_sha256") != sha256_json(receipts)
                    or any(datetime.fromisoformat(item["expires_at"]) < now for item in receipts.values())):
                return False
        gaps = critical_gaps(artifact)
        if not gaps:
            return True
        receipts = artifact.get("critical_acknowledgments")
        return (isinstance(receipts, dict)
                and set(receipts) == {gap["gap_id"] for gap in gaps}
                and approval.get("critical_ack_sha256") == sha256_json(receipts)
                and all(datetime.fromisoformat(item["expires_at"]) >= now for item in receipts.values()))
    except (ApprovalError, KeyError, TypeError, ValueError):
        return False


def approval_signature(config: EditorConfig, artifact: dict[str, Any], statement: dict[str, Any], expires_at: str) -> str:
    payload = canonical_json(
        {
            "transaction_id": artifact["transaction_id"],
            "transaction_hash": artifact["transaction_hash"],
            "statement_hash": statement_hash(statement),
            "expires_at": expires_at,
            **({"critical_ack_sha256": sha256_json(artifact.get("critical_acknowledgments"))}
               if critical_gaps(artifact) else {}),
            **({"business_rule_confirmations_sha256": sha256_json(artifact.get("business_rule_confirmations"))}
               if ((artifact.get("business_review") or {}).get("business_rule_review") or {}).get("changes") else {}),
        }
    )
    return hmac.new(approval_secret(config).encode(), payload.encode(), hashlib.sha256).hexdigest()


def approve_statement(config: EditorConfig, artifact: dict[str, Any], statement_id: str) -> dict[str, Any]:
    check_statement_list(artifact.get("statements"))
    verify_critical_acknowledgments(config, artifact)
    verify_business_rule_confirmations(config, artifact)
    statement = next((item for item in artifact["statements"] if item["id"] == statement_id), None)
    if not statement:
        raise ApprovalError(f"Statement {statement_id!r} was not found")
    now = datetime.now()
    expires_at = (now + timedelta(minutes=config.approval_ttl_minutes)).isoformat(timespec="seconds")
    approval = {
        "approved_at": now.isoformat(timespec="seconds"),
        "expires_at": expires_at,
        "transaction_hash": artifact.get("transaction_hash"),
        "statement_hash": statement_hash(statement),
        "signature": approval_signature(config, artifact, statement, expires_at),
        **({"critical_ack_sha256": sha256_json(artifact["critical_acknowledgments"])}
           if critical_gaps(artifact) else {}),
        **({"business_rule_confirmations_sha256": sha256_json(artifact["business_rule_confirmations"])}
           if business_rule_changes(artifact) else {}),
    }
    artifact.setdefault("approvals", {})[statement_id] = approval
    return approval


def verify_rollback_source(config: EditorConfig, artifact: dict[str, Any]) -> None:
    """Keep rollback's desired snapshot bound to its original signed backup."""
    from .backup import BackupError, BackupStore
    from .state import StateError, StateStore, assert_session_database_scope

    context = artifact["rollback_context"]
    try:
        state = StateStore()
        session = state.get_session(context["source_session_id"])
        source = state.get_transaction(context["source_transaction_id"])
        assert_session_database_scope(session, config.database)
        message = json.loads(source.get("message") or "{}")
        receipt = message.get("saved_verification") if isinstance(message, dict) else None
        if (session["id"] != artifact["session_id"]
                or session["design_id"] != artifact["design_id"] or session["ref_id"] != artifact["ref_id"]
                or session["backup_id"] != context["source_backup_id"] or session.get("queue_id")
                or source["session_id"] != session["id"] or source["kind"] != "write" or source["state"] != "saved"
                or not isinstance(receipt, dict)
                or receipt.get("scope") not in {"committed_draft_snapshot", "current_draft_snapshot"}
                or receipt.get("design_id") != session["design_id"] or not receipt.get("verified_at")
                or receipt.get("content_hash") != context["source_content_hash"]
                or receipt.get("relation_hash") != context["source_relation_hash"]):
            raise ApprovalError("Rollback source is not the verified Write save for this session and backup")
        backup = BackupStore(integrity_key=approval_secret(config)).load(session["ref_id"], session["backup_id"])
        manifest, original = backup["manifest"], backup["design.json"]
        relations = normalized_relation_rows(backup["relations.json"])
        baseline = session["baseline"]
        if (manifest.get("backup_id") != context["source_backup_id"]
                or manifest.get("design_id") != artifact["design_id"] or manifest.get("ref_id") != artifact["ref_id"]
                or manifest.get("content_hash") != baseline.get("content_hash")
                or normalized_relation_rows(baseline.get("relations") or []) != relations):
            raise ApprovalError("Rollback source backup does not match its original session")
        desired = {key: original.get(key) or "" for key in ("data", "js_code", "csharp_code")}
        if (artifact["desired_design"] != desired
                or artifact["desired_last_modification_time"] != str(original["last_modification_time"])
                or artifact["new_content_hash"] != manifest["content_hash"]
                or artifact["expected_relation_rows"] != relations):
            raise ApprovalError("Rollback target differs from its signed original backup")
    except (BackupError, StateError, OSError, KeyError, TypeError, ValueError) as exc:
        raise ApprovalError(f"Rollback source backup verification failed: {exc}") from exc


def approve_rollback_batch(config: EditorConfig, artifact: dict[str, Any]) -> None:
    """Sign every one-row statement after the rollback-only confirmation action."""
    from .transaction import validate_transaction_artifact
    if artifact.get("kind") != "restore" or not isinstance(artifact.get("rollback_context"), dict):
        raise ApprovalError("Single-confirmation approval is limited to verified rollback transactions")
    validate_transaction_artifact(artifact)
    check_statement_list(artifact.get("statements"))
    verify_critical_acknowledgments(config, artifact)
    verify_rollback_source(config, artifact)
    for statement in artifact["statements"]:
        approve_statement(config, artifact, statement["id"])
    _verify_approval_signatures(config, artifact)


def verify_approvals(config: EditorConfig, artifact: dict[str, Any]) -> None:
    if artifact.get("transaction_hash") != transaction_binding_hash(artifact):
        raise ApprovalError("Transaction metadata changed after approval planning")
    verify_critical_acknowledgments(config, artifact)
    verify_business_rule_confirmations(config, artifact)
    _verify_approval_signatures(config, artifact)
    if artifact.get("rollback_context") is not None:
        from .transaction import validate_transaction_artifact
        validate_transaction_artifact(artifact)
        verify_rollback_source(config, artifact)


def _verify_approval_signatures(config: EditorConfig, artifact: dict[str, Any]) -> None:
    approvals = artifact.get("approvals") or {}
    now = datetime.now()
    for statement in artifact.get("statements") or []:
        approval = approvals.get(statement["id"])
        if not approval:
            raise ApprovalError(f"Statement {statement['id']} has not been approved")
        if approval.get("statement_hash") != statement_hash(statement):
            raise ApprovalError(f"Statement {statement['id']} changed after approval")
        if approval.get("transaction_hash") != artifact.get("transaction_hash"):
            raise ApprovalError(f"Transaction metadata changed after approval for statement {statement['id']}")
        if critical_gaps(artifact) and approval.get("critical_ack_sha256") != sha256_json(artifact["critical_acknowledgments"]):
            raise ApprovalError(f"Critical acknowledgments changed after approval for statement {statement['id']}")
        if business_rule_changes(artifact) and approval.get("business_rule_confirmations_sha256") != sha256_json(artifact["business_rule_confirmations"]):
            raise ApprovalError(f"Business rule confirmations changed after approval for statement {statement['id']}")
        expires_at = str(approval.get("expires_at") or "")
        if not expires_at or datetime.fromisoformat(expires_at) < now:
            raise ApprovalError(f"Approval expired for statement {statement['id']}")
        expected = approval_signature(config, artifact, statement, expires_at)
        if not hmac.compare_digest(expected, str(approval.get("signature") or "")):
            raise ApprovalError(f"Approval signature is invalid for statement {statement['id']}")


def critical_gaps(artifact):
    return ((artifact.get("business_review") or {}).get("critical_review") or {}).get("gaps", [])


def business_rule_changes(artifact):
    """Return independently derived changes, not assistant-supplied confirmation flags."""
    if artifact.get("kind") != "write":
        return []
    review = (artifact.get("business_review") or {}).get("business_rule_review")
    if not isinstance(review, dict) or review.get("schema_version") != 1:
        raise ApprovalError("业务规则变更复核证据缺失，请重新生成计划。")
    changes = review.get("changes")
    if not isinstance(changes, list) or any(
            not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"]
            or row.get("status") not in {"pending_confirmation", "blocked"} for row in changes):
        raise ApprovalError("业务规则变更清单无效，请重新生成计划。")
    pending = sum(row["status"] == "pending_confirmation" for row in changes)
    blocked = len(changes) - pending
    expected_status = "blocked" if blocked else "pending_confirmation" if pending else "not_required"
    if (len({row["id"] for row in changes}) != len(changes)
            or review.get("pending_confirmation_count") != pending or review.get("blocked_count") != blocked
            or review.get("status") != expected_status):
        raise ApprovalError("业务规则变更清单与复核状态不一致，请重新生成计划。")
    return changes


def _business_rule_signature(secret, artifact, row, expires_at):
    payload = canonical_json({"purpose": "business_rule_confirmation_v1", "rule_id": row["id"],
        "rule_sha256": sha256_json(row), "transaction_id": artifact["transaction_id"],
        "transaction_hash": artifact["transaction_hash"], "candidate_content_hash": artifact.get("new_content_hash"),
        "expires_at": expires_at})
    return hmac.new(secret, payload.encode(), hashlib.sha256).hexdigest()


def confirm_business_rules(config, artifact, rule_ids):
    """Sign every rule in one frozen review after the batch control is confirmed."""
    rows = business_rule_changes(artifact)
    if any(row["status"] == "blocked" for row in rows):
        raise ApprovalError("业务规则变更包含禁止项，不能通过人工勾选放行。")
    expected = {row["id"] for row in rows}
    if set(rule_ids) != expected or len(rule_ids) != len(expected):
        raise ApprovalError("请统一确认本批全部业务规则变更后再批准 SQL。")
    if artifact.get("transaction_hash") != transaction_binding_hash(artifact):
        raise ApprovalError("业务规则或候选内容已改变，请重新规划。")
    if not rows:
        return
    secret = approval_secret(config).encode()
    expires = (datetime.now() + timedelta(minutes=config.approval_ttl_minutes)).isoformat(timespec="seconds")
    artifact["approvals"] = {}
    artifact["business_rule_confirmations"] = {
        row["id"]: {"expires_at": expires, "signature": _business_rule_signature(secret, artifact, row, expires)}
        for row in rows
    }


def verify_business_rule_confirmations(config, artifact):
    rows = business_rule_changes(artifact)
    if artifact.get("kind") == "write" and artifact.get("transaction_hash") != transaction_binding_hash(artifact):
        raise ApprovalError("业务规则或候选内容已改变，请重新规划。")
    if any(row["status"] == "blocked" for row in rows):
        raise ApprovalError("业务规则变更包含禁止项，不能批准或执行。")
    expected = {row["id"] for row in rows}
    receipts = artifact.get("business_rule_confirmations", {})
    if not isinstance(receipts, dict) or set(receipts) != expected:
        raise ApprovalError("业务规则变更尚未获得人工统一确认。")
    secret = approval_secret(config).encode() if rows else None
    now = datetime.now()
    for row in rows:
        receipt = receipts[row["id"]]
        try:
            expires = receipt["expires_at"]
            valid = (set(receipt) == {"expires_at", "signature"} and datetime.fromisoformat(expires) >= now
                     and hmac.compare_digest(receipt["signature"], _business_rule_signature(secret, artifact, row, expires)))
        except (ValueError, TypeError, KeyError):
            valid = False
        if not valid:
            raise ApprovalError("业务规则确认已过期或不属于当前候选，请重新确认全部变更。")


def _critical_signature(config, artifact, gap_id, expires_at):
    payload = canonical_json({"purpose": "critical_review_ack_v1", "gap_id": gap_id,
        "transaction_id": artifact["transaction_id"], "transaction_hash": artifact["transaction_hash"],
        "expires_at": expires_at})
    return hmac.new(approval_secret(config).encode(), payload.encode(), hashlib.sha256).hexdigest()


def acknowledge_critical_gaps(config, artifact, gap_ids):
    """Called only by the local approval UI after independent human selections."""
    expected = {gap["gap_id"] for gap in critical_gaps(artifact)}
    if set(gap_ids) != expected or len(gap_ids) != len(expected):
        raise ApprovalError("Acknowledge each displayed critical gap before SQL approval")
    if not expected:
        return
    if artifact.get("transaction_hash") != transaction_binding_hash(artifact):
        raise ApprovalError("Transaction metadata changed after approval planning")
    artifact["approvals"] = {}
    expires = (datetime.now() + timedelta(minutes=config.approval_ttl_minutes)).isoformat(timespec="seconds")
    artifact["critical_acknowledgments"] = {
        gap_id: {"expires_at": expires, "signature": _critical_signature(config, artifact, gap_id, expires)}
        for gap_id in sorted(expected)
    }


def verify_critical_acknowledgments(config, artifact):
    expected = {gap["gap_id"] for gap in critical_gaps(artifact)}
    receipts = artifact.get("critical_acknowledgments", {})
    if not isinstance(receipts, dict) or set(receipts) != expected:
        raise ApprovalError("Every critical review gap must have a signed local acknowledgment")
    now = datetime.now()
    for gap_id, receipt in receipts.items():
        try:
            expires = receipt["expires_at"]
            valid = (set(receipt) == {"expires_at", "signature"}
                     and datetime.fromisoformat(expires) >= now
                     and hmac.compare_digest(receipt["signature"], _critical_signature(config, artifact, gap_id, expires)))
        except (ValueError, TypeError, KeyError):
            valid = False
        if not valid:
            raise ApprovalError("Critical review acknowledgment expired or does not match this transaction")


def load_artifact(path: str | Path) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def save_artifact(path: str | Path, artifact: dict[str, Any]) -> None:
    target = Path(path)
    temporary = target.with_suffix(target.suffix + ".tmp")
    temporary.write_text(json.dumps(artifact, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(target)
