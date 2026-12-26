# Prediction checkpoint v2

Uses the shared explicit task definition binding, not an approval contract. State
is append-only, task-local `engineering/prediction-v2`, separate from v1 prediction
and attempt-completion feedback. A query takes no lock and creates no state.

`record prediction` accepts `request_id`, `expected_revision`, `data.action`
open/revise/close and `data.definition`: full Git baseline OID, timing
before_change/post_hoc, expectations (path, required_change/conditional_change/
basis_only, due_node). Nodes are the existing five FROZEN_TRIGGERS. Closed is
terminal. Revision and request conflicts never silently overwrite facts.

`query checkpoint` accepts binding, prediction_version, trigger. Baseline-to-tree
facts are cumulative; differences from the last recorded, same-version checkpoint
are the node delta. Full content hashes distinguish same-path subsequent edits.
Initial dirty changes are observed without attributing them to this Agent.
Untouched required changes are gaps only at their declared due node. Semantic
completion remains unverified; reasonable simplification is a legitimate judgment.

Each checkpoint takes two bounded observations of the business diff/untracked
membership and full content, including basis sources. Detected drift returns stale
without a current suggestion or checkpoint receipt. A later stable call can retry
with its own request identity. Excluded observer-log growth is not business drift.
Both observations share the original budget; there is no automatic rescan loop or
project write lock. This is optimistic observation, not an atomic filesystem snapshot.

`record checkpoint` accepts the same node arguments in data. A receipt preserves
generated feedback; returning it is not proof the model read it. At most six
supplementary nodes per prediction thread, three short items per node.
`record judgment` binds checkpoint_sha256, disposition and bounded reason.
`record feedback-outcome` binds checkpoint_sha256 and up to three source path/hash
references. It verifies bytes, not the author's authority, and never promotes
self-report to independent verification. Behavior and independent test evidence
remain separate sources. Repeated identical requests replay receipts; changed
content conflicts. No missing prediction means no automatic ledger creation.

Same-run pull is independent of v1 cross-attempt delivery. It does not append to
closed stdin, restart a provider, inherit permissions, consume its own old attempt
completion or alter send_unconfirmed/recovered semantics. Runner guidance exposes
the actual CLI entry; protocol tests must make a provider call it and act on the
response. Observer errors only lose observations, never change the business rc.
