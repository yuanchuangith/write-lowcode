"""Check local formatter evidence without running C# or calling the database."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests.helpers import baseline
from gxp_editor.query_operand_evidence import check_query_operands


def canvas(code, *, language="csharp"):
    leaf = {"Field": "id", "Operator": "Any", "ParamInput": {"paramTypes": "custom", "code": code}}
    return {"actionData": [{"key": "g", "actionType": language, "data": [
        {"key": "n", "elementKey": "SelectData", "paramsValue": {"inputParams": {"modelName": "test",
            "selectDataConfig": {"whereConditions": {"Logic": "And", "Filters": [leaf]}}}}}
    ]}]}


class QueryOperandEvidenceTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        root = Path(folder)
        backend = root / "GxP2.Services/Business/BizflowsDesign/BizflowsCsharpService.cs"
        backend.parent.mkdir(parents=True)
        backend.write_text(
            'public DynamicFilterInfo WhereFormat(string where, params object[] paranames) {'
            'var val = paranames[i]?.ToString() ?? "";'
            '} public Dictionary<string, string> SortFormat(object sort) {}', encoding="utf-8")
        frontend = root / "src/core/common/ActionDesign/Element/Database/Model"
        frontend.mkdir(parents=True)
        (frontend / "DbModelWhere.tsx").write_text(
            'params.push(data.ParamInput?.code ?? data.value); '
            'return `_service.WhereFormat("${str}",${params.join(",")})`;', encoding="utf-8")
        (frontend / "SelectData.tsx").write_text(
            "import {generateCsharpCode} from './DbModelWhere'; "
            "code += `${generateCsharpCode(whereConditions)}`;", encoding="utf-8")
        self.config = SimpleNamespace(frontend_repo=str(root), backend_repo=str(root))

    def test_added_node_and_changed_operand_report_proven_array_at_exact_filter(self):
        expression = 'files.Select(row => Convert.ToString(row["file_id"])).Distinct().ToArray()'
        for before in ({}, canvas('"old"')):
            report = check_query_operands(self.config, before, canvas(expression))
            self.assertEqual(report["failed"], 1)
            self.assertEqual(report["issues"][0]["field_path"],
                             "/inputParams/selectDataConfig/whereConditions/Filters/0/ParamInput/code")
            self.assertEqual(report["issues"][0]["reason"], "where_format_uses_to_string")
        original = canvas(expression)
        self.assertEqual(check_query_operands(self.config, original, original), {})

    def test_text_is_only_shape_checked_complex_and_unsupported_sources_need_evidence(self):
        original = canvas('"old"')
        text = check_query_operands(self.config, original, canvas('string.Join(",", ids)'))
        self.assertEqual(text["supported_text"], 1)
        self.assertFalse(text["runtime_verified"])
        for config, expression in ((self.config, 'MyCustomHelper(ids)'),
                                   (SimpleNamespace(), 'new string[] { "a" }')):
            report = check_query_operands(config, original, canvas(expression))
            self.assertEqual(report["failed"], 0)
            self.assertEqual(report["unverified"], 1)
        self.assertEqual(check_query_operands(self.config, {}, canvas('ids', language="js")), {})

    def test_portable_package_supplies_formatter_and_element_evidence_without_source_checkout(self):
        package = SimpleNamespace(package_id="a" * 64, contracts={"query_operand": {
            "formatter_verified": True,
            "filter_generator_verified": True,
            "formatter_evidence": {"text_sha256": "b" * 64},
            "filter_generator_evidence": {"text_sha256": "c" * 64},
            "elements": {"SelectData": {"verified": True, "evidence": {"text_sha256": "d" * 64}}},
        }})
        config = SimpleNamespace(compiler_package="portable/compiler", frontend_repo="missing/frontend",
                                 backend_repo="missing/backend")
        before = canvas('"old"')
        expression = 'files.Select(row => Convert.ToString(row["file_id"])).Distinct().ToArray()'
        with patch("gxp_editor.query_operand_evidence.load_portable_compiler", return_value=package) as load, \
             patch("gxp_editor.query_operand_evidence._read_source", side_effect=AssertionError("source read")) as read:
            report = check_query_operands(config, before, canvas(expression))
        load.assert_called_once_with("portable/compiler")
        read.assert_not_called()
        self.assertEqual(report["failed"], 1)
        self.assertEqual(report["unverified"], 0)
        self.assertEqual(report["source_scope"]["compiler_package_id"], package.package_id)
        self.assertEqual(report["source_scope"]["elements"]["SelectData"], {"text_sha256": "d" * 64})

    def test_portable_package_with_missing_element_evidence_stays_unverified(self):
        package = SimpleNamespace(package_id="a" * 64, contracts={"query_operand": {
            "formatter_verified": True,
            "filter_generator_verified": True,
            "formatter_evidence": {"text_sha256": "b" * 64},
            "filter_generator_evidence": {"text_sha256": "c" * 64},
            "elements": {"SelectData": {"verified": False, "evidence": {}}},
        }})
        config = SimpleNamespace(compiler_package="portable/compiler", frontend_repo="missing/frontend",
                                 backend_repo="missing/backend")
        with patch("gxp_editor.query_operand_evidence.load_portable_compiler", return_value=package), \
             patch("gxp_editor.query_operand_evidence._read_source", side_effect=AssertionError("source read")) as read:
            report = check_query_operands(config, {}, canvas('new string[] { "a" }'))
        read.assert_not_called()
        self.assertEqual((report["failed"], report["unverified"]), (0, 1))
