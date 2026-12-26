# Sulde 长期防退化与代码卫生引擎手册（`sulde-hygiene`）

`sulde-hygiene` 是 Sulde 的通用结构与语义防退化引擎，位于 `sulde/hygiene/`，严格遵循 `advisory-v1` 边界：

- **编辑期 Hook（Claude `PreToolUse`/`PostToolUse`、Codex `apply_patch` `PostToolUse`）**：经 `sulde/advisory/edit_hygiene.py` 与 `scripts/kb/reuse_advice.py` 输出有界实时提示，绝不返回 `allow`/`deny`/`ask`/`updatedInput` 或 `Stop` 拦截字段。
- **Git `pre-commit`（`hooks/git-precommit/advisory_runner.py`）**：限时（默认 `1.0s`）运行 `--staged` 增量提示，始终 `exit 0`。
- **CI / CLI 门禁（`sulde-hygiene check --ratchet`）**：全仓门禁检查，出现新增违规或既有指标恶化时返回退出码 `1`，配置错误返回 `2`。

---

## 1. 快速上手与多栈接入

### 1.1 多栈自动初始化（无损追加）

```bash
# 预览探测到的技术栈与建议配置段（不写盘）
python3 -m sulde.hygiene.cli init --root .

# 实际落盘 .sulde-config.yaml 并生成初始 .sulde-hygiene-baseline.json
python3 -m sulde.hygiene.cli init --root . --apply
```

- **支持自动探测的技术栈**（`sulde/hygiene/init_project.py`）：`python`、`node-ts`、`go`、`rust`、`flutter`、`android`、`ios`、`harmony`（均未命中时回落 `generic`）。
- **无损合并策略**：
  - `.sulde-config.yaml` 不存在 → 生成带注释的初始文件；
  - 已存在但无顶层 `hygiene:` 段 → 纯文本追加至文件末尾（若有 YAML 文档结束符 `...` 则插在其前，完整保留原文件注释、键序与换行符）；
  - 已有 `hygiene:` 段 → 返回 `action="already_configured"`，仅输出建议片段，绝不覆盖现有配置。
- **与 `/sulde-init` 联动**：`skills/coordinator/configure-sulde/SKILL.md` 先完成基础配置向导，最后一步再执行 `python3 -m sulde.hygiene.cli init --root . --apply`，避免重复初始化冲突。

### 1.2 常用 CLI 子命令

| 命令 | 作用 |
|---|---|
| `sulde-hygiene check --root . --ratchet --dead-modules --repo --doc-reality --layers --deps` | 完整 CI 门禁（含结构、语义兜底、测试真实性、迁移、分层/环、缩放、依赖、孤岛、仓库与文档一致性） |
| `sulde-hygiene check --root . --staged --repo --structure --fallbacks --test-integrity --migrations --scaling --deps --ratchet` | 基于真实 Git 暂存区快照（`git --no-optional-locks cat-file --batch` 读取 `:<path>` 与 `HEAD:<path>`）的增量检查 |
| `sulde-hygiene check --root . --worktree-conflicts` | 扫描当前仓库全部活跃 worktree 间的文件重叠冲突（最多 8 个 worktree，强制 `--no-optional-locks --untracked-files=no`） |
| `sulde-hygiene update-baseline --root .` | 扫描并刷新 `.sulde-hygiene-baseline.json` 及其 `recorded_kinds` |
| `sulde-hygiene run-trusted --root . --perf-budgets [--trust-config] [--save-trust]` | 经命令指纹校验后运行性能预算命令 |
| `sulde-hygiene run-trusted --root . --upgrade [--trust-config] [--save-trust]` | 经命令指纹校验后运行存量升级回归命令 |
| `sulde-hygiene init --root . [--apply] [--no-baseline] [--json]` | 探测多技术栈并无损初始化配置与基线 |
| `kb-index mem-audit-stale --root . [--write-cache] [--json]` | 离线扫描 `mem_entries` 失效路径引用并写入可删除的派生 JSON 缓存 |
| `python3 -m sulde.advisory.hygiene_metrics [--home PATH] [--since-days N] [--json]` | 汇总 P2-5 实时提示采纳率与豁免率指标 |

---

## 2. `.sulde-config.yaml` 完整 `hygiene:` 配置参考

以下全部键名均与 `sulde/hygiene/` 源码实现一一对应；未标注“示例”的键值均为源码默认值（标有 `# 示例` 的键默认值为空列表 `[]` 或空映射 `{}`）：

```yaml
hygiene:
  # 基础结构阈值（sulde/hygiene/__init__.py & structure.py）
  max_file_lines: 800
  max_function_lines: 150
  max_nesting_depth: 5
  baseline_file: .sulde-hygiene-baseline.json
  stitching_allowlist: []                 # 示例：["sulde/loader.py"]
  canonical_helpers: {}                   # 示例：{"kb_home": "sulde/paths.py"}
  exclude_dirs:
    - .git
    - .worktrees
    - .ai-workspace
    - .codex-agent
    - .sulde
    - .tmp
    - node_modules
    - __pycache__
    - .venv
    - venv
    - dist
    - build
    - .tox
    - .pytest_cache
    - .next
    - .nuxt
    - oh_modules
    - third_party
    - vendor
    - Pods
    - .gradle
    - .dart_tool
    - .native
    - target
    - out
    - DerivedData

  # 仓库与孤岛模块检查（repo_hygiene.py & dead_modules.py）
  forbidden_extensions: [".log", ".blob", ".stdout", ".stderr"]
  max_staged_json_kb: 500
  allowed_large_json: []
  suspicious_dir_patterns:
    - "(?:^|/)(?:evidence|campaign|probes|runs|artifacts)[-_]20\\d{2}"
    - "(?:^|/)[^/]+-20\\d{6}/evidence"
  workspace_bloat_dirs: [".ai-workspace", ".worktrees"]
  max_workspace_mb: 500
  dead_module_entrypoints: ["cli.py", "main.py", "app.py", "manage.py", "wsgi.py", "asgi.py", "bin", "cmd", "scripts"]
  dead_module_allowlist: []
  dead_module_ignored_dirs: ["tests", "template", "templates", "docs"]

  # 语义兜底探针（fallbacks.py）
  enable_fallback_check: true
  fallback_allowlist: []
  fallback_log_sinks: ["logger", "logging", "log", "stderr", "warn", "warning", "capture_exception", "trace", "metrics"]

  # 测试真实性与 Mock 剧场探针（test_integrity.py）
  enable_test_integrity: true
  max_mocks_per_test: 4
  test_mock_theater_severity: "warning"   # "warning" | "error"
  test_weak_only_severity: "warning"      # "warning" | "error"
  test_integrity_allowlist: []

  # 双轨迁移棘轮（migrations.py；默认 migrations: []，下为规则结构示例）
  migrations:
    - id: "legacy-router"                 # 示例
      pattern: "\\blegacy_route\\("
      replacement: "sulde.storage.routing.resolve"
      include_globs: ["**/*.py"]
      exclude_paths: []
      mode: "ratchet"                     # "ratchet"（进棘轮）| "ban"（绕过棘轮，零容忍）
      target_count: 0

  # 文档一致性与规则体积（doc_reality.py）
  doc_reality_rules: []
  rule_files: ["CLAUDE.md", "AGENTS.md", ".claude/rules/**/*.md", "skills/**/SKILL.md"]
  max_rule_lines: 180
  max_total_rule_lines: 600
  check_rule_dead_refs: true
  rule_ref_ignore_patterns: []

  # 分层边界与环检测（layers.py & _imports.py）
  layers:
    direction: "top_down"                 # "top_down" | "bottom_up"
    order: []
    forbidden_edges: []
    dynamic_import_wrappers: {}           # 默认内置 load_runtime_module / _optional_script / _load_sibling / import_module
    path_aliases: {}                      # 示例：{"@/": "src/"}
    heavy_lazy_modules: []

  # 无界缩放探针与性能预算（scaling.py；默认 perf_budgets: []，下为条目结构示例）
  scaling:
    fast_entry_globs: ["hooks/**", "**/cli.py"]
    heavy_packages: ["torch", "numpy", "pandas", "fastembed", "onnxruntime", "psycopg", "psycopg2", "scipy", "matplotlib", "tensorflow", "transformers", "cv2", "PIL", "sklearn", "boto3"]
  perf_budgets:
    - id: "smoke"                         # 示例
      command: ["python3", "-c", "print('ok')"]
      max_ms: 5000
      timeout_s: 30

  # 多栈依赖守门（deps.py）
  # 注：overlap_groups（内置 6 组）与 package_import_map（内置 18 项）均自带内置默认值；YAML 中 `{}` 表示仅作覆盖/追加，不清空内置默认
  deps:
    overlap_groups: {}                    # 覆盖/追加分组（内置 6 组默认生效）
    package_import_map: {}                # 覆盖/追加包名到导入名映射（内置 18 项默认生效）
    ignore_ghost_packages: []

  # 存量宿主机升级边界（upgrade.py）
  upgrade_contract:
    state_paths: []
    verify_command: []
    timeout_s: 60

  # Worktree 并发冲突雷达（worktree_radar.py）
  worktree_radar:
    integration_branch: ""                # 留空自动依次探测 dev -> main -> master
    max_worktrees: 8
    claim_ttl_seconds: 3600
```

---

## 3. 扫描器、规则 `kind` 与显式豁免语法

| 模块 | CLI 开关 | 检出 `kind` | 默认级别 | 豁免 / 说明 |
|---|---|---|---|---|
| `sulde/hygiene/structure.py` | `--structure` | `file_too_long`, `function_too_long`, `nesting_too_deep`, `duplicate_helper`, `forbidden_stitching` | `error` | `stitching_allowlist`、棘轮基线 |
| `sulde/hygiene/fallbacks.py` | `--fallbacks` | `silent_fallback` | `error` | `# sulde:allow-fallback(reason=<非空>)` 或 `// sulde:allow-fallback(reason=<非空>)`；单步清理与整词故障信号自动放行 |
| `sulde/hygiene/test_integrity.py` | `--test-integrity` | `test_empty_assertions` (`error`), `test_mock_theater` (`warning`), `test_weak_assertion_only` (`warning`), `test_assertion_weakened` (`error`, Diff) | 见左 | `# sulde:allow-test-change(reason=<非空>)` 或 `# sulde:allow-test-integrity(reason=<非空>)` |
| `sulde/hygiene/migrations.py` | `--migrations` | `migration_legacy_ref` (`ratchet`), `migration_banned_ref` (`ban` 直通) | `error` | `hooks/lib/session_brief.py` O(1) 展示 `基线迁移余量` |
| `sulde/hygiene/doc_reality.py` | `--doc-reality` | `doc_missing`, `doc_missing_invariant`, `doc_forbidden_claim`, `provider_doc_mismatch`, `provider_doc_contradiction`, `hook_protocol_missing`, `hook_protocol_contradiction`, `mcp_tool_undefined`, `mcp_tool_undeclared`, `mcp_doc_ghost_tool`, `stale_rule_ref`, `rule_file_bloated` | `error` / `warning` | 规则死路径与体积超限为 `warning` |
| `sulde/hygiene/layers.py` | `--layers` | `layer_violation` (`error`), `circular_dependency` (`error`), `deferred_import_cycle_hack` (`warning`) | 见左 | 基于 `sulde/hygiene/_imports.py` `mode="precise"` + 迭代 Tarjan SCC；动态变量调用记入 `unresolved_dynamic_calls` |
| `sulde/hygiene/scaling.py` | `--scaling` | `unbounded_fs_walk` (`error`), `unbounded_cache`, `loop_io_n_plus_one`, `unmanaged_resource`, `heavy_top_level_import` (`warning`) | 见左 | `# sulde:allow-unbounded(reason=<非空>)` 或 `// sulde:allow-unbounded(reason=<非空>)`；固定小常量集合（`<= 12`）与批处理循环自动豁免 |
| `sulde/hygiene/deps.py` | `--deps` | `dep_added_review`, `overlapping_dependency`, `ghost_dependency` | `warning` | 支持 `pyproject.toml`（Py3.10+）、`requirements*.txt`、`package.json`、`Cargo.toml`、`go.mod`、`pubspec.yaml`、`libs.versions.toml`；`ghost_dependency` 仅核查主运行依赖 |
| `sulde/hygiene/upgrade.py` | 随 `--scaling` / 默认全量 | `symlink_unsafe_path_eq` | `warning` | 同步驱动 `scripts/kb/verification_plan.py` 升级边界自动升档 `risk="refactor"` |
| `sulde/hygiene/worktree_radar.py` | `--worktree-conflicts` | `worktree_file_conflict` | `warning` | 挂在 `scripts/kb/fleet.py`、`scripts/kb/sulde-status.py` 与 CLI，不进入 `SessionStart` 2s 热路径 |
| `sulde/hygiene/dead_modules.py` | `--dead-modules` | `island_module_test_only`, `island_module_unreferenced` | `error` | 复用 `sulde/hygiene/_imports.py` `mode="over_approx"` 保持可达性零回归 |
| `sulde/hygiene/repo_hygiene.py` | `--repo` | `forbidden_extension`, `oversized_json`, `suspicious_evidence_dir`, `workspace_bloat` | `error` / `warning` | `--staged` 下基于暂存索引校验 JSON 大小 |

---

## 4. 基线升级兼容、命令指纹授信与并发认领

1. **老仓基线无痛升级（`ADR-1`）**：
   - `.sulde-hygiene-baseline.json` 通过 `recorded_kinds` 记录已纳管的规则类别；旧基线缺省该字段时仅视为纳管历史 5 类结构规则。
   - 全仓 `check --ratchet` 对未纳管的新规则默认输出 `WARN` 且退出码 `0`（传 `--strict-unbaselined` 切为阻断 `exit 1`）。
   - `--staged` 模式通过单个 `git --no-optional-locks cat-file --batch` 进程精确比对暂存对象 `:<path>` 与 `HEAD:<path>`，只报净新增/恶化违规，不读工作区未暂存改动。
   - `migration_banned_ref` 与 `test_assertion_weakened` 属于 `BYPASS_RATCHET_KINDS`，绕过基线直接报错。
2. **命令指纹级授信（`run-trusted`）**：
   - 普通 `check`、Hook 与 `git pre-commit` 永不执行 `.sulde-config.yaml` 中的 `perf_budgets[].command` 或 `upgrade_contract.verify_command`。
   - 仅 `sulde-hygiene run-trusted` 执行命令，按 `(repo_root_realpath, sha256(canonical_json({kind, id, command})))` 校验 `$SULDE_HOME/trusted-commands.json`（`0600` 权限）；仓库配置哪怕改动 1 个字符即刻拒绝执行，需显式 `--trust-config [--save-trust]` 重新确认。
3. **跨进程任务认领（无锁冲突防篡改）**：
   - `sulde/hygiene/worktree_radar.py` 的 `claim_task()` / `release_task_claim()` / `list_active_claims()` 将认领记录存为 `$SULDE_KB_HOME/claims/<workspace_sha16>/<task_sha16>.json`，经 `sulde/platform/file_lock.py` 短临界区 CAS 与 `ttl_seconds` 心跳过期管理，不并发写 `.codex-agent/ACTIVE.md`，也不使用 Windows 不兼容的 `os.kill`。

---

## 5. 记忆死引用离线审计与采纳率可观测性

### 5.1 记忆死引用校验（零 Schema 迁移）

- **在线召回（`hooks/lib/mem_recall.py`）**：仅对严格同仓记忆生效；仅在主干分支（`main`/`master`/`dev`/`develop`）执行 `0.5x` 降权与 `[失效预警: ...]` 标注；含删除/废弃/替换语义词元的记忆永远保留原权重并标注 `[历史变更记录]`，防止复活旧设计。
- **离线审计（`tools/kb-index/mem_stale_audit.py`）**：通过 `kb-index mem-audit-stale --root . --write-cache` 扫描活跃 `mem_entries` 对照 `git ls-files`，写入纯派生可删除的 `$SULDE_KB_HOME/stale-cache/<project_sha16>.json`，完全不改原库表结构与正文。

### 5.2 效果与采纳率可观测性（`P2-5`）

- `sulde/advisory/edit_hygiene.py` 在带 `session_id` 的实时编辑评估时，向 `$SULDE_KB_HOME/advisory/hygiene-adoption.jsonl` 追加纯元数据哈希记录（`schema: "sulde-hygiene-adoption-v1"`，不记录任何源码、路径或提示词明文，自动 4 MiB 轮转）。
- 运行 `python3 -m sulde.advisory.hygiene_metrics [--home PATH] [--since-days N] [--json]` 输出三项核心指标：
  1. `hygiene_hint_emitted`：Hook 实时提示触发总数与按 `kind` 分组统计；
  2. `same_session_remediated_rate`：同一会话后续独立编辑中（排除同一 `call_id` 的 Pre/Post 自比对）同文件同 `key` 违规消除或未恶化的比例（无后续编辑时如实返回 `null`）；
  3. `explicit_allow_comment_rate`：编辑中附带有效 `# sulde:allow-*` 豁免注释的比例及 `allow_to_emitted_ratio_by_kind`，用于识别规则过严的调优信号。
