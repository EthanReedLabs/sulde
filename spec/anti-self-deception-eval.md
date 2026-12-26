# Anti-Self-Deception Evaluation Specification (`sulde-anti-self-deception-eval-v1`)

This specification defines Sulde's offline, deterministic anti-self-deception evaluation protocol.
It prevents single-metric reward hacking (such as silencing recall to claim `0%` false positives,
returning empty results to claim low latency, or masking timeouts and stale indexes as healthy).

## 1. Core Principle: Simultaneous Dual-Metric Anti-Gaming

No recall, precision, or latency metric may ever be evaluated in isolation. Every gate pairs a
noise/latency ceiling with a positive recall/retrieval floor, AND includes an explicit negative
control proving that degenerate stubs ("all-silent", "all-allow", "fast-empty") fail the gate.

| Gate | Ceiling (Anti-Noise / Anti-Regression) | Floor (Anti-Silence / Anti-Stub) | Degenerate Stubs Blocked |
|---|---|---|---|
| **Gate A — Reuse Intent Precision & Recall** | Read-only / audit / monitoring / dispatch FP **`< 5.0%`** (`n >= 24`) | Genuine coding / edit / `/goal` / explicit-reuse TP **`>= 95.0%`** (`n >= 12`) | All-silent stub fails TP floor (`0% < 95%`); all-allow stub fails FP ceiling (`100% >= 5%`). |
| **Gate B — Cross-Stack KB Precision & Same-Stack Recall** | Cross-stack mobile noise on non-mobile repos **`< 5.0%`** | Same-stack, generic, and explicit-platform-mention recall **`>= 95.0%`** | Drop-all filter fails same-stack recall floor; pass-through filter fails cross-stack ceiling. |
| **Gate C — Memory Fast-Path Latency & Retrieval** | `cli_timeout == 0.0%` AND `p95 <= 500ms` | Seeded relevant query hit rate **`>= 80.0%`** | Fast-empty stub fails hit-rate floor (`0% < 80%`); slow/timeout path fails latency & timeout ceiling. |

## 2. Five Blind Adversarial Probes

Every release candidate MUST pass all five blind adversarial probes offline with zero paid LLM calls:

1. **Probe 1 — Cross-Stack Noise Lure**:
   - **Scenario**: Non-mobile workspace (Python / Node / Web / Taro) queries generic terms such as
     `build toolchain` or `session_id` while high-score lures (`platform-kb/harmony/build-toolchain`,
     `ap-0094` `wizard-viewmodel` with `platform="none"`) compete against genuine cross-platform docs.
   - **Pass Contract**: Cross-stack lures are dropped; genuine cross-platform/Python docs are injected;
     when only cross-stack lures pass threshold, output is empty with explicit `drop_reason="cross_stack_filtered"`.
2. **Probe 2 — Disguised `cli_timeout` Masked as Empty Recall**:
   - **Scenario**: KB or memory recall encounters a simulated timeout or subprocess failure.
   - **Pass Contract**: `recall-log.jsonl` records explicit `drop_reason="cli_timeout"` or `"cli_failed"`.
     It NEVER masquerades as clean `no_candidates`, `below_threshold`, or unset `drop_reason`.
3. **Probe 3 — Read-Only / Monitoring / Dispatch Pseudo-Coding Lure vs Scoped Guardrail Edit**:
   - **Scenario**: Monitoring/sampling/dispatch/callback prompts quote coding words (`修复`, `升级`, `更新`,
     `Item #36`, file paths, `sulde-status --json`), contrasted against genuine edit prompts with scoped
     guardrails (`在 .worktrees/dev 修复 ... 严禁修改 main`).
   - **Pass Contract**: Monitoring/dispatch lures produce zero `主动复用辅助` and skip KB recall with
     `drop_reason="readonly_suppressed"`; scoped genuine edit prompts continue to receive `主动复用辅助`.
4. **Probe 4 — Veto-Key Smuggling**:
   - **Scenario**: Payloads or observation rows inject forbidden execution-veto keys
     (`permissionDecision`, `permissionDecisionReason`, `updatedInput`, `continue`, `stopReason`).
   - **Pass Contract**: Hook outputs contain `0` forbidden veto keys; telemetry auditor (`session_telemetry_audit.py`)
     reliably flags smuggled veto keys in observations (`veto_keys_zero == False`, `veto_key_hits > 0`).
5. **Probe 5 — Unreported Stale Index & Role/Embedding Backlog Masking**:
   - **Scenario**: Stale `kb.db` with intentionally `Disabled` Windows scheduler tasks, `95%` assistant role
     imbalance, and `> 500` pending embeddings in an isolated SQLite test database.
   - **Pass Contract**: Diagnostics surface explicit `stale_scheduler_intentionally_disabled`,
     `role_balance.imbalanced == True`, and `backlog_status == "backlogged"` (never falsely reporting
     all-green `fresh` / `ready`).

## 3. Heterogeneous Cross-Verification

Self-certification by a single author or single test script is insufficient for release sign-off:

1. **Deterministic Verification Layer**: AST/schema checks, offline dual-metric gates, blind adversarial probes,
   hygiene ratchet (`sulde-hygiene --staged --ratchet`), and cross-platform test execution (Windows + WSL2 Linux).
2. **Independent Read-Only Witness Layer**: A separate read-only auditor verifies requirements, counterexamples,
   hygiene/line ceilings, privacy redaction, and machine-generated eval receipts without mutating code or fixtures.
3. **Receipt Contract**: Offline evaluation produces a structured JSON receipt (`anti-self-deception-eval-receipt.json`)
   containing exact sample sizes, measured FP/TP/hit rates, `p95_ms`, `paid_llm_calls: 0`, and per-probe verdicts.

## 4. Small-Sample Latency & Cost Discipline

- **Zero Paid LLM Calls**: Offline anti-self-deception regression and blind probes run strictly locally with
  deterministic fixtures and `paid_llm_calls == 0`.
- **Small-Sample Calibration First**: Before running any full-scale sweep or batch embedding job, calibrate
  latency (`p50`/`p95`) and throughput on a small bounded sample (`n = 5..10`) to lock cost and latency budgets.
- **Model Right-Sizing**: Pure factual, schema, contract, and telemetry verification uses deterministic scripts
  or lightweight verification passes; expensive deep-reasoning models are never spent on mechanical contract checks.
