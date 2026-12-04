# Change notes

## 2026-12-04 — Make scenario argument shape explicit

`0.1.80` exposes descriptions and examples for `call_group.args` and
`emit_event.args` in the MCP schema. Both remain positional JSON arrays: follow
the actual group inputs or event declaration order, keeping one value per
parameter. One array argument is `[rows]`; one object argument is `[payload]`.
Named dictionaries are not converted into positional arguments. An input-shape
error is repaired within the existing request and workflow, preserving its
business expectations. See [Scenario arguments](business-review.md#pass-each-argument-as-one-item-in-args).

## 2026-12-04 — Roll back the last verified Write draft save

`rollback_last_write` accepts an exact business action code or RefId and finds
its latest verified Write save in the current environment. A finished non-queue
save can be adopted from another dialogue after lock and owner-revision checks;
the user no longer needs to find a session or backup ID. The immutable backup
must be intact, and the current draft and complete relations must still match
the saved receipt.

The existing standalone approval application offers one human
**“确认并回滚草稿”** action for that exact rollback. Every SQL retains its own HMAC,
single-row CAS, account checks and post-commit verification/release. Repeated
calls return the existing rollback state. Ordinary editing and explicit-backup
restoration keep their existing approval steps. Only the draft is restored;
manual publication is needed to change runtime. See
[Last-save draft rollback](session-workflows.md#last-save-draft-rollback).

## 2026-12-03 — Trace business conditions to their rule source

Planning and result review now distinguish configuration edit scope from
business applicability. Exact targets and old-value guards bound the edit;
additional IFs, filters, early exits and page/object/type exceptions require
an explicit user requirement, a confirmed business rule, or an inspected
baseline rule that must be preserved. A different page or a precaution alone
does not justify excluding a valid scenario, and assistant-written `source_text`
does not supply authorization.

Unsupported conditions stay out of the candidate. Review each added or narrowed
condition's excluded valid scenarios and whether the root-cause repair remains
effective. Existing baseline conditions and supported user-required restrictions
retain their meaning. Ask only about missing critical rules that change the
current edit, continue independent proven repairs, and retain explicit review
of unverified evidence. This revision updates skill guidance; the installed
static-check fix and its validation are recorded separately below.

## 2026-12-03 — Accuracy and precision before efficiency

The skill's first requirement is accurate results and precise identification of
the target, branch, values and evidence. Efficiency is secondary: fewer calls,
smaller responses and preparation reuse must preserve factual meaning, complete
relevant evidence and mandatory checks. An evidence gap remains `unverified`;
it must not become a passing result or a weaker acceptance rule.
Optimization must preserve fixed expectations, complete old-value checks,
compilation and approval bindings. Unverified items continue through the
existing explicit gap-review path.

### Corrected false passes in order checks

The `before` check introduced on 2026-12-01 treated equal `depth` plus increasing
canvas position as proof of same-branch order. The native editor records a
node's depth before processing `endMarker`, so a statement in one branch and
the following ElseIf or ending marker can have the same depth without being
executable siblings.

The check now recognizes the eight native branch/ending markers and actual
depth pop/replace transitions. Order checks involving those boundaries remain
`unverified` and produce a configuration evidence gap. Normal same-branch
statement order still passes, and reversed order still fails. Cross-branch
order needs execution evidence. See [Critical business rules](business-review.md#flag-critical-business-rules)
for the check and approval behavior.

### Verified delivery

The fix was installed and enabled as
`0.1.78+codex.local-20261203-accuracy`. Fresh processes from that installed
package passed `initialize`, `ping` and `tools/list` for the 31-tool action
service and 15-tool form service. Four boundary regressions loaded the installed
`critical_review.py` and passed, including the complete business-review case
that retains the evidence gap. These checks establish the corrected static
order verdict; actual business execution is verified in its own runtime.
