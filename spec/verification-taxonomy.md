# Verification Taxonomy & Multi-Worker Audit Contract

This is the authoritative living specification for Sulde's **Verification Taxonomy** (`sulde-verification-taxonomy-v1`). Its single source of truth in code is `sulde/advisory/verification_taxonomy.py` (100% Python stdlib, zero external dependencies, zero disk/network/subprocess I/O, and **100% zero model coupling**). It is packaged for distribution via `scripts/release/stage_plugin.py` (`CLAUDE_FILES` and `RUNTIME_FILES`) and consumed by `scripts/kb/verification_plan.py`, `scripts/kb/engineering_entry.py`, `sulde/advisory/problem_triage.py`, `scripts/kb/execution_method.py`, [task-authoring.md](task-authoring.md), [verification-plan.md](verification-plan.md), and the review/dispatch Skills.

## 1. Seven-Class-to-Seven-Layer Canonical Duality Matrix (`VERIFICATION_LAYERS`)

`LAYER_IDS = ("V1", "V2", "V3", "V4", "V5", "V6", "V7")`.

`V1` is the universal static baseline across all tasks (`①–⑦`). The seven canonical problem classes from [problem-triage.md](problem-triage.md) (`point_defect`, `architecture_topology`, `contract_drift`, `consistency_resilience`, `platform_delivery`, `observability_blindspot`, `cross_cutting_baseline`) map onto `V2–V7` as:

- `① point_defect -> V2`
- `② architecture_topology -> V4`
- `③ contract_drift -> V3`
- `④ consistency_resilience -> V4`
- `⑤ platform_delivery -> V6`
- `⑥ observability_blindspot -> V7`
- `⑦ cross_cutting_baseline -> V5` (or `V3` when `e2e_surface="headless"` explicitly declares a non-UI cross-cutting baseline)

| Layer | Key | Size | Latency (`latency_hint`) | Dual Problem Class(es) | Required Objective | Forbidden Shortcut |
|:-:|:-:|:-:|:-:|---|---|---|
| `V1` | `static_invariants` | `Small` | `ms` | All tasks (universal base); paired with `V3` on `readonly_audit=True` | Type/compile check, config/doc schema, referenced path/line existence, PII/secret & line-ending scan | Skipping static checks or claiming pass without verifying paths/schemas/redaction |
| `V2` | `deterministic_unit` | `Small` | `ms~s` | `① point_defect` (plus non-doc executable changes) | Deterministic unit, boundary & property tests (normal + counterexamples + invariants; bugfix requires red-before-fix -> green-after-fix minimal repro) | Relaxing/deleting old assertions to get green, or mistaking fixture setup errors for defect reproduction |
| `V3` | `contract_seam` | `Medium` | `s` | `③ contract_drift` (and any `coupling_mode == "seam"` or headless `⑦` cross-cutting contract or `spec/`/`hooks/` boundary) | Producer output <-> consumer parse real contract verification (API/SSE, cross-repo schema, ORM<->real DB, multi-worker seam) | Bilateral hand-written fake mocks self-certifying "double green" across a seam |
| `V4` | `consistency_resilience` | `Medium` | `s` | `② architecture_topology`, `④ consistency_resilience` (and `state_paths`/DDL or stale upgrade-boundary escalation) | Timeout/disconnect/partial-failure rollback, TOCTOU concurrency race, retry idempotency, process restart recovery | Happy-path-only checks, fixed `sleep` hiding races, or timeout/swallow-error patches without fault injection |
| `V5` | `real_e2e_viewport` | `Large` | `s~min` | `⑦ cross_cutting_baseline` (`e2e_surface in {"auto", "ui"}`) | Real browser/terminal/app-bundle core journey across multiple business states & viewports, zero console/5xx errors with real captures | Substituting JSDOM for real rendering or mutating business DOM in test scripts to fake screenshots |
| `V6` | `packaging_migration_delivery` | `Large` | `min` | `⑤ platform_delivery` (and `state_paths`/DDL or stale upgrade-boundary escalation) | Deterministic offline build/packaging, zero test-stub leakage, DB migration & reversible rollback drill, target OS/container execution | Relying on local machine ad-hoc scripts, skipping rollback rehearsal, or assuming cross-OS equivalence |
| `V7` | `observability_zeroing` | `Large` | `min` | `⑥ observability_blindspot` | Consumer-side real metrics/SLI & alert fire/clear verification, 3-way artifact hash parity, read-only probe & transactional test-data cleanup zeroing | Silent error swallowing, shipping without consumer alert proof, or leaving dirty test data behind |

## 2. Deterministic Validation, Routing & Pruning (`plan_verification_taxonomy`)

`plan_verification_taxonomy(problem_classes=None, *, readonly_audit=False, worker_slices=None, seams=None, coupling=None, changed_paths=None, state_paths=None, upgrade_boundary_hits=None, upgrade_boundary_stale=False, e2e_surface="auto", **extra)` computes a deterministic `sulde-verification-taxonomy-v1` plan without performing any I/O.

### 2.1 Fail-Closed Input Validation

All validation executes **before** `readonly_audit=True` short-circuiting:

- **No extra or model kwargs**: Any unexpected `**extra` keyword argument raises `ValueError`. Any nested or top-level key in `FORBIDDEN_MODEL_KEYS` raises `ValueError` via `reject_forbidden_model_keys(...)`.
- **`problem_classes`**: `None` or a `list`/`tuple` (bare `str`/`bytes` rejected) of canonical indices `1..7` (rejecting `bool`) or canonical keys (`point_defect`, `architecture_topology`, `contract_drift`, `consistency_resilience`, `platform_delivery`, `observability_blindspot`, `cross_cutting_baseline`). Deduplicated and sorted by index `1..7`.
- **Strict booleans & enums**: `readonly_audit` and `upgrade_boundary_stale` require exact `bool`; `e2e_surface` must be `"auto"`, `"ui"`, or `"headless"`.
- **`worker_slices`**: `None` or a `list`/`tuple` of dicts restricted to keys `{"name", "owned_paths", "exports", "consumes"}` with unique non-empty stripped `name`, canonical relative POSIX `owned_paths` (no backslashes, `..`, `:`, leading `/`, or control chars), and optional non-empty `exports`/`consumes` token sequences.
- **`seams`**: `None` or a `list`/`tuple` of non-empty strings or dicts restricted to keys `{"name", "producer", "consumer", "kind", "paths"}`.
- **`coupling` & automatic seam detection**: `None`, `"none"`, `"seam"`, or `"seam:<slug>"` (`[A-Za-z0-9_.:-]+`). Seams are aggregated from three sources:
  1. Explicit `seams` entries and `"seam:<slug>"` (`kind: "declared_coupling_seam"`).
  2. Cross-worker `owned_paths` exact equality or POSIX directory-prefix containment (`a == b`, `b.startswith(a + "/")`, or `a.startswith(b + "/")`).
  3. Cross-worker `exports ∩ consumes` contract tokens (`kind: "export_consume"`, `name: "export_consume:<token>"`).
  - **Contradiction Fail-Closed**: Setting `coupling="none"` while any declared seam, `owned_paths` overlap, or `exports ∩ consumes` intersection exists raises `ValueError`.
  - Setting `coupling="seam"` or `"seam:<slug>"` always sets `coupling_mode = "seam"` and requires `V3` even when `seams` is empty.
- **`changed_paths` / `upgrade_boundary_hits` / `state_paths`**: Sequence inputs reject bare `str`/`bytes`. `changed_paths` and `upgrade_boundary_hits` require canonical relative POSIX paths; `state_paths` accepts non-empty POSIX glob patterns (including trailing `/` directory prefixes and `**/` globs) without backslashes, `..`, `:`, or leading `/`.

### 2.2 Exact Routing, Escalation & Pruning Reasons

1. **`readonly_audit=True`**:
   - `required_layers = ["V1", "V3"]` (`universal_static_baseline`, `readonly_audit_contract_cross_check`).
   - `pruned_layers = ["V2", "V4", "V5", "V6", "V7"]`, each with reason `readonly_audit_skips_heavy_or_mutating_verification`.
2. **`readonly_audit=False`**:
   - Always requires `V1` (`universal_static_baseline`).
   - Maps each normalized class: `1 -> V2` (`problem_class:1:point_defect`), `2 -> V4` (`problem_class:2:architecture_topology`), `3 -> V3` (`problem_class:3:contract_drift`), `4 -> V4` (`problem_class:4:consistency_resilience`), `5 -> V6` (`problem_class:5:platform_delivery`), `6 -> V7` (`problem_class:6:observability_blindspot`).
   - Class `7`: when `e2e_surface in {"auto", "ui"}`, requires `V5` (`problem_class:7:cross_cutting_baseline`); when `e2e_surface == "headless"`, requires `V3` (`headless_cross_cutting_baseline_requires_contract_seam`) and explicitly prunes `V5` with reason `headless_cross_cutting_no_ui_viewport`.
   - `changed_paths`: any path under `spec/` or `hooks/` adds `V3` (`protocol_or_hook_boundary_change`); any non-doc path (not `.md`/`.txt` case-insensitively) adds `V2` (`executable_code_change_requires_unit_coverage`). Pure non-protocol docs (with no problem classes, `coupling_mode == "none"`, no state hits, and not stale) prune `V2` with `documentation_only_no_runtime_defect`.
   - `coupling_mode == "seam"` adds `V3` (`cross_worker_seam_contract_verification`).
   - **Persistent-State / DDL & Stale Escalation**: Any path in `upgrade_boundary_hits` or matching `state_paths` escalates `V4` (`persistent_state_or_ddl_consistency_escalation`) and `V6` (`persistent_state_or_ddl_migration_rollback_escalation`). Setting `upgrade_boundary_stale=True` conservatively escalates `V4` and `V6` (`upgrade_boundary_stale_conservative_escalation`).
   - Every layer in `LAYER_IDS` absent from `required_layers` is emitted in `pruned_layers` with its exact deterministic reason:
     - `V2`: `documentation_only_no_runtime_defect` or `not_triggered_by_selected_problem_classes`
     - `V3`: `no_cross_component_contract_or_worker_seam`
     - `V4`: `no_topology_consistency_or_state_boundary_trigger`
     - `V5`: `headless_cross_cutting_no_ui_viewport` or `no_cross_cutting_e2e_or_viewport_trigger`
     - `V6`: `no_platform_packaging_or_migration_trigger`
     - `V7`: `no_observability_sli_or_live_zeroing_trigger`

### 2.3 Wire Schema & Compact Cue Budget

Top-level keys of `sulde-verification-taxonomy-v1`:
`schema` (`"sulde-verification-taxonomy-v1"`), `spec` (`"spec/verification-taxonomy.md"`), `business_authority` (`false`), `execution_started` (`false`), `execution_authority` (`"none_advisory_v1"`), `model_coupling` (`"none_external_only"`), `readonly_audit`, `e2e_surface`, `problem_classes`, `coupling_mode`, `state_boundary_hits`, `required_layers`, `required_layer_details`, `pruned_layers`, and `stage_plan`.

When surfaced inside `problem_triage.render_triage_hint`, `render_compact_cue` is hard-capped at `MAX_COMPACT_CUE_CHARS = 92` characters so the combined triage hint remains strictly within `MAX_HINT_CHARS = 480` without truncating `spec/problem-triage.md` or `spec/verification-taxonomy.md`.

## 3. Multi-Worker Three-Stage Pipeline (`stage_plan`: `S1 / S2 / S3`)

`STAGE_IDS = ("S1", "S2", "S3")`.

| Stage | `stage_name` | `scope` | Required Layers & Key Invariants |
|:-:|:-:|---|---|
| `S1` | `worker_local_fast_checks` | `worker_isolated_small_only` | `allowed_sizes: ["Small"]`; runs only `V1`/`V2` subset of `required_layers` per isolated worker slice (`worker_slices`); **`forbidden_layers_in_parallel: ["V5", "V6", "V7"]`** — parallel workers MUST NOT redundantly run heavy `Large` layers in isolation |
| `S2` | `coordinator_joint_seam_checks` | `coordinator_post_merge_single_pass` | Runs **once** after merging all worker slices (`runs_once_after_merge: true`) over `V3–V7` subset of `required_layers` plus `required_seams` (`coupling_mode`: `"none"` or `"seam"`); sets `prune_joint_seam_run: true` only when `coupling_mode == "none"` and no `V3–V7` layer is required |
| `S3` | `independent_clean_context_audit` | `read_only_clean_context_auditor` | `auditor_distinct_from_author_and_coordinator: true`, `read_only: true`, `context_isolation: "clean_context_five_artifacts_only"`, `model_selection_owner: "external_host_or_orchestrator"`, `gates: ["gate1_pre_execution_contract_audit", "gate2_pre_delivery_p0_veto_audit"]`, `veto_ownership: "independent_review_and_human_acceptance_only"`, `execution_authority: "none_advisory_v1"` |

## 4. Clean-Context Five-Artifact Isolation Audit Contract (`REQUIRED_FIVE_ARTIFACTS`)

To prevent author confirmation bias and conversational persuasion drift, the `S3` independent read-only auditor starts in a clean context receiving **only** the five canonical artifacts plus direct read-only inspection of the repository:

1. `original_acceptance_criteria` — Frozen user/task acceptance clauses and problem-triage classification.
2. `coupling_seams_and_v1_v7_matrix` — Declared `coupling` mode, cross-worker seams, file ownership slices, and selected/pruned `V1–V7` matrix.
3. `real_git_diff_and_report` — Actual candidate diff/status and factual task report (never narrative claims unbacked by diff).
4. `s1_worker_fast_receipts` — Exact `S1` isolated `Small` (`V1+V2`) command receipts from each worker.
5. `s2_coordinator_joint_receipt` — Exact `S2` post-merge single-pass `V3–V7` joint verification receipt (or justified `prune_joint_seam_run` basis).

## 5. Four Canonical P0 Veto Rules (`P0_VETO_RULES`)

Alongside the systemic-debt P0 veto in [problem-triage.md](problem-triage.md), independent reviewers and `S3` auditors MUST reject (`FAIL` / `❌ block`) and MUST NOT sign off `PASS` / `✅ merge OK` when any of the four canonical P0 veto rules triggers:

| Key | P0 Veto Rule |
|---|---|
| `fake_mock_for_v3_seam` | Substituting bilateral hand-written fake mocks that self-certify "double green" in place of real producer-to-consumer or cross-worker `V3` seam contract verification. |
| `missed_systemic_verification_layer` | Omitting any required `V3–V7` systemic verification layer triggered by problem classes (`②/③/④/⑤/⑥/⑦`), `coupling_mode == "seam"`, `spec/`/`hooks/` boundaries, or `state_paths`/DDL/stale escalation without a valid pruning rule. |
| `tampered_assertion_or_dom_green` | Deleting/weakening existing assertions, substituting JSDOM for real viewport rendering, or mutating business DOM inside test scripts to fabricate green test runs or screenshots. |
| `sensitive_data_or_pii_leak` | Leaking credentials, API tokens, raw private prompts, personal PII, or private machine absolute paths into code, specs, tests, staged artifacts, or observation logs. |

## 6. 100% Zero Model Coupling (`model_coupling: "none_external_only"`)

- **External Model Ownership**: Sulde's verification taxonomy, specifications, planner, and Skills are **100% model-agnostic** (`model_coupling: "none_external_only"`, `model_selection_owner: "external_host_or_orchestrator"`). Model selection belongs exclusively to the external host or orchestrator at invocation time.
- **No Concrete Model Names**: Specs, taxonomy outputs, and review/dispatch Skills MUST NOT hardcode concrete provider model names, default models, or model allowlists.
- **Fail-Closed Guard (`FORBIDDEN_MODEL_KEYS`)**: `reject_forbidden_model_keys` recursively inspects mappings and sequences (case-insensitive) and raises `ValueError` on any key in:
  `model`, `models`, `model_name`, `auditor_model`, `reviewer_model`, `default_model`, `allowed_models`, `model_allowlist`, `preferred_model`, `reasoning_effort`.

## 7. Non-Authorizing `advisory-v1` Boundary

- **Zero Runtime Execution Authority**: All outputs carry `business_authority: false`, `execution_started: false`, and `execution_authority: "none_advisory_v1"`. Taxonomy planning and hints are strictly `advisory-v1`: they never emit Hook execution veto keys (`permissionDecision`, `permissionDecisionReason`, `updatedInput`, `continue`, `stopReason`), never modify native host sandboxes or permissions, and never auto-execute tests or switch hosts.
- **Veto Ownership Separation**: All P0 veto rules (`veto_ownership: "independent_review_and_human_acceptance_only"`) apply solely to human acceptance and independent review/audit verdicts (`FAIL` / `❌ block`), never to Hook interception or automated runtime blocking.

## 8. Anti-Test-Bloat, Revert-Must-Fail & Structured Disclosure Contract

Independent reviewers, task authors, and `S3` auditors apply these verification-hygiene and disclosure rules alongside `V1–V7` (see Ring 3 anti-pattern card `ap-0262`; strictly `advisory-v1` review/acceptance discipline, never a runtime Hook veto and never expanding the four frozen `P0_VETO_RULES` keys above):

- **High-Regression-Cost Test Tiers vs Forbidden Fragile Pseudo-Tests**:
  - Focus test budget on high-regression-cost surfaces: parsers and lexers, auth/security boundaries, ledger/data integrity, concurrency invariants, and state transitions.
  - Reject fragile pseudo-tests that inflate maintenance without catching real defects: UI copy/styling/constant-seam snapshots, trivial getter/wrapper assertions, and circular tests that compute expected values by calling the production function under test (expected values MUST be independently hardcoded or derived from an authoritative specification oracle).
- **`Test LoC vs Prod LoC` Budget & Single Cheapest Owning Layer**:
  - Track `Test LoC vs Prod LoC` on executable changes: target `test_net_loc <= prod_net_loc * 1.2`; treat `test_net_loc > max(120, prod_net_loc * 2)` as a hard red flag requiring explicit justification (e.g., pure spec/doc contract or bugfix-only regression).
  - Place every invariant at the single cheapest owning layer in `V1–V7`; do not duplicate the same assertion across unit, seam, and E2E layers.
- **Revert-Must-Fail Proof**:
  - Critical regression tests MUST satisfy **Revert-Must-Fail**: reverting the production fix while keeping the new regression test MUST cause that test to fail on the target defect (never on a missing import or fixture setup error). A test that stays green after reverting the fix proves zero defect-catching value.
- **Mandatory Structured Disclosures (`Performance` & `Revert Residue`) & Fixture Hygiene**:
  - Every non-trivial task report and code review MUST include an explicit `Performance:` disclosure — either measured impact or `Performance: None, because ...` grounded in startup, render, IPC, disk I/O, or algorithmic scale.
  - Every non-trivial task report and code review MUST include an explicit `Revert Residue:` disclosure — `None` or the concrete DB migrations, persisted state, config/schema writes, or rollback scripts that plain `git revert` does not undo.
  - Keep **zero** test screenshots in Git history and use **100% sanitized synthetic fixtures** (zero credentials, tokens, real usernames, emails, or private absolute paths).

## 9. AI Pipeline Anti-Cheat, Pointer Grounding & Cue-Bias / Pilot Ceiling Contract

For AI-assisted evaluation, extraction, and multi-source review pipelines, reviewers and engineers apply the pure-stdlib advisory primitives in `sulde/advisory/ai_eval_qa.py` (`sulde-ai-eval-qa-v1`, `sulde-blind-probe-manifest-v1`; see Ring 3 anti-pattern card `ap-0263`). This contract is strictly `advisory-v1` (`execution_authority: "none_advisory_v1"`, `model_coupling: "none_external_only"`), preserves the frozen four `P0_VETO_RULES` (`len(P0_VETO_RULES) == 4`), adds zero `PreInvocation` runtime hook characters (`<= 900` chars budget untouched), and forbids concrete model names or host slash commands:

- **Post-Mutation Blind Probe Injection & Clean-Window FP Gate (`build_blind_probe_batch`, `validate_post_mutation_numbering`, `evaluate_blind_probe_gate`)**:
  - Inject synthetic faults (`swap_adjacent_or_nearby` requiring distinct items, or `mask_or_corrupt_field`) into deep-copied windows using an isolated `random.Random(seed)` **before** assigning monotonic post-mutation labels `#01..#K`, stripping all canary keys (`CANARY_KEYS`).
  - Worker-visible manifests (`BlindProbeManifest.to_redacted_dict()`) MUST omit `seed`, `probe_window_ids`, `clean_window_ids`, and `injected_faults`, exposing only aggregate counts and `manifest_sha256`.
  - Gate evaluation enforces both a recall floor (`probe_recall >= 0.90`) and a clean-window false-positive ceiling (`clean_window_fp_rate <= 0.05`) to defeat all-flagging recall gaming, and fails closed (`verdict: "fail_closed"`, `probe_recall = 0.0`, `clean_window_fp_rate = 1.0`) on empty probe/clean samples, unknown reported windows, or `pre_mutation_label_leak`.
- **Pointer-Index Verbatim Assembly, Neighborhood Grounding & Contiguous Gap Detection (`normalize_for_grounding`, `assemble_and_verify_grounding`)**:
  - Require workers to emit deterministic source pointers (`[block_id, item_idx]` 0-based strict integers or `slot_offset` `[start_char, end_char)`) instead of manually re-typing coordinates or verbatim excerpts; deterministic assembly resolves exact `start_char`, `end_char`, `line_start`, `line_end`, `coord_meta`, and verbatim slices from immutable `SourceBlock` truth.
  - Verify claimed excerpts against `[item_idx - neighborhood_radius, item_end_idx + neighborhood_radius]` using `normalize_for_grounding` (`NFKC` + ASCII lowercase + Unicode `P*/Z*/S*/C*` collapse, requiring `core >= 2` alphanumeric/CJK characters unless an exact single-token match), enforce `claim.anchors ⊆ window_truth_anchors` (`missing_truth_anchor`), and flag any maximal uncovered item/character run exceeding thresholds (`contiguous_gap_exceeded`).
- **Cue-Bias Inflation Audit & Pilot Exam Physical-Ceiling Triage (`evaluate_cue_bias_inflation`, `triage_pilot_exam`)**:
  - Enforce blind-first independent review before exposing program/heuristic cues. When paired `cue_inflation = agreement_cued - agreement_blind > 0.10`, set `cue_contaminated = true` (`cue_inflation_exceeded`) with explicit remediation (`prohibit_program_cues_in_prompt_use_for_sampling_and_posthoc_only`), and account for hard guesses on unverifiable (`ground_truth=None`) items.
  - Before full-scale runs, execute a Pilot Exam projecting `mean`/`p95` token budgets and checking recall, FP rate, cue status, and source unverifiability. Any attempt to lower `min_required_recall` below `baseline_min_recall` or raise `max_allowed_fp_rate` above `baseline_max_fp_rate` is clamped and flagged (`threshold_relaxation_forbidden`). Route outcomes deterministically into `delegate_to_deterministic_code`, `disclose_source_ceiling_pending_verify` (`pending_verify_required = true`), or `proceed_full_scale`.
- **Fail-Closed Input & Serialization Invariants**:
  - All entrypoints reject `bool` in integer/float fields, `NaN`/`Inf`, negative budgets, and `FORBIDDEN_MODEL_KEYS` with `ValueError`, and emit pure JSON-clean records (`json.dumps(..., allow_nan=False)`).
