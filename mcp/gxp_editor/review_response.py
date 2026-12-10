"""Small transport responses; complete bound evidence remains in plan artifacts."""
from __future__ import annotations

import json
from copy import deepcopy
from .value_transport import field_value, value_page, value_summary
from .evidence_guidance import guidance


def evidence_summary(evidence):
    """Bound transport metadata without altering the complete approval evidence."""
    result = {}
    for key, value in (evidence or {}).items():
        if isinstance(value, (list, dict)):
            result[key + "_count"] = len(value)
        elif isinstance(value, str):
            result[key] = value[:1000]
        elif value is None or type(value) in (bool, int, float):
            result[key] = value
    return result


def review_response(review, plan_id, detail="summary", *, conversation_id=""):
    if detail not in {"summary", "full"}:
        raise ValueError("response_detail must be summary or full")
    critical = review.get("critical_review") or {}
    business_rules = review.get("business_rule_review") or {}
    issues = []
    for section, rows in (("readability", (review.get("readability") or {}).get("findings", [])),
                          ("canvas_checks", review.get("canvas_checks", [])),
                          ("critical_checks", critical.get("checks", [])),
                          ("business_rules", business_rules.get("changes", [])),
                          ("changes", review.get("changes", [])),
                          ("requirements", review.get("requirements", [])),
                          ("scenarios", (review.get("scenarios") or {}).get("cases", []))):
        for index, row in enumerate(rows):
            evidence = row.get("candidate", {}) if section == "scenarios" else row
            if section == "business_rules" and evidence.get("status") == "blocked":
                scope = evidence.get("write_scope") or {}
                evidence = {**evidence, "status": "failed",
                            "reason": scope.get("reason") if scope.get("status") in {"failed", "unverified"}
                                      else evidence.get("reason")}
            if evidence.get("status") not in {"failed", "unverified", "warning"}:
                continue
            issues.append({"section": section, "index": index, "id": row.get("id"),
                           "status": evidence["status"], "reason": str(evidence.get("reason") or row.get("impact") or "")[:400],
                           **({"rule": row["rule"]} if section == "readability" else {}),
                           "target": deepcopy(row.get("target") or {key: row[key] for key in
                               ("group_key", "node_key", "field_path") if key in row})})
    issues.sort(key=lambda item: {"failed": 0, "unverified": 1, "warning": 2}[item["status"]])
    result = {"review_status": review["status"], "review_summary": deepcopy(review.get("summary") or {}),
              "report_id": plan_id, "report_sha256": review["review_sha256"],
              "review_issues": issues[:5], "additional_issue_count": max(0, len(issues) - 5),
              "evidence_tool": "read_plan_review", "scope_policy": review["spec"].get("scope_policy", "legacy_manual_review"),
              "edit_counts": deepcopy((review.get("edit_footprint") or {}).get("counts", {}))}
    cases = (review.get("scenarios") or {}).get("cases") or []
    configuration = review.get("canvas_checks") or []
    result["verification"] = {
        "configuration": "failed" if any(item.get("status") == "failed" for item in configuration)
                         else "passed" if configuration and all(item.get("status") == "passed" for item in configuration)
                         else "unverified",
        "business_review": review["status"],
        "offline_scenarios": {status: sum(case.get("candidate", {}).get("status") == status for case in cases)
                              for status in ("passed", "failed", "unverified")},
        "runtime": "unverified",
    }
    if critical:
        result["critical_review"] = {"state": "blocked" if review["status"] == "failed" else
            "pending_human_acknowledgment" if critical["gaps"] else "offline_evidence_recorded",
            "critical_check_failed": critical["failure_count"],
            "pending_acknowledgment_count": critical["pending_acknowledgment_count"],
            "next_read": {"tool": "read_plan_review", "arguments": {"plan_id": plan_id,
                "conversation_id": conversation_id, "section": "critical_gaps"}} if critical["gaps"] else None}
    if business_rules:
        result["business_rule_review"] = {key: business_rules[key] for key in
            ("schema_version", "status", "pending_confirmation_count", "blocked_count")}
        scopes = [(i, row) for i, row in enumerate(business_rules["changes"]) if row.get("write_scope")]
        if scopes:
            # Keep the existing compact response. Full, bound rows stay in business_rules.
            scopes.sort(key=lambda pair: pair[1]["write_scope"]["status"] == "passed")
            result["business_rule_review"]["write_scopes"] = [
                {"index": i, "node_key": row["node_key"], "status": row["write_scope"]["status"],
                 "reason": row["write_scope"]["reason"][:400]} for i, row in scopes[:3]]
            result["business_rule_review"]["write_scope_count"] = len(scopes)
        result["business_rule_review"]["next_read"] = {"tool": "read_plan_review", "arguments": {
            "plan_id": plan_id, "conversation_id": conversation_id, "section": "business_rules"}}
    if detail == "full":
        result["review_report"] = review
    if review["status"] in {"failed", "unverified"}:
        issue = issues[0] if issues else {"section": "summary", "index": 0}
        result.update(guidance("business_review_" + review["status"], "business_verification",
            next_read={"tool": "read_plan_review", "arguments": {"plan_id": plan_id,
                "conversation_id": conversation_id, "section": issue["section"], "offset": issue["index"], "limit": 1}},
            can_continue=("focused_readonly_investigation", "human_review") if review["status"] == "unverified"
                         else ("repair_from_immutable_baseline",),
            stop_reason="failed_review_blocks_approval" if review["status"] == "failed" else "business_evidence_unverified"))
    return result


def _row_summary(row):
    result, fields = {}, []
    identity = {"id", "title", "status", "reason", "group_key", "node_key", "field_path", "impact", "source", "rule", "requirement_id",
                "gap_id", "kind", "evidence_id"}
    for key, value in row.items():
        if key in identity and (value is None or type(value) in (bool, int, float) or type(value) is str and len(value) <= 240):
            result[key] = deepcopy(value)
        else:
            pointer = "/" + key.replace("~", "~0").replace("/", "~1")
            fields.append({"field_path": pointer, **value_summary(value)})
    for key in ("candidate", "baseline"):
        if type(row.get(key)) is dict and "status" in row[key]:
            result[key + "_status"] = row[key]["status"]
    result.update(fields=fields[:20], field_count=len(fields), more_fields=len(fields) > 20)
    return result


def review_page(review, section="summary", offset=0, limit=10, item_id="", *, detail="full",
                field_path="", value_offset=0, max_output_bytes=16384, plan_id="", conversation_id=""):
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 20:
        raise ValueError("Use offset >= 0 and limit between 1 and 20")
    if detail not in {"summary", "full"}:
        raise ValueError("detail must be summary or full")
    if type(max_output_bytes) is not int or not 1024 <= max_output_bytes <= 65536:
        raise ValueError("max_output_bytes must be between 1024 and 65536")
    if section == "summary":
        if field_path:
            raise ValueError("Select a report section and row before reading a field")
        return {"section": section, "summary": deepcopy(review["summary"]),
                "candidate_gate": deepcopy(review["candidate_gate"]), "status": review["status"]}
    collections = {"requirements": review["requirements"], "changes": review["changes"],
                   "scenarios": review["scenarios"]["cases"], "canvas_checks": review.get("canvas_checks", []),
                   "critical_checks": (review.get("critical_review") or {}).get("checks", []),
                   "critical_gaps": (review.get("critical_review") or {}).get("gaps", []),
                   "business_rules": (review.get("business_rule_review") or {}).get("changes", []),
                   "readability": (review.get("readability") or {}).get("findings", []),
                   "edit_footprint": (review.get("edit_footprint") or {}).get("changes", []),
                   "spec": [review["spec"]]}
    if section not in collections:
        raise ValueError("section must be summary, requirements, changes, scenarios, canvas_checks, critical_checks, critical_gaps, business_rules, readability, edit_footprint or spec")
    rows = collections[section]
    if item_id:
        rows = [row for row in rows if row.get("id", row.get("gap_id")) == item_id]

    def next_read(**updates):
        arguments = {"section": section, "offset": offset, "limit": limit, "item_id": item_id,
                     "detail": detail, "field_path": field_path, "value_offset": value_offset,
                     "max_output_bytes": max_output_bytes, "conversation_id": conversation_id, **updates}
        if plan_id:
            arguments["plan_id"] = plan_id
        return {"tool": "read_plan_review", "arguments": arguments,
                **({} if plan_id else {"reuse_original_arguments": True})}

    if field_path:
        if max_output_bytes < 2048:
            raise ValueError("Field continuation requires max_output_bytes >= 2048")
        if offset >= len(rows):
            raise ValueError("The selected report row does not exist")
        if item_id and len(rows) != 1:
            raise ValueError("item_id must identify exactly one report row")
        row = rows[offset]
        metadata = {"section": section, "item_id": row.get("id"), "row_offset": offset, "field_path": field_path}
        continuation = guidance("review_field_incomplete", "business_verification",
            next_read=next_read(value_offset=0), stop_reason="required_report_fragment_unread")
        overhead = (len(json.dumps(metadata, ensure_ascii=False).encode("utf-8"))
                    + len(json.dumps(continuation, ensure_ascii=False).encode("utf-8")) + 512)
        if max_output_bytes - overhead < 1024:
            raise ValueError("Byte budget is too small for this report field; request a larger max_output_bytes")
        page = value_page(field_value(row, field_path), offset=value_offset, max_output_bytes=max_output_bytes - overhead)
        result = {**metadata, **page, "max_output_bytes": max_output_bytes}
        if not page.get("complete"):
            result.update(guidance("review_field_incomplete", "business_verification",
                next_read=next_read(value_offset=page["next_offset"]) if page.get("next_offset") is not None else None,
                stop_reason="required_report_fragment_unread" if page.get("next_offset") is not None
                            else "verify_fragment_assembly"))
        return result
    page = []

    def response(items):
        continuation = offset + len(items)
        return {"section": section, "items": items, "offset": offset, "total": len(rows), "detail": detail,
                "next_offset": continuation if continuation < len(rows) else None}

    for row in rows[offset:offset + limit]:
        if detail == "summary":
            row = _row_summary(row)
        # Full rows are exact, never truncated; their explicit byte budget has
        # the same meaning as summary/field requests. Leave room for the outer
        # plan identity and transport observations.
        candidate = response([*page, row])
        if len(json.dumps(candidate, ensure_ascii=False).encode("utf-8")) > max_output_bytes - 512:
            if not page:
                return {**response([]), "next_offset": None, "complete": False,
                        "oversized_item": {"index": offset, "id": row.get("id"),
                                           "bytes": len(json.dumps(row, ensure_ascii=False).encode("utf-8"))},
                        "next_read": next_read(detail="summary", limit=1, max_output_bytes=max(16384, max_output_bytes)),
                        "hint": "Use this section/row with field_path and value_offset for bounded exact evidence. Complete evidence remains in the plan and formal approval window; open_plan_review(response_detail='full') is only for an explicitly requested standalone preview."}
            break
        page.append(deepcopy(row))
    return response(page)
