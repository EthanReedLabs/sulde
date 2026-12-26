# Optional report evidence adapter

`scripts/kb/report_evidence.py` adapts explicitly requested D07 command evidence to
the existing `sulde-worker-report-v1` line. It does not change report acceptance,
grant permissions, start models, select tests, retry, or infer business completion.
Managed execution inputs supply the prefix bound to the current task and ledger.
The current run comes from `SULDE_MANAGED_RUN_ID`, supplied by the execution backend.

Append to that prefix:

```
run --input src.py --input test_src.py --timeout 30 -- python3 -B -m unittest test_src
show .codex-agent/report-evidence/check-<unique>/receipt.json
```

The first operation executes exactly that argv once via `verification_plan.run_v3`;
the second only rereads existing evidence. Use only checks already permitted by the
task/native host, and keep their budget inside the remaining run budget. Do not
rerun completed checks merely to obtain this format. Without structured observations,
retain the existing reporting path and disclose missing evidence instead of guessing.

The adapter returns a ready `report_line` only for a complete zero-exit observation
with unchanged declared inputs and matching plan, log, task binding and current run.
Unavailable, failed or stale evidence has no success line. Keep returned failure
facts; a zero provider exit still cannot override the existing report failure rules.
`show` never reconstructs a lost receipt or silently changes the originating run.

Before exposing a line as ready, the adapter invokes the unchanged report parser
on a minimal report. Some successful argv cannot be represented by v1 (for example,
literal `exit 1` in a successful shell conditional is interpreted as a failure by
that parser). Such results keep `execution_status=passed`, the receipt and exit code,
but return `status=unrepresentable`, `report_line=null` and format diagnostics.
Missing parser observation returns unavailable. Neither case retries the command
or relabels actual execution as failed; do not repeat it merely to change formatting.

Field meanings:

- `candidate_sha256`: canonical ordered declared input path/content hashes; not an
  automatically proven repository/dependency closure. Use the same declared input
  set for all checks in a report. Source changes invalidate readback.
- `execution_binding_sha256`: the existing frozen task envelope, cross-checked
  against the requested event of the current run. This conveys no authority.
- `environment_sha256`: the environment passed to the D07 child (with its existing
  bytecode setting), not the child's complete toolchain or remote environment.
  Raw environment values are not published; command outputs may still be sensitive.
- `command_sha256`: UTF-8 SHA of the rendered exact argv command (no newline);
  it is intentionally distinct from D07's canonical JSON argv hash. No command
  is recovered by matching words in logs, comments or a model response.
- `count=1`: one command execution, **not** the number of passing test cases.
  `show` has `execution_count_increment=0`; it must not double-count prior work.

Artifacts live in unique private `.codex-agent/report-evidence/` subdirectories;
plans and D07 pending/terminal evidence remain intact. There is no automatic cleanup
or rewriting of old v1 reports. Hashes detect changes relative to references; this
is local evidence, not a signature against a malicious actor who rewrites every
related artifact. Scope and semantic correctness still need independent review.

This adapter requires readable local files and the existing D07 execution boundary.
Native Windows, outer-host forced termination, and real Agent adoption remain
separate acceptance dimensions; a local simulated provider does not prove them.

## Ordinary interactive tasks (optional, no managed session required)

The same helper accepts `--task-input <project-relative JSON>` instead of the
three managed binding options. The JSON is exactly an existing query-receipt
input: `{binding, request_id}` or `{local_task, request_id}`. The latter uses the
unchanged `sulde-local-task-v1` seed and **initial** request ID from
`engineering_entry record requirements`. Recover a lost first response with
`query receipt`; do not invent a native session, Git repository or run ledger.
The Agent prepares these files and calls the entries; the user need not copy
digests or provide an extra Sulde approval. Native host permissions still apply.

Example after recording the authorized task's requirements and saving its
query-receipt parameters in `check-context.json`:

```
python3 -B <runtime>/scripts/kb/report_evidence.py --root <project> --task-input check-context.json run --adapter unittest --input SPEC.md --input value.py --input test_value.py --timeout 30 -- python3 -m unittest test_value
python3 -B <runtime>/scripts/kb/report_evidence.py --root <project> --task-input check-context.json show <returned-receipt>
```

The requirements receipt must exist in this physical project's immutable store.
Wrong task/workspace, missing request, corrupt history, or mixed managed/local
options cannot initiate a check. No binding is borrowed from another session.
Artifacts use private `.ai-workspace/engineering/checks/check-<unique>/` directories.
The D07 producer, pending/terminal records and source/log checks are unchanged.
The helper is not an execution authorizer, retry scheduler or new ledger.

Local output uses `sulde-interactive-evidence-v1`, `report_line=null`, the actual
task binding, original requirements receipt digest and `{path,sha256}` reference
to the v3 evidence. `ready` means the declared command completed successfully
against unchanged declared inputs, **not** that requirements or review passed.
`count=1` counts one command, never test cases. `show` performs zero executions
and zero writes; an existing task receipt is not an approval for future commands.

Use `--adapter unittest` only with an explicit `python -m unittest ...` argv.
It preserves actual case/assertion observations; associate the returned evidence
with a specific requirement ID/version/case/assertion via the existing
`record requirements` CAS operation, then `query requirements/closeout`. Nothing
auto-associates cases or infers their semantic relevance. Other languages/tools
use the default `exit-only` adapter: real command evidence is available, but case
and assertion coverage stays unknown and cannot complete D03 requirements.

Do not rerun earlier Flutter, device or other business checks solely to obtain
this schema. Existing arbitrary reports remain historical/context-only evidence;
they are not converted into collector-observed v3 facts. Query missing data as
unknown and use this optional path for the next already-authorized check. The
managed v1 report prefix/parser and its required run identity are unchanged.

Seed recovery in a Git checkout reuses the existing bounded readonly
`git rev-parse` common-directory discovery; it does not launch the check/provider.
Save the returned explicit binding/request for repeated show operations to avoid
that discovery entirely. Non-Git seeds and explicit bindings need no Git process.
