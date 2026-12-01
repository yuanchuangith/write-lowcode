"""Bounded discovery of session-native child action selectors and declarations."""
from __future__ import annotations

import json
import re

from .native_catalog import NativeCatalogError, validated_catalog
from .node_discovery import MAX_DISCOVERY_BYTES, NodeDiscoveryError, _display, _filter


_SAVE_METHOD_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


def native_capabilities(registry):
    supported = {entry["key"] for entry in registry.get("elements", ()) if entry.get("supported", True)}
    hook = registry.get("save_hook_contract") or {"element_key": "AfterSubmit", "status": "unavailable",
                                                  "reason": "native_submit_hook_contract_unverified"}
    return {"call_action": {"status": "supported" if "CallAction" in supported else "unavailable",
                             "element_key": "CallAction", "same_batch_target": "CallAction" in supported},
            "before_submit_backend": {**hook, "same_batch_target": hook.get("status") == "supported"},
            "runtime_verified": False}


def _declarations(group, section):
    params = group.get(section, [])
    if not isinstance(params, list):
        raise NodeDiscoveryError("Child declarations are not a native declaration array")
    result, keys, names = [], set(), set()
    for position, item in enumerate(params, 1):
        key, name = (item.get("key"), item.get("title")) if isinstance(item, dict) else (None, None)
        if (not isinstance(key, str) or not key or key in keys or not isinstance(name, str)
                or not name or name in names):
            raise NodeDiscoveryError("Child declaration keys and names must be unique nonblank text")
        keys.add(key)
        names.add(name)
        result.append({"key": key, "paramName": name, "position": position, "type": item.get("type"),
                       "required": section == "inputParams" and item.get("required") is True,
                       "template": {"paramName": name}, "required_from_caller": ["code"]})
    return result


def child_call_templates(design, registry, *, group_key, element_key="", query="", offset=0, limit=30):
    group_key = _filter(group_key, "group_key")
    query = _filter(query, "query", 200)
    if not group_key or type(element_key) is not str or element_key not in {"", "CallAction", "AfterSubmit"}:
        raise NodeDiscoveryError("Select an exact caller group key and CallAction or AfterSubmit")
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
        raise NodeDiscoveryError("Use offset >= 0 and limit between 1 and 100")
    try:
        _, groups, _ = validated_catalog(design, registry)
    except NativeCatalogError as exc:
        raise NodeDiscoveryError(str(exc), reason_code=exc.reason_code) from exc
    caller = groups.get(group_key)
    if caller is None:
        raise NodeDiscoveryError("Caller group key was not found in this snapshot", reason_code="target_not_found")
    capability = native_capabilities(registry)
    items, total = [], 0
    needle = query.casefold()
    for item in groups.values():
        target_key, title = item["key"], item.get("title") or ""
        if not isinstance(title, str):
            raise NodeDiscoveryError("Native child title must be text")
        if needle not in target_key.casefold() and needle not in title.casefold():
            continue
        if target_key == group_key or (caller["actionType"] == "csharp" and item["actionType"] != "csharp"):
            continue
        kinds = []
        if element_key in {"", "CallAction"} and capability["call_action"]["status"] == "supported":
            kinds.append("CallAction")
        if (element_key in {"", "AfterSubmit"} and capability["before_submit_backend"]["status"] == "supported"
                and caller["actionType"] == "js" and item["actionType"] == "csharp"
                and not item.get("inputParams") and _SAVE_METHOD_KEY.fullmatch(target_key)):
            kinds.append("AfterSubmit")
        if not kinds:
            continue
        if offset <= total < offset + limit:
            inputs = _declarations(item, "inputParams") if "CallAction" in kinds else []
            outputs = _declarations(item, "outputParams") if "CallAction" in kinds else []
            native_selector = {"value": target_key, "label": title, "actionType": item["actionType"],
                               "isActionSelect": True, "action": "openAction", "payload": {"id": target_key}}
            items.append({"group_key": target_key, "group_title": _display(title), "element_keys": kinds,
                          "language": item["actionType"], "selector": native_selector,
                          "input_slots": inputs, "output_slots": outputs})
        total += 1
    result = {"kind": "child_call_templates", "items": items, "total": total, "offset": offset, "limit": limit,
              "next_offset": offset + limit if offset + limit < total else None,
              "caller_group_key": group_key, "capabilities": capability, "read_only": True}
    if len(json.dumps(result, ensure_ascii=False).encode("utf-8")) > MAX_DISCOVERY_BYTES:
        raise NodeDiscoveryError("Child templates exceed the discovery size limit; use a smaller page",
                                 reason_code="node_discovery_response_limit")
    return result
