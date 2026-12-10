# Business logic acceptance

Use this reference when constructing `review_spec`, explaining a failed plan, or
interpreting the default “业务逻辑验收” tab. It does not authorize editor activation
or replace the existing compiler, backup, ownership and human approval checks.

## Fix expectations before generating the patch

Extract rules from the current user request and previously confirmed business
rules, including behavior that must remain unchanged. Preserve the user's words
in `source_text`; `text` is a short explanation. Identify existing groups/nodes
using current draft evidence. For targets created in this plan, use declared
@group_alias / @node_alias identities in requirements and assertions; scenario
calls can use @group_alias. Native generation resolves these identities before
checks run. Original requirements and resolved targets are bound together.

Control edit scope with exact targets and old-value guards, not additional
business exclusions. The current draft or published configuration establishes
existing behavior, not the user's agreement to that rule. Distinguish confirmed
rules, baseline-only behavior and assistant inference. Do not treat an inspected
identifier as permission to apply a new rule or exclude a new class of records.
A page behaving differently, or a wish to avoid affecting other scenarios, is
not a basis for excluding it. `source_text` records the stated basis; text
written by the assistant is not human authorization.

Preserve existing baseline conditions unless the authorized change requires
otherwise; a user-required page restriction is valid when supported by that
rule. When auditing a suspect rule, lack of provenance makes it pending
confirmation, not automatically valid or automatically removable. Continue
independent proven repairs without weakening expectations to fit the proposal.

### Confirm each business-rule change before planning it

For each new behavior change, first lock the action name/code, environment,
draft version and requested outcome. Then explain **old behavior → proposed
behavior → affected valid cases → failure outcome** in plain business language
and get the user's explicit confirmation in chat before calling a planning
tool. Cover conditions and filters, required values, identity or cardinality,
selection scope, skip/exit/error handling, important state changes and timing.
Resolve empty, unmatched and ambiguous cases from evidence or ask the user;
never invent a fail-fast or default-success rule.

Confirmation applies only to the named action and behavior. A new target,
additional behavior or materially different rule needs a fresh confirmation.
The user's exact rule in the current request counts as confirmation for that
scope; do not ask them to repeat it. Activation, edit-scope authorization,
existing configuration, old notes, tests and assistant-written
`source_text` do not authorize a new rule. Keep unconfirmed behavior out of
the candidate.

After planning, compare the actual business-rule diff with the confirmed scope.
If it adds or changes behavior beyond that scope, stop before preparing a
write, tell the user what changed, and obtain confirmation before replanning.
The approval-window checkbox acknowledges an in-scope candidate; it cannot
retroactively authorize a new rule. Preserve confirmed rules without asking
again when the candidate changes only implementation details and the business
behavior is unchanged.

Choose scenarios that can distinguish the requested behavior from likely errors:
normal and empty inputs, each relevant branch, threshold boundaries, excluded
page modes, and sequential events where retained values or handlers matter.
For each added or narrowed condition, identify which otherwise valid scenarios
it excludes and check that the root-cause repair still applies where required.
Independent cases start fresh; steps inside one case share state.

Prefer the smallest necessary in-place change and preserve existing nodes, branches, call order and unaffected inputs/outputs and child actions. Complete the requested behavior, including necessary related or upstream/downstream adjustments; explain why they are needed. Do not reorganize unrequested parts. Keep requirements and preserved behavior fixed under `scope_policy="strict"`; use current draft identifiers and old-value guards. There is no node-count or change-ratio cap.

Apply [readability](readability.md) within the same candidate: split a touched complex expression at its original evaluation point using native conditions and focused calculations; preserve short-circuiting, loop refresh, lock scope, error exits and outputs. A readability split does not authorize unrelated cleanup. Bind requested native annotations through `review_spec.comment_blocks` and preserve those anchors across revisions. Long collection chains and other structurally complex expressions block the existing candidate gate; adding comments or moving them into another variable does not resolve the finding.

For a shared action's timing change, inspect its relevant direct callers and parent conditions before moving writes. Distinguish moving one field's update from moving the entire call; preserve other side effects and exclude unrelated callers from the edit.
“Run B after A” changes order only. Preserve what happens when A fails; do not add a success gate or an empty-list exception unless that behavior is requested. If the changed input identifies a record, verify which business object it names at the caller. A node-level sample cannot prove that the caller passed that ID.

For post-completion asynchronous execution or an asynchronous final workflow
node, apply the [no-throw rule](readability.md#异步路径禁止编排错误抛出) to the affected
path and its child actions before approval. Fix expectations for synchronous
blocking validation and asynchronous failure feedback separately. Check both
asynchronous configurations when they are in scope, including success and
failure, and preserve shared synchronous callers. Compilation or a local runner
cannot establish that the workflow page receives an asynchronous failure;
without actual task results or failure records, keep runtime acceptance unverified.

For an asynchronous failure-isolation repair, retain the confirmed completion
meaning of the main operation and its auxiliary work separately. A failed item
must not run success cleanup; independently processable work continues only
where that independence is confirmed. A Catch is not a rollback. Preserve
partial-write failures for compensation and do not unconditionally clear their
error records at completion. Reuse confirmed existing error fields rather than
adding fields as an assumed prerequisite. Historical production compensation
uses production read-only evidence and separate DBA/authorized-operator approval;
publishing the repaired action does not complete old stuck requests.

## Planning protocol

Both `plan_canvas_patch` and `plan_reference_repairs` accept an optional
`review_spec`. This schema example assumes a verified existing query with a scalar
status parameter; it does not define any real component's parameter shape:

```json
{
  "schema_version": 1,
  "revision": "request-1",
  "scope_policy": "strict",
  "requirements": [
    {
      "id": "query-status",
      "text": "只修改状态条件，保留输出",
      "source_text": "把此查询状态改为 freeze，其他条件和输出保持不变",
      "targets": [
        {"group_key": "initialize", "node_key": "query", "field_path": "paramsValue/inputParams/status"},
        {"group_key": "initialize", "node_key": "query", "field_path": "paramsValue/outputParams"}
      ]
    }
  ],
  "canvas_assertions": [
    {"id": "status", "requirement_ids": ["query-status"],
     "target": {"group_key": "initialize", "node_key": "query", "element_key": "GetData"},
     "path": "/inputParams/status", "operator": "equals", "value": "freeze"},
    {"id": "output", "requirement_ids": ["query-status"],
     "target": {"group_key": "initialize", "node_key": "query", "element_key": "GetData"},
     "path": "/outputParams", "operator": "unchanged"}
  ],
  "scenarios": {"schema_version": 1, "cases": []}
}
```

Use the actual element key and full native values established from the draft.
The example checks configuration only; it does not claim query execution passed.
Add distinguishing hit/miss, empty and boundary scenarios when conditions,
defaults, timing or ordering change. C# execution remains unverified by the JS runner.

- A requirement target contains `group_key` and optionally `node_key` and
  `field_path`. New plans default to `scope_policy: "strict"`: at least one
  requirement is required, each requirement must have targets, and every real
  change must fall within the declared targets. An extra change becomes failed
  scope evidence and blocks approval. Include genuine required consequences in
  the scope before generation; do not widen scope merely to accept an accident.
- Explicit `scope_policy: "manual_review"` keeps extra changes unverified for
  human judgment. Use it only with explicit user basis in `source_text` or
  `change_source_text`, never as an automatic fallback. Changing policy requires
  a new `revision` and new user basis. It does not bypass compiler or readability
  checks. Old reports without current policy/check evidence remain viewable;
  preparing new approval requires replanning.
- Each case needs an `id`, a nonempty `steps` array, and can have `title`, `requirement_ids`,
  `environment`, and `expect`. A requirement without linked executed cases stays
  unverified. Cases and continuous steps have no count cap; the scenario specification is bounded by 1 MiB and execution time budgets.
- Environment supports `page_mode`, `fields`, `child_fields` and
  `page_context.query_data`. Field fixtures declare `value`, `text` or
  `selected_rows`. `query_data` declares up to 32 named JSON values accessible
  through `inbiz.queryData`. Use distinct strings for `recordId` and
  `masterRecordId` to catch a current-record/parent-record mix-up. IDs also
  accept `null`. Undeclared reads stay unverified.
- Steps are `call_group` (`group_key`, positional JSON array `args`), `set_inputs`
  (`fields`, `child_fields`, `page_mode`, or replacement `page_context.query_data`), `emit_event`
  (`component_id`, `event_name`, positional JSON array `args`, optional `inject_inner_inbiz`),
  or `read_metadata`. Event injection is an explicit runner adapter, not a
  browser event simulation.
- Fixed expectations support `fields`, `metadata`, `metadata_registrations`,
  `last_return`, `last_return_undefined: true`, `call_counts` (API name to count)
  and `call_order` (the exact observed API sequence, such as `group.initialize`
  followed by `target.value.write`). Never submit JavaScript stubs, functions,
  predicates or executable assertion expressions. Integers must be within the
  JS safe range; represent larger business identifiers as strings.
- Omission inherits the preceding plan's specification in this session. A new
  explicit specification needs a new `revision` when changed. Changed or removed
  requirements or existing scenario inputs/steps/expectations need new user
  evidence in `source_text` or `change_source_text`; copying old evidence or only
  adding whitespace does not count. Never remove a failing scenario simply to
  obtain approval.

### Check which records a write can touch

For a new or widened bulk write, give the plan a record it must affect and a
similar record it must leave alone. Take that distinction from the confirmed
business rule, **before** writing the filter. These are small example rows for
the existing review, not database records to fetch or edit.

For example, two records share a group. Retiring A must update A, while B
keeps the same group for synchronization. For the retirement write:

```json
{
  "write_scope_checks": [{
    "id": "retire-a-only",
    "requirement_id": "retire",
    "target": {"group_key": "exit", "node_key": "retire", "element_key": "UpdateData"},
    "affected": [{"id": "A1", "group_id": "G"}],
    "protected": [{"id": "B2", "group_id": "G"}],
    "bindings": {"retiringId": "A1", "oldGroup": "G"}
  }]
}
```

Use actual target keys or declared aliases, input names and native field names.
Use `bindings` for external inputs. The candidate's own assignments determine
local values; a contradictory sample fails, and an unresolved local value is
not replaced with the sample. A fixed native `dictionary` immediately before
its write can supply the assigned fields in the same scope.

For a new physical `DeleteData` or a switch from soft to physical deletion,
confirm that the user wants the matching records removed rather than marked
deleted. Set `delete_mode: "physical"` on that node's scope check and give an
affected and a protected record. The existing approval shows the change of
mode even if the filter did not change. Use `"soft"` to check an expected
logical deletion; neither example rows nor a matching filter authorize a
different mode.

If a write changes an association used for display or synchronization, trace
the relevant reader and supply `expected_after` for the assigned field on the
affected row (for example `{"group_id":"H"}` when only A moves to a history
group). Keep B in the protected sample. Use an existing source or caller when
one is known; do not scan unrelated actions. Inspect the guard, call arguments
and subsequent readers only where they could change which write is needed.

The result in `business_rule_review.changes[].write_scope` checks the actual
native write against the examples. A mismatch or an undecidable critical
scope blocks this candidate. Read its reason and repair that gap; do not retry
unchanged or turn the candidate's filter into the expectation. A passing
example does not establish that a deployed flow reached the node or that the
page displayed the result. Do not add sample rows, a separate planning call,
or a runtime test to an ordinary caption or parameter edit.

### Pass each argument as one item in `args`

Read the target group's actual `inputParams` or the inspected event declaration
before constructing a step. Put one value per declared parameter in `args`, in
declaration order; parameter names do not turn this positional array into an
object. Preserve each value's own JSON shape.

For a callback with one object parameter `payload`, use `args: [payload]`:

```json
{"kind": "call_group", "group_key": "handler", "args": [{"data": []}]}
```

For one array parameter named `data` whose value is `rows`, use `args: [rows]`,
not `args: {data: rows}`. Use `args: [[]]` for an empty array:

```json
{"kind": "call_group", "group_key": "handler", "args": [[{"id": "row-one"}]]}
```

`args: []` means no arguments. The same positional-array rule applies to
`emit_event`. Step validation selects only the
branch named by `kind`, so an invalid `call_group.args` is reported there rather
than as unrelated event or metadata-step errors. Set `expect.last_return` to the
exact expected JSON shape: `[]` and `{"returnValue": []}` are different results.
An isolated return comparison does not establish a real component's SDK wrapper
or return contract; inspect that contract before choosing the expectation.

If input validation rejects `args`, correct only that argument encoding and
retry the original request with its `review_spec`, operations and existing
conversation/session or plan identity retained. Do not cancel or recreate the
workflow, drop scenarios, or change business expectations or return shapes to
pass input validation. An already-checkpointed valid specification can still
be omitted for an operations-only repair as described below.

When repairing operations under unchanged requirements, omit `review_spec`
instead of copying all existing requirements, scenarios and assertions again.
The server still reads the saved checkpoint, verifies revision and scope, and
checks the full candidate. Combine already-confirmed edits in one planning
request; appending is for a genuine later addition, not one tool round per node.

When a latest plan already exists, prefer `revise_canvas_plan` over copying its
operations again. `review_spec_update={revision, requirements?, canvas_assertions?,
critical_checks?, change_source_text?}` upserts complete records by ID; omitted expectations,
scenarios and policy stay fixed. It cannot delete rows or change scenarios;
those changes use a complete new `review_spec`. All existing user-evidence and
revision gates still apply. The response reports `candidate_reused` and
`review_reexecuted` separately: generation reuse never reuses business verdicts
or approval signatures. Failed review must be repaired before approval.

## Review business-rule changes in the approval window

`business_rule_review` is derived from the immutable baseline and actual
candidate, independently of requirement `critical` flags. Read its rows with
`read_plan_review(section="business_rules")`; the summary gives pending
confirmation and blocked counts. Review actual before/after values, targets,
stated source and impact against the rule confirmed in chat. If an expression's
meaning cannot be established, retain it as a human review item rather than
claiming that the tool understands the business rule.

`pending_confirmation` permits opening the existing approval window, not signing
SQL or saving. After confirming the actual diff matches the chat-confirmed
scope, the human uses one checkbox to acknowledge all in-scope business-rule
changes in the frozen single-action or batch window. A short summary names the
affected actions and number of changes; exact before/after values remain
available in the details. Actions added after the batch was opened are outside
that checkbox, and prohibited changes remain blocked. This acknowledgment does
not replace chat confirmation for a new or expanded business rule. Rule consent
is distinct from accepting an
unverified critical gap and from SQL approval. The local signed receipt binds
the exact candidate, rule content and transaction, and is rechecked before SQL
signing and execution. No assistant-supplied confirmation flag can create it.
Changed candidates invalidate prior consent. Known prohibited asynchronous
throws are blocked and cannot be accepted as a risk. Old records remain
viewable, but an unexecuted write plan without current rule-review evidence
must be replanned.

## Flag critical business rules

Set `critical: true` on a requirement when its verification gaps need explicit
human risk acceptance. This does not control whether a business-rule change
requires consent. Link the offline cases that distinguish correct behavior
from a plausible mistake. Use `critical_checks` for expectations that can be
inspected from the native candidate. Each check has `id`, `requirement_id`,
`kind` and a `target` containing exact `group_key`, `node_key` and `element_key`.

- `before` adds a `following` target with the same fields. It checks sibling
  order in one branch of the candidate canvas. Cross-branch and cross-group
  ordering require execution evidence. Native branch/ending markers record the
  previous branch's depth before closing or replacing it; matching depth does
  not make those markers executable siblings. Checks involving such boundaries
  remain unverified rather than certifying same-branch order.
- `control` adds `control: "return"` for native `ExitAction` or
  `control: "continue"` for native `ContinueLoop`. It inspects the generated
  JavaScript statement at the compiler's mapped node.
- `short_circuits` adds both `control` and `following`. It requires native
  generated evidence that reaching a literal `return` or a loop's `continue`
  skips the later sibling on the same path. An unclear block boundary leaves
  the check unverified.
- `branch_result` adds `scenario_id` and boolean `expected_result`. The case
  must be linked to the same requirement. The mapped native `IfCondition` or
  `ElseIfCondition` must be evaluated at least once, and every observation in
  that case must match the expected result. Missing or unverified hits leave
  the check unverified.
- `return_shape` adds `expected_shape` for a generated `ExitAction` literal
  (`boolean`, `string`, `number`, `null` or `undefined`). Dynamic expressions,
  C#, branch reachability and SDK return handling stay unverified here.

A candidate contradiction blocks approval. Each unverified critical case or
check produces a visible gap. The local single or batch approval window requires
a separate acknowledgment for every gap before signing SQL. Receipt signatures
bind the gap, transaction and expiration. Save execution checks all receipts
again. Acknowledging a gap leaves the business result unverified. Changing or
removing an established critical expectation requires a new user basis.

## Check canvas configuration directly

Use optional `canvas_assertions` for fixed, data-only checks of actual native
parameters when they help verify the requested change or preserved behavior.
They are useful for C# queries whose business execution cannot be
verified by the local JS runner, and for preserving filters and outputs when
changing one parameter. Establish the expected values from the user's request
and current draft before generating the patch; never change an assertion just
to make a failed plan pass.

```json
"canvas_assertions": [
  {
    "id": "frozen-status",
    "requirement_ids": ["query-filter"],
    "target": {"group_key": "existing-group", "node_key": "existing-query", "element_key": "GetData"},
    "path": "/inputParams/conditions",
    "operator": "contains",
    "value": {"field": "status", "operator": "eq", "value": "freeze"}
  },
  {
    "id": "keep-output",
    "requirement_ids": ["query-filter"],
    "target": {"group_key": "existing-group", "node_key": "existing-query", "element_key": "GetData"},
    "path": "/outputParams",
    "operator": "unchanged"
  }
]
```

This is a schema example, not a definition of any native query component's
parameter names. Inspect the actual node first. `element_key` must be its current
`elementKey`; use the exact native JSON values, including wrappers and AND/OR
structure. Each linked requirement must match the assertion's group and node,
with overlapping field scope in its `targets`. An `equals` or `unchanged`
assertion may check an entire parent value that includes the targeted field.
Requirement `field_path` uses the existing native path
format such as `paramsValue/inputParams`; assertion `path` is a JSON pointer
relative to `paramsValue`, restricted to `/inputParams` or `/outputParams`.
Escape literal `~` and `/` in pointer tokens as `~0` and `~1`; array indices are
zero-based decimal numbers.

- `equals` requires `value` and compares the entire value with exact JSON types.
- `contains` requires `value` and checks one exact member of an array. It does
  not match partial objects, substrings or predicates. Check an entire filter
  with `equals`, or preserve its surrounding structure with `unchanged`, when
  AND/OR structure matters.
- `unchanged` forbids `value` and compares against the session baseline. A missing
  baseline stays unverified. Missing targets, changed component/code types and
  missing candidate parameter paths fail; missing baseline paths also fail for
  `unchanged`. JSON null is different from an absent path.

Requirements, targets and assertions have no count cap within the overall 2 MiB review specification. A provably missing locator may be corrected to an existing target under the same user requirement and a new revision; existing target expansion still requires user evidence. For new nodes, equals/contains inspect the candidate; unchanged still requires a matching baseline target.
JSON nesting is bounded; non-finite numbers and executable expressions are not
supported. A changed or removed existing assertion, including its requirement
links, needs a new `revision` and new user evidence in `source_text` or
`change_source_text`. Omitted review specifications inherit these assertions.

Reports include `canvas_checks` when this optional specification is present.
Each check shows its target, expected value where applicable, before/after
presence and values, status and reason. The report binds these checks to the
specification, baseline and candidate hashes; planning and approval recompute
against the real canvases. Any failed configuration check blocks approval and
write. Linked requirements receive `configuration_status`,
`configuration_check_ids` and `configuration_reason`. A requirement's
configuration passes only when every declared target has an explicit node and
field path covered by an `equals` or `unchanged` check at that path or a parent
path. Broad group/node targets, partly covered target lists and `contains` checks
alone stay unverified with “关联断言已通过；配置范围尚未完整核对”. Check failures
still fail the configuration regardless of coverage. These fields do not
promote the requirement's execution `status`. “配置已核对” can therefore coexist
with “运行待验证”. Neither result claims a browser or backend run.

## Read results and route the next step

The MCP calls `plan_canvas_patch`, `plan_reference_repairs` and `prepare_write`
default to `response_detail="summary"`. Planning returns
`plan_id`, `review_status`, `review_summary`, `ready_for_approval`, `report_id`,
`report_sha256`, up to five `review_issues`, `additional_issue_count` and
`evidence_tool="read_plan_review"` and `edit_counts`. The change footprint explains
added, removed, modified and moved node/group locations; use it to explain necessary
related changes. Its counts and ratios are informational, not approval gates.

Also inspect `business_rule_review` and its pending confirmation count. A
technical `passed` result does not turn rule consent into confirmed. Pending
consent is collected in the approval window; a `blocked` rule change must be
repaired before approval, not converted into an acknowledgment.

Review each new or narrowed condition against its actual rule source and the
valid scenarios it excludes. Reject an unsupported exception in the operations,
not by rewriting fixed expectations. Confirm that the repair corrects the cause
instead of merely preventing the failing path from running. A passing compiler
or scenario result does not authorize a new business rule.

Do not interpret regenerated source-group counts as business changes. Status values are `passed`, `failed`,
`unverified`. This response projection does not change the complete signed
report, validation or review UI. Request `response_detail="full"` only when the
complete returned report is necessary; it adds the former `review_report`.

Read selected evidence with `read_plan_review(plan_id, section, offset=0,
limit=10, item_id="", conversation_id=...)`. Sections are `summary`,
`requirements`, `changes`, `scenarios`, `canvas_checks`, `critical_checks`,
`critical_gaps`, `business_rules`, `readability`,
`edit_footprint`, `spec`; limits are
1–20 items. MCP defaults to `detail="summary"` and a 16 KiB UTF-8 budget
(`max_output_bytes=16384`, maximum 65536). Select an issue's section and ID
when available; otherwise fix its row offset. Follow `next_offset` only when
another relevant row is needed; do not automatically exhaust report pages.

A summary's `field_path` locates exact evidence within that row. Select it with
`item_id` and `offset=0`, or keep its original row offset when no ID exists; keep
that selection fixed while reading the field. Pass `field_path` and
`value_offset`; `complete=true` returns the exact `value`, while a large field
returns canonical JSON `text` fragments. Keep `report_sha256` and
`value_sha256` unchanged. Offsets count Unicode code points; the budget counts
UTF-8 bytes. For fragments, follow `next_offset` as the next `value_offset`
until `continuation_complete=true`, then parse the collected JSON. Previews and
individual fragments are not complete values.
This handles a single oversized row without opening a window. Request
`detail="full"` for exact rows only when needed; it also respects `max_output_bytes`.
An oversized row returns `complete=false` and a summary-read descriptor; use its
field paths to read only the necessary exact evidence. An omitted row is not
absent evidence. Response projection never changes complete plan or
approval evidence. A standalone `open_plan_review` requires an explicit user
request, including when evidence is large.

`no_changes=true` means the requested state already matches: no new plan or
approval was created. Stop that planning path without `prepare_write`.
`session_released=true` confirms a fresh session with no plan or transaction was
closed. `session_released=false` means existing work remains; do not report the
whole session finished or automatically cancel it.
An existing plan is retained, not replaced or cancelled; inspect the returned
`existing_plan_id` and `existing_plan_status` if present. Do not automatically
prepare that older candidate merely because the latest request made no changes.
Compiler errors expose `error_details` when available. Use the reported operation,
target and reason to repair the specific mismatch; a compiler error is not a
completed blocked business plan and does not create an approval transaction.

- **Failed:** a candidate result contradicts an established expectation. The
  plan exists in blocked state. Use `review_issues` and `read_plan_review` to
  locate the mismatch and correct operations under the same expectations.
  Do not open a preview or approval window for this repair loop.
- **Unverified:** missing expectations, unsupported APIs, unknown SDK behavior,
  unavailable runner or timeout. State the remaining manual check. If a
  required write scope is undecidable, the rule blocks approval; otherwise
  the draft may still go to human review. Never describe it as passed.
- **Passed:** the specified cases passed in the stated model. This establishes
  neither complete branch coverage nor live browser/backend behavior.

When the plan is ready and write gates pass, call `prepare_write` directly.
The formal approval window contains the comparison and evidence; a separate
preview step adds no approval and is omitted from the normal workflow.

The tab shows requirements and source text, before/after differences, affected
locations and side-by-side scenario results. Select a row to inspect details and
locate its canvas node. “受上级条件影响” is static impact, not proof that a branch ran.
On report entry, failures select the first failed configuration, then candidate
scenario, then scope change, in that priority order. Manual tab and scenario
choices remain under the reviewer's control after loading.

## Evidence boundaries

The runner executes the actual baseline and candidate JS independently, using
controlled in-memory APIs. It does not load the real SDK or connect to business
services. Each run is bounded to 2 seconds and the suite to 20 seconds. Unsupported
operations and swallowed unsupported errors cannot become passing evidence.
Metadata's `last_registration_wins` model is an explicit local assumption; SDK
registration/return-wrapper behavior remains unverified.

Runner v2 and v3 can record execution of supported JavaScript statements and IF/ElseIf
conditions from exact native-generated source ranges. Full generation captures
the mapping in memory, strips all markers from saved JS, and independently
regenerates the same mapping. Candidate receipts bind the source, canvas,
compiler and mapping hashes; condition receipts include true/false counts.
Only linked executed cases with matching native node hits can establish that
node's local scenario coverage, including mapped nested action calls. Counts do
not replace fixed business assertions or prove all branches were tested.
Incremental generation, missing/unmapped/skipped nodes, field-path targets and
C# execution remain unverified. Old receipts are not upgraded to node coverage.

The report is bound to requirements, scenarios, runner version, baseline,
candidate and compiler. Replanning invalidates old approval eligibility. Existing
C# compilation and saved-draft checks keep their original meaning;
`browser_verified` and `runtime_verified` remain false for this local runner.
Old records remain viewable, but pending writes without current review evidence
must be regenerated. Restore uses its existing immutable-backup approval path.

For the current runner, a `passed` receipt must contain exactly one complete
assertion for each fixed expectation. Names, expectations, observations, JSON
types and API counts/order are reconciled; missing or contradictory evidence is
rejected. Failed or unverified runs may stop before collecting those assertions.
Receipt consistency does not establish live execution or production acceptance.
