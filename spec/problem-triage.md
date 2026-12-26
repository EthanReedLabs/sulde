# Problem Triage Gate & Pre-Plan Diagnosis Contract

This is the authoritative living specification for Sulde's **7-Class Problem Triage Gate** (`sulde-problem-triage-v1`) and its companion **Cross-Service Topology Self-Check** (`sulde-topology-checks-v1`). Its single source of truth in code is `sulde/advisory/problem_triage.py`, consumed by `sulde/advisory/guardian.py`, `hooks/lib/agy_dedup.py`, `hooks/lib/agy_adapter.py`, `scripts/kb/diagnostic_chain.py`, and `scripts/kb/execution_method.py`.

## 1. Seven Problem Classes (`PROBLEM_CLASSES`)

Before proposing a remediation plan, editing code, or signing off a review, classify the problem into one or more of the seven canonical classes:

| # | Key | Class Title | Systemic | Required Route | Forbidden Shortcut |
|:-:|---|---|:-:|---|---|
| ① | `point_defect` | 点状实现缺陷（补丁级） | No | 最小精准修复 + 负向单测锁死（禁无关重构） | 借点状缺陷顺手无关重构或扩大改动面 |
| ② | `architecture_topology` | 架构与拓扑结构性问题 | **Yes** | 先写 ADR 多方案定量权衡 + 解耦所有权与进程生命周期 + 故障注入验收 | 调超时 / 加 sleep / 静默吞错补丁 |
| ③ | `contract_drift` | 跨组件协议与契约漂移 | **Yes** | 单一事实源契约钉死 + 真依赖集成测试入 CI | 造更复杂假 Mock 掩盖协议漂移 |
| ④ | `consistency_resilience` | 资金/数据一致性与韧性问题 | **Yes** | 状态机区分硬撤销与瞬态抖动 + 幂等/断点保护 + 未知先回读 | 整单作废、盲重放写入或跳过对账 |
| ⑤ | `platform_delivery` | 平台/环境/构建交付问题 | No | 声明式配置/平台抽象锁死 + 目标平台实机或容器回归 | 仅靠本机特例脚本或假设跨平台等价 |
| ⑥ | `observability_blindspot` | 可观测性与验收盲区问题 | **Yes** | 禁静默吞错 + 消费端 SLI/告警同批交付 + 跨周期主路径验收 | 静默吞错、无告警上线或仅凭局部单测结案 |
| ⑦ | `cross_cutting_baseline` | 全局横切规范缺失（UI/安全/权限） | **Yes** | 先立唯一全局基线与共享底座，再分批消费 + 自动巡检 | 各模块局部打补丁导致横切规范持续漂移 |

Systemic classes are frozen as `SYSTEMIC_CLASS_INDICES = {2, 3, 4, 6, 7}` (`②/③/④/⑥/⑦`).

## 2. Three Mandatory Pre-Plan Questions (`PRE_PLAN_QUESTIONS`)

Before outputting any fix proposal, architecture redesign, or remediation plan, explicitly answer all three questions:

1. 滚动发版、多副本、进程重启或跨平台切换时，本问题是否会换种方式复发？
2. 是否涉及跨服务协议契约、资金/状态失血或组件所有权错配？
3. 对应可观测性（日志/指标/告警）与防复发回归测试是否与代码同批交付？

## 3. Hard Governance Rules

### 3.1 Systemic Debt Closure Discipline
- **No Band-Aid Closure for ②/③/④/⑥/⑦**: When a problem hits any systemic class (`②/③/④/⑥/⑦`), shipping a local timeout tweak, `sleep`, silent error swallowing, complex fake mock, or narrow-diff patch as final closure is forbidden. The work must first produce a root-cause ADR (with quantitative multi-option trade-offs), a single-source contract, a resilient idempotent state machine, consumer-side observability closure, or a unique global baseline according to its class.
- **「最小充分设计 (minimal sufficient design)」≠「最小文件 Diff (minimal file diff)」**: Consistent with [task-authoring.md](task-authoring.md) D01-1, minimal sufficient design changes the smallest *complete* behavior chain required by the problem class. Turning a ②/③/④/⑥/⑦ systemic defect into a minimal local file diff is an incomplete and invalid design, not a minimal design.

### 3.2 Proactive Trigger Timing & Anti-Noise Discipline
- **Before First `Write`/`Edit`**: Prompt triage (`TRIAGE_HEADER = "[Sulde 问题定性分诊；仅建议，不改变权限]"`) is proactively delivered across Antigravity (`PreInvocation`), Codex (`UserPromptSubmit`), and Claude (`UserPromptSubmit`) during read-only RCA (`readonly_rca`), architecture evaluation and implementation planning (`plan_design`), independent code/plan review (`review_audit`), and repair/refactor turns (`repair_edit`), before any file mutation begins.
- **Pure, Bounded, Zero-I/O Prompt Classification**: `classify_prompt` and `render_triage_hint` perform zero disk, network, or subprocess I/O and keep rendered hints bounded (`<= 480` characters).
- **Read-Only Plan/RCA Isolation**: Pure read-only RCA and planning turns proactively receive `[Sulde 问题定性分诊]` while keeping `[Sulde 主动复用辅助]` suppressed.
- **Same-Session Deduplication (`agy_dedup`)**: Within a turn, identical triage is emitted at most once (step 1 only); across turns in the same session, identical triage fingerprints are suppressed and re-emitted only when the triage fingerprint changes (e.g., switching problem classes) or after compaction / periodic refresh.
- **Strict Anti-Noise Suppression**: Triage MUST stay silent (`should_emit=False`) on empty input, casual chat, bare continuations (`进入下一步` / `continue the approved task`), explicit leading pause/cancel imperatives, pure single-fact read queries, and bare symptom-only utterances without RCA, planning, review, or fix intent.

### 3.3 Cross-Service & Deployment Topology Self-Check (`sulde-topology-checks-v1`)
- `scripts/kb/diagnostic_chain.py::query()` emits an additive `topology_checks` projection alongside unchanged `review_checks` (`sulde-review-checks-v1`).
- It performs a bounded single-repository scan (`coverage: "single_repo_bounded"`, at most 6 deterministic items) covering shared-state/lifecycle (②), cross-service contract boundaries (③), billing/consistency resilience (④), silent exception swallowing / observability blindspots (⑥), and cross-cutting policy baselines (⑦).
- Every item carries `assessment: "needs_cross_service_review"`, deterministic `id`, source-bound `sha256` entries, and `pre_plan_questions`, and participates in `observation_id`.
- **Scope Limit**: A single-repository bounded scan surfaces review cues only. It never proves cross-repository runtime topology, absence of external callers, or final root cause.

## 4. Independent Auditor / Reviewer P0 Veto Check (`P0_AUDIT_VETO_RULE`)

- **P0 Veto Finding**: Treating any `②/③/④/⑥/⑦` systemic debt as a local timeout/sleep/swallow-error/minimal-diff patch is a **P0 veto finding** (`P0 明确规则阻断发现`).
- **Mandatory Rejection**: Independent reviewers and auditors MUST reject (`FAIL` / `❌ block`) and MUST NOT sign off `PASS` / `✅ merge OK` when a candidate misclassifies systemic debt as a point patch or skips the three pre-plan questions without evidence.
- **Unified Skill Consumption**: This P0 veto gate is enforced across review and troubleshooting entrypoints via this single specification: [task-authoring.md](task-authoring.md), `skills/dev/code-review/SKILL.md`, `skills/coordinator/handoff-code-review/SKILL.md`, `skills/coordinator/multi-source-review/SKILL.md`, `skills/dev/bug-hunt/SKILL.md`, and `skills/dev/crash-fix/SKILL.md`.

## 5. Non-Authorizing Advisory Boundary & Observation Hygiene

- **Zero Runtime Execution Veto**: Hook callbacks, `sulde/advisory/guardian.py`, `hooks/lib/agy_adapter.py`, and `scripts/kb/diagnostic_chain.py` remain strictly non-authorizing advisory (`advisory-v1`). They never emit tool execution veto keys (`permissionDecision`, `permissionDecisionReason`, `updatedInput`, `continue`, `stopReason`) and never alter native host permissions or sandbox policy.
- **Separation of Veto Ownership**: The P0 veto belongs strictly to **human and independent review verdicts**, never to Hook interception or automated tool blocking.
- **Observation Privacy**: Triage metadata never writes raw user prompt text into `observations.jsonl` and must maintain zero `event_observer` contract violations.
