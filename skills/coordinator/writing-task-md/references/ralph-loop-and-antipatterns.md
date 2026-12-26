# writing-task-md 参考：ralph-loop 与反模式索引

## 1. Claude Code `ralph-loop` 派单参考（仅限 Claude Code 宿主）

**宿主边界**：`ralph-loop` 是 Claude Code 工作流。目标 session 为 Codex 或 AGY 时不得输出本节命令。

### 派单格式
```
/clear
/model sonnet
/ralph-loop <PROMPT> --completion-promise "<PROMISE>" --max-iterations <N>
```

### PROMPT 设计 5 条铁律
1. **可重入**：禁止嵌套 `/assign`，让 PROMPT 自包含"Read task md + Read 已有 handoff + 推进未完项"。
2. **completion-promise 严格**：用业务专属词（如 `IOS_AUDIT_COMPLETE`），禁通用词 `DONE`。
3. **max-iterations 必设**：audit 类 30、翻译类 20、Wizard 类 50；禁 `--max-iterations 0`。
4. **handoff 路径明确**：PROMPT 内写明 handoff 路径供每轮读取进度。
5. **完成判定可 verify**：使用 grep 可验证的客观条件。

### 适用矩阵
| 场景 | 用 ralph? |
|---|---|
| audit 80+ 项 / 批量翻译 100+ 文件 | ✅ 用 |
| 单 bug fix / UI 还原单页 / 性能诊断 | ❌ 不用 |
| 多 stage Wizard 整合 | ✅ 用（标 `deep`） |

### 监控与停止（由 Agent 执行）
Agent 通过检查 `.claude/ralph-loop.local.md` 的 `iteration:` 行或执行 `/cancel-ralph` 监控与停止，不作为用户代跑步骤输出。

## 2. 常见反模式索引

| 反模式形态 | 检查阶段 | 详 ADR |
|---|---|---|
| 视觉对齐强制证据缺(节点属性对照 / 非 design-truth 自审 / aspectRatio) | 视觉还原 task | `<docs-hub>/ADR/visual-alignment-evidence.md` |
| 协调端凭印象不查代码 | 起草 task md | `<docs-hub>/ADR/coordinator-impression-based-dispatch.md` |
| 单维度数据源 → 真数据返工 | 3 维同步 | `<docs-hub>/ADR/single-source-truth.md` |
| 设计稿不导 .png 凭文字猜形态 | UI task | `<docs-hub>/ADR/design-source-not-export-png.md` |
| task md 给 boilerplate 失去抽象判断 | contract-based | `<docs-hub>/ADR/task-md-boilerplate.md` |
| Dev session 旧 system-reminder 注入快照不更新 | 派单 /clear | `<docs-hub>/ADR/stale-system-reminder.md` |
| 协调端凭印象不查技术真值(平台官方文档 / framework) | WebSearch 实证 | `<docs-hub>/ADR/coordinator-impression-tech-truth.md` |
| task md 缺 UI 时序约束(多端进场动画 jank) | 时序约束 | `<docs-hub>/ADR/missing-timing-constraint.md` |
| 协调端忘记派发过的任务 | Step 0 baseline | `<docs-hub>/ADR/coordinator-forgot-dispatched.md` |
