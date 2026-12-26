---
name: assign
description: Dev 单任务指派 / 派给某个人 / 让 A 做 / 切到分支干活 / 执行 task md。指派一个具体任务给指定 Dev,自动切换到对应分支和 git 身份执行。当用户说"让 A 做 X""派给 Dev A""切到 dev/xxx 改 Y""/assign <path>"时自动触发。多任务并行用 /parallel-dev。stack 中性 — 团队 / 模块 / build 命令全部从 `.sulde-config.yaml` 读。
user-invocable: true
---

# /assign — Dev 端任务执行入口

接 `/assign` 或 Codex 的“执行任务文件”后,按本 skill 流程跑:**§0 baseline 验证 → §1 启动 → §2 能力档 → §3 执行 → §4 完工 → §5 verify strict → §6 handoff**。

## §0 baseline 验证(强制 — 跑任务前 30 秒自检)

接到 task md 后,**先 verify 协调端起草 baseline 没失效**,再开干:

| Step | 必做 | 失败动作 |
|:-:|---|---|
| 1 | Read task md `§起草前 baseline 实证` 段 — 必存在(协调端被 hook 强制) | 缺段 → 拒执行,handoff 反弹"协调端 baseline 缺,请走 writing-task-md skill 补" |
| 2 | 抽 1-2 个 task md 引用的 symbol → `grep -rn` 当前 frontend 源码 verify 字面真名仍存在 | grep 0 命中 → drift,handoff 反弹"task md 引用 X 已 rename / 删除,需 re-baseline" |
| 3 | 抽 1 个 task md 引用的 design-truth 文件(`<docs-hub>/design-truth/{pageId}.md`)→ Read 一遍,verify 段号 / 真值仍存在 | drift → handoff 反弹 |
| 4 | `git log --since=14d --oneline` 当前 frontend → 对照 task md baseline `Step 1` commit 列表 → 是否有未涵盖的新 commit 改了相关代码 | 有 → handoff 反弹"task md baseline stale,X commit 未纳入" |

**判定线**:任一 step fail → **拒执行 task md**(不动代码),立刻 handoff 反弹给协调端 re-baseline。不要"自行修复"baseline drift。

---

## §1 启动方式

### Inline 路径模式(推荐 — 无需交互问 3 问)

触发条件:`/assign` 参数含 `.ai-workspace/tasks/` 路径或 `.md` 后缀。

```
/assign 任务文件:.ai-workspace/tasks/{date}-{slug}.md
/assign 执行 .ai-workspace/tasks/{date}-{slug}.md
/assign .ai-workspace/tasks/{date}-{slug}.md
```

自动流程:

1. **Read 任务文件** → 拿到 frontmatter
2. **从 frontmatter 提取**:
   - `assignee` → 切对应 `git as-<alias>` 身份(从 `.sulde-config.yaml: team[]` 读 alias)
   - `branch` → 切到该分支(不存在则从 default branch 创建)
   - `capability_tier` → 读取宿主无关最低能力档(`light` / `balanced` / `deep`)
   - 识别**当前执行宿主**；普通 Codex 任务保留会话配置，不要求查询模型或切换:
     - Claude Code:按能力档选择当前可用的 Claude 模型;需要时用 Claude 原生 `/model`
     - Codex:默认仅执行任务；只有用户明确请求模型建议，才经 dispatch-task 的 `--model-advice` 输出 `/model` 或 `/reasoning`
   - `model` / `思考模式` / `thinking_mode` 仅为旧 task 兼容输入,先在内存映射为 `capability_tier`,不得把 `opus/sonnet/haiku` 原样发给 Codex
3. 跑 §0 baseline 验证(上节 4 step)
4. 按 task md 内容执行
5. 完工按 §5 verify strict + §6 handoff

### 传统交互式(无 inline args 时回退)

依次问:

1. 指派给谁?(代号 / 姓名)— 从 `.sulde-config.yaml: team[]` 列出可选项
2. 在哪个分支上?(新建 `dev/<alias>/<slug>` / 已有分支)
3. 任务描述?

## §2 宿主无关能力档(按任务复杂度自评)

| 任务类型 | `capability_tier` | 宿主执行要求 |
|---|:---:|---|
| 架构搭建 / 跨模块重构 / 隐蔽根因诊断 | `deep` | 当前宿主的深度能力档;Codex 推理至少 `high` |
| Bug 修复 / 新 Feature / UI 还原 / API 接入 | `balanced` | 当前宿主的平衡能力档;Codex 推理至少 `medium` |
| 字段增删 / 配置 / 翻译 / 资源 / 明确编译错误 | `light` | 当前宿主的轻量能力档;Codex 推理至少 `low` |

能力档是任务元数据，不在 task 中硬编码提供方型号。上表供显式模型建议或受管执行器消费，
不强制交互式 Codex 会话换档；普通派单沿用当前配置，不展示切换或“无需切换”提示。

### 宿主原生派单不变量

- Codex 指令中禁止出现 `model: opus|sonnet|haiku`、`/model opus|sonnet|haiku` 或 `/mode ...`。
- Claude Code 指令中禁止伪造 Codex 模型 ID 或 reasoning 档位。
- 无法确定当前宿主时停止并要求显式选择,不得因为另一 CLI 已安装而静默借用。
- 新 task 缺 `capability_tier` 时拒绝执行并退回协调端;只有明确标记为归档/旧格式的 task 才走兼容映射。
- 确定性参考实现:`scripts/kb/model-dispatch.py --provider <claude|codex> --tier <light|balanced|deep> --task <path>`。

## §3 执行

在任务已授权的路径、效果和预算内连续完成诊断、夹具修复、最小实现及验证。
普通测试失败或某阶段通过只需更新进展，不交还等待用户说“下一步”。保持原任务身份，
上下文续接时保存检查点并继续未完项。明确的 audit-only/tests-only 和阶段停止线仍有效，
不得以本规则自行扩权；需要改变停止线时由协调端签发修订。

故障注入修复先建立旧版/候选都有效的正常对照，再用同一夹具和断言证明旧缺陷失败、
候选修复通过，随后直接进入实际入口和受影响模块验证。区分夹具错误、旧缺陷与新增回归；
禁止放宽报告/产品契约凑绿，模拟 provider 通过不等于真实 Agent 能力通过。
小改定向、中改覆盖消费者、重构全量；文档改动仅做相关结构检查。

同一失败两次无新证据，检查调用可达性、前置数据和首个失败点并改变诊断方法，
不自动拆新任务。按预算推进；缺权限、范围决策、外部条件或预算耗尽时才准确交还阻塞。
源/测试/夹具/配置等价才复用证据。报告绑定实际命令、结果和证据，不凭 clean/commit
宣称完成；通过后提交集中独立复核，不自行 accepted。范围外发现单独登记。

1. 根据 assignee 确定 git alias 与用户名(`.sulde-config.yaml: team[]`)
2. 续接时复用原任务分支与 worktree；仅独立新任务按项目规范创建，不每轮返修重建
3. Read 当前 frontend `CLAUDE.md` 确认 stack-specific 规则
4. 执行任务(按 task md 步骤)
5. 改完代码 **不要自动 commit** — 等 §5 verify strict 通过再 commit

任务范围包含提交/合入/清理时，Agent 负责其连续收尾：核实际 worktree 的 staged、
unstaged、untracked 与 ignored 内容；已验证改动提交，独有证据放到待删除目录外，
未完/他人工作保留明确责任。合入只包含 commit，之后生成的报告/探针仍须处置。
复用 `spec/task-authoring.md` 的 release/finalize 资源观察和普通 Git 回读，分别交代
提交、合入、资源与业务结果。旧 helper 不可用或无 session mapping 不要求解锁/重开，
用原报告继续；不得 force 删除新增文件或他人活动分支。任务仅到候选/只读时不自行合并清理。

## §4 项目源码 / 模块布局

不要在本 skill 里 hardcode 模块路径 — 不同项目 / 不同 stack 不同。**两个数据源**:

| 源 | 用途 |
|---|---|
| `.sulde-config.yaml: frontends[].path` | 当前 frontend 根目录 |
| `<docs-hub>/scaffold-map.yaml` | 各 scaffold 模块 + feature 模块 + 必读规范 |

跑 `bash <docs-hub>/design/query-scaffold.sh --list`(若项目脚本存在)或 `Read <docs-hub>/scaffold-map.yaml` 查清单。

## §5 verify strict(完工前强制 — 防"代码看着对但跑不起来" 反模式)

代码改完后**不直接 commit**,先跑 build / install / log / screenshot 4 步实证:

| Step | 命令(从 `.sulde-config.yaml: build_verify[<stack>]` 读模板) | 验收 |
|:-:|---|---|
| 1 | `build_cmd` | exit 0;无 error / warning escalation |
| 2 | `install_cmd`(真机 / 模拟器,优先真机)| exit 0;app 起来 |
| 3 | `launch_cmd` + `log_cmd`(跑 10-30s 触达本 task 改动路径) | log 无 crash / fatal / 新增 error |
| 4 | 截图(`screenshots` 配置)+ Read .png — 视觉对照 task md `.ai-workspace/diag/<task>-before.png` 或 design-truth `.png` | 视觉相符;明显差异 escalate |

**判定线**:适用步骤 fail → 不宣称通过；先在原任务授权范围和预算内诊断、修复并复验。
仅真正阻塞时 handoff，附失败步骤、原始日志、已排除原因及继续所需条件，不因普通失败立即反弹。
以上设备步骤仅适用于任务涉及且已获授权的应用验收；不自动要求无关安装或扩大生产权限。

> **特例**:纯 doc 改动 / .ai-workspace/ 改动 / 配置改动 → §5 跳过(在 handoff 里说明跳过理由)。

## §6 handoff

完工 → 跑 `/handoff` skill(详 `dev/handoff` SKILL)。**禁止**直接对协调端说 "跑完了 / 改完了 / done" — 必走 handoff doc 留 5 段实证。

## §7 commit 规则

verify 通过 + handoff 写完后:

1. 用 task md `assignee` 字段对应的 `git as-<alias>` commit(`.sulde-config.yaml: team[].alias`)
2. commit message 中文(若项目用中文)/ 英文(若项目用英文)
3. 按项目习惯准确说明改动与证据，不伪装作者来源。保留 API 名、模型名、许可证和生成声明；发布诊断只提示配置匹配，不按 AI 关键词判代码质量或否决提交。
4. **push 由 Agent 执行** — 任务合同已明确远端和目标分支时直接完成；否则先展示宿主原生 Allow/Deny，Allow 后由 Agent 执行。不得把 Git 命令交给用户代跑

## §8 git 身份切换示例

```bash
# .sulde-config.yaml 若有:
#   team:
#     - alias: as-a
#       name: Alice
#       email: alice@example.com
#       frontend: android

# 切身份:
git config user.name "Alice" && git config user.email "alice@example.com"
# 或用 alias(项目跑过 /sulde-add-team-member 后 alias 已注入):
git as-a commit -m "feat: ..."
```

`git as-<alias>` alias 由 `/sulde-add-team-member` 创建(参 `configure-sulde` skill 的 add-team-member mode);也会设置 `SULDE_COMMIT_ALIAS` 环境变量,被 `check_commit_alias.sh` pre-commit hook 检测。

---

## 反例(常见错误,不要做)

- ❌ 拿到 task md 不跑 §0 baseline 验证就开干
- ❌ §5 verify 跳过 build / install,只 grep 代码就说"done"
- ❌ 直接 `git commit`(不走 `git as-<alias>`)→ pre-commit hook 会拦
- ❌ 改代码同时改 task md(协调端真值,Dev 不动)
- ❌ task md 引用的 symbol 已 rename → 不反弹,而是"自行猜测新名"实施

## 反模式 ADR

- `docs-hub/ADR/0001-coordinator-impression-based-dispatch.md`(Dev 端的镜像责任:接 task md 不 verify baseline 等于纵容协调端凭印象起草)
