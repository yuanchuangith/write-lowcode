# Change notes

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
