"""Review locators follow actual same-batch native branch identities."""
from copy import deepcopy
import unittest

from tests.helpers import baseline  # Add mcp to the test path.
from gxp_editor.review_targets import native_alias_bindings, only_invalid_locator_corrections, resolve_review_targets


def generated_diff():
    return [{"action_group_key": "g", "node_alias": "guard", "generated_nodes": [
        {"key": "try", "element_key": "Try"}, {"key": "catch", "element_key": "Catch"},
        {"key": "finally", "element_key": "Finally"}, {"key": "end", "element_key": "EndTry"}],
        "generated_node_aliases": [{"alias": "caught", "key": "catch", "element_key": "Catch"},
                                   {"alias": "cleanup", "key": "finally", "element_key": "Finally"}]}]


def candidate():
    return {"actionData": [{"key": "g", "data": [{"key": row["key"]} for row in generated_diff()[0]["generated_nodes"]]}]}


def requirement(node_key):
    return {"id": "r", "text": "Record the caught exception", "source_text": "Record the caught exception",
            "targets": [{"group_key": "g", "node_key": node_key}]}


class ReviewBranchAliasTests(unittest.TestCase):
    def test_generated_aliases_resolve_all_review_target_consumers(self):
        spec = {"requirements": [requirement("@caught")],
                "canvas_assertions": [{"target": {"group_key": "g", "node_key": "@caught"}}],
                "critical_checks": [{"target": {"group_key": "g", "node_key": "@caught"},
                                     "following": {"group_key": "g", "node_key": "@cleanup"}}],
                "comment_blocks": [{"group_key": "g", "anchor_node_key": "@caught"}],
                "scenarios": {"cases": []}}
        before = deepcopy(spec)
        bindings = native_alias_bindings(generated_diff())
        self.assertEqual(bindings["nodes"]["caught"], {"group_key": "g", "node_key": "catch"})
        resolved = resolve_review_targets(spec, bindings, candidate())
        self.assertEqual(resolved["requirements"][0]["targets"][0]["node_key"], "catch")
        self.assertEqual(resolved["canvas_assertions"][0]["target"]["node_key"], "catch")
        self.assertEqual(resolved["critical_checks"][0]["target"]["node_key"], "catch")
        self.assertEqual(resolved["critical_checks"][0]["following"]["node_key"], "finally")
        self.assertEqual(resolved["comment_blocks"][0]["anchor_node_key"], "catch")
        self.assertEqual(spec, before)

    def test_generated_bindings_reject_forged_membership_and_duplicate_aliases(self):
        for aliases in ({"Catch": "caught"}, [{"alias": "caught", "key": "fake", "element_key": "Catch"}],
                        [{"alias": "caught", "key": "catch", "element_key": "Finally"}],
                        [{"alias": "guard", "key": "catch", "element_key": "Catch"}]):
            with self.subTest(aliases=aliases):
                diff = generated_diff()
                diff[0]["generated_node_aliases"] = aliases
                with self.assertRaises(ValueError):
                    native_alias_bindings(diff)
        diff = generated_diff()
        diff[0]["generated_nodes"].append(deepcopy(diff[0]["generated_nodes"][1]))
        with self.assertRaises(ValueError):
            native_alias_bindings(diff)
        diff = generated_diff()
        diff[0]["generated_node_aliases"].append(deepcopy(diff[0]["generated_node_aliases"][0]))
        with self.assertRaises(ValueError):
            native_alias_bindings(diff)

    def test_generated_targets_must_still_exist_in_the_same_candidate_group(self):
        spec = {"requirements": [requirement("@caught")], "scenarios": {"cases": []}}
        bindings = native_alias_bindings(generated_diff())
        stale = candidate()
        stale["actionData"][0]["data"] = []
        with self.assertRaises(ValueError):
            resolve_review_targets(spec, bindings, stale)
        wrong_group = candidate()
        wrong_group["actionData"].append({"key": "other", "data": [{"key": "catch"}]})
        spec["requirements"][0]["targets"][0]["group_key"] = "other"
        with self.assertRaises(ValueError):
            resolve_review_targets(spec, bindings, wrong_group)

    def test_locator_correction_recognizes_declared_generated_aliases(self):
        operations = [{"operation": "append_node", "action_group_key": "g", "element_key": "Try",
                       "generated_node_aliases": {"Catch": "caught", "Finally": "cleanup"}}]
        previous, current = {"requirements": [requirement("missing")]}, {"requirements": [requirement("@caught")]}
        self.assertTrue(only_invalid_locator_corrections(previous, current, candidate(), operations))
        self.assertFalse(only_invalid_locator_corrections(current, {"requirements": [requirement("@cleanup")]}, candidate(), operations))


if __name__ == "__main__":
    unittest.main()
