---
name: writing-task-md
description: 按用户授权和项目依据编写有界任务，核实基线、相关调用链与验收方法，交付连续执行约定；适用于派单、返修和任务续接。
---

# 协调端写 task md

`<docs-hub>`、`<frontend>`、design-truth 是示例占位，使用项目实际路径；
不存在这些材料不代表任务不能开始。以下 §0/§0.5 的适用性与监督边界优先于后文
旧模板的绝对措辞：不新增必填章节或 Hook 否决，不自动委派、付费、换宿主或扩范围。

## §0 有界连续执行与依据

按 `spec/task-authoring.md` 冻结目标、基线/候选身份、许可范围、预计影响、验收、
证据、预算和真实停止线。当前 Agent 在范围内连续完成诊断、夹具修复、最小修改、
实际入口及受影响回归；普通阶段通过/失败只更新进展，不重复等待“下一步”。
只读/仅测试限制仍有效；缺新权限、外部条件、预算或产品决策时再精确交还。

有效正常对照先于故障注入，旧/新使用同一断言与夹具；前置失败不称旧产品缺陷。
文档不强加注入，小改定向，中改按影响，重构全量。两次无新证据改诊断方法，
不机械重跑、加超时或拆成无尽微任务。完成后集中独立复核，范围外发现单列。

验证分层与多任务证据按 `spec/verification-taxonomy.md`（`sulde-verification-taxonomy-v1`）选定：
先结合 `spec/problem-triage.md` 7 类问题定性（及 `readonly_audit`、`e2e_surface` 与 `state_paths`/DDL 升格）写明 `V1–V7` 必测层、剪枝层及理由；并行多 Worker 任务开局声明 `coupling=none` 或 `coupling=seam:<slug>`，落实 `S1`（并发 Worker 仅跑 `Small` `V1+V2`）、`S2`（合流后统一跑 1 次命中定性的 `V3–V7`）与 `S3`（独立只读干净上下文五件套审计）证据要求；具体模型由外部宿主或编排器决定（`model_selection_owner: external_host_or_orchestrator`），不在任务契约硬编码具体模型名。

若任务涉及 AI Agent、LLM、RAG、Tool-Use 或 MCP 业务系统开发，起草前须按 `skills/agent-security/SKILL.md` 与 `spec/agent-injection-defense.md` 纳入三层防注入设计核查：① 外部/RAG/网页/子 Agent 文本经会话级 CSPRNG Nonce 数据槽隔离、隐写清洗与闭合标签转义（`ap-0259`）；② 只读阶段最小工具集与执行器/沙箱边界参数白名单及双语法 Shell 门控，不中途改写工具 Schema 以保 Prefix KV Cache（`ap-0260`）；③「不可信输入 + 内部私数 + 外部发送/Webhook/支付/权限写」致命三要素须设独立服务端带外策略闸门或宿主原生人工确认卡（`ap-0261`）。（仅建议与设计评审基准，不改变宿主执行权限，`advisory-v1`。）

测试分层与交付披露按 `spec/verification-taxonomy.md` §8 与 `ap-0262` 写清：将测试预算集中在高回归成本面（解析器、鉴权安全边界、账务/数据完整性、并发不变量、状态迁移）并落在 `V1–V7` 单一最便宜归属层，禁止 UI 文案/样式/常量快照膨胀或跨层重复测；标明 `Test LoC vs Prod LoC` 预算（目标 `<= 1.2x`，超过 `max(120, 2x)` 为红线）、关键回归的 **Revert-Must-Fail** 预期（独立硬编码期望值，禁止调被测函数算期望值），并要求交付报告固定给出基于启动/渲染/IPC/磁盘/复杂度的 `Performance: None, because ...` 与 `Revert Residue:` 披露、零测试截图入库与 100% 脱敏合成夹具。

开始前按当前任务选择依据，而不是固定“近 14 天”或必须拥有某套项目目录：
- 当前任务与最新提交、未提交变更；相关历史和已有 handoff，避免重复修已解决问题。
- 适用项目规范、生产使用的实例；修复类查已有知识，命中后读原文并核对适用性。
- 相关 PRD/设计/接口与实际代码；涉及不确定框架行为时核对官方技术依据。
- 入口→生产者→适配→消费者→状态/失败路径；无图直接源码检索，图不能替代回读。
- 关键证据缺失、互相冲突或仅有自述时如实标未知，不假造完整基线。

知识查询、图或可选材料不可用只披露缺口，不锁普通任务。不要记录密钥、完整私有
prompt 或隐藏推理；历史样例不凌驾于当前任务和项目规则。

## §0.5 起草前 baseline 实证

### §0.5.1 可核验而非形式齐全

在已有任务正文写明已检查 revision/源位置、相关行为、冲突/未知及验证方式即可。
不要求额外 frontmatter、固定标题或阅读比例。按问题选择以下检查：

| 情况 | 检查与结论边界 |
|---|---|
| 引用代码/符号 | 回读当前源码，区分历史报告与当前版本；引用不等于已读懂 |
| 已有功能 | 用代码与历史确认已有实现是否满足本次要求；存在功能不自动拒绝新增任务 |
| 数据契约 | 对照真实生产者、DTO/序列化、消费者与默认值；同字段名不证明值等价 |
| UI/视觉 | 结合已确认设计、实际版本/构建/状态和截图；空白不代表代码零实现 |
| 共享工具位置 | 看实际依赖与消费者，最小充分隔离，不凭模块名或通用架构猜 |
| caller 不可见 | 检查注册、配置、反射/动态调用；搜索零命中不是死代码证明 |
| 动态绑定 | 静态线索加必要运行观察；原授权内可连续诊断，不自动另派 audit |
| 崩溃/黑屏 | 区分异常栈、加载态、版本和产品差异；缺证据保留假设，不径称 P0 |
| 时序/重试 | 依据实际生命周期、取消与幂等，不强加固定 delay/退避值 |
| 设计/业务文档缺失 | 在原范围核对源码/行为并披露限制；产品选择超范围才询问 |

### §0.5.2 证据表达

优先最短的有用表述：来源与版本、关键关系、预计改动、正常与反例、缺口。
已有任务格式继续有效；不强制表格和专用目录。涉及跨组件接缝或系统级问题定性时，
按 `spec/verification-taxonomy.md` 标明 `V1–V7` 必测/剪枝层与 `S1–S3` 证据边界，
禁止以假 Mock 冒充 `V3` 或删改旧断言凑绿。方法输入送达不等于执行遵循，
测试协议通过不等于真实 Agent 能力或业务改善。

### §0.5.3 范围与冲突

用户只要求修 X，就不要自动扫改其他项目。相关事实可用于诊断；独立相邻问题登记
后续，只有推翻本次正确性/安全性才请求修订范围。项目组件与设计冲突时核查两边
版本和权威来源，列最小选择及影响；不默认改所有共享组件，也不静默接受旧实现。

### §0.5.4 审查与恢复

同一失败两次无新证据，先检查实际调用、夹具和首个失败前置；默认当前 Agent
换诊断方法，不强制额外评审模型/Skill、不切换宿主。任务明确授权额外审查时才采用。
证据不足可交付有界诊断与下一动作，不能标“已完成”；资料形式不齐不是新审批门。

### §0.5.5 只读任务

只读任务不插桩写代码、不清理他人状态。确需临时写入而未授权时先说明范围与风险。
报告实际检查内容及限制，不要求工作区原本就干净、不靠还原用户变更制造 clean，
也不强制编造若干候选根因。

---

## §0.6 起草前防 N+1 round checklist

1. **真值完整性**：新功能/新 API 首次实施前基于完整真包整理 superset schema doc，不靠单字段猜测。
2. **同源 audit 5 问**：查同模块、同字段、同 commit 史、同 PRD 段、同 design-truth 节点；范围内处理，范围外登记待办，不自动扩 scope。
3. **用户视角 mental walkthrough**：走一遍冷启/点击/加载/失败/边缘态，防止仅靠 grep 漏掉感知缺陷。
4. **Verify Path Reality Check**：核对入口 state 与原子写入；不存在中间状态或 PRD/设计无此交互时取消虚构 verify path 与冗余 guard。
5. **相邻 audit 引导**：在 scope 内列相邻位置标记指引，未覆盖项记入 handoff escalation。
6. **多视角与真机闭环**：跨模块/多端复杂任务派 subagent 二轮核漏；每轮完工后由 Agent 负责 build/安装/真机采集，仅物理设备操作确实无法自动化时请人完成。

---

## §0.7 上下文压缩后真值复核

看到 `<conversation summary>` 或压缩提示后，起草 task md 或 audit 前必须重新 Read 三方真值（需求/PRD、接口/API、UI/UX design-truth + `.png`），禁止直接把摘要里的旧 `file:line` 当成当前真值。冲突优先级：用户实际操作流程 > design-truth > PRD > API SPEC > 历史代码；冲突时写明取舍依据。

---

## §1 3 维同步铁律

任何功能或 bug 修复按需核对 UI（design-truth + `.png`）、PRD、接口三方字段，在 task md 给出对照表并记录冲突处置：UI vs PRD 以 design-truth 为准，PRD vs 接口不匹配则异步澄清。

---

## §1.9 任务 worktree 与资源收尾

新开发任务按项目规范使用独立 worktree；同一任务的返修、验收和上下文续接复用原分支与原 worktree。集成目标按项目规则确定（Sulde 本仓为 `dev`，`main` 只发布），只读任务不创建开发 worktree。

- 创建：`git -C <repo> worktree add <repo>/.worktrees/<slug> -b task/<slug> <integration-branch>`
- 仅在范围已授权合入时执行 `git merge --ff-only`，合入后再查 `git status --porcelain=v1 --untracked-files=all --ignored=matching`，保全独有证据后用普通 Git 清理 worktree/分支并回读。
- 可选运行 `release-completed-workspace` / `finalize-workspace-cleanup` 留存非授权观察记录；缺失时用普通 Git 与原报告继续。

---

## §2 派单指令格式与 §3 契约优先

- 指令直接面向受管 Agent，使用绝对路径并标明 skill 与输入格式；超过 30 行的任务写入 `<frontend>/.ai-workspace/tasks/{YYYY-MM-DD}-{slug}.md`，调度消息缩至 1-3 行。
- task md 采用 **contract-based**（视觉/数据/行为契约 + 复用思考 + 反模式禁区），禁止塞入大段 boilerplate 代码骨架；多端 UI 区分一致的视觉/行为契约与各平台规范实现路径（iOS HIG / Android Material Design）。
- 详细对照示例、Android 特化清单与自检命令见 `references/visual-and-contract-examples.md`。

---

## §4 能力档位字段（`capability_tier`，宿主无关）

头部模板标明身份、分支、`capability_tier`（`light` / `balanced` / `deep`）与预计工时：
- **`balanced`**（默认 80%+ 任务）：常规对齐、token 改造、中等 feature。
- **`deep`**：架构/跨 Feature 重构、高频手势/复杂状态机、多 stage 串联、公共控件抽象复用决策、框架兼容性诊断、视觉契约切换或跨 Feature 状态广播。
- **`light`**：单行修复、翻译补全、单资源微调。
- 涉及 `onAppear`/`onViewCreated`/`onCreate` + 批量渲染时，task md 必含“时序约束”段。协调端保持 `deep`；具体模型由当前宿主决定。

---

## §5 视觉对齐证据与 §6-§7 闭环治理

- **视觉对齐任务**：必含属性级节点对照表（每节点 ≥3 项具体属性）、实施前与 handoff 前各 Read 一次 `design-truth/{pageId}.png`、非 design-truth 元素自审、动态 `aspectRatio`（禁写死 dp）；登记新反模式后立即 sweep 活跃 task md。详细模板见 `references/visual-and-contract-examples.md`。
- **handoff escalation 转入**：收到 handoff 后将待办/候选转入 `<docs-hub>/.ai-workspace/coordinator-todos.md` 标 P0/P1/P2，完工标 `[x]` 不删；写新 task md 前先扫该表。
- **决策日志与历史 sweep**：重大取舍写入 `<docs-hub>/.ai-workspace/decision-log.md`（冲突/决策/依据/sweep 触发/关联 task）并同步 sweep 历史代码。

---

## §8 派单短指令格式（强制）

协调端必须 invoke `$dispatch-task`，确认**目标执行 session**的宿主；普通 Codex 派单不查询模型或推理档，
再运行稳定 `model-dispatch` launcher。把 stdout 原样放进“给 Dev 发送”；禁止凭记忆手写或
从本文其他宿主示例复制。机器装了 Claude Code/Codex/AGY 多种 CLI 不是当前宿主证据；宿主不明确
时停止并要求显式选择。

```bash
SULDE_MODEL_DISPATCH="${SULDE_HOME:-$HOME/.sulde}/bin/model-dispatch"
"$SULDE_MODEL_DISPATCH" --provider <claude|codex|agy> \
  --tier <light|balanced|deep> --task .ai-workspace/tasks/{date}-{slug}.md \
  [--model-advice] # 仅用户明确要求模型建议时添加
```

- Claude Code 输出只能含 Claude 原生模型控制和 `/assign`；
- Codex 默认只输出任务正文；仅用户明确要求模型建议时才可输出 `/model`、`/reasoning`，禁止 Claude 型号、
  thinking 词、`/mode`、`/assign`、`/clear`、`ralph-loop`；
- Antigravity (`agy`) 默认输出任务正文与宿主无关档位，禁止注入其他宿主专有斜杠命令；
- “继续原任务/返修”不加 `--fresh-session`，保留当前上下文；多任务逐项给出任务正文，不在一段里手工切换型号；
- 保持中文段标题防止长任务语言漂移（`## 实施`、`### 改动文件清单`）。

---

## §9 批量重复任务与反模式索引

仅当目标宿主为 Claude Code 且任务含大量可重入机械项时可选用 `ralph-loop`（目标为 Codex 或 AGY 时不得输出该命令）。派单格式、PROMPT 铁律、监控边界与常见反模式 ADR 索引详见 `references/ralph-loop-and-antipatterns.md`。
