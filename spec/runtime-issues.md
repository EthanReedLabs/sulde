# Runtime issues: observation, delivery and outcome

This extends existing LIFE facts and the engineering query/record entry. It has
no execution authority. User pause/cancel and native permissions remain binding.
It needs neither a Guardian contract nor an installed knowledge corpus or graph.

## Facts and ownership

`task_issues.py` uses the existing LIFE `life/problems/ledger.sqlite3` tables:
processed source events, problem projections and history. The task issue domain
is explicit and preserves legacy Hook-failure consumers. No second issue database
or task approval ledger exists. Repeated requests replay only the same content;
changed content under a request ID is a conflict, not a replacement fact.
Occurrences remain independently unresolved; an optional subject digest groups a
family but never lets assessment of its latest member hide earlier open failures.

An occurrence describes execution failure, an outcome invariant violation,
verification coverage gap, or observation failure. Those categories are not root
cause diagnoses. Old defect, introduced regression and newly observed unknown
origin require their own comparison evidence. An exit code is an execution fact;
it cannot establish configuration continuity or business correctness.

Store bounded redacted descriptions, opaque identity, source versions and evidence
references. Do not store raw prompts, whole commands/results, secrets or configuration
values. Queries are read-only, bounded, and create no files or locks. An empty new
installation is unobserved, not independently proved healthy. Storage failure is
visible and cannot change the business result or replay an action.

## Recipient and transport

`make_target` derives opaque keys from the adapter, workspace, session/caller and,
when present, an explicit task/version pair and run. Same directory or title is
never a task continuation. Missing identity is not a shared default recipient.
Agent-provided identifiers remain declarations; they do not authenticate a host.

The current native Hook may show its own failure immediately. Pending automatic
replay requires an explicit, matching task/version binding. Session-only observations
are durable but do not automatically enter a later task. A missing target can be
recorded as unbound and displayed at its original call boundary, never broadcast.

Hooks use only `additionalContext`. A successful write to an output stream means
transport acceptance at that named boundary, not reading or adoption. In particular,
`runtime_stdout` is the inner runtime stream, not proof an outer host adapter
forwarded it. Broken output/input, interruption,
or an unavailable host channel must retain failed/unknown delivery. Managed CLI
may deliver at its existing input boundary; a closed stdin is not reopened.
Other compatible hosts can pull through CLI/MCP. Neither protocol support nor a
registered adapter proves unsolicited mid-run messaging. No TTY automation, new
terminal, hidden host fallback, business retry or shared approval card is added.

## Public entry

The existing `engineering_entry.py` CLI and MCP `engineering_query` /
`engineering_record` tools share the core:

- query `issues`: explicit `target`, optional bounded `limit`, `open_only`, and
  target/filter-bound `cursor`; current evidence is checked before open-item
  selection. `effective` exposes stale assessments as unresolved without rewriting
  their source fact. Live pages are not an atomic snapshot; later pages retain
  partial overall coverage even when `page_coverage` is complete;
- record `issue`: target (or unbound), request, occurrence kind/invariant/summary,
  source version and optional evidence references;
- record `issue-delivery`: exact issue/target/request and transport state, with
  optional `boundary_key` binding a durable per-occurrence receipt. Notification
  selection uses this boundary before applying its limit; accepted or unknown
  delivery does not repeatedly reappear at the same boundary. This filtered view
  cannot establish whole-task completeness;
- record `issue-disposition`: exact latest occurrence, stated handling and optional
  current outcome evidence;
- query `closeout` with exclusive `issues: {target: ...}`: no D03 enrollment.

The home comes from existing Sulde configuration, not an arbitrary RPC-supplied
directory. CLI root/native filesystem permissions and MCP configured project
boundaries still apply. Agents obtain references themselves, not from user-copy
forms. Existing requirement/goal closeout retains its declared evidence scope;
issue-only closeout does not infer that an entire task is complete.

## Disposition and verification

Keep transport and issue assessment separate. Accepted delivery cannot mark a
problem processed or repaired. Agent-reported processing stays unresolved until
an explicit review. Current source-bound evidence can support `agent_assessed`,
not independently verified semantics or human acceptance. Hash validation proves
referenced content identity only. Contradicted/unverified results remain visible.
Independent behavior probes are reported separately with their exact scope.

The read-only `life-health.py --status` assessment also exposes each task issue's
original target, occurrence, provenance, delivery and reported disposition. Its
`identity_scope` distinguishes task, session-only and unbound records; missing
task/version/run keys remain missing. This global view does not select a workspace
or reread referenced outcome files. `reference_validity` therefore remains
`unverified`, with an explicit no-disposition, missing-reference or workspace-readback
reason. Use the existing scoped `query issues` entry for current/stale/unavailable
reference checks. A recorded closed state is historical until that readback; neither
view creates independent verification or overall task completion.

Expected nonzero results, confirmed execution failures and inconclusive findings
can be explained through existing disposition summaries and evidence references.
They are not inferred from exit codes or output keywords. A comparator's documented
difference exit does not exempt a failing Hook bridge, even when its business tool
succeeded. Classification, reported handling and independently observed outcomes
remain separate facts; no new classification schema or write operation is required.

An outcome assessment binds the latest occurrence. It cannot settle a later
recurrence, another task, or changed inputs. Success without an issue-specific
assessment cannot remove a historical failure. No notification, error or pending
review blocks ordinary work. The Agent continues authorized repair, explains a
reasoned non-adoption, or obtains native human confirmation for genuinely new risk.

## Initial concrete producer and validation

Codex update must preserve existing user plugin settings through registry changes.
The installer owns semantic configuration snapshots and postconditions; shared
issue reporting records a failed invariant after reading actual state. Recovery
must not restore an entire old config over concurrent user edits. An observed
postcondition failure changes the installer's own result, not other tasks' authority.

Acceptance order: valid normal pair, boundary fault injections, real local entries,
affected regressions, integrated release checks. Required negatives include
exit-zero configuration loss, concurrent edits, wrong recipient/version, duplicate
requests, stale resolution, partial record/send, unavailable storage, and successful
transport without handling. Actual host/model adoption is a separate evidence
layer; deterministic fake-provider tests cannot establish it.

## Codex native result projection

The audited native CLI can send only stdout to PostToolUse, before persisting
the command's exit status. Do not interpret error-looking stdout as failure.
Later PreToolUse/Stop boundaries may read the current native transcript: at most
128 KiB of session header and 256 KiB of tail, matching session, turn, workspace,
native call/result identity and the audited version. Known native envelopes
for exec_command/write_stdin and the independently audited host
event_msg/item_completed/CommandExecution shape are interpreted; output bodies
are never searched. The latter currently accepts unified_exec_startup only,
matching thread, turn and item id, valid host timing/ordinal and command location,
and a consistent terminal status/integer exit. Attribution uses the matching
turn_context workspace (or the same-workspace session header when context is
outside the tail); the command's workdir is an execution location, not the session
workspace. Conflicting workspace anchors remain unconfirmed. A command may use a
subdirectory or another explicit local workdir without changing its session.
Matching direct/event projections deduplicate; disagreement between valid results
stays partial and cannot select an arbitrary result. An unsupported projection
alone does not invalidate an independently checked direct envelope.
The stored result digest binds the validated session/turn/cwd/call/exit tuple,
not a specific row serialization. A later equivalent host projection therefore
replays the same issue without changing its original evidence or delivery state.
Code-mode custom_tool_call_output text is Agent-controlled, including printed
exit_code objects. Its contents never establish nested success or failure.
Wrappers without independent supported completions remain incomplete coverage;
even observed command failures do not prove all operations inside a wrapper were
covered. The existing per-callback limit and issue/delivery path remain unchanged.
Client-authored, conflicting, incomplete or unavailable records are not results.
Coverage is bounded, not a claim to have scanned the complete turn or history.

At most three observed failures enter the existing issue store per callback.
Only result digests and redacted outcome summaries are stored, never prompts,
commands or output bodies. A same-turn observation does not inherit the current
task/version. Explicit task binding still requires a real producer identity.
Repeated callbacks use the existing durable idempotency and delivery receipts.

An observation's request identity binds target, event, turn, call and structured
failure signal. Producer/decoder source versions remain provenance, not another
occurrence. Replaying that operation retains its original source and evidence;
generic caller-issued requests still reject changed content under the same ID.
No call/recipient identity means no invented shared identity.

Compatibility with source-versioned legacy requests uses the same LIFE transaction
and processed table. A uniquely matched, validated source fact can receive an
immutable link to its original occurrence. Pending delivery can proceed; accepted,
received or unknown delivery is not automatically sent again at that boundary.
Disposition remains independent, including a closed issue's review and evidence.
Damaged, ambiguous or incomplete matching stays unconfirmed with immediate advice,
without creating a replacement fact or restricting the business call.

The first legacy source lookup covers at most 64 facts within existing size/time
limits. A complete source set is retained with source-event digests in the same
table; later new failures use point reads for those versions rather than consuming
that legacy window. Initial coverage above the bound remains partial. This does
not establish global deduplication for an unseen legacy writer version arriving
after that set was recorded, nor exactly-once delivery by concurrent pending
senders. No full-history scan, original-row rewrite or production backfill is added.

Codex Stop does not accept additionalContext. With the current fixed context-only
bridge, Stop records results without emitting context or claiming delivery. Final
failures remain pending for explicit issue query/closeout. It never requests a
continuation, rejects completion or silently replays advice into another turn.
During-turn advice is independently tested through the native provider input.
Source truncation, unsupported formats/versions, gaps outside the bounded window,
and absence of a later callback remain observation limitations. No historical
scan or execution gate is added to compensate for those gaps.
An old session_meta.cli_version is the session creation record, not proof of a
resumed writer's current version. Until an independent current producer binding
is available, keep that source unconfirmed; a caller-supplied version string or
the globally installed plugin version cannot promote it to supported.
