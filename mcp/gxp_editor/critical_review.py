"""Deterministic candidate checks and human-review gaps for critical rules."""
from __future__ import annotations

from copy import deepcopy
import re

from .hashing import sha256_json, sha256_text


_TARGET_KEYS = ("group_key", "node_key", "element_key")
_EXTRA_FIELDS = {"before": {"following"}, "control": {"control"}, "return_shape": {"expected_shape"},
                 "short_circuits": {"following", "control"}, "branch_result": {"scenario_id", "expected_result"}}
_SHAPES = {"boolean", "string", "number", "undefined", "null"}
_CONTROL_ELEMENTS = {"return": "ExitAction", "continue": "ContinueLoop"}
_CONDITIONS = {"IfCondition", "ElseIfCondition"}
_LOOPS = {"ForLoop", "WhileLoop", "ForEachArray", "ForEachDynamicArray", "ForEachObject"}
# Native endMarker nodes record their depth before closing/replacing a branch.
# They are structural boundaries, not executable siblings of that prior branch.
_NATIVE_END_MARKERS = {"ElseIfCondition", "Else", "IfEnd", "LoopEnd", "SyncLockEnd",
                       "Catch", "Finally", "EndTry"}


def normalize_critical_checks(value, requirements, scenarios):
    rules = {rule["id"]: rule for rule in requirements if rule.get("critical")}
    cases = {case["id"]: case.get("requirement_ids", []) for case in scenarios}
    if type(value) is not list or len(value) > 100:
        raise ValueError("critical_checks 需为至多 100 项的数组。")
    seen = set()
    for row in value:
        if type(row) is not dict or row.get("kind") not in _EXTRA_FIELDS:
            raise ValueError("关键配置检查类型无效。")
        kind = row["kind"]
        if set(row) != {"id", "requirement_id", "kind", "target"} | _EXTRA_FIELDS[kind]:
            raise ValueError("关键配置检查字段不完整或包含未知字段。")
        identifier, requirement = row["id"], row["requirement_id"]
        if not isinstance(identifier, str) or not identifier.strip() or len(identifier) > 128 or identifier in seen:
            raise ValueError("关键配置检查 ID 必须为唯一的非空文本。")
        if not isinstance(requirement, str) or requirement not in rules:
            raise ValueError("关键配置检查必须关联已标记的关键规则。")
        seen.add(identifier)
        for target in (row["target"], row["following"]) if "following" in row else (row["target"],):
            if type(target) is not dict or set(target) != set(_TARGET_KEYS) or any(
                not isinstance(part, str) or not part.strip() or len(part) > 256 for part in target.values()
            ):
                raise ValueError("关键配置检查必须指定分组、节点和原生元件键。")
        target = row["target"]
        if not any(scope["group_key"] == target["group_key"]
                   and scope.get("node_key", target["node_key"]) in ("", target["node_key"])
                   for scope in rules[requirement]["targets"]):
            raise ValueError("关键配置检查的主目标不能指向关联规则范围外的节点。")
        if "following" in row and row["target"] == row["following"]:
            raise ValueError("顺序检查的两个节点必须不同。")
        if "control" in row and row["control"] not in _CONTROL_ELEMENTS:
            raise ValueError("关键控制检查只支持 return 或 continue。")
        if kind == "return_shape" and row["expected_shape"] not in _SHAPES:
            raise ValueError("关键返回检查只支持原生生成的固定标量类型。")
        if kind == "branch_result" and (type(row["expected_result"]) is not bool
                or not isinstance(row["scenario_id"], str) or requirement not in cases.get(row["scenario_id"], [])):
            raise ValueError("分支结果检查须引用关联本规则的场景和布尔预期。")
    return deepcopy(value)


def _node(canvas, target):
    groups = [g for g in canvas["actionData"] if g.get("key") == target["group_key"]]
    if len(groups) != 1:
        return None
    nodes = [(i, node) for i, node in enumerate(groups[0]["data"]) if node.get("key") == target["node_key"]]
    if len(nodes) != 1 or nodes[0][1].get("elementKey") != target["element_key"]:
        return None
    return nodes[0]


def _target_key(target):
    return tuple(target.get(key) for key in _TARGET_KEYS)


def _order_boundary(canvas, target, located):
    index, node = located
    if node.get("elementKey") in _NATIVE_END_MARKERS:
        return True
    nodes = next(group["data"] for group in canvas["actionData"] if group.get("key") == target["group_key"])
    depth = node.get("depth")
    if not depth or type(depth) is not list or index + 1 >= len(nodes):
        return False
    after = nodes[index + 1].get("depth")
    # The native editor sets item.depth, then pops endMarker and pushes
    # levelMarker. This also catches a source-defined boundary with another key.
    return (after == depth[:-1] or type(after) is list and len(after) == len(depth)
            and after[:-1] == depth[:-1] and after[-1:] == [node.get("key")])


def _ranges(report, source):
    mapping = report.get("execution_mapping") or {}
    if mapping.get("source_sha256") != sha256_text(source):
        return {}
    indexed = {}
    for row in mapping.get("ranges", ()):
        key = _target_key(row)
        indexed[key] = None if key in indexed else row
    return indexed


def _source_text(source, start, end):
    try:
        return source[start * 2:end * 2].decode("utf-16-le")
    except (TypeError, UnicodeError):
        return ""


def _statement(source, mapped):
    if mapped is None:
        return ""
    text = _source_text(source, mapped["start"], mapped["end"])
    return "\n".join(line.strip() for line in text.splitlines() if not line.lstrip().startswith("//")).strip()


def _shape(statement):
    match = re.fullmatch(r"return\b[ \t]*(.*?)[ \t]*;", statement)
    if not match:
        return None
    value = match[1]
    if value in ("", "undefined", "null", "true", "false"):
        return {"": "undefined", "true": "boolean", "false": "boolean"}.get(value, value)
    if re.fullmatch(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?", value):
        return "number"
    if re.fullmatch(r"'(?:[^'\\]|\\.)*'", value) or re.fullmatch(r'"(?:[^"\\]|\\.)*"', value):
        return "string"
    return None


def _branch_result(check, report):
    target = check["target"]
    if target["element_key"] not in _CONDITIONS:
        return ("failed", "unexpected_native_condition_element")
    case = next((item for item in report["cases"] if item["id"] == check["scenario_id"]), {})
    result = case.get("candidate", {})
    coverage = (result.get("execution_coverage") or {}).get("nodes", ())
    hits = [row for row in coverage if row.get("kind") == "condition"
            and all(row.get(key) == target[key] for key in _TARGET_KEYS)]
    if result.get("status") not in {"passed", "failed"} or len(hits) != 1 or not hits[0].get("count"):
        return ("unverified", "mapped_condition_was_not_observed")
    unexpected = "false_count" if check["expected_result"] else "true_count"
    if hits[0][unexpected]:
        return ("failed", "offline_condition_result_mismatch")
    return ("passed", "mapped_offline_condition_result")


def _result(check, canvas, report, source, ranges):
    target = check["target"]
    first = _node(canvas, target)
    if first is None:
        return ("failed", "candidate_node_missing_or_wrong_element")
    kind = check["kind"]
    if kind == "branch_result":
        return _branch_result(check, report)
    if "following" in check:
        following = check["following"]
        second = _node(canvas, following)
        if second is None:
            return ("failed", "following_node_missing_or_wrong_element")
        prefix = first[1].get("depth")
        if target["group_key"] != following["group_key"] or type(prefix) is not list or prefix != second[1].get("depth"):
            return ("unverified", "order_requires_runtime_path_evidence")
        if _order_boundary(canvas, target, first) or _order_boundary(canvas, following, second):
            return ("unverified", "order_target_is_native_control_boundary")
        if first[0] >= second[0]:
            return ("failed", "candidate_canvas_order_reversed")
        if kind == "before":
            return ("passed", "same_branch_canvas_order")
    control = check.get("control", "return")
    if target["element_key"] != _CONTROL_ELEMENTS[control]:
        return ("failed", "unexpected_native_control_element")
    mapped = ranges.get(_target_key(target))
    statement = _statement(source, mapped)
    if kind == "short_circuits":
        later = ranges.get(_target_key(check["following"]))
        following_statement = _statement(source, later)
        loop_keys = {node["key"] for group in canvas["actionData"] if group.get("key") == target["group_key"]
                     for node in group["data"] if node.get("elementKey") in _LOOPS}
        if (mapped is None or later is None or not following_statement or following_statement.startswith("}")
                or control == "return" and _shape(statement) is None
                or control == "continue" and (statement != "continue;" or not loop_keys.intersection(prefix))
                or mapped["end"] > later["start"]
                or re.search(r"[{}]", _source_text(source, mapped["end"], later["start"]))):
            return ("unverified", "native_short_circuit_path_not_established")
        return ("passed", "following_native_sibling_skipped_if_control_reached")
    if kind == "control":
        found = bool(re.match(r"^return\b", statement)) if control == "return" else statement == "continue;"
        if found:
            return ("passed", "native_generated_control_statement")
        return ("unverified", "native_control_statement_not_observed")
    shape = _shape(statement)
    if shape is None:
        return ("unverified", "generated_return_shape_not_statically_known")
    return ("passed", "native_generated_return_shape") if shape == check["expected_shape"] else ("failed", "candidate_return_shape_mismatch")


def derive_critical_review(spec, requirements, report, candidate=None, source="", *, recorded=None):
    critical = [rule for rule in requirements if rule.get("critical")]
    if not critical:
        return None
    checks = spec.get("critical_checks", [])
    if candidate is None:
        observed = (recorded or {}).get("checks")
        if not isinstance(observed, list) or len(observed) != len(checks) or any(
            not isinstance(row, dict) or {key: value for key, value in row.items() if key not in {"status", "reason"}} != check
            or row.get("status") not in {"passed", "failed", "unverified"} or type(row.get("reason")) is not str
            for row, check in zip(observed, checks)
        ):
            raise ValueError("关键配置检查的候选证据缺失。")
    else:
        observed = []
        ranges = _ranges(report, source) if any(row["kind"] in {"control", "return_shape", "short_circuits"} for row in checks) else {}
        encoded = source.encode("utf-16-le") if ranges else b""
        for check in checks:
            status, reason = _result(check, candidate, report, encoded, ranges)
            observed.append({**deepcopy(check), "status": status, "reason": reason})
    gaps = []

    def add(rule, kind, evidence_id, reason):
        identity = {"requirement_id": rule["id"], "kind": kind, "evidence_id": evidence_id, "reason": reason}
        gaps.append({"gap_id": sha256_json(identity), **identity})

    for rule in critical:
        linked = [case for case in report["cases"] if rule["id"] in case.get("requirement_ids", [])]
        uncertain = [case for case in linked if case["candidate"]["status"] == "unverified"]
        for case in uncertain:
            add(rule, "scenario", case["id"], str(case["candidate"].get("reason") or "offline_case_unverified")[:350])
        if rule["status"] == "unverified" and not uncertain:
            add(rule, "requirement", rule["id"], rule["reason"])
        for row in observed:
            if row["requirement_id"] == rule["id"] and row["status"] == "unverified":
                add(rule, "configuration", row["id"], row["reason"])
    failures = sum(row["status"] == "failed" for row in observed)
    return {"schema_version": 1, "checks": observed, "failure_count": failures,
            "pending_acknowledgment_count": len(gaps), "gaps": gaps}
