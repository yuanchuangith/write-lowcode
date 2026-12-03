---
name: gxp-lowcode-edit
description: Explicitly activated editing of existing unpublished GXP ActionDesign drafts with readable native steps, compilation, human SQL approval and saved-draft verification. Supports events, restore and Look/Write settings. Reuse the authorized dialogue/draft; readonly diagnosis never activates editing. Never create/publish designs or execute arbitrary SQL.
---

# GXP Low-Code Edit

**Accuracy and precision first; efficiency second.** Preserve required checks and recoverable evidence. [Changes](references/change-notes.md).

## Activation and scope

- First activation requires the current user message to invoke `$gxp-lowcode-edit` or its plugin-qualified form. Preserve `policy.allow_implicit_invocation: false` in `agents/openai.yaml`. Before activation, readonly diagnosis, a proposal or “continue/apply the plan” does not authorize business tools, including `editor_status`; explain the explicit invocation required and stop that editing path.
- After activation, continue the same dialogue's authorized draft without another invocation: inspect, revise under fixed expectations, reopen requested review, verify, recover and finish. Another dialogue, a new target or revoked authorization is outside that scope. An explicit multi-action queue covers only its identified targets.
- Write works independently; Look, complete diagnosis, proposed fixes and `handoff_ref` are optional. Reuse relevant evidence when environment, draft fingerprint and complete target parameters match the backup. Investigate gaps or contradictions directly or through Look readonly tools; revise unsupported conclusions. A proposal is input, never a mandatory fix or approval.
- Activation authorizes planning and opening the formal local approval application. Open it when ready without another chat confirmation or a standalone preview. Only its human user approves SQL and confirms execution.

## Local database settings

An explicit settings request uses `database_settings` without an edit session or business activation. Read non-secret `status`; use `open` for manual settings/password entry. For `update`, pass only user-supplied non-secret fields and `expected_revision` from status. Never guess endpoints or pass passwords/connection strings. The request authorizes that local change. Read [database-settings.md](references/database-settings.md) for fields, active sessions and the standalone launcher.

## Read the relevant reference

Read the relevant branch; reuse it while its source binding is unchanged.

| Decision | Reference |
| --- | --- |
| Locate current draft groups/nodes | [Targeting and source](references/targeting-and-source.md#怎样确定要修改的元件), before constructing operations |
| Read selected parameter values, old-value guards or template pages | [Parameter summaries and exact values](references/targeting-and-source.md#参数摘要完整值与模板) |
| Construct a supported operation | Relevant section of [patch-schema.md](references/patch-schema.md) |
| Edit expressions, refactor orchestration or add notes | [Native conditions and `CustomExt`](references/readability.md), before choosing structure and comment anchors |
| Fix requirements, strict scope, scenarios or static assertions | [Business acceptance](references/business-review.md#fix-expectations-before-generating-the-patch) and its planning protocol |
| Reuse diagnosis records or handle stale/missing evidence | [Evidence reuse](references/evidence-and-performance.md#check-available-evidence-first) and its optional-record section |
| Generation mode, baseline diagnostics | [Compiler contract](references/frontend-compiler-contract.md#structured-group-and-component-operations) |
| New/changed callbacks or old binding mismatches | [Event contracts](references/frontend-compiler-contract.md#event-contracts-and-verification-limits) |
| Read selected report rows or an oversized evidence field | [Report summaries and field paging](references/business-review.md#read-results-and-route-the-next-step) |
| Repair failed operations | [Batch repair](references/batch-repair-and-performance.md#repair-a-failed-batch-without-starting-over) |
| Investigate measured service latency or preparation reuse | [Timing and reusable preparation](references/batch-repair-and-performance.md#timing-and-reusable-preparation) |
| Poll startup, human review, execution or completion | [Approval status](references/session-workflows.md#approval-status-and-polling) |
| Blocked entry, empty-session completion, cancellation, release, repair, restore, recovery, handoff or queue | Only the matching section of [session-workflows.md](references/session-workflows.md) |
| Compare/persist post-write graph review | [Look graph review](references/post-write-graph-review.md) after verified save and release |
| Clarify account, statement or signature requirements | [Safety contract](references/safety-contract.md) |

Batch independent reads after prerequisites; keep mutations, planning, approval and recovery sequential. Reuse `supported_operations`, `source_repositories` and `readiness_snapshot`; retain required checks. `editor_status`: `probe_runtime=false`; use `true` only for SDK/reference diagnosis.

Prefer summary `parameter_paths` and focused `full` for complete values/contracts; `include_visible_variables=true` is only for picker scope. Follow [bounded reading](references/targeting-and-source.md#减少上下文与重复调用) to avoid duplicates.

## Normal draft workflow

1. Call `create_conversation(label)` once; retain its `conversation_id` and pass it on every later business-editor call. Enter the requested action code/RefId with `begin_edit_session`, optionally with verified `handoff_ref`. Confirm the unpublished draft, immutable backup, ownership, element coverage and compiler binding. Assess bounded `evidence_candidates` only when useful; do not automatically choose the newest or exhaust pages. A blocked entry creates no session; follow its matching recovery branch.
2. Locate nodes with `find_edit_nodes`; use `inspect_edit_context` unless entry supplied matching context. Follow [targeting rules](references/targeting-and-source.md): summaries, focused paths, unchanged `guard_ref` and exact values when needed. Read the operation/callback contract. Prefer `set_parameter` and native IF branches.
3. Fix `review_spec` from the original request once targets, conditions, call contracts and preserved behavior are known; use `scope_policy="strict"`. Prefer necessary in-place edits and retain unaffected nodes, branches, order, parameters and groups. Allow needed upstream/downstream changes and explain why; do not reorganize unrequested parts. Apply [business acceptance](references/business-review.md) and [readability](references/readability.md); use assertions when useful. Split touched complex expressions at their original evaluation point. Necessary child actions use [same-batch wiring](references/patch-schema.md#同批调用新建子动作). Honor the user's generation mode; otherwise choose by actual dependency scope, preserving uninvolved groups. No node-count or change-ratio cap applies. Never weaken expectations.
4. Use `response_detail="summary"` and inspect `verification`, `review_issues`, `edit_counts` and `ready_for_approval`. Report configuration, offline scenarios and runtime evidence. Resolve scope and proven query operand errors before retrying. Unknown operand shapes require runtime evidence. Read details with `read_plan_review` and retain unchanged operations with `revise_canvas_plan`. See [repair and result routing](references/business-review.md#read-results-and-route-the-next-step). `open_plan_review` requires an explicit preview request. `no_changes=true` creates no approval. `session_released=false` preserves earlier work without authorizing it. Compilation failure creates no plan. Failed review blocks approval. Keep fixed expectations and the immutable baseline during repairs.
5. When `ready_for_approval` and `write_ready` are true, call `prepare_write`. For multiple actions, plan all in one queue, then use `prepare_write_batch(queue_id, plan_ids)`; see [multi-action queues](references/session-workflows.md#explicit-multi-action-queues). Follow `next_action`/`poll_after_ms` and [status guidance](references/session-workflows.md#approval-status-and-polling); `window_starting` never warrants a duplicate window. Yield for human review.
6. The human reviews SQL, parameters and targets individually or through batch review. Canvas/JS/C# share one UPDATE; every SQL retains its signature. Separate confirmation executes approved SQL. `get_write_status` requires `verified=true` and `session_released=true` for completion. Otherwise use `verify_saved_draft`, verified `finish_edit_session` or recovery. Old verification proves only its snapshot.
7. Every verified-save completion lists actions to publish from `publication_notice` and `publication_targets`: name, code, owning form/public action. Child groups belong to their top-level action. Deduplicate by identity. Use `get_edit_queue` to include verified saves even after partial failure; exclude failed, unchanged, unverified and unrelated saves. Ask the user to inspect and publish manually. Saving proves neither publication nor runtime behavior.
8. After verified save and release, follow [post-write graph review](references/post-write-graph-review.md) and persist its outcome through `record_graph_review` with the current revision. Reuse saved `review_state`; no difference needs no question, a refusal stays declined, and unpublished facts stay pending. Graph mutations require separate explicit consent and a complete current case snapshot merged with valid sibling supports under CAS. Failed, cancelled, unchanged or unverified saves do not trigger this workflow.

## Required boundaries

- Edit only an unambiguous existing unpublished draft. Missing/corrupt backups, unknown `elementKey`, unsupported dynamic plugins, duplicate keys or invalid nesting block editing. Never create/publish/delete designs, execute arbitrary SQL or supply generated JS/C#, persistent keys or published identifiers as operations. Native generators own these artifacts and keys; batch aliases are not persistent keys.
- Compiler input paths, bridge, rules, adapter, registry and version bindings must match. Git commit/branch changes and unrelated documents are audit metadata, not invalidation triggers. Canvas validation must be exactly valid; native-produced JSON/code/relations and approved hashes must agree; unchanged output from the same source-checked compiler call is reused. Required action code must be nonblank and `relation_data` an object. Nonblank candidate C# must compile during planning. Approval reuses bound generation/build evidence when candidate/source/reference bytes match; it does not regenerate or rebuild unchanged candidates. Changed references require a fresh successful build; missing checkers, timeouts, drift or errors block. Local development compilation does not prove production readiness.
- Check every JS group in every mode against the immutable baseline using the [compiler contract](references/frontend-compiler-contract.md). Proven legacy findings remain visible, nonblocking and `unverified`; do not widen edits. New defects, changed declarations and newly reachable bad references block. Syntax, native signatures, exact generation, full C# checks and explicit user acceptance remain mandatory. Never switch modes to evade checks.
- Preserve exact target ownership, draft concurrency, account/index gates, pinned grant fingerprints, one affected row per statement and signed human approval. Prefer least privilege; never select `shared_unrestricted` without the user's explicit local configuration confirmation.
- Never approve/execute for the human, bypass expired/tampered approval, clear a live executor, call backend save/publish endpoints, connect Redis or write/delete DLL/PDB. Cancellation and local release require the dedicated inspected scope and explicit user agreement described in session workflows; they are not automatic cleanup. Restore is a new approval transaction. Uncertain outcomes need recovery or confirmed local release retaining its unverified result and audit history.
