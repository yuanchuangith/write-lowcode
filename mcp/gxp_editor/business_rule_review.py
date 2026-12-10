"""Derive human consent items from actual native canvases, never model labels."""
from __future__ import annotations

from copy import deepcopy
from functools import lru_cache
import json
from pathlib import Path
import subprocess

from .write_scope import model_readers, native_write, write_contexts, write_scope_check
from .hashing import canonical_json, design_content_hash, sha256_json


SCHEMA_VERSION = 1
_DISPLAY = {"title", "description", "x", "y", "width", "height", "selected", "style"}
_COMMENTS = {"CustomExt"}
_IF = {"IfCondition", "FlowIsComplate", "CurrentTaskIsComplate"}
_CONTROL = {"ExitAction", "ContinueLoop", "BreakLoop", "ThrowError", "Try", "Catch", "Finally", "EndTry"}
_MISSING = object()
_BASELINE_FIELDS = ("id", "ref_id", "data", "js_code", "csharp_code", "last_modification_time")
_IMPACTS = {
    "condition": ("分支判断或归属发生变化", "分支选择可能变化；请核对会被排除的有效场景以及条件不满足时的处置。"),
    "failure_or_exit": ("异常处理或退出行为发生变化", "失败的传播、跳过范围或后续步骤可能变化；请核对留错位置、成功标记及恢复方式。"),
    "call_or_timing": ("调用或执行时序发生变化", "调用对象、输入输出或等待关系可能变化；请核对直接调用方、异常接收方和后续步骤。"),
    "data_selection_or_write": ("数据选择或写入配置发生变化", "处理记录的范围、字段映射或状态可能变化；请核对正常及无匹配场景，避免漏处理或误写。"),
    "expression_or_configuration": ("表达式或执行参数发生变化", "计算值及依赖行为可能变化；当前检查未认定语义等价，需要核对输入、空值和失败结果。"),
    "group_contract": ("动作分组契约发生变化", "分组参数、执行语言或声明可能影响调用方；请核对现有调用和返回契约。"),
    "execution_order": ("既有节点的执行顺序发生变化", "校验、写入或异常发生的先后可能变化；请核对副作用与成功清理顺序。"),
    "shared_configuration": ("共享配置发生变化", "共享变量或配置的所有读取方可能受到影响；请核对实际使用范围和既有默认值。"),
}


def baseline_snapshot(design):
    """Keep the exact hash input so execution can independently rederive consent."""
    return {field: str(design.get(field) or (design.get("design_id") if field == "id" else "") or "")
            for field in _BASELINE_FIELDS}


def _canvas(design):
    value = json.loads(design["data"]) if "data" in design else deepcopy(design.get("data_json", design))
    if not isinstance(value, dict) or not isinstance(value.get("actionData"), list):
        raise ValueError("业务规则复核缺少原生画布。")
    return value


def _equal(before, after):
    if before is _MISSING or after is _MISSING:
        return before is after
    return canonical_json(before) == canonical_json(after)


def _parameter(value):
    if isinstance(value, list):
        return [_parameter(item) for item in value]
    if not isinstance(value, dict):
        return value
    # Only native selector/ParamInput labels are display-only. A business data
    # object with a field called 'label' or 'description' remains intact.
    display_label = "paramTypes" in value or "isActionSelect" in value
    return {key: _parameter(item) for key, item in value.items() if not (display_label and key == "label")}


def _node(node):
    if node.get("elementKey") in _COMMENTS:
        return None
    return {key: _parameter(value) for key, value in node.items() if key not in _DISPLAY and key != "key"}


def _groups(canvas):
    return {group["key"]: group for group in canvas["actionData"]}


def _nodes(group):
    return {node["key"]: node for node in group.get("data", []) if node.get("elementKey") not in _COMMENTS}


def _completed_nodes(group):
    """Only matched true branches of the native workflow-completion element."""
    stack, scopes = [], []
    nodes = group.get("data", [])
    for index, node in enumerate(nodes):
        kind = node.get("elementKey")
        if kind in _IF:
            stack.append([index, kind, None])
        elif kind in {"Else", "ElseIfCondition"} and stack:
            if stack[-1][2] is None:
                stack[-1][2] = index
        elif kind == "IfEnd" and stack:
            start, root, branch = stack.pop()
            if root == "FlowIsComplate":
                scopes.append((start + 1, branch if branch is not None else index))
    return {node["key"] for start, end in scopes for node in nodes[start:end]}


def _called_group(node):
    if node.get("elementKey") not in {"CallAction", "SetTimeout"}:
        return ""
    value = ((node.get("paramsValue") or {}).get("inputParams") or {}).get("actionName")
    return value.get("value", "") if isinstance(value, dict) else ""


def _execution_contexts(canvas):
    groups = _groups(canvas)
    scopes = {key: _completed_nodes(group) for key, group in groups.items()}
    # A completed-state predicate does not detach the page. Carry these two
    # facts separately, established only by native call and branch contracts.
    pending = [("main", False, False)] if "main" in groups else []
    # Native async invocation proves a conditional background path even when
    # the parent is an externally registered event group. It does not prove
    # that event has actually run, or that every caller is asynchronous.
    for key, group in groups.items():
        for node in group.get("data", []):
            inputs = (node.get("paramsValue") or {}).get("inputParams") or {}
            if node.get("elementKey") == "SetTimeout" or inputs.get("isAsync") is True:
                target = _called_group(node)
                if target in groups:
                    pending.append((target, True, node["key"] in scopes[key]))
    visited, contexts = set(), {}
    while pending:
        key, background, completed = pending.pop()
        if (key, background, completed) in visited:
            continue
        visited.add((key, background, completed))
        for node in groups[key].get("data", []):
            after_completion = completed or node["key"] in scopes[key]
            contexts.setdefault((key, node["key"]), set()).add((background, after_completion))
            target = _called_group(node)
            if target in groups:
                inputs = (node.get("paramsValue") or {}).get("inputParams") or {}
                detached = node.get("elementKey") == "SetTimeout" or inputs.get("isAsync") is True
                pending.append((target, background or detached, after_completion))
    return contexts


def _post_completion(contexts):
    return {key for key, facts in contexts.items() if (True, True) in facts}


def _throw_checks(groups, targets, frontend_root):
    from .readability import _expression_records
    findings, jobs = {}, {"js": [], "csharp": []}
    nodes_by_group = {}
    for group_key, node_key in targets:
        group = groups[group_key]
        if group_key not in nodes_by_group:
            nodes_by_group[group_key] = _nodes(group)
        node = nodes_by_group[group_key][node_key]
        if node.get("elementKey") == "ThrowError":
            findings[group_key, node_key] = "throw_expression"
            continue
        for path, code in _expression_records(node):
            # Cheap candidate selection only; the existing language parser,
            # not substring/regex matching, determines whether this is throw.
            if "throw" not in code and "\\u" not in code and "\\U" not in code:
                continue
            language = group.get("actionType", "csharp")
            jobs.setdefault(language, []).append({"group_key": group_key, "node_key": node_key,
                "field_path": path, "code": code, "inspection": "throw"})
    for language, selected in jobs.items():
        if not selected:
            continue
        try:
            if language == "csharp":
                from .readability_csharp import analyze_csharp
                rows = analyze_csharp(selected)
            elif language == "js":
                from .readability_csharp import _run
                output = _run(["node", "--max-old-space-size=128", str(Path(__file__).with_name("readability_ast.cjs")),
                               str(frontend_root or "")], payload=json.dumps(selected, ensure_ascii=True).encode("ascii"), timeout=4).stdout
                rows = json.loads(output)
                if not isinstance(rows, list) or any(not isinstance(row, dict) or row.get("rule") not in
                    {"throw_expression", "expression_unverified"} or row.get("status") != "failed" for row in rows):
                    raise ValueError("Invalid throw inspection response")
            else:
                raise ValueError("Unknown custom-code language")
            identities = {(job["group_key"], job["node_key"], job["field_path"]) for job in selected}
            for row in rows:
                if (row["group_key"], row["node_key"], row["field_path"]) not in identities:
                    raise ValueError("Throw inspection target mismatch")
                findings[row["group_key"], row["node_key"]] = row["rule"]
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            for job in selected:
                findings[job["group_key"], job["node_key"]] = "expression_unverified"
    return findings


def _kind(node):
    element = node.get("elementKey", "")
    if element in _CONTROL:
        return "failure_or_exit"
    if element in _IF | {"ElseIfCondition", "Else", "IfEnd"}:
        return "condition"
    if element in {"CallAction", "CallPublicAction", "SetTimeout", "CallInterface", "ComponentEvent"}:
        return "call_or_timing"
    if "Filter" in element or "Query" in element or "Data" in element:
        return "data_selection_or_write"
    return "expression_or_configuration"


def derive_business_rule_review(baseline_design, candidate_design, spec, *, frontend_root=None):
    baseline, candidate = _canvas(baseline_design), _canvas(candidate_design)
    old_groups, new_groups = _groups(baseline), _groups(candidate)
    old_contexts, new_contexts = _execution_contexts(baseline), _execution_contexts(candidate)
    old_post, new_post = _post_completion(old_contexts), _post_completion(new_contexts)
    scope_checks = {(r["target"]["group_key"], r["target"]["node_key"]): r
                    for r in spec.get("write_scope_checks", [])}

    @lru_cache(maxsize=None)
    def readers(model):
        return model_readers(baseline, candidate, model)

    rows = []
    touched = set()
    for key, group in new_groups.items():
        old_nodes, new_nodes = _nodes(old_groups.get(key, {})), _nodes(group)
        old_order = [item for item in old_nodes if item in new_nodes]
        new_order = [item for item in new_nodes if item in old_nodes]
        moved = {item for index, item in enumerate(new_order) if old_order[index] != item}
        for node_key, node in new_nodes.items():
            if ((key, node_key) in new_post and (node_key not in old_nodes or node_key in moved
                    or not _equal(_node(old_nodes[node_key]), _node(node)) or (key, node_key) not in old_post)):
                touched.add((key, node_key))
    throws = _throw_checks(new_groups, touched, frontend_root)

    def add(old, new, group_key, node_key="", path="", kind="expression_or_configuration", *, blocked=False, scope=None):
        old_present, new_present = old is not _MISSING, new is not _MISSING
        rules = [rule for rule in spec["requirements"] if any(
            target["group_key"] == group_key and (not target.get("node_key") or not node_key or target["node_key"] == node_key)
            for target in rule["targets"])]
        group = new_groups.get(group_key, old_groups.get(group_key, {}))
        node = next((item for item in group.get("data", []) if item["key"] == node_key), {})
        old_node = next((item for item in old_groups.get(group_key, {}).get("data", []) if item["key"] == node_key), {})
        new_node = next((item for item in new_groups.get(group_key, {}).get("data", []) if item["key"] == node_key), {})
        title = " / ".join(str(part) for part in (group.get("title") or group_key, node.get("title") or node_key) if part)
        change_summary, impact = _IMPACTS[kind]
        row = {"kind": kind, "title": title or path, "group_key": group_key, "node_key": node_key,
               "field_path": path, "before_present": old_present, "after_present": new_present,
               "before": deepcopy(old) if old_present else None, "after": deepcopy(new) if new_present else None,
               "status": "blocked" if blocked else "pending_confirmation",
               "reason": "流程结束后路径禁止新增、修改或迁入抛错出口；需在实际处理单元留错并隔离失败。" if blocked
                         else "实际执行配置发生变化；需求文本、范围授权和场景通过均不代替人工同意业务规则。",
               "requirement_ids": [rule["id"] for rule in rules],
               "source_text": "\n".join(rule["source_text"] for rule in rules),
               "explanation": "\n".join(rule["text"] for rule in rules),
               "change_summary": change_summary, "impact": impact,
               "before_description": str(old_node.get("description") or ""),
               "after_description": str(new_node.get("description") or ""),
               "execution_context": {"native_paths": [
                   {"background": background, "workflow_completed": completed}
                   for background, completed in sorted(new_contexts.get((group_key, node_key), set()))],
                   "external_workflow_context": "not_established_from_action_canvas"}}
        if scope:
            row["write_scope"] = scope
            if scope["status"] != "passed":
                row["status"] = "blocked"
                row["reason"] = scope["reason"]
        row["id"] = sha256_json({key: value for key, value in row.items() if key not in {"title", "reason", "source_text", "requirement_ids"}})
        rows.append(row)

    for key in dict.fromkeys([*old_groups, *new_groups]):
        old_group, new_group = old_groups.get(key, {}), new_groups.get(key, {})
        old_nodes, new_nodes = _nodes(old_group), _nodes(new_group)
        old_meta = {k: _parameter(v) for k, v in old_group.items() if k not in _DISPLAY | {"data", "key", "group_description"}}
        new_meta = {k: _parameter(v) for k, v in new_group.items() if k not in _DISPLAY | {"data", "key", "group_description"}}
        if not _equal(old_meta, new_meta):
            add(old_meta if key in old_groups else _MISSING, new_meta if key in new_groups else _MISSING, key, path="$group", kind="group_contract")
        old_order = [item for item in old_nodes if item in new_nodes]
        new_order = [item for item in new_nodes if item in old_nodes]
        if old_order != new_order:
            add(old_order, new_order, key, path="$order", kind="execution_order")
        old_inputs, new_inputs = {}, {}
        if any(g == key for g, _ in scope_checks) or old_nodes != new_nodes or old_order != new_order:
            old_inputs = write_contexts(old_nodes)
            new_inputs = write_contexts(new_nodes)
        for node_key in dict.fromkeys([*old_nodes, *new_nodes]):
            old_node, new_node = old_nodes.get(node_key), new_nodes.get(node_key)
            before = _node(old_node) if old_node is not None else _MISSING
            after = _node(new_node) if new_node is not None else _MISSING
            changed = not _equal(before, after)
            blocked = (key, node_key) in throws
            check = scope_checks.pop((key, node_key), {})
            if check and not native_write(new_node):
                raise ValueError("写入范围检查目标不是候选的原生写节点。")
            scope = None
            if native_write(new_node):
                old_context = old_inputs.get(node_key, ({}, {}, {}))
                new_context = new_inputs.get(node_key, ({}, {}, {}))
                if changed or check or old_context != new_context:
                    scope = write_scope_check(new_node, old_node or {}, new_context, old_context, check, readers)
            if changed or blocked or scope:
                add(before, after, key, node_key, "paramsValue" if old_node and new_node else "$node",
                    _kind(new_node or old_node), blocked=blocked, scope=scope)
                if throws.get((key, node_key)) == "expression_unverified":
                    rows[-1]["reason"] = "流程结束后路径的自定义异常出口尚未完成语法核对；修复分析器或表达式后重新规划。"
    for key in sorted((set(baseline) | set(candidate)) - {"actionData"}):
        if not _equal(_parameter(baseline.get(key, _MISSING)), _parameter(candidate.get(key, _MISSING))):
            add(baseline.get(key, _MISSING), candidate.get(key, _MISSING), key, path=key, kind="shared_configuration")
    if scope_checks:
        raise ValueError("写入范围检查目标不存在于本次候选。")
    blocked = sum(row["status"] == "blocked" for row in rows)
    pending = len(rows) - blocked
    return {"schema_version": SCHEMA_VERSION, "status": "blocked" if blocked else "pending_confirmation" if pending else "not_required",
            "changes": rows, "pending_confirmation_count": pending, "blocked_count": blocked,
            "frontend_root": str(frontend_root or "")}


def validate_business_rule_review(report, baseline_design, candidate_design, spec, *, frontend_root=None):
    if report != derive_business_rule_review(baseline_design, candidate_design, spec, frontend_root=frontend_root):
        raise ValueError("业务规则变更清单与真实基线、候选或需求不一致，请重新生成计划。")


def recorded_baseline(review):
    snapshot = review.get("business_rule_baseline")
    if (not isinstance(snapshot, dict) or set(snapshot) != set(_BASELINE_FIELDS)
            or any(not isinstance(value, str) for value in snapshot.values())
            or design_content_hash(snapshot) != review["bindings"]["baseline_content_hash"]):
        raise ValueError("业务规则复核缺少可信原始基线，请重新生成计划。")
    return snapshot
