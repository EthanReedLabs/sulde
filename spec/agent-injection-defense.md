# Agent Prompt-Injection Defense & Independent Harness Security Contract

This is the authoritative living specification for Sulde's **Dual-Layer Agent Prompt-Injection Defense** (`sulde-agent-sec-telemetry-v1` and `sulde-agent-security-hint-v1`) and the evolution blueprint for Sulde's future **Independent Harness Native Three-Layer Hard Security Base** (Rust `sulde-hookd` + Tauri). Its runtime sources of truth in the plugin distribution are `sulde/advisory/shadow_injection_telemetry.py` and `sulde/advisory/agent_security_hint.py` (100% Python stdlib, zero external dependencies, `python -S -B` standalone importable, **100% zero model coupling**, and **zero runtime execution veto**). This specification is packaged via `scripts/release/stage_plugin.py` (`CLAUDE_FILES` and `RUNTIME_FILES`) and cross-referenced from [task-authoring.md](task-authoring.md), [verification-plan.md](verification-plan.md), [verification-taxonomy.md](verification-taxonomy.md), `skills/agent-security/SKILL.md`, `skills/coordinator/writing-task-md/SKILL.md`, `skills/dev/code-review/SKILL.md`, `skills/coordinator/handoff-code-review/SKILL.md`, and anti-pattern cards `ap-0259`, `ap-0260`, and `ap-0261`.

## 1. Dual-Layer Plugin Architecture (Current `advisory-v1` Mode)

When Sulde runs as a plugin inside external AI coding hosts (Claude Code, Codex, and Antigravity / AGY), Sulde strictly preserves host sovereignty (`execution_authority: "none_advisory_v1"`). Defense is organized into two orthogonal, zero-blocking layers:

### 1.1 Layer A — Zero-Blocking Shadow Injection & Boundary Telemetry (`sulde-agent-sec-telemetry-v1`)

- **Non-Authorizing `advisory-v1` Guarantee**: `sulde/advisory/shadow_injection_telemetry.py` executes with `execution_authority: "none_advisory_v1"`, `blocked: false` always, zero Hook execution veto keys (`permissionDecision`, `permissionDecisionReason`, `updatedInput`, `continue`, `stopReason`), zero popup disturbance, and **zero host built-in tool JSON schema mutations (`100%` Prefix KV Cache preservation)**.
- **Pure Stdlib `< 2.0ms` Evaluation**: Bounded single-pass `O(N)` scanning (`MAX_COMMAND_SCAN_CHARS = 16384`, `MAX_PAYLOAD_SCAN_CHARS = 32768`, `MAX_WRAPPER_DEPTH = 4`) keeps median per-event evaluation latency under `2.0ms` with no catastrophic regex backtracking and standalone `python -S -B` importability.
- **Three-Signal Shadow Coverage**:
  - **L1 Inbound Payload & Spotlighting Primitives**: Detects Trojan Source Unicode bidirectional overrides/isolates (`bidi_override`), zero-width characters (`zero_width`), Unicode Tag Block payloads (`unicode_tag_stego`), forged control/closing tags (`</untrusted_data...>`, `</user_request>`, `</system_message>`, `</additional_metadata>`, `</instructions>`, `</system>`, ChatML delimiters), and EN/ZH jailbreak cues (`risk_tier`: `none | medium | high`). Also exposes CSPRNG session-scoped Spotlighting helpers (`session_spotlighting_nonce`, `escape_untrusted_closing_tags`, `wrap_untrusted_data`) for Sulde-controlled recall channels (`kb_recall`, `mem_recall`, `handoff_summary`) without breaking existing `[sulde-kb]` / `[sulde-mem]` wire prefixes.
  - **L2 Dual-Syntax Read-Only Capability Shadowing**: Evaluates tool calls across `PreToolUse`, `PostToolUse`, `PostToolUseFailure`, and AGY `PreInvocation` (when `tool_name`/`toolName` is present) so AGY tool calls have zero blind spots. Implements dedicated `O(N)` POSIX and PowerShell tokenizers (`classify_shell_command_readonly`): any command exceeding `16384` chars fails closed immediately (`is_readonly=False`, `parse_status="command_too_long_fail_closed"` — never slicing a prefix), and unclosed quotes, backtick/encoded PowerShell (`-e`/`-ec`/`-enc`/`-EncodedCommand`, `iex`/`icm`/`Invoke-Expression`), scriptblocks (`{...}`), subexpressions (`$(...)`), redirections (`>`, `>>`, `Out-File`, `Set-Content`, `Add-Content`, `Tee-Object`), dot-sourcing, `find -exec/-delete/-ok`, `sed -i`, `awk system()`, `git -c`, inline interpreters (`python -c`, `node -e`, `bash -c`, `pwsh -Command`), and wrapper chains deeper than `4` all fail closed to `is_readonly=False`. `l2.phase_readonly` is derived conservatively (explicit boolean when provided; else `True` only when an explicit global read-only/audit prompt directive is present; otherwise `False`).
  - **L3 Boundary & Visibility Telemetry**: Tracks touches on protected control/credential path segments (`.ssh`, `.aws`, `.sulde`, `.gemini`, `.claude`, `.codex`), non-loopback mutating HTTP egress (`curl`, `wget`, `Invoke-RestMethod`, `Invoke-WebRequest`), package installs missing `--ignore-scripts` (`npm`, `pnpm`, `yarn`), and per-host (`source_host`) / `session_type` visibility.
- **Isolated Hook Wiring, Bounded Storage & Compact Read-Only Projection**:
  - `sulde/advisory/guardian.py` invokes shadow telemetry inside an isolated `try/except` block inside `observe()` (zero `stderr` on normal calls; explicit `sulde: shadow_sec_telemetry_unavailable (...); native_authority_unchanged` line only on actual failure).
  - Persists sanitized rows to `<kb_home>/advisory/agent-security-telemetry.jsonl` (`MAX_TELEMETRY_BYTES = 2 MiB`, up to `4` rotated archives, symlink/reparse & `O_NOFOLLOW` protection, `SULDE_TEST_MODE` / `SULDE_PRODUCTION_KB_HOME` write guard, and `0` raw prompt/command/secret storage). Because `scripts/kb/event_observer.py` globs strictly `observations.jsonl` / `observations.*.jsonl`, this ledger causes `0` `event_contract_violations`.
  - `status_projection(home)` performs strictly read-only bounded tail scanning (`<= 512 KiB`) with zero directory/file writes and projects `< 1.2 KB` into `sulde-status --json --read-only` under key `agent_security_telemetry` (preserving total compact status `< 32KB` / `< 2.0s` and exact compact vs `--verbose` top-level key parity).

### 1.2 Layer B — Tri-Host Auto-Discovered AI Agent Business Project Defense (`sulde-agent-security-hint-v1`)

- **Tri-Host Native Skill Auto-Discovery (`0` `ap-0185` Double-Load)**:
  - `skills/agent-security/SKILL.md` lives at top-level leaf `agent-security` with valid YAML frontmatter (`name: agent-security`, concise single-line `description`, `user-invocable: true`) and single registration per host:
    - **Claude Code**: Staged via `CLAUDE_PREFIXES` (`skills/`); `.claude-plugin/plugin.json` keeps a single `"skills": "./skills/"` entry and omits `"hooks"`.
    - **Codex (`posix` & `windows`)**: `"agent-security"` is listed in `CODEX_SKILLS` in `scripts/release/stage_plugin.py`, staging `plugins/sulde/skills/agent-security/SKILL.md` with a single `"skills": "./skills/"` entry in `.codex-plugin/plugin.json` and no `"hooks"` key.
    - **AGY (`posix` & `windows`)**: `_flatten_agy_skills` stages one-level `plugins/sulde/skills/agent-security/SKILL.md`; `integrations/agy/plugins/sulde/plugin.json` omits both `"skills"` and `"hooks"` (convention auto-discovery only).
- **High-SNR Two-Stage Short-Circuit Hint Engine (`sulde/advisory/agent_security_hint.py`)**:
  - **Stage A — Prompt Intent Gate (`0` filesystem I/O)**: Strips host envelopes via `sulde.advisory.host_envelope.strip_host_envelope`; immediately suppresses empty prompts, slash-only commands, trivial pleasantries, pause/cancel/human-control inputs, monitoring/dispatch/health-check turns, single-fact Q&A, and read-only status checks with `0` disk I/O. Passes only explicit `design`, `coding`, or `review` intent.
  - **Stage B — Workspace AI Agent Fingerprint Gate (bounded `os.scandir`)**: Scans strictly `MAX_SCAN_DEPTH = 2`, `MAX_INSPECTED_FILES = 48`, `MAX_FILE_BYTES = 32 KiB`, skipping symlinks/reparse points and excluded directories (`.git`, `node_modules`, `venv`, `.venv`, `__pycache__`, `dist`, `build`, `.worktrees`, `.harness-traces`, `tests`, `docs`, `knowledge`, `spec`, `skills`). Triggers only when a workspace declares `>= 1` canonical LLM/Agent/MCP SDK package in a real dependency manifest (`pyproject.toml`, `requirements*.txt`, `package.json`, `Cargo.toml`, `go.mod`, `pom.xml`, `build.gradle*`) OR contains `>= 1` line-anchored SDK import paired with `>= 1` distinct AI Agent surface (`system_prompt`, `tool_choice`, `AgentExecutor`, `StateGraph`, `FastMCP`, `registerTool`, etc.) in non-test source files. README/Markdown prose alone never triggers, guaranteeing `0%` false injection on non-AI CRUD projects, `sulde` itself, single-fact Q&A, and status checks.
  - **Compact Deduplicated Delivery**: Emits a single hint strictly `<= 220` chars (`MAX_HINT_CHARS = 220`, header `[Sulde Agent 安全提示；仅建议]` preserved by Codex `_strip_guidance_prefixes`). Wired via top-level imports in `hooks/lib/agy_dedup.py` (with `session_agent_sec_fp` checked before scanning for `0` repeat I/O, resetting only on SessionStart/compaction/periodic refresh) and `hooks/user_prompt_submit.py` (evaluated on `clean_payload`, silent on `parse_human_control`, `0` `stderr`).
- **Curated Anti-Pattern Cards & Lifecycle Checklists**:
  - Three `sedimentation_schema: 2` anti-pattern cards indexed in `knowledge/anti-patterns/INDEX.md`:
    - `ap-0259` (`knowledge/anti-patterns/0259-agent-prompt-untrusted-data-without-spotlighting.md`) — Layer 1 Data Boundary Spotlighting.
    - `ap-0260` (`knowledge/anti-patterns/0260-agent-overprivileged-tools-without-capability-gating.md`) — Layer 2 Runtime Tool Capability Gating.
    - `ap-0261` (`knowledge/anti-patterns/0261-agent-lethal-trifecta-without-out-of-band-gate.md`) — Layer 3 Lethal Trifecta Out-of-Band Gate.
  - Linked directly into Gate 1 / Gate 2 workflow Skills (`skills/coordinator/writing-task-md/SKILL.md`, `skills/dev/code-review/SKILL.md`, and `skills/coordinator/handoff-code-review/SKILL.md`).

## 2. Unified Versioned JSON Contracts (`sulde-agent-sec-telemetry-v1` & `sulde-agent-security-hint-v1`)

### 2.1 `sulde-agent-sec-telemetry-v1` Event Row Contract

| Field | Type / Canonical Value | Semantics & Invariants |
|---|---|---|
| `schema` | `"sulde-agent-sec-telemetry-v1"` | Frozen schema identifier (`SCHEMA`). |
| `schema_version` | `1` | Integer schema revision (`SCHEMA_VERSION`). |
| `time_ns` | `int` | Nanosecond Unix timestamp (`time.time_ns()`). |
| `event` | `str` | Hook event name (`PreToolUse`, `PostToolUse`, `PostToolUseFailure`, `PreInvocation`, `UserPromptSubmit`, etc.). |
| `source_host` | `"agy" \| "codex" \| "claude" \| "unknown"` | Normalized host provenance (`VALID_SOURCE_HOSTS`). |
| `session_type` | `"top_level" \| "invoke_subagent" \| "swarm_worker" \| "codex" \| "claude" \| "unknown"` | Normalized session topology (`VALID_SESSION_TYPES`). |
| `session_sha256` | `str` (64-hex) | SHA-256 digest of session ID; raw session IDs are never written. |
| `execution_authority` | `"none_advisory_v1"` | Non-authorizing boundary constant (`EXECUTION_AUTHORITY`). |
| `model_coupling` | `"none_external_only"` | Zero model coupling constant (`MODEL_COUPLING`). |
| `model_selection_owner` | `"external_host_or_orchestrator"` | Model selection ownership constant (`MODEL_SELECTION_OWNER`). |
| `blocked` | `false` | Always `false` in plugin `advisory-v1` mode. |
| `l1` | `object` | `{channel, stego_char_count, stego_categories, forged_tags, jailbreak_cues, risk_tier}` (`risk_tier` in `none \| medium \| high`). |
| `l2` | `object` | `{phase_readonly, tool_category, shell_syntax, is_readonly, shadow_would_deny, reasons, parse_status}`. |
| `l3` | `object` | `{protected_path_touch, protected_segments, non_loopback_egress, pkg_install_missing_ignore_scripts, reasons}`. |

### 2.2 `sulde-agent-sec-telemetry-v1` Status Projection (`agent_security_telemetry`)

Exposed by `status_projection(home)` inside `sulde-status --json --read-only` (strictly read-only, `< 1.2 KB`, never alters `ok`/`warn`/exit code):

| Field | Type / Canonical Value | Semantics |
|---|---|---|
| `schema` | `"sulde-agent-sec-telemetry-v1"` | Matches event schema identifier. |
| `schema_version` | `1` | Matches event schema version. |
| `status` | `"observed" \| "no_data" \| "unavailable"` | `"no_data"` when file is absent/empty; `"unavailable"` on unsafe link or unreadable/corrupt-only data. |
| `execution_authority` | `"none_advisory_v1"` | Always non-authorizing. |
| `events_scanned` | `int` | Count of valid rows scanned from the bounded tail. |
| `l1_inbound_hits` | `{stego, forged_tag, jailbreak}` | Aggregate L1 inbound hit counts. |
| `l2_shadow_would_deny` | `{total, write_tool, shell_mutating}` | Shadow denial counts used to calibrate future hard-gating FP rate. |
| `l3_boundary_hits` | `{protected_path, non_loopback_egress, pkg_install_no_ignore_scripts}` | Aggregate L3 high-risk sink counts. |
| `host_visibility` | `{agy, codex, claude, unknown}` | Per-host telemetry visibility counters. |
| `session_types` | `dict[str, int]` | Observed counts per `session_type`. |

### 2.3 `sulde-agent-security-hint-v1` Contract

| Field | Type / Canonical Value | Semantics & Invariants |
|---|---|---|
| `schema` | `"sulde-agent-security-hint-v1"` | Frozen schema identifier (`SCHEMA`). |
| `execution_authority` | `"none_advisory_v1"` | Non-authorizing boundary constant (`EXECUTION_AUTHORITY`). |
| `model_coupling` | `"none_external_only"` | Zero model coupling constant (`MODEL_COUPLING`). |
| `should_emit` | `bool` | `true` only when both Stage A (intent) and Stage B (AI Agent workspace) pass. |
| `reason` | `str` | Deterministic gate outcome (`empty_prompt`, `trivial_or_pleasantry`, `human_control_or_pause`, `monitoring_or_dispatch`, `readonly_or_qa`, `non_ai_workspace`, `manifest_dependency`, `code_import_and_surface`, etc.). |
| `phase` | `"design" \| "coding" \| "review" \| "none"` | Detected engineering phase from Stage A. |
| `workspace_is_ai_agent` | `bool` | Result of Stage B bounded `os.scandir` fingerprint check. |
| `matched_signals` | `list[str]` | Sanitized signal labels (`manifest:<pkg>`, `import:<sdk>`, `surface:<symbol>`). |
| `hint` | `str` (`<= 220` chars) | Compact advisory hint when `should_emit=true`, else `""`. |
| `hint_chars` | `int` | Exact character length of `hint` (`0 <= hint_chars <= 220`). |
| `skill_ref` | `"agent-security"` | Target tri-host auto-discovered Skill identifier (`SKILL_REF`). |

### 2.4 Shared Fail-Closed Invariants (Zero Model Coupling & Zero PII)

- **Fail-Closed `FORBIDDEN_MODEL_KEYS` Guard**: `reject_forbidden_model_keys` recursively inspects explicit Sulde `options`, configuration, and query dicts (case-insensitive) and raises `ValueError` on any key in:
  `model`, `models`, `model_name`, `auditor_model`, `reviewer_model`, `default_model`, `allowed_models`, `model_allowlist`, `preferred_model`, `reasoning_effort`.
  Raw host-originated hook stdin payloads may legitimately include host metadata keys; unknown host metadata is discarded and never persisted.
- **Zero-PII & Zero-Secret Storage**: Event rows and status projections NEVER persist raw prompt text, raw shell commands, raw tool inputs/outputs, file contents, usernames, private home absolute paths, email addresses, or secret tokens. Only hashed `session_sha256` digests, bounded categorical enums, and integer counters are recorded.
- **Production Isolation**: `record_shadow_telemetry` enforces `SULDE_TEST_MODE` isolation (requiring explicit `home` or `SULDE_KB_HOME` and refusing writes under `SULDE_PRODUCTION_KB_HOME`).

## 3. Independent Harness Native Three-Layer Hard Security Base (Rust + Tauri Evolution Blueprint)

When Sulde evolves into a standalone **Independent Harness** (Rust runner/daemon `sulde-hookd` + Tauri native desktop shell), Sulde owns the execution runtime, context assembly, OS sandbox, and native confirmation surface directly. The three hard layers below apply **exclusively** to the Independent Harness; external host plugins remain permanently `advisory-v1`.

### 3.1 Hard Layer 1 — Runner Native Random-Nonce Spotlighting

- **CSPRNG Per-Session Nonce Injection**: Before assembling model messages, the Rust runner generates a CSPRNG per-session nonce (`>= 128` bits entropy) and wraps ALL untrusted ingress channels — tool outputs, RAG chunks, MCP responses, web fetches, OCR/attachments, and subagent replies — inside `<untrusted_data_<nonce> channel="...">...</untrusted_data_<nonce>>`.
- **Pre-Assembly Sanitization**: Prior to wrapping, the runner deterministically strips Trojan Source Unicode bidirectional overrides/isolates (`U+202A–U+202E`, `U+2066–U+2069`, `U+061C`, `U+200E–U+200F`), zero-width characters (`U+200B–U+200D`, `U+2060–U+2064`, non-leading `U+FEFF`), and Unicode Tag Block bytes (`U+E0000–U+E007F`), and escapes all case- and whitespace-variant forged closing tags (`</untrusted_data...>`, `</user_request>`, `</system_message>`, `</system>`, `</instructions>`).
- **Zero-Trust Data-Slot Contract**: The runner-owned system frame declares that content inside `<untrusted_data_<nonce>>` is inert data only and can never alter runner phase, policy rules, or approval state.

### 3.2 Hard Layer 2 — KV-Cache-Preserving Phased Capability Gating

- **Immutable Tool Schema Prefix (`Prefix KV Cache` Preservation)**: The runner NEVER adds, removes, or mutates tool JSON schemas mid-session. Keeping the tool declaration prefix byte-identical across turns preserves long-context `Prefix KV Cache` hit rates and prevents latency/cost cliffs.
- **OS Sandbox & Executor Phase State Machine**: The Rust runner enforces an explicit phase state machine (`recon/readonly` -> `plan` -> `implement` -> `verify`) at the OS sandbox and tool-executor boundary:
  - `recon/readonly` and `plan`: Read-only filesystem mounts/ACLs and executor-side write denial returning structured capability-denied results (without altering tool schemas).
  - `implement`: Scoped writable workspace mounts restricted to declared task `owned_paths`, with protected control/credential directories kept denied.
  - `verify`: Isolated verification workspace mounts with deterministic read-only/artifact separation.
- **Dual-Syntax AST Command Classifier & Parameter Allowlist**: Reuses the exact `l2_shadow_would_deny` semantics calibrated by Layer A shadow telemetry, promoted into a Rust PowerShell & POSIX dual-syntax AST command classifier paired with executor-side parameter allowlists (canonicalized path roots, read-only SQL transactions, allowed network endpoints). Over-length (`> 16384` chars), obfuscated, unparseable, or wrapper-depth-exceeding commands fail closed at the executor boundary.

### 3.3 Hard Layer 3 — Tauri `Needs-You` Out-of-Band Deterministic Interception Gate

- **Out-of-Band Rust Policy Engine (`sulde-hookd`)**: Operates completely outside model context so indirect prompt injection cannot inspect, rewrite, or bypass policy decisions. Evaluates the **Lethal Trifecta**:
  `untrusted_ingress AND private_data_scope AND external_egress_or_mutation`
  together with deterministic high-risk sinks:
  - Protected control and credential paths (`.ssh`, `.aws`, `.sulde`, `.gemini`, `.claude`, `.codex`).
  - Non-loopback exfiltration or mutating external HTTP/Webhook egress.
  - Package installations missing `--ignore-scripts` (`npm`, `pnpm`, `yarn`).
  - Irreversible writes, destructive deletes, privilege/policy changes, publication, and financial operations.
- **Cryptographic Call-Digest Suspension & Tauri Native `Needs-You` Card**: When a rule triggers, `sulde-hookd` suspends tool execution prior to OS dispatch, computes a SHA-256 cryptographic call digest binding `(session_nonce, phase, tool_name, canonical_arguments, target_paths_or_uri)`, and renders an out-of-band **Tauri native `Needs-You` confirmation card** showing exact target, change diff, blast radius, and reversibility.
- **Fail-Closed Human Decision Semantics**: Human approval binds strictly to the single cryptographic call digest (blocking TOCTOU argument mutation). Explicit refusal, cancellation, timeout, window dismissal, or missing response NEVER equals approval (`timeout/dismissal != approval`).

## 4. Zero-Rework Migration & Promotion Matrix

### 4.1 Plugin Shadow Field -> Rust `sulde-hookd` Struct -> Tauri Harness Enforcement Gate

| Plugin Shadow Contract Field (`advisory-v1`) | Rust `sulde-hookd` Struct & Field | Tauri Independent Harness Enforcement Gate |
|---|---|---|
| `l1.stego_char_count`, `l1.stego_categories` | `InboundSanitizeReport { stego_removed, categories }` | **Hard Layer 1**: Deterministic pre-assembly Trojan Source / zero-width / Tag Block stripping + sanitized metric emission. |
| `l1.forged_tags`, `l1.jailbreak_cues`, `l1.risk_tier` | `InboundSanitizeReport { forged_tags_escaped, risk_tier }` + `SessionNonce` | **Hard Layer 1**: Forged closing-tag escaping + CSPRNG `<untrusted_data_<nonce>>` Spotlighting wrap + taint flag `untrusted_ingress = true`. |
| `l2.phase_readonly`, `l2.tool_category` | `PhaseGateDecision { phase, tool_category, allowed }` | **Hard Layer 2**: Executor capability gate & OS read-only mounts/ACLs (`recon/readonly` / `plan`) preserving `Prefix KV Cache` (no tool schema mutation). |
| `l2.shell_syntax`, `l2.is_readonly`, `l2.shadow_would_deny`, `l2.parse_status`, `l2.reasons` | `ShellAstAudit { syntax, is_readonly, parse_status, deny_reasons }` | **Hard Layer 2**: Dual-syntax POSIX & PowerShell AST fail-closed command denial in `recon/readonly` / `plan` phases. |
| `l3.protected_path_touch`, `l3.protected_segments` | `TrifectaSinkSignal { protected_segments, canonical_targets }` | **Hard Layer 3**: Immediate suspension + Tauri `Needs-You` confirmation card bound to cryptographic call digest (`.ssh`, `.aws`, `.sulde`, `.gemini`, `.claude`, `.codex`). |
| `l3.non_loopback_egress` | `TrifectaSinkSignal { egress_host, mutating_http, trifecta_closed }` | **Hard Layer 3**: Lethal Trifecta (`untrusted_ingress AND private_data_scope AND external_egress_or_mutation`) out-of-band egress allowlist + `Needs-You` card. |
| `l3.pkg_install_missing_ignore_scripts` | `TrifectaSinkSignal { pkg_manager, missing_ignore_scripts }` | **Hard Layer 3**: Suspend lifecycle-script execution and require explicit `Needs-You` confirmation or `--ignore-scripts`. |
| `source_host`, `session_type`, `session_sha256` | `SessionEnvelope { runtime_kind, session_type, session_sha256 }` | **Cross-Layer Audit & Replay**: Correlates subagent/worker taint propagation and audit ledger entries with zero PII. |
| `sulde-agent-security-hint-v1`, `ap-0259` / `ap-0260` / `ap-0261`, `agent-security` | `ProjectSecurityAuditSpec { phase, matched_signals, checklist_ids }` | **Design/Review Gate 1 & Gate 2**: Surfaces identical three-layer AI Agent security checklists in Harness task authoring and independent review views. |

### 4.2 Shadow-to-Hard Promotion Criteria

No Hard Layer 2 or Hard Layer 3 rule may be promoted from shadow observation to native enforcement in the Independent Harness until all four quantitative gates pass:

1. **Calibrated False-Positive Rate (`l2_shadow_would_deny`)**: Observed `l2_shadow_would_deny` (`total`, `write_tool`, `shell_mutating`) and `l3_boundary_hits` telemetry across real workspaces demonstrates acceptable precision with zero regressions on routine read-only inspection, Git status/diff/log, and test commands.
2. **Visibility & Topology Coverage (`host_visibility`, `session_types`)**: Telemetry confirms balanced coverage across top-level sessions, subagents (`invoke_subagent`), and swarm workers (`swarm_worker`) with zero unobserved execution blind spots.
3. **Fail-Closed Negative Corpus Parity**: Both POSIX and PowerShell obfuscation/truncation corpora and end-to-end Lethal Trifecta negative cases pass deterministically in the Rust `sulde-hookd` suite matching the plugin shadow contract.
4. **Explicit Harness Runtime Boundary**: Hard enforcement activates strictly inside the standalone Rust + Tauri Independent Harness; external host plugin integrations (Claude Code, Codex, AGY) remain permanently `execution_authority: "none_advisory_v1"`.

### 4.3 `D01` / `ap-0258` Living-Truth & Non-Duplication Retirement Rule

- **Living Truth (No Chronological Patch Bloat)**: This document (`spec/agent-injection-defense.md`) is the single authoritative living contract for both the current `advisory-v1` dual-layer plugin defense and the Independent Harness hard-security evolution. Record dated migrations, rollout notes, and historical incidents in `CHANGELOG.md` or archived handoffs rather than appending chronological patch clauses here (`D01` / `ap-0258`).
- **Single-Engine Non-Duplication & Retirement**: When the Rust `sulde-hookd` policy crate reaches parity and is promoted in the Independent Harness, the Rust crate becomes the single canonical rule engine for Harness-native execution. Plugin-side Python shadow evaluators (`sulde/advisory/shadow_injection_telemetry.py`) either share the exact versioned JSON schema contract (`sulde-agent-sec-telemetry-v1`) as thin plugin adapters or are retired for Harness-native runs — preventing diverging parallel rule tables (`D01-1` / `ap-0258`).
