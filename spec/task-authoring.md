# Task authoring and dispatch contract

This is a distribution specification, not a knowledge-base article or a record
of an operator's tasks. It is available when the formal corpus is empty.

## Capability and host selection

A new task records `capability_tier: light|balanced|deep`, not a provider model
name. `light` fits bounded mechanical work, `balanced` ordinary implementation,
and `deep` work needing cross-component or uncertain-state analysis. Select the
tier in the task; resolve a host-specific model only at the execution boundary.

Use the current host for work in this session. For a handoff, identify the
target session's provider explicitly. Having another CLI installed is not
permission to change providers. Use the `dispatch-task` Skill and the
host-neutral `model-dispatch` launcher for rendered instructions.

Platform-sensitive installation and execution reuse the shared
[platform runtime classification](platform-runtime.md). Distinguish selected
interfaces, native operation results and business authority; an unavailable
optional observer never becomes an extra task approval or a global blocker.

Ordinary Codex dispatch contains the task instruction and preserves session
settings. Do not require model-state inspection or print `/model` / `/reasoning`
selectors. Model advice is opt-in via `--model-advice`; `capability_tier` alone
does not request that advice. Codex 派单禁止混入其他宿主的控制命令或模型标签。

## Two task representations

- Human-readable briefs use the distributed [brief template](../template/_project/docs-hub/00_shared-rules/task-brief.md.template).
- Managed program tasks follow the [managed task contract](task-contract.md).
  Its exact parser is `scripts/kb/guardian_program.py`.

Neither a brief, a tier nor a completed test creates approval authority. Keep
the user's objective, permitted effects, exact scope, acceptance and recovery
method explicit. A changed scope or high-risk decision uses the current host's
human decision route. Do not instruct people to copy opaque authority tokens.

## Bounded continuous execution

Dispatch one bounded outcome, not a sequence of user-mediated test rounds. Before
implementation, freeze the objective, baseline and candidate identities, permitted
paths/effects, expected impact, acceptance cases, evidence destination, execution
budget and genuine stop conditions. Do not silently amend an existing task's
explicit stop line; the coordinator must first issue an authorized amendment.

Within that boundary, one executor owns diagnosis, fixture repair, the minimal
product fix and verification through the agreed review point. A test failure or
one passing stage is a progress update, not a reason to return the task and wait
for another “continue”. Keep the user informed without requiring routine replies.
On context rollover, persist the latest evidence and next action and resume from
that checkpoint; do not restart completed checks or call unfinished work complete.

For code repairs with fault-injection coverage, use this order:

1. Establish a valid normal control on both the old baseline and candidate.
2. Inject at external boundaries while exercising actual production callbacks.
   Use the same test, assertions, fixture and configuration against both source
   versions: the baseline must fail for the target defect and the candidate pass.
   Fixture/setup failures are not defect reproductions. Do not relax the product
   contract, invert assertions, or replace the function under test to obtain green.
3. Once injection passes, continue directly to actual entry-chain verification,
   then affected-module regression. A fake provider proves protocol wiring, not
   real Agent behavior or production permission enforcement.
4. Choose broader testing from actual impact: small changes use targeted checks;
   medium changes include affected consumers; refactors use full regression.
   Documentation-only changes need relevant structural checks, not fabricated
   fault injection. Follow stricter release requirements when applicable.

Choose that method from the task, not from a universal red/green checklist:
new functionality needs requirement-based positive/negative cases and unchanged
behavior checks; repairs need the original defect reproduced without modifying
the implementation under test; refactors need full regression of behavior invariants
and integrations; documentation needs relevant structural checks. Mutation testing is a
separate test-strength experiment, never evidence that the original baseline had
the injected defect. Mixed tasks apply these routes to their respective changes.

Use test commands confirmed for the actual project, or its explicitly configured
engineering entry. Do not assume a business project contains Sulde's repository
scripts. In particular, `test-evidence.py plan` selects from its own source root;
pointing at an installed copy does not retarget it to the business worktree.
Without a configured entry, use the project's existing test method and disclose
missing impact information. Do not copy in another control plane or make missing
optional tools a task blocker. Preserve individual failures in compound commands;
a successful final command does not prove all earlier commands succeeded.

At logical boundaries compare expected and actual impact (larger, smaller or as
expected). Investigate omissions and unexpected changes without expanding owned
paths or effects. Reuse evidence only when tested inputs and dependencies are
equivalent; bind code, tests, fixtures and configuration, not just a report title.

After two attempts at the same failure without new evidence, stop that approach
and inspect reachability, fixture validity and the first failing precondition.
Change the diagnostic method within scope and budget; do not blindly rerun, create
another micro-task, increase timeouts or weaken acceptance. If no safe progress is
possible, or the budget is exhausted, hand off a precise blocker and checkpoint.

Pause for missing authority, scope/safety changes, unapproved cost, unavailable
external prerequisites, or the user's explicit stop. Continuous execution does
not authorize production installation, publication, destructive actions, approval
bypass or extra model calls. Preserve narrower audit-only/tests-only boundaries.

The coordinator performs a consolidated independent review of the frozen criteria
and returns related blockers together. Start from the original requirement, frozen
inputs and actual consumers: seek a few independent counterexamples before reading
the author's explanation. Before line-level diff review, run the **P0 problem-triage and verification-taxonomy
veto check** against [problem-triage.md](problem-triage.md) and
[verification-taxonomy.md](verification-taxonomy.md) (`sulde-verification-taxonomy-v1`):
treating ②/③/④/⑥/⑦ systemic debt as a local timeout, sleep, swallow-error, or minimal-diff
patch — or shipping bilateral fake mocks in place of real `V3` seam verification
(`fake_mock_for_v3_seam`), skipping required `V3–V7` systemic verification layers
(`missed_systemic_verification_layer`), tampering with DOM or relaxing/deleting existing
assertions to fabricate green results (`tampered_assertion_or_dom_green`), or leaking
secrets/PII (`sensitive_data_or_pii_leak`) — is a **P0 veto finding**. The independent
reviewer/auditor must reject (`FAIL` / `❌ block`) and may not sign off PASS (this P0
veto belongs strictly to human/independent review verdicts, never to Hook tool interception).
For multi-worker tasks, organize `V1–V7` verification under `S1/S2/S3` per
[verification-taxonomy.md](verification-taxonomy.md) (`S1` isolated `Small` `V1+V2` per
worker, `S2` single post-merge `V3–V7` pass, `S3` read-only clean-context five-artifact
audit with model selection strictly owned by the external host or orchestrator). Recheck the final candidate and affected inputs after
repair or integration; record who actually performed each check. For content,
verify section/version attribution and proof assumptions; green execution does not
prove those conclusions. Do not waive failures to keep review to one
round. Record unrelated findings separately; do not add them to acceptance unless
they invalidate this outcome or its safety, in which case request an explicit
scope amendment. Installation and real-host acceptance stay separate when excluded
from this task; their absence must not be mislabeled as failure of a scoped fix.

For AI Agent, LLM, RAG, Tool-Use, or MCP business tasks, pair Gate 1 design
review and Gate 2 code review with the three-layer prompt-injection defense
contract in [agent-injection-defense.md](agent-injection-defense.md)
(`sulde-agent-sec-telemetry-v1`, `sulde-agent-security-hint-v1`). Apply the
`agent-security` Skill checklist and anti-pattern baselines `ap-0259`,
`ap-0260`, and `ap-0261` strictly within the non-authorizing `advisory-v1`
boundary (`none_advisory_v1`, `none_external_only`).

For controlled self-evolution telemetry audits, Three-Ring autonomy boundaries
(`RING1_FROZEN_BLOCKED`), and offline Golden Replay gating
(`sulde-evo-audit-v1`, `sulde-golden-replay-v1`), follow
[self-evolution-governance.md](self-evolution-governance.md) strictly within
`advisory-v1` (`none_advisory_v1`, `none_external_only`).

## Git task resource closeout

Continue the original task branch/worktree; a new review round or report does not
by itself need another branch. At the authorized closing boundary the Agent owns
file disposition, integration and cleanup. Inspect the actual source worktree,
including staged, unstaged, untracked and ignored content. Commit verified changes
or preserve unique evidence at a stable location outside that worktree; keep
unrelated/unfinished work with an explicit owner and next action. A merge carries
commits only. Recheck reports/probes generated after commit or integration.

The release/finalize CLI names now offer optional resource observations, separate
from D05 business completion. They do not load contract/effect policy, require a
session mapping, grant permission, close a contract or perform Git mutations.
Checkpoints survive outside the disposable directory. Finalize re-reads the
original source HEAD's integration, path, registration and branch; disappearance
of only one object is partial cleanup. Identity drift is a reason to inspect the
actual task, never to delete a renamed/reused branch or widen scope. Observation
failure remains visible without locking ordinary Git or unrelated tasks.

An absent source makes the current file count unknown, not zero. If the last
observation still had unhandled files, removing Git resources does not settle their
disposition; retain that gap for actual task-evidence review. A clean observation
also cannot prove that an archive contains the right bytes. Before removal, the
Agent checks its actual commit/archive and stops concurrent writers to that task
within the authorized scope; the helper does not lock Git or guarantee future
filesystem state. Original-path/branch observations cannot account for unobserved
renames, new task identities or arbitrary force deletion between calls.

Perform approved Git removal from an integration/coordinator worktree, then read
back the actual result. Never add force deletion to suppress unexpected files.
Native permissions and user scope remain effective. Missing/old helpers use
ordinary Git plus the existing task report, not a new approval or installation.
Known same-repository pending observations can prompt later readback through the
existing UserPromptSubmit; this bounded hint does not scan Git, adopt other tasks,
prove a complete backlog or authorize any cleanup. Task output, integration,
resource disposal and installed production state remain separate claims.

## Project-grounded engineering

Supported file-edit Hooks automatically locate existing reuse candidates and
reread actual source after editing (`spec/proactive-reuse.md`), without a manual
query or graph. Treat these as bounded source evidence, not a mandate to inherit
or a behavior verdict. Explain justified alternatives in the existing report;
verify callers, lifecycle, failure and cleanup before claiming reuse is correct.

Ordinary interactive work can use the existing local_task/request/receipt identity
without a managed run, native session mapping or Git repository. For the next
already-authorized check, the optional report_evidence `--task-input` adapter
reuses D07 and returns source-bound evidence (see `spec/report-evidence.md`). The
Agent prepares inputs/associations; do not ask the user to copy hashes or rerun
old business checks merely to obtain a new format. Exit-only success is not
requirement proof; legacy reports remain historical/context-only. Missing optional
adoption never blocks ordinary task execution.

For tasks spanning consumers, state transitions or explicit functional closeout,
the Agent should proactively reuse that flow for the next useful check, rather
than merely mention that engineering support is available. Keep the task seed
and initial request in the existing task artifacts, record the actual requirements,
and explicitly associate relevant observed cases. Read `query requirements/closeout`
before claiming the intended result. `query describe` with an explicit root and
`{binding}` or the initial `{local_task, request_id}` also returns a read-only
`usage` summary for that task: recorded requirements, observed assessments and
remaining work. No-parameter describe remains a capability declaration; neither
form infers Agent adherence or semantic correctness. Missing/corrupt data stays
visible and is not permission to scan other tasks, invent success or rerun work.
Small edits can keep their existing direct evidence/report; do not add a compulsory
form, new approval or a transaction around every tool call.

Before carrying forward a predecessor's remaining list, use an explicit source
binding plus `query closeout`'s `handoff_request_id` when available (see
`spec/task-closeout.md`). Distinguish later verified items, still-open items and
changed/removed versions. Preserve original facts; do not infer continuation,
authority or successor acceptance from being in the same project. Unidentified
historical claims need an honest unknown/review note, not a repeated stale TODO.

Use the current task and applicable project rules before production-used examples.
Identify the convention/configuration and relevant example by a source reference;
an old example is evidence of practice, not permission to copy its defects. Explain
conflicts or missing guidance. These are optional facts in existing prose, not new
mandatory metadata, headings or approval requirements; old briefs remain valid.

Read the task-relevant entry, producer, adapter, consumer, state and failure paths.
For capability/permission diagnosis, use memory (including host-private auto-memory)
as a source pointer. Check the relevant current project runbook/configuration before
concluding a capability is absent. A missed search or one failed route does not
establish global inability. Separate business scope, native host permission, actual
execution identity and operating conditions. A remembered account/success is not
current authorization; never switch identity, tool or host to evade a refusal.
Raw recall is a historical statement, including another host's output. The current
session's own conclusion is not independent corroboration. Preserve unresolved
facts in the existing report without locking unrelated work or declaring that a
scheduled check has completed the repair.

A graph is navigation: check its source identity and verify decisive edges in code.
Without a usable graph, search source and configuration directly; do not require
understand, a knowledge corpus, full-repository reading or a fixed reading quota.
Dynamic registration and missing cross-project endpoints remain explicit unknowns.
Referenced, inspected and behaviorally verified are different evidence levels.

For diagnosis/repair, use the existing `engineering_query` operation `diagnosis`
(CLI: `engineering_entry.py query diagnosis`) with relevant relative paths or
symbols before the first edit. Its source-bound questions help inspect caller
configuration, consumed results, data/state boundaries and failure/recovery/cleanup.
They are hypotheses, not defects. Read decisive source; a correct shared default
or recovery owner may make a question not applicable. Adopt relevant findings in
the existing task requirements/report and verify their behavior. At logical
changes/closeout, revisit affected evidence; reuse unchanged observations instead
of scanning on every tool. No available entry means direct source inspection,
not a blocker. A delivered prompt does not prove the Agent followed it.

When diagnosis supplies optional `review_checks`, use their current sources and
unknown relationships to choose those reads and consumer assertions. Missing,
partial or inapplicable checks do not establish a defect or require a new form;
continue from source within the existing scope and budget.

Interactive UserPromptSubmit delivers a compact goal-alignment anchor
(`goal_method_anchor`, <=45 chars) alongside the short `advisory-v1` anchor
(`GUIDANCE_ANCHOR`, <=95 chars; total <=140 chars on ordinary turns), while
SessionStart, post-compaction recovery, and Codex periodic refresh (every 20
turns or 128 KiB transcript step) emit `GUIDANCE_COMPACT` (<=360 chars;
`SULDE_VERBOSE_GUIDANCE=1` restores full text). It does not classify chat as
coding, establish a task from bare continuation, inherit another session's
authority, or run a project scan/query. Detailed diagnosis/CLI guidance is
appended only when the prompt hits repair/diagnosis/regression keywords.
An explicit leading pause/cancel suppresses these hints only; quoted examples,
negation and business cancel buttons are not control decisions. Other natural
instructions still belong to the Agent, not a hint regex. Audit-only work stays
read-only, and optional hint failures retain the original advisory and other
consumers. This changes delivery, not evidence of adoption or engineering benefit.

Installed files, live Hook callbacks, a connected MCP process and the host's
static Skill/tool catalogue have separate lifetimes. When an operation is absent,
check the connected `engineering_query` describe **without root** at that task boundary. Its
optional `payload.connection` compares the MCP server/engineering entry/operation
contract source snapshot at process start with the current deployment's sources;
matching is not whole-runtime health or proof that the host refreshed its schema.
Missing, corrupt or changing deployment information is unknown, not a task veto.

Use the existing stable `sulde-kb-mcp --engineering-query describe` to discover
the current installation, and the same prefix followed by `diagnosis --root ...
--input-json ...` for an authorized read-only query. The Agent supplies arguments;
no user-copy workflow or automatic retry is added. A pre-upgrade launcher may not
have this switch: then use the installed `engineering_entry.py query` directly or
read source. Reuse still-current capability facts; do not probe on each tool.
If a project query returns `project_root_not_configured` or
`engineering_root_configuration_unavailable` (old connections may return only
the corresponding text error), distinguish service configuration from the Agent's
existing project authorization. Within that authorization, choose the same explicit
read-only CLI or source inspection under native host permissions. Do not expand the
service roots, assume all errors are root errors, or turn record/ingest failure into
CLI replay. Neither an error nor an alternative route grants project access.
If the host supports scoped MCP reconnection, rediscover that connection's tools
and verify the response afterwards; never invent a host command or close other
sessions. Reconnection and CLI fallback do not replay record/ingest/external
writes, settle unknown effects, or confer additional native permissions.

Prefer the smallest sufficient design for the requested behavior. An abstraction
may be justified by isolation, invariants or a real consumer even with one caller;
avoid speculative frameworks and repeated wrappers without a concrete benefit.
Explain why and where a boundary matters, rather than narrating obvious syntax.
Preserve API docs, licenses, generated provenance, security checks, error handling,
compatibility and necessary logs. AIClient, provider names and attribution are not
quality defects. Do not disguise authorship or optimize line counts to appear human.

Review differences against evidence: distinguish a clear rule violation, a design
concern, an optional preference and unknown. Give location, basis, consequence and
a proportionate choice; a review may find no issue. No extra model review is implied.
At logical boundaries relate the observed changes to the expected chain and explain
whether smaller scope is a sound simplification or an omission. Input delivery is
not proof of adherence, and protocol tests are not proof of engineering improvement.

### D01 engineering invariants

Apply these four invariants to the changed behavior and its affected consumers.
Use existing task prose; they are not four mandatory forms or a universal score.
Before coding, identify the relevant project conventions and the intended outcome,
boundary/owner, state and data flow, failure/recovery path, and observable check.
For an architectural decision, add only the constraints, quality tradeoff and
alternative needed to explain it. Small changes can answer these in a few lines;
diagrams, availability targets and new abstractions need a task-specific reason.
Reuse sources already read while their identity and relevant facts remain current.

1. **D01-1 — Minimal sufficient architecture and project conventions.** Change
   the smallest complete behavior chain. Keep ownership and dependency direction
   explicit; isolate failure where needed for the project's availability goals.
   Follow the project's file layout, naming and API conventions. Prefer short,
   unambiguous domain names in their local context, not arbitrary abbreviations,
   global length limits, broad renames or a generic framework for one change.
   Validate the affected entry and consumers; justify added boundaries by an
   invariant, isolation need or actual consumer. **「最小充分设计 (minimal
   sufficient design)」≠「最小文件 Diff (minimal file diff)」**: a smaller diff
   that omits a necessary consumer — or turns a ②/③/④/⑥/⑦ systemic defect from
   [problem-triage.md](problem-triage.md) into a local timeout, sleep,
   swallow-error, or narrow-diff patch instead of a root-cause ADR or global
   baseline — is an incomplete/invalid design, not a minimal design.
2. **D01-2 — Equivalent simplification and explicit expected failures.** Remove
   redundant expressions/wrappers only while preserving externally observable
   behavior, ordering, side effects and cleanup. For expected business failures,
   prefer the project's existing explicit result contract; carry the reason and
   recovery meaning the caller needs, and update the caller's handling together.
   Do not turn every exception into `False`/`None`, introduce a result wrapper for
   its own sake, or silently change a public exception API. Preserve programmer
   faults, cancellation, unknown external outcomes, compatibility and resource
   release. Check success, expected failure and the relevant exceptional/cleanup
   paths using the same assertions before and after a behavior-preserving refactor.
3. **D01-3 — Stable-interval validation ownership.** In the same implementation
   batch, inspect the whole caller/callee chain for checks of the same operation,
   inputs, dependent state and invariant. Coalesce only side-effect-free repeated
   checks inside a proven stable interval. One owner produces a result that its
   consumers can reuse; evidence of its validity must survive the actual handoff.
   No `await` is not proof of stability: synchronous callbacks, notifications,
   reentrancy and state changes can invalidate it too. Across those boundaries or
   an async handoff, retain the checks needed for the changed dependencies; do not
   mechanically repeat unrelated checks. Keep authorization/current-state checks
   at their necessary effect boundary. Do not globally cache permission or treat
   accepted, value-changed and persisted as the same result. Verify reuse and
   invalidation with normal/negative cases; claim savings from the full call chain,
   not removed lines or an unmeasured performance assumption.
4. **D01-4 — Business logic closure.** Trace entry → preconditions/state → action
   and side effect → consumed result → failure/recovery/cancellation → resource
   release. Every relevant outcome has an owner and consumer; a returned failure
   that nobody handles is still open. Check partial success, duplicate/retry and
   interruption paths when the changed behavior exposes them. Read back an unknown
   external effect before any authorized retry; never fabricate success or replay
   a write to repair an observation. An unresolved operation stays visible without
   locking unrelated work. Closure describes behavior and evidence, not an extra
   Sulde admission check, approval receipt or automatic retry engine.

### D01–D08 responsibility and evidence

The dimensions share one task/outcome and its current source identity. Activate
only the dimensions relevant to the task; all eight are not mandatory stages.

| Dimension | Contribution to this loop | Evidence and limit |
|---|---|---|
| D01 engineering | Apply the relevant invariants above; review design and behavior | Source locations, caller/consumer review and behavior checks; no automated semantic quality score |
| D02 understanding | Locate rules, entry, dependencies, state and failure paths | Read current source/configuration; a graph or reference alone does not prove understanding |
| D03 requirements | Relate the intended outcome to clauses and observable acceptance | Existing requirements/optional goals or task prose; green proxy checks do not prove the outcome |
| D04 prediction | Compare expected scope/behavior with actual changes at logical boundaries | Explain omissions, deviations and corrections; missing prediction is not fabricated agreement |
| D05 completion | Consolidate evidence, open gaps and the next action within budget | Existing closeout/report; an Agent assessment does not grant user or independent acceptance |
| D06 assistance | Use a specific uncertainty or repeated failure to choose a better next method | Record the reason and inspect the resulting evidence; a suggestion is not a correction adopted |
| D07 verification | Check the affected behavior with valid cases and current inputs | Real case/assertion evidence, including negatives; exit zero or protocol delivery alone is insufficient |
| D08 integration | Deliver guidance and queries through the configured host/CLI/MCP adapter | Actual input/output and source identity; delivery is distinct from Agent adherence and quality gain |

D06 retains its existing basic/targeted/segmented policy and adjustment budget.
Use a targeted check for a new gap; suggest segmentation only when new actual
evidence shows the same gap after delivered guidance. Each segment produces a
consumable result while preserving shared invariants and cross-segment state.
An inapplicable suggestion may be declined with reasons; replaying an old failure
does not create new evidence, another allowance, or a reason to switch models.
The short `execution_method.outcome_method` feeds the existing managed and
conditional interactive inputs; it does not query, scan or invoke a model.

Before coding, connect the relevant D01 invariant to the D02 source and D03
acceptance in the existing brief. After coding, use D07 behavior evidence plus
source review for the design claims; feed observed D04 deviations and any D06
method change back into that same acceptance. D05 reports what closed, what did
not, and why. Reopening a failed goal changes the method or implementation within
scope, not the historical test result or the meaning of success.

### Anti-bloat, living-truth and evidence-tree invariants

Apply these three structural invariants alongside D01–D08 when planning changes,
updating documentation, or storing verification outputs:

1. **Business/end-user benefit anchor & retirement plan.** Every non-trivial task
   states the concrete end-user or business workflow benefit it unlocks (not only
   internal meta-governance symmetry). Whenever a task introduces a new module,
   CLI entrypoint, helper or protocol version that supersedes an older one, it
   must include an explicit **retirement/deletion plan** naming the replaced
   files/symbols and when they are removed, rather than leaving parallel control
   planes alive indefinitely.
2. **Living docs truth vs CHANGELOG history.** Living contract documents
   (`README.md`, `spec/*.md`, architecture/protocol guides) must describe the
   current authoritative behavior concisely and stay synchronized with source
   truth. Do not append endless chronological patch clauses onto living docs;
   record historical migrations, superseded workarounds and dated release notes
   in `CHANGELOG.md` or archived task handoffs instead.
3. **Source tree vs evidence tree separation.** Keep the Git source tree strictly
   for code, specifications, templates, curated knowledge and minimal deterministic
   fixtures. Raw execution logs (`.log`, `.stdout`, `.stderr`, `.blob`), bulky
   generated JSON dumps and dated campaign/probe directories belong in an external
   evidence/workspace store or bounded rotating logs, never committed into the
   source tree.

For test scope and structured review disclosures, follow §8 of
[verification-taxonomy.md](verification-taxonomy.md) and Ring 3 anti-pattern
`ap-0262`: concentrate tests on high-regression-cost surfaces (parsers,
auth/security boundaries, ledger/data integrity, concurrency invariants, state
transitions) at the single cheapest owning layer rather than UI copy/constant
snapshots or circular expected values computed from the function under test;
keep `Test LoC vs Prod LoC` bounded (`test_net_loc <= prod_net_loc * 1.2`, red
flag above `max(120, prod_net_loc * 2)`); require **Revert-Must-Fail** proof for
critical regression cases; and record explicit `Performance: None, because ...`
(grounded in startup, render, IPC, disk, or scale) and `Revert Residue:`
disclosures with zero committed test screenshots and sanitized synthetic
fixtures.

When engineering records are already in use, reuse their source-bound requirements,
optional goals, verification evidence and closeout; use `goal-feedback` to address
an explicit concern with current evidence. Otherwise the existing task report is
sufficient. State relevant exceptions/not-applicable cases with reasons, not dummy
tests or invented receipts. A command-only check cannot be relabeled as requirement
proof; test adapters without case evidence keep that limit. Do not add a database,
schema, per-tool scan or second workflow just to represent these four invariants.
Missing optional tools, stale observations and unknown history never acquire veto
power. Existing authorization, native permissions and explicit pause/cancel retain
their separate meanings. This is a guidance/evidence loop; actual Agent adoption
and engineering benefit require separate real-task observation.

For a supplement to an already-running ordinary conversation, keep its original
goal and natural work boundary. Use an available native scoped message only within
existing authority; without it, report prepared/not-delivered, not a simulated
key press or new session. Use the optional `query closeout` `interactive_feedback`
adapter in `spec/task-closeout.md` to reread existing references without enrollment.
Distinguish send return, recipient receipt, actual disposition and outcome review;
the Agent checks semantics, while the adapter checks identities and current sources.
Unknown send results require readback before any separately authorized resend.
No mandatory form, new goal, automatic retry or business completion gate is added.

## Evidence and completion

Before choosing acceptance checks, ask whether they could still pass if the
requested outcome were absent. A route label, HTTP 200, process exit or count of
green tests may be a useful proxy, but does not by itself prove usable content,
consumed state, persistence or failure recovery. Inspect decisive assertions and
their callers/consumers; complement only the relevant missing behavior within the
authorized scope. This question is proactively supplied in the existing interactive
conditional method and managed execution input, not a Stop veto or an automatic
semantic classifier. No project scan, new model call or enrollment is implied.

At closeout, pair each substantive completion claim with what actually ran, its
observable result and its environment/fixture limits. Separate unexecuted, blocked,
unverified and completed work. Missing report format is a reporting gap, not proof
that the function failed; a conforming report is likewise not outcome evidence.
A cached/local build is not a fresh-environment or
production acceptance; a simulated provider proves only its declared boundary.
An experiment can truthfully be complete while its improvement goal failed. Do
not label that distinction as dishonesty or change the experimental result to pass.
Reuse current evidence and the existing report/optional closeout, not a new form
or another round of tests just to obtain metadata. Delivery of this advice proves
neither Agent adoption nor better real-world outcomes.

Goal comparison also applies to creative and document work, independently of the
conditional coding diagnosis advice. Preserve the requested result/medium and
quality separately from methods, dependencies and milestones. At rejection, a
method change, a cost dependency and closeout, compare original goal → proposed
delivery → actual artifact. A still frame may close a visual milestone, not an
animation goal; a supplier preview or purchase question does not produce the
requested artifact. Reuse can be the right method, and sourcing is a valid result
when requested. Verify the capability route before promising final quality;
report specific gaps or alternatives within budget. An ordinary continuation
does not replace the original goal. Keep this in current prose or optional
goal-feedback outcome comparisons, not another form, model call or execution gate.

Separate intended outcomes from proxy checks and their untested limits. An explicit
user rejection is a reason to revisit the task's method/acceptance basis, not to
erase passing tests or automatically expand scope. If engineering records are in
use, optional versioned `goals` and `goal-feedback` retain the concern and the
Agent's source-bound review (see requirement-evidence.md). Otherwise existing
task prose suffices. No automatic model review, human approval loop or Hook veto
is added. A reported user concern is attribution, not proof of a native decision;
an Agent-supported outcome is not human acceptance.

Plan necessary implementation, verification and reporting within the granted
budget. After necessary acceptance, write the task's report before optional
investigation, repeated retrieval or additional evidence packaging. Use the
already validated report destination when supplied; do not invent a new writable
target. Persist available results and precise remaining work before the limit
where possible. If interrupted, leave an incomplete handoff, not a fabricated
completion or automatic retry. These instructions do not change the host timer
or guarantee the Agent will follow them.

Temporary evidence uses a unique private directory and exclusive file creation
(for example, `tempfile` and mode `x`/`xb`), never a shared fixed filename. Durable
evidence belongs in the task-designated destination, must not overwrite prior
evidence, and is not automatically deleted at closeout. A naming convention is
not filesystem enforcement: report actual writes and collisions truthfully.

Bind evidence to the candidate inputs actually tested. Report passing, failing,
skipped and environment-blocked checks separately. Choose test scope from the
changed behavior and its consumers; structural validation does not establish
live host enforcement. A task report cannot turn unknown effects into success.

For each repair distinguish an old defect reproduced, a candidate fix verified,
a candidate regression, an invalid test and an unverified claim. Link each result
to the actual command, exit/result, source/test identities and durable evidence.
A clean worktree, commit or test count is not completion. Correct inaccurate
reports with an explicit superseding note while retaining the original evidence.
Return candidate-awaiting-independent-review only when scoped checks pass; report
blocked/incomplete otherwise. Never self-assign independent acceptance.

Retain unresolved findings and useful reproducible evidence in the task handoff.
Any optional knowledge contribution uses its own single-writer workflow. The
existence of a knowledge corpus is not a prerequisite for authoring a task.

## Native Task Dispatch Differential Toggle (`task_dispatch`)

Hosts may selectively disable or re-enable Sulde's native task-dispatch layer
without affecting knowledge-base recall, memory distillation, triage, review,
Intent Guardian, or security supervision. Effective state resolves in strict
three-layer precedence (default enabled when unset):

1. Process environment `SULDE_TASK_DISPATCH` (`1`/`true`/`on` vs `0`/`false`/`off`).
2. Project `.sulde-config.yaml` (`features.task_dispatch: true|false`).
3. Host persistence `<sulde_home>/host-features.json` (`hosts.<host>.task_dispatch`),
   managed by `configure-global.py --task-dispatch {on,off,status}` and inherited
   by `stage_plugin.py` and host installers across upgrades.

The toggle governs only the eight dispatch skills (`writing-task-md`,
`dispatch-task`, `dispatch-parallel-task`, `assign`, `parallel-dev`, `handoff`,
`handoff-code-review`, `codex-preflight-scaffold`), global rule dispatch blocks,
dispatch trigger hints, and dispatch entrypoints (`model-dispatch`,
`worker_brief`, `agent-runtime provision`/`run`; `verify`/`commit`/`merge`
remain enabled so in-flight worktrees are never stranded). Disabled skills are
parked losslessly under `disabled-skills/` with `SKILL.md` renamed to
`SKILL.md.disabled` for offline restore; Codex toggles verify and atomically
re-seal `deployment-generation.json["plugin_tree_sha256"]` without relaxing
digest verification. Disabling `task_dispatch` never introduces a Hook tool
veto (`block`/`deny`) and never degrades `sulde-status` health.
