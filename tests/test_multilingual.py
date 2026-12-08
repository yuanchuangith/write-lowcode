from __future__ import annotations

import copy
import json
import unittest

from gxp_editor.multilingual import normalize_multilingual_entries, validate_multilingual_bindings


def entry(key="i18n-ab12cd34", *, kinds=None):
    return {
        "key": key,
        "kind_items": kinds or [
            {"kind_name": "简体中文", "kind_code": "zh-cn", "lang_text": "请填写姓名"},
            {"kind_name": "English", "kind_code": "en", "lang_text": "Enter a name"},
        ],
    }


def record(key, language="js", **overrides):
    multilingual_value = f"{{multilingual}}global.{key}"
    code = f'inbiz.utils.getMessage("{key}")' if language == "js" else f'"{multilingual_value}"'
    return {
        "paramTypes": "systemVariable",
        "value": "systemVariable-lang",
        "dataType": "string",
        "label": f"多语言 - {key}",
        "code": code,
        "objectAttribute": None,
        "lang": multilingual_value,
        **overrides,
    }


def canvas(bindings=()):
    groups = []
    for index, binding in enumerate(bindings):
        language = "js" if binding["code"].startswith("inbiz.utils.getMessage(") else "csharp"
        groups.append({"key": f"group-{index}", "actionType": language, "data": [{
            "key": f"message-{index}", "elementKey": "SetVariable", "paramsValue": {
                "inputParams": {"value": binding}, "outputParams": {},
            },
        }]})
    return {"actionData": groups, "globalVariables": []}


class MultilingualEntryTests(unittest.TestCase):
    def test_none_and_empty_are_no_ops(self):
        self.assertEqual(normalize_multilingual_entries(None), [])
        self.assertEqual(normalize_multilingual_entries([]), [])
        self.assertIsNone(validate_multilingual_bindings(None, canvas(), canvas()))

    def test_normalizes_copy_without_mutating_caller_data(self):
        supplied = [entry()]
        original = copy.deepcopy(supplied)
        normalized = normalize_multilingual_entries(supplied)
        self.assertEqual(normalized[0]["key"], original[0]["key"])
        self.assertEqual(normalized[0]["site_type"], 1)
        self.assertIsNot(normalized, supplied)
        self.assertIsNot(normalized[0], supplied[0])
        self.assertEqual(supplied, original)

    def test_exact_platform_key_example_and_lowercase_alphanumeric_shape(self):
        for key in ("i18n-3wkityd9", "i18n-00000000", "i18n-a0b1c2d3", "i18n-zzzz9999"):
            with self.subTest(key=key):
                normalized = normalize_multilingual_entries([entry(key)])[0]
                self.assertEqual(normalized["key"], key)
                self.assertEqual(normalized["site_type"], 1)

    def test_rejects_bad_entry_key_scope_languages_and_duplicate_keys(self):
        cases = [
            ([entry("old-key")], "key"),
            ([entry("i18n-Ab12cd34")], "key"),
            ([entry(kinds=[{"kind_name": "中文", "kind_code": "zh-cn", "lang_text": "字" * 501},
                         {"kind_name": "English", "kind_code": "en", "lang_text": "English"}])], "500 characters"),
            ([entry(kinds=[{"kind_name": "Chinese", "kind_code": "zh-cn", "lang_text": "中文"}])], "at least two"),
            ([entry(kinds=[{"kind_name": "中文", "kind_code": "zh-cn", "lang_text": "中文"},
                         {"kind_name": "English", "kind_code": "zh-cn", "lang_text": "English"}])], "duplicated"),
            ([entry(kinds=[{"kind_name": "中文", "kind_code": "en", "lang_text": "中文"},
                         {"kind_name": "English", "kind_code": "fr", "lang_text": "English"}])], "zh-cn"),
            ([entry(), entry()], "duplicated"),
            ([{**entry(), "site_type": 1}], "only key and kind_items"),
            ([entry(kinds=[{"kind_name": "中文", "kind_code": "zh-cn", "lang_text": "   "},
                         {"kind_name": "English", "kind_code": "en", "lang_text": "English"}])], "lang_text"),
            ("not-a-list", "array"),
        ]
        for value, message in cases:
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, message):
                normalize_multilingual_entries(value)


class MultilingualBindingTests(unittest.TestCase):
    def test_valid_static_js_and_csharp_bindings(self):
        js = record("i18n-ab12cd34", "js")
        csharp = record("i18n-ef56gh78", "csharp")
        entries = [entry("i18n-ab12cd34"), entry("i18n-ef56gh78")]
        before = canvas()
        after = canvas([js, csharp])
        encoded_before = json.dumps(before, ensure_ascii=False)
        encoded_after = json.dumps(after, ensure_ascii=False)
        self.assertIsNone(validate_multilingual_bindings(entries, encoded_before, encoded_after))

    def test_each_new_entry_requires_candidate_native_paraminput_binding(self):
        with self.assertRaisesRegex(ValueError, "must be referenced"):
            validate_multilingual_bindings([entry()], canvas(), canvas())

    def test_baseline_must_not_already_reference_a_new_key(self):
        key = "i18n-ab12cd34"
        with self.assertRaisesRegex(ValueError, "already referenced by the baseline"):
            validate_multilingual_bindings([entry(key)], canvas([record(key)]), canvas([record(key)]))

    def test_mismatched_language_key_and_generated_code_are_rejected(self):
        key = "i18n-ab12cd34"
        bad_records = [
            record(key, lang="{multilingual}global.i18n-other00"),
            record(key, code='inbiz.utils.getMessage("other-key")'),
            record(key, code='inbiz.utils.getMessage("i18n-ab12cd34") + suffix'),
            record(key, dataType="number"),
            record(key, paramTypes="custom"),
            record(key, objectAttribute="runtimeValue"),
            record(key, "csharp", code="dynamicLookup(key)"),
        ]
        for bad in bad_records:
            with self.subTest(record=bad), self.assertRaises(ValueError):
                validate_multilingual_bindings([entry(key)], canvas(), canvas([bad]))

    def test_key_embedded_in_arbitrary_code_is_rejected(self):
        key = "i18n-ab12cd34"
        dynamic = record(key, code=f'inbiz.utils.getMessage("{key}")', lang=f"translate({key})")
        with self.assertRaisesRegex(ValueError, "exact static global binding"):
            validate_multilingual_bindings([entry(key)], canvas(), canvas([dynamic]))

    def test_bad_canvas_json_and_shape_fail_closed(self):
        with self.assertRaisesRegex(ValueError, "valid canvas JSON"):
            validate_multilingual_bindings([entry()], "{", canvas([record("i18n-ab12cd34")]))
        with self.assertRaisesRegex(ValueError, "actionData array"):
            validate_multilingual_bindings([entry()], canvas(), {"actionData": {}})


if __name__ == "__main__":
    unittest.main()
