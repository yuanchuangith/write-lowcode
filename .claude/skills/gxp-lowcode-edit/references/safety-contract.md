# Safety contract

Open the local Qt approval window directly once the requested plan passes its
write-readiness checks. Do not require a separate chat confirmation to open it.
Skip standalone plan previews, including when diagnosing a failed plan; use the
returned issues and read-only evidence queries. `open_plan_review` is optional
and requires an explicit user request for that separate window.
Opening, previewing, navigating or reopening never approves or executes SQL.
Ordinary edits retain actual-SQL human approval and a separate final execution
confirmation in the app. The dedicated last-save draft rollback uses one human
total confirmation as described below.
Clicking an individual approval button is the human approval itself and does not
open a second confirmation. Physical double-clicks cannot approve the next SQL.
Shared-account information is included in the single final save confirmation.

For one draft, combine all confirmed canvas operations into one plan, one
`prepare_write` call and one approval transaction/window. The complete canvas,
JS and C# update the same draft row in one UPDATE, approved once regardless of
component count. For example, changing 10 components with no relation changes
produces one main-row SQL approval. Actual extra SQL for added/changed/removed
relation rows is reviewed separately in that window: SQL plus bound parameters
and target row identify the item, not the SQL template alone. Never split
approvals by canvas operation or automatically approve every SQL as a batch.
An explicit human batch review may approve selected actions together after
displaying their complete SQL, bound parameters and target rows. It signs each
exact statement separately and excludes actions arriving after selection.
The final save confirmation executes the already-approved transaction; it does
not approve those SQL statements again.

`rollback_last_write` is a separate, user-requested rollback entry. It identifies
the latest verified non-queue Write save by exact business action code or RefId
in the current environment, verifies the immutable backup and requires the
current draft plus complete relations to match its saved receipt. Only a
finished source save is eligible; automatic cross-dialogue adoption checks idle
window/executor locks and owner revision. The standalone rollback window shows
the exact restore target, SQL and parameters. Its human **“确认并回滚草稿”** action
approves and executes that bound transaction once, issuing a separate HMAC for
each statement. Single-row CAS, account/grant checks, atomic execution and
post-commit verification/release remain mandatory. Repeated tool calls return
the existing rollback state, never another approval or replay. This exception
does not change ordinary edits or the explicit-backup `prepare_restore` path.

The local approval application defaults to a read-only component preview derived
from the session baseline and signed desired canvas. Clicking expands a component;
the configuration detail window compares input/output parameters before and after
and highlights changed fields. Display titles are accepted only from the bridge
and registry hashes bound to the approval; unavailable metadata falls back to actual
parameter keys and complete values. Preview interaction never edits parameters,
approves statements, or writes a draft. The code-comparison tab compares complete
saved draft JS/C# from the session baseline with the signed candidate code, aligns
insertions/deletions and highlights differences. It compares the whole action, not
an inferred per-node source map; node expressions remain in the component details.
Copy buttons retain the exact original code, including line endings. Full SQL and
raw nodes remain available.

- Each dialogue uses its own registered `conversation_id` and, without an explicit
  `create_edit_queue`, owns at most one existing active draft. An explicit queue
  may contain multiple existing drafts owned by that dialogue, each with its own
  backup, plan, approvals and transaction. Every action is saved independently;
  a later failure cannot roll back an earlier save or inherit its approvals.
  Different dialogues may edit different drafts concurrently; the same design
  primary key or RefId remains exclusive. Every tool checks the owner, and local
  mutations also check ownership and revision atomically.
- Each approval transaction has one OS window lock held for the window's lifetime.
  Different transactions may open simultaneously. Handoff uses the shared
  `session_marker` (session ID) and a new dialogue's own marker after the original
  approval window closes and execution is idle. It preserves the flow, changes
  ownership and increments its revision. Old dialogue requests and handling windows
  lose access. Lock order is window, executor, then SQLite; the transaction pointer
  is checked in the same atomic transfer. Legacy omitted markers mean legacy
  ownership only. Status never returns another dialogue's draft payload.
- Static variable/action reference diagnostics are advisory and remain visible in `validation.warnings`. Ordinary edits do not require repairing existing bindings when structural validation and native code generation succeed. Dedicated reference repair sessions still back up originals before scanning structured variable bindings. Only reported variable references are neutralized in a non-executable inspection projection; structural failures still block entry. Automatic matches require exact names/expressions, compatible types, a unique source and the native ParamInput visibility rules. Ambiguities require explicit candidate choices; custom expressions, property selections and unmapped references are never guessed. Explicitly requested repairs must resolve and the full candidate must be regenerated and twice structurally validated by the real frontend compiler before any plan exists. The original backup, resolved binding provenance, candidate hashes and ordinary per-statement human approval remain mandatory.
- When an old session blocks entry, a local window lets the user keep it or safely abort it. Closing the window retains it. No new session begins automatically. Manual abort atomically cancels unexecuted approval transactions and ready plans and releases the session without deleting its backups or history. Execution must atomically claim a pending transaction before any artifact or database write; cancellation and execution therefore cannot both win. Confirmed no-write failures and confirmed rollbacks release the session automatically while retaining consumed approvals, backups and audit records. Legacy failures with exact pre-write concurrency/grant rejection messages may also be safely aborted. Failed COMMIT acknowledgement is uncertain even if a subsequent rollback succeeds; executing, uncertain, saved or restore sessions cannot be aborted.
- The published version, publish flag, design ID, RefId, version, creator fields, and unrelated business tables are immutable.
- Database DDL is never executed by this plugin.
- Dedicated least-privilege database accounts remain the preferred mode. `shared_restricted` may reuse an application account after explicit local confirmation and pinning the canonical `SHOW GRANTS` SHA-256 fingerprint. `shared_unrestricted` is an explicit high-risk override for a privileged shared account and requires a stronger local confirmation phrase.
- `shared_restricted` rejects global non-USAGE and server-administration grants. `shared_unrestricted` permits them but does not treat the account as least privilege. Both modes recheck the pinned fingerprint immediately before each write and bind the account mode, privilege override, and fingerprint into the approved transaction hash.
- Fixed SQL templates, parameter counts, design ownership, one-row expectations, and the absence of a generic SQL tool are the enforcement boundary for shared accounts. They do not reduce that account's permissions in Navicat, application code, or any client outside this plugin.
- The MCP server creates plans but has no tool that directly executes a write transaction.
- Chat cancellation is limited to a specifically inspected, unexecuted edit flow after the user's explicit agreement. The cancellation fingerprint, ownership and current local records are checked atomically against execution, and the actual confirmation reply is retained in the audit. It cancels pending review and releases local occupancy without business SQL; it never approves a save or closes saved, restore or uncertain results. The manual handling window remains available.
- Ordinary edits require explicit human approval of every exact statement, individually or through the selected-action batch review, and a separate final execution confirmation. The dedicated last-save rollback uses its single human total confirmation while still signing each exact SQL separately. Batch execution saves actions sequentially as independent transactions and stops on failure or an unverified/unreleased result.
- Each SQL approval item contains exactly one statement targeting exactly one row. Multiple field/component changes to the same draft row stay together in its single UPDATE. Writes to different actual rows require separate statements with nonempty IDs, including when their SQL templates match; stacked SQL, batch VALUES, OR/IN/range guards, duplicate targets, and empty/list IDs are blocked by the independent single-row checker.
- Before the first database write, the executor verifies a full single-column unique index on each target table's id, locks and checks every target, verifies relation ownership, and rejects zero/multiple existing matches or an already-existing insert ID. Every affected-row count must remain exactly one; all statements retain one atomic transaction.
- The approval window defaults to a plain-language canvas location and before/after summary. Complete SQL, complete parameters and raw node evidence remain separate review tabs; an unsafe statement is blocked with a visible error before approval or execution.
- All approvals bind the statement hash, parameters, design ID, old/new content hashes, expiry, transaction ID, blocking compiler evidence, candidate C# compilation evidence, and complete transaction metadata hash.
- Approval tokens are consumed when execution is first attempted; a failed or interrupted attempt requires a newly generated transaction and new per-statement approvals.
- All approvals are collected before the database transaction starts.
- The transaction locks the draft by primary key, rechecks draft state and optimistic-lock values, then locks and compares the complete relation snapshot with the signed pre-write relation hash before any business update. Concurrent relation changes block the save even when the design row is unchanged. It rolls back unless all row counts match.
- Full design payloads remain on the local machine. MCP responses expose bounded semantic diffs and hashes.
- Backup files have per-file SHA-256 values and a Credential Manager backed HMAC manifest; altered files or manifests cannot be restored.
- Compiler metadata binds the actual frontend input paths, version, ActionDesign source rules, stable registry, bridge and adapter bytes. Relevant input drift invalidates the plan; unrelated Git/documentation changes do not. Native output from the same compiler call is reused only with its exact in-memory fingerprint.
- Invalid candidate JSON, `validation.valid != true`, revalidation mismatch, missing compiler fields, missing relation data, missing code fields, or blank code for an action type are hard stops before a plan or approval transaction exists.
- No backend source, backend editor endpoint, Redis key, DLL, PDB, or server filesystem is modified by this plugin.
- Nonblank candidate C# must compile against read-only local references before creating a plan. Approval reuses that successful result when code/reference bytes match; changed references require a fresh build. Unavailable checks, compilation failure, timeout and reference drift block the candidate, including old approval artifacts lacking successful C# evidence. Development references prove only local compatibility; a deployment snapshot must match the actual target environment. Neither compilation nor draft write readiness proves production behavior. Restore retains its separately approved original-snapshot semantics.
- The candidate C# hash and any available runtime-reference manifest are bound into the approval transaction. The candidate C# hash must match the exact `csharp_code` being saved; runtime evidence is not revalidated as a write gate.
- Database verification proves only the unpublished draft and relation rows. It never proves server-side DLL generation, cache invalidation, publication, or runtime execution.
- After an acknowledged commit, the human-initiated save worker re-reads and
  locks the committed draft and relations in one transaction, checks the exact
  approved hashes, then atomically stores a verification receipt and finishes
  the owned local session under the executor lock. A mismatch, failed read,
  uncertain commit or failed local completion retains the recovery workflow;
  none authorizes release or another write. The receipt proves the saved
  snapshot at completion, not current content after later platform changes.
- The existing manual publication path remains outside the plugin and happens after the database draft save. It is responsible for generating the dynamic DLL and its normal cache handling; the existing runtime may also lazily compile C# on first use.
- Restore uses the existing writer and saved-draft verification path. The explicit-backup entry retains ordinary approvals; the dedicated last-save rollback uses the human total confirmation above. Neither changes the published runtime copy or invokes platform save/publication; a restored draft needs manual publication to affect runtime.
- Execution holds an OS lock that is released on process exit. Recovery acquires
  the same lock, waits for the design row lock to settle, and compares design and
  relations in one transaction without executing business updates. Candidate
  matches become verified; signed original matches release failed execution.
  Differences can be archived only through an explicit human keep-current-data
  choice. Old executing records without the lock protocol are not assumed dead.
- Cancelling an unexecuted restore or recording a confirmed restore failure
  returns to the previous saved transaction. Approval reopening never approves
  or executes statements. Missing/corrupt unexecuted artifacts can still be
  cancelled under the same atomic claim/cancel rules.
- No publish tool or generic write_sql tool may be added.
- When verification itself is unavailable, the human session window offers a
  separate keep-current-data and release-local-flow choice. This reads no business
  database and requires no valid approval file or baseline payload. It checks owner
  and revision, acquires all relevant window locks before executor locks, checks
  legacy approval processes, and atomically validates the confirmation snapshot.
  It archives prior states, retains backups and history, closes unverified flow
  records and invalidates ready/frozen plans. It cannot approve, retry, restore or
  assert verified success. The MCP exposes only the handling window, never a direct
  closure tool. Old `executing` records can transfer only after the same idle checks.
- A missing artifact directory can be recreated for OS lock files; a damaged
  baseline is not parsed when opening the handling window or archiving local state.
  Cancelling/failing a restore from `saved_state_pending` preserves the original
  pending save and its recovery path.
