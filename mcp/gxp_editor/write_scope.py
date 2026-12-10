"""Candidate-bound row-scope checks for native model mutations. No SQL is executed."""
from __future__ import annotations

import re
from dataclasses import dataclass

from .hashing import canonical_json

_MUTATIONS = {"UpdateData", "UpdateDataByDict", "DeleteData"}
_INTEGER_TYPES = {"TINYINT", "SMALLINT", "MEDIUMINT", "INT", "INTEGER", "BIGINT"}
_TEXT_TYPES = {"CHAR", "VARCHAR", "TEXT", "NVARCHAR"}
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")
_RECORD_FIELD = re.compile(r'([A-Za-z_][A-Za-z_0-9]*)\["([A-Za-z_][A-Za-z_0-9]*)"\]')
_UNKNOWN = object()


def normalize_write_scope_checks(checks, requirements):
    rules = {r["id"]: r for r in requirements}
    ids, targets = set(), set()
    if not isinstance(checks, list):
        raise ValueError("write_scope_checks 必须为数组。")
    for row in checks:
        required = {"id", "requirement_id", "target", "affected", "protected"}
        if not isinstance(row, dict) or not required <= row.keys() <= required | {"bindings", "expected_after", "delete_mode"}:
            raise ValueError("写入范围检查字段无效。")
        identifier = row["id"]
        target = row["target"]
        if (not isinstance(identifier, str) or not identifier.strip() or identifier in ids or len(identifier) > 128
                or not isinstance(target, dict) or set(target) != {"group_key", "node_key", "element_key"}
                or not all(isinstance(s, str) and s.strip() for s in target.values())
                or target["element_key"] not in _MUTATIONS):
            raise ValueError("写入范围检查须用唯一 id 标明原生写节点。")
        identity = (target["group_key"], target["node_key"])
        if identity in targets or not isinstance(row["requirement_id"], str) or not any(
                t["group_key"] == identity[0] and t.get("node_key", identity[1]) in ("", identity[1])
                for t in rules.get(row["requirement_id"], {}).get("targets", ())):
            raise ValueError("写入范围检查不能重复指定节点或超出关联需求。")
        if "delete_mode" in row and (target["element_key"] != "DeleteData" or row["delete_mode"] not in ("soft", "physical")):
            raise ValueError("delete_mode 只能用于 DeleteData，值为 soft 或 physical。")
        ids.add(identifier)
        targets.add(identity)
        for key in ("affected", "protected"):
            records = row[key]
            if (not isinstance(records, list) or not records or any(not isinstance(r, dict) or not r for r in records)):
                raise ValueError("应改、保护两组均须提供独立的非空记录。")
        examples = row["affected"] + row["protected"]
        if any(r.keys() != examples[0].keys() for r in examples):
            raise ValueError("应改与保护样本应使用同一组字段，以便比较。")
        if len({canonical_json(r) for r in examples}) != len(examples):
            raise ValueError("应改与保护样本必须是不同的记录。")
        if not isinstance(row.get("bindings", {}), dict) or not isinstance(row.get("expected_after", {}), dict):
            raise ValueError("bindings 和 expected_after 必须是字段对象。")
        if any(not _IDENTIFIER.fullmatch(key) for key in row.get("bindings", {})):
            raise ValueError("bindings 只接受变量名，不接受表达式。")
    return checks


def _inputs(node):
    return (node.get("paramsValue") or {}).get("inputParams") or {}


def _model(inputs):
    selector = inputs.get("modelName")
    return selector.get("modelName", "") if isinstance(selector, dict) else ""


def _leaves(tree):
    if isinstance(tree, dict):
        if "Field" in tree:
            yield tree
        for child in tree.get("Filters") or ():
            yield from _leaves(child)


def _semantic(tree):
    if isinstance(tree, dict) and "Filters" in tree:
        return (tree.get("Logic"), [_semantic(child) for child in tree["Filters"]])
    if isinstance(tree, dict):
        return (tree.get("Field"), tree.get("type"), tree.get("Operator"), _operand(tree))
    return tree


def _operand(leaf):
    code = (leaf.get("ParamInput") or {}).get("code")
    return leaf.get("value") if code is None else code


def _conjuncts(tree):
    if isinstance(tree, dict) and tree.get("Logic") == "And":
        return {term for child in tree.get("Filters", []) for term in _conjuncts(child)}
    return {canonical_json(_semantic(tree))}


def _value(code, bindings):
    if not isinstance(code, str):
        return _UNKNOWN
    code = code.strip()
    if code in {"null", "true", "false", "default", "this", "base"}:
        return _UNKNOWN
    if _IDENTIFIER.fullmatch(code):
        return bindings.get(code, _UNKNOWN)
    # Only simple, unescaped native literals. C# escapes and coercions need their runtime.
    if re.fullmatch(r'"[^"\\\x00-\x1f]*"', code):
        return code[1:-1]
    if re.fullmatch(r"-?(?:0|[1-9][0-9]*)", code):
        return int(code) if len(code.lstrip("-")) <= 19 else _UNKNOWN
    index = _RECORD_FIELD.fullmatch(code)
    if index and isinstance(bindings.get(index[1]), dict):
        return bindings[index[1]].get(index[2], _UNKNOWN)
    return _UNKNOWN


def _match(tree, record, bindings):
    if not isinstance(tree, dict):
        return None
    if "Filters" in tree:
        children = tree["Filters"]
        if not isinstance(children, list) or not children or tree.get("Logic") not in {"And", "Or"}:
            return None
        observed = [_match(child, record, bindings) for child in children]
        decisive = tree["Logic"] == "Or"
        if decisive in observed:
            return decisive
        return None if None in observed else not decisive
    field, op = tree.get("Field"), tree.get("Operator")
    if op not in {"Equal", "NotEqual"} or field not in record:
        return None
    left, right = record[field], _value(_operand(tree), bindings)
    native = str(tree.get("type") or "").upper()
    if native in _INTEGER_TYPES and type(left) is int and type(right) is int:
        equal = left == right
    elif native in _TEXT_TYPES and type(left) is str and type(right) is str:
        if left == right:
            equal = True
        elif (re.fullmatch(r"[A-Za-z0-9_-]+", left) and re.fullmatch(r"[A-Za-z0-9_-]+", right)
              and re.findall(r"[0-9]", left) != re.findall(r"[0-9]", right)):
            # Distinct ASCII digits cannot be made equal by case/accent folding.
            equal = False
        else:
            return None
    else:
        return None
    return equal if op == "Equal" else not equal


_DICTIONARY = re.compile(r"new\s+Dictionary\s*<\s*string\s*,\s*object\s*>\s*\{(.*)\}\s*", re.S)
_ENTRY = re.compile(r'\s*\{\s*"([A-Za-z_][A-Za-z_0-9]*)"\s*,\s*("[^"\\]*"|[A-Za-z_][A-Za-z_0-9.]*|-[0-9]+|[0-9]+)\s*\}\s*')


def _dictionary_expression(node, predecessor):
    ref = (_inputs(node).get("dictName") or {}).get("code")
    if not isinstance(ref, str) or not _IDENTIFIER.fullmatch(ref):
        return ref
    output = ((predecessor.get("paramsValue") or {}).get("outputParams") or {}).get("variableName") or {}
    if (predecessor.get("elementKey") == "SetVariable" and predecessor.get("depth") == node.get("depth")
            and output.get("code") == ref and _inputs(predecessor).get("variableType") in {"any", "object", "dictionary"}):
        return (_inputs(predecessor).get("variableValue") or {}).get("code")
    return None


def _assignments(node, predecessor):
    inputs = _inputs(node)
    if node.get("elementKey") == "UpdateData":
        return {p["modelAttribute"]["Name"]: p for p in inputs.get("updateParams") or ()
                if isinstance(p, dict) and isinstance(p.get("modelAttribute"), dict) and p["modelAttribute"].get("Name")}
    if node.get("elementKey") != "UpdateDataByDict":
        return {}
    code = _dictionary_expression(node, predecessor)
    matched = _DICTIONARY.fullmatch(code.strip()) if isinstance(code, str) else None
    if not matched:
        return None
    # Accept only a complete literal. A computed key, initializer or mutation
    # between variable creation and consumption cannot certify its write set.
    body, offset, fields = matched[1].strip(), 0, {}
    while offset < len(body):
        pair = _ENTRY.match(body, offset)
        if not pair or pair[1] in fields:
            return None
        fields[pair[1]] = {"name": {"code": pair[2]}}
        offset = pair.end()
        if offset < len(body):
            if body[offset] != ",":
                return None
            offset += 1
    for field in ["id", *re.split(r"[,，]", inputs.get("excludeFields") or "")]:
        fields.pop(field.strip(), None)
    return fields


def _input_name(code):
    if isinstance(code, str):
        match = _IDENTIFIER.fullmatch(code.strip()) or _RECORD_FIELD.fullmatch(code.strip())
        if match:
            return match[1] if match.lastindex else match[0]
    return None


@dataclass(frozen=True)
class _Assignment:
    kind: str
    code: str
    source: object = None

    def value(self, external):
        name = _input_name(self.code)
        if self.source is _UNKNOWN:
            return _UNKNOWN
        inputs = external if self.source is None else {name: self.source.value(external)}
        value = _value(self.code, inputs)
        if self.kind in {"any", "object"} or self.kind == "string" and type(value) is str:
            return value
        if self.kind == "number" and type(value) is int and -(2**31) <= value < 2**31:
            return value
        return _UNKNOWN


def write_contexts(nodes):
    """Snapshot only the local assignments consumed by each native write, in canvas order."""
    if not any(native_write(n) for n in nodes.values()):
        return {}
    definitions, contexts = {}, {}
    previous = {}
    for node in nodes.values():
        kind = node.get("elementKey")
        inputs = _inputs(node)
        outputs = (node.get("paramsValue") or {}).get("outputParams") or {}
        depth = tuple(node.get("depth") or ())

        def source(code):
            binding = definitions.get(_input_name(code))
            if binding is None:
                return None
            # A definition from another branch may not have run.
            origin_depth, assignment = binding
            return assignment if depth[:len(origin_depth)] == origin_depth else _UNKNOWN

        if kind in _MUTATIONS:
            predecessor = previous if kind == "UpdateDataByDict" else {}
            filters = {}
            for leaf in _leaves(inputs.get("whereConditions")):
                code = _operand(leaf)
                origin = source(code)
                if origin is not None:
                    filters[_input_name(code)] = origin
            values = {}
            if definitions:
                for field, param in (_assignments(node, predecessor) or {}).items():
                    code = (param.get("name") or {}).get("code")
                    origin = source(code)
                    if origin is not None:
                        values[field] = (_input_name(code), origin)
            contexts[node["key"]] = predecessor, filters, values

        if kind in {"SetVariable", "SetVariableValue"}:
            declare = kind == "SetVariable"
            target = ((outputs if declare else inputs).get("variableName") or {}).get("code")
            code = (inputs.get("variableValue" if declare else "attributeValue") or {}).get("code")
            name = _input_name(target)
            if name:
                origin = _UNKNOWN
                if name == target and isinstance(code, str) and (declare or not inputs.get("attributeName")):
                    origin = _Assignment(inputs.get("variableType", "any") if declare else "any", code, source(code))
                definitions[name] = (depth, origin)
        else:
            # A query or call output is computed locally, not a free sample input.
            for param in outputs.values():
                name = _input_name(param.get("code")) if isinstance(param, dict) else None
                if name:
                    definitions[name] = (depth, _UNKNOWN)
        previous = node
    return contexts


def _read_fields(canvas, model):
    readers = set()
    for group in canvas["actionData"]:
        for node in group.get("data", []):
            inp = _inputs(node)
            if node.get("elementKey") == "SelectData" and _model(inp) == model and (inp.get("dataType") or "model") == "model":
                tree = (inp.get("selectDataConfig") or {}).get("whereConditions") or inp.get("whereConditions")
                # A constant category/status filter is not an association. This
                # native equality reads the same join value from another row.
                for leaf in _leaves(tree):
                    field = leaf.get("Field")
                    code = _operand(leaf)
                    if leaf.get("Operator") != "Equal" or not isinstance(code, str) or not isinstance(field, str):
                        continue
                    access = re.fullmatch(r'([A-Za-z_][A-Za-z_0-9]*)\["([A-Za-z_][A-Za-z_0-9]*)"\]', code.strip())
                    if access and access[2] == field:
                        readers.add(field)
    return readers


def _result(node, check, shared, fields, unresolved_shared, locals_used):
    inp = _inputs(node)
    assignments = fields or {}
    result = {"model": _model(inp), "fields": sorted(assignments), "check_id": check.get("id", ""),
              "affected_count": len(check.get("affected", [])), "protected_count": len(check.get("protected", []))}
    def finish(status, reason):
        return {**result, "status": status, "reason": reason}
    if not check:
        return finish("unverified", "本次改变了写入范围或共享字段，需要该节点的应改和保护记录。")
    external = check.get("bindings", {})
    bindings = dict(external)
    unresolved_names = []
    for name, assignment in locals_used.items():
        value = assignment.value(external) if assignment is not _UNKNOWN else _UNKNOWN
        if value is _UNKNOWN:
            unresolved_names.append(name)
        elif name in external and canonical_json(value) != canonical_json(external[name]):
            return finish("failed", f"样本变量 {name} 与候选中实际赋给它的值不一致。")
        bindings[name] = value
    unknown = not result["model"] or unresolved_shared
    for side in ("affected", "protected"):
        for index, record in enumerate(check[side], 1):
            match = _match(inp.get("whereConditions"), record, bindings)
            if match is None:
                unknown = True
            elif match != (side == "affected"):
                reason = "漏掉应改记录" if side == "affected" else "命中受保护记录"
                return finish("failed", f"原生写入条件{reason}（第 {index} 条样本）。")
    expected = check.get("expected_after", {})
    for field, value in expected.items():
        p = assignments.get(field, {})
        actual = _value((p.get("name") or {}).get("code"), bindings)
        # Only accept a value when no conversion is needed for this native parameter.
        if (actual is _UNKNOWN or actual is None or (p.get("paramTypes") or "") not in
                ({"", "string"} if type(actual) is str else {"", "int"} if type(actual) is int else set())):
            unknown = True
        elif type(actual) is not type(value) or actual != value:
            return finish("failed", f"写入字段 {field} 的候选值与独立预期不符。")
    if shared - set(expected):
        return finish("unverified", "需要提供改写共享字段的预期值：" + "、".join(sorted(shared - set(expected))))
    if unresolved_shared:
        return finish("unverified", "本模型有按关联字段读取其他记录的节点；动态字典的实际写入字段无法确定。")
    if unknown:
        if unresolved_names:
            return finish("unverified", "写入时的本地变量值无法确定，样本不能覆盖候选赋值：" + "、".join(unresolved_names))
        return finish("unverified", "原生筛选、模型或赋值无法从这组样本确定；补全证据后再送审。")
    return finish("passed", "在此写节点上，应改和保护样本的匹配结果符合预期。")


def write_scope_check(node, prior, context, old_context, check, readers):
    kind = node["elementKey"]
    predecessor, local_filters, local_values = context
    old_predecessor, old_filters, old_values = old_context
    inp, previous = _inputs(node), _inputs(prior)
    same_source = kind == prior.get("elementKey") and _model(inp) == _model(previous)
    tree, old_tree = inp.get("whereConditions"), previous.get("whereConditions")
    retained_inputs = all(local_filters.get(name) == old_filters.get(name) for leaf in _leaves(old_tree)
                          if (name := _input_name(_operand(leaf))) is not None)
    narrowed = (same_source and retained_inputs and prior.get("depth") == node.get("depth") and
                (_semantic(tree) == _semantic(old_tree) or bool(old_tree) and _conjuncts(old_tree) <= _conjuncts(tree)))
    fields = _assignments(node, predecessor)
    old_fields = (_assignments(prior, old_predecessor) or {}) if same_source else {}
    changed_dict = kind == "UpdateDataByDict" and (
        not same_source or inp.get("dictName") != previous.get("dictName")
        or inp.get("excludeFields") != previous.get("excludeFields")
        or _dictionary_expression(node, predecessor) != _dictionary_expression(prior, old_predecessor))
    changed_fields = {f for f, value in (fields or {}).items() if
                      (value.get("paramTypes"), (value.get("name") or {}).get("code")) !=
                      (old_fields.get(f, {}).get("paramTypes"), (old_fields.get(f, {}).get("name") or {}).get("code"))
                      or local_values.get(f) != old_values.get(f)}
    read_fields = readers(_model(inp)) if changed_fields or (fields is None and changed_dict) else set()
    # Do not identify an association by its name: a native reader actually
    # filters the same model on that field in the old or current canvas.
    shared = changed_fields & read_fields
    unresolved_shared = fields is None and bool(read_fields) and changed_dict
    if check and check["target"]["element_key"] != kind:
        raise ValueError("写入范围检查的元件类型与候选不一致。")
    # DeleteData's generator branches on the raw isDelete value: false/missing
    # writes isDeleted=1; a truthy value calls DeleteModelData instead.
    physical = kind == "DeleteData" and _physical_delete(inp)
    enters_physical = physical and (prior.get("elementKey") != kind or not _physical_delete(previous))
    if not narrowed or shared or unresolved_shared or enters_physical or check:
        locals_used = dict(local_filters)
        locals_used.update(local_values[f] for f in check.get("expected_after", {}) if f in local_values)
        result = _result(node, check, shared, fields, unresolved_shared, locals_used)
        if kind == "DeleteData":
            mode = "physical" if physical else "soft"
            if "delete_mode" in check and check["delete_mode"] != mode:
                result.update(status="failed", reason="候选删除方式与预期不一致。")
            if enters_physical:
                change = "逻辑删除改为物理删除" if prior.get("elementKey") == kind else "新增物理删除"
                result["delete_mode"] = "physical"
                if "delete_mode" not in check and result["status"] != "failed":
                    result.update(status="unverified", reason="须先确认物理删除，再用 delete_mode=physical 和应删／保留样本核对。")
                result["reason"] = change + "：将删除命中记录，而不是只设置删除标记。" + result["reason"]
        return result
    return None


def _physical_delete(inputs):
    value = inputs.get("isDelete")
    # JS objects (including empty containers) are truthy in the native generator.
    return isinstance(value, (dict, list)) or bool(value)


def native_write(node):
    return bool(node and node.get("elementKey") in _MUTATIONS)


def model_readers(before, after, model):
    return _read_fields(before, model) | _read_fields(after, model)
