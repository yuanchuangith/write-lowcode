"""Extract structural database field writers without retaining expressions."""
from __future__ import annotations

import json
import re
from collections import Counter

from .source_lex import LexedSource, string_value


MAX_NODES = 4000
MAX_EXPRESSION_CHARS = 16_384
MAX_EVIDENCE = 8000
IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}\Z")
DIRECT_WRITES = {"AddNewData", "UpdateData"}
DICTIONARY_WRITES = {"AddNewDataByDict", "UpdateDataByDict"}
OPAQUE_NODES = {"CustomExt", "CustomCode", "ExecuteSql", "RunSql", "ExecuteSQL"}


def _parameters(node):
    stored = node.get("paramsValue") or {}
    return stored.get("inputParams") or {}, stored.get("outputParams") or {}


def _code(value):
    return str(value.get("code") or value.get("value") or "") if isinstance(value, dict) else ""


def _table(inputs):
    model = inputs.get("modelName")
    if isinstance(model, dict):
        model = model.get("modelName") or model.get("value")
    return model if isinstance(model, str) and IDENTIFIER.fullmatch(model) else ""


def _dictionary_keys(expression):
    if not expression or len(expression) > MAX_EXPRESSION_CHARS:
        return ()
    code = LexedSource(expression, language="csharp")
    tokens, pairs = code.tokens, code.pairs
    if code.errors or len(tokens) < 6 or [token.value for token in tokens[:2]] != ["new", "Dictionary"]:
        return ()
    initializer = next((index for index, token in enumerate(tokens) if token.value == "{"), None)
    if initializer is None or pairs.get(initializer) != len(tokens) - 1:
        return ()
    keys = []
    index = initializer + 1
    while index < len(tokens) - 1:
        end = pairs.get(index)
        if tokens[index].value == "{" and end is not None and index + 3 < end:
            literal, separator = tokens[index + 1:index + 3]
            step = end + 1
        elif tokens[index].value == "[" and end == index + 2 and tokens[end + 1].value == "=":
            literal, separator = tokens[index + 1], tokens[end + 1]
            step = end + 2
            while step < len(tokens) - 1 and tokens[step].value != ",":
                step = pairs.get(step, step) + 1
        else:
            return ()
        field = string_value(literal) if literal.kind == "string" else ""
        if separator.value not in {",", "="} or not IDENTIFIER.fullmatch(field):
            return ()
        keys.append(field)
        if step < len(tokens) - 1 and tokens[step].value != ",":
            return ()
        index = step + 1
    return tuple(dict.fromkeys(keys))


def extract_writer_evidence(data, target=None):
    """Return locator facts and explicit coverage gaps, without executing canvas code."""
    if isinstance(data, str):
        data = json.loads(data)
    groups = data.get("actionData") if isinstance(data, dict) else None
    if not isinstance(groups, list) or any(not isinstance(group, dict) for group in groups):
        return [], [("", "canvas_shape_invalid")]
    counts = Counter(str(group.get("key", "")) for group in groups)
    matches, gaps = [], set()
    visited = 0
    for group in groups:
        group_key = str(group.get("key", ""))
        nodes = group.get("data") or []
        if not 1 <= len(group_key) <= 128 or counts[group_key] != 1 or not isinstance(nodes, list) or any(not isinstance(node, dict) for node in nodes):
            gaps.add(("", "canvas_shape_invalid"))
            continue
        node_count = Counter(str(node.get("key", "")) for node in nodes)
        for row, node in enumerate(nodes, 1):
            visited += 1
            if visited > MAX_NODES or len(matches) >= MAX_EVIDENCE:
                return matches[:MAX_EVIDENCE], sorted({*gaps, ("", "canvas_budget")})
            element = str(node.get("elementKey") or "")
            node_key = str(node.get("key", ""))
            if element in OPAQUE_NODES:
                gaps.add(("", "opaque_code"))
            if element not in DIRECT_WRITES | DICTIONARY_WRITES:
                continue
            try:
                inputs, _ = _parameters(node)
                if not isinstance(inputs, dict):
                    raise TypeError("inputParams is not an object")
            except (AttributeError, TypeError):
                gaps.add(("", "canvas_shape_invalid"))
                continue
            table = _table(inputs)
            if not table:
                gaps.add(("", "table_unresolved"))
                continue
            if target is not None and table != target[0]:
                continue
            if not 1 <= len(node_key) <= 128 or node_count[node_key] != 1:
                gaps.add((table, "writer_anchor_ambiguous"))
                continue
            definition = None
            if element in DIRECT_WRITES:
                parameter = "params" if inputs.get("params") is not None else "updateParams"
                mappings = inputs.get(parameter)
                fields = []
                if isinstance(mappings, list):
                    for mapping in mappings:
                        field = mapping.get("attribute") if isinstance(mapping, dict) else None
                        if isinstance(field, str) and IDENTIFIER.fullmatch(field):
                            fields.append(field)
                if not isinstance(mappings, list) or len(fields) != len(mappings):
                    gaps.add((table, "field_mapping_unresolved"))
                method = "field_mapping"
                parameter_path = "/paramsValue/inputParams/" + parameter
            else:
                binding = inputs.get("dictName")
                fields = ()
                source = nodes[row - 2] if row > 1 else {}
                variable = _code(binding)
                if (isinstance(binding, dict) and binding.get("paramTypes") == "localVariable" and IDENTIFIER.fullmatch(variable)
                        and source.get("elementKey") == "SetVariable"):
                    source_key = str(source.get("key", ""))
                    same_depth = isinstance(node.get("depth", []), list) and node.get("depth", []) == source.get("depth", [])
                    if same_depth and 1 <= len(source_key) <= 128 and node_count[source_key] == 1:
                        try:
                            source_inputs, source_outputs = _parameters(source)
                            expression = source_inputs.get("variableValue")
                            if _code(source_outputs.get("variableName")) == variable and isinstance(expression, dict):
                                fields = _dictionary_keys(str(expression.get("code") or ""))
                                definition = {"node_key": source_key, "canvas_line": row - 1,
                                              "value_path": "/paramsValue/inputParams/variableValue/code"}
                        except AttributeError:
                            gaps.add((table, "canvas_shape_invalid"))
                if not fields:
                    gaps.add((table, "dictionary_unresolved"))
                excluded = inputs.get("excludeFields")
                if isinstance(excluded, str) and all(IDENTIFIER.fullmatch(key) for key in re.split(r"[,;\s]+", excluded.strip()) if key):
                    exclusions = {key.casefold() for key in re.split(r"[,;\s]+", excluded.strip())}
                    fields = [field for field in fields if field.casefold() not in exclusions]
                elif excluded:
                    gaps.add((table, "dictionary_exclusions_unresolved"))
                    fields = ()
                method = "dictionary_literal"
                parameter_path = "/paramsValue/inputParams/dictName"
            for field in dict.fromkeys(fields):
                if target is None or field.casefold() == target[1].casefold():
                    matches.append({"table": table, "field": field, "group_key": group_key, "node_key": node_key,
                                    "canvas_line": row, "element_key": element, "method": method,
                                    "value_path": parameter_path, "definition": definition})
                    if len(matches) >= MAX_EVIDENCE:
                        return matches, sorted({*gaps, ("", "canvas_budget")})
    return matches, sorted(gaps)
