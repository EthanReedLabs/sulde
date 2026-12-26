# Sulde 主动确认与旁路观察

当前全局监督协议为 advisory-v1，覆盖所有 Sulde 监督入口。用户已选择“Agent 主动确认＋宿主权限，Sulde 只提示和记录”。
这取代旧合同、效果债务及额外人工放行执行器对任务执行的准入作用；不是全面授权或取消宿主沙箱。

| 操作 | 默认处理 |
| --- | --- |
| 日志、状态、搜索、SSH 只读诊断 | 继续 |
| 范围内本地开发、测试、Git | 继续 |
| 指定文件传到已授权服务器和路径 | 继续；内容或目标改变时重新核对 |
| 批量或不可恢复删除、生产变更 | 授权未覆盖时按宿主可用的原生确认或文字等待 |
| 发布、发送、费用、私有数据外传 | 授权未覆盖时按宿主可用的原生确认或文字等待 |
| 权限、安全策略和敏感配置变化 | 根据真实目标和效果确认 |
| 历史 unknown、记录损坏、观察超时 | 提示并记录可见缺口，不建立任务锁 |

Agent 在调用前给出“继续本次操作 / 取消本次操作”。已有同范围授权无需重问；未答复不执行依赖该答复的动作。
Hook 提示发生在调用发起后，只是补充信息，不能保证跳过协议的 Agent 会询问，也不能证明真人点击过。
Codex 原生权限仍然有效；PreToolUse 不发送 allow、deny、ask、updatedInput 或 Stop 控制字段。

确认入口以当前宿主实际工具及其契约为准。适用的命令、文件和网络审批优先用原生
流程，范围/预算等业务决定优先用可用且允许该用途的阻塞确认；旧命令白名单不代表
新的费用授权。协议声明有某方法不代表当前模型可调用，不为弹卡切模式、执行无关
命令或搭建新控制面。

只有异步卡或缺少适用入口时，保留完整文字问题与既有任务中的待答复状态，用户可
稍后在原会话正常回复。没有明确决定的卡片清理、超时、断线及提交成功不是用户决定。
原生 Deny/decline/cancel、明确用户拒绝/取消/暂停及宿主拒绝均须遵守，对应操作停止；
不换入口重问或重试绕过，只继续不依赖被拒绝操作/权限的已授权工作。迟到答复核对当前对象、
版本、范围和剩余预算，不重复索要同范围授权，不靠轮询或重复弹卡维持界面。

Codex 0.164.0 的生成 schema 将 user-input 的 `isBlocking` 列为必需字段，并将
旧 `autoResolutionMs` 标为 deprecated。当前工具没有该参数时不能伪造传入。原生协议
允许问答在回合开始、完成或中断时被清理，`serverRequest/resolved` 也可来自清理，
不能仅凭它宣称人已取消。Sulde 不承诺改变宿主 UI 生命周期，送达与模型遵循分开验收。
明确的原生拒绝不是上述“无适用入口”的降级条件；用户后续明确改变决定时，仍须核对
当前范围与原生权限，不能复活已结束的原审批请求。
依据：[Codex App Server](https://learn.chatgpt.com/docs/app-server#approvals)。

普通 Hook 的旁路观察与旧合同/审批/效果账本分离，只写有界元数据，不保存命令、提示词、返回内容或密钥。
受管执行仍保留自身事件日志和结果报告，不把日志误称为人工批准或外部效果验真。
PostToolUse 只证明宿主报告完成，不能证明外部效果验真。缺少回调仍是未知，不自动重放。
适配器失败只报告缺口，不切换执行器，不重试业务命令。旧管理 API 保留其事务校验，但不接入普通工具 Hook。

新安装注册将 Hook 等待上限设为 8 秒；内部观察限时更短。旧会话可能缓存旧注册，
因此源码修改或磁盘安装本身不证明旧会话已经迁移，需要真实宿主重载及入口验收。
系统权限拒绝、网络故障和业务命令自身挂起仍由原有宿主与操作处理；本协议只消除 Sulde 的额外执行否决。

官方接口依据：[OpenAI Hooks](https://learn.chatgpt.com/docs/hooks)。

旧通道兼容边界：历史 native-decision、human-release、production-recovery 的 Hook 配对授权流程不再是
新版授权入口。相关管理库为读取旧记录和显式事务校验保留，不能据此声称旧真人放行链仍可用。
普通运维由 Agent 取得用户明确决定后使用原始工具和宿主权限执行，不再要求创建上述解锁回执。

全局覆盖：Git 的分支、作者、AI 痕迹和 KB lint 为限时提醒；Skill 登记独立于旧合同；后台执行使用宿主原生权限，不注入 Sulde broker Hook、命令重写或策略强杀。后台没有交互界面时，Agent 将具体待决定事项交回协调会话，不能自行假定同意。

受管任务仍保留真实进程互斥、防重复启动、用户暂停/取消、显式执行时限及结果验收。它们分别保护正在运行的进程、避免重复业务效果或报告事实，不是 Sulde 审批解锁。旧 ledger 不因本变更被删除、批准或结算。

日志导出的正常 CLI 采用 Agent 事前确认，不读取或消费旧审批回执。导出仍遵守用户配置的数据模式、脱敏规则、精确目标和防重复写入；`humanApprovalObserved=false` 明确表示没有机器可核验的真人点击证据。为兼容既有消费者，`agent-options-card` 类型/协议标识保留为历史声明；决定面另声明原生入口优先、conversation 降级，不表示实际弹卡或用户已决定。

辅助心跳、预测反馈和事件游标不能成为任务准入条件。旧心跳保留为历史，新运行单独记录；损坏记录、非普通文件和被占用的观察锁报告缺口。人工暂停先执行，再尝试登记，不等待 Sulde 审批结算。

受管执行的观察回调走有容量上限的独立队列；慢观察器不能占住检查执行时限和人工暂停的主循环。发送输入与读取输出并行，避免双方管道填满后互等。队列满、超时或未完成均披露观察缺口，不能登记为验真成功。

旧版仅有 `.lock.d`、没有 PID 元数据的执行器迁移：空历史目录不拒绝新任务；识别到同工作树和任务的活跃旧进程时，按真实重复执行冲突处理。进程列表不可用或旧命令无法识别时会提示缺口。正式升级仍须确认这些旧执行器已退出；不宣称仅靠目录就能证明活跃或退出。

## 分级上下文注入与旁路止损辅助（advisory-v1 扩展）

为控制长会话提示词熵增，双宿主交互 Hook 采用分级预算注入（均不改变宿主权限，也不引入拦截字段）：

1. **分级协议文本**（定义于 `sulde/advisory/guardian.py`）：
   - `GUIDANCE_COMPACT`（`<= 360` 字）：在 `SessionStart`、Claude 压缩恢复首轮（`hooks/lib/kb_compact.py` 标记或 `source="compact"`）以及 Codex 周期刷新（每 `20` 轮或 transcript 文件大小跨 `128 KiB` 步长）时注入。
   - `GUIDANCE_ANCHOR`（`<= 95` 字）+ `goal_method_anchor`（`<= 45` 字，合计 `<= 140` 字）：在常态 `UserPromptSubmit` 轮次注入，保留核心授权、拒绝与超时条款；仅当提示词命中排障/修复/回归关键词时追加 `scripts/kb/execution_method.py` 的定向诊断入口提示。
   - 设置环境变量 `SULDE_VERBOSE_GUIDANCE=1` 可随时回退注入完整 `GUIDANCE` 原文。
2. **三轮返工纯旁路熔断器**（`sulde/advisory/rework_guard.py`）：
   - 在 `PostToolUse` / `PostToolUseFailure` 旁路观测同焦点文件编辑与验证/构建命令结果，状态存于 `$SULDE_KB_HOME/advisory/rework/<session_sha256>.json`（`<= 16 KiB`，经 `sulde/platform/file_lock.py` 非阻塞排他锁与原子替换更新，竞争或异常时静默降级）。
   - 命令解析自动剥离 `cd`、环境变量与 `bash -lc` / `sh -c` 外壳；忽略只读探测命令（如 `git status/diff/log`、`rg`、`grep`、`ls`、`cat`）；对含管道 `|` 且未显式启用 `set -o pipefail` 但退出码为 `0` 的命令一律判 `unknown`（防止 `pytest | tee` 假清零失败计数）。
   - 当焦点文件 `<= 2` 且满足 `edit_streak >= 3` 且 `fail_streak >= 3`，或同一验证命令连续 `fail_streak >= 4` 时，输出 `<= 220` 字排障换向建议，带 `2` 轮冷却防刷屏，永不否决工具调用。
3. **写盘失败断流续接提示**（`sulde/advisory/checkpoint_hint.py`）：
   - 仅当写文件工具（`Write`/`Edit`/`MultiEdit`/`apply_patch`）发生失败或截断回调（含 `PostToolUseFailure`、`error`、`isError: true`、`tool_response={"isError": true}` 或非零退出码）时，记录目标文件至 `$SULDE_KB_HOME/advisory/checkpoints/<session_sha256>.json`；写入成功后自动清除。
   - 当用户在下一轮发送简短续接词（如“继续”“接着”“continue”“resume”）且目标文件仍缺失或为空时，Claude（`hooks/user_prompt_submit.py`）与 Codex（`integrations/codex/plugins/sulde/scripts/user-prompt-submit.py`）输出 `<= 180` 字提示跳过重复检索、直接分段或紧凑落盘。
4. **卫生提示采纳率旁路遥测**（`sulde/advisory/hygiene_metrics.py`）：
   - 在编辑器实时卫生提示触发及同会话后续编辑时，将脱敏元数据追加写入独立旁路文件 `$SULDE_KB_HOME/advisory/hygiene-adoption.jsonl`（`schema: "sulde-hygiene-adoption-v1"`，上限 `4 MiB` 自动轮转，仅存 `session_id` / 相对路径 / `finding.key()` 的 SHA-256 摘要、规则 `kind`、指标值与显式豁免注释类型，不写源码、路径明文或提示词，与 `observations.jsonl` 完全隔离）。
   - 可通过 `python3 -m sulde.advisory.hygiene_metrics --json` 离线汇总 `hygiene_hint_emitted`、`same_session_remediated_rate` 与 `explicit_allow_comment_rate`。
