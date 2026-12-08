"""Normalize new multilingual entries and bind them only through native ParamInput values."""
from __future__ import annotations

import json
import re
from typing import Any


_KEY = re.compile(r"i18n-[a-z0-9]{8}\Z")
_KIND_CODE = re.compile(r"[a-z][a-z0-9-]{0,31}\Z")
_PARAM_FIELDS = {"paramTypes", "value", "dataType", "label", "code", "lang", "objectAttribute"}


def normalize_multilingual_entries(entries: Any) -> list[dict[str, Any]]:
    """Validate and copy the public snake_case entry contract; None/empty means no writes."""
    if entries is None or entries == []:
        return []
    if type(entries) is not list:
        raise ValueError("multilingual_entries must be an array")

    result: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for entry_index, entry in enumerate(entries):
        if type(entry) is not dict or set(entry) != {"key", "kind_items"}:
            raise ValueError(f"multilingual_entries[{entry_index}] must contain only key and kind_items")

        key = entry["key"]
        if type(key) is not str or not _KEY.fullmatch(key):
            raise ValueError(f"multilingual_entries[{entry_index}].key must match i18n- plus 8 lowercase letters or digits")
        if key in seen_keys:
            raise ValueError(f"multilingual_entries[{entry_index}].key is duplicated")
        seen_keys.add(key)

        items = entry["kind_items"]
        if type(items) is not list or len(items) < 2:
            raise ValueError(f"multilingual_entries[{entry_index}].kind_items must contain at least two languages")
        normalized_items: list[dict[str, str]] = []
        seen_codes: set[str] = set()
        for item_index, item in enumerate(items):
            path = f"multilingual_entries[{entry_index}].kind_items[{item_index}]"
            if type(item) is not dict or set(item) != {"kind_name", "kind_code", "lang_text"}:
                raise ValueError(f"{path} must contain only kind_name, kind_code, and lang_text")
            kind_name, kind_code, lang_text = item["kind_name"], item["kind_code"], item["lang_text"]
            if type(kind_name) is not str or not kind_name.strip() or "\0" in kind_name or len(kind_name) > 100:
                raise ValueError(f"{path}.kind_name must be nonblank and at most 100 characters")
            if type(kind_code) is not str or not _KIND_CODE.fullmatch(kind_code):
                raise ValueError(f"{path}.kind_code must be a lowercase language code")
            if kind_code in seen_codes:
                raise ValueError(f"{path}.kind_code is duplicated")
            seen_codes.add(kind_code)
            if type(lang_text) is not str or not lang_text.strip() or "\0" in lang_text:
                raise ValueError(f"{path}.lang_text must be nonblank text")
            if len(lang_text) > 500:
                raise ValueError(f"{path}.lang_text must not exceed the inbiz_language.LangText limit of 500 characters")
            normalized_items.append({
                "kind_name": kind_name,
                "kind_code": kind_code,
                "lang_text": lang_text,
            })
        if "zh-cn" not in seen_codes:
            raise ValueError(f"multilingual_entries[{entry_index}] must include zh-cn")
        result.append({"key": key, "site_type": 1, "kind_items": normalized_items})
    return result


def _canvas(value: Any, name: str) -> dict[str, Any]:
    if type(value) is str:
        try:
            value = json.loads(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{name} must contain valid canvas JSON") from exc
    if type(value) is not dict or type(value.get("actionData")) is not list:
        raise ValueError(f"{name} must contain an actionData array")
    return value


def _walk(value: Any, path: tuple[Any, ...] = ()):
    if type(value) is dict:
        yield path, value
        for key, child in value.items():
            yield from _walk(child, (*path, key))
    elif type(value) is list:
        for index, child in enumerate(value):
            yield from _walk(child, (*path, index))
    else:
        yield path, value


def _parameter_strings(canvas: dict[str, Any]):
    """Yield native action parameter paths and scalar values, not arbitrary canvas text."""
    for group_index, group in enumerate(canvas["actionData"]):
        if type(group) is not dict or type(group.get("data")) is not list:
            continue
        language = group.get("actionType")
        for node_index, node in enumerate(group["data"]):
            if type(node) is not dict or type(node.get("paramsValue")) is not dict:
                continue
            params = node["paramsValue"]
            for parameter_name in ("inputParams", "outputParams"):
                values = params.get(parameter_name)
                if values is None:
                    continue
                if type(values) is not dict:
                    raise ValueError("Native ParamInput bindings require parameter dictionaries")
                root = (group_index, node_index, "paramsValue", parameter_name)
                for path, item in _walk(values, root):
                    if type(item) is str:
                        yield language, path, item
                    elif type(item) is dict and "lang" in item:
                        yield language, path, item


def _matches_key(text: str, key: str) -> bool:
    pattern = rf"(?<![A-Za-z0-9_-])(?:\{{multilingual\}}global\.)?{re.escape(key)}(?![A-Za-z0-9_-])"
    return re.search(pattern, text) is not None


def _validate_native_parameter(
    record: dict[str, Any], language: Any, key: str, path: tuple[Any, ...]
) -> dict[tuple[Any, ...], str]:
    required = {"paramTypes", "value", "dataType", "code", "lang"}
    if (not required <= set(record) or set(record) - _PARAM_FIELDS
            or record.get("paramTypes") != "systemVariable"
            or record.get("value") != "systemVariable-lang"
            or record.get("dataType") != "string"):
        raise ValueError(f"Multilingual key {key} is not bound by a native multilingual ParamInput")
    if "label" in record and type(record["label"]) is not str:
        raise ValueError(f"Multilingual key {key} has an invalid ParamInput label")
    if "objectAttribute" in record and record["objectAttribute"] is not None:
        raise ValueError(f"Multilingual key {key} cannot use a dynamic object attribute")

    multilingual_value = f"{{multilingual}}global.{key}"
    if record.get("lang") != multilingual_value:
        raise ValueError(f"Multilingual key {key} must use its exact static global binding")
    if language == "js":
        expected_code = f'inbiz.utils.getMessage("{key}")'
    elif language == "csharp":
        expected_code = f'"{multilingual_value}"'
    else:
        raise ValueError(f"Multilingual key {key} must be bound from a JS or C# action group")
    if record.get("code") != expected_code:
        raise ValueError(f"Multilingual key {key} must use its native static {language} code")
    return {(path + ("lang",)): multilingual_value, (path + ("code",)): expected_code}


def validate_multilingual_bindings(entries: Any, baseline_data: Any, candidate_data: Any) -> None:
    """Require each new key to be absent before and referenced by native ParamInput after."""
    normalized = normalize_multilingual_entries(entries)
    if not normalized:
        return None

    baseline = _canvas(baseline_data, "baseline_data")
    candidate = _canvas(candidate_data, "candidate_data")
    keys = {entry["key"] for entry in normalized}
    for _, path, value in _parameter_strings(baseline):
        if type(value) is dict and type(value.get("lang")) is str:
            if any(value["lang"] == f"{{multilingual}}global.{key}" for key in keys):
                raise ValueError("A new multilingual key is already referenced by the baseline")
        if (type(value) is str and path[-1] != "label"
                and any(_matches_key(value, key) for key in keys)):
            raise ValueError("A new multilingual key is already referenced by the baseline")

    candidate_records: dict[str, list[tuple[Any, dict[str, Any], tuple[Any, ...]]]] = {key: [] for key in keys}
    for language, path, value in _parameter_strings(candidate):
        if type(value) is dict:
            lang = value.get("lang")
            if type(lang) is str:
                for key in keys:
                    if _matches_key(lang, key):
                        candidate_records[key].append((language, value, path))

    allowed_paths: dict[tuple[Any, ...], str] = {}
    for key, records in candidate_records.items():
        if not records:
            raise ValueError(f"New multilingual key {key} must be referenced by a native ParamInput in the candidate")
        for language, record, path in records:
            allowed_paths.update(_validate_native_parameter(record, language, key, path))

    for language, path, value in _parameter_strings(candidate):
        if (type(value) is str and path[-1] != "label"
                and any(_matches_key(value, key) for key in keys)):
            if allowed_paths.get(path) != value:
                raise ValueError("Multilingual keys may only be used in a native static ParamInput binding, not embedded code")
        if type(value) is dict:
            for key in keys:
                for field in ("lang", "code"):
                    field_value = value.get(field)
                    if type(field_value) is str and _matches_key(field_value, key):
                        expected = allowed_paths.get(path + (field,))
                        if expected != field_value:
                            raise ValueError("Multilingual keys may only be used in a native static ParamInput binding, not embedded code")
    return None
