"""Native parameter literal classification must follow verified frontend code generation."""
import json
import os
import shutil
from pathlib import Path
import subprocess
from unittest.mock import patch

import pytest

from tests import helpers
from gxp_editor import readability_parameters
from gxp_editor.config import DEFAULT_FRONTEND_REPO
from gxp_editor.readability import analyze_readability
from gxp_editor.readability_csharp import analyzer_binding


EMPTY = {"actionData": [], "globalVariables": []}


@pytest.fixture(scope="module")
def frontend():
    root = Path(os.environ.get("GXP_TEST_FRONTEND_REPO", DEFAULT_FRONTEND_REPO))
    if not (root / "node_modules" / "@babel" / "parser").is_dir():
        pytest.skip("Native frontend Babel parser is unavailable")
    return root


def native_canvas(code, language="js", *, element="ThrowError", parameter="errorMessage"):
    return {"actionData": [{"key": "main", "actionType": language, "data": [{
        "key": "work", "elementKey": element, "depth": [], "paramsValue": {"inputParams": {
            parameter: {"paramTypes": "custom", "code": code}
        }},
    }]}], "globalVariables": []}


@pytest.mark.parametrize("language", ["js", "csharp"])
@pytest.mark.parametrize("message", ["借阅申请不存在或已删除。", "The record was not found."])
def test_throw_error_native_string_parameters_are_not_parsed_as_expressions(frontend, language, message):
    if language == "csharp" and not shutil.which("dotnet"):
        pytest.skip("An installed SDK is required for C# syntax analysis")
    assert analyze_readability(EMPTY, native_canvas(message, language), frontend_root=frontend) == []


def test_unmapped_parameter_remains_an_expression(frontend):
    candidate = native_canvas("rows.filter(x => x.active).map(x => x.id).sort()",
                              parameter="unmappedExpression")
    finding = analyze_readability(EMPTY, candidate, frontend_root=frontend)[0]
    assert (finding["rule"], finding["status"]) == ("long_collection_chain", "failed")


def test_invalid_string_syntax_still_blocks(frontend):
    finding = analyze_readability(EMPTY, native_canvas('invalid"quote'), frontend_root=frontend)[0]
    assert (finding["rule"], finding["status"]) == ("expression_unverified", "failed")


def test_contract_drift_blocks_without_echoing_native_text(frontend):
    response = {"classified": [], "errors": [{"id": "0", "code": "CONTRACT_DRIFT"}]}
    process = subprocess.CompletedProcess([], 0, stdout=json.dumps(response).encode(), stderr=b"")
    with patch("gxp_editor.readability_parameters.subprocess.run", return_value=process):
        finding = analyze_readability(EMPTY, native_canvas("仅内部提示文字"), frontend_root=frontend)[0]
    assert finding["rule"] == "native_parameter_contract_unavailable"
    assert finding["status"] == "failed"
    assert "仅内部提示文字" not in finding["reason"]


@pytest.mark.parametrize("response", [
    {"classified": [{"id": "0", "code": "a"}, {"id": "0", "code": "b"}], "errors": []},
    {"classified": [{"id": "unknown", "code": "secret"}], "errors": []},
    {"classified": [{"id": "0", "code": "secret"}],
     "errors": [{"id": "0", "code": "CONTRACT_DRIFT"}]},
    {"classified": [{"id": "0", "code": "secret", "detail": "private"}], "errors": []},
    {"classified": [], "errors": [{"id": "0", "code": "private parser output"}]},
    {"classified": {}, "errors": []},
])
def test_malformed_or_forged_classifier_response_fails_closed(response):
    process = subprocess.CompletedProcess([], 0, stdout=json.dumps(response).encode(), stderr=b"")
    record = {"id": "0", "record": {"paramTypes": "custom", "code": "private source text"}}
    with patch.object(readability_parameters.subprocess, "run", return_value=process):
        classified, errors = readability_parameters.classify_native_literals([record], None)
    assert classified == {}
    assert errors == {"0": "原生参数静态分析器响应无效。"}
    assert "private source text" not in str(errors)


def test_classifier_sources_are_bound_to_approval():
    binding = analyzer_binding()
    assert {"readability_parameters.py", "readability_parameters.cjs", "readability_parameters.json"} <= binding.keys()
