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

    def test_portable_package_supplies_backend_contract_without_source_checkout(self):
        package = SimpleNamespace(package_id="a" * 64, contracts={"constant_query": {
            "formatter_verified": True,
            "service_base_verified": True,
            "special_operators": ["isnull"],
            "formatter_text_sha256": "b" * 64,
            "service_base_text_sha256": "c" * 64,
        }})
        config = SimpleNamespace(compiler_package="portable/compiler", backend_repo="missing/backend",
                                 runtime_references=self.config.runtime_references)
        with patch("gxp_editor.constant_query_evidence.load_portable_compiler", return_value=package) as load, \
             patch("gxp_editor.constant_query_evidence._read_source", side_effect=AssertionError("source read")) as read, \
             patch("gxp_editor.constant_query_evidence.enum_names", return_value={"Equal", "Any", "NotAny"}):
            invalid = check_constant_queries(config, invocation("Equal"), invocation("In"))
            special = check_constant_queries(config, invocation("Equal"), invocation("isnull"))
        load.assert_called_with("portable/compiler")
        read.assert_not_called()
        self.assertEqual(1, invalid["failed"])
        self.assertEqual(1, special["supported"])
        self.assertEqual(package.package_id, invalid["source_evidence"]["compiler_package_id"])
        self.assertEqual("FreeSql.dll", invalid["source_evidence"]["reference"])

    def test_portable_package_without_verified_backend_contract_stays_unverified(self):
        package = SimpleNamespace(package_id="a" * 64, contracts={"constant_query": {
            "formatter_verified": False,
            "service_base_verified": True,
            "special_operators": [],
            "formatter_text_sha256": "b" * 64,
            "service_base_text_sha256": "c" * 64,
        }})
        config = SimpleNamespace(compiler_package="portable/compiler", backend_repo="missing/backend",
                                 runtime_references=self.config.runtime_references)
        with patch("gxp_editor.constant_query_evidence.load_portable_compiler", return_value=package), \
             patch("gxp_editor.constant_query_evidence._read_source", side_effect=AssertionError("source read")) as read, \
             patch("gxp_editor.constant_query_evidence.enum_names") as enum:
            report = check_constant_queries(config, "", invocation("In"))
        read.assert_not_called()
        enum.assert_not_called()
        self.assertEqual((report["failed"], report["unverified"]), (0, 1))
