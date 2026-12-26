# Requirement evidence v1

Engineering observations have no execution authority. The implementation lives in
`scripts/kb/requirement_evidence.py`; CLI, MCP and closeout consume this one reader.

`requirements` records contain `binding` (the common explicit task identity),
`requirements` and `associations`. A requirement has stable `id`, `version`,
`description`, `required`, `scope` and `source` (relative path + SHA-256).
An association names `requirement_id`, `requirement_version`, an evidence `path`
and `sha256`, a `case_id`, a declared `assertion` (method + expected value digest),
and optional `supersedes` evidence digests. Ordering
does not change requirement identity. Supersedes is explicit, never inferred
from timestamps. Claims and observations remain separate. Acting on a correction
also requires a nonempty `supersedes_reason` and a current, completed, non-skipped
observation in the same clause/version/task scope. Older associations without a
reason remain readable but cannot erase counterevidence. Skipped/unknown evidence
does not supersede anything and retains its unverified scope unless itself validly
superseded by a completed correction. All original observations stay visible.

`project(root, definition, budget)` reads only declared sources, verifies full
content hashes including the v3 producer's inputs and log, then returns per-clause
observations, validity and assessment. v1/v2 receipts, reports, judgments,
program results and arbitrary artifacts can provide context, not clause success.
Only a current, identity-matched v3 executed assertion linked to the exact clause
can support that declared scope. The association is not proof of unrestricted
natural-language semantics. Case success without observed assertions, skips,
missing cases, incomplete producers and unknown schemas cannot support a clause.
Assessments use supported/contradicted/unverified/conflicting; validity uses
current/stale/unavailable/invalid, independently of coverage.
Current failures and conflicting observations are retained. Superseded evidence
is shown and excluded from the current assessment, not deleted.

Clauses may declare `result_checks` from content, persistence, consumption,
state_transition and failure_recovery. Each needs an exact current case/assertion
association with its matching `result_check`; unrelated exit-only success cannot
fill it. `result_assessment` describes **declared assertion coverage**, explicitly
not semantic verification. A trivial assertion mislabeled persistence still needs
Agent/independent source review; the reader cannot authenticate its prose meaning.
No new required fields or approval are imposed on legacy tasks.

Optional `issue_refs` bind an existing issue's target, session, occurrence and
observation digest through `task_issues.result_ref`. Current result projections
are joined without rewriting the observation or converting delivery/disposition
to independent verification. A new occurrence or drift does not inherit an older
result. Handoff clause identity includes these optional result expectations;
omitting them retains the preceding clause digest semantics.

`record(root, binding, operation, request_id, expected_revision, payload, budget)`
publishes an immutable receipt below `.ai-workspace/engineering/v1/<task-key>/`.
Task key excludes caller identity, but includes project/workspace/task/version/
definition. Root fingerprint must match `workspace_key`. Same request and content
replays the original receipt; different content conflicts. CAS and publication
share one short task lock. No authorization or execution ledger is written.
`receipts`/`receipt` only open existing regular files: no directory/lock creation.
Readers reject symlink components, hardlinked files, special files, excessive
size, source mutation during reading and invalid receipt chains. Corruption is
unavailable, not an empty history. Missing mapping is unknown, never a shared task.

The projector tracks its whole source read set and revalidates those content
digests before publishing, using the same deadline and I/O budget. Detected drift
or an unavailable recheck invalidates only the affected clauses, not independent
ones. This is optimistic observed consistency, not a filesystem transaction or a
guarantee against writes after the final observation; no external writer is locked.

Only inside the explicit verification-plan composition, the source reader uses a
context-local `FrozenReadSet` and labels reads by clause. D03's intermediate result
is not published until the outer composition has checked all file metadata and
membership probes; it then retracts affected clause assessments. This bounded
optimization does not change standalone content-digest revalidation, receipt
identity/publication, v3 validation or successful test-cache reuse rules.

Consumers: engineering entry -> D03 projection -> D05 closeout; the managed
sidecar only displays the same projection. Queries never execute source commands.

## Optional goal alignment

The Agent may add `goals` to a requirements definition. Each goal has `id`,
`version`, `description` (intended outcome), `acceptance` (how to assess that
outcome and the limits of proxy checks), `required`, `source` (relative path and
SHA-256) and `requirement_ids` (zero or more IDs in this definition). Mechanical
support for those requirements does not independently prove the goal. Reusing an
ID/version with changed content is invalid, including after removing the goal.
Legacy definitions remain valid and retain their existing scope-only semantics.

Use `record goal-feedback` with the existing explicit `binding`, `request_id`,
`expected_revision` and a `feedback` object. It uses the same immutable receipt
chain, not a new global ledger. The current goal definition must already be recorded.
Common feedback fields: `goal_id`, `goal_version`, `kind`, `summary`, `source`.
Only bounded summaries and references belong here; no raw prompts or secrets.

- `kind=concern`: add `origin=user_reported|agent_observed`. Attribution is supplied
  by the caller, not an authenticated human decision.
- `kind=review`: add `assessment=agent_supported|unverified`, `method_change`,
  `evidence` (at most five relative path/SHA references; at least one for support)
  and `resolves` (exact same-task/same-goal concern receipt SHA-256 values).
  Explain the outcome and how the method changed, or why no method change was
  necessary. The latest review must account for all concerns it claims to address,
  including earlier explicitly resolved ones; a new concern is never resolved by
  a previous review. Cross-version resolution requires an explicit current-version
  review, references to the original concerns and current evidence.

A review may also include `outcome={relation,produced}`, where `relation` is
`fulfills|intermediate|substitute|unverified` and `produced` is a bounded description
of the actual delivered result. The current goal supplies the original outcome;
methods, dependencies and milestones do not redefine it. This is an Agent judgment,
not a media/keyword classifier, a native decision or proof of semantic quality.
An intermediate or unknown result remains unverified; a current substitute needs
revision. Neither can resolve concerns or support the complete goal even if the
review separately declares `agent_supported`. Explicit procurement and legitimate
asset/code reuse are assessed against their own stated goal, not prohibited words.

Once the same goal/version has an explicit comparison, a later legacy review
without one cannot erase it or complete the goal. The view retains the latest
comparison, its receipt and current-source validity; final read-set drift retracts
that validity. A fresh fulfilling review can settle the same goal and explicitly
referenced concerns. Legacy-only tasks retain their existing semantics and are
not retroactively reassessed. Older runtimes may report new comparison rows as
unsupported; they must retain that observation without locking work or claiming
the new scope passed. No historical row is rewritten or migrated.

Use this comparison at relevant logical boundaries when goal records are already
in use. Otherwise the same distinctions belong in the existing task report;
missing enrollment is not a new task or installation prerequisite.

Example feedback (the Agent obtains references; the user does not copy hashes):

```json
{"goal_id":"G1","goal_version":"1","kind":"concern",
 "summary":"The internal test passed but the requested output is missing.",
 "source":{"path":"task/feedback.md","sha256":"<full SHA-256>"},
 "origin":"user_reported"}
```

`query requirements` and `query closeout` add `goal_alignment` only for an enrolled
task. `unverified` means no current supporting Agent review; `needs_revision`
retains an unresolved concern; `agent_assessed` means a source-bound Agent judgment,
not independently verified semantics or user acceptance. No positive assessment
is inferred from the absence of complaints. Goal/source/version drift invalidates
dependent support. Omission does not delete a concern; an inline definition cannot
replace the recorded goal list. Query errors stay unavailable and do not lock work.
Only optional goals yield neutral `not_required`: their individual unknowns and
concerns remain visible but cannot downgrade completion of required work. Goal
and assertion sources share the final read-set validation. Current goal views
include concern summaries/references for the next Agent, not just opaque digests.

For local interactive initialization, reuse `record requirements`' existing
`local_task`/`request_id`, then the returned explicit binding for feedback. This
requires no Git repository, KB, model brand, native session or approval contract.
Using the same task binding explicitly shares its observations across callers;
merely sharing a workspace does not. The Agent evaluates semantics; the reader
only validates identities and references. Never interpret `user_reported`, a file
hash, a test, or a review as permission or human acceptance.

## Deliverable file checks and opt-in case-only observations

Clauses may include structured `result_checks` objects with `kind: "deliverable_file"`
declaring `path` (safe relative path) and optional bounds `min_bytes` (non-negative
integer), `must_start_with`, `must_end_with`, and `must_contain` (non-empty string
or non-empty list of non-empty strings). All physical file reads execute strictly
inside `project()`'s bounded `_SourceReadSet` (delegating to the caller's active
`FrozenReadSet` during `assemble()`, `evaluate_batch()`, or `reconcile_handoff()`)
through the controlled no-symlink `read_bytes` reader, and participate in final
read-set revalidation. `deliverable_file` observations share the same
`source_current` / version staleness gate as test associations (`validity="stale"`,
`reason="requirement_source_or_version_changed"` when the requirement source changed
or cannot be read), and neither `_SourceReadSet` nor `_verify_deliverable_file()`
swallows `EvaluationBudget` capacity, deadline, or cancellation errors (budget
exhaustion propagates rather than falsely reporting `deliverable_missing_or_truncated`).
A missing, unreadable, undersized, or boundary-mismatched file under a current
source records a `contradicted` observation with `reason="deliverable_missing_or_truncated"`
and `coverage="deliverable_file_physical_check"`; `task_closeout.assess(view)` remains
100% pure with zero disk I/O and projects the resulting clause status directly.

Cross-stack v3 test evidence produced with `adapter` in `{"junit-xml", "pytest"}`
records `assertion_observation="case_outcome_only"` without per-assertion digests.
Strict clauses without explicit opt-in continue rejecting such observations with
`reason="linked_assertion_not_observed"`. Only when a clause explicitly sets
`accept_case_outcome_only: true` and its association omits an `assertion` digest
binding may `project()` accept the observation as current, emitting
`association_basis="declared-case-outcome-only"`, `assertion_semantics="not_inferred"`,
and `assertion_observation="case_outcome_only"`. This never relaxes strict assertion-bound
clauses or infers untested semantics.
