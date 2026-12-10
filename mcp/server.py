from __future__ import annotations

import sys
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from mcp.server.fastmcp import FastMCP

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_ROOT / "mcp"))

from gxp_editor.service import EditorService
from gxp_editor.compiler import CompilerError
from gxp_editor.telemetry import traced_tool
from gxp_editor.tool_inputs import CanvasOperation, ContextTarget, MultilingualEntry, Offset, OperationRevision, ReviewSpec, ReviewSpecUpdate, ValueBudget


mcp = FastMCP(
    "gxp-lowcode-editor",
    instructions=(
        "Guarded editing of existing unpublished GXP ActionDesign drafts. "
        "For business editing, create one registered conversation_id per dialogue and supply it on every call. "
        "database_settings is a separate local settings entry, available without editor activation or database configuration; never pass passwords. "
        "Different dialogues may edit different drafts concurrently. Each draft has one active flow; "
        "use create_edit_queue and queue_id to review multiple drafts in one dialogue/window; "
        "plan all actions, then prepare_write_batch to open approval only after the whole batch is prepared. "
        "Without a queue each dialogue has one active flow. An omitted conversation_id accesses only legacy flows. "
        "A session marker may be transferred to another dialogue after its approval window "
        "closes; transfer revokes the former dialogue's access. "
        "rollback_last_write finds the latest verified Write backup for one exact action and opens a single-confirmation draft rollback; "
        "the published runtime copy still requires the platform's manual publish flow. "
        "The MCP creates plans and opens a separate human approval application; "
        "it has no direct write or publish tool and never calls backend editor endpoints, "
        "Redis, or DLL/PDB filesystem operations."
    ),
)


def service(conversation_id: str = "") -> EditorService:
    return EditorService(conversation_id)


@mcp.tool()
@traced_tool
def database_settings(
    operation: Literal["status", "open", "update"] = "status",
    changes: dict[str, Any] | None = None,
    expected_revision: str = "",
) -> dict[str, Any]:
    """Manage local shared Look/Write settings before editor activation or database configuration.

    status reads non-secret local settings without connecting. open launches the
    local settings window for manual edits and hidden password entry. update
    accepts only host, port, database, look_user and write_user explicitly supplied
    by the user; pass the revision from status. It tests the candidate before
    saving and blocks a switch while editor workflows remain active. Never pass
    passwords or connection strings. No conversation, edit session, business-data
    write or approval is created by this local configuration entry.
    """
    from gxp_editor.connection_settings import manage_settings

    return manage_settings(operation, changes, expected_revision)


@mcp.tool()
@traced_tool
def create_conversation(label: str = "") -> dict[str, Any]:
    """Create a dialogue marker once; retain and supply its conversation_id on every later call."""
    return service().create_conversation(label)


@mcp.tool()
@traced_tool
def attach_edit_session(session_id: str, conversation_id: str, queue_id: str = "") -> dict[str, Any]:
    """Take over a shared session after its window/executor stops. Pass this dialogue's queue_id to join its existing action queue without cancelling other drafts. Omit for legacy single-session handoff. Revokes prior ownership; retains backup, plans and transactions, never approves or saves."""
    return service(conversation_id).attach_edit_session(session_id, **({"queue_id": queue_id} if queue_id else {}))


@mcp.tool()
@traced_tool
def editor_status(conversation_id: str = "", probe_runtime: bool = False, session_id: str = "",
                  workflow_only: bool = False) -> dict[str, Any]:
    """Check readiness, or use workflow_only/session_id for local owned workflow and the exact next read."""
    if workflow_only or session_id:
        return service(conversation_id).inspect_edit_workflow(session_id)
    return service(conversation_id).editor_status(probe_runtime=probe_runtime)


@mcp.tool()
@traced_tool
def create_edit_queue(conversation_id: str) -> dict[str, Any]:
    """Create an explicit multi-form/action review queue. No approval or database write occurs."""
    return service(conversation_id).create_edit_queue()


@mcp.tool()
@traced_tool
def get_edit_queue(queue_id: str, conversation_id: str) -> dict[str, Any]:
    """List queued states, cumulative publication_targets and persisted graph-review outcomes. Combine pending completed transactions into one graph review."""
    return service(conversation_id).get_edit_queue(queue_id)


@mcp.tool()
@traced_tool
def begin_edit_session(identifier: str, conversation_id: str = "", queue_id: str = "", handoff_ref: dict[str, str] | None = None,
                       response_detail: Literal["summary", "full"] = "summary",
                       expected_binding: dict[str, str] | None = None) -> dict[str, Any]:
    """Back up one draft; normal entry without a reference returns optional bounded evidence_candidates for this action/environment, and lookup failure does not block editing. Optional handoff_ref={handoff_id,sha256} verifies an edit snapshot before target reuse; diagnosis_only supplies historical findings and still requires current-target inspection. Stale or invalid reference checks create no new session. No authorization or approval is inherited. queue_id allows multiple drafts."""
    return service(conversation_id).begin_edit_session(identifier, queue_id=queue_id, handoff_ref=handoff_ref,
                                                       response_detail=response_detail,
                                                       **({"expected_binding": expected_binding} if expected_binding is not None else {}))


@mcp.tool()
@traced_tool
def begin_reference_repair_session(identifier: str, conversation_id: str = "", queue_id: str = "",
                                  response_detail: Literal["summary", "full"] = "summary") -> dict[str, Any]:
    """Back up one draft, diagnose invalid parameter bindings, and validate its non-reference structure."""
    return service(conversation_id).begin_reference_repair_session(identifier, queue_id=queue_id, response_detail=response_detail)


@mcp.tool()
@traced_tool
def inspect_reference_repairs(
    session_id: str, offset: int = 0, limit: int = 30, conversation_id: str = ""
) -> dict[str, Any]:
    """List invalid bindings and candidates matched by group, exact name, type and visible variable source."""
    return service(conversation_id).inspect_reference_repairs(session_id, offset=offset, limit=limit)


@mcp.tool()
@traced_tool
def plan_reference_repairs(
    session_id: str, choices: list[dict[str, str]] | None = None, conversation_id: str = "",
    review_spec: ReviewSpec | None = None,
    response_detail: Literal["summary", "full"] = "summary",
) -> dict[str, Any]:
    """Repair unique bindings with confirmed choices and compile the whole candidate. Return bounded review evidence by default.

    Scenario call_group/emit_event args follow declared parameter order: [[]] for one empty array,
    [{"data":[]}] for one object payload, never {"data":[]} as the argument list.
    """
    try:
        return service(conversation_id).plan_reference_repairs(
            session_id, choices, review_spec=review_spec, response_detail=response_detail)
    except CompilerError as exc:
        return _compiler_failure(exc)


@mcp.tool()
@traced_tool
def find_edit_nodes(
    session_id: str, conversation_id: str = "", kind: Literal["nodes", "groups", "child_call_templates"] = "nodes", query: str = "",
    group_key: str = "", element_key: str = "", offset: Offset = 0,
    limit: Annotated[int, Field(ge=1, le=100, strict=True)] = 30,
    cursor: Annotated[str, Field(max_length=100)] = "",
) -> dict[str, Any]:
    """Find exact native locations or an exact group's child-call template. Follow next_read for a fingerprint-bound page."""
    return service(conversation_id).find_edit_nodes(session_id, kind=kind, query=query, group_key=group_key,
                                                   element_key=element_key, offset=offset, limit=limit,
                                                   **({"cursor": cursor} if cursor else {}))


@mcp.tool()
@traced_tool
def inspect_edit_context(
    session_id: str, targets: Annotated[list[ContextTarget], Field(min_length=1, max_length=10)],
    conversation_id: str = "", operation_cursor: Offset = 0,
    include_context: bool | None = None,
    response_detail: Literal["summary", "full"] = "summary", parameter_paths: list[str] | None = None,
    include_visible_variables: bool = False, variable_offset: Offset = 0,
    page_cursor: str = "",
) -> dict[str, Any]:
    """Read 1-10 exact targets. Use parameter_paths on each heterogeneous target or one shared list. Summary and focused full are byte-bounded with next_page_cursor. Keep the original arguments for page_cursor and use read_edit_value for oversized values. Unfocused full and explicit include_context retain their detailed evidence modes. No writes."""
    return service(conversation_id).inspect_edit_context(session_id, targets, operation_cursor=operation_cursor,
                                                          include_context=include_context, response_detail=response_detail,
                                                          parameter_paths=parameter_paths,
                                                          **({"page_cursor": page_cursor} if page_cursor else {}),
                                                          **({"include_visible_variables": include_visible_variables, "variable_offset": variable_offset}
                                                             if include_visible_variables or variable_offset else {}))


@mcp.tool()
@traced_tool
def read_edit_value(
    session_id: str, group_key: str, node_key: str, path: str, conversation_id: str = "",
    item_key: dict[str, Any] | None = None, offset: Offset = 0, max_output_bytes: ValueBudget = 16384,
) -> dict[str, Any]:
    """Read one exact session-bound parameter/row. Large values use canonical JSON text pages with character offsets and a UTF-8 byte budget; keep binding/hash unchanged and follow next_offset. Fragments are not complete old values; use the signed guard_ref for parameter updates. evidence_gaps/fallback are unsigned continuation guidance, not a gate waiver. Every page rechecks ownership/draft/relations/compiler. No writes."""
    return service(conversation_id).read_edit_value(session_id, group_key, node_key, path, item_key=item_key,
                                                    offset=offset, max_output_bytes=max_output_bytes)


@mcp.tool()
@traced_tool
def inspect_component_contract(component_type: str, conversation_id: str = "") -> dict[str, Any]:
    """Read native component events and callback parameters. Page instance identity needs readonly page evidence."""
    return service(conversation_id).inspect_component_contract(component_type)


@mcp.tool()
@traced_tool
def plan_canvas_patch(
    session_id: str, operations: list[CanvasOperation], conversation_id: str = "",
    review_spec: ReviewSpec | None = None,
    response_detail: Literal["summary", "full"] = "summary",
    generation_mode: Literal["full", "incremental", "auto"] = "full",
    append_to_plan_id: str = "",
    expected_binding: dict[str, str] | None = None,
    multilingual_entries: list[MultilingualEntry] | None = None,
) -> dict[str, Any]:
    """Compile a canvas batch and compare original/candidate JS against declarative business expectations.

    review_spec contains schema_version=1, revision, requirements with id/text/source_text/targets,
    scenarios with schema_version=1/cases and optional canvas_assertions. Default scope_policy=strict
    requires targeted requirements and blocks changes outside them. manual_review is explicit.
    Scenario call_group/emit_event args follow declared parameter order: [[]] for one empty array,
    [{"data":[]}] for one object payload, never {"data":[]} as the argument list.
    Omission reuses previous expectations. Unchanged guarded parameters return no_changes without
    creating a new plan. Fresh empty sessions are released; session_released=false preserves existing work.
    Summary responses retain report identity; use read_plan_review for details
    or response_detail=full. generation_mode defaults to full; incremental preserves unchanged
    saved action functions; auto chooses using actual changed groups and dependency scope.
    Report generation_selection with its reason. Failed checks block approval. No database write.
    Operation counts are not capped; operations must fit 2 MiB. append_to_plan_id adds this batch
    to the latest plan, regenerating and checking the complete candidate for one final approval.
    Requirements, assertions and scenario calls may use declared @group_alias/@node_alias identities.
    Construct new/changed expressions as readable native steps: expose business branches with IF,
    not nested ternaries plus collection pipelines hidden in a variable initializer. Keep focused
    pure calculations; do not mechanically expand LINQ into loops or extract helpers for local edits.
    multilingual_entries adds new global language keys to this action's AppId. Use platform keys
    i18n-${uid(8)}, such as i18n-3wkityd9. Bind each to a native multilingual ParamInput in the
    operations; entries must include zh-cn and another language, cannot
    already exist, and are inserted with the draft in the same approved database transaction.
    """
    try:
        return service(conversation_id).plan_canvas_patch(
            session_id, operations, review_spec=review_spec, response_detail=response_detail,
            generation_mode=generation_mode, **({"append_to_plan_id": append_to_plan_id} if append_to_plan_id else {}),
            **({"expected_binding": expected_binding} if expected_binding is not None else {}),
            **({"multilingual_entries": multilingual_entries} if multilingual_entries is not None else {}))
    except CompilerError as exc:
        return _compiler_failure(exc)


@mcp.tool()
@traced_tool
def revise_canvas_plan(
    plan_id: str, conversation_id: str = "", replacements: list[OperationRevision] | None = None,
    review_spec: ReviewSpec | None = None, response_detail: Literal["summary", "full"] = "summary",
    review_spec_update: ReviewSpecUpdate | None = None,
    multilingual_entries: list[MultilingualEntry] | None = None,
) -> dict[str, Any]:
    """Revise the latest owned plan without resending unchanged operations.

    Omit replacements for business-review-only changes; each replacement supplies
    index, expected_operation_sha256 and one complete native operation. Obtain
    indexes/hashes from read_plan_review(section=operations). Unchanged expectations
    may be omitted. review_spec_update upserts complete requirements/assertions by
    ID under a new revision while preserving scenarios; full review_spec handles
    scenario edits and removals. Supply only one review form. Native evidence is reused only when every bound
    input/source/reference byte is unchanged; current expectations and scenarios
    are always checked again. No approval or business save occurs.
    Scenario call_group/emit_event args follow declared parameter order: [[]] for one empty array,
    [{"data":[]}] for one object payload, never {"data":[]} as the argument list.
    Apply the same readable native-step construction rules as plan_canvas_patch to replacements.
    multilingual_entries replaces this plan's language-entry set and must match the final candidate bindings.
    """
    try:
        return service(conversation_id).revise_canvas_plan(
            plan_id, replacements=replacements, review_spec=review_spec, response_detail=response_detail,
            **({"review_spec_update": review_spec_update} if review_spec_update is not None else {}),
            **({"multilingual_entries": multilingual_entries} if multilingual_entries is not None else {}))
    except CompilerError as exc:
        return _compiler_failure(exc)


def _compiler_failure(exc: CompilerError) -> dict[str, Any]:
    return {"blocked": True, "plan_created": False, "write_executed": False,
            "error": str(exc)[:1000], "error_details": exc.details}


@mcp.tool()
@traced_tool
def read_plan_review(
    plan_id: str, section: Literal["summary", "requirements", "changes", "scenarios", "canvas_checks", "critical_checks", "critical_gaps", "business_rules", "readability", "edit_footprint", "spec", "operations"] = "summary",
    offset: Offset = 0, limit: Annotated[int, Field(ge=1, le=20, strict=True)] = 10,
    item_id: str = "", conversation_id: str = "",
    detail: Literal["summary", "full"] = "summary", field_path: str = "", value_offset: Offset = 0,
    max_output_bytes: ValueBudget = 16384,
) -> dict[str, Any]:
    """Read report row summaries without compiling/opening a window. Sections include business_rules (actual behavioral changes requiring separate human consent), requirements, changes, scenarios, canvas_checks, readability, edit_footprint, spec and operations. Operations expose indexes/hashes for revise_canvas_plan. item_id selects exact report rows; field_path/value_offset reads bounded exact JSON. detail=full preserves exact rows or offers continuation for oversized values. No approval or writes."""
    return service(conversation_id).read_plan_review(
        plan_id, section=section, offset=offset, limit=limit, item_id=item_id, detail=detail,
        field_path=field_path, value_offset=value_offset, max_output_bytes=max_output_bytes)


@mcp.tool()
@traced_tool
def open_plan_review(plan_id: str, conversation_id: str = "", response_detail: Literal["summary", "full"] = "summary") -> dict[str, Any]:
    """Optional standalone preview, only when explicitly requested by the user. Ready plans go directly to prepare_write; failed plans use read_plan_review without a window. Never approves or writes."""
    return service(conversation_id).open_plan_review(plan_id, response_detail=response_detail)


@mcp.tool()
@traced_tool
def prepare_write(plan_id: str, conversation_id: str = "", response_detail: Literal["summary", "full"] = "summary",
                  expected_action_ref_id: str | None = None) -> dict[str, Any]:
    """Submit a draft for human approval. After a target change, pass the RefId independently identified from the current request, not from the old plan. A mismatch cannot prepare that plan. Canvas/JS/C# share one UPDATE; additional SQL is approved separately."""
    return service(conversation_id).prepare_write(plan_id, response_detail=response_detail,
        **({"expected_action_ref_id": expected_action_ref_id} if expected_action_ref_id is not None else {}))


@mcp.tool()
@traced_tool
def prepare_write_batch(queue_id: str, plan_ids: Annotated[list[str], Field(min_length=1)],
                        conversation_id: str, response_detail: Literal["summary", "full"] = "summary",
                        expected_action_ref_ids: dict[str, str] | None = None) -> dict[str, Any]:
    """Prepare all selected current plans in an explicit queue, then open one human batch approval window.

    Finish generating every action before this call. No approval or database write occurs here.
    Failures leave earlier pending transactions intact and open no window; repair the failed
    action and retry with current plan IDs. Retrying reuses only the same unexecuted approvals.
    Close an existing queue approval window before preparing another batch.
    After a scope change pass expected_action_ref_ids: map each selected plan_id
    to the RefId independently identified for the current target. Other pending
    approvals in that queue must not enter this batch.
    """
    return service(conversation_id).prepare_write_batch(queue_id, plan_ids, response_detail=response_detail,
        **({"expected_action_ref_ids": expected_action_ref_ids} if expected_action_ref_ids is not None else {}))


@mcp.tool()
@traced_tool
def get_write_status(transaction_id: str, conversation_id: str = "") -> dict[str, Any]:
    """Read save status and next_action/poll_after_ms: starting, waiting for the human, executing or completed. Never respawn a pending window. Completed results include publication_targets and persisted look_graph_review; compare first and ask only about confirmed differences. Never writes."""
    return service(conversation_id).get_write_status(transaction_id)


@mcp.tool()
@traced_tool
def record_graph_review(
    transaction_id: str,
    outcome: Literal["no_difference", "proposed", "declined", "pending_publication", "recorded"],
    conversation_id: str = "", expected_revision: int = 0, proposal_sha256: str = "",
    graph_revision: int | None = None, reconsider_declined: bool = False,
) -> dict[str, Any]:
    """Record an observed graph review outcome for a completed save, using its review revision.

    Store only the concrete proposal's SHA-256, never its body. proposed precedes
    asking once; declined records an explicit refusal of that proposal, never
    silence. pending_publication waits for current published evidence. recorded
    requires an actual successful Look receipt's graph_revision. No outcome grants
    consent or writes the graph. Set reconsider_declined only when the user
    explicitly asks to reconsider that exact declined proposal; ordinary status
    polling or silence never reopens it or supplies graph consent.
    """
    return service(conversation_id).record_graph_review(transaction_id, outcome,
        expected_revision=expected_revision, proposal_sha256=proposal_sha256, graph_revision=graph_revision,
        reconsider_declined=reconsider_declined)


@mcp.tool()
@traced_tool
def reopen_approval(transaction_id: str, conversation_id: str = "") -> dict[str, Any]:
    """Recheck the pending artifact, coherent draft/relations, account/grants and compiler before reopening directly in this conversation. Dead queues use generation-bound launch reservations; unknown/live-stalled queues cannot restart. No external terminal or service is required. No new transaction, approval or execution."""
    return service(conversation_id).reopen_approval(transaction_id)


@mcp.tool()
@traced_tool
def recover_edit_session(session_id: str, conversation_id: str = "") -> dict[str, Any]:
    """Compare an interrupted result with original/candidate snapshots and reconcile local state. verification_scope/current_matches_baseline/candidate describe snapshot evidence; execution_outcome/commit_evidence describe causal proof. executed=false with unknown does not mean never executed; never retry that transaction. No business writes."""
    return service(conversation_id).recover_edit_session(session_id)


@mcp.tool()
@traced_tool
def verify_saved_draft(session_id: str, conversation_id: str = "") -> dict[str, Any]:
    """Verify an unfinished save, or return its completed historical save receipt and look_graph_review without rechecking later edits. A graph review is a comparison hint, never permission to update."""
    return service(conversation_id).verify_saved_draft(session_id)


@mcp.tool()
@traced_tool
def prepare_restore(session_id: str, backup_id: str, conversation_id: str = "") -> dict[str, Any]:
    """Open a new human approval to restore the immutable session backup. A completed verified save must still match the current draft/relations; reacquiring occupancy refuses active conflicts or later saved editing sessions. Approve each actual SQL with its bound parameters and target row, not each component change."""
    return service(conversation_id).prepare_restore(session_id, backup_id)


@mcp.tool()
@traced_tool
def rollback_last_write(identifier: str, conversation_id: str = "", transaction_id: str | None = None) -> dict[str, Any]:
    """Find the latest verified Write save for this exact action and prepare its immutable pre-edit backup for one-confirmation draft rollback. The current draft and complete relations must still match that save. This never changes the published runtime copy; the restored draft must still be published in GXP."""
    return service(conversation_id).rollback_last_write(identifier, transaction_id)


@mcp.tool()
@traced_tool
def finish_edit_session(session_id: str, conversation_id: str = "") -> dict[str, Any]:
    """Finish an owned empty session without cancellation: only if no plan, transaction or requirements checkpoint ever exists; returns empty_session, never save success. Otherwise only finish a verified save and return publication_targets/look_graph_review. Existing work or unknown execution cannot be discarded."""
    return service(conversation_id).finish_edit_session(session_id)


@mcp.tool()
@traced_tool
def inspect_session_cancellation(session_id: str, conversation_id: str = "") -> dict[str, Any]:
    """Preview cancellation and local_release scopes for explicit chat confirmation. Local release retains current data without verifying uncertain saves. Mutates nothing; show the relevant scope and meaning before asking."""
    return service(conversation_id).inspect_session_cancellation(session_id)


@mcp.tool()
@traced_tool
def cancel_unexecuted_session(session_id: str, cancellation_fingerprint: str, user_confirmation: str,
                              conversation_id: str = "") -> dict[str, Any]:
    """Cancel only after explicit user agreement to the inspected scope. Quote that reply; retain data/backups. Changed scope or execution blocks cancellation. Never approves or writes business data."""
    return service(conversation_id).cancel_unexecuted_session(session_id, cancellation_fingerprint, user_confirmation)


@mcp.tool()
@traced_tool
def release_local_session(session_id: str, recovery_fingerprint: str, user_confirmation: str,
                          conversation_id: str = "") -> dict[str, Any]:
    """Only after user explicitly confirms the inspected local_release scope/meaning/fingerprint: retain business data and backups, archive local occupancy as unverified. Live window/executor or changed ownership/snapshot blocks. Never claims save success or writes business data."""
    return service(conversation_id).release_local_session(session_id, recovery_fingerprint, user_confirmation)


@mcp.tool()
@traced_tool
def abort_edit_session(session_id: str, conversation_id: str = "") -> dict[str, Any]:
    """Open manual session handling: cancel unexecuted approval, reopen it, or inspect and recover a finished/interrupted result."""
    return service(conversation_id).abort_edit_session(session_id)


if __name__ == "__main__":
    mcp.run(transport="stdio")
