"""Offline evidence for C# operands used by the native model-filter formatter."""
from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

from .hashing import canonical_json, sha256_text
from .portable_compiler import load_portable_compiler

_FORMATTER = "GxP2.Services/Business/BizflowsDesign/BizflowsCsharpService.cs"
_MODEL_ROOT = "src/core/common/ActionDesign/Element/Database/Model/"
_FILTER_GENERATOR = _MODEL_ROOT + "DbModelWhere.tsx"
_ELEMENTS = {"SelectData", "UpdateData", "UpdateDataByDict", "DeleteData"}
_IDENTIFIER = r"[A-Za-z_][A-Za-z_0-9]*"
_LINQ_ARRAY = re.compile(
    rf"{_IDENTIFIER}(?:\.{_IDENTIFIER})*\.Select\(\s*({_IDENTIFIER})\s*=>\s*"
    r'(?:System\.)?Convert\.ToString\(\s*\1\s*\[\s*"\w+"\s*\]\s*\)\s*\)'
    r"\s*(?:\.Distinct\(\s*\)\s*)?\.ToArray\(\s*\)"
)


def _filters(node):
    if node.get("elementKey") not in _ELEMENTS:
        return {}
    inputs = (node.get("paramsValue") or {}).get("inputParams") or {}
    prefix, tree = "/inputParams/whereConditions", inputs.get("whereConditions")
    source = {"modelName": inputs.get("modelName")}
    if node["elementKey"] == "SelectData":
        data_type = inputs.get("dataType") or "model"
        source["dataType"] = data_type
        if data_type == "model":
            config = inputs.get("selectDataConfig") or {}
            if not isinstance(config, dict):
                return {}
            if config.get("whereConditions"):
                prefix, tree = "/inputParams/selectDataConfig/whereConditions", config["whereConditions"]
        elif data_type == "dataSet":
            source["dataSetName"] = inputs.get("dataSetName")
            if isinstance(tree, dict) and tree.get("whereConditions"):
                prefix, tree = prefix + "/whereConditions", tree["whereConditions"]
        else:
            return {}

    def walk(item, path):
        if not isinstance(item, dict):
            return
        if isinstance(item.get("Filters"), list):
            for index, child in enumerate(item["Filters"]):
                yield from walk(child, f"{path}/Filters/{index}")
        elif str(item.get("Operator", "")).lower() not in {"isnull", "isnotnull"}:
            parameter = item.get("ParamInput")
            code = parameter.get("code") if isinstance(parameter, dict) else None
            if isinstance(code, str) and code.strip():
                yield path + "/ParamInput/code", (source, item.get("id", item.get("Id")),
                    item.get("Field"), item.get("Operator"), code.strip())

    return dict(walk(tree, prefix))


def _read_source(root, relative):
    if not root:
        return ""
    path = Path(root) / relative
    try:
        with path.open("r", encoding="utf-8-sig") as handle:
            text = handle.read(256 * 1024 + 1)
            return text if len(text) <= 256 * 1024 else ""
    except (OSError, UnicodeError):
        return ""


def _verified_formatter(config):
    backend = _read_source(getattr(config, "backend_repo", None), _FORMATTER)
    frontend = _read_source(getattr(config, "frontend_repo", None), _FILTER_GENERATOR)
    method = re.search(r"public\s+DynamicFilterInfo\s+WhereFormat\(string\s+where,\s*params\s+object\[\]\s+paranames\)(.*?)"
                       r"public\s+Dictionary<string,\s*string>\s+SortFormat", backend, re.S)
    if not method or not re.search(r"var\s+val\s*=\s*paranames\[i\]\?\.ToString\(\)\s*\?\?\s*\"\"\s*;", method[1]):
        return None
    if "params.push(data.ParamInput?.code ?? data.value)" not in frontend or '_service.WhereFormat("${str}",${params.join(' not in frontend:
        return None
    return {"backend_file": _FORMATTER, "backend_text_sha256": sha256_text(backend),
            "frontend_file": _FILTER_GENERATOR, "frontend_text_sha256": sha256_text(frontend)}


def _operand_shape(code):
    # Restrict failures to explicit array construction or the observed
    # string-projection LINQ chain. Other expressions need runtime evidence.
    if re.match(r"^new(?:\s+(?:string|int|long|Guid|bool|decimal|double|object))?\s*\[\s*\]\s*\{", code):
        if code.endswith("}") and code.count("{") == code.count("}") == 1 and "?" not in code:
            return "array"
    if re.fullmatch(r"new\s+(?:string|int|long|Guid|bool|decimal|double|object)\s*\[\s*\d+\s*\]", code):
        return "array"
    if _LINQ_ARRAY.fullmatch(code):
        return "array"
    if re.fullmatch(r'(?:string|String|System\.String)\.Join\((?:.|\n)*\)', code):
        return "text"
    if re.fullmatch(r'"(?:[^"\\]|\\.)*"', code):
        return "text"
    return "unknown"


def check_query_operands(config, baseline, candidate):
    old_groups = {group["key"]: group for group in baseline.get("actionData", ())}
    changed = []
    for group in candidate.get("actionData", ()):
        if group.get("actionType") != "csharp":
            continue
        old_group = old_groups.get(group["key"]) or {}
        old_nodes = {node["key"]: node for node in old_group.get("data", ())
                     if old_group.get("actionType") == "csharp"}
        for node in group.get("data", ()):
            old = old_nodes.get(node["key"]) or {}
            before = _filters(old) if old.get("elementKey") == node.get("elementKey") else {}
            unchanged = Counter(canonical_json(value) for value in before.values())
            for path, value in _filters(node).items():
                key = canonical_json(value)
                if unchanged[key]:
                    unchanged[key] -= 1
                else:
                    changed.append((group["key"], node, path, _operand_shape(value[-1])))
    if not changed:
        return {}

    portable_mode = bool(getattr(config, "compiler_package", ""))
    if portable_mode:
        package = load_portable_compiler(config.compiler_package, include_references=False)
        contract = package.contracts.get("query_operand")
        contract = contract if type(contract) is dict else {}
        formatter_evidence = contract.get("formatter_evidence")
        filter_generator_evidence = contract.get("filter_generator_evidence")
        formatter_verified = (contract.get("formatter_verified") is True
                              and type(formatter_evidence) is dict and bool(formatter_evidence))
        filter_generator_verified = (contract.get("filter_generator_verified") is True
                                     and type(filter_generator_evidence) is dict and bool(filter_generator_evidence))
        source = {
            "formatter": formatter_evidence if formatter_verified else None,
            "filter_generator": filter_generator_evidence if filter_generator_verified else None,
            "compiler_package_id": package.package_id,
        }
        elements = contract.get("elements")
        elements = elements if type(elements) is dict else {}
    else:
        source = _verified_formatter(config)
        elements = {}
        formatter_verified = filter_generator_verified = bool(source)

    element_sources = {}
    counts = {"failed": 0, "unverified": 0, "supported_text": 0}
    issues = []
    for group, node, path, shape in changed:
        element = node["elementKey"]
        if formatter_verified and filter_generator_verified and element not in element_sources:
            if portable_mode:
                item = elements.get(element)
                evidence = item.get("evidence") if type(item) is dict and item.get("verified") is True else None
                element_sources[element] = evidence if type(evidence) is dict and evidence else None
            else:
                relative = _MODEL_ROOT + element + ".tsx"
                component = _read_source(getattr(config, "frontend_repo", None), relative)
                element_sources[element] = ({"file": relative, "text_sha256": sha256_text(component)}
                    if "${generateCsharpCode(" in component and "from './DbModelWhere'" in component else None)
        source_verified = bool(formatter_verified and filter_generator_verified and element_sources.get(element))
        status = "failed" if shape == "array" and source_verified else (
            "supported_text" if shape == "text" and source_verified else "unverified")
        counts[status] += 1
        if status != "supported_text" and len(issues) < 8:
            issues.append({"group_key": group, "node_key": node["key"], "field_path": path,
                "status": status, "argument_shape": shape,
                "reason": "where_format_uses_to_string" if status == "failed" else "query_result_requires_runtime_evidence"})
    return {**counts, "checked_operands": len(changed), "issues": issues,
            "source_scope": {"formatter": source, "elements": element_sources},
            "runtime_verified": False}
