"""Read-only native edit evidence assembled from one validated session snapshot."""
from __future__ import annotations

import hashlib
import hmac
import math
from copy import deepcopy
from typing import Any

from .native_catalog import NativeCatalogError, validated_catalog
from .reference_repair import _catalog
from .operation_preflight import SCHEMA_VERSION, UNSAFE, atomic_parameters, operation_shape, same_json, pointer_tokens
from .value_transport import value_summary
from .hashing import canonical_json


class EditContextError(ValueError):
    def __init__(self, message, *, group_key=None, node_key=None, reason_code="invalid_edit_context"):
        super().__init__(message)
        self.details = {"phase": "edit_context", "reason_code": reason_code,
                        "group_key": group_key[:256] if type(group_key) is str else None,
                        "node_key": node_key[:256] if type(node_key) is str else None,
                        "refresh_scope": "target_context"}


MAX_CONTEXT_BYTES = 1024 * 1024
CONTEXT_PAGE_BYTES = 16 * 1024
OPERATION_PAGE_SIZE = 64
SUMMARY_OPERATION_PAGE_SIZE = 8
SUMMARY_INLINE_VALUE_BYTES = 1024
SUMMARY_INLINE_TOTAL_BYTES = 4096
SUMMARY_VARIABLE_TOTAL_BYTES = 2048
SUMMARY_VARIABLE_PAGE_SIZE = 10


def _text(value, name):
    if type(value) is not str or not value.strip() or len(value) > 512:
        raise EditContextError(f"{name} must be a nonblank string of at most 512 characters")
    return value


def _objects(value, name):
    if type(value) is not list or any(type(item) is not dict for item in value):
        raise EditContextError(name + " must be an array of objects")
    return value


def _unique(items, name):
    result = {}
    for item in items:
        key = _text(item.get("key"), name + ".key")
        if key in result:
            raise EditContextError(name + " contains a duplicate key: " + key)
        result[key] = item
    return result


def _summary(node, index):
    return {"node_key": node["key"], "line": index + 1, "title": node.get("title"),
            "element_key": node["elementKey"]}


def _params(node):
    return {"params_value": deepcopy(node.get("paramsValue")), "params_value_present": "paramsValue" in node}


def _pointer(parts):
    return "/" + "/".join(part.replace("~", "~0").replace("/", "~1") for part in parts)


def _check_paths(paths):
    if type(paths) is not list or not 1 <= len(paths) <= 32 or any(
            type(path) is not str or not path.startswith("/") or len(path) > 2048 for path in paths
    ) or len(set(paths)) != len(paths):
        raise EditContextError("parameter_paths must contain 1 to 32 unique JSON parameter pointers")


def context_page_cursor(cursor, binding, secret, position=None):
    """Sign the position and all data that decides which evidence that position means."""
    if position is None and not cursor:
        return None
    try:
        if position is None:
            prefix, operation, node, row, signature = cursor.split(".")
            if prefix != "ec1" or len(cursor) > 110:
                raise ValueError
            position = tuple(int(value) for value in (operation, node, row))
            if min(position) < 0:
                raise ValueError
        raw = canonical_json({"purpose": "edit_context_page_v1", "binding": binding, "position": position})
        mac = hmac.new(secret.encode(), raw.encode(), hashlib.sha256).hexdigest()
        token = f"ec1.{position[0]}.{position[1]}.{position[2]}.{mac}"
        if not cursor:
            return token
        if not hmac.compare_digest(mac, signature):
            raise ValueError
        return position
    except (ValueError, TypeError, AttributeError) as exc:
        raise EditContextError("Invalid or stale page_cursor; repeat the original request without it",
                               reason_code="stale_edit_context_cursor") from exc


def _operation_templates(group, node):
    """Yield incomplete safe shapes, referring to existing evidence instead of copying values."""
    params = node.get("paramsValue")
    if type(params) is not dict:
        return
    atomic = atomic_parameters(node["elementKey"])

    def row_identity(value):
        if type(value) is str and value.strip():
            return ("string", value)
        if type(value) in (int, float) and math.isfinite(value) and value == int(value) and abs(value) <= 9007199254740991:
            return ("number", value)
        return None

    def walk(value, parts):
        path = _pointer(parts)
        template = {"operation": "set_parameter", "action_group_key": group["key"],
                    "target_node_key": node["key"], "expected_element_key": node["elementKey"], "path": path}
        yield {"template": template, "complete": False, "required_inputs": ["expected_old_value", "value"],
               "expected_old_value_ref": {"node_key": node["key"], "field": "params_value", "path": path},
               "replacement_kind": "whole_array" if type(value) is list else "whole_paraminput" if parts in atomic else "existing_value",
               "preserve_record_keys": type(value) is dict}
        if type(value) is list:
            # Arrays cannot be traversed by indexes. Advertise only existing unique native selectors.
            for field in ("id", "key"):
                counts = {}
                for row in value:
                    candidate = row.get(field) if type(row) is dict else None
                    identity = row_identity(candidate)
                    if identity is not None:
                        counts[identity] = counts.get(identity, 0) + 1
                for row in value:
                    candidate = row.get(field) if type(row) is dict else None
                    identity = row_identity(candidate)
                    if identity is None or counts[identity] != 1:
                        continue
                    selector = {"field": field, "value": candidate}
                    yield {"template": {**template, "operation": "set_array_item", "item_key": selector},
                           "complete": False, "required_inputs": ["expected_old_value", "value"],
                           "expected_old_value_ref": {"node_key": node["key"], "field": "params_value", "path": path, "item_key": selector},
                           "replacement_kind": "whole_array_item", "preserve_native_id_and_key": True,
                           "preserve_record_keys": True}
        elif type(value) is dict and parts not in atomic:
            for key, item in value.items():
                if key not in UNSAFE:
                    yield from walk(item, parts + [key])

    for section in ("inputParams", "outputParams"):
        for key, value in params.get(section, {}).items():
            if key not in UNSAFE:
                yield from walk(value, [section, key])


def _compact_guard_values(node, templates):
    """Return exact page guards without resending unrelated node evidence."""
    values = []
    params = node.get("paramsValue")
    for row in templates:
        reference = row["expected_old_value_ref"]
        path = reference["path"]
        value = params
        for token in path[1:].split("/"):
            value = value[token.replace("~1", "/").replace("~0", "~")]
        selector = reference.get("item_key")
        if selector is not None:
            value = next(item for item in value if type(item) is dict and selector["field"] in item
                         and same_json(item[selector["field"]], selector["value"]))
        values.append({"path": path, **({"item_key": deepcopy(selector)} if selector is not None else {}),
                       "value": deepcopy(value)})
        row["expected_old_value_ref"] = {"node_key": node["key"], "field": "parameter_guards",
                                          "guard_index": len(values) - 1}
    return values


def build_edit_context(design: dict[str, Any], registry: dict[str, Any], targets: list[dict[str, str]], *,
                       operation_cursor: int = 0, include_context: bool | None = None,
                       response_detail: str = "full", parameter_paths: list[str] | None = None,
                       include_visible_variables: bool = False, variable_offset: int = 0,
                       bounded: bool = False) -> dict[str, Any]:
    """No IO, generation or inference: expose exact parameters and picker scope.

    Caller owns session authorization, baseline/compiler binding and freshness.
    Native function bodies are not present in the registry and remain unparsed.
    """
    if type(operation_cursor) is not int or operation_cursor < 0:
        raise EditContextError("operation_cursor must be a nonnegative integer from the preceding context page")
    if include_context is not None and type(include_context) is not bool:
        raise EditContextError("include_context must be a boolean when provided")
    if type(include_visible_variables) is not bool:
        raise EditContextError("include_visible_variables must be a boolean")
    if type(variable_offset) is not int or variable_offset < 0:
        raise EditContextError("variable_offset must be a nonnegative integer")
    if response_detail not in {"summary", "full"}:
        raise EditContextError("response_detail must be summary or full")
    if parameter_paths is not None:
        _check_paths(parameter_paths)
    if type(targets) is not list or not 1 <= len(targets) <= 10:
        raise EditContextError("targets must contain 1 to 10 exact group_key/node_key objects")
    selected, seen, path_selection = [], set(), {}
    for target in targets:
        if type(target) is not dict or set(target) - {"parameter_paths"} != {"group_key", "node_key"}:
            raise EditContextError("Each target must contain group_key, node_key and optional parameter_paths")
        pair = (_text(target["group_key"], "target.group_key"), _text(target["node_key"], "target.node_key"))
        if pair in seen:
            raise EditContextError("targets contains a duplicate group/node")
        seen.add(pair)
        selected.append(pair)
        if "parameter_paths" in target:
            if parameter_paths is not None:
                raise EditContextError("Use either shared parameter_paths or per-target parameter_paths")
            _check_paths(target["parameter_paths"])
            path_selection[pair] = target["parameter_paths"]
    try:
        elements, groups, locations = validated_catalog(design, registry, selected=selected)
    except NativeCatalogError as exc:
        raise EditContextError(str(exc), group_key=exc.group_key, node_key=exc.node_key,
                               reason_code=exc.reason_code) from exc
    # Retain only parents needed by selected targets, after validating every node.
    parent_keys = {}
    for group, _, node in list(locations.values()):
        parent_keys.setdefault(group["key"], set()).update(node.get("depth", []))
    for group_key, keys in parent_keys.items():
        if keys:
            for index, parent in enumerate(groups[group_key]["data"]):
                if parent["key"] in keys:
                    locations[group_key, parent["key"]] = (groups[group_key], index, parent)
    nodes = []
    summary = response_detail == "summary" and include_context is None
    focused_full = (response_detail == "full" and include_context is None
                    and (parameter_paths is not None or bool(path_selection)))
    compact = not include_context if include_context is not None else operation_cursor > 0
    page_size = SUMMARY_OPERATION_PAGE_SIZE if summary else OPERATION_PAGE_SIZE
    template_index, displayed_templates = 0, 0
    inline_budget, variable_budget = SUMMARY_INLINE_TOTAL_BYTES, SUMMARY_VARIABLE_TOTAL_BYTES
    for pair in selected:
        if pair not in locations:
            raise EditContextError("Target group/node does not exist: " + "/".join(pair),
                                   group_key=pair[0], node_key=pair[1], reason_code="target_not_found")
        group, index, node = locations[pair]
        paths = path_selection.get(pair, parameter_paths)
        parents = []
        if not compact and not summary and not focused_full:
            for parent_key in node.get("depth", []):
                _, parent_index, parent = locations[group["key"], parent_key]
                parents.append({**_summary(parent, parent_index), **_params(parent), "depth": deepcopy(parent.get("depth", []))})
        elif focused_full:
            parents = [_summary(locations[group["key"], key][2], locations[group["key"], key][1])
                       for key in node.get("depth", [])]
        templates, found_paths = [], set()
        for template in _operation_templates(group, node):
            path = template["template"]["path"]
            if paths is not None and path not in paths:
                continue
            found_paths.add(path)
            if operation_cursor <= template_index < operation_cursor + page_size:
                templates.append(template)
                displayed_templates += 1
            template_index += 1
        if paths is not None and set(paths) - found_paths:
            raise EditContextError("parameter_paths must select existing editable parameter paths of the target",
                                   group_key=group["key"], node_key=node["key"])
        native = elements[node["elementKey"]]
        query_contract = registry.get("query_filter_contract")
        has_query_contract = (type(query_contract) is dict and node["elementKey"] in
                              query_contract.get("condition_paths", {}))
        insertion_available = native.get("level_marker") is True and (
            native.get("end_marker") is not True or node["elementKey"] in {"Catch", "Finally", "Else", "ElseIfCondition"})
        edit_options = {"schema_version": SCHEMA_VERSION, "parameter_operations": templates,
                        "atomic_parameter_paths": [_pointer(parts) for parts in atomic_parameters(node["elementKey"])],
                        "array_indexes_allowed": False, "source_evidence_required": True,
                        "insert_in_block": {"available": insertion_available}}
        if insertion_available:
            edit_options["insert_in_block"].update(template={"operation": "insert_in_block", "action_group_key": group["key"], "target_node_key": node["key"]},
                complete=False, required_inputs=["element_key"], native_validation_required=True)
        if summary:
            from .edit_guards import parameter_value
            parameters = []
            for template in templates:
                operation = template["template"]
                value = parameter_value(design, group["key"], node["key"], operation["path"], operation.get("item_key"))
                parameter_summary = value_summary(value, max_inline_bytes=min(SUMMARY_INLINE_VALUE_BYTES, inline_budget))
                if type(value) in (str, dict, list) and parameter_summary["value_complete"]:
                    inline_budget -= parameter_summary["utf8_bytes"]
                parameters.append({"path": operation["path"],
                    **({"item_key": deepcopy(operation["item_key"])} if "item_key" in operation else {}),
                    **parameter_summary, "read_value": {"tool": "read_edit_value", "arguments": {
                        "group_key": group["key"], "node_key": node["key"], "path": operation["path"],
                        **({"item_key": deepcopy(operation["item_key"])} if "item_key" in operation else {})}}})
            evidence = {"parameters": parameters, "params_value_present": "paramsValue" in node,
                "parents": [_summary(locations[group["key"], key][2], locations[group["key"], key][1])
                            for key in node.get("depth", [])],
                "native_contract_summary": {"key": native["key"], "name": native.get("name"),
                    "input_params_count": len(native.get("input_params", [])),
                    "output_params_count": len(native.get("output_params", []))},
                "evidence_omitted": ["params_value", "parent_parameters", "visible_variables", "native_contract"],
                "full_context": {"tool": "inspect_edit_context", "arguments": {
                    "targets": [{"group_key": group["key"], "node_key": node["key"]}], "response_detail": "full"}}}
            if include_visible_variables:
                variables = _catalog(design, group, index, elements)
                if variable_offset > len(variables):
                    raise EditContextError("variable_offset is outside this node's visible variable catalog",
                                           group_key=group["key"], node_key=node["key"])
                variable_page = []
                oversized = None
                for variable_index, variable in enumerate(variables[variable_offset:variable_offset + SUMMARY_VARIABLE_PAGE_SIZE], variable_offset):
                    size = len(canonical_json(variable).encode("utf-8"))
                    if size > variable_budget:
                        if size > SUMMARY_VARIABLE_TOTAL_BYTES:
                            oversized = {"index": variable_index, "candidate_id": variable["candidate_id"], "utf8_bytes": size}
                        break
                    variable_page.append(deepcopy(variable))
                    variable_budget -= size
                next_offset = variable_offset + len(variable_page)
                complete = next_offset >= len(variables)
                evidence["visible_variables"] = variable_page
                evidence["visible_variables_page"] = {"offset": variable_offset,
                    "next_offset": None if complete else next_offset, "total": len(variables),
                    "returned": len(variable_page), "complete": complete, "truncated": not complete,
                    "entries_complete": True, "page_size": SUMMARY_VARIABLE_PAGE_SIZE,
                    "request_budget_bytes": SUMMARY_VARIABLE_TOTAL_BYTES,
                    **({"oversized_entry": oversized, "fallback": "Read this node's full_context only if this exact variable is needed; no partial variable reference was returned."}
                       if oversized is not None else {}),
                    **({"continuation": "Keep the same context_binding. Read this node alone with include_visible_variables=true and variable_offset=next_offset; all returned variable references are exact."}
                       if not complete and oversized is None else {})}
                evidence["evidence_omitted"].remove("visible_variables")
        elif focused_full:
            contract_fields = {"input_params": set(), "output_params": set()}
            for path in {row["template"]["path"] for row in templates}:
                tokens = pointer_tokens(path)
                if len(tokens) < 2 or tokens[0] not in {"inputParams", "outputParams"}:
                    continue
                section = tokens[0]
                contract_section = "input_params" if section == "inputParams" else "output_params"
                parameter_key = tokens[1]
                contract_fields[contract_section].add(parameter_key)
            selected_contract = {"key": native["key"], "name": native.get("name")}
            for section in ("input_params", "output_params"):
                selected_contract[section] = [deepcopy(item) for item in native.get(section, [])
                                              if item.get("key") in contract_fields[section]]
            evidence = {"parameter_guards": _compact_guard_values(node, templates), "parents": parents,
                "params_value_present": "paramsValue" in node,
                "native_contract": selected_contract,
                "evidence_omitted": ["params_value", "parent_parameters", "visible_variables",
                                     "unrequested_native_parameters", "operation_contracts"],
                "full_evidence_operation_cursor": 0}
            if include_visible_variables:
                evidence["visible_variables"] = deepcopy(_catalog(design, group, index, elements))
                evidence["evidence_omitted"].remove("visible_variables")
        else:
            evidence = ({"parameter_guards": _compact_guard_values(node, templates),
                     "evidence_omitted": ["params_value", "parents", "visible_variables", "native_contract"],
                     "full_evidence_operation_cursor": 0} if compact else {
                         **_params(node), "parents": parents,
                         "visible_variables": deepcopy(_catalog(design, group, index, elements)),
                          "native_contract": deepcopy(native)})
        if has_query_contract:
            evidence["query_filter_contract"] = {
                "schema_version": query_contract.get("schema_version"),
                "condition_paths": deepcopy(query_contract["condition_paths"][node["elementKey"]]),
                "operator_groups": deepcopy(query_contract.get("operator_groups")),
                "field_type_map": deepcopy(query_contract.get("field_type_map")),
                "sort_directions": deepcopy(query_contract.get("sort_directions")),
                "unknown_field_type": "Only operators present in the native groups are accepted; verify the real field type before selecting one.",
            }
        parameter_contract = registry.get("native_parameter_contract")
        if type(parameter_contract) is dict:
            primitive_enums = [deepcopy(item) for item in parameter_contract.get("primitive_enums", [])
                               if type(item) is dict and item.get("element_key") == node["elementKey"]]
            strict_inputs = [deepcopy(item) for item in parameter_contract.get("strict_input_parameters", [])
                             if type(item) is dict and item.get("element_key") == node["elementKey"]]
            if primitive_enums or strict_inputs:
                evidence["native_parameter_contract"] = {"schema_version": parameter_contract.get("schema_version"),
                    "primitive_enums": primitive_enums, "strict_input_parameters": strict_inputs}
        nodes.append({"group_key": group["key"], "group_title": group.get("title"), "language": group["actionType"],
                      **_summary(node, index), **evidence, "depth": deepcopy(node.get("depth", [])),
                      "previous": _summary(group["data"][index - 1], index - 1) if index else None,
                      "next": _summary(group["data"][index + 1], index + 1) if index + 1 < len(group["data"]) else None,
                      "edit_options": edit_options, "source_evidence_required": True,
                      "source_evidence_hint": "Registry definitions are exact; native generation/editor function bodies and their source locations are not parsed. Inspect source evidence when the structured contract is insufficient."})
    if operation_cursor > template_index:
        raise EditContextError("operation_cursor is outside this context; restart at operation_cursor=0 with the same targets")
    next_cursor = operation_cursor + displayed_templates if operation_cursor + displayed_templates < template_index else None
    context_detail = ("summary" if summary else "focused_full" if focused_full else
                      "compact_guards" if compact else "full_context")
    omitted_fields = []
    if focused_full:
        omitted_fields = ["params_value", "parent_parameters", "unrequested_native_parameters", "operation_contracts"]
        if not include_visible_variables:
            omitted_fields.append("visible_variables")
    elif compact or summary:
        omitted_fields = ["params_value", "parents", "native_contract", "operation_contracts"]
        if not (summary and include_visible_variables):
            omitted_fields.append("visible_variables")
    result = {"nodes": nodes, "read_only": True, "source_evidence_required": True,
              "context_detail": context_detail, "omitted_fields": omitted_fields,
              **({} if compact or summary or focused_full else {"operation_contracts": {name: operation_shape(name) for name in ("set_parameter", "set_array_item", "insert_in_block")}}),
              "operation_page": {"cursor": operation_cursor, "page_size": page_size,
                                  "evidence_mode": context_detail,
                                 "returned": displayed_templates, "total": template_index, "complete": next_cursor is None,
                                 "next_operation_cursor": next_cursor,
                                  "continuation": "Repeat with identical targets, parameter_paths and detail at next_operation_cursor. Require unchanged context_binding; restart if it changes. Summary uses signed guards; read_edit_value fetches needed values. Explicit include_context retains the legacy full/compact projection."},
              "next_operation_cursor": next_cursor}
    if not bounded and len(canonical_json(result).encode("utf-8")) > MAX_CONTEXT_BYTES:
        error = EditContextError("Edit context exceeds 1 MiB; reduce targets or inspect a smaller parameter contract",
                                 reason_code="edit_context_response_limit")
        error.details.update(context_detail=result["context_detail"], max_output_bytes=MAX_CONTEXT_BYTES,
                             next_step="No parameter or guard was truncated. Retry with fewer targets; for a single oversized value use readonly inspect_action with a focused value_path/value_offset. Request include_context=false to omit unrelated context.")
        raise error
    return result


def _project_node_rows(node, start, length, *, compact=False):
    options = node["edit_options"]
    operations = options["parameter_operations"][start:start + length]
    reduced = dict(node)
    if compact:
        keep = ("group_key", "node_key", "element_key", "line", "language", "edit_options")
        reduced = {key: node[key] for key in keep}
        reduced["metadata_omitted_for_budget"] = True
        reduced["full_context"] = {"tool": "inspect_edit_context", "arguments": {
            "targets": [{"group_key": node["group_key"], "node_key": node["node_key"]}],
            "include_context": True, "response_detail": "full"}}
    reduced["edit_options"] = {**options, "parameter_operations": operations}
    if "parameters" in node:
        reduced["parameters"] = node["parameters"][start:start + length]
    if "parameter_guards" in node:
        guards = node["parameter_guards"][start:start + length]
        reduced["parameter_guards"] = guards
        reduced["edit_options"]["parameter_operations"] = [
            {**item, "expected_old_value_ref": {**item["expected_old_value_ref"], "guard_index": index}}
            for index, item in enumerate(operations)]
    return reduced


def _share_query_contracts(nodes):
    shared = {}
    for node in nodes:
        contract = node.get("query_filter_contract")
        if contract is None:
            continue
        common = {key: value for key, value in contract.items() if key != "condition_paths"}
        identity = canonical_json(common)
        if identity in shared:
            node["query_filter_contract"] = {"condition_paths": contract["condition_paths"],
                                              "shared_from": shared[identity]}
        else:
            shared[identity] = {"group_key": node["group_key"], "node_key": node["node_key"]}


def bound_context_page(context, position, cursor_for, next_arguments):
    """Page logical evidence without splitting an exact value or old-value guard."""
    operation, first_node, first_row = position
    nodes = context["nodes"]
    original_next = context["next_operation_cursor"]
    base_page = context["operation_page"]

    def response(selected, next_position, count):
        visible = [dict(node) for node in selected]
        _share_query_contracts(visible)
        # Keep the legacy cursor when it can express this exact continuation.
        next_number = next_position[0] if next_position and next_position[1:] == (0, 0) else None
        cursor = cursor_for(next_position) if next_position else None
        return {**context, "nodes": visible, "next_operation_cursor": next_number, "next_page_cursor": cursor,
                "operation_page": {**base_page, "returned": count, "complete": next_position is None,
                    "next_operation_cursor": next_number,
                    "continuation": "Repeat identical read arguments with next_page_cursor. Fetch long values with read_edit_value."},
                "context_page": {"max_output_bytes": CONTEXT_PAGE_BYTES, "complete": next_position is None,
                    "deferred_parameters_present": any(node.get("deferred_parameters") for node in visible),
                    "next_read": {"tool": "inspect_edit_context",
                                  "reuse_request_arguments": True,
                                  "arguments": {**next_arguments, "page_cursor": cursor}} if cursor else None}}

    def continuation(index, end, total):
        if end < total:
            return (operation, index, end)
        if index + 1 < len(nodes):
            return (operation, index + 1, 0)
        return (original_next, 0, 0) if original_next is not None else None

    def fits(result):
        return len(canonical_json(result).encode("utf-8")) <= CONTEXT_PAGE_BYTES

    selected, count, page = [], 0, None
    for index in range(first_node, len(nodes)):
        node = nodes[index]
        start = first_row if index == first_node else 0
        operations = node["edit_options"]["parameter_operations"]
        total = len(operations)
        length = total - start
        full_node = _project_node_rows(node, start, length)
        result = response([*selected, full_node], continuation(index, total, total), count + length)
        if fits(result):
            selected.append(full_node)
            count += length
            page = result
            continue
        if selected:
            return page
        for compact in (False, True):
            for size in range(length - int(not compact), 0, -1):
                partial = _project_node_rows(node, start, size, compact=compact)
                if compact:
                    partial["full_context"]["arguments"].update(
                        session_id=next_arguments["session_id"], conversation_id=next_arguments["conversation_id"])
                result = response([partial], continuation(index, start + size, total), size)
                if fits(result):
                    return result
        if length:
            row = operations[start]["template"]
            partial = _project_node_rows(node, start, 0, compact=True)
            partial["full_context"]["arguments"].update(
                session_id=next_arguments["session_id"], conversation_id=next_arguments["conversation_id"])
            arguments = {"session_id": next_arguments["session_id"], "conversation_id": next_arguments["conversation_id"],
                         "group_key": node["group_key"], "node_key": node["node_key"], "path": row["path"]}
            if "item_key" in row:
                arguments["item_key"] = row["item_key"]
            partial["deferred_parameters"] = [{"path": row["path"],
                **({"item_key": row["item_key"]} if "item_key" in row else {}),
                "reason": "parameter_exceeds_context_budget",
                "read_value": {"tool": "read_edit_value", "arguments": arguments}}]
            result = response([partial], continuation(index, start + 1, total), 0)
        else:
            partial = _project_node_rows(node, start, 0, compact=True)
            partial["full_context"]["arguments"].update(
                session_id=next_arguments["session_id"], conversation_id=next_arguments["conversation_id"])
            result = response([partial], continuation(index, total, total), 0)
        if fits(result):
            return result
        raise EditContextError("Edit context metadata exceeds the 16 KiB page budget; use a smaller target or read_edit_value",
                               reason_code="edit_context_response_limit")
    if page is None:
        raise EditContextError("Edit context cursor is outside the requested target page",
                               reason_code="stale_edit_context_cursor")
    return page
