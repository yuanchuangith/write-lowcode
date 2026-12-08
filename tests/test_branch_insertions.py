"""Native compilation and execution of same-batch exception branch editing."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import subprocess
import unittest

from tests.helpers import baseline, editor_config
from gxp_editor.compiler import CompilerBridge, CompilerError
from gxp_editor.logic_review import build_business_review, normalize_review_spec, validate_business_review
from gxp_editor.readability import analyze_readability
from gxp_editor.readability_review import build_readability
from gxp_editor.review_targets import native_alias_bindings, resolve_review_targets


FRONTEND = os.environ.get("GXP_TEST_FRONTEND_REPO", "")


def value(code, *, kind="custom", data_type="string", **extra):
    return {"paramTypes": kind, "value": code, "code": code, "label": code,
            "dataType": data_type, **extra}


def log_params(code, *, variable=False):
    return {"params": [{"name": value(code, kind="localVariable" if variable else "custom")}]}


def append_log(code, *, group="main", target=None, variable=False):
    return {"operation": "insert_in_block" if target else "append_node", "action_group_key": group,
            **({"target_node_key": target} if target else {}), "element_key": "OutputLog",
            "input_params": log_params(code, variable=variable)}


def new_try(*, alias="guard", caught="caughtBranch", cleanup="cleanupBranch", end="endGuard",
            group="main", target=None):
    return {"operation": "insert_in_block" if target else "append_node", "action_group_key": group,
            **({"target_node_key": target} if target else {}), "element_key": "Try", "node_alias": alias,
            "generated_node_aliases": {"Catch": caught, "Finally": cleanup, "EndTry": end}}


@unittest.skipUnless(FRONTEND and (Path(FRONTEND) / "package.json").is_file(),
                     "Set GXP_TEST_FRONTEND_REPO for actual native compiler integration")
class NativeExceptionBranchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bridge = CompilerBridge(replace(editor_config(), frontend_repo=str(Path(FRONTEND).resolve()),
                                            compiler_bridge="auto"))
        cls._complete = None

    @staticmethod
    def design(language="js"):
        return {"actionData": [{"key": "main", "title": "处理入口", "actionType": language,
                                "inputParams": [{"key": "shouldFail", "title": "shouldFail", "type": "boolean"}],
                                "outputParams": [], "data": []}],
                "globalVariables": [], "code": "NativeExceptionBranchAcceptance"}

    @staticmethod
    def condition(expression):
        return {"condition": {"target": value(expression, data_type="boolean")}}

    @staticmethod
    def rename_exception(target, name):
        return {"operation": "set_parameter", "action_group_key": "main", "target_node_key": target,
                "expected_element_key": "Catch", "path": "/outputParams/exception",
                "expected_old_value": value("exception"), "value": value(name)}

    @classmethod
    def complete_operations(cls, language="js"):
        return [
            {"operation": "create_action_group", "group_alias": "recordError", "group_title": "记录本项错误",
             "action_type": language, "input_params": [{"title": "error", "type": "string"}]},
            new_try(),
            cls.rename_exception("@caughtBranch", "caught"),
            append_log("try", target="@guard"),
            {"operation": "insert_in_block", "action_group_key": "main", "target_node_key": "@guard",
             "element_key": "IfCondition", "input_params": cls.condition("shouldFail"), "node_alias": "failIf"},
            {"operation": "insert_in_block", "action_group_key": "main", "target_node_key": "@failIf",
             "element_key": "ThrowError", "input_params": {"errorMessage": value("boom")}},
            append_log("success", target="@guard"),
            {"operation": "insert_in_block", "action_group_key": "main", "target_node_key": "@caughtBranch",
             "element_key": "CallAction", "node_alias": "recordFailure", "input_params": {
                 "actionName": {"value": "@recordError", "label": "记录本项错误", "actionType": language,
                                "isActionSelect": True},
                 "error": value("caught.message" if language == "js" else "caught.Message",
                                kind="localVariable", paramName="error")}, "output_params": {}},
            append_log("error", group="@recordError", variable=True),
            append_log("catch-tail", target="@caughtBranch"),
            append_log("finally", target="@cleanupBranch"),
            {"operation": "insert_after", "action_group_key": "main", "anchor_node_key": "@endGuard",
             "element_key": "OutputLog", "input_params": log_params("after")},
        ]

    def complete_candidate(self):
        cls = type(self)
        if cls._complete is None:
            design, operations = self.design(), self.complete_operations()
            preserved = deepcopy((design, operations))
            cls._complete = self.bridge.compile_patch(design, operations)
            self.assertEqual(preserved, (design, operations))
        return cls._complete

    def execute(self, source, expected):
        script = r"""
const fs = require('node:fs'), vm = require('node:vm'), assert = require('node:assert/strict');
const request = JSON.parse(fs.readFileSync(0, 'utf8'));
(async () => {
  for (const row of request.expected) {
    const trace = [];
    const factory = vm.runInNewContext('(' + request.source + ')', {
      console: {log: (...args) => trace.push(args.at(-1))}
    });
    const action = factory(() => ({}), {});
    await action.main(row.input);
    assert.deepEqual(trace, row.trace);
  }
})().catch(error => {console.error(error); process.exitCode = 1;});
"""
        completed = subprocess.run(["node", "-e", script], input=json.dumps({"source": source, "expected": expected}),
                                   capture_output=True, encoding="utf-8", timeout=15)
        self.assertEqual(0, completed.returncode, completed.stderr)

    def test_complete_batch_records_failure_runs_finally_and_continues(self):
        result = self.complete_candidate()
        nodes = result["design"]["actionData"][0]["data"]
        self.assertEqual(["Try", "OutputLog", "IfCondition", "ThrowError", "IfEnd", "OutputLog", "Catch",
                          "CallAction", "OutputLog", "Finally", "OutputLog", "EndTry", "OutputLog"],
                         [node["elementKey"] for node in nodes])
        self.assertEqual("caught", nodes[6]["paramsValue"]["outputParams"]["exception"]["code"])
        self.assertTrue(self.bridge.verify_compiled_result(result)["code_generation_complete"])
        self.assertNotIn("@caughtBranch", json.dumps(result["design"]))
        self.assertNotIn("generated_node_aliases", json.dumps(result["design"]))
        self.execute(result["js_code"], [
            {"input": False, "trace": ["try", "success", "finally", "after"]},
            {"input": True, "trace": ["try", "boom", "catch-tail", "finally", "after"]},
        ])

    def test_generated_branch_aliases_resolve_requirements_and_configuration_assertions(self):
        result = self.complete_candidate()
        bindings = native_alias_bindings(result["diff"])
        catch_key = bindings["nodes"]["caughtBranch"]["node_key"]
        self.assertEqual("main", bindings["nodes"]["cleanupBranch"]["group_key"])
        self.assertEqual("Catch", next(n for n in result["design"]["actionData"][0]["data"]
                                      if n["key"] == catch_key)["elementKey"])
        spec = normalize_review_spec({"schema_version": 1, "revision": "error-branch-one-batch", "scope_policy": "strict",
            "requirements": [{"id": "record-failure", "text": "失败项留错后继续；Finally 始终执行",
                              "source_text": "在同一批新 Catch 中接入记录错误的子动作，保留后续处理",
                              "targets": [{"group_key": "main"}, {"group_key": "@recordError"},
                                          {"group_key": "main", "node_key": "@caughtBranch",
                                           "field_path": "paramsValue/outputParams/exception"}]}],
            "canvas_assertions": [{"id": "catch-variable", "requirement_ids": ["record-failure"],
                                   "target": {"group_key": "main", "node_key": "@caughtBranch", "element_key": "Catch"},
                                   "path": "/outputParams/exception", "operator": "equals", "value": value("caught")}],
            "scenarios": {"schema_version": 1, "cases": []}})
        resolved = resolve_review_targets(spec, bindings, result["design"])
        self.assertEqual(catch_key, resolved["canvas_assertions"][0]["target"]["node_key"])
        candidate = {"data": json.dumps(result["design"]), "js_code": result["js_code"],
                     "csharp_code": result["csharp_code"], "relation_data": result["relation_data"]}
        report = build_business_review(review_spec=resolved, source_spec=spec, target_bindings=bindings,
            baseline_design=baseline(data=json.dumps(self.design())), candidate_design=candidate,
            compiler_binding=result["compiler_binding"])
        self.assertEqual("passed", report["canvas_checks"][0]["status"])
        self.assertFalse(report["candidate_gate"]["blocked"])
        validate_business_review(report, candidate_design=candidate)

    def test_nested_try_inside_catch_and_existing_catch_append_keep_branch_boundaries(self):
        operations = [new_try(), self.rename_exception("@caughtBranch", "outerError"),
            {"operation": "insert_in_block", "action_group_key": "main", "target_node_key": "@guard",
             "element_key": "ThrowError", "input_params": {"errorMessage": value("outer")}},
            new_try(alias="inner", caught="innerCatch", cleanup="innerFinally", end="innerEnd", target="@caughtBranch"),
            {"operation": "insert_in_block", "action_group_key": "main", "target_node_key": "@inner",
             "element_key": "ThrowError", "input_params": {"errorMessage": value("inner")}},
            append_log("inner-catch", target="@innerCatch"), append_log("inner-finally", target="@innerFinally"),
            append_log("outer-catch", target="@caughtBranch"), append_log("outer-finally", target="@cleanupBranch"),
            {"operation": "insert_after", "action_group_key": "main", "anchor_node_key": "@endGuard",
             "element_key": "OutputLog", "input_params": log_params("after")}]
        first = self.bridge.compile_patch(self.design(), operations)
        outer_catch = native_alias_bindings(first["diff"])["nodes"]["caughtBranch"]["node_key"]
        result = self.bridge.compile_patch(first["design"], [append_log("existing-catch-tail", target=outer_catch)])
        self.assertTrue(self.bridge.verify_compiled_result(result)["code_generation_complete"])
        self.execute(result["js_code"], [{"input": False,
            "trace": ["inner-catch", "inner-finally", "outer-catch", "existing-catch-tail", "outer-finally", "after"]}])

    def test_else_if_and_else_targets_do_not_insert_into_the_previous_branch(self):
        design = self.design()
        design["actionData"][0]["inputParams"] = [{"key": "choice", "title": "choice", "type": "number"}]
        result = self.bridge.compile_patch(design, [
            {"operation": "append_node", "action_group_key": "main", "element_key": "IfCondition",
             "input_params": self.condition("choice === 1"), "node_alias": "first",
             "generated_node_aliases": {"IfEnd": "endChoice"}},
            {"operation": "insert_in_block", "action_group_key": "main", "target_node_key": "@first",
             "element_key": "ElseIfCondition", "input_params": self.condition("choice === 2"), "node_alias": "second"},
            {"operation": "insert_after", "action_group_key": "main", "anchor_node_key": "@second",
             "element_key": "Else", "node_alias": "otherwise"},
            append_log("one", target="@first"), append_log("two", target="@second"),
            append_log("other", target="@otherwise"),
            {"operation": "insert_after", "action_group_key": "main", "anchor_node_key": "@endChoice",
             "element_key": "OutputLog", "input_params": log_params("after")}])
        self.assertEqual(["IfCondition", "OutputLog", "ElseIfCondition", "OutputLog", "Else", "OutputLog", "IfEnd", "OutputLog"],
                         [n["elementKey"] for n in result["design"]["actionData"][0]["data"]])
        self.execute(result["js_code"], [{"input": choice, "trace": [trace, "after"]}
                                         for choice, trace in ((1, "one"), (2, "two"), (3, "other"))])

    def test_csharp_generation_keeps_the_renamed_exception_and_native_child_call(self):
        result = self.bridge.compile_patch(self.design("csharp"), self.complete_operations("csharp"))
        self.assertIn("catch (Exception caught)", result["csharp_code"])
        self.assertIn("caught.Message", result["csharp_code"])
        self.assertTrue(self.bridge.verify_compiled_result(result)["code_generation_complete"])

    def test_moving_legacy_csharp_expression_under_new_try_preserves_transaction_shape_and_readability(self):
        expression = """global::System.Linq.Enumerable.Select(
    global::System.Linq.Enumerable.Range(0, 1),
    item =>
    {
        global::System.Func<global::System.Func<global::System.Threading.Tasks.Task<int>>,
            global::System.Threading.Tasks.Task<int>> transactionAsync = work => work();
        return transactionAsync(async () =>
        {
            var entryCheckPassed = item >= 0;
            var pendingValue = entryCheckPassed ? 1 : 0;
            await global::System.Threading.Tasks.Task.CompletedTask;
            var committedValue = pendingValue;
            return committedValue;
        });
    })"""
        seed = self.bridge.compile_patch(self.design("csharp"), [
            {"operation": "append_node", "action_group_key": "main", "element_key": "SetVariable",
             "input_params": {"variableType": "any", "variableValue": value(expression, data_type="any")},
             "output_params": {"variableName": value("legacyEntryResult", data_type="any")}},
            {"operation": "append_node", "action_group_key": "main", "element_key": "SetVariable",
             "input_params": {"variableType": "string", "variableValue": value('"retained"')},
             "output_params": {"variableName": value("legacyTail", data_type="string")}},
        ])
        before = seed["design"]
        old_nodes = deepcopy(before["actionData"][0]["data"])
        expression_node, tail_node = old_nodes
        self.assertEqual([], expression_node["depth"])
        self.assertEqual([], tail_node["depth"])

        operations = [
            {"operation": "insert_before", "action_group_key": "main", "anchor_node_key": expression_node["key"],
             "element_key": "Try", "generated_node_aliases": {"Catch": "legacyCatch", "EndTry": "legacyEnd"}},
            {"operation": "move_block", "action_group_key": "main", "target_node_key": expression_node["key"],
             "anchor_node_key": "@legacyCatch", "position": "before"},
            {"operation": "insert_in_block", "action_group_key": "main", "target_node_key": "@legacyCatch",
             "element_key": "OutputLog", "input_params": log_params("exception.Message", variable=True)},
        ]
        result = self.bridge.compile_patch(before, operations)
        candidate = result["design"]
        nodes = candidate["actionData"][0]["data"]
        retained_nodes = [node for node in nodes if node["key"] in {old["key"] for old in old_nodes}]
        self.assertEqual([expression_node["key"], tail_node["key"]], [node["key"] for node in retained_nodes])
        for old, current in zip(old_nodes, retained_nodes):
            self.assertEqual(old["paramsValue"], current["paramsValue"])
            self.assertEqual({key: value for key, value in old.items() if key != "depth"},
                             {key: value for key, value in current.items() if key != "depth"})
        self.assertEqual(["Try", "SetVariable", "Catch", "OutputLog", "Finally", "EndTry", "SetVariable"],
                         [node["elementKey"] for node in nodes])
        self.assertEqual([nodes[0]["key"]], nodes[1]["depth"])
        self.assertEqual([nodes[0]["key"]], nodes[2]["depth"])
        self.assertIn("catch (Exception exception)", result["csharp_code"])
        self.assertIn("exception.Message", result["csharp_code"])
        self.assertEqual(expression, nodes[1]["paramsValue"]["inputParams"]["variableValue"]["code"])
        generated_lines = re.sub(r"(?m)^\t+", "", result["csharp_code"])
        self.assertIn(expression, generated_lines)
        self.assertTrue(self.bridge.verify_compiled_result(result)["code_generation_complete"])

        self.assertFalse(analyze_readability(before, candidate))
        readability = build_readability({}, before, candidate)
        self.assertEqual([], readability["findings"])

    def test_missing_generated_alias_cross_group_and_deleted_branch_are_rejected(self):
        cases = [
            [dict(new_try(), generated_node_aliases={"Else": "notGenerated"})],
            [dict(new_try(), generated_node_aliases={"Catch": "guard"})],
            [new_try(), {"operation": "create_action_group", "group_alias": "other", "group_title": "其他组", "action_type": "js"},
             append_log("wrong-group", group="@other", target="@caughtBranch")],
            [new_try(), {"operation": "delete_block", "action_group_key": "main", "target_node_key": "@guard"},
             append_log("deleted", target="@caughtBranch")],
            [new_try(), append_log("terminal", target="@endGuard")],
        ]
        for operations in cases:
            with self.subTest(operations=operations):
                original = deepcopy(operations)
                with self.assertRaises(CompilerError):
                    self.bridge.compile_patch(self.design(), operations)
                self.assertEqual(original, operations)

    def test_catch_with_an_if_owner_is_not_treated_as_a_valid_branch(self):
        malformed = deepcopy(self.complete_candidate()["design"])
        nodes = malformed["actionData"][0]["data"]
        nodes[0]["elementKey"] = "IfCondition"
        nodes[0]["paramsValue"] = {"inputParams": self.condition("true"), "outputParams": {}}
        catch = next(node for node in nodes if node["elementKey"] == "Catch")
        with self.assertRaises(CompilerError):
            self.bridge.compile_patch(malformed, [append_log("wrong-owner", target=catch["key"])])


if __name__ == "__main__":
    unittest.main()
