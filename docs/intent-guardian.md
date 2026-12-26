# Sulde 意图监督（已迁移至 advisory-v1）

> **状态**：当前全局监督协议已统一为 **`advisory-v1`**（Agent 主动确认 + 宿主原生权限 + Sulde 旁路提示与有界观察）。权威规范见 [`docs/guardian-advisory.md`](guardian-advisory.md)。

## 协议迁移与退役边界

旧版拦截式意图监督（`enforce`/`shadow` 合同准入、PreToolUse 自动拒绝、Codex `PermissionRequest` 配对阻塞、`approve-proposal` / `approve-event`、`human-release`、工作区迁移阻塞与效果债务全局锁）**已退役**，不再介入普通工具执行流程。

当前有效约定如下：

1. **决策权与权限边界**：由 Agent 事前主动向用户确认与当前宿主原生权限/沙箱共同承担；Sulde Hook、Git 检查与观察器只提供限时建议和有界元数据记录，不返回 `allow`、`deny`、`ask`、`updatedInput` 或 Stop 拦截控制字段。
2. **当前保留的 CLI 辅助入口**：
   - Skill 生命周期显式登记（Codex 侧，独立于旧合同）：`intent-guardian skill-start` / `skill-end`
   - 工作区收尾校验：`intent-guardian release-completed-workspace` / `finalize-workspace-cleanup`
   - Codex Hook 桥接与探针：`intent-guardian codex-hook` / `codex-hook-probe`
3. **历史账本只读检视**：既往产生的合同、干预与审批账本不被静默删除或自动结算，可通过只读入口 `intent-guardian legacy-inspect` 查阅历史记录（详见 [`docs/guardian-advisory.md`](guardian-advisory.md) 中的旧通道兼容边界）。

## 相关活文档

- 现行监督规范：[`docs/guardian-advisory.md`](guardian-advisory.md)
- 跨宿主协议与适配器契约：[`docs/dual-runtime-contract.md`](dual-runtime-contract.md)
- 统一只读事件观察与隐私面：[`docs/event-observability.md`](event-observability.md)

## 历史规范归档

原 519 行旧版拦截式意图监督完整规范已永久归档于 Git 标签 **`archive/pre-slimming-2026-11-23`**，需要对照历史设计或排障时可直接查看：

```sh
git show archive/pre-slimming-2026-11-23:docs/intent-guardian.md
```
