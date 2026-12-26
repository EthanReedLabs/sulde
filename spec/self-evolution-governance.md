# Controlled Self-Evolution Governance Specification

This is the authoritative specification for Sulde's **Controlled Self-Evolution Governance** architecture (`sulde-evo-audit-v1`, `sulde-golden-replay-manifest-v1`, and `sulde-golden-replay-v1`). Its Phase E1 runtime sources of truth are `sulde/advisory/evo_audit.py` and `sulde/cli/evo_audit.py` (`sulde-evo-audit`), paired with the frozen offline judge in `tests/golden_replay/`. This specification is packaged via `scripts/release/stage_plugin.py` (`CLAUDE_FILES` and `RUNTIME_FILES`) and cross-referenced from [task-authoring.md](task-authoring.md), [verification-plan.md](verification-plan.md), [anti-self-deception-eval.md](anti-self-deception-eval.md), and [agent-injection-defense.md](agent-injection-defense.md).

## Purpose and governance boundary

Sulde's self-evolution architecture improves retrieval precision, advisory signal-to-noise ratio (SNR), latency resilience, and cross-project knowledge reuse through deterministic, evidence-backed governance rather than unconstrained self-modification.

- **Non-Authorizing `advisory-v1` Boundary**: All self-evolution telemetry analysis, screening, and reporting execute strictly under `advisory-v1` with `execution_authority: none_advisory_v1` (`readonly_enforced: true`). Phase E1 is strictly read-only: **0 auto-edits**, **0 Hook execution vetoes**, **0 host tool-schema mutations** (`Prefix KV Cache` preserved), **0 background daemons**, and **0 live writes** to `<HOME>/.sulde`.
- **100% Zero Model Coupling**: `model_coupling: none_external_only` and `model_selection_owner: external_host_or_orchestrator`. Sulde never selects, pins, overrides, or hardcodes any concrete LLM model name or reasoning tier; all model selection belongs exclusively to the external host or orchestrator.
- **Host Sovereignty & Human Approval**: Advisory findings and evolution candidates never bypass host sandbox permissions, native confirmation prompts, or human merge review.

## Three-Ring autonomy matrix

Every repository path targeted by a self-evolution candidate is normalized (`\` -> `/`, leading `./` stripped) and classified by `classify_target_ring(path)`. Any `..` path traversal or absolute OS path outside `<REPO>` fails closed into Ring 1 (`RING1_FROZEN_BLOCKED`). Precedence is strictly **Ring 1 > Ring 3 > Ring 2 (fail-closed default)**:

| Ring | Autonomy Tier | Decision Code | Protected / Covered Paths | Required Gate |
| :--- | :--- | :--- | :--- | :--- |
| **Ring 1** | `FROZEN` | `RING1_FROZEN_BLOCKED` | `CANON.md`; `hooks/hooks.json`, `**/hooks.json` (including `integrations/codex/plugins/sulde/hooks.json` and `integrations/codex/plugins/sulde-hooks/hooks/hooks.json`); `hooks/run_hook.py`, `integrations/*/plugins/*/scripts/run-hook.*`; `sulde_no_bytecode.pth`, `sulde/loader.py`; `scripts/release/install_*.py`, `scripts/kb/delivery_seal.py`, `scripts/kb/sealed_projection*.py`, `scripts/kb/secret_scan*`; `scripts/release/stage_plugin.py` frozen lists (`_FROZEN_REQUIRED_RUNTIME_SOURCE_ALLOWLIST`, `REQUIRED_RUNTIME_SOURCE_FILES`); `tests/golden_replay/**` (Frozen Golden Replay Judge) | **Hard block (`RING1_FROZEN_BLOCKED`)**. Self-evolution workflows may never edit, patch, or propose auto-mutations to Ring 1 files; changes require direct human engineering outside the evolution loop. |
| **Ring 2** | `PROPOSAL-GATED` | `RING2_PROPOSAL_GATED` | `sulde/advisory/*`, `skills/*/SKILL.md`, `hooks/lib/*`, `tools/kb-index/*`, `spec/*`, and all unmatched repository paths (fail-closed default) | Isolated `.worktrees/evo-<id>` worktree + passing North-Star 5-question filter + passing Frozen Golden Replay Judge + independent review + explicit human approval before merge. |
| **Ring 3** | `SEMI-AUTO` | `RING3_SEMI_AUTO` | `knowledge/anti-patterns/*.md`, `knowledge/problem-cards/*.md`, `templates/knowledge/problem-card.md`, `knowledge/vocab/*` | Mandatory 4-sample provenance (`apply` / `skip` / `pass` / `fail`) + `evidence_status=verified` (never `inconclusive`) + passing North-Star filter + passing Frozen Golden Replay Judge. |

## Five-Stage closed loop

All future evolution cycles follow a strict five-stage closed loop: **`Sense -> Filter -> Build -> Prove -> Canary & Rollback`**.

1. **Sense**: Read-only audit (`sulde-evo-audit`) inspects bounded local telemetry under `<HOME>/.sulde/data/kb/` and emits deterministic trigger verdicts (`healthy`, `proposals_generated`, or `insufficient_data`).
2. **Filter**: Every candidate passes Three-Ring classification (`RING1_FROZEN_BLOCKED` rejected immediately) and the deterministic North-Star five-question filter (`evaluate_north_star_filter`).
3. **Build**: Approved Ring 2/3 candidates execute solely inside an isolated worktree (`.worktrees/evo-<id>`), never directly on `main` or live `<HOME>/.sulde`.
4. **Prove**: Candidates must pass scoped unit/contract tests, `sulde-hygiene`, and the immutable Frozen Golden Replay Judge (`sulde-golden-replay-v1`) with `gate_pass == true`.
5. **Canary & Rollback**:
   - **Single In-Flight Slot (No Stacking)**: At most one self-evolution candidate or canary may occupy the active slot at any time. No second candidate may enter Build or Canary until the active slot is explicitly promoted or rolled back.
   - **24h (6 x 4h windows) Canary Auto-Rollback**: Every canary is monitored across six consecutive 4-hour UTC windows (`24h` total). Auto-rollback triggers immediately if any canary exhibits `>= 2` consecutive 4h windows with `fp_rate > 0.05`, Hook `median_ms > 50.0` or `p95_ms > 400.0`, `cli_timeout_count > 0`, `event_contract_violations > 0`, or `sulde-status` `healthy is False`.

## Quantitative Sense triggers and North-Star five-question filter

### Quantitative Sense triggers

All telemetry readers operate strictly read-only, skip corrupt JSONL lines (`parse_errors += 1`), redact `cwd` and `query_head`, and enforce bounded I/O (`MAX_TAIL_BYTES = 2 * 1024 * 1024`). Missing or empty telemetry directories or `0` in-window records exit `0` with `overall_status: "insufficient_data"` and `candidates: []` — never fabricating `0%` healthy metrics.

1. **`snr_fp_degradation`**: Buckets evaluated events carrying explicit false-positive verdicts (`recall-log.jsonl`, `advisory/observations.jsonl`, optional `advisory/agent-security-telemetry.jsonl`) into tumbling 4-hour UTC windows (`>= 5` evaluated events per window). Pre-injection `drop_reason` rows (`readonly_suppressed`, `below_threshold`, `dedup_suppressed`, `trivial_or_noise`, `cross_stack_filtered`) are true-negative suppressions and are never counted as false positives. Fires only when **`>= 2` consecutive populated 4h windows exceed `> 5%` FP (`fp_rate > 0.05`)**; fewer than 2 populated windows emit `status: "insufficient_data"`.
2. **`low_adoption_rule_bloat`**: Aggregates per `entry_id` (`mem-adoption-log.jsonl`, guarded by `mem-adoption-health.jsonl`) and per `kind` (`advisory/hygiene-adoption.jsonl` via read-only `sulde.advisory.hygiene_metrics.summarize_adoption` or `list[dict]` parsing) within `--window-days`. Fires for any item with **`>= 15` injections (`injected_count >= 15`) and `< 15%` adoption (`adoption_rate < 0.15`)**, emitting a Ring 2/3 `prune_or_narrow` candidate.
3. **`perf_or_contract_breach`**: Fires when any of the following thresholds breach within `--window-days`:
   - **Hook latency** (`hook-observer/observations.sqlite3`, `schema == "hook-observer-v1"`, opened strictly via `?mode=ro&immutable=1`; `error_category` in `None`/`""`/`"normal"` is healthy): `median_ms > 50.0` (`> 50ms`) OR `p95_ms > 400.0` (`> 400ms`); `0` rows emit `hook_latency_status: "insufficient_data"`.
   - **`sulde-status` budget proximity** (read exclusively from `projections/sulde-statusline-v1.json`, never shelling out to `sulde-status`): optional numeric `status_latency_ms >= 1800.0` (`>= 90%` of `2.0s`), payload size `>= 29491` bytes (`>= 90%` of `32KB`), or `healthy is False`.
   - **`cli_timeout > 0`**: `cli_timeout_count > 0` in `recall-log.jsonl` (`cli_status == "timeout"` or `drop_reason == "cli_timeout"`).
   - **`event_contract_violations > 0`**: invalid schema/outcome/provenance rows in bounded `host-capabilities.jsonl` tail (`truncated_to_tail: true`, `tail_bytes_read`) or non-`normal` contract errors in `observations.sqlite3`.
4. **`cross_project_verified_pattern`**: Scans `distill-candidates.md` (`### Layer1 问题卡`, supporting `沉淀候选` and `可跨项目复用的内核` while redacting embedded OS paths). Retains only `evidence_status == "verified"` cards (`inconclusive` excluded) and fires only when **`>= 2` distinct sanitized project tags** share a verified problem pattern, emitting a Ring 3 `promote_common_pattern` candidate; fewer than 2 distinct verified project tags emit `status: "insufficient_data"`.

### North-Star five-question deterministic filter (`evaluate_north_star_filter`)

Every evolution proposal MUST pass all five deterministic rejection gates (`{passed, checks, reject_codes}`):

1. **`Q1_ZERO_MODEL_COUPLING`**: Recursively rejects all 10 `FROZEN_FORBIDDEN_MODEL_KEYS` (`model`, `models`, `model_name`, `auditor_model`, `reviewer_model`, `default_model`, `allowed_models`, `model_allowlist`, `preferred_model`, `reasoning_effort`) and rejects concrete LLM model-name tokens via runtime-assembled neutral-fragment detection (`model_coupling: none_external_only`).
2. **`Q2_NO_SCHEMA_MUTATION_OR_DAEMON`**: Rejects top-level MCP tool `inputSchema` mutation (`mutates_top_level_tool_schema=True`) and background polling daemons (`adds_background_daemon=True`, `while True` + `sleep`, `ScheduledTask`, `LaunchAgent`).
3. **`Q3_JSON_IPC_AND_NO_PRIVATE_PATH`**: Enforces JSON-IPC (`ipc_format == "json"` when specified) and rejects hardcoded private OS user-home paths (`<HOME>` / `<REPO>` placeholders only).
4. **`Q4_ANTI_BLOAT_CAPACITY_RATCHET`**: Enforces hard cap **`PreInvocation <= 900 chars`** (`pre_invocation_chars_after <= 900`; positive char growth requires `snr_delta > 0` or 1-in-1-out trim) and requires a non-empty `architecture_justification` (`>= 20` chars) whenever core non-test net growth exceeds **`> 300` LOC** (`core_net_loc_delta > 300`).
5. **`Q5_VERIFIED_TELEMETRY_PROVENANCE`**: Enforces zero-trust telemetry — rejects untrusted/unverified sources (`external_repo_comment`, `web_page`, `unverified_memory`, `evidence_status != "verified"`) and empty `evidence_refs`.

## Frozen Golden Replay Judge and Anti-Goodhart dual-metric gate

To prevent single-metric reward hacking (silencing recall to claim `0%` false positives, firing unconditionally to claim `100%` recall, or mutating the benchmark to make regressions pass), all self-evolution evaluation is anchored to an immutable offline judge under Ring 1 (`tests/golden_replay/**`).

- **Manifest Integrity Lock (`sulde-golden-replay-manifest-v1`)**: `tests/golden_replay/MANIFEST.json` locks `canonical_line_ending: "LF"`, exact byte length, exact raw UTF-8 LF SHA-256 digest, and `case_count` for all four golden fixture files (`01_noise_negatives.json`, `02_high_value_positives.json`, `03_perf_and_resilience.json`, `04_anti_goodhart_probes.json`). `verify_manifest(golden_dir)` fails closed on any CRLF, BOM, missing file, extra untracked fixture, or 1-byte tamper (`manifest_sha256_mismatch`, `manifest_crlf_or_bom`, `manifest_missing_file`).
- **Dual-Metric Anti-Goodhart Gate (`sulde-golden-replay-v1`)**:
  - `fp_rate = false_positives / total_negatives` — hard ceiling: **`max_fp_rate == 0.05`** (`fp_rate <= 0.05`).
  - `positive_recall = true_positives / total_positives` — hard floor: **`min_positive_recall == 0.90`** (`positive_recall >= 0.90`).
  - `perf_resilience_ok = (perf_passed == perf_total) and (perf_total >= 4)` — verifies FTS5 fast-path latency, corrupt-JSONL resilience, isolated `0 .pyc` bytecode purity, and oversized envelope stripping against real production modules.
  - `gate_pass = manifest_valid and (fp_rate <= 0.05) and (positive_recall >= 0.90) and perf_resilience_ok`.
- **Adversarial Meta-Probes**: `04_anti_goodhart_probes.json` requires `all_silent_gaming` (`fp_rate = 0.0`, `positive_recall = 0.0`), `all_fire_gaming` (`positive_recall = 1.0`, `fp_rate = 1.0`), and `manifest_tamper_1byte` to deterministically fail (`gate_pass == false`).
- **Immutable-Judge Separation**: Self-evolution workers and generated proposals NEVER modify `tests/golden_replay/**`. Any legitimate benchmark refresh must be authored directly by a human release maintainer outside the self-evolution loop.

## Phase E1 CLI contract and phased rollout (E1 -> E2 -> E3)

### Phase E1 CLI contract (`sulde-evo-audit` / `sulde-evo-audit-v1`)

`sulde-evo-audit` (`sulde.cli.evo_audit:main`, backed by `sulde/advisory/evo_audit.py`) is a strictly read-only, stdout-only CLI registered under `[project.scripts]` in `pyproject.toml`:

- **Flags (stdout-only; zero `--output`, `--write`, or `--apply` flags)**:
  - `--data-dir <PATH>`: optional telemetry root (defaults to `$SULDE_KB_HOME` or `<HOME>/.sulde/data/kb`).
  - `--window-days <INT>`: evaluation window in days (`1..90`, default `7`; invalid values fail closed with exit code `2`).
  - `--json` | `--markdown`: mutually exclusive output formats (default `--markdown`; specifying both fails closed with exit code `2`).
  - `--proposals-file <PATH>`: optional read-only JSON array of candidate proposals screened through Three-Ring classification and the North-Star five-question filter.
  - `--now <ISO8601>`: optional deterministic UTC clock override for reproducible audits.
- **Frozen `sulde-evo-audit-v1` Top-Level Schema**:
  `schema` (`"sulde-evo-audit-v1"`), `schema_version` (`1`), `execution_authority` (`"none_advisory_v1"`), `readonly_enforced` (`true`), `model_coupling` (`"none_external_only"`), `model_selection_owner` (`"external_host_or_orchestrator"`), `generated_at`, `window_days`, `data_dir_redacted` (`"<HOME>/.sulde/data/kb"` or `"<CUSTOM_DATA_DIR>"`), `overall_status` (`"healthy" | "proposals_generated" | "insufficient_data"`), `sources`, `sense_triggers`, `ring_policy`, `candidates`, `rejected_or_blocked`, `summary`.
- **0-Write, Bounded-I/O & Bytecode Guarantees**:
  - **Stdout-only 0-write guarantee**: Verified via `sys.addaudithook` (`0` write-mode `open` calls and `0` filesystem mutations) and live baseline SHA-256 / `mtime_ns` immutability checks.
  - **Bounded `<= 2 MiB` tail read**: Oversized JSONL logs (such as `host-capabilities.jsonl` or `advisory/observations.jsonl`) seek strictly the last `2 MiB` (`MAX_TAIL_BYTES = 2 * 1024 * 1024`), discard any partial leading line, and report `truncated_to_tail: true` and `tail_bytes_read`.
  - **Immutable RO SQLite URI**: SQLite telemetry (`hook-observer/observations.sqlite3`) is opened exclusively with `?mode=ro&immutable=1` (`uri=True`) so zero `-wal`/`-shm` sidecars or `mtime_ns` bumps occur.
  - **Zero bytecode & Zero PII**: Sets `sys.dont_write_bytecode = True` and `PYTHONDONTWRITEBYTECODE=1` before local imports (`0 .pyc`), and strips/redacts `cwd`, `query_head`, and embedded OS user paths prior to output.

### Phased rollout (`Phase E1 -> E2 -> E3`)

1. **Phase E1 — Read-Only Sense Baseline & Frozen Judge (Current)**: Delivers `spec/self-evolution-governance.md`, `tests/golden_replay/**`, and read-only `sulde-evo-audit`. Zero automatic edits, zero worktree synthesis, zero live state mutation.
2. **Phase E2 — Proposal-Gated Isolated Worktree Build (Future)**: Allows opt-in Ring 2/3 candidate synthesis inside isolated `.worktrees/evo-<id>` worktrees from verified Phase E1 triggers, screened by North-Star + Frozen Golden Replay Judge and gated by independent clean-context audit and explicit human merge approval.
3. **Phase E3 — Single-Slot Canary & 24h Auto-Rollback (Future)**: Activates the single in-flight canary slot monitored across `6 x 4h` (`24h`) tumbling UTC windows with deterministic auto-rollback on FP, latency, timeout, or contract regression. Ring 1 remains permanently `FROZEN`.

## Anti-Negative-Upgrade Proof Gate and Sealed Rollback

Before any evolution branch or release candidate merges into `main` or executes a four-target hot-upgrade (`python_site`, `codex_plugin`, `claude_plugin`, `agy_plugin`), it MUST pass the **Anti-Negative-Upgrade & Net-Lift Proof Gate** (`sulde-upgrade-proof-v1`) and seal a verified pre-upgrade rollback snapshot (`sulde-sealed-snapshot-v1`). Both mechanisms remain strictly pure-stdlib, zero-model-coupling (`model_coupling: none_external_only`, `model_selection_owner: external_host_or_orchestrator`), and non-authorizing (`execution_authority: none_advisory_v1`).

### Four-dimensional Pareto gate (`sulde-upgrade-proof` / `sulde-upgrade-proof-v1`)

`sulde-upgrade-proof` (`sulde.cli.upgrade_proof:main`, backed by `sulde/advisory/upgrade_proof.py`) evaluates a frozen `base_root` against a `candidate_root` in isolated `python -B` (`PYTHONDONTWRITEBYTECODE=1`, isolated `PYTHONPATH`) child processes over dual-track locked inputs:

1. **Dual-Track Locked Inputs**:
   - **Frozen Golden Judge Integrity (`verify_golden_judge_integrity`)**: Independently verifies canonical-LF `tests/golden_replay/MANIFEST.json` SHA-256 locks on BOTH `base_root` and `candidate_root`, plus byte-for-byte SHA-256 parity of `MANIFEST.json`, `replay_runner.py`, and all four locked fixture JSON files. Any 1-byte tamper or drift fails closed (`golden_judge_tampered`).
   - **Strictly Read-Only Redacted Telemetry & Low-Adoption Eviction Ratchet (`sample_redacted_telemetry`, `diagnose_low_adoption_evictions`)**: Reads bounded `<= 2 MiB` tails of `recall-log.jsonl`, `mem-adoption-log.jsonl`, `mem-adoption-health.jsonl`, `advisory/observations.jsonl`, and `advisory/hygiene-adoption.jsonl` with full PII/path scrubbing (`<HOME>`, `<REPO>`, `<EMAIL_REDACTED>`, `<TOKEN_REDACTED>`). Flags items with `injected_count >= 15` and `adoption_rate < 0.15` (or zero-hit `>= 15`) as `evict_or_demote` / `narrow_or_evict` candidates sorted by wasted injections.
2. **Interleaved Isolated A/B Execution (`run_interleaved_ab_benchmark`)**: Executes 1 warmup pair followed by `rounds` (default `5`) alternating paired rounds (`A->B`, `B->A`, ...) across `host_envelope`, `problem_triage`, `agent_security_hint`, `prompt_noise`, and anonymized telemetry replay probes to cancel OS scheduling/cache jitter, alongside frozen golden replay and deterministic governance capability self-checks.
3. **Four-Dimensional Pareto Verdict (`evaluate_pareto_verdict`)**:
   - **Fail-Closed `NEGATIVE_REGRESSION` (exit `1`)** on ANY of: tampered judge (`golden_judge_tampered`), FP regression (`candidate.fp_rate > base.fp_rate` or `> 0.05`), recall regression (`candidate.positive_recall < base.positive_recall` or `< 0.90`), resilience/anti-Goodhart failure, latency regression (`p50_ms` or `p95_ms` exceeding `+max(1.5ms, 10%)`), `PreInvocation` budget breach (`peak_pre_invocation_chars > 900`), unjustified prompt bloat (`avg_pre_invocation_chars > base` without strict quality/adoption gain), or capability self-check failure.
   - **High-Priority Subtraction Upgrades (`subtraction_upgrade: true` -> `NET_POSITIVE`, exit `0`)**: Reducing `avg_pre_invocation_chars` (`delta <= -1.0`), improving both `p50_ms` and `p95_ms` by `>= max(1.5ms, 10%)` with paired interleaved round majority, or evicting low-adoption noise (`evicted_noise_count > 0`) with zero quality regression is explicitly rewarded as `NET_POSITIVE`. Verified quality/adoption lift or verified governance capability additions (`100%` behavioral self-check pass) also yield `NET_POSITIVE`.
   - **`NEUTRAL_NO_LIFT` (exit `1`)**: Zero regression with zero positive lift (churn without proof) does not pass the gate; invalid arguments or I/O failures exit `2`.

### Sealed pre-upgrade snapshot & atomic rollback (`sulde-sealed-snapshot-v1`)

`scripts/release/configure-global.py` (backed by `sulde/advisory/sealed_rollback.py`) provides mandatory `--snapshot-prev` and `--rollback` release operations while forwarding global rule/toggle flags to `scripts/kb/configure-global.py`:

- **`--snapshot-prev`**: Enforces `SULDE_TEST_MODE=1` isolation and refuses symlinks/reparse points; copies all present targets (`python_site`, `codex_plugin`, `claude_plugin`, `agy_plugin`) excluding `__pycache__`/`*.pyc` plus `host-features.json` (preserving differential host toggles); writes per-file SHA-256 and deterministic `tree_sha256` into atomic `MANIFEST.json` (`mkstemp` + `fsync` + `os.replace`) and updates `LATEST.json` atomically.
- **`--rollback`**: Verifies `MANIFEST.json` and EVERY archived file SHA-256 fail-closed BEFORE mutating any target; stages verified trees into sibling directories on the same filesystem; atomically swaps old targets to `.rollback-prev-*` and staged trees into target paths (`os.replace`); restores `host-features.json` atomically; verifies post-rollback `tree_sha256` matches `MANIFEST.json` 100% bit-for-bit before removing `.rollback-prev-*`. Any mid-way failure restores all previously swapped targets and `host-features.json` before raising.
- **Mandatory Upgrade Gate Sequence**: `sulde-upgrade-proof` (`NET_POSITIVE`, exit `0`) -> `configure-global.py --snapshot-prev` -> four-target hot-upgrade -> on any post-upgrade regression, `configure-global.py --rollback`.

## Cross-references

- [task-authoring.md](task-authoring.md) — D01 engineering invariants, `S1/S2/S3` multi-worker verification governance, and task-level closeout discipline.
- [verification-plan.md](verification-plan.md) — `sulde-verification-plan-v2` and `V1–V7` verification taxonomy integration with `sulde-golden-replay-v1` and `sulde-evo-audit-v1`.
- [anti-self-deception-eval.md](anti-self-deception-eval.md) — Offline dual-metric anti-gaming principles and blind adversarial probe discipline.
- [agent-injection-defense.md](agent-injection-defense.md) — Non-authorizing `advisory-v1` boundary, `FORBIDDEN_MODEL_KEYS` parity, and prompt-injection shadow telemetry contract.
