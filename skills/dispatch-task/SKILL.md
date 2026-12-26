---
name: dispatch-task
description: Generate host-appropriate task-start instructions for Claude Code or Codex. Use for a “给 Dev 发送” block, task signing/amendment, or when an Agent continues an existing task. Codex dispatch defaults to task-only text; model/reasoning tier advice is optional and only given on explicit user request.
---

# Dispatch Task

Default Codex dispatch contains only the task instruction and acceptance requirements. Keep the
target session's current model and reasoning configuration without showing selectors, model names,
capability checks, or a “no switch needed” preamble. Unknown model state does not block dispatch.

## Resolve the target

1. Read `capability_tier` from the task: `light`, `balanced`, or `deep`.
2. Resolve the provider of the **target execution session**, not the coordinator's machine:
   - use the user's explicit `Claude Code` or `Codex` statement first;
   - when sending to the current session, use the current host;
   - when unknown, ask which host will execute the task and emit no dispatch block.
3. Do not inspect the current model/reasoning for ordinary Codex dispatch. Only collect that
   information if the user explicitly asks for model advice; omit unknown current-state arguments.

Installing another CLI is not evidence that it owns the target session.

## Dispatch an outcome, not a test round

For implementation/repair handoffs, include a bounded continuous-execution
agreement in the task: frozen scope and acceptance, baseline/candidate identities,
expected impact, evidence path, budget and genuine stop conditions. Read
`spec/task-authoring.md` in the source tree (or `runtime/spec/task-authoring.md`
in a Codex plugin) for the full agreement when authoring or amending that task.

The executor continues authorized fixture repair → defect/fix verification →
actual entry checks → affected regression without waiting for a new “continue”
after each stage. Updates are not approval gates. For fault-injection work, valid
normal controls precede injection; use identical assertions on old and candidate
code. Distinguish fixture failures, old defects and candidate regressions.
Do not impose injection on documentation-only tasks or run full suites by default.

Two attempts without new evidence trigger a change of diagnostic method, not
another identical run or automatic handoff. Pause only at the agreed stop line,
budget limit, genuine blocker, or a needed authority/scope decision. Preserve
explicit audit-only/tests-only restrictions. A continuation must explicitly amend
an earlier “stop after this test” instruction before proceeding beyond it.
Reuse D06 basic/targeted/segmented and its current budget: target a new gap first;
segment only with new post-guidance failure evidence, preserving shared invariants
and a consumable result per segment. No model change or extra call is implied.

Request one consolidated independent review once scoped evidence is ready;
collect related blockers together rather than issuing one micro-task per finding.
Give the original requirement, frozen inputs and consumers first; the reviewer
seeks counterexamples before reading the author's explanation, then checks the
final candidate, source attribution/proof assumptions and who actually did what.
Do not auto-accept, widen authority, or add unrelated discoveries to completion.
If an old renderer omits this agreement, append it to the task prose rather than
requiring a runtime upgrade merely to dispatch.

## Render the instruction

For a Git task, reuse its assigned branch/worktree on continuation. Include the
resource owner and closing action in the existing task/report: inspect tracked,
untracked and ignored files, commit verified in-scope changes or preserve unique
evidence outside the disposable worktree, verify the commit's actual integration,
then remove the task worktree/branch within the authorized scope and read back both.
Reports or probes created after a commit/merge still need this disposition.
Use the existing `release-completed-workspace <integration-worktree> --workspace
<task-worktree>` and `finalize-workspace-cleanup --record <record_path>` as optional
non-authorizing observations/checkpoints. No contract/session mapping is needed.
The Agent obtains record_path from output/report; never ask the user to copy it.
An old/unavailable helper falls back to ordinary Git and the existing report,
not an installation, unlock or new session. A pending/corrupt record does not
stop other work. Do not blindly replay a removal after interruption: re-read
files, refs and worktree registration and continue only the remaining action.
Never force-delete late files or another task's active branch to get a clean result.

Keep the intended outcome separate from proxy checks. When a task has unresolved
user feedback, carry its task/goal version, the specific gap and the next method
change into the handoff; passing the same checks is not a disposition. With an
engineering mapping, use optional `goals` and `goal-feedback` as documented in
`spec/requirement-evidence.md`; otherwise use the existing task prose. Do not
require a new approval, model call or report format merely to track the feedback.

Preserve the requested artifact/medium and quality when changing a method or
dependency. At rejection, a method/cost change and closeout, compare the original
goal, proposed delivery and actual result; distinguish intermediate work and
optional substitutes from fulfillment. Continuation is not a goal change. Reuse
can be a method, and procurement can be the goal when explicitly requested;
neither a purchase proposal nor an acknowledged correction proves generation.

Carry current unresolved issue references and the expected preserved behavior in
the existing task prose. At relevant change/verification boundaries, the executor
records concrete outcome mismatches through the available engineering issue entry
or the task report. Bind routing to the actual recipient and task/version; sharing
a project does not share a task. Delivery, disposition and outcome verification are
different facts. Continue scoped repair and actual-result checks without waiting
for a new task after every failed check; retain unrelated findings as follow-ups.
An issue is advice/evidence, never a new approval or execution prerequisite.

Ground the task in applicable project conventions and relevant production examples,
not a universal style score. Describe the entry/producer/consumer chain and known
gaps proportionately; no fixed reading quota, mandatory graph or additional model
review. Existing prose is sufficient: do not add required brief fields. Ask for
minimal sufficient design and evidence-based difference review, preserving licenses,
attribution, API docs and necessary safety/error handling. See the engineering
section of `spec/task-authoring.md`; source references are not proof of reading.
For coding tasks, use its four D01 invariants and D01–D08 responsibility mapping
to connect the relevant source, intended outcome, affected consumers and evidence.
Include expected-failure handling, stable-interval check ownership and recovery
closure where applicable. Keep this in existing prose; no new fields, all-eight
checklist or machine quality score. Reuse still-current evidence already read.
Consume optional diagnosis `review_checks` against their current sources;
missing checks mean direct source inspection within scope, never a task lock.
Report-format gaps and functional failures remain separate; green tests and
delivered guidance alone do not establish the intended result or Agent adoption.
For consumer/state/functional-closeout tasks, proactively reuse the ordinary
local-task evidence flow described there for the next authorized check. Keep its
identity in the existing task artifacts and read task-bound `query describe`
usage plus requirements/closeout; do not leave available capability as the only
claim. The Agent prepares inputs and relevant case associations, with no extra
user form or approval. Missing optional support falls back to direct evidence.

Use the stable launcher:

```bash
SULDE_MODEL_DISPATCH="${SULDE_HOME:-$HOME/.sulde}/bin/model-dispatch"
"$SULDE_MODEL_DISPATCH" \
  --provider <claude|codex> \
  --tier <light|balanced|deep> \
  --task <task-path>
```

Do not use `--fresh-session` for an amendment or “继续原任务”.

Paste the renderer's stdout verbatim beneath “给 Dev 发送”, then append task-specific prose.
An older installed renderer may still emit model controls. For ordinary Codex dispatch, do not
forward that legacy preamble: write the task path/content directly and preserve current settings.
Do not modify immutable caches or require an installation merely to format a task.

## Explicit model advice only

Only when the user explicitly requests model advice, add `--model-advice` and the available
`--current-model`, `--current-tier`, and `--current-effort` arguments. `--required-effort` is valid
only in this advice mode. A task's capability_tier alone is not such a request.

The current default mapping is:

| capability tier | Codex model | minimum reasoning |
|---|---|---|
| `deep` | `gpt-5.6-sol` | `high` |
| `balanced` | `gpt-5.6-terra` | `medium` |
| `light` | `gpt-5.6-luna` | `low` |

If that exact model is unavailable in the target account, select the same tier or higher from the
target Codex `/model` picker. Preserve a current model/reasoning pair that already meets the floor.
`xhigh` and `max` are reasoning levels, not model names.

Only advice-mode Codex output may use `/model` and `/reasoning`. Codex 派单禁止出现 Claude
model families, Claude thinking phrases, `/mode`, `/assign`, `/clear`, or `ralph-loop`.

## Verify

Before sending, confirm:

- the task file still stores only `capability_tier`, never a provider model name;
- the rendered provider equals the target session provider;
- ordinary Codex output contains no model/reasoning advice or readiness preamble;
- explicit advice output matches the target provider;
- a continuing task stays in the same session unless the user explicitly requested a fresh one.
- a repair task covers continuous execution through its review point, with bounded
  retries and explicit stop conditions rather than user-mediated per-test rounds;
- claims separate old defects, candidate repairs and invalid tests, and reference
  the tested inputs; unrelated follow-ups do not silently expand acceptance.

If advice-mode rendering is unavailable, report that limitation without inventing selector commands.
Ordinary task-only dispatch can proceed without the renderer. This skill controls interactive
handoff text, not model selection by managed background Agent runtimes.
