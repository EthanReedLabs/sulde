# Sulde 跨宿主协议与适配器契约

文件名 `dual-runtime-contract.md` 为历史链接兼容保留，不表示产品只允许两个宿主。

## 目标

Sulde 是宿主无关、协议驱动的 Agent Harness。CLI、MCP 等接入通过明确的协议适配和能力声明使用共享核心；宿主品牌不是许可或兼容性边界。

| 接入层 | 所需契约 | 不应额外要求 |
| --- | --- | --- |
| 知识与工具调用 | 相应 CLI 输入输出/退出状态或 MCP 工具契约 | 必须安装 Claude/Codex、必须具备 Hook |
| 受管 Agent 执行 | 启动、结果、取消、身份、任务边界及执行所需能力 | 必须使用特定品牌名称 |
| 旁路观察与人工决策 | 可验证事件来源、宿主原生权限与明确确认契约 | 将不可观察能力虚报为已就绪 |

能力可分层启用；缺少旁路 Hook 或深度观察能力不否定独立检索/工具能力，但不能绕过宿主原生权限或人类明确决定。协议接入不等于自动获得写入权。

CLI 工具没有通用的 Agent 生命周期协议，需要明确参数、流格式与退出语义的适配：

- **内置受管执行适配器**：Claude Code、Codex 与 Antigravity（`agy`）；
- **通用 CLI 协议适配器（opt-in、有界）**：`adapter:cli-jsonl-v1`（见 `scripts/kb/runtime_adapters.py`，配置 schema `sulde-runtime-adapter-v1`），通过显式配置接入受管执行，支持 `stdin` 输入、JSONL 结果解析与 `ExecutionBackend` 进程所有权；它**不自动获得**内置工具、MCP 或会话恢复能力（`tools`/`mcp` 显式声明为 `unsupported`，`resume` 为 `explicit-new-attempt`），各操作的声明、实际观测与未验证范围必须分别披露。

以下条目描述当前内置适配器的具体实现与验收，不构成产品上限：

- 只安装 Claude Code：感知、记忆、L2、L3、L4、治理与进化闭环可运行；
- 只安装 Codex：同一组闭环可运行；
- 只安装 Antigravity（`agy`）：同一组闭环可运行（认知调用与受管 L3 均经 `stream-json` + `--sandbox` 隔离执行）；
- 已安装接入方共存：共享 `$SULDE_KB_HOME`、SELF、知识索引和 L2/L3/L4 状态，不复制权威数据；
- 未选中的宿主缺失、退出登录或损坏，不影响已选宿主，也不会触发静默回退。

这里的“独立”是指不依赖另一种 LLM 运行时。Python、Git 和知识索引模型仍是明确运行依赖；超范围操作、主观选择、公开/新受众、破坏性变更、费用和权限扩大须由 Agent 事前主动向人确认并遵守当前宿主原生权限。会修改 Sulde 源码或 `knowledge/` 的 L3/L4 任务还需要一个可写的正典 Git checkout；发布缓存本身不是可合并的源码真值。

## 四个 Port

### 认知运行时 Port

所有需要模型判断的器官只调用 `scripts/kb/llm-runtime.py`，并通过 stdin 发送 prompt。器官不再内嵌 `claude -p` 或 `codex exec`：

- Claude 适配器使用非持久、safe/plan、无工具的 print 模式；
- Codex 适配器使用 `codex exec --ephemeral` 和 read-only sandbox；
- Antigravity（`agy`）适配器使用 `--input-format stream-json --output-format stream-json --mode plan --sandbox --disable-slash-commands --print=`；
- `--llm-cmd` 仍保留，供测试或显式的受控替换使用。

内置提供方选择优先级：显式参数 → `SULDE_LLM_PROVIDER` → `SULDE_HOST_PROVIDER` → 明确的当前宿主证据 → 机器上唯一可用的已登记 CLI。多个候选存在但没有所有者时，系统拒绝猜测；已指定提供方不可用时，系统失败并说明原因，绝不借用另一端。

### L3 任务执行 Port

`scripts/kb/agent-runtime.py` 是仓库自有执行与验收协议，不依赖 `~/.claude/skills/codex-agent`：

1. 取得明确授权后创建隔离 git worktree；
2. 执行前保存内容与权限基线；
3. 由 `SULDE_AGENT_PROVIDER` 选择 Claude Code、Codex、Antigravity（`agy`）或显式配置的 `adapter:cli-jsonl-v1` 写入 worktree；
4. 统一经 `ExecutionBackend.start() → RunHandle` 管理子进程生命周期，按序写入 `*.run.jsonl` 供验收器与事件观察面重放；
5. 观察回调走有容量上限的独立异步队列，慢观察器不阻塞超时检查与人工暂停；发送输入与读取输出并行，避免管道互等；
6. 独立验收器核对改动边界、五段报告、命令与退出码证据及进程树停稳（quiescence）；
7. commit、分支内 merge 和授权范围内的 push 由监督 Agent 收尾；公开/新受众、破坏性历史改写、权限扩大或知识语义裁决停在人工明确决定之后再由 Agent 执行。

`.codex-agent/` 暂时保留为历史兼容的任务工件协议目录；目录名不再决定执行提供方。后台受管执行遵循 `advisory-v1` 与宿主原生权限边界，**不注入 Sulde broker Hook、命令重写或策略强杀**；同时保留真实进程互斥、防重复启动、用户暂停/取消、显式执行时限与结果验收。后台无交互界面时，Agent 将具体待决定事项交回协调会话，不能自行假定同意。

`RunHandle.result` 记录 return code、规范化 stop reason 与输出摘要；`dispose()` 独立、幂等地终止整个 POSIX process group 或 Windows Job 并产生 quiescence 证据。POSIX provider 由同进程组 watchdog 持有父进程存活管道，父进程异常中止时先清理整棵进程树；非 `completed` 结果或清理未证实完全停稳均不能发布为成功。

Claude 适配器在 macOS/Linux/WSL2 启用原生 Bash sandbox、禁止 unsandboxed escape，并加载 commit/push/破坏性 git deny 规则；原生 Windows 因 Claude sandbox 尚不可用而使用官方 Auto 权限分类器。Codex 忽略用户配置与 exec rules，使用 workspace-write sandbox。Antigravity（`agy`）适配器在所有平台（含原生 Windows 与 POSIX）统一使用隔离 worktree `cwd`、`--input-format stream-json` / `--output-format stream-json`、`--mode accept-edits`、`--sandbox`、`--disable-slash-commands`、`--effort <low|medium|high>`、仅限当前会话的 `--settings`（强制 `enableTerminalSandbox: true` 并通过原生 `command(...)` / `read_url(*)` deny 规则拒绝 commit/push/破坏性命令与未授权外部出站，不修改宿主 `settings.json`）与 `--print=`；大体积 prompt 通过 NDJSON stdin 帧异步写入（规避 Windows 32KB argv 上限），终态经 `stream_verdict.py` 严格核验 `result` 事件、畸形 JSON 行、错误标志与 `exit 0` 权限软拒绝，并由 `ExecutionBackend`（Windows Job Object / POSIX 进程组 + watchdog）确保整棵子进程树终止与停稳（quiescence）。三端再共同依赖“隔离 worktree + 禁区 prompt + 基线差分 + 独立验收 + 人工合并门”形成纵深防御，绝不使用 `--dangerously-skip-permissions` 等危险权限绕过参数，也不触发跨提供方静默回退。

### 交互能力 Port

Claude 发布件原生暴露完整 skills；正式 Codex staged 发布件在插件根暴露宿主中立的 `dispatch-task`、`intent-guardian`、`kb-search`、`memory-distill` 与 `sediment`，并在 `runtime/` 携带同一实现所需脚本和语料。裸 `integrations/codex/plugins/sulde` 只用于 adapter 开发，不作为独立运行发布件。

交互派单同样经过宿主适配边界：task 只持久化 `capability_tier: light|balanced|deep`，不持久化某个提供方的模型名或 thinking 语法。普通派单只给任务内容、范围与验收要求，保留目标会话配置；仅用户明确要求模型建议时才调用相应适配器的建议能力。已安装多个 CLI 不构成当前执行宿主证据；不得静默跨提供方切换或混入其他客户端控制命令。

### 监督与观察 Port（advisory-v1）

当前全局监督协议统一为 **`advisory-v1`**（权威规范见 [`guardian-advisory.md`](guardian-advisory.md)，旧规退役状态见 [`intent-guardian.md`](intent-guardian.md)），覆盖交互式与受管执行入口：

- **主动确认 + 宿主原生权限**：Agent 在执行超范围、破坏性、发布、费用或安全边界变化前主动请用户决定，优先使用当前宿主适用的原生确认入口；仅有异步卡或缺少适用入口时保留文字问题与待答状态，未答复、超时或卡片清理不推定同意，明确拒绝/取消与宿主拒绝必须遵守且不换入口绕过。
- **旁路观察不设额外否决**：交互 Hook（`SessionStart`、`UserPromptSubmit`、`PreToolUse`、`PostToolUse`、`PostToolUseFailure`、`Stop`）与项目 Git 检查仅提供限时建议、上下文注入和有界元数据观察，不返回 `allow`/`deny`/`ask`/`updatedInput` 或 Stop 拦截控制字段；不读取或消费旧合同/审批/效果解锁账本。上下文注入采用分级预算：`SessionStart`、Claude 压缩恢复首轮与 Codex 周期刷新（每 20 轮或 transcript 步进 128 KiB）输出 `GUIDANCE_COMPACT`，常态 `UserPromptSubmit` 输出 `GUIDANCE_ANCHOR` + 短目标锚点（合计 `<= 140` 字，`SULDE_VERBOSE_GUIDANCE=1` 可回退完整版）；`PostToolUse`/`PostToolUseFailure` 内置纯旁路返工熔断提示（`rework_guard`，不否决工具调用）。
- **历史账本只读兼容**：旧版 `native-decision`、`human-release`、`production-recovery` 与拦截式意图合同不再接入普通工具执行；已有历史账本不被删除或静默结算，可通过只读入口 `intent-guardian legacy-inspect` 查阅历史记录。
- **Skill 观察边界**：Claude 的原生 `Skill` 工具事件直接进入 Hook/stream；Codex 通过显式 `intent-guardian skill-start`/`skill-end` 登记（独立于旧合同）。两端都不声称读取隐藏推理，宿主未发出的事件不虚构为已观察。
- **统一事件观察与派生投影**：只读观察面将领域 JSONL 投影为脱敏的 `sulde-observation-event-v1`（带 `stateVersion`、`asOfSeq`、`sourceRevision` 与精确前缀校验缓存），支持 `local / approved-export / disabled` 隐私模式；日志导出遵循 Agent 事前确认与精确目标约束，明确标注 `humanApprovalObserved=false`，不伪称存在机器可核验的真人点击回执。详见 [`event-observability.md`](event-observability.md)。

两端发布件共享 `scripts/kb/host_capabilities.py` 声明最小能力面（`session_context`、`prompt_control`、`tool_guard`、`tool_result`、`turn_reconcile`、`mcp_initialize`）。Claude Code 的工具失败使用 `PostToolUseFailure`，Codex 失败从 `PostToolUse` 及原生 rollout 观察归一化。描述文件不得显式声明标准路径已自动发现的 Hook。

就绪证据严格区分三层，禁止互相替代：

- `artifact_ready`：入口已打包、配置只有一条注册路径且命令指向正确 Adapter；
- `synthetic_only`：安装器已真实启动 Adapter/runtime 并验证接线，但不代表真实宿主已重载或业务就绪；
- `live_verified`：当前 provider、native session 与 workspace 的真实宿主 Hook 已实际触发并回读。

没有真实宿主 Hook 证据时保持 `unobserved`，不会仅因安装成功变绿；未验证状态用于披露观察缺口，不作为业务任务的执行锁。

## 单生命、单写者

- **按读写者与协议版本校验**：兼容性检查针对实际数据读写者、协议版本和数据格式，不以进程品牌作为停止条件。迁移前确认不兼容旧写者不会覆盖正式数据，不以“某宿主正在运行”强制关闭无关业务会话。
- **独立知识数据源**：知识原文和修订由正式数据库持有，接入客户端不拥有数据真值；知识迁移、入库、回滚与重建遵循 [`kb-independent-data/CONTRACT.md`](kb-independent-data/CONTRACT.md)。
- **显式存储路由（SQLite / PostgreSQL）**：由 `tools/kb-index/storage.py` 统一解析。默认无配置使用本地 SQLite（`kb.db` / `memory.db`）；通过 `SULDE_STORAGE_CONFIG` 或 `<kb_home>/storage.json` 显式路由至 PostgreSQL（`memory`、`knowledge`、`curation` 分 schema），绑定 `store_id` 与 `routing_epoch`，驱动缺失、身份漂移或配置失效时显式报错，绝不静默回退。
- **宿主中立路径**：默认数据根为 `~/.sulde/data/kb`，稳定启动器位于 `~/.sulde/bin`；`SULDE_HOME` 可整体迁移该目录，显式 `SULDE_KB_HOME` 用于 portable/test 数据根。历史 `.claude` 数据目录仅作旧版本迁移源，路径由 `scripts/kb/sulde_paths.py` 统一解析，杜绝双写与双库真值。
- **宿主限定会话身份**：共享记忆使用 `claude:<native-id>` / `codex:<native-id>` / `agy:<native-id>`，`mem_entries.source_host` 独立记录来源；Codex 实时 Hook 与 rollout 收割生成同一业务键，以 `(session_id, content_hash)` 幂等去重。宿主适配器是来源标签的信任边界，无法判定的历史数据记为 `unknown`。
- **全局规则对称**：两份全局规则都声明当前宿主是完整宿主；Claude 规则不得要求 Codex 委托，Codex 规则不得要求 Claude skill。
- **单一调度命名空间**：macOS 两端共用同一组 `com.sulde.*` LaunchAgent 标签，安装时必须传 `--provider claude|codex`，后一次安装原位接管调度；安装器把同一 provider 同时写为 `SULDE_HOST_PROVIDER`、`SULDE_LLM_PROVIDER` 和 `SULDE_AGENT_PROVIDER`，同一轮认知与行动不跨宿主拼接。
- **进程级单写者防线**：数据库锁、器官锁与 worktree/branch 冲突检查继续防止并发写损坏。

## 操作矩阵与安装契约

| 场景 | Bootstrap | 后台调度 | L3 手动执行 |
|---|---|---|---|
| Claude-only | `bootstrap.sh --host claude` | `install-agents.sh --provider claude --accept-llm-data-egress` | `SULDE_AGENT_PROVIDER=claude self-repair.py --execute` |
| Codex-only | `bootstrap.sh --host codex` | `install-agents.sh --provider codex --accept-llm-data-egress` | `SULDE_AGENT_PROVIDER=codex self-repair.py --execute` |
| AGY-only | `install_agy_plugin.py` | 显式选择 `--provider agy` | `SULDE_AGENT_PROVIDER=agy self-repair.py --execute` |
| 共存、Codex 主控 | 两端插件均可装，bootstrap 一次 | 只装/最后装 Codex provider | 默认跟随已配置 Codex；可逐次显式选择 |
| 共存、Claude 主控 | 两端插件均可装，bootstrap 一次 | 只装/最后装 Claude provider | 默认跟随已配置 Claude；可逐次显式选择 |

### Codex 安装与代际护栏

Codex 安装/升级优先使用 `scripts/release/install_codex_plugin.py`（建议先 `--dry-run`，再 `--json`）：

- 将自包含 staged marketplace 写入独立持久版本目录，校验 `.codex-plugin/generation.json` 运行时树摘要后切换注册，并刷新稳定 launcher manifest 与 scheduler owner，使 `deployment-generation.json`、launcher 与调度器逐字段绑定同一 `generation`；
- 执行 `synthetic_smoke` 验证适配器、Hook 接线与运行入口，任一步失败自动回滚注册表、launcher 与调度状态；
- 成功输出 `status=generation_verified` 仅代表发布件、launcher 与调度代际已就绪；真实宿主 Hook 回调仍需在交互会话中独立验证（`live_verified`），静态 Skill 清单变更仍需新会话加载；
- Hook 声明位于独立固定包 `sulde-hooks@sulde-local`，通过缓存外稳定 launcher 转发到当前 runtime，普通更新无需创建停机维护窗口；
- 后台调度入口每次执行前拒绝 `.git`、`__pycache__/*.pyc`、symlink、摘要漂移与 authority 分叉，并以环境白名单启动子进程（不继承宿主 session 或 provider secrets）；切换前枚举已加载与已安装的 `com.sulde.*` actor，仅归档精确退役清单并写幂等 tombstone，发现未知 actor 时失败闭锁。

### Claude Code 官方安装器与双宿主 `statusLine` 契约

Claude Code 安装/升级优先使用 `scripts/release/install_claude_plugin.py`（建议先 `--dry-run`，再 `--json`）：

- **发布前全量校验与不可变发布**：先在不可变目标父目录下的临时暂存目录执行 `stage_plugin.py --target claude` 与 `claude plugin validate`，随后在隔离临时工作区对全部 **8 个** `hooks/run_hook.py` 入口（含 `PostToolUseFailure` 载荷）执行发布前冒烟，要求 `rc == 0`、无故障标记与否决字段；全部通过后才以 `os.replace` 原子发布不可变产物（已有同名目录摘要一致则复用，不一致则 fail-closed 清理暂存目录且零宿主改动）；
- **Codex 密封保护**：当 `deployment-generation.json` 显示活动 `provider == "codex"` 或 `~/.sulde/bin/.sulde-launchers.json` 含 Codex 密封时，绝不覆写 `~/.sulde/bin`；探针健康则标记 `reused_codex_sealed` 并复用，若 Codex 密封已损坏则在任何宿主变更前 fail-closed，提示先运行 `install_codex_plugin.py` 修复；仅纯 Claude 宿主由本安装器刷新并验证 `~/.sulde/bin` 启动器；
- **事务回滚与受管 `statusLine` 迁移**：变更前完整快照 `known_marketplaces.json["sulde"]`（保留原 `source` 与 `installLocation`）、`installed_plugins.json["plugins"]["sulde-cc@sulde"]`（含原 `scope`）与 `settings.json` 原始字节；自动迁移 `absent`/`settings_missing`/`stale_sulde_path` 并运行探针验真，严格保留用户自定义 `statusLine`；任一步异常按逆序恢复 `settings.json`、原市场源与原 `scope` 插件及纯 Claude 启动器，并如实报告 `rollback_status` 与 `rollback_errors`；
- **Codex 只读边界**：`install_codex_plugin.py`、`bootstrap.sh --host codex`、`sulde-status` 与 `intent-guardian doctor` 绝不创建或修改 `~/.claude/settings.json`，仅在隔离守卫允许时输出只读 `claude_statusline` 诊断对象（`run_probe=False`）。

### Windows 后台调度

Windows 使用 `install-agents.ps1 -Provider Codex -RuntimeRoot <installed-plugin/runtime> -AcceptDailyLlmInvocation`（`-AcceptDailyClaudeInvocation` 仅作兼容别名保留）：

- 沿用与 POSIX 相同的 deployment/launcher/generation 三方栅栏、共享 `.deployment.lock` 与事务快照回滚；
- Task Scheduler 回读逐项核对 action、runtime root、generation、runner 摘要与 `LastTaskResult`，真实任务成功运行并回读前保持 `operational_ready=false`；
- Windows 退役 `Sulde-Status-Refresh` 后，状态栏快照（`projections/sulde-statusline-v1.json`）TTL 为 **3 小时**（`MAX_AGE_SECONDS = 10800`）；`install_claude_plugin.py` 会在安装后显式从活动密封运行根（双宿主共存时取 Codex 密封根，纯 Claude 宿主取 Claude 产物根）执行一次有界 `sulde-status.py --json` 刷新，日常过期时手动执行 `sulde-status --json` 即可，`SessionStart` Hook 绝不拉起脱离父进程的后台刷新子进程；
- 原生 Windows 上 Claude L3 依赖账号可用的 Auto permission mode，无 OS 级 Bash sandbox 隔离（需要同等隔离时应在 WSL2 运行 Claude provider）；Codex provider 继续使用 workspace-write sandbox。

## 验收不变量

- 源码中没有认知器官直接默认到某一 provider；
- 全局规则与 SELF 不把另一宿主列为任务执行前置依赖；
- Claude-only、Codex-only 与 AGY-only 都能完成 prompt stdin、L3 执行、终态与统一验收；显式配置的 `adapter:cli-jsonl-v1` 严格按声明边界运行并披露不支持的能力；
- 配置的 provider 缺失时产生可观察失败，不静默回退到另一 provider；
- Codex bootstrap 不写 Claude `settings.json`；
- 两种发布件都携带运行时端口、L3 执行器、SELF、任务书、沉淀 skill 与调度模板，且发布产物不含 `.git` 或 `__pycache__/*.pyc`；
- 普通交互 Hook 与 Git 检查遵循 `advisory-v1`，不向工具调用注入额外 Sulde 否决权；观察异常或历史账本缺失不锁住已授权工作；
- `artifact_ready`、`synthetic_only` 与 `live_verified` 三层就绪证据分开报告，不互相替代；
- 存储后端由 `tools/kb-index/storage.py` 显式路由并核验 `store_id`/`routing_epoch`，无静默回退；
- 两端共存只有一组调度标签和一个共享状态根；
- 新 task 只记录宿主无关能力档 `capability_tier`，不跨宿主混入特定客户端模型名或控制命令；
- L3 终态要求 `RunHandle` 正常完成、进程树停稳（quiescence）、改动边界与五段报告证据齐备；观察队列满或回调缺失显式披露缺口，不伪报验真成功；
- 同一原生会话经实时 Hook 与后台收割后只有一个规范会话 ID，召回日志显式携带 `source_host`。
