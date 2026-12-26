---
name: intent-guardian
description: Align a user's real intent with Agent execution and supervise downstream Skill, MCP, tool and external-write actions. Use for subjective editing (résumés, writing, design), ambiguous acceptance criteria, repeated corrections, "not what I meant" feedback, previously recorded preferences being ignored, high-impact MCP work, or any task where human–Agent misunderstanding could cause drift.
---

# Intent Guardian

Sulde aligns the task and offers advice. The Agent asks the human before effects outside existing authorization; the native host owns sandbox and permission enforcement. This boundary applies to every Sulde supervisor: Hooks, Git checks, Skill registration, MCP, memory/KB and managed Agents. No supervisor may grant, deny, rewrite, replay or terminate user work because of its own policy conclusion or ledger state. Explicit human pause/cancel and native host permissions remain binding.

## Understand the task

Summarize the intended result, constraints and observable acceptance in the existing task artifact. Reuse the user's explicit instructions across turns. Ask a concise question only when a missing decision changes the work. Routine tasks do not require creating, activating or unlocking a Guardian contract.

Keep the original outcome/medium and quality separate from methods, dependencies
and milestones. At user rejection, a method change, a new cost dependency and
closeout, compare original goal → proposed delivery → actual artifact. Classify
the result as fulfilling, intermediate, a substitute or unverified. A continuation
does not replace the goal; an explicit user change belongs in the current task
version. Validate a capability route before promising its final quality. A still
image does not establish an animation, and a purchase proposal is not a generated
artifact. Asset/code reuse can be a valid method; sourcing is itself a valid result
when requested. Optional alternatives must not silently take over the task or
halt independent authorized work. Record concrete gaps in the existing report;
do not require enrollment or infer success from acknowledging feedback.

Before implementation, use the engineering knowledge base when repository instructions call for it. Read original evidence, respect current task scope, and preserve unrelated changes.

For coding tasks, read the relevant D01 engineering invariants and D01–D08 mapping
in `spec/task-authoring.md` (or `runtime/spec/task-authoring.md` in a Codex plugin).
Reuse unchanged evidence already read. Connect project conventions/minimal design,
handled expected failures, stable-interval validation ownership and business logic
closure to the intended outcome in the existing task prose. After implementation,
review the affected consumers/recovery paths and actual behavior evidence; guidance
delivery or green proxy checks do not establish that outcome. Missing optional
records/tools do not create a new approval or installation prerequisite.

When the user rejects a result, identify which intended outcome remains unmet;
distinguish an actual defect, preference clarification and scope expansion. Revisit
the method and acceptance basis, not just the wording or the same proxy tests.
Keep passing factual checks intact while reporting the unresolved outcome.
An Agent's revised assessment is not a human acceptance receipt.

If the task uses engineering records, the existing requirements definition can
include optional `goals`; `engineering_record` operation `goal-feedback` records
a source-bound `concern` or `review`. Read `spec/requirement-evidence.md` in the
source tree (or `runtime/spec/requirement-evidence.md` in the plugin) when using
this operation. A review cites current evidence and explicitly names the concern
receipts it addresses. Query `closeout` before reusing a completion claim. Without
this optional entry, keep the same distinctions in the authorized task report;
do not create an approval or installation prerequisite. Do not copy raw prompts
or private business documents into shared knowledge merely to record feedback.

During execution, compare the intended outcome and preserved state at relevant
logical boundaries. An exit-zero command can still lose configuration or return
an unusable result. Record that concrete concern through the available engineering
issue entry, with bounded evidence references and the actual task/recipient identity;
use the existing task report when that entry is unavailable. Distinguish execution
failure, outcome mismatch, missing verification and observation failure. A suspected
cause stays unverified until compared with the relevant source and behavior.
Read pending issues for the exact current task before reusing a completion claim.
Within existing authorization, inspect and address them, or record a reasoned
disposition. A send receipt proves neither processing nor correction; cite actual
result checks when assessing a repair. Unknown external effects require readback
before any authorized retry. No issue, receipt or unavailable observer adds a gate,
silently expands scope, or permits another session to decide for this task.

## Confirm before calling tools

Assess the actual target, data, effect and reversibility before constructing the tool invocation. Optional local analysis is available through `python3 <runtime>/scripts/kb/guardian_advisory.py preflight` with a tool payload on stdin; its signals are advice, not a complete shell/MCP security classifier.

Routine reads (including SSH logs/status), searches, ordinary local edits/tests, Git and file transfer within the user's existing scope proceed under normal host permissions. SSH, SCP, MCP, unknown syntax or a previous incomplete record alone is not a reason for another question.

Ask for authorization not yet present for:

- irreversible or broad deletion, destructive overwrites or data removal;
- production service/configuration/data changes;
- publishing, sending to people, purchases or persistent costs;
- exporting credentials or private data to a new recipient;
- security/permission changes or expansion beyond the requested scope.

Context matters: a disposable test container, local test HTTP request or local executable bit is not automatically a production change. A local file can still be sensitive; a familiar transport can still carry a risky payload.

Explain the exact object, change, consequence and recovery option. Prefer a native confirmation surface that the current host actually exposes and whose tool contract permits this use. Native command/filesystem/network approval covers the requested operation or permissions; a cached permission grant is not a new business or spending decision. Ask only about unresolved scope.

For business choices, use a permitted blocking confirmation when available. An options-card tool that returns immediately is an asynchronous question, not proof that the human answered. If only an asynchronous card or no suitable native surface is available, keep the full question and pending decision in the existing task/report and readable conversation, with continue/cancel choices. The user can reply normally in the same conversation later; do not require copied tokens or a new terminal. Do not switch modes, invent unsupported parameters such as `isBlocking`, or run unrelated commands merely to obtain a prompt.

Silence, a timeout or a default selection is never approval. A lifecycle-only dismissed, cleared or disconnected notification without an explicit decision does not establish user cancellation. Explicit user refusals or pause/cancel decisions, including native Deny/decline/cancel, and host execution denials stop the corresponding operation. Do not re-ask the same decision, change surfaces or retry to evade a refusal; continue only authorized work independent of the refused operation or permissions. An explicit later user instruction may revise the business decision, while current native permissions still apply. Before consuming a late reply, check the current target, version and cost/scope. Do not poll, repeatedly prompt, or add an approval ledger just to keep a card visible. A host's cleared-request notification alone is not a human decision receipt.

A valid existing instruction or answer covers the same target, content and effect without another Sulde approval. If that scope changes, ask about the change. User cancellation or pause remains binding. The host may independently require its native filesystem/network escalation; explain that requirement rather than attributing it to Sulde.

## Advice and records are not authority

PreToolUse may add bounded risk context, but it runs after the Agent has initiated the call. It cannot replace the Agent's prior question or guarantee that a noncompliant Agent asks. Codex Hook `permissionDecision: ask` is unsupported; never emit it, forge Allow or change the host's permission policy.

No Sulde supervisory entry has a contract admission dependency. Pre/Post/Stop, Git checks, Skill annotations and managed-run observations follow the same rule. Missing callbacks, historical unknown effects, unreadable ledgers, memory readiness, locked state or observer failures do not prevent the next operation. Keep these facts visible. Do not convert unknown to success, delete history, or replay a write merely to repair telemetry. Verify an ambiguous effect before retrying it.

No separate human-release executor or opaque digest unlock is part of the ordinary workflow. Legacy management APIs may still validate their own transactions, but they do not authorize native tools and are not task prerequisites. Do not ask the user to repair or copy control-plane tokens.

Skill begin/end annotations and memory annotations are optional audit enrichment, never an execution prerequisite. A recording failure is an observation gap; it does not require a second authorization. Never claim a generated prompt, Hook observation or synthetic test is a real human decision.

## Close the task

Report the actual change, verification evidence and unresolved limits. Real input/storage failures and failed tests stay failures of the specific operation; do not convert them into a global task lock or a fabricated success. Source tests do not prove that an installed plugin or an existing host registration has migrated. Test real native delivery separately, and identify real options-card click acceptance as unobserved until a human performs it. Preserve useful new findings in the authorized handoff; follow the repository's single-writer knowledge discipline.
