"""Batch source-bound native string literal classification; never executes source."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path


def classify_native_literals(records, compiler_runtime_root):
    if not records:
        return {}, {}

    record_ids = [row.get("id") if type(row) is dict else None for row in records]
    if (any(type(identifier) is not str or not identifier for identifier in record_ids)
            or len(set(record_ids)) != len(record_ids)):
        return {}, _failure_by_id(records, "原生参数静态分析器响应无效。")

    script = Path(__file__).with_name("readability_parameters.cjs")
    try:
        process = subprocess.run(["node", "--max-old-space-size=128", str(script), str(compiler_runtime_root or "")],
            input=json.dumps({"records": records}, ensure_ascii=False).encode("utf-8"),
            capture_output=True, timeout=4, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        result = json.loads(process.stdout.decode("utf-8"))
        if type(result) is not dict or set(result) != {"classified", "errors"}:
            raise ValueError("invalid native parameter classification response")
        messages = {"CONTRACT_DRIFT": "已审核的原生参数生成契约与当前前端源码不同。",
                    "SOURCE_ANALYSIS_FAILED": "无法读取或静态解析原生参数生成器源码。",
                    "CONTRACT_AMBIGUOUS": "原生参数对应多个生成契约，无法确定其字面量语义。"}
        known_ids = set(record_ids)
        seen_ids = set()
        classified = {}
        errors = {}

        if type(result["classified"]) is not list or type(result["errors"]) is not list:
            raise ValueError("invalid native parameter classification rows")
        for row in result["classified"]:
            identifier = _validate_response_row(row, known_ids, seen_ids, {"code"})
            if type(row["code"]) is not str:
                raise ValueError("invalid classified code")
            classified[identifier] = row["code"]
        for row in result["errors"]:
            identifier = _validate_response_row(row, known_ids, seen_ids, {"code"})
            message = messages.get(row["code"]) if type(row["code"]) is str else None
            if message is None:
                raise ValueError("unknown native parameter classification code")
            errors[identifier] = message
        return classified, errors
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        reason = ("无法启动原生参数静态分析器。" if isinstance(exc, OSError) else
                  "原生参数静态分析器响应无效。" if isinstance(exc, ValueError) else
                  "原生参数静态分析器执行失败或超时。")
        return {}, _failure_by_id(records, reason)


def _validate_response_row(row, known_ids, seen_ids, fields):
    if type(row) is not dict or row.keys() != {"id", *fields}:
        raise ValueError("invalid native parameter classification row")
    identifier = row["id"]
    if (type(identifier) is not str or identifier not in known_ids
            or identifier in seen_ids):
        raise ValueError("invalid native parameter classification id")
    seen_ids.add(identifier)
    return identifier


def _failure_by_id(records, reason):
    result = {}
    for row in records:
        if type(row) is dict and type(row.get("id")) is str and row["id"]:
            result[row["id"]] = reason
    return result
