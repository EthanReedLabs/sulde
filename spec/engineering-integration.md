# Engineering integration — foundation v1, optional observers, adapters and assistance

## Source-bound review checks

`diagnosis` adds bounded `sulde-review-checks-v1` advice about effective inputs,
state preconditions, result consumers, recovery/release, source attribution and
ownership. Each item cites currently observed source digests and retains an
unknown consumer; no item certifies runtime reachability, a defect or semantics.
Partial/omitted candidates are explicit. The shared contract validates producer
and consumer shapes without I/O or an execution decision.

`verification-plan` may opt in with `review_checks: true`, using the same paths,
symbols and optional task binding. The existing query budget/read set also covers
diagnosis. Current review items map to declared test targets; unmapped sources
stay visible. The plan never runs those targets or infers they prove the question.
Omitting the flag retains the original query path. Old producer/invalid/stale
observations cannot become an empty healthy checklist. No new RPC or ledger exists.

The Agent inspects the actual assertion and its consumed result, then uses the
existing same-task issue/goal feedback and closeout, or the ordinary task report.
Delivery of a question, matching file hashes and a green case name are separate
from adoption, business correctness and human acceptance. See
`docs/execution-outcome-closure/ACCEPTANCE.md` for isolated and real-task evidence.

Phase 1 implements an I/O-free contract and explicit capability discovery, not a
new authority service. Existing task parsing, execution, approval and report
semantics are unchanged. Guidance uses existing spec/brief/Skill and managed stdin.

## Actual entry and availability

`python -B scripts/kb/engineering_entry.py query describe` returns JSON without
creating directories, locks, bytecode, logs, caches or task state. It needs the
selected compatible Python standard library only; no graph, KB or other host.

Shared query operations: `describe`, `context`, `requirements`, `checkpoint`,
`assistance`, `closeout`, `verification-plan`, `receipt`, `diagnosis`.
Shared record operations: `requirements`, `prediction`, `checkpoint`, `judgment`,
`feedback-outcome`, `prepare-handoff`, `context-refresh`.

Available queries: describe, context, checkpoint, assistance, requirements, closeout, verification-plan, receipt, diagnosis.
Available records: requirements, prepare-handoff, context-refresh, prediction,
checkpoint, judgment, feedback-outcome. Assistance records use `domain=assistance-v1`.
Other declared operations return
`sulde-engineering-error-v1`, `status=unsupported`, exit 2, and no write.
Invalid syntax also exits 2. Identity/read/budget failure returns unavailable,
not an empty successful capability claim. None of these outcomes blocks business.
At confirmed entry budget failures, the same error envelope additionally carries
`observation_reason` (`deadline_exhausted`, `capacity_exhausted`,
`observation_cancelled`, or `budget_exhausted`) and `observation_stage`
(`implementation_identity` or `publication`). Legacy `reason=ValueError`, CLI
exit 2 and MCP `isError=true` stay unchanged. These fields identify only a known
budget failure at those boundaries: arbitrary errors are not reclassified from
elapsed time, exception text or a separately cancelled budget. Private error
content is never forwarded. Other unavailable results remain unclassified;
absence of the fields is not proof that a budget played no role. Inspect source
or narrow a query when useful; no automatic retry, enlarged budget or task veto.
Known invalid entry inputs additionally report `request_reason` and
`request_stage`, with a non-executing recovery hint. Diagnosis evaluation errors
report `error_stage=diagnosis` and the original exception type; they do not infer
whether inputs, implementation or environment caused it. Keyword and positional
record calls both retain `persisted=unknown` and query-before-retry recovery.
Private input/exception text is not included.
The CLI and MCP use the same bounded core. Optional managed observation runs only
with an explicit mapping. Records use task-local engineering/v1 receipts, not a
new permission, effect or execution journal. Prediction receipts are a separate v2
domain; D06 assistance uses its own task-local sidecar, not authority. Context caches
are disposable neutral data. See the domain specs below and `execution-assistance.md`.

## Shared references and envelope

Owner: `scripts/kb/engineering_contract.py`. `sulde-engineering-view-v1` has
`schema`, `producer`, `binding`, `evaluation`, `sources`, `coverage`, `diagnostics`,
`payload`. Producer contains id, schema, generatorVersion and full code_sha256;
describe binds the distributed implementation and domain specs listed by its
current source references, including the execution method and task-authoring spec.
This source identity is not a live
Hook generation proof. Evaluation contains an opaque id and full input_sha256.

Describe retains the v1 `operations`, `mcp_wired` and `runtime_observer_wired`
fields as implementation declarations. Additive `capabilities` entries separate
support, availability and evidence_level, scope and source identity. A ready core
operation does not prove project data/permissions, an active MCP connection or
delivery to a host. Managed CLI needs explicit configuration/preflight; current
host observation and host/model identity stay unobserved. Generic memory writes
remain unsupported. No caller declaration can make these fields verified.

`host_operations` points to the exclusive rootless `guide=operations` request,
which enumerates files, terminal, events, usage, cancel, resume, MCP and input
separately for current adapters. Default describe stays compact and declaration-only;
no probe, current-session observation or native permission is inferred. Generic
CLI streams report only operations observed at their parser boundary, with content
references and partial identity coverage. Caller observations remain explicitly
unauthenticated and scoped by session, source and freshness. Cancellation summaries
distinguish request, acknowledgement, process exit and unknown external result;
sending cancel alone proves none of the latter.

`source_ref` uses root_alias, either canonical relative POSIX path or record_id,
schema, role, availability and SHA-256. Available content requires a full digest;
missing/unreadable/unknown must not claim a current digest. Duplicate identical
references collapse; conflicting identities at one location/role are invalid.
Sort by alias/path/record/role, never content hash or Git object ID. Identity uses
UTF-8 JSON, sorted string keys, no NaN/infinity, bounded nesting/count/bytes.
Foundation path validation is lexical; Phase 2 filesystem readers additionally
prove real root/symlink containment and source stability before/after reads.

Declaration-only describe has `binding.kind=ephemeral` and no persistent common unknown key.
With an explicit project root and `{binding}` (optionally `request_id`) or the
initial `{local_task, request_id}`, describe adds read-only `payload.usage` for
that exact task. It reuses the requirement receipt parser and closeout consumer:
missing task/request is `not_recorded`, corrupt history is unavailable, and
recorded requirements without matching current evidence remain unverified.
The summary does not infer Agent adherence or human acceptance, execute checks,
write records or discover other tasks. MCP applies its existing configured-root
boundary to task usage; declaration-only describe still needs no project access.
An exclusive `query describe` parameter object `{"guide":"execution"}` returns
the detailed execution method through the same root-independent entry. The guide
binds its text digest and current implementation/spec sources; it is a reference,
not evidence of loading, adoption or a new task. Unknown or mixed guide requests
return an explicit request error. Missing optional discovery can fall back to the
existing task-authoring source without installing or changing sessions.
The additional `{"guide":"operations"}` topic returns the declared adapter
operation map instead of execution text, bound to its canonical digest and actual
capability source. Neither topic discovers the current host or creates records.
`task_binding` accepts explicit project/workspace/task/version/definition digest,
caller-instance and adapter identifiers. Same title/directory is not continuation.
Record CAS and idempotent receipts bind explicit task/version/request, never an
inferred current session. Identifiers and references contain no private roots;
domain payload owners remain responsible for content redaction.

For a first `record requirements` or `record prediction` without a native session,
the optional `local_task` object has **exactly** `schema=sulde-local-task-v1`,
`caller_instance`, `adapter`, `task_version`, `definition_sha256`. All IDs use the
existing opaque-token rules; the definition digest names the caller's task
definition, not proof of its truth. Supply a stable `request_id` and the original
operation's CAS/payload. The entry derives project identity from the actual Git
common directory (or the non-Git root) and workspace identity from the authorized
root. Task identity additionally binds caller, adapter, definition, version and
this initial request. Same folder/title is never enough. Inherited Git root
overrides, unsafe roots or a failed Git observation cannot silently bind a fallback.

The response adds `task_identity` (`sulde-local-task-identity-v1`,
`identity_source=local`, `native_session=null`, `initial_request_id`) **outside**
the original immutable receipt. No native host identity or permission is invented.
Requirements without an embedded binding receive the derived one; a conflicting
embedded binding or simultaneous explicit binding/local seed is invalid. Subsequent
operations use the returned explicit binding. To recover a lost first response,
`query receipt` with the same local seed/request derives the same key without
writing; prediction receipts also specify `domain=prediction-v2`. Same request
with changed content conflicts under the existing lock/CAS. A different initial
request is a new task. Retain the seed and initial request across retries.
Moving roots or changing a non-Git root into a Git project is not an identity
migration; preserve the returned explicit binding. Pure queries do not initialize
local task state. Old explicit keys, receipt bytes and storage schema are unchanged.

Coverage is complete/partial/unknown **for the declared target set**. Describe's
complete covers only its operation availability list, not engineering completion.
Domain payloads keep assessment (supported/contradicted/unverified/conflicting)
separate from validity (current/stale/unavailable/invalid) and coverage. Current
foundation helpers do not infer domain verdicts or upgrade Agent self-report.

## Shared EvaluationBudget

One caller-owned object passes through sequential modules: absolute monotonic
deadline from enqueue, remaining paths/snippets/read bytes/requirements/references/
targets/output bytes, and a cancellation reason. Reserve is all-or-nothing;
exhaustion/cancellation is terminal for this observation. Check again before
publication, so a late result is not published. No clock threads or task cancellation.
This is cooperative, not a hard I/O interruption guarantee or concurrency protocol.

Defaults: 200 paths, 20 snippets, 8 MiB reads, 100 requirements, 200 references,
1,000 targets, 64 KiB output. Describe uses a 500 ms budget and bounded identity
reads. Phase 2 optional managed observations and handoff validation use a shared
50 ms budget across their readers/projections, not one new budget per module.
No observer queue is added. Caller limits may be explicit for isolated tests.
The compact default execution method now has a stricter target of <1,500 UTF-8
bytes. This is a new bound; the preceding contract used characters, not bytes.
The combined method plus optional checkpoint guidance retains its existing
<1,500-character bound. An overlong installation path omits optional guidance rather than
truncating a command. Checkpoint evaluation uses a one-second shared budget;
explicit cache refresh uses five seconds, query remains 500 ms.

Query performance measures startup-inclusive p95 <=500 ms and pure describe
p95 <=10 ms with at least 20 samples. An unsupported/degraded result must never
be counted as a successful sample. Real Agent behavior, token savings, graph
freshness and production installation require later acceptance. Phase 2 v3/MCP
protocol checks do not establish model or installed-generation behavior.

## Distribution and tests

Both release targets include this spec and requirement-evidence.md,
task-closeout.md, verification-plan.md, task-context.md, prediction-checkpoint.md
explicitly, and the domain modules via their
existing script inventories. Candidate tests start a fresh interpreter in each
artifact and validate identity/source parity; source imports alone do not suffice.
Guidance tests preserve old briefs and legitimate attribution. Normal controls
precede external-boundary injection, then actual stdin/CLI and affected modules.
Protocol tests use deterministic fake providers and do not establish model gains.

## MCP transport and invalid inputs

The stdio server keeps protocol 2024-11-05 and the initialized state machine.
Engineering tool schemas enumerate the same operations as the CLI; query and
task-local record effects are distinct. Unknown tools or malformed engineering
arguments return a protocol error; a valid operation with unavailable data is a
tool error. Neither creates business execution authority.

MCP `query describe` is project-independent, just like the core CLI: omit root.
A syntactically valid supplied root is ignored, never opened or added to the
service scope. Invalid arguments/operations remain errors. Project queries and
records still use `SULDE_ENGINEERING_ROOTS`; this is the service's configured
filesystem scope, not a new approval requirement for the Agent's native tools.
Project query scope failures return `sulde-engineering-error-v1`, `isError=true`,
`status=unavailable`, with reason `project_root_not_configured` or
`engineering_root_configuration_unavailable`. They preserve the fixed message,
`persisted=false` and `business_authority=false`; no requested root/config contents
are returned. `recovery=authorized-read-only-cli-or-source` and a query-only argv
prefix (empty if unavailable) are advice to an already authorized Agent, not
automatic execution/reconnection. Native permissions remain effective. No deployment
sampling is added to scope failures or ordinary queries. Record scope errors retain
their prior format and never offer a record/write fallback. Old text errors remain
recognizable by task guidance; other errors are not reclassified as scope failures.

Frames are bounded to 64 KiB before UTF-8 decoding. Invalid encoding, excessive
JSON nesting, non-JSON numbers, lone Unicode surrogates and incomplete EOF frames
do not execute a request; a subsequent valid frame remains usable. Bounds cover
buffering/parsing, not time spent waiting for the peer's next byte. Internal
diagnostics contain exception types rather than private request/error content.
Client names are declarations and cannot become a built-in host observation;
the explicit launcher host profile is still consumed by the existing observer.

## Explicit generic CLI adapter

`agent-runtime.py run --runtime-adapter <configuration>` uses the existing runner
and owned ExecutionBackend handle. The `sulde-runtime-adapter-v1` config binds
literal executable/argv, stdin, a relative report path and the implemented
jsonl-result-v1 parser version/digest. Its provider namespace is
`adapter:cli-jsonl-v1`; its launch description is v2. Built-in provider records
remain launch v1. No executable inference, eval, dynamic parser or host fallback.
The stream normalizes started/message/usage/result into cli-jsonl-v1 using the
actual handle identity, not payload-claimed sessions. Missing/truncated/conflicting
terminal events fail even when the process exits zero. Report bytes, task report
verdict, process rc and usage confidence remain separate. Tool/MCP execution
through this adapter is unsupported, not implied by Sulde's existing MCP queries.

## Restricted reuse and derived maintenance

The static capability query does not claim an unobserved native boundary.
`sealed-python-macos-v1` for `requirement-projection-v1` is available only through
its explicit fixed-target runner after current native preflight, registered source
and actual runtime identity checks. The initial adapter is selected macOS CPython
3.10 only. Its deterministic source review, private input tree and native I/O
boundary are separate proofs; arbitrary Python, clock/random purity and general
test caching are not claimed. Ordinary v3 still executes, and existing v2 strict
reuse is unchanged. See verification-plan.md for exact entry and evidence formats.

D07's case-record capacity repair is separate from sealed execution. Large unittest
collections use digest-bound, bounded case pages; D03 reads only the requested
page and revalidates it together with the parent collection. Missing/incomplete
records remain unverified. See verification-plan.md for the inline-compatible
format and storage limits; no query budget or successful reuse is relaxed.

Engineering retention v2 uses an exact derived-kind whitelist, closed/settled
metadata, source/generator versions, producer references, 30-day TTL and bounded
dry runs. Mutation is explicit quarantine, separate readback, seven-day retention,
then exact tombstones/reclaim; interrupted moves can restore and interrupted
reclaim resumes tombstones. No original test/effect/approval fact is a target.
The existing life-cycle accepts explicit engineering stores for daily dry-run and
weekly summary only; no production scheduler or deletion is enabled by this code.
