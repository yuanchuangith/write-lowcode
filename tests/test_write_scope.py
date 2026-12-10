"""The write must discriminate independent example rows, not its own filter."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import patch

from gxp_editor.business_rule_review import derive_business_rule_review, validate_business_rule_review
from gxp_editor.logic_review import normalize_review_spec
from gxp_editor.plan_revision import revise_review_spec
from gxp_editor.review_targets import resolve_review_targets
from tests.test_business_rule_review import canvas, node, spec


MODEL = {"modelName": "Training"}
A, B = {"row": 1, "group": 17}, {"row": 2, "group": 17}


def leaf(field, code):
    return {"Field": field, "Operator": "Equal", "type": "INT", "ParamInput": {"code": code}}


def writing(where, value="nextGroup"):
    return node("write", "UpdateData", modelName=MODEL, whereConditions=where,
                updateParams=[{"modelAttribute": {"Name": "group"}, "name": {"code": value}, "paramTypes": "int"}])


def check(**overrides):
    return {"id": "exit", "requirement_id": "rule",
            "target": {"group_key": "main", "node_key": "write", "element_key": "UpdateData"},
            "affected": [A], "protected": [B], "bindings": {"oldGroup": 17, "rowId": 1, "nextGroup": 19}, **overrides}


def review(before, candidate, *checks):
    rules = normalize_review_spec(dict(spec(), write_scope_checks=list(checks)))
    return derive_business_rule_review(canvas(before), canvas(candidate), rules)


class WriteScopeTests(TestCase):
    def test_candidate_assignment_beats_fixture_and_changes_to_producer_trigger_review(self):
        def define(name, expression):
            producer = node("make-" + name, "SetVariable", variableType="number", variableValue={"code": expression})
            producer["paramsValue"]["outputParams"] = {"variableName": {"code": name}}
            return producer
        update = writing(leaf("row", "rowId"))
        alias = define("rowId", "seed")
        before = [define("seed", "1"), alias, update]
        wrong = [define("seed", "2"), alias, update]
        result = review(before, wrong, check())["changes"][-1]
        self.assertEqual(result["status"], "blocked")
        self.assertIn("rowId", result["write_scope"]["reason"])
        self.assertEqual(review(before, wrong)["changes"][-1]["write_scope"]["status"], "unverified")
        no_override = check(bindings={})
        self.assertEqual(review([], wrong, no_override)["changes"][-1]["write_scope"]["status"], "failed")
        self.assertEqual(review([], before, no_override)["changes"][-1]["write_scope"]["status"], "passed")
        ambiguous = define("rowId", "lookup()")
        self.assertEqual(review([], [ambiguous, update], check())["changes"][-1]["write_scope"]["status"], "unverified")
        conditional = define("rowId", "1")
        conditional["depth"] = ["conditional"]
        self.assertEqual(review([], [conditional, update], check())["changes"][-1]["write_scope"]["status"], "unverified")
        before_query = writing(leaf("group", "oldGroup"))
        further = writing({"Logic": "And", "Filters": [leaf("group", "oldGroup"), leaf("row", "rowId")]})
        self.assertNotIn("write_scope", review([before_query], [define("rowId", "2"), further])["changes"][-1])
        # A later native assignment supersedes the definition; a future one does not.
        change = node("reassign", "SetVariableValue", variableName={"code": "rowId"}, attributeValue={"code": "2"})
        self.assertEqual(review([], [*before[:2], change, update], check())["changes"][-1]["write_scope"]["status"], "failed")
        after = review([], [*before, change], check())
        self.assertEqual(next(r["write_scope"]["status"] for r in after["changes"] if r["node_key"] == "write"), "passed")

    def test_physical_delete_needs_the_mode_and_record_counterexample_in_the_same_review(self):
        soft = node("write", "DeleteData", modelName=MODEL, whereConditions=leaf("row", "rowId"), isDelete=False)
        physical = deepcopy(soft)
        physical["paramsValue"]["inputParams"]["isDelete"] = True
        sample = check(target={**check()["target"], "element_key": "DeleteData"})
        for checks, state in [([], "unverified"), ([sample], "unverified"),
                              ([{**sample, "delete_mode": "soft"}], "failed"),
                              ([{**sample, "delete_mode": "physical"}], "passed")]:
            r = review([soft], [physical], *checks)["changes"][0]
            self.assertEqual(r["write_scope"]["status"], state)
            self.assertIn("物理删除", r["write_scope"]["reason"])
            self.assertEqual(r["status"], "pending_confirmation" if state == "passed" else "blocked")
        physical["paramsValue"]["inputParams"]["whereConditions"] = leaf("group", "oldGroup")
        scope = review([], [physical], {**sample, "delete_mode": "physical"})["changes"][0]["write_scope"]
        self.assertEqual(scope["status"], "failed")
        self.assertIn("受保护", scope["reason"])
        with self.assertRaises(ValueError):
            normalize_review_spec({**spec(), "write_scope_checks": [check(delete_mode="physical")]})

    def test_group_wide_update_fails_and_targeted_update_passes_the_same_examples(self):
        wrong = writing(leaf("group", "oldGroup"))
        right = writing(leaf("row", "rowId"))
        for op, c, status in [(wrong, [], "unverified"), (wrong, [check()], "failed"),
                              (right, [check()], "passed")]:
            with self.subTest(status=status):
                r = review([], [op], *c)
                self.assertEqual(r["changes"][-1]["write_scope"]["status"], status)
                self.assertEqual(r["blocked_count"], 0 if status == "passed" else 1)
        self.assertEqual(review([right], [wrong], check())["blocked_count"], 1)
        narrow = writing({"Logic": "And", "Filters": [leaf("group", "oldGroup"), leaf("row", "rowId")]})
        self.assertNotIn("write_scope", review([wrong], [narrow])["changes"][-1])

    def test_retirement_keeps_history_group_and_preserves_survivors_using_one_contract(self):
        a = {"row": 1, "group": 17, "text": "old description"}
        b, c = {**a, "row": 2}, {**a, "row": 3}
        # Simulate the history write, not the orchestration before/after it.
        retire = writing(leaf("row", "rowId"), "historyGroup")
        params = retire["paramsValue"]["inputParams"]["updateParams"]
        params.append({"modelAttribute": {"Name": "text"}, "name": {"code": 'prior["text"]'}, "paramTypes": "string"})
        preserve = check(affected=[a], protected=[b, c],
                         bindings={"rowId": 1, "historyGroup": 99, "prior": a},
                         expected_after={"group": 99, "text": a["text"]})
        self.assertEqual(review([], [retire], preserve)["changes"][0]["write_scope"]["status"], "passed")
        for index, wrong in [(0, "17"), (1, '""')]:
            broken = deepcopy(retire)
            broken["paramsValue"]["inputParams"]["updateParams"][index]["name"]["code"] = wrong
            self.assertEqual(review([], [broken], preserve)["changes"][0]["write_scope"]["status"], "failed")
        # Native singleton policy in this fixture clears the text key with "",
        # not SQL NULL. A history record is a protected counterexample.
        retire_history = {**a, "group": "H99"}
        lone = {**b, "group": "G17"}
        unlink = writing(leaf("row", "rowId"), '""')
        unlink["paramsValue"]["inputParams"]["updateParams"][0]["paramTypes"] = "string"
        verify = check(affected=[lone], protected=[retire_history],
                       bindings={"rowId": 2}, expected_after={"group": ""})
        self.assertEqual(review([], [unlink], verify)["changes"][0]["write_scope"]["status"], "passed")
        unlink["paramsValue"]["inputParams"]["updateParams"][0]["name"]["code"] = "null"
        verify["expected_after"]["group"] = None
        self.assertEqual(review([], [unlink], verify)["changes"][0]["write_scope"]["status"], "unverified")

    def test_text_collation_null_missing_binding_and_unsupported_calls_stay_unknown(self):
        sql_text = {"Operator": "Equal", "type": "VARCHAR", "Field": "name", "ParamInput": {"code": '"A"'}}
        cases = [(sql_text, check(affected=[{"name": "A"}], protected=[{"name": "a"}])),
                 (sql_text, check(affected=[{"name": "A"}], protected=[{"name": None}])),
                 (leaf("row", "idFromAnotherStep"), check()), (leaf("row", "compute()"), check())]
        for tree, sample in cases:
            self.assertEqual(review([], [writing(tree)], sample)["changes"][-1]["write_scope"]["status"], "unverified")

    def test_readers_drive_shared_value_check_and_unknown_dict_is_not_a_pass(self):
        reader = node("sync", "SelectData", modelName=MODEL, selectDataConfig={"whereConditions": leaf("group", 'member["group"]')})
        old, new = writing(leaf("row", "rowId"), "oldGroup"), writing(leaf("row", "rowId"))
        for c, status in [(check(), "unverified"), (check(expected_after={"group": 17}), "failed"),
                          (check(expected_after={"group": 19}), "passed")]:
            r = review([old, reader], [new, reader], c)
            self.assertEqual(r["changes"][0]["write_scope"]["status"], status)
        constant = node("category", "SelectData", modelName=MODEL, whereConditions=leaf("group", "17"))
        self.assertNotIn("write_scope", review([old, constant], [new, constant])["changes"][0])
        update = node("write", "UpdateDataByDict", modelName=MODEL, whereConditions=leaf("row", "rowId"),
                      dictName={"code": "payload"})
        c = check(target={**check()["target"], "element_key": "UpdateDataByDict"})
        replacement = deepcopy(update)
        replacement["paramsValue"]["inputParams"]["dictName"]["code"] = "anotherDictionary"
        r = review([update, reader], [replacement, reader], c)
        self.assertEqual(r["changes"][0]["write_scope"]["status"], "unverified")

    def test_dictionary_producer_change_is_bound_to_consumer_even_when_write_node_unchanged(self):
        def producer(code):
            n = node("make", "SetVariable", variableType="dictionary", variableValue={"code": code})
            n["paramsValue"]["outputParams"] = {"variableName": {"code": "payload"}}
            return n
        def make(value):
            return producer('new Dictionary<string, object> { { "group", ' + value + ' } }')
        updater = node("write", "UpdateDataByDict", modelName=MODEL, whereConditions=leaf("row", "rowId"),
                       dictName={"code": "payload"})
        reader = node("reader", "SelectData", modelName=MODEL, whereConditions=leaf("group", 'member["group"]'))
        c = check(target={**check()["target"], "element_key": "UpdateDataByDict"}, expected_after={"group": 17})
        r = review([make("oldGroup"), updater, reader], [make("nextGroup"), updater, reader], c)
        self.assertEqual(r["changes"][-1]["write_scope"]["status"], "failed")
        self.assertEqual(r["changes"][-1]["write_scope"]["fields"], ["group"])
        good = review([make("oldGroup"), updater, reader], [make("nextGroup"), updater, reader],
                      {**c, "expected_after": {"group": 19}})
        self.assertEqual(good["changes"][-1]["write_scope"]["status"], "passed")

    def test_checked_expectation_alias_revision_and_validated_candidate_cannot_be_relabelled(self):
        base = {**spec(), "write_scope_checks": [check()]}
        changed = revise_review_spec(base, {"revision": "two", "requirements": spec()["requirements"]})
        self.assertEqual(changed["write_scope_checks"], base["write_scope_checks"])
        aliased = deepcopy(base)
        aliased["write_scope_checks"][0]["target"]["node_key"] = "@entry"
        resolved = resolve_review_targets(aliased, {"groups": {}, "nodes": {"entry": {"group_key": "main", "node_key": "write"}}})
        self.assertEqual(resolved["write_scope_checks"][0]["target"], check()["target"])
        before, after = canvas([]), canvas([writing(leaf("group", "oldGroup"))])
        r = derive_business_rule_review(before, after, base)
        r["changes"][-1]["write_scope"]["status"] = "passed"
        with self.assertRaises(ValueError):
            validate_business_rule_review(r, before, after, base)
        for bad in [check(affected=[]), check(protected=[A])]:
            with self.assertRaises(ValueError):
                normalize_review_spec({**spec(), "write_scope_checks": [bad]})

    def test_cosmetic_edits_do_not_collect_readers_or_require_examples(self):
        before = [writing(leaf("row", "rowId")), node("prompt", "CustomExt", content="before")]
        after = deepcopy(before)
        after[1]["paramsValue"]["inputParams"]["content"] = "after"
        with patch("gxp_editor.business_rule_review.model_readers", side_effect=AssertionError("unneeded scan")):
            self.assertEqual(review(before, after)["status"], "not_required")
