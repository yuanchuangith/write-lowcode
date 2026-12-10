---
name: gxp-lowcode-edit
description: Explicit editing of existing unpublished GXP ActionDesign drafts with native steps, multilingual prompts, compilation, human SQL approval and saved-draft verification. Supports events, last-save rollback and Look/Write settings. Reuse the authorized dialogue/draft; readonly diagnosis never activates editing. Never create/publish designs or execute arbitrary SQL.
---

# GXP Low-Code Edit

[Changes](references/change-notes.md).

## Activation and scope

- First activation requires `$gxp-lowcode-edit` or its plugin-qualified form in the current user message. Preserve `policy.allow_implicit_invocation: false` in `agents/openai.yaml`. Readonly diagnosis, proposals and “apply the plan” do not activate business tools, including `editor_status`; explain the required invocation and stop.
- Continue the same dialogue's authorized draft without reactivation; keep expectations fixed. New dialogues/targets and revoked authorization need new scope; queues cover only identified targets. Requested last-save rollback can adopt another dialogue's eligible finished save through its dedicated branch.
- On a target change, stop advancing the old candidate. [Bind approval to the new action](references/session-workflows.md#conversation-editing-and-approval); a screenshot is not edit consent.
- Look and `handoff_ref` are optional. Reuse evidence matching the backup environment, draft fingerprint and full target parameters. Fill gaps directly or through Look; proposals are not authorization.
- Activation authorizes the approval window, not new business rules. Confirm each new rule in chat before planning it; see [business acceptance](references/business-review.md#confirm-each-business-rule-change-before-planning-it).

## Local database settings

Explicit settings requests use `database_settings` without business activation/session. Read non-secret `status`; use `open` for manual settings/password entry. `update` accepts user-supplied non-secret fields and status's `expected_revision`. Never guess endpoints or pass passwords/connection strings. The request authorizes the local change. See [settings](references/database-settings.md) for fields, active sessions and launcher.

## Read the relevant reference

| Decision | Reference |
| --- | --- |
| Locate draft groups/nodes | [Targeting and source](references/targeting-and-source.md#怎样确定要修改的元件), before operations |
| Parameters, guards or templates | [Exact values](references/targeting-and-source.md#参数摘要完整值与模板) |
| Supported operations | [Patch schema](references/patch-schema.md) |
| Expressions, orchestration or notes | [Native conditions and `CustomExt`](references/readability.md), before structure/comment anchors |
| Requirements, scope, scenarios or assertions | [Business acceptance](references/business-review.md#fix-expectations-before-generating-the-patch) |
| Reuse records; stale/missing evidence | [Evidence reuse](references/evidence-and-performance.md#check-available-evidence-first) |
| Generation mode, baseline diagnostics | [Compiler contract](references/frontend-compiler-contract.md#structured-group-and-component-operations) |
| Callbacks or binding mismatches | [Event contracts](references/frontend-compiler-contract.md#event-contracts-and-verification-limits) |
| Report rows or oversized fields | [Report summaries and field paging](references/business-review.md#read-results-and-route-the-next-step) |
| Repair failed operations | [Batch repair](references/batch-repair-and-performance.md#repair-a-failed-batch-without-starting-over) |
| Service latency or preparation reuse | [Timing and reusable preparation](references/batch-repair-and-performance.md#timing-and-reusable-preparation) |
| Poll approval/execution | [Approval status](references/session-workflows.md#approval-status-and-polling) |
| Last-save rollback by code/RefId | [Rollback](references/session-workflows.md#last-save-draft-rollback) |
| Blocked/empty sessions, cancellation, release, repair, restore, recovery, handoff or queue | Matching [session workflow](references/session-workflows.md) only |
| Post-write graph review | [Graph review](references/post-write-graph-review.md) after verified save/release |
| Accounts, statements, signatures | [Safety contract](references/safety-contract.md) |

Batch reads; serialize mutations, planning, approval and recovery. Reuse `supported_operations`, `source_repositories`, `readiness_snapshot`. `editor_status`: `probe_runtime=false`; use `true` only for SDK/reference diagnosis.

Read `parameter_paths` summaries and focused `full` values/contracts; use `include_visible_variables=true` only for picker scope. See [bounded reading](references/targeting-and-source.md#减少上下文与重复调用).

## Normal draft workflow

1. Call `create_conversation(label)` once; pass `conversation_id` on every later business-editor call. Use `begin_edit_session` with the requested code/RefId and optional verified `handoff_ref`. Confirm draft, immutable backup, ownership, element coverage and compiler binding. Read `evidence_candidates` only when useful. A blocked entry creates no session; use its recovery branch.
2. Locate nodes with `find_edit_nodes`; use `inspect_edit_context` unless entry supplied matching context. Follow [targeting rules](references/targeting-and-source.md) for focused reads, unchanged `guard_ref` and exact values. Read the operation/callback contract; prefer `set_parameter` and native IF branches.
3. Before planning a business-rule change, lock action name/code, environment and draft. Explain old → proposed behavior → affected valid cases → failure in business terms and get explicit chat confirmation. The user's exact rule for this target/scope counts; a new target or broader rule needs fresh confirmation. Activation, scope approval, notes, tests and assistant-written `source_text` are not consent.
4. Build `review_spec` from confirmed rules and preserved behavior: `scope_policy="strict"`, exact targets, old-value guards. Include [affected and protected records](references/business-review.md#check-which-records-a-write-can-touch) for new/wider bulk writes, physical deletion or shared-key changes. Prefer in-place edits; include necessary callers, preserve other nodes and call order. Split touched complex expressions where evaluated; honor native steps, assertions and generation mode.
5. Use `response_detail="summary"`; review `verification`, `business_rule_review`, `review_issues`, `edit_counts` and `ready_for_approval`. Compare detected rules with consent; if target or scope differs, do not prepare a write—explain and confirm before replanning. Read affected rows only; distinguish configuration, offline and runtime evidence. `open_plan_review` needs an explicit request. `no_changes=true` creates no approval; `session_released=false` preserves prior work. Keep baseline and expectations fixed during repair.
6. When `ready_for_approval` and `write_ready` are true, call `prepare_write`; for a multi-action queue use `prepare_write_batch(queue_id, plan_ids)`. Follow [queue/status guidance](references/session-workflows.md#approval-status-and-polling), `next_action` and `poll_after_ms`; never duplicate a `window_starting` window. Yield for human review.
7. One checkbox acknowledges in-scope rules in the frozen single/batch candidate; it never replaces chat confirmation. Keep risk acknowledgement, SQL signatures and final save confirmation separate. Canvas/JS/C# share one UPDATE. `get_write_status` requires `verified=true` and `session_released=true`; otherwise use `verify_saved_draft`, verified `finish_edit_session` or recovery.
8. List actions to publish from `publication_notice` and `publication_targets`: name, code, owning form/public action. Child groups belong to their top-level action; deduplicate by identity. `get_edit_queue` includes verified saves after partial failure; exclude other results. Ask the user to inspect and publish manually. Saving does not establish publication or runtime behavior.
9. Only after verified save and release, use `record_graph_review` with the current revision. Reuse `review_state`: skip unchanged decisions; refusals stay declined, unpublished facts stay pending. [Graph changes](references/post-write-graph-review.md) need separate consent and a complete current snapshot preserving valid sibling supports under CAS.

## Multilingual prompts

Confirm the original prompt, each locale's text and target parameters in chat before planning. Guard each complete old parameter with `guard_ref` or `expected_old_value` on `set_parameter`; preserve other inputs and behavior.

Pass `multilingual_entries` with `plan_canvas_patch`. Use platform keys `i18n-${uid(8)}` (eight lowercase letters or digits), e.g. `i18n-3wkityd9`. Each entry has `key` and `kind_items`; omit `site_type` (fixed to Web `1`). Include `zh-cn` and another locale from this app's `inbiz_languagekind`. `lang_text` must fit `varchar(500)`.

```json
{"multilingual_entries":[{"key":"i18n-3wkityd9","kind_items":[{"kind_name":"中文","kind_code":"zh-cn","lang_text":"请先选择记录"},{"kind_name":"English","kind_code":"en","lang_text":"Select a record first."}]}]}
```

Bind the application to `action_context.application_id`; callers cannot override it. Existing keys, unused entries and keys already referenced by the baseline are rejected. Reference each entry in this candidate's canvas/generated code.

Replace the complete prompt parameter with native ParamInput; retain applicable metadata:

```json
{"paramTypes":"systemVariable","value":"systemVariable-lang","dataType":"string","label":"多语言 - 请先选择记录","lang":"{multilingual}global.i18n-3wkityd9","code":"inbiz.utils.getMessage(\"i18n-3wkityd9\")"}
```

JS uses `inbiz.utils.getMessage("<key>")` without `global.`. C# `code` quotes `lang`: `"{multilingual}global.i18n-3wkityd9"`. `LanguageService.ResolveMultilingualKey` strips `{multilingual}`, looks up `Key` + `KindCode` and filters by `AppId` only when supplied. Generated C# prompt translation is unverified. One transaction covers single-row language INSERTs and the draft UPDATE.

## Required boundaries

- No throws in async post-completion or final-node workflow paths.
- Edit only an unambiguous existing unpublished draft. Missing/corrupt backups, unknown `elementKey`, unsupported dynamic plugins, duplicate keys or invalid nesting block. Never create/publish/delete designs, execute arbitrary SQL or supply generated JS/C#, persistent keys or published identifiers as operations. Native generators own artifacts/keys; batch aliases are temporary.
- Match compiler paths, bridge, rules, adapter, registry and versions. Canvas/native JSON, code, relations and approval hashes must agree; reuse unchanged source-bound output. Require nonblank action code, object `relation_data` and successful candidate C# compilation during planning. Approval reuses bound evidence only when candidate/source/reference bytes match; rebuild after reference changes. Missing checks, timeout, drift or errors block. Local compilation is not production readiness.
- Check every JS group/mode against the immutable baseline under the [compiler contract](references/frontend-compiler-contract.md). Proven legacy findings stay visible, nonblocking and `unverified`; do not widen edits. New defects, changed declarations and newly reachable bad references block. Syntax, native signatures, exact generation, full C# checks and explicit acceptance remain mandatory; never switch modes to evade checks.
- Preserve target ownership, concurrency, account/index gates, pinned grant fingerprints, one row per statement and signed human approval. Use least privilege; `shared_unrestricted` needs explicit local confirmation.
- Never approve/execute for a human, bypass expired/tampered approval, clear a live executor, use backend save/publish endpoints, connect Redis, or write/delete DLL/PDB. Follow session workflows for cancellation/release. Restore needs new approval; last-save rollback needs one human confirmation and separately signed SQL. Recover uncertain outcomes or explicitly release locally while retaining unverified evidence.
