"""The Roslyn helper exchanges UTF-8 bytes, independent of console code pages."""
import json
import os
import shutil
import subprocess
import tempfile
from unittest.mock import patch

import pytest

from tests import helpers
from gxp_editor import readability_csharp as analyzer


def job(code):
    return {"group_key": "借阅处理😀", "node_key": "截止日期\"\\\n",
            "field_path": "/paramsValue/inputParams/中文\t提示\u2028/code", "code": code}


@pytest.fixture(scope="module")
def helper():
    if not shutil.which("dotnet"):
        pytest.skip("An installed SDK is required for actual UTF-8 transport")
    with tempfile.TemporaryDirectory(prefix="gxp-roslyn-unicode-") as root:
        with patch.dict(os.environ, {"LOCALAPPDATA": root}):
            yield analyzer._helper()


@pytest.mark.parametrize("code", [
    '"借阅申请不存在或已删除。"',
    json.dumps('中文😀 "双引号" \\目录\n换行\t制表\u2028分隔', ensure_ascii=False).replace("\u2028", r"\u2028"),
    '变量 == "借阅"',
    '记录.Any(项 => 项.有效)',
])
def test_actual_utf8_and_ascii_escaped_json_have_identical_meaning(helper, code):
    raw = [job(code)]
    responses = []
    for ascii_mode in (False, True):
        process = analyzer._run([helper[0], str(helper[1])],
            payload=json.dumps(raw, ensure_ascii=ascii_mode).encode("utf-8"), timeout=5)
        assert not process.stdout.startswith(b"\xef\xbb\xbf")
        responses.append(json.loads(process.stdout.decode("utf-8")))
    assert responses == [[], []]


def test_unicode_identifiers_and_locations_round_trip_without_weakening_checks(helper):
    raw = job("记录.Where(项 => 项.有效).Select(项 => 项.编号).OrderBy(项 => 项).ToList()")
    with patch.object(analyzer, "_helper", return_value=helper):
        findings = analyzer.analyze_csharp([raw])
    assert len(findings) == 1
    assert findings[0]["rule"] == "long_collection_chain"
    assert findings[0]["status"] == "failed"
    assert {key: findings[0][key] for key in analyzer._IDENTITY_FIELDS} == {
        key: raw[key] for key in analyzer._IDENTITY_FIELDS}
    assert "集合" in findings[0]["reason"]


def test_ternary_in_stored_callback_has_its_own_conditional_depth(helper):
    with patch.object(analyzer, "_helper", return_value=helper):
        assert analyzer.analyze_csharp([job("flag ? new Func<int>(() => other ? 1 : 2) : handler")]) == []
        result = analyzer.analyze_csharp([job("flag ? new Func<int>(() => other ? 1 : last ? 2 : 3) : handler")])
    assert result[0]["rule"] == "nested_conditional"


@pytest.mark.parametrize("payload", [b"[\xff]", b'{"not":"a job array"}', b"[{\"code\":\"1\"}]"])
def test_malformed_input_is_rejected_without_echoing_source(helper, payload):
    process = subprocess.run([helper[0], str(helper[1])], input=payload, capture_output=True,
        timeout=5, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert process.returncode == 2
    assert process.stdout == b""
    assert process.stderr.strip() == b"readability_input_invalid"


@pytest.mark.parametrize("result", [None, {}, [None], [{"status": "passed"}],
    [{**job("unused"), "rule": "long_collection_chain", "status": "failed", "reason": "bad"}],
    [{"group_key": "unknown", "node_key": "unknown", "field_path": "/unknown", "rule": "long_collection_chain", "status": "failed", "reason": "bad"}],
])
def test_invalid_helper_response_never_becomes_a_success(result):
    process = subprocess.CompletedProcess([], 0, stdout=json.dumps(result).encode("utf-8"), stderr=b"")
    with patch.object(analyzer, "_helper", return_value=("dotnet", "helper.dll")), patch.object(analyzer, "_run", return_value=process):
        with pytest.raises(analyzer.ReadabilityAnalyzerError) as caught:
            analyzer.analyze_csharp([job("records.Any(x => x.Active)")])
    assert caught.value.code == "invalid_response"


def test_transport_timeout_is_distinguished_without_source_or_stderr_leak():
    with patch.object(analyzer, "_helper", return_value=("dotnet", "helper.dll")), patch.object(
            analyzer, "_run", side_effect=subprocess.TimeoutExpired(["dotnet", "helper.dll"], 5)):
        with pytest.raises(analyzer.ReadabilityAnalyzerError) as caught:
            analyzer.analyze_csharp([job("privateExpression.Any(x => x.Active)")])
    assert caught.value.code == "checker_timeout"
    assert "privateExpression" not in str(caught.value)


def test_budget_remains_bounded_before_starting_helper():
    with patch.object(analyzer, "_helper") as helper:
        with pytest.raises(analyzer.ReadabilityAnalyzerError) as caught:
            analyzer.analyze_csharp([job("x" * (1024 * 1024))])
    assert caught.value.code == "analysis_budget_exceeded"
    helper.assert_not_called()
