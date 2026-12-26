# Execution assistance v1

Advisory, host-neutral D06 sidecar. It never starts a tool/model, changes permissions,
grants authority, completes a task, or promotes a model capability claim.

`query assistance` accepts an explicit task `binding`, optional D03 `definition`
(otherwise the latest requirements receipt), optional `checkpoint` parameters, and
`mode=plan|show`. Queries create no directories, locks, receipts, or caches.
`record feedback-outcome`, `domain=assistance-v1`, accepts `request_id`,
`expected_revision` and `data`. Data actions are `choice`, `delivery`, `outcome`.
Choice freezes the queried plan ID and records accept/keep/decline. Delivery through
the public record interface is caller-reported, never a runtime observation.
Outcomes re-read D03 evidence; `verified` and provider exit status are not inputs.

The pure selector uses observable gaps, not host/model brand or requested effort.
Current missing evidence is not proof of omitted implementation. Permission,
dependency, ambiguous specification, and unobserved delivery are diagnostic reasons,
not model-ability labels. Explicit `diagnostic` is a bounded caller-reported reason
from the fixed vocabulary, not independently established causality.

Modes: basic, targeted, segmented. A fresh applicable gap can suggest targeted help.
Only a new observation of that same gap after observed delivery can suggest segmented
help. Two distinct consecutive independently observed relevant units can suggest one
step down only when their evidence runs started after delivery of that same plan.
That delivery must also belong to the current effective choice; a late outcome of
an older delivered plan cannot reduce a newer choice that has not been delivered.
Old successful results remain valid task facts, not post-assistance improvements.
Replays do not count. At most two delivered/accepted mode changes per task;
natural attempt/caller/task-version changes do not reset the counter. Repeated queries
are free; exhausted optional-help budget does not hide unresolved facts or stop work.

Plan identity binds the full task/caller/configuration, strategy implementation and
spec digests, evidence, history tail, and coverage. A choice must still match a freshly
computed plan. Old outcomes attach to their original plan and never replace the latest
plan. Stored actions are immutable, task-local receipts with idempotent request IDs,
CAS revision and chained digests. Only short publication/replay/source-identity checks
hold the task lock; no Git, subprocess, model, or requirement projection runs under it.
D04 membership, bytes and prediction identity are resampled before that lock; known
source bytes and the prediction receipt tail are checked again at publication.
This is optimistic validation, not a transaction locking external filesystem writers.

Storage: `.ai-workspace/engineering/assistance-v1/<stable-task-key>/`. The key includes
project/workspace/task, deliberately not attempt or task version. All receipts are
original observations, not auto-cleanable derived details. Existing derived-retention
machinery may clean only separately registered `assistance_summary` artifacts.

Context is a whitelist of opaque labels/digests. Host/adapter/requested model are
separate; actual model and reasoning remain unknown until an authenticated adapter
producer exists. No raw prompts, tool output, hidden reasoning, credentials, absolute
paths, or model self-ratings are collected. Current selection works without a model,
graph, KB or history. Unknown models never form a shared ability group.

History input consists only of explicit current-project receipt references. At most
200 samples from the last 30 days, at most 32 KiB each, are examined under the same
EvaluationBudget. Missing/old/corrupt/incomplete coverage is disclosed. Three tasks
and two variants with comparable identities, actual delivery and independently readable
outcomes are necessary, not sufficient, for a cross-task strategy recommendation.
This version's producer has unknown actual model identity, so model-level promotion
remains unavailable; sample counts and self-reported success cannot enable it.
Per-file size is checked on the opened file before reading content. Task-local
recommendations also require full binding, the same strategy/configuration context,
and the 30-day window. Incompatible history still contributes to cumulative budget;
disabling an obsolete recommendation returns to basic without granting a new allowance
or hiding present gaps. Handoff does not permanently inherit the previous task's mode.

Managed use is opt-in: `--engineering-mapping` with `assistance: true`.
The shared input assembler computes a bounded plan and appends at most 800 characters;
the existing stdin-delivered callback records observed delivery only after complete
write/close. Failure records unconfirmed delivery, never consumption or adoption.
Recording failure only warns. With no opt-in there is no D06 scan or write.
The same-run Agent can pull `query assistance`; returned-to-caller is not proof of
reading. D05 handoff carries a checked cumulative counter/reference, not authority.

Independent results mean current D03 v3 case/assertion observations. They still do
not establish that help caused an improvement or that a real model followed it.
Costs retain complete/lower-bound/unknown semantics; absent cost is unknown, not zero.
Real model behavior, Windows, installed generation and causal benefit require their
own evidence and are not implied by a fake-provider protocol test.

Automatic source-edit reuse hints are a separate advisory D01/D02 projection, not
an implicit D06 mapping or authority receipt; see `spec/proactive-reuse.md`. They
run at supported file-edit Hook boundaries without manual query or a graph.
