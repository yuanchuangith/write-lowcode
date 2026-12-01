"""No-op and request-local reuse must not retain stale compiler evidence."""
from __future__ import annotations

import json
import unittest
from contextlib import nullcontext
from copy import deepcopy
from unittest.mock import Mock, patch

from tests.helpers import baseline, editor_config
from tests.test_compiler_optimization import fixture, operation
from gxp_editor.compiler import CompilerError
from gxp_editor.edit_context import CONTEXT_PAGE_BYTES, EditContextError
from gxp_editor.hashing import canonical_json
from gxp_editor.service import EditorService, component_request
from tests.payload_fixtures import PayloadHarness


class ServiceOptimizationTests(unittest.TestCase):
    def test_clear_scope_mismatch_stops_before_native_compilation(self):
        with PayloadHarness() as harness:
            session = harness.service.begin_edit_session("ActionOne")["session_id"]
            spec = harness.spec()
            spec["requirements"][0]["targets"][0]["field_path"] = "description"
            operation = {"operation": "set_parameter", "action_group_key": "main", "target_node_key": "target",
                         "expected_element_key": "Noop", "path": "/inputParams/settings/flag",
                         "expected_old_value": False, "value": True}
            with self.assertRaises(CompilerError) as caught:
                harness.service.plan_canvas_patch(session, [operation], spec)
            self.assertEqual(caught.exception.details["reason_code"], "operation_scope_mismatch")
            self.assertEqual(caught.exception.details["issues"][0]["operation_index"], 0)
            self.assertEqual(harness.compiler.seen_operations, [])

    def test_focused_pages_bound_oversize_values_and_reject_modified_request(self):
        fixture = PayloadHarness().canvas
        group = fixture["actionData"][0]
        node = group["data"][0]
        node["paramsValue"]["inputParams"]["settings"]["notes"] = "页" * 10000
        for i in range(8):
            record = deepcopy(node)
            record.update(key=f"target{i}", title="很长的元件名称" * 160)
            record["paramsValue"]["inputParams"] = {f"path{i}": "参数" * 850}
            group["data"].append(record)
        with PayloadHarness(fixture) as harness:
            service = harness.service
            sid = service.begin_edit_session("ActionOne")["session_id"]
            targets = [{"group_key": "main", "node_key": "target", "parameter_paths": ["/inputParams/settings/notes"]}]
            targets.extend({"group_key": "main", "node_key": f"target{i}", "parameter_paths": [f"/inputParams/path{i}"]}
                           for i in range(8))
            seen = []
            cursor = ""
            options = {"response_detail": "full", "targets": targets}
            for _ in range(10):
                with patch.object(service, "_baseline_snapshot", wraps=service._baseline_snapshot) as snapshot, \
                     patch.object(harness.compiler, "registry_and_binding", wraps=harness.compiler.registry_and_binding) as binding:
                    page = service.inspect_edit_context(sid, page_cursor=cursor, **options)
                    snapshot.assert_called_once()
                    binding.assert_called_once()
                self.assertLessEqual(len(canonical_json(page).encode()), CONTEXT_PAGE_BYTES)
                for row in page["nodes"]:
                    seen.append(row["node_key"])
                    if row["node_key"] == "target":
                        args = row["deferred_parameters"][0]["read_value"]["arguments"]
                        args = {k: v for k, v in args.items() if k != "conversation_id"}
                        exact = service.read_edit_value(**args)
                        self.assertTrue(exact["guard_ref"].startswith("g2."))
                        self.assertFalse(exact["complete"])
                    else:
                        guards = row["parameter_guards"]
                        self.assertEqual(guards[0]["value"], "参数" * 850)
                        self.assertEqual(row["edit_options"]["parameter_operations"][0]["expected_old_value_ref"]["guard_index"], 0)
                cursor = page["next_page_cursor"]
                if not cursor:
                    break
                with self.assertRaises(EditContextError) as caught:
                    service.inspect_edit_context(sid, targets[:1], response_detail="full", page_cursor=cursor)
                self.assertEqual(caught.exception.details["reason_code"], "stale_edit_context_cursor")
            self.assertIsNone(cursor, "paging must terminate")
            self.assertEqual(seen, [row["node_key"] for row in targets])

    def test_noop_checks_original_value_without_native_process_or_new_plan(self):
        canvas = fixture()
        draft = baseline(data=json.dumps(canvas), data_json=canvas, relations=[])
        session = {"id": "s", "design_id": draft["id"], "baseline": draft,
                   "ref_id": draft["ref_id"],
                   "state": "locked", "conversation_id": ""}
        service = object.__new__(EditorService)
        service.state = Mock()
        service.state.review_spec_checkpoint.return_value = None
        service.state.get_session.return_value = session
        repository, compiler, runtime = Mock(), Mock(), Mock()
        repository.load_draft_by_id.return_value = draft
        repository.load_relations.return_value = []
        repository.database.read_session.side_effect = lambda: nullcontext(object())
        repository._relations.return_value = []
        spec = {"schema_version": 1, "revision": "r1", "scope_policy": "manual_review", "requirements": []}
        with patch.object(service, "_components", return_value=(editor_config(), object(), repository, compiler, runtime)):
            response = service.plan_canvas_patch("s", [operation()], spec)
            self.assertTrue(response["no_changes"])
            self.assertIsNone(response["existing_plan_id"])
            compiler.describe_registry.assert_not_called()
            compiler.compile_patch.assert_not_called()
            runtime.validate.assert_not_called()
            service.state.create_plan.assert_not_called()
            with self.assertRaises(CompilerError) as caught:
                service.plan_canvas_patch("s", [operation(expected_old_value="stale")], spec)
            self.assertEqual(caught.exception.details["reason_code"], "old_value_mismatch")

    def test_components_reused_only_within_one_request_including_nested_status(self):
        first, second = object.__new__(EditorService), object.__new__(EditorService)
        first.state = second.state = Mock()
        first.state.active_session.return_value = None

        @component_request
        def request(service, fail=False):
            components = service._components()
            # A nested public tool must share this request's validated bridge.
            service.editor_status(probe_runtime=False)
            self.assertIs(service._components(), components)
            if fail:
                raise RuntimeError("interrupted")
            return components

        with patch("gxp_editor.service.load_config", return_value=editor_config()), \
             patch("gxp_editor.service.EditorDatabase"), patch("gxp_editor.service.EditorRepository"), \
             patch("gxp_editor.service.RuntimeCsharpValidator"), \
             patch("gxp_editor.service.CompilerBridge") as factory:
            original = request(first)
            self.assertEqual(factory.call_count, 1)
            self.assertIsNot(request(first), original)
            self.assertEqual(factory.call_count, 2)
            request(second)
            self.assertEqual(factory.call_count, 3)
            with self.assertRaises(RuntimeError):
                request(first, fail=True)
            request(first)
            self.assertEqual(factory.call_count, 5)


if __name__ == "__main__":
    unittest.main()
