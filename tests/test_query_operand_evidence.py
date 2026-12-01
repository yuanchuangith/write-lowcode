"""Check local formatter evidence without running C# or calling the database."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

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
