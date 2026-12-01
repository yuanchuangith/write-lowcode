from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from gxp_editor.clr_enum_metadata import enum_names
from gxp_editor.constant_query_evidence import _BASE, _FORMATTER, check_constant_queries


def invocation(operator, *, receiver="_service", verbatim=False):
    tree = {"Logic": "And", "Filters": [{"Field": "id", "Operator": operator, "Value": "{{0}}"}]}
    text = json.dumps(tree, separators=(",", ":"))
    literal = '@"' + text.replace('"', '""') + '"' if verbatim else json.dumps(text)
    return f"public void Test() {{ var result = {receiver}.WhereFormat({literal}, ids); }}"


class ConstantQueryEvidenceTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="gxp-const-query-")))
        backend = root / _FORMATTER
        backend.parent.mkdir(parents=True)
        backend.write_text("""public DynamicFilterInfo WhereFormat(string where, params object[] paranames)
        { var fields = JsonConvert.DeserializeObject<CustomDynamicFilterInfo>(where);
          return ConvertToDynamicFilterInfo(fields); }
        public Dictionary<string, string> SortFormat(object opt) { return null; }
        private DynamicFilterInfo ConvertToDynamicFilterInfo(CustomDynamicFilterInfo custom)
        { var op = custom.Operator ?? "".ToLower();
          if (op == "isnull") return null;
          return new DynamicFilterInfo { Operator = (DynamicFilterOperator)Enum.Parse(typeof(DynamicFilterOperator), custom.Operator) }; }
        private const string END = "";""", encoding="utf-8")
        self.formatter = backend
        (root / _BASE).write_text("public BizflowsCsharpService _service;", encoding="utf-8")
        (root / "FreeSql.dll").write_bytes(b"synthetic-reference-fixture")
        self.config = SimpleNamespace(backend_repo=root, runtime_references=SimpleNamespace(path=root))

    def test_new_constant_in_rejected_with_reference_and_any_retained(self):
        with patch("gxp_editor.constant_query_evidence.enum_names", return_value={"Equal", "Any", "NotAny"}):
            invalid = check_constant_queries(self.config, invocation("Equal"), invocation("In", verbatim=True))
            passing = check_constant_queries(self.config, invocation("Equal"), invocation("Any"))
            special = check_constant_queries(self.config, invocation("Equal"), invocation("isnull"))
            case_sensitive = check_constant_queries(self.config, invocation("Equal"), invocation("IsNull"))
        self.assertFalse(invalid["runtime_verified"])
        self.assertEqual(1, invalid["failed"])
        self.assertEqual("/Filters/0/Operator", invalid["issues"][0]["json_path"])
        self.assertEqual(1, passing["supported"])
        self.assertEqual(0, passing["failed"])
        self.assertEqual(1, special["supported"])
        self.assertEqual(1, case_sensitive["failed"])

    def test_unchanged_legacy_other_object_and_dynamic_json_are_not_a_confirmed_error(self):
        constant = invocation("In")
        self.assertEqual({}, check_constant_queries(self.config, constant, constant + " // unrelated"))
        self.assertEqual({}, check_constant_queries(self.config, "", invocation("In", receiver="other")))
        with patch("gxp_editor.constant_query_evidence.enum_names", return_value={"Equal", "Any", "NotAny"}):
            unverified = check_constant_queries(self.config, "", "_service.WhereFormat(dynamicJson);")
            dynamic_leaf = check_constant_queries(self.config, "", constant.replace('id', '{{1}}'))
        self.assertEqual((0, 1), (unverified["failed"], unverified["unverified"]))
        self.assertEqual((0, 1), (dynamic_leaf["failed"], dynamic_leaf["unverified"]))

    def test_missing_source_or_assembly_enum_remains_unverified(self):
        self.assertEqual(1, check_constant_queries(self.config, "", invocation("In"))["unverified"])
        raw = self.formatter.read_text(encoding="utf-8")
        self.formatter.write_text("/* " + raw + " */", encoding="utf-8")
        with patch("gxp_editor.constant_query_evidence.enum_names", return_value={"Equal", "Any", "NotAny"}) as enum:
            result = check_constant_queries(self.config, "", invocation("In"))
        enum.assert_not_called()
        self.assertEqual((0, 1), (result["failed"], result["unverified"]))
        with self.assertRaises(ValueError):
            enum_names(b"not an assembly", "Sample", "Days")
