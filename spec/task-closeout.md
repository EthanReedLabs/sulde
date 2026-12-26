# Task closeout v1

Task-scope assessment below does not infer Git integration or resource disposal.
For Git tasks the Agent separately records actual commit/integration, disposition
of late tracked/untracked/ignored files and worktree/branch removal in the existing
report. The optional release/finalize resource observations in task-authoring.md
support readback and interruption recovery; they are neither requirements evidence
nor a permission gate. A resource record reporting complete is not business success.

`scripts/kb/task_closeout.py::assess(requirement_view, boundary)` is pure and
consumes normalized D03 output, never raw test records. It separates provider
execution, report conformity, and evidence-supported task scope. Exit 0 or a
well-formed report is not evidence of full completion. Empty requirements and
unknown coverage are unverified; a current counterexample or missing required
clause is incomplete. All required clauses supported yields scope-complete.
Review boundaries return candidate-awaiting-independent-review, not accepted.
A no-op needs the same explicit observable requirements; no synthetic diff is
required. Optional unmet requirements remain visible without widening scope.

Every assessment also exposes `completion_boundary`: the declared claim/scope
and assessment of each requirement, deduplicated current non-superseded case
references, and the recorded goal assessment (or `not_assessed`). The existing
`status` remains compatible and scoped to declared requirements/recorded goals.
A passed case name is not a semantic proof of its prose description. Missing
goal enrollment does not establish that the user's outcome was met. Even a
current `agent_assessed` goal is neither independent semantic verification nor
human acceptance. Both remain explicitly `not_inferred` in this boundary.

Case references deduplicate only equal evidence/case/outcome triples. Different
linked assertions in one case can have conflicting outcomes even if the case
passed (for example a caught assertion failure); neither order overwrites the
other. These are linked observations, not an independent case-level verdict.

The query publisher budgets the complete envelope, including runtime source
references, rather than only its payload. Normal responses retain full details.
If additive completion detail exceeds that limit, `omitted` names the removed
claim/scope/case fields; each requirement keeps identity/assessment and observed
outcome counts. `detail_source_sha256` binds the unchanged D03 source projection.
At tighter limits, `omitted_requirements` and assessment/outcome counts explicitly
replace the per-requirement list. An empty list in that form is not complete
coverage. The original status, goal feedback, remaining lists and non-authority
fields are unchanged. If necessary, runtime source locations alone are omitted
with a diagnostic; `producer.code_sha256` still binds that entire source list.
The task binding, source digest and original records are the lookup basis, not
a new receipt. No source is reread or written to compact a result. A response
whose original fields already exceed the limit stays unavailable; invalid input
is not repaired by truncation. These summaries do not prove business completion.

CLI, MCP and managed observations consume this same pure projection; it performs
no added I/O and creates no record or execution decision. Source drift, failures,
optional items and explicit supersession retain D03's existing meanings. Reading
a missing/corrupt source is not positive evidence. Older receipts are not rewritten.
Before a broad completion statement, the Agent inspects the actual assertions
and consumed outcome, not just these case labels. Without enrollment, use the
ordinary report; this is not a mandatory form or permission prerequisite.

`query closeout` can exclusively take `evaluation_samples` to read frozen
`sulde-outcome-sample-v1` references and return `sulde-outcome-batch-v1`. It starts
no models or checks and writes nothing. Unique run/case samples and run usage are
deduplicated; missing, stale, conflicting or lower-bound usage retains its state.
Declared independence is not authenticated. Quality covers declared requirements,
not general semantic correctness or causal Harness benefit. Fewer than three
evaluable natural samples or two known host/configurations ends the batch as
insufficient_samples, rather than launching more tasks. Do not combine this mode
with a task binding or other closeout request. Task-bound issue composition sends
the same explicit binding to the existing issue/result reader.

For an explicitly goal-enrolled task, `requirement_status` preserves the mechanical
result and `goal_alignment` presents a separate Agent assessment. Unresolved
required concerns yield incomplete; missing/stale outcome support yields unverified
even when every assertion passed. All current goal reviews plus requirement support
may yield scope-complete, still `accepted=false`, with semantic verification and
human acceptance not inferred. A missing goal definition in a legacy task does not
retroactively change its result. Handoffs carry the historical goal view as data;
they never certify the successor's outcome or transfer authority.

`prepare_handoff` creates data only: source projection digest, remaining clause
IDs, cumulative budget references, independent successor task/slug/output/request
and `authority_transferred=false`, `execution_started=false`. It never copies
grants, reopens completed runs, resets costs, overwrites reports, or starts agents.
Unknown external effects are labelled inspect-before-retry, never auto-replayed.
Preparation uses the common immutable receipt/CAS store. Consumption is explicit
in a successor's managed invocation, validates its task identity and source digest,
and displays remaining work in the execution input. Receipt denotes data preparation
or delivery only, not success. Duplicate completed dispatches retain original
results; no implicit re-execution is introduced.

The optional managed sidecar requires an explicit mapping path, uses a short
budget and catches observation errors. Missing mapping does no repository scan.
Original provider return code, status, dispatch journal and cleanup are unchanged.

## Read-only predecessor reconciliation

`engineering_entry query closeout` optionally accepts `handoff_request_id` along
with the explicit **source task** binding. This is a lookup in that task's existing
immutable receipts, not a repository scan or a successor identity. CLI and MCP
use the same implementation. No new record operation is needed.

The query locates the original `prepare-handoff` receipt and the latest persisted
requirements receipt for exactly the source task/version/definition. It reprojects
D03 against current source, collector, log and case/assertion facts. A caller
cannot supply an inline replacement `definition` in this mode. Read-set content
and receipt-directory membership are revalidated before publication; corruption
or concurrent drift returns unavailable, not an old green fallback.

The additive `handoff_reconciliation` reports the historical remaining list,
`resolved_since_handoff`, `still_remaining`, version-changed/removed `unmatched`
items and newly remaining requirements. Newly prepared handoffs also bind each
remaining clause's full content/source digest and the exact persisted requirements
receipt used to produce the handoff (null for an unrecorded inline definition).
A resolved item needs that verifiable original clause, the same content/version,
a later requirements receipt than the handoff, and current supported evidence.
Older success records cannot resolve a newer handoff; removing/reintroducing an
ID/version with different content cannot discharge the original requirement.
Legacy handoffs without this provenance and unrecorded inline handoffs stay
unmatched/unknown; they are not silently upgraded or rewritten. Source changes affect dependent evidence,
not unrelated clauses; an in-progress change is not labelled a product defect.
`current_definition_status` preserves the current source definition's assessment.
If it is scope-complete but the old handoff still has unmatched/remaining items,
the combined query is unverified, not complete; the nested reconciliation reports
needs-review. This does not change the standalone D05 closeout reducer.

The old handoff/remaining list is never rewritten. Unknown external effects remain
inspect-before-retry, not settled by test success. Successor identity is reported
for context only: `authority_transferred=false`, `accepted=false`, `persisted=false`.
Reconciliation does not start/reopen a task or change managed handoff consumption.
Agents should reconcile explicit predecessor references before repeating their
pending claims in a new handoff; missing context stays unknown. Historical free
text without task/version/evidence identity still needs review, not fuzzy matching.

## Ordinary interactive feedback readback

For an existing ordinary conversation, `query closeout` also accepts the exclusive
parameter `interactive_feedback`. It is a read-only adapter over already available
handoff/recipient/report sources, not a managed handoff or task registration. Do
not combine it with `binding`, `local_task`, `definition` or `handoff_request_id`.
CLI and MCP use `goal_feedback.reconcile_interactive`; no new tool or writer exists.

The Agent supplies one current snapshot (not an append-only history):

```json
{"interactive_feedback":{
  "request_id":"concern-1",
  "target":{"workspace_key":"<root fingerprint>","task_id":"existing-task",
            "task_version":"1","session_id":"original-session","adapter":"native-cli"},
  "source":{"path":"task/handoff.md","sha256":"<full SHA-256>"},
  "observations":[]
}}
```

`target.workspace_key` uses the recipient workspace's existing root fingerprint;
it is distinct from the query's authorized **evidence root**, which may belong to
the coordinator. The output reports `evidence_workspace_key` separately; no target
project is opened. Other target fields are opaque identifiers, never private
absolute paths. `task_version` can name the existing revision or the digest of
frozen task/scope prose, not an invented historical enrollment. A frozen observation
only covers that snapshot, not the task's subsequent state. The caller chooses the
task/version/recipient explicitly; same project does not imply same conversation.
No field is a permission or an authenticated host identity. The Agent derives
these references from the existing task, not a user-copy form. If the references
cannot be established, retain unknown in the ordinary report instead of inventing
a mapping or starting a new task. Existing D03/D06 enrolled tasks keep their own
goal-feedback/feedback-outcome/closeout route unchanged.

Each of at most 20 observations has `id`, `kind`, `state`, `about`, `source` and
`evidence`. `about` exactly repeats `request_id`, `target`, `feedback_sha256` from
the current snapshot; wrong task/session/version/content cannot contribute. `source`
is the existing relative-path/SHA reference. `evidence` is empty except for reviews,
which may cite up to five outcome references. Supported reviews require at least
one. Raw prompts, secrets and full session logs are not captured.

- `kind=transport`: `accepted|failed|unknown|unavailable`. A sender's return is
  not recipient consumption. No usable send API means prepared but unobserved;
  the adapter never calls a sender, manipulates a TTY or switches providers.
- `kind=consumption`: `received|processed|not_adopted`. Cite the original recipient's
  acknowledgement or disposition. Received is not acted upon. Not adopted needs
  a reason in the referenced report, not a silent discarded concern.
- `kind=review`: `agent_supported|unverified|contradicted`. Cite the scoped review
  plus the relevant actual outcome evidence, not only the send receipt. A hash
  check validates referenced bytes, not their semantics. The Agent still reviews
  the decisive behavior and source/fixture identities.

The query returns separate `reported_state` stages, per-observation validity and
the revalidated read set. Repeated identical observation IDs count once; changed
content under the same ID is unavailable. Conflicting current states remain
conflicting (no timestamp/latest-wins guess); the caller must reconcile facts and
reference that disposition, preserving history in the existing reports. Missing,
changed or unsafe sources cannot support an assessment. Rechecking all read-set
metadata before publication catches concurrent changes within this optimistic
observation; it does not lock a business writer or guarantee future freshness.

Only current processed/not-adopted statements plus a current supported Agent review
produce `agent_assessed`; this is neither independent semantic verification nor
human acceptance nor overall goal completion. An unknown sender result may coexist
with later recipient evidence; inspect before retry, never resend automatically.
All outcomes have `business_authority=false`, `goal_changed=false`, `persisted=false`.
Absent/invalid input does not pause the original goal or impose another approval.

## Interrupted managed runs

A caller timeout or explicit human pause stops execution first. The monitor then
drains shutdown stdout for at most 200 ms, 1 MiB, or 1,024 records (whichever is
reached first), within the existing process-settlement lifecycle. This is not
extra model execution time. Tail data cannot undo the stop or trigger a retry.
`execution.event_capture` records EOF, completeness and drain limitations. A
capture error is an observation gap, not an added authorization gate.

Usage retains actual provider counts only. No recognized usage stays unknown/null;
an incomplete capture or local interruption lowers otherwise complete cumulative values to a lower bound
in the published report, without rewriting the cursor's original provider facts.
`coverage_reason` distinguishes absent usage, partial usage and incomplete capture.
This is conservative even when a terminal usage line is drained: EOF alone cannot
prove an interrupted provider's accounting covers all work before cancellation.
Neither cumulative usage nor EOF proves the business task succeeded. Counts lost
before this change cannot be reconstructed from an absent terminal event.

The existing guardian summary gains `interrupted_closeout`: same run identity,
incomplete status, unassessed final report, usage state and local evidence references.
It points to existing worktree observations without claiming they are verified
deliverables. No worker report is synthesized. Review preserved files and actual
effects before an explicit continuation; no authority or execution is transferred.
Report-format assertions are not run against a report interrupted before finalization.
Normal completed reports still undergo the unchanged strict checks. A later summary
write error cannot erase an already observed timeout.
