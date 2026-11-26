"""Changed native expressions must stay readable regardless of their node slot."""
from copy import deepcopy
from pathlib import Path
import os
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tests import helpers  # Configure the local MCP package path.
from gxp_editor.config import DEFAULT_FRONTEND_REPO
from gxp_editor.readability import analyze_readability
from gxp_editor.readability_review import build_readability, validate_readability


def canvas(code, language="js", kind="CallAction", slot="argument"):
    return {"actionData": [{"key": "main", "actionType": language, "data": [{
        "key": "work", "elementKey": kind, "depth": [], "paramsValue": {"inputParams": {
            slot: {"paramTypes": "custom", "value": code, "code": code, "label": code}
        }},
    }]}], "globalVariables": []}


EMPTY = {"actionData": [], "globalVariables": []}


@pytest.fixture(scope="module")
def frontend():
    root = Path(os.environ.get("GXP_TEST_FRONTEND_REPO", DEFAULT_FRONTEND_REPO))
    if not (root / "node_modules" / "@babel" / "parser").is_dir():
        pytest.skip("Native frontend Babel parser is unavailable")
    return root


@pytest.mark.parametrize("source,rule", [
    ("rows.filter(x => x.active).map(x => x.id).sort((a,b) => a-b)", "long_collection_chain"),
    ("rows.some(x => x.roles.some(r => r.active))", "nested_collection_operation"),
    ("active ? first : archived ? second : third", "nested_conditional"),
    ("active ? rows.filter(x => x.ready) : []", "branch_collection_expression"),
    ("(() => { const result = rows; return result; })()", "business_block_expression"),
    ("rows.map(x => { const id = x.id; return id; })", "business_block_expression"),
    ("(() => { if (active) { update(); finish(); } })()", "business_block_expression"),
    ("rows.some(x => x.a && x.b && x.c && x.d)", "complex_expression"),
])
def test_js_complexity_is_blocking(frontend, source, rule):
    findings = analyze_readability(EMPTY, canvas(source), frontend_root=frontend)
    assert [(row["rule"], row["status"]) for row in findings] == [(rule, "failed")]


@pytest.mark.parametrize("source", [
    "rows.filter(x => x.active)", "rows.some(x => x.active)",
    "rows.filter(x => x.active).map(x => x.id)", '"' + "literal text " * 1600 + '"',
    "rows.map(x => ({id:x.id, title:x.title}))", "() => inbiz('Field').setValue(1)",
])
def test_js_simple_computations_and_opaque_literals_remain_allowed(frontend, source):
    assert analyze_readability(EMPTY, canvas(source), frontend_root=frontend) == []


def test_js_callback_expression_has_independent_ternary_scope(frontend):
    assert analyze_readability(EMPTY, canvas("flag ? (() => other ? 1 : 2) : handler"),
                              frontend_root=frontend) == []
    finding = analyze_readability(EMPTY, canvas("flag ? (() => other ? 1 : last ? 2 : 3) : handler"),
                                  frontend_root=frontend)[0]
    assert finding["rule"] == "nested_conditional"
    assert finding["status"] == "failed"


def test_js_iife_keeps_the_surrounding_ternary_scope(frontend):
    finding = analyze_readability(EMPTY, canvas("flag ? (() => other ? 1 : 2)() : handler"),
                                  frontend_root=frontend)[0]
    assert finding["rule"] == "nested_conditional"
    assert finding["status"] == "failed"


def test_js_executed_collection_callback_keeps_the_surrounding_ternary_scope(frontend):
    source = "flag ? rows.some(x => other ? x.active : x.ready) : handler"
    finding = analyze_readability(EMPTY, canvas(source), frontend_root=frontend)[0]
    assert finding["status"] == "failed"


def test_js_deferred_callback_does_not_mix_branch_and_collection(frontend):
    source = "flag ? (() => rows.filter(x => x.active)) : handler"
    assert analyze_readability(EMPTY, canvas(source), frontend_root=frontend) == []


def test_js_returned_callback_does_not_count_as_nested_collection(frontend):
    source = "rows.map(x => () => rows.filter(y => y.active))"
    assert analyze_readability(EMPTY, canvas(source), frontend_root=frontend) == []


def test_js_business_statement_count_excludes_deferred_callback_body(frontend):
    source = "(() => { const later = () => { const value = getValue(); }; })()"
    assert analyze_readability(EMPTY, canvas(source), frontend_root=frontend) == []


@pytest.mark.parametrize("kind,slot", [("CallAction", "arguments"), ("ForEach", "collection"),
                                        ("SelectModelData", "filters"), ("DataFilter", "condition")])
def test_complexity_cannot_hide_in_other_native_parameter_slots(frontend, kind, slot):
    candidate = canvas("rows.filter(x=>x.a).map(x=>x.id).sort()", kind=kind, slot=slot)
    finding = analyze_readability(EMPTY, candidate, frontend_root=frontend)[0]
    assert finding["status"] == "failed"
    assert finding["field_path"] == f"/paramsValue/inputParams/{slot}/code"


def test_unchanged_legacy_is_ignored_but_moving_its_evaluation_is_checked(frontend):
    before = canvas("rows.filter(x=>x.a).map(x=>x.id).sort()")
    assert analyze_readability(before, before, frontend_root=frontend) == []
    after = deepcopy(before)
    after["actionData"][0]["data"][0]["depth"] = ["new-if"]
    assert analyze_readability(before, after, frontend_root=frontend)[0]["status"] == "failed"


def test_metadata_code_and_native_selectors_are_not_executable_inputs():
    candidate = canvas("ignored")
    inputs = candidate["actionData"][0]["data"][0]["paramsValue"]["inputParams"]
    inputs["argument"] = {"code": "not valid syntax", "label": "metadata"}
    inputs["selector"] = {"paramTypes": "model", "code": "not expression", "value": "native-id"}
    assert analyze_readability(EMPTY, candidate) == []


def test_js_missing_or_invalid_parser_is_a_hard_failure(frontend):
    assert analyze_readability(EMPTY, canvas("rows.???"), frontend_root=frontend)[0]["status"] == "failed"
    def fail_expression_parser(*args, **kwargs):
        raise OSError("missing parser")

    with patch("gxp_editor.readability.subprocess", SimpleNamespace(
            run=fail_expression_parser, SubprocessError=subprocess.SubprocessError)):
        finding = analyze_readability(EMPTY, canvas("rows.some(x=>x.a)"))[0]
    assert finding["rule"] == "readability_analysis_unavailable"
    assert finding["status"] == "failed"
    assert analyze_readability(EMPTY, canvas("rows")) == []


@pytest.mark.skipif(not shutil.which("dotnet"), reason="Syntax-only C# analyzer needs an installed SDK")
@pytest.mark.parametrize("source,rule", [
    ("rows.Where(x => x.Active).Select(x => x.Id).OrderBy(x => x).ToList()", "long_collection_chain"),
    ("rows?.Where(x => x.Active).Select(x => x.Id).OrderBy(x => x).ToList()", "long_collection_chain"),
    ("rows?.Where(x => x.Active)?.Select(x => x.Id)?.OrderBy(x => x)?.ToList()", "long_collection_chain"),
    ("rows.Cast<object>().OfType<string>().Where(x => x.Length > 0).ToList()", "long_collection_chain"),
    ("(from x in rows where x.Active orderby x.Id select x.Id).ToList()", "long_collection_chain"),
    ("(from x in rows where x.Active select x.Id).OrderBy(x => x).ToList()", "long_collection_chain"),
    ("from x in rows from role in x.Roles select role", "nested_collection_operation"),
    ("from x in rows select x.Roles.Any(r => r.Active)", "nested_collection_operation"),
    ("rows.Any(x => x.Roles.Any(r => r.Active))", "nested_collection_operation"),
    ("active ? first : archived ? second : third", "nested_conditional"),
    ("active ? rows.Where(x => x.Active) : rows", "branch_collection_expression"),
    ("rows.Select(x => { var id = x.Id; return id; })", "business_block_expression"),
    ("rows.Select(x => { if (x.Active) { Update(); Finish(); } })", "business_block_expression"),
    ("rows.Any(x => x.A && x.B && x.C && x.D)", "complex_expression"),
    ("rows.???", "expression_unverified"),
])
def test_csharp_is_reviewed_by_roslyn_syntax(source, rule):
    findings = analyze_readability(EMPTY, canvas(source, "csharp"))
    assert [(row["rule"], row["status"]) for row in findings] == [(rule, "failed")]


@pytest.mark.skipif(not shutil.which("dotnet"), reason="Syntax-only C# analyzer needs an installed SDK")
@pytest.mark.parametrize("source", ["rows.Where(x => x.Active).ToList()", "rows.Any(x => x.Active)",
                                    "rows.Max(x => x.Value)", "rows?.Where(x => x.Active)?.ToList()",
                                    "rows.OfType<string>().ToList()", "from x in rows where x.Active select x.Id",
                                    '"' + "literal text " * 1600 + '"'])
def test_csharp_simple_linq_and_long_literal_are_allowed(source):
    assert analyze_readability(EMPTY, canvas(source, "csharp")) == []


@pytest.mark.skipif(not shutil.which("dotnet"), reason="Syntax-only C# analyzer needs an installed SDK")
def test_csharp_deferred_callback_does_not_mix_branch_and_collection():
    source = "flag ? (Func<IEnumerable<int>>)(() => rows.Where(x => x.Active)) : handler"
    assert analyze_readability(EMPTY, canvas(source, "csharp")) == []


@pytest.mark.skipif(not shutil.which("dotnet"), reason="Syntax-only C# analyzer needs an installed SDK")
def test_csharp_returned_callback_does_not_count_as_nested_collection():
    source = "rows.Select(x => (Func<IEnumerable<int>>)(() => rows.Where(y => y.Active)))"
    assert analyze_readability(EMPTY, canvas(source, "csharp")) == []


@pytest.mark.skipif(not shutil.which("dotnet"), reason="Syntax-only C# analyzer needs an installed SDK")
def test_csharp_query_does_not_scan_deferred_callback_for_nested_collection():
    source = "from x in rows select (Func<IEnumerable<int>>)(() => rows.Where(y => y.Active))"
    assert analyze_readability(EMPTY, canvas(source, "csharp")) == []


@pytest.mark.skipif(not shutil.which("dotnet"), reason="Syntax-only C# analyzer needs an installed SDK")
def test_csharp_business_statement_count_excludes_deferred_callback_body():
    source = "((Action)(() => { Action later = () => { var value = GetValue(); }; }))()"
    assert analyze_readability(EMPTY, canvas(source, "csharp")) == []


@pytest.mark.skipif(not shutil.which("dotnet"), reason="Syntax-only C# analyzer needs an installed SDK")
def test_csharp_iife_keeps_the_surrounding_ternary_scope():
    source = "flag ? ((Func<int>)(() => other ? 1 : 2))() : handler"
    finding = analyze_readability(EMPTY, canvas(source, "csharp"))[0]
    assert finding["rule"] == "nested_conditional"
    assert finding["status"] == "failed"


@pytest.mark.skipif(not shutil.which("dotnet"), reason="Syntax-only C# analyzer needs an installed SDK")
def test_csharp_executed_collection_callback_keeps_the_surrounding_ternary_scope():
    source = "flag ? rows.Any(x => other ? x.Active : x.Ready) : handler"
    finding = analyze_readability(EMPTY, canvas(source, "csharp"))[0]
    assert finding["status"] == "failed"


def test_changed_source_invalidates_approval_but_report_stays_viewable():
    candidate = canvas("rows")
    review = build_readability({}, EMPTY, candidate)
    validate_readability(review, {}, candidate, EMPTY, require_current=True)
    review["analyzer_binding"]["readability.py"] = "0" * 64
    validate_readability(review, {}, candidate, EMPTY)
    with pytest.raises(ValueError, match="分析器"):
        validate_readability(review, {}, candidate, EMPTY, require_current=True)
    legacy = {key: value for key, value in review.items() if key != "analyzer_binding"}
    legacy["policy_version"] = 1
    validate_readability(legacy, {}, candidate, EMPTY)
    with pytest.raises(ValueError, match="版本"):
        validate_readability(legacy, {}, candidate, EMPTY, require_current=True)


def test_csharp_missing_sdk_does_not_bypass_gate_or_probe_trivial_values():
    with patch("gxp_editor.readability_csharp.shutil.which", return_value=None):
        finding = analyze_readability(EMPTY, canvas("rows.Any(x=>x.Active)", "csharp"))[0]
        assert finding["status"] == "failed"
        assert finding["rule"] == "readability_analysis_unavailable"
        assert analyze_readability(EMPTY, canvas("rows", "csharp")) == []


@pytest.mark.skipif(not shutil.which("dotnet"), reason="Cold syntax analyzer needs an installed SDK")
def test_csharp_builds_in_fresh_runtime_cache_with_windows_temp_alias():
    from gxp_editor.readability_csharp import analyze_csharp

    with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"LOCALAPPDATA": directory}):
        candidate = [{"group_key": "main", "node_key": "work", "field_path": "/paramsValue/inputParams/argument/code",
                      "code": "rows.Where(x => x.Active).Select(x => x.Id).OrderBy(x => x).ToList()"}]
        assert analyze_csharp(candidate)[0]["rule"] == "long_collection_chain"
        assert analyze_csharp([{**candidate[0], "code": "rows.Any(x => x.Active)"}]) == []
