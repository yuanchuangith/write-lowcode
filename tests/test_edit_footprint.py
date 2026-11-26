"""Footprints explain native changes without imposing another edit gate."""
from copy import deepcopy
import json

import pytest

from tests.helpers import baseline, transaction
from gxp_editor.hashing import sha256_json
from gxp_editor.logic_review import (LogicReviewError, build_business_review,
                                    require_write_business_review, validate_business_review)
from gxp_editor.review_response import review_page, review_response


def node(key, value="active"):
    return {"key": key, "elementKey": "GetData", "depth": [],
            "paramsValue": {"inputParams": {"status": value}, "outputParams": {"result": "rows"}}}


def canvas(*nodes):
    return {"actionData": [{"key": "main", "actionType": "csharp", "data": list(nodes)}], "globalVariables": []}


def build(before, after, targets=None):
    original = baseline(data=json.dumps(before), js_code="", csharp_code="old")
    candidate = {"data": json.dumps(after), "js_code": "", "csharp_code": "new", "relation_data": {}}
    spec = {"schema_version": 1, "revision": "request", "requirements": [{
        "id": "task", "text": "调整必要的查询逻辑", "source_text": "调整查询并保留必要上下游行为",
        "targets": [{"group_key": "main"}] if targets is None else targets}]}
    report = build_business_review(review_spec=spec, baseline_design=original, candidate_design=candidate,
                                   compiler_binding=transaction()["compiler_evidence"]["compiler_binding"])
    return report, original, candidate


def test_group_scoped_parameter_edit_is_allowed_without_mandatory_equals():
    report, original, candidate = build(canvas(node("query")), canvas(node("query", "freeze")))
    assert report["status"] == "unverified"
    assert not report["candidate_gate"]["blocked"]
    assert report["edit_footprint"]["counts"]["nodes_modified"] == 1
    assert report["edit_footprint"]["changes"][0]["requirement_ids"] == ["task"]
    validate_business_review(report, baseline_design=original, candidate_design=candidate)
    assert review_response(report, "plan")["edit_counts"]["nodes_modified"] == 1
    assert review_page(report, "edit_footprint")["items"][0]["field_path"] == "paramsValue/inputParams/status"


def test_leaf_addition_and_removal_count_as_modifications_not_new_nodes():
    before = canvas(node("query"))
    after = deepcopy(before)
    after["actionData"][0]["data"][0]["paramsValue"]["inputParams"]["limit"] = 10
    del after["actionData"][0]["data"][0]["paramsValue"]["outputParams"]["result"]
    report, _, _ = build(before, after)
    counts = report["edit_footprint"]["counts"]
    assert counts["nodes_modified"] == 1
    assert counts["nodes_added"] == counts["nodes_deleted"] == 0
    assert not report["candidate_gate"]["blocked"]


def test_necessary_structural_changes_are_reported_without_quantity_gate():
    report, _, _ = build(canvas(node("old-a"), node("old-b")), canvas(*(node("new-" + str(i)) for i in range(40))))
    counts = report["edit_footprint"]["counts"]
    assert counts["nodes_added"] == 40 and counts["nodes_deleted"] == 2
    assert not report["candidate_gate"]["blocked"]


def test_group_addition_counts_its_native_nodes_and_has_requirement_locations():
    before = canvas(node("query"))
    after = deepcopy(before)
    after["actionData"].append({"key": "helper", "actionType": "csharp", "data": [node("work")]})
    report, _, _ = build(before, after, [{"group_key": "main"}, {"group_key": "helper"}])
    counts = report["edit_footprint"]["counts"]
    assert counts["groups_added"] == 1 and counts["nodes_added"] == 1
    assert not report["candidate_gate"]["blocked"]


def test_top_level_metadata_is_not_counted_as_a_native_action_group():
    before, after = canvas(node("query")), canvas(node("query"))
    before["extension"] = {"value": "old"}
    after["extension"] = {"value": "new"}
    report, _, _ = build(before, after, [{"group_key": "extension", "field_path": "extension/value"}])
    assert report["edit_footprint"]["counts"]["groups_modified"] == 0
    assert report["edit_footprint"]["changes"][0]["field_path"] == "extension/value"


def test_group_reordering_reports_actual_group_identities():
    before = canvas(node("query"))
    before["actionData"].append({"key": "helper", "actionType": "csharp", "data": []})
    after = deepcopy(before)
    after["actionData"].reverse()
    report, _, _ = build(before, after, [{"group_key": "main"}, {"group_key": "helper"}])
    assert report["edit_footprint"]["counts"]["groups_moved"] == 2


def test_diagnostic_tampering_cannot_hide_actual_changes():
    report, _, _ = build(canvas(node("query")), canvas(node("query", "freeze")))
    report["edit_footprint"]["counts"]["nodes_modified"] = 0
    report["review_sha256"] = sha256_json({key: value for key, value in report.items() if key != "review_sha256"})
    with pytest.raises(LogicReviewError, match="改动足迹"):
        validate_business_review(report)


def test_older_reports_without_optional_footprint_remain_readable_and_approvable():
    report, original, candidate = build(canvas(node("query")), canvas(node("query", "freeze")))
    del report["edit_footprint"]
    report["review_sha256"] = sha256_json({key: value for key, value in report.items() if key != "review_sha256"})
    validate_business_review(report)
    artifact = {"kind": "write", "business_review": report, "desired_design": candidate,
        "compiler_evidence": {"hashes": report["bindings"]["candidate_hashes"],
                              "compiler_binding": transaction()["compiler_evidence"]["compiler_binding"]},
        "old_content_hash": original["content_hash"]}
    require_write_business_review(artifact)
