# Canvas patch schema

All operations edit one existing unpublished ActionDesign. Creating a child action group does not create a new design row. The compiler generates group, parameter and node keys; callers never supply new persistent keys or generated JS/C#.

The MCP input schema exposes the supported operation shapes and structured review specification. Copy the native operation template and keep omitted fields omitted; explicit JSON null remains a value. Guarded updates must supply exactly one of `guard_ref` and `expected_old_value`. Input validation rejects malformed shapes before opening editor services; it does not replace baseline, native preflight, compilation or approval checks.

Prefer the smallest necessary change: use a guarded parameter update in place where it completes the request, preserving unaffected nodes, branches and order. Include required related or upstream/downstream changes and explain their necessity; do not tidy unrelated parts. Keep the original request and preserved behavior fixed under the existing strict scope checks. There is no node-count or change-ratio limit. See [business acceptance](business-review.md) and [local readability](readability.md) when a larger batch is necessary.

## Capability discovery

Check `supported_operations` from session entry or the latest readiness evidence before planning extended operations; call `editor_status` only if that evidence is missing. If the requested operation is absent, reload the updated MCP plugin. Do not substitute arbitrary JSON or SQL. Read inspect_component_contract(component_type) for the compiled component's event names and callback input/output declarations. This query does not verify a component instance on a page; establish its current page, ID, type and visible title through readonly page evidence first.

## Internal batch preflight

`plan_canvas_patch` preflights the entire submitted operation batch before native generation or C# compilation; do not add another model tool round trip. It checks later operations as well as the first, simulates sequential existing-parameter changes on a private baseline copy and validates field/path/old-value/array-selector/alias rules. Structural operations whose generated defaults or keys are not yet available make dependent checks pending; `pending_checks` does not certify native validity.

Failures expose bounded `error_details` and any `pending_checks`. Correct shown independent errors and resubmit the complete batch from the immutable session baseline under the same expectations. Follow [batch repair](batch-repair-and-performance.md#repair-a-failed-batch-without-starting-over) for diagnostic fields, focused context reads and retry scope; use [targeting and source](targeting-and-source.md#参数摘要完整值与模板) for templates.

## Group creation

create_action_group fields:

- group_alias: unique identifier for this batch, without @.
- group_title: visible, nonblank single-line title, distinct from existing group titles.
- action_type: js or csharp.
- group_description: optional string.
- input_params / output_params: optional declaration arrays; each declaration has title (a parameter identifier), type, optional description and required. Keys are generated internally. These arrays declare group parameters, not node parameter values.
- event_contract: optional {component_type, event_name}. For a JS callback, derive its input/output declarations from the native event catalog and any source-bound audited payload contract. Incomplete contracts block binding. Do not combine this field with explicit declaration arrays.

Later operations in this batch can use @group_alias for action_group_key or target_action_group_key. Requirements, assertions and scenario group calls can refer to the same aliases. To extend a candidate, pass append_to_plan_id with the latest plan ID; the server combines the original operations and new batch, regenerates and reviews the full candidate from the immutable baseline, then replaces the prior plan. No intermediate draft save is needed. The combined operations must fit 2 MiB; there is no operation count cap. Aliases are batch-local, must be declared first and are never persisted. Existing groups use their exact current keys. Returned diff entries report the generated keys and parameter declarations. Group deletion, arbitrary group metadata replacement and creating a new top-level ActionDesign are not supported.

### 同批调用新建子动作

For native `CallAction`, `input_params.actionName.value` may use a previously declared `@group_alias` in the same complete batch. The adapter resolves its generated key, title, language and native selector link before generation. Node insertions, `replace_params` and guarded `set_parameter` selector updates support this binding. Unknown and forward aliases fail; arbitrary expression strings are never rewritten.

For an aliased call, argument dictionaries may use temporary keys, but every argument record must set `paramName` to its exact declared parameter title. The adapter binds generated parameter keys and orders inputs by declaration order (native calls are positional). Supply every input explicitly for a same-batch target. Use the normal native expression record for an intentional null. Output mappings may select only consumed outputs. Unknown names, duplicate bindings and missing inputs fail. Other record fields retain the verified native ParamInput contract.

For a child that already exists, query `find_edit_nodes(kind="child_call_templates", group_key="<exact caller key>", element_key="CallAction")`. Copy the returned selector and use the returned declaration keys, `paramName` and order. Supply each required input expression and any consumed output destinations through the native ParamInput contract. You may omit trailing optional inputs. An omitted earlier input cannot precede a supplied input.

```json
{
  "operation": "append_node",
  "action_group_key": "existing-main-group",
  "element_key": "CallAction",
  "input_params": {
    "actionName": {"value": "@prepareReport", "label": "准备报告", "actionType": "csharp", "isActionSelect": true},
    "recordInput": {"paramName": "recordId", "paramTypes": "custom", "dataType": "string", "value": "recordId", "code": "recordId", "label": "recordId"}
  },
  "output_params": {}
}
```

This requires an earlier `create_action_group` with alias `prepareReport` and a `recordId` input declaration. Populate the complete child and include caller replacement and original duplicate-block removal in this plan. Do not save first merely to discover generated keys.

### 后端保存前钩子

When `native_capabilities.before_submit_backend.status` is `supported`, the native `AfterSubmit` element registers the backend save callback for the submit request. Use it in a JS group with exactly one `input_params.actionName` and an empty `output_params`. The target is a C# child with no positional input declarations. Set `actionName.value` to its exact key or to `@group_alias` declared earlier in the same batch. `find_edit_nodes` supports `element_key="AfterSubmit"` for existing eligible children. Confirm the actual page entry, frontend signing order and backend invocation stage separately when the business requirement depends on their sequence.

## Repair callback declarations

set_event_callback_contract fields: action_group_key, component_type, event_name. Applies the complete verified event declaration to an existing JS callback. Preserves compatible positional input names and keys; otherwise introduces the audited default names. Does not rewrite expressions. Use only for an in-scope declaration repair, not to force unrelated old metadata into agreement. A preexisting mismatch with unchanged binding identity and complete declarations is reported without blocking; the user decides whether to repair it. Native regeneration and affected-binding checks must succeed.

## Rename an existing child-action input parameter

Use `rename_group_input_parameter` when `supported_operations` advertises it.
This edits one existing JS group's input declaration, including names with
accidental trailing whitespace. It is separate from node `set_parameter` and
does not apply an entire component event contract.

```json
{
  "operation": "rename_group_input_parameter",
  "action_group_key": "verified-group-key",
  "parameter_key": "verified-native-parameter-key",
  "expected_old_name": "rowData ",
  "new_name": "rowData"
}
```

Locate the group through `find_edit_nodes(kind="groups")`; for a group with
nodes, the full `inspect_edit_context(response_detail="full")`
`visible_variables` entries with `source.kind="inputParam"` expose the exact
`source.parameter_key` and `name`. Reuse already verified session evidence;
never invent a parameter key. `expected_old_name` is compared exactly, including
whitespace. The parameter key must select exactly one declaration, and the new
name must be a valid non-reserved native identifier without an input-name
collision. The operation changes only `title`: it preserves the parameter key,
type (including `array`), order, description, required flag, extension fields,
other declarations and every node.

References are not rewritten automatically. An ordinary rename may need explicit
node parameter edits in the same batch; existing syntax, signature and lexical
checks still validate the generated candidate. Include the declaration change
in the authorized requirements with the group's exact key and
`field_path="inputParams"`. Do not silently trim existing declarations, weaken
`callback_signature_mismatch`, change a parameter's type, or request a platform
edit when this supported operation can perform the authorized repair. Continue
through the same compilation, review and human approval workflow.
Group declaration fields are not covered by node-only `canvas_assertions`;
retain their unverified configuration status and inspect the before/after group
parameters in the formal review rather than claiming automatic field validation.

## Nodes

- append_node: action_group_key, element_key, input_params, output_params. Adds native generated nodes at the end of the group, including an empty group, without an anchor. Paired blocks are generated and validated by the native compiler.
- insert_in_block: action_group_key, target_node_key, element_key, input_params, output_params. Appends native generated nodes inside the selected opening node's branch, immediately before its next same-level sibling branch or matching end. Targets include block openers and their native Catch, Finally, Else and ElseIfCondition branches. Ordinary nodes, terminal ends and branches without a matching owner are rejected. Nested blocks keep their own ends; selecting Try never inserts into Catch, and selecting Catch never inserts into Finally.
- insert_before / insert_after: action_group_key, anchor_node_key, element_key, input_params, output_params.
- replace_params: action_group_key, target_node_key, input_params, output_params.
- set_parameter: action_group_key, target_node_key, expected_element_key, path, expected_old_value, value.
- replace_block: action_group_key, target_node_key, element_key, input_params, output_params.
- delete_block: action_group_key, target_node_key.
- move_block: action_group_key, target_node_key, anchor_node_key, position (before or after).

Node input_params and output_params remain the actual element's parameter dictionaries. Inspect the registry and its real parameter editor; nested table fields are not interchangeable with plain ParamInput records. A block operation addresses its complete levelMarker/endMarker range. Anchors and targets must exist in the selected group. New node keys, depth, raw title/description, generated code, SQL and relation data are forbidden.

Keep native captions showing actual variable names and values. For new custom ParamInput values, `label`, `value` and `code` contain the same actual identifier, literal or expression; do not hide them behind Chinese explanations. Native selector records retain their own labels, identities and link metadata. Prefer equivalent native conditions, calls and assignments; use named variables for necessary pure computations at the original evaluation point. Use single-line native `CustomExt` notes only as a supplement. Follow [readability.md](readability.md); do not override node metadata or add a compilation pass.

### Referencing newly generated nodes in one batch

When `supported_operations` advertises `insert_in_block`, `append_node`, `insert_before`, `insert_after` and `insert_in_block` also accept optional `node_alias`. Use a unique batch-local identifier without `@` (letters/underscores followed by letters, digits or underscores). It names the **first native generated node**, which is the opening node for a paired block. It never supplies or changes a persistent node key.

These four insertion operations also accept `generated_node_aliases`, a map from native `elementKey` to a batch-local alias. For a new Try, use `{"Catch":"caught","Finally":"cleanup","EndTry":"endGuard"}` to address its automatically generated branches and end in the same candidate. Each selected element must occur exactly once in that insertion's native output. Unknown or ambiguous elements and duplicate aliases, including a collision with `node_alias`, are rejected. An end-node alias can be an insertion anchor, but cannot be the target of `insert_in_block`.

Later operations in the same batch may use `@node_alias` in `target_node_key` or `anchor_node_key`. Node and group aliases have separate namespaces. References must be declared earlier, remain in the same action group and still identify one current node; unknown, forward, deleted/replaced and cross-group references are rejected. Aliases appear in operation diffs but are not persisted in the canvas and cannot be reused in another planning call.

For example, this JS group batch creates a Try and logs its exception inside Catch:

```json
[
  {
    "operation": "append_node",
    "action_group_key": "main",
    "element_key": "Try",
    "node_alias": "guard",
    "generated_node_aliases": {"Catch": "caught"}
  },
  {
    "operation": "insert_in_block",
    "action_group_key": "main",
    "target_node_key": "@caught",
    "element_key": "OutputLog",
    "input_params": {
      "params": [{"name": {
        "paramTypes": "localVariable",
        "value": "localVariable-exception",
        "code": "exception",
        "label": "exception",
        "dataType": "object"
      }}]
    }
  }
]
```

Use the same insertion target for an error-recording `UpdateData` or `CallAction`, with its verified native parameters. To rename the generated Catch variable in this batch, apply `set_parameter` to `@caught` at `/outputParams/exception`, supplying the complete native old/new records. A new branch has no baseline `guard_ref`; use its exact generated old value. The corresponding requirement and assertion targets can also use `@caught`. This keeps the Try body, failure recording and Finally in one complete plan without saving an empty block to discover keys.

To build an IF with two filters in one plan, create the native `IfCondition` with `node_alias: "skillOnly"`, then issue two `insert_in_block` operations with `target_node_key: "@skillOnly"` and the exact verified `DataFilter` parameters. Both filters remain between IF and End IF in operation order. `append_node` alone still appends at group end, outside a block that already has its end node. For an existing block, pass its verified opening-node key directly. Do not save a placeholder IF merely to discover its keys; every plan starts from the immutable session baseline.

`replace_params` replaces the node's **complete** input and output parameter dictionaries; it does not merge a partial update. Omitting a section produces an empty dictionary, and omitted fields are not preserved. Read the exact target's current `paramsValue`, copy both dictionaries, and change only the requested leaves before submitting them. Keep unrelated filters, AND/OR structure, output mappings, and native parameter records intact. For example, when adding a query filter, submit all original filters plus the new filter and the unchanged output dictionary; do not submit only the new filter. Inspect the returned field diff for unintended deletions before requesting approval.

## Guarded parameter updates

Prefer `set_parameter` when changing an existing parameter. It copies the target's current input/output dictionaries, changes exactly the requested value, and uses the native `replace_params` generator. Unrelated parameters and outputs need not be repeated in the operation. This leaves the complete-replacement behavior of `replace_params` unchanged.

Required fields:

- `action_group_key`, `target_node_key`: exact current group and existing node keys (group aliases remain batch-local).
- `expected_element_key`: the target's exact native element type; a mismatch or ambiguous target blocks compilation.
- `path`: JSON pointer relative to `paramsValue`, starting with `/inputParams/` or `/outputParams/`. Every selected dictionary key must already exist. Escape `~` as `~0` and `/` as `~1`. Roots, complete input/output dictionaries, canvas metadata, malformed pointers and `__proto__`, `constructor`, or `prototype` keys are forbidden.
- `expected_old_value`: the complete current value at that path, including its exact JSON type and contents. The native operation requires it even when the value is `null`; alternatively the service wrapper accepts the signed `guard_ref` described below. A stale value blocks the operation.
- `value`: the replacement JSON value. Existing records keep all their dictionary keys; replacing a scalar with a container, removing record fields, or introducing dictionary keys is unsupported. Expressions stay native parameter values; callers cannot supply generated source artifacts.

For `set_parameter` and `set_array_item`, the service wrapper accepts exactly one of `guard_ref` or `expected_old_value`. Copy a `guard_ref` unchanged from the matching summary template or `read_edit_value`; it binds the immutable baseline and exact operation identity, including a native row selector. The service verifies its signature and binding and expands the complete old value **before** the existing strict native operation contract. The compiler and saved approval evidence receive ordinary complete operations, never references. This adds no approval or bypass. Tokens cannot guard an intermediate value created earlier in the same batch; supply that complete intermediate `expected_old_value` instead. See [targeting-and-source.md](targeting-and-source.md#参数摘要完整值与模板) for bounded exact reads and character offsets.

Array indexes are unsupported in this operation. To add/remove/update a filter row, submit the **complete existing array parameter** as `expected_old_value` and its complete replacement as `value`. Include all unchanged rows and the intended native AND/OR structure. Other input parameters and the output dictionary remain preserved. A record inside an array cannot be addressed through its numeric position.

For known `SetVariable` (`inputParams.variableValue`, `outputParams.variableName`) and `SetVariableValue` (`inputParams.attributeValue`) ParamInput fields, submit the whole existing record, including synchronized `value` and `code` for `paramTypes: "custom"`. Changing only one member is blocked; the adapter never guesses how to synchronize arbitrary components. Updating an expression may still require updating its display metadata intentionally in that record.

Each operation checks the current value **after previous operations in the batch**. A second update of the same path must therefore expect the first update's result. The service's existing complete-draft fingerprint separately guards against concurrent draft changes. Native regeneration must preserve the complete projected parameters; an omitted empty unused dictionary is equivalent to an empty dictionary. Any other native normalization that changes an unrelated parameter blocks this operation. Inspect the real native contract and use an explicit complete replacement when coordinated changes are required. Static parameter checks and compilation do not establish runtime behavior; preserve the normal business review and human approval gates.

~~~json
{
  "operation": "set_parameter",
  "action_group_key": "<verified-group-key>",
  "target_node_key": "<verified-node-key>",
  "expected_element_key": "<verified-element-type>",
  "path": "/inputParams/status",
  "expected_old_value": "active",
  "value": "freeze"
}
~~~

The example applies only if the real element has that exact existing scalar parameter. Read its current record and native contract; do not infer parameter shapes from this example.

For an existing `SetVariable` expression, update the complete native record:

~~~json
{
  "operation": "set_parameter",
  "action_group_key": "<verified-group-key>",
  "target_node_key": "<verified-node-key>",
  "expected_element_key": "SetVariable",
  "path": "/inputParams/variableValue",
  "expected_old_value": {"paramTypes": "custom", "value": "1", "code": "1", "label": "value", "dataType": "number"},
  "value": {"paramTypes": "custom", "value": "2", "code": "2", "label": "value", "dataType": "number"}
}
~~~

Use the actual record's complete keys and values. For an array-valued filter parameter, select that array's path, use the entire current array as `expected_old_value`, and supply all retained rows plus the new row as `value`; do not select a numeric array index. Add fixed configuration assertions for the intended filter structure and unchanged output as described in [business-review.md](business-review.md).

### Existing array rows with native identities

Use `set_array_item` only when `supported_operations` advertises it and the
actual array contains a unique native `id` or `key`. It uses the same target,
element and path checks as `set_parameter`; `path` selects the existing array,
not a numeric position. Supply `item_key: {"field": "id", "value": "<native-row-id>"}`
or `field: "key"`. The identity value must be a nonblank string or safe integer
that matches exactly one existing row. Never invent a row identity.

`expected_old_value` and `value` are the **complete old and replacement row**.
Preserve all existing row fields and every native `id`/`key`; changing identity,
missing or duplicate matches, and stale old values block the operation. Other
array rows and parameters remain intact. This changes an existing identified
row; adding/removing rows still requires an explicit complete-array update.
Native generation and complete projected-parameter checks remain mandatory.

When planning returns `no_changes=true`, no new plan or approval was created;
report that the requested parameter already matches and do not prepare a write.
Any older plan and its expectations remain intact. This response does not cancel
it or authorize submitting it to approval as the result of this no-change request.

## Component event binding

bind_component_event fields:

- action_group_key: JS group where the binding executes, usually a verified initialization path.
- component_id, component_type: exact current page component identity; optional component_title for its visible label.
- event_name: an event from inspect_component_contract.
- target_action_group_key: a different JS group whose ordered input arity/types and output names/types match the event signature (input parameter names may differ when consistently declared and referenced); accepts @group_alias.
- Optional target_node_key: replace an existing ComponentEvent node in the source group while preserving its key and execution scope.
- For insertion, optionally anchor_node_key plus position (before or after). Without an anchor, append at group end; position may be omitted or append.

The adapter generates the native ComponentEvent node, ParamInput component selection and ActionSelect link. Unknown events, mismatched callback parameters, C# event bindings, self targets and duplicate bindings block the plan. To modify an existing binding, identify its exact target_node_key. Replacement cannot also specify insertion positioning. Native JS/C# generation, structural validation, approval and save verification are retained.

This operation writes an executable binding node in ActionDesign. It does not edit the page designer's own event/action property panel. The initialization path must actually execute before the event occurs; static compilation cannot prove page lifecycle execution or that a component ID exists in the deployed page.

## Example: create a click callback and bind it

First verify the page button ID and query its native event signature. Then plan one batch:

~~~json
[
  {
    "operation": "create_action_group",
    "group_alias": "submitClick",
    "group_title": "提交按钮点击",
    "action_type": "js",
    "event_contract": {"component_type": "EformButton", "event_name": "click"}
  },
  {
    "operation": "append_node",
    "action_group_key": "@submitClick",
    "element_key": "OutputLog",
    "input_params": {"params": [{"name": {"paramTypes": "custom", "value": "clicked", "code": "clicked", "label": "按钮点击"}}]},
    "output_params": {}
  },
  {
    "operation": "bind_component_event",
    "action_group_key": "main",
    "component_id": "<verified-button-id>",
    "component_type": "EformButton",
    "component_title": "提交按钮",
    "event_name": "click",
    "target_action_group_key": "@submitClick"
  }
]
~~~

The component ID and initialization group in this example must be replaced with verified current evidence. Review the generated group parameters, binding component/event/target and lifecycle location before approving the draft save. Publication and real page verification remain separate.
