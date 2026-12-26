# Verification plan v2 and test evidence v3

`verification_plan.plan(changed_paths, consumers, requested_risk)` is pure. Shared
protocol/runner changes and unknown consumers cannot be downgraded by file count;
documentation and Skill/prompt changes get explicit non-code validation targets.
Output is `sulde-verification-plan-v2`, with reasons, selected targets, scope and
`reuse=unsupported`. It does not execute tests or infer a complete dependency graph.

## Repository suite planning

`scripts/kb/test-evidence.py plan` selects tests for its own Sulde source root;
it does not retarget an installed copy to an arbitrary business project. Its
repository map and filename candidates are declared coverage, not a semantic
dependency-closure proof (`consumer_coverage` states that limit).

Implementation breadth excludes companion tests and prose from directory/file
thresholds. Those paths remain in the plan and still contribute their mapped
checks. Unknown executable inputs, protected runtime/permission/install prefixes,
broad implementation changes and an explicitly requested refactor retain full
selection. A finite test list does not prove the intended behavior was satisfied.

The existing v2 input policy now includes `spec/` and uses
`source-dependencies-fixtures-v2`. Its new digest may cause a one-time miss for
older records; history is not rewritten or upgraded to success. Code, fixtures,
dependencies, interpreter/environment and runner bindings, expiration, complete
success requirements and log validation remain conservative. This does not add
per-module/cross-root reuse, ordinary v3 reuse, execution authority or new cleanup.

## Read-only factual assembly

`engineering_entry query verification-plan` now calls `assemble(root,params,budget)`.
Keep the existing `paths`, `consumers`, `risk` inputs. An explicit `binding` can
select the latest requirements receipt, or `definition` can supply the same-bound
requirements. Optional `checkpoint={prediction_version,trigger}` reads the current
D04 node without recording, rebinding or reopening a prediction. D02 consumes the
same binding/paths and optional baseline/graph/fingerprints. No graph or native
host is required. `plan_from_facts` remains a pure selector over these observations;
the original `plan` and v3 executor are unchanged.

The additive `assembly` (`sulde-verification-assembly-v1`) contains context,
requirements, optional checkpoint and `sulde-engineering-read-set-v1` snapshot.
Changed paths from the baseline/node expand the selection; graph edges remain
inferences. Shared protocols and unregistered consumers retain full scope. Missing,
partial, unreadable or stale impact observations cannot support a narrow scope.
Required evidence gaps suggest their declared cases or explicitly need a mapping;
supported requirements do not add **extra gap tests** (`not_selected` explains why).
They never remove the original changed-path tests or enable ordinary v3 caching.
Scope is advisory, consumer coverage remains declared-not-proven, and semantic
closure is not claimed. A missing definition is unknown, not an empty complete task.

Composition has one caller-owned EvaluationBudget and a context-local read set.
Each successfully read file's bytes are reused only within this query; each Git
probe is sampled once and checked again at publication. File identities, type,
link count, size, mtime/ctime and observed directory membership are checked after
all domains have run. A changed clause dependency retracts that clause's support;
history-directory drift retracts the whole affected domain. Unknown observations
and cancellation are not successful empty snapshots. The manifest uses hashed
root keys and relative paths, content digests and domain provenance, never raw
contents or private absolute paths. It reports read counts/cache hits, not Token
savings. This is optimistic metadata/membership revalidation, not an atomic
filesystem snapshot or a guarantee against an adversarial OS or later writes.

Standalone D02/D03/D04 readers retain their original content rechecks. No global
cache, observer queue, Hook hot-path scan, new ledger, authority or automatic test
execution is added. Managed prompt guidance points to this same optional pull API;
scripted provider delivery tests do not prove a real Agent chose to use it.

An explicit `review_checks=true` additionally calls the current `diagnostic_chain.query`
with D02's same `binding`, `paths` and `symbols`, inside this same budget and frozen
read set. Missing or false leaves the original query unchanged and adds no diagnosis
scan. The option is a boolean; a supplied assessment/projection is rejected.
The current diagnosis is retained as `assembly.diagnosis`. Source or membership
drift at the final read-set check retracts its questions, relations and review items.

The plan's `review_checks` retains the source-bound `sulde-review-checks-v1`
projection (at most six items, partial coverage and actual omission count), validated
against the diagnosis's current source identities. `review_status.status` remains
`needs_source_review`. Each `review_gaps` entry links its `check_id` to
`evidence_needed` and existing selected `targets` declared for its source paths.
`target_basis=declared-not-proven` means those targets still need inspection for
consumer-result, normal, counterexample, recovery or source-context assertions.
Every source without a selected declared target appears in `unmapped_sources` and
keeps `needs_mapping=true`, including a partially mapped multi-source check.
Mapping never answers the question, executes a command, adds a target, certifies
consumer ownership or changes risk. Record actual checks in the existing task or
evidence workflow. An empty projection remains partial; it is not a clean result.

An older producer without the field, an unavailable diagnosis or an invalid
projection yields `review_status.status=unavailable`, empty candidates and an
explicit reason (`producer_not_provided`, `diagnosis_unavailable`,
`source_changed_during_assembly`, or `invalid_review_checks`). A non-located
diagnosis without a specific reason uses `diagnosis_not_located`. Budget exhaustion
retains the existing public observation-error semantics; it cannot publish a green
plan or authorize a fresh budget, broader scan or test execution. The pure `plan`,
ordinary assembly and v3 runner contracts remain unchanged.

`verification_plan.run_v3` is called by the existing `test-evidence.py` explicit
v2-plan path. Inputs: explicit project root, binding, argv, relative cwd, declared
input paths, adapter (`unittest` or `exit-only`), timeout. It runs this project's
command, never silently substitutes the Sulde suite. It writes a pending record,
an exclusive log and a terminal `sulde-test-evidence-v3` record in the explicitly
selected evidence root. Inputs include selected tests, spec/template/validator
files supplied by the plan and the actual collector's implementation digest.
Before/after input hashes must agree. Ordinary v3 does not claim input closure
or enable success caching. stdout is output evidence, not an instruction.
The actual unittest child reports its Python version/implementation/platform,
interpreter content digest and one aggregate effective-environment digest before
tests run. No private executable path, raw environment or per-secret hash is
published. This is not dependency closure; exit-only commands report unknown.

For Python unittest, the child uses a real TextTestRunner result collector and
records actual case IDs/outcomes (pass/fail/error/skip). A scoped observer records
assertEqual/assertNotEqual/assertTrue/assertFalse invocations and hashes of values,
not raw values or inferred semantics. Other assertion forms remain unobserved;
clause association names the method and expected digest explicitly in D03. Other commands
record exit code with case coverage unknown. Timeout/failure/no-case remains
non-passing or unverified. A process exit 0 alone cannot support a requirement.

Consumer inventory: test-evidence record listing and retention (v3 recognized,
strict v2 reuse unchanged, mixed v3 identity conservatively disables v2 reuse);
event_observer normalized outcome/case count; D03
identity/input/log validation; D05 consumes only D03; CLI/MCP and staged runtime
exercise this exact producer output. Legacy v1/v2 are not rewritten or upgraded.
Corruption and pending records cannot fall back to an older green receipt.

## Bounded case collections

The collector preserves small inline collections (up to 24 KiB) and publishes larger
ones as `sulde-test-case-collection-v1`: `cases=[]`, `case_count`, `tests_run`,
`collection_complete`, `case_coverage`, execution environment and a `case_pages`
index. Each immutable `sulde-test-case-page-v1` holds up to 250 cases / 48 KiB.
There are at most 128 pages, 20,000 capture events and 6 MiB of captured case data;
these are storage limits, not increased engineering query budgets. Each page is
bound by content digest, byte length, count and disjoint sorted SHA-256 case-ID
ranges. Case IDs and assertion value digests remain local evidence, not prompts.

The v3 terminal record references the collection using `cases_ref={path,sha256}`
instead of embedding the entire index; inline `cases` remains for old/small runs.
D03 verifies the reference, index and selected page, and includes both files in
query-wide revalidation. The index (64 KiB) and page (declared bounded byte length)
limits apply before reading or debiting the shared byte budget, including during
revalidation. Pages are relative to their collection's run directory,
opened using the existing no-symlink source reader. Missing, corrupt, overlapping,
changed or incomplete collections cannot support a requirement. An absent case
never means it passed. The observation adapter uses the recorded case count for
display; it does not infer assertion coverage or validate all pages as successful.

Pages are published before their exclusive final index. Capture/page budget
exhaustion retains recorded facts but reports `collection_complete=false` and
unknown coverage. Publication failure is not a successful test-evidence record;
the log/pending facts remain. Differing observations of the same case ID retain
the stronger negative observation and mark the collection incomplete, rather than
claiming that deduplication preserved all assertions. Identical duplicates can be
deduplicated. Small, old inline records remain readable under their
existing validator identity; old readers see no cases in new paged records and
cannot turn them green. No v2 reuse rule, query output limit or cleanup whitelist
changes. Collections and pages are original evidence, never derived GC targets.

## Explicit fixed projection adapter (D07-B)

Only `reuse_mode=sealed-python-macos-v1`, `reuse_target=requirement-projection-v1`
and `adapter=projection-assert-v1` select the additional execution path. The exact
argv is the current Python, `-S -B`, the bundled `sealed_projection_driver.py`,
and the sole declared relative fixture. `cwd` is the project root. The fixture
uses `sulde-requirement-projection-fixture-v1`, exactly the normal, counterexample
and version-change cases. They call the same pure reducer used by D03, not a
second implementation. No arbitrary command, plugin or test discovery is accepted.
The producer remains a v3 record; `test-evidence.py run --plan-file` and the
explicit `run-isolated-tests.py --sealed-plan` consume the same implementation.

The initial runtime is the **already-selected macOS CPython 3.10**, not a silent
interpreter replacement. Unsupported runtimes return unavailable; ordinary v3
execution remains an explicit alternative, never an automatic replay. Immutable
code-reviewed digest registration covers the reducer and driver; changing either
requires renewing the deterministic-target review. A passing arbitrary program
cannot register itself by setting a `closed` flag. Interpreter, native non-system
dependencies, the exact copied standard-library files, source, fixture, adapter,
sandbox executable, controlled environment and OS build form the content identity.
The private tree also defines directory membership and absent import candidates.

Each invocation proves a current native deny-default boundary: declared input
read succeeds; external read, input write, external write and a reachable loopback
connection are denied by permission, not by missing paths/refused connections.
The child receives only the fixed environment and private `PYTHONHOME`. Writes
are confined to this run's output. Read-only system libraries/Cryptex dyld,
metadata for exact ancestors and interpreter bootstrap syscalls are explained in
the adapter, not enabled with broad `allow default`. System code identity uses
OS build/architecture; this is not an attestation against a modified OS. Clock
and randomness are excluded by reviewed fixed computation, **not** by claiming
Seatbelt is an arbitrary-Python purity checker. No production KB/config is read.

Content is checked again before reuse/execution and after execution; same-size,
same-mtime changes are not equivalent. Only a complete, still-valid, same-identity
success with intact log/assertions and current native proof can be reused. A
newer failed/incomplete or any matching pending execution prevents older-green
reuse, but not a fresh execution. Corrupt/unattributable history loses reuse only.
Pending attribution is validated before skipping other keys; terminal identity
must retain its pending binding. Immediately before a hit is published, the
consumed history bytes and directory membership are checked again. Detected
drift cancels reuse and permits a fresh execution. This optimistic check is not
a filesystem transaction against arbitrary concurrent writers.
One per-input lock serializes this target in the explicitly chosen evidence root;
it is not an Agent-wide lock. Cross-machine/root reuse is not supported.

Original pending, output and evidence files remain unchanged. A hit creates only
an independent `sulde-test-reuse-check-v1` reference to the original run, with
`execution_count_increment=0`; it is not a second success or zero-cost invocation.
Native proof/check duration remains visible. A handled timeout retains the actual
native returncode and captured stdout/stderr, with incomplete/non-reusable status
and one observed execution. An interruption without a confirmed terminal record
leaves pending and unknown execution count, not fabricated zero cost. The maximum success reuse
window is 30 days; expiration does not authorize deletion. D03 verifies bundled
runtime source digests as well as fixture/log/assertion association. An eligible
test does not automatically support a different requirement or complete D08.

## Persistent-state and upgrade boundary escalation

`plan()`, `plan_from_facts()`, and `assemble()` accept optional `root` and
`state_paths` (also read from `params["state_paths"]`). `state_paths` must be
`None` or a list/tuple of pattern strings; bare strings, bytes, or non-string
items are rejected with `ValueError`. Whenever any changed path matches
configured `.sulde-config.yaml` `hygiene.upgrade_contract.state_paths`,
explicit `state_paths`, or file content DDL/schema markers (`CREATE TABLE`,
`ALTER TABLE`, `PRAGMA user_version`, `schema_version`), risk escalates to
`risk="refactor"` and `scope="full"` with reason `persistent_state_or_upgrade_boundary`.
Inside `assemble()`, `.sulde-config.yaml` and DDL checks execute inside
`FrozenReadSet(budget)` before `shared.finish()` via the controlled no-symlink
`read_bytes` reader so symlinked `.sulde-config.yaml` files and symlinked
parent directories are rejected and reads participate in budget accounting and
drift revalidation. When invoked standalone via `scripts/kb/engineering_entry.py`
without `PYTHONPATH`, `scripts/kb/verification_plan.py` bootstraps `sulde.hygiene`
through `scripts/kb/sulde_paths.py` and isolates `.sulde-config.yaml` loading so
unavailable `PyYAML` (for example under `python -S`) still enforces explicit
`state_paths` and DDL markers without silent bypass.

## Cross-stack `junit-xml` and `pytest` v3 evidence adapters

`run_v3()` additionally supports `adapter="junit-xml"` (reading a caller-declared
project-local JUnit XML artifact or default run-dir `junit.xml`) and `adapter="pytest"`
(appending `--junitxml=<run_dir>/junit.xml` to the test command and rejecting
caller-supplied `--junitxml` or `--junitxml=*` anywhere in `argv` with `ValueError`).
Both adapters read the XML artifact through the same bounded no-symlink `read_bytes`
reader with a `10 MiB` (`10 * 1024 * 1024` bytes) ceiling. Before parsing XML,
`parse_junit_xml_bytes()` enforces the `10 MiB` cap, rejects any `<!DOCTYPE` or
`<!ENTITY` declaration—across UTF-8 and UTF-16 BOM/LE/BE encodings—via
`xml.parsers.expat` handlers prior to `xml.etree.ElementTree.fromstring()`, and
matches XML element local names (stripping `{uri}` namespaces) for `testcase` and
its direct `failure`/`error`/`skipped` children so namespaced JUnit reports preserve
real failures. `publish_cases()` enforces `CASE_MAX_COUNT` (`20000`) and
`CASE_TOTAL_BYTES` (`6 * 1024 * 1024`) consistently with `observed_case()`, marking
excess collections incomplete (`collection_complete=false`,
`diagnostic="case_collection_budget_exhausted"`). Missing or rejected XML leaves the run
`inconclusive` (`diagnostic="junit_xml_missing"` or `"junit_xml_invalid"`). Valid
runs publish standard v3 case records marked `assertion_observation="case_outcome_only"`,
which `scripts/kb/requirement_evidence.py` consumes only for clauses declaring
`accept_case_outcome_only: true`.

## Verification taxonomy (`sulde-verification-taxonomy-v1`) opt-in integration

`scripts/kb/verification_plan.py` integrates `sulde/advisory/verification_taxonomy.py`
(with `scripts/kb/sulde_paths.py` bootstrap fallback for standalone / `python -S` runs)
as an opt-in projection defined in [verification-taxonomy.md](verification-taxonomy.md)
(`spec/verification-taxonomy.md`). `plan_taxonomy()` bridges directly to
`plan_verification_taxonomy()` and reuses `_upgrade_boundary_paths(paths, root, state_paths)`
whenever `root` or `state_paths` is supplied.

When no taxonomy inputs (`taxonomy`, `problem_classes`, `readonly_audit`, `worker_slices`,
`seams`, `coupling`, `e2e_surface`) are provided, `plan()`, `plan_from_facts()`, and
`assemble()` (including `engineering_entry query verification-plan`) return the exact
unchanged `sulde-verification-plan-v2` payload. When any taxonomy input is supplied, they
attach `"verification_taxonomy"` (`sulde-verification-taxonomy-v1`) using the assembled
paths, persistent-state/DDL hits (`upgrade_boundary_hits`), and
`upgrade_boundary_stale=bool(facts.get("upgrade_boundary_stale"))`, automatically
escalating persistent-state/DDL matches or stale upgrade boundaries to `V4` and `V6`.
Inside `assemble()`, providing `changed_paths` without `paths` validates `changed_paths`
fail-closed (rejecting bare `str`/`bytes`) and forwards `"paths": changed_paths` to
`context.query` and `diagnosis.query` via a shallow copy without mutating caller `params`.

Fail-closed guardrails run unconditionally (even when `taxonomy` is omitted):
`reject_forbidden_model_keys` rejects any top-level or nested key in
`FORBIDDEN_MODEL_KEYS` with `ValueError` in `plan()`, `plan_taxonomy()`,
`plan_from_facts()`, and `assemble()` (`model_selection_owner: external_host_or_orchestrator`,
100% zero model coupling); caller-supplied `"verification_taxonomy"` in `params` is
rejected with `ValueError` to prevent forged injection; `taxonomy` and `readonly_audit`
require strict `bool`; and `taxonomy=False` combined with explicit taxonomy parameters
raises `ValueError`. Outputs remain strictly read-only and non-authorizing (`advisory-v1`).

## Agent prompt-injection defense cross-reference

For AI Agent, LLM, RAG, Tool-Use, or MCP changes, pair `V1–V3` contract and
negative-case verification with
[agent-injection-defense.md](agent-injection-defense.md)
(`spec/agent-injection-defense.md`, `sulde-agent-sec-telemetry-v1`,
`sulde-agent-security-hint-v1`). Shadow injection telemetry and `agent-security`
guidance (`ap-0259`, `ap-0260`, `ap-0261`) remain strictly read-only and
non-authorizing (`advisory-v1`, `execution_authority: none_advisory_v1`,
`model_coupling: none_external_only`, `model_selection_owner:
external_host_or_orchestrator`), and never mutate tool schemas or add Hook
execution vetoes.

## Controlled self-evolution governance cross-reference

For self-evolution telemetry audits, Three-Ring path gating
(`RING1_FROZEN_BLOCKED`), and offline Anti-Goodhart dual-metric replay checks,
pair `V1–V3` verification with
[self-evolution-governance.md](self-evolution-governance.md)
(`spec/self-evolution-governance.md`, `sulde-golden-replay-v1`,
`sulde-evo-audit-v1`). Phase E1 self-evolution auditing and golden replay
remain strictly read-only and non-authorizing (`advisory-v1`,
`execution_authority: none_advisory_v1`, `model_coupling: none_external_only`,
`model_selection_owner: external_host_or_orchestrator`), never mutate Ring 1
frozen files or tool schemas, and never add Hook execution vetoes.

