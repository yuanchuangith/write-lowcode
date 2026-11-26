"""Differential review of authored canvas expressions. Never executes them."""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path


_VALUE = {"SetVariable": "variableValue", "SetVariableValue": "attributeValue"}
_IF = {"IfCondition", "ElseIfCondition"}
_NAME = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*\Z")
_TRIVIAL = re.compile(r"\s*(?:[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*|[+-]?\d+(?:\.\d+)?)\s*\Z")
_MAX_ANALYSIS_BYTES = 1024 * 1024


def _params(node, section):
    return (node.get("paramsValue") or {}).get(section) or {}


def _code(value):
    if not isinstance(value, dict):
        return ""
    return value.get("code") if isinstance(value.get("code"), str) else ""


def _pointer_value(value, path):
    current = value
    for token in path.strip("/").split("/"):
        token = token.replace("~1", "/").replace("~0", "~")
        if isinstance(current, list):
            try:
                current = current[int(token)]
            except (ValueError, IndexError):
                return None
        elif isinstance(current, dict):
            current = current.get(token)
        else:
            return None
    return current


def _condition(node):
    if node.get("elementKey") not in _IF:
        return {}
    return _params(node, "inputParams").get("condition") or {}


def _one_leaf(condition):
    while isinstance(condition, dict) and isinstance(condition.get("Filters"), list):
        children = condition["Filters"]
        if len(children) != 1:
            return {}
        condition = children[0]
    return condition if isinstance(condition, dict) else {}


def _predicate(condition):
    leaf = _one_leaf(condition)
    if leaf.get("equalTo") == "Equal" and _code(leaf.get("value")).strip() == "true":
        return _code(leaf.get("target"))
    if not leaf.get("equalTo"):
        return _code(leaf.get("target"))
    return ""


def _condition_expressions(condition, path="/paramsValue/inputParams/condition"):
    if not isinstance(condition, dict):
        return
    for field in ("target", "value"):
        if code := _code(condition.get(field)):
            yield path + "/" + field + "/code", code
    for index, child in enumerate(condition.get("Filters") or []):
        yield from _condition_expressions(child, f"{path}/Filters/{index}")


def _single_use(name, group, nodes, definition, consumer):
    # Reject any apparent use in other authored parameters, even a textual
    # false positive. We only block when we can show a disposable wrapper.
    match = re.compile(r"(?<![\w$])" + re.escape(name) + r"(?![\w$])")
    values = [group.get("inputParams"), group.get("outputParams")]
    values.extend(n.get("paramsValue") for n in nodes if n is not definition and n is not consumer)
    return not any(match.search(json.dumps(v, ensure_ascii=False)) for v in values)


def _jobs(baseline, candidate):
    old_groups = {group["key"]: group for group in baseline.get("actionData", [])}
    jobs = []
    for group in candidate.get("actionData", []):
        if group.get("actionType") not in ("js", "csharp"):
            continue
        old_group = old_groups.get(group["key"], {})
        old = {node["key"]: node for node in old_group.get("data", [])}
        nodes = group.get("data", [])
        for index, node in enumerate(nodes):
            key, kind = node["key"], node.get("elementKey")
            before = old.get(key, {})
            same_place = (kind == before.get("elementKey") and (node.get("depth") or []) == (before.get("depth") or [])
                          and group.get("actionType") == old_group.get("actionType"))
            base = {"group_key": group["key"], "node_key": key,
                    "element_key": kind, "language": group["actionType"]}
            previous = dict(_expression_records(before)) if same_place else {}
            for path, code in _expression_records(node):
                if previous.get(path) == code:
                    continue
                field = _VALUE.get(kind)
                options = {"value_expression": path == f"/paramsValue/inputParams/{field}/code"}
                if options["value_expression"] and kind == "SetVariable" and index + 1 < len(nodes):
                    consumer = nodes[index + 1]
                    name = _code(_params(node, "outputParams").get("variableName")).strip()
                    if (_NAME.fullmatch(name) and _predicate(_condition(consumer)).strip() == name
                            and (node.get("depth") or []) == (consumer.get("depth") or [])
                            and _single_use(name, group, nodes, node, consumer)):
                        options.update(wrapper=True, previous_predicate=_predicate(_condition(old.get(consumer["key"], {}))))
                record_path = path[:-len("/code")] if path.endswith("/code") else ""
                record = _pointer_value(node.get("paramsValue") or {}, record_path.removeprefix("/paramsValue/")) if record_path else None
                jobs.append({**base, **options, "field_path": path, "code": code,
                             "native_parameter_record": record if isinstance(record, dict) else None,
                             "native_parameter_path": record_path})
    for index, job in enumerate(jobs):
        job["native_parameter_id"] = str(index)
    return jobs


def _expression_records(node):
    """Only native authored ParamInput records, never arbitrary metadata 'code'.

    Selectors carry identities and labels rather than executable custom input.
    Recursing here also covers table cells, loop inputs and action arguments.
    """
    def walk(value, path):
        if isinstance(value, dict):
            if value.get("paramTypes") == "custom" and isinstance(value.get("code"), str):
                if value["code"].strip():
                    yield path + "/code", value["code"]
                return
            for key, child in value.items():
                if key not in {"code", "label"}:
                    escaped = str(key).replace("~", "~0").replace("/", "~1")
                    yield from walk(child, path + "/" + escaped)
        elif isinstance(value, list):
            for index, child in enumerate(value):
                yield from walk(child, path + "/" + str(index))
    authored = {}
    for section in ("inputParams", "outputParams"):
        authored.update(walk(_params(node, section), "/paramsValue/" + section))
    yield from authored.items()
    # Older native variable/condition records can omit paramTypes.
    known = {}
    if field := _VALUE.get(node.get("elementKey")):
        if code := _code(_params(node, "inputParams").get(field)):
            known[f"/paramsValue/inputParams/{field}/code"] = code
    known.update(_condition_expressions(_condition(node)))
    for path, code in known.items():
        if path not in authored:
            yield path, code


def _native_parameter_records(jobs):
    records = []
    prefix = "/paramsValue/"
    for job in jobs:
        record = job.get("native_parameter_record")
        path = job.get("native_parameter_path", "")
        if (not isinstance(record, dict) or record.get("paramTypes") != "custom"
                or not path.startswith(prefix)):
            continue

        section, separator, parameter_path = path[len(prefix):].partition("/")
        if not separator or section not in {"inputParams", "outputParams"}:
            continue
        records.append({
            "id": job["native_parameter_id"],
            "element_key": job["element_key"],
            "language": job["language"],
            "section": section,
            "parameter_path": parameter_path.split("/"),
            "record": record,
        })
    return records


def analyze_readability(baseline_canvas, candidate_canvas, *, frontend_root=None):
    jobs = list(_jobs(baseline_canvas, candidate_canvas))
    findings, js, csharp = [], [], []
    native_parameters = _native_parameter_records(jobs)
    if native_parameters:
        from .readability_parameters import classify_native_literals
        literalized, classification_errors = classify_native_literals(native_parameters, frontend_root)
        for job in jobs:
            identifier = job["native_parameter_id"]
            if identifier in classification_errors:
                job["analysis_error"] = "原生参数字面量契约不可验证：" + classification_errors[identifier]
            elif identifier in literalized:
                job["code"] = literalized[identifier]
    for job in jobs:
        if job.get("analysis_error"):
            findings.append(_finding(job, "native_parameter_contract_unavailable", job["analysis_error"]))
            continue
        if not _TRIVIAL.fullmatch(job["code"]):
            (js if job["language"] == "js" else csharp).append(job)
    if csharp:
        try:
            from .readability_csharp import ReadabilityAnalyzerError, analyze_csharp
            findings.extend(analyze_csharp([{key: value for key, value in job.items()
                                             if key in {"group_key", "node_key", "field_path", "code"}}
                                            for job in csharp]))
        except ReadabilityAnalyzerError as exc:
            findings.extend(_finding(job, "readability_analysis_unavailable",
                f"C# 可读性分析失败（{exc.code}）：{exc}") for job in csharp)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            findings.extend(_finding(job, "readability_analysis_unavailable", "C# 语法检查未完成；修复分析器后重新规划。") for job in csharp)
    if not js:
        return findings
    payload = json.dumps(js, ensure_ascii=False).encode("utf-8")
    if len(payload) <= _MAX_ANALYSIS_BYTES:
        try:
            result = subprocess.run(
                ["node", "--max-old-space-size=128", str(Path(__file__).with_name("readability_ast.cjs")),
                str(frontend_root or "")], input=json.dumps(js, ensure_ascii=True).encode("ascii"),
                capture_output=True, timeout=4, check=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            rows = json.loads(result.stdout)
            if isinstance(rows, list):
                return findings + rows
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    # The generator may be mocked in offline tests. Never claim an analysis
    # passed if the parser or budget was unavailable.
    return findings + [_finding(job, "readability_analysis_unavailable", "静态检查未完成；修复分析器后重新规划。")
                       for job in js]


def _finding(job, rule, reason):
    return {**{field: job[field] for field in ("group_key", "node_key", "field_path")},
            "rule": rule, "status": "failed", "reason": reason}
