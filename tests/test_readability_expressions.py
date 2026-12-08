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
from gxp_editor.readability import _jobs, analyze_readability
from gxp_editor.readability_review import build_readability, validate_readability


def canvas(code, language="js", kind="CallAction", slot="argument"):
    return {"actionData": [{"key": "main", "actionType": language, "data": [{
        "key": "work", "elementKey": kind, "depth": [], "paramsValue": {"inputParams": {
            slot: {"paramTypes": "custom", "value": code, "code": code, "label": code}
        }},
    }]}], "globalVariables": []}


LEGACY_QUERY = "rows.Where(x => x.Active).Select(x => x.Id).OrderBy(x => x).ToList()"


def legacy_node(key="work", depth=None, *, code=LEGACY_QUERY, kind="CallAction", extra=None):
    params = {"inputParams": {"argument": {"paramTypes": "custom", "value": code,
                                             "code": code, "label": code}}, "outputParams": {}}
    if extra:
        params["inputParams"].update(extra)
    return {"key": key, "elementKey": kind, "depth": list(depth or []), "paramsValue": params}


def native_marker(key, kind, depth, params=None):
    return {"key": key, "elementKey": kind, "depth": list(depth), "paramsValue": params or {"inputParams": {}, "outputParams": {}}}


def try_wrapper(nodes, *, key="try", prefix=(), with_finally=True):
    result = [native_marker(key, "Try", prefix)]
    result.extend(nodes)
    catch = "catch" + key
    result.append(native_marker(catch, "Catch", [*prefix, key], {"inputParams": {}, "outputParams": {"exception": {"code": "error"}}}))
    if with_finally:
        finalizer = "finally" + key
        result.append(native_marker(finalizer, "Finally", [*prefix, catch]))
        result.append(native_marker("end" + key, "EndTry", [*prefix, finalizer]))
    else:
        result.append(native_marker("end" + key, "EndTry", [*prefix, catch]))
    return result


def design(nodes, language="csharp"):
    return {"actionData": [{"key": "main", "actionType": language, "data": nodes}], "globalVariables": []}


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


@pytest.mark.parametrize("language", ["js", "csharp"])
def test_unchanged_legacy_expression_is_exempt_inside_a_new_try_body(language):
    before = design([legacy_node()], language)
    after = design(try_wrapper([legacy_node(depth=["try"]) ]), language)

    assert _jobs(before, after) == []
    assert analyze_readability(before, after) == []


def test_new_try_body_exemption_supports_the_native_optional_finally_branch():
    before = design([legacy_node()])
    after = design(try_wrapper([legacy_node(depth=["try"])], with_finally=False))

    assert _jobs(before, after) == []


def test_new_try_wrapper_preserves_existing_if_scope_and_configuration():
    condition = native_marker("if", "IfCondition", [], {"inputParams": {"condition": {"target": {"code": "enabled"}}}, "outputParams": {}})
    target = legacy_node(depth=["if"])
    end_if = native_marker("ifEnd", "IfEnd", ["if"])
    before = design([condition, target, end_if])
    after = design([condition, *try_wrapper([legacy_node(depth=["if", "try"])], prefix=["if"]), end_if])

    assert _jobs(before, after) == []

    changed_condition = native_marker("if", "IfCondition", [], {"inputParams": {"condition": {"target": {"code": "disabled"}}}, "outputParams": {}})
    changed = design([changed_condition, *try_wrapper([legacy_node(depth=["if", "try"])], prefix=["if"]), end_if])
    assert [job["node_key"] for job in _jobs(before, changed)] == ["if", "work"]


def test_new_try_outside_existing_if_preserves_the_original_scope_chain():
    condition = native_marker("if", "IfCondition", [], {"inputParams": {"condition": {"target": {"code": "enabled"}}}, "outputParams": {}})
    target = legacy_node(depth=["if"])
    end_if = native_marker("ifEnd", "IfEnd", ["if"])
    before = design([condition, target, end_if])
    after = design(try_wrapper([native_marker("if", "IfCondition", ["try"], condition["paramsValue"]),
                                legacy_node(depth=["try", "if"]), native_marker("ifEnd", "IfEnd", ["try", "if"]) ]))

    assert _jobs(before, after) == []


@pytest.mark.parametrize("branch,depth", [("Catch", ["catchtry"]), ("Finally", ["finallytry"])])
def test_catch_and_finally_nodes_do_not_receive_the_new_try_body_exemption(branch, depth):
    before = design([legacy_node()])
    rows = try_wrapper([], key="try")
    marker_index = next(i for i, row in enumerate(rows) if row["elementKey"] == branch)
    rows.insert(marker_index + 1, legacy_node(depth=depth))

    assert [job["node_key"] for job in _jobs(before, design(rows))] == ["work"]


def test_moving_an_expression_into_an_existing_try_still_runs_analysis():
    before = design([native_marker("try", "Try", []), native_marker("catch", "Catch", ["try"]),
                     native_marker("finally", "Finally", ["catch"]), native_marker("end", "EndTry", ["finally"]),
                     legacy_node()])
    after = design([native_marker("try", "Try", []), legacy_node(depth=["try"]),
                    native_marker("catch", "Catch", ["try"]), native_marker("finally", "Finally", ["catch"]),
                    native_marker("end", "EndTry", ["finally"])])

    assert [job["node_key"] for job in _jobs(before, after)] == ["work"]


@pytest.mark.parametrize("opener,closer", [("IfCondition", "IfEnd"), ("WhileLoop", "LoopEnd"), ("SyncLock", "SyncLockEnd")])
def test_moving_an_expression_into_a_condition_loop_or_lock_still_runs_analysis(opener, closer):
    before = design([legacy_node()])
    after = design([native_marker("scope", opener, []), legacy_node(depth=["scope"]),
                    native_marker("endScope", closer, ["scope"])])

    assert [job["node_key"] for job in _jobs(before, after)] == ["work"]


@pytest.mark.parametrize("change", ["parameters", "element", "language"])
def test_new_try_exemption_requires_the_original_node_contract_to_be_unchanged(change):
    before_node = legacy_node()
    after_node = legacy_node(depth=["try"])
    language = "csharp"
    if change == "parameters":
        after_node["paramsValue"]["inputParams"]["other"] = {"value": "changed"}
    elif change == "element":
        after_node["elementKey"] = "SetVariable"
    else:
        language = "js"
    before = design([before_node])
    after = design(try_wrapper([after_node]), language)

    assert [job["node_key"] for job in _jobs(before, after)] == ["work"]


def test_reordering_retained_nodes_disables_the_try_body_exemption():
    before = design([legacy_node("first"), legacy_node("second")])
    after = design(try_wrapper([legacy_node("second", ["try"]), legacy_node("first", ["try"]) ]))

    assert [job["node_key"] for job in _jobs(before, after)] == ["second", "first"]


def test_invalid_new_try_structure_does_not_exempt_an_unchanged_expression():
    before = design([legacy_node()])
    rows = [native_marker("try", "Try", []), legacy_node(depth=["try"]),
            native_marker("end", "EndTry", ["try"])]

    assert [job["node_key"] for job in _jobs(before, design(rows))] == ["work"]


def test_new_try_exemption_requires_every_branch_marker_to_be_new():
    before = design([legacy_node()])
    before["actionData"].append({"key": "old-action", "actionType": "csharp", "data": [
        native_marker("old-try", "Try", []), native_marker("old-catch", "Catch", ["old-try"]),
        native_marker("old-finally", "Finally", ["old-catch"]), native_marker("old-end", "EndTry", ["old-finally"]) ]})
    after = design([native_marker("new-try", "Try", []), legacy_node(depth=["new-try"]),
                    native_marker("old-catch", "Catch", ["new-try"]),
                    native_marker("old-finally", "Finally", ["old-catch"]),
                    native_marker("old-end", "EndTry", ["old-finally"])])

    assert [job["node_key"] for job in _jobs(before, after)] == ["work"]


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
