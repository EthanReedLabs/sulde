---
name: ui-impl
description: UI 还原 / UI 对齐 / UI 校验 / 对照设计稿修 UI / 截图对比修复 / 检查页面是否与设计稿一致 / fix UI / verify UI alignment with design — 从 <docs-hub>/design-truth/{pageId}.md 真相文档 + 设计稿 PNG 精确审查页面 UI 还原度,按布局/颜色/字号/间距 Token 修复偏差。当用户提到"UI 对齐"、"对照设计稿"、"还原 UI"、"页面跟设计稿不一致"、"UI 偏差"、"UI 校验"、"按设计稿修"、提供 App 运行截图时自动触发。stack 中性 — 平台特定 API / 命令 / 框架决策从 references/{stack}.md 读。
user-invocable: true
---

# UI 精确还原(design-truth + stack-references)

从 `<docs-hub>/design-truth/{pageId}.md` 读取**协调端从设计源 MCP 直接提取的页面真相文档**,审查当前代码偏差,翻译为目标 stack 实施代码,逐组件修复。

**stack 决定后必先 Read 对应 references 文件**(命令 / 框架决策 / 系统级修复位置全在那里):

| 你的 frontend stack(`.sulde-config.yaml: frontends[].stack`) | 必 Read |
|---|---|
| `mobile-android` | `references/android.md` |
| `mobile-ios` | `references/ios.md` |
| `mobile-flutter` | `references/flutter.md` |
| `mobile-harmony` | `references/harmony.md` |

**数据源已切换(强制)**:
- ✅ 新:`<docs-hub>/design-truth/{pageId}.md`(节点树文档)+ `.png`(视觉参考)+ `{pageId}-resources/`(代码资源包,如有则集成)
- ❌ 废弃:`ui-spec.json` / `figma-raw.json` 与旧 Figma 链路同步脚本

**目标页 design-truth 不存在** → 写 handoff 到 `.ai-workspace/handoff/{date}-design-truth-needed-{pageId}.md` 请求协调端用设计源 MCP 生成,等真相文档就绪再启动 `/ui-impl`。

---

## §1 系统级 vs 业务级问题分类(关键路由)

**修复 UI 偏差前必须先判断问题分级。系统级问题不在当前页修,去底层基础设施修。** 具体修复位置详 `references/{stack}.md §1`。

### 系统级问题(不在当前页修)

发现以下问题时,不要在当前页打补丁。若底层路径已在当前任务边界内，由 Agent 直接转到底层修；若属于独立范围，由 Agent 生成并执行受管后续任务。只有产品语义或范围取舍不明确时才请用户决策，不让用户承担修复动作:

| 问题症状 | 修复位置(stack 通用语义,具体 API 见 references) |
|---|---|
| 状态栏 / 导航栏 / Home Indicator 遮挡 | scaffold 容器(safe area / status / nav-inset 修饰) |
| 键盘弹出遮挡输入框 | scaffold 容器(keyboard adjust modifier) |
| 刘海 / 挖孔屏遮挡 | App 入口 SafeArea 默认 |
| 系统弹窗暗色泄漏 / 屏幕能横屏 | App 入口 force dark mode / 锁定竖屏 |
| 字号被系统放大 / 自定义字体未生效 | Typography fixed-size Token / App 资源注册 |

### 业务级问题(在当前页修)

在当前页面用 `AppColors` / `AppTypography` / `AppSpacing` Token 替换硬编码颜色/字号/间距，修正圆角、容器层级、L10n 文案与选中态样式（具体路径见 `references/{stack}.md §2`）。

---

## §2 思考模式(强制)

UI 还原按 5 阶段执行，禁止跳过阶段直接给代码：

1. **阶段 1【观察】**：列出截图与设计稿的全部视觉差异并标 P0/P1/P2。
2. **阶段 1.5【节点循环对比 — 强制】**：逐节点核对 `design-truth/{pageId}.md` 关键属性（≥3 项：fill/stroke/cornerRadius/字号字重/padding/aspectRatio/icon 等），以源码 `file:line` 为证据输出对照行，并做非 design-truth 元素自审；实施前与 handoff 前各 Read 一次 `design-truth/{pageId}.png`；完整对照表写入 handoff `§ 2 节点对照表`。
3. **阶段 2【根因】**：区分布局结构、数值偏差、适配问题或业务逻辑冲突。
4. **阶段 3【方案】**：给出 2-3 个候选方案并评估成本、影响与风险，选最优方案。
5. **阶段 4【自我批判】**：确认不破坏既有业务逻辑、不引入硬编码、符合 scaffold 规范。
6. **阶段 5【执行 + 验证】**：应用修复、列出修改清单并截图验证。

---

## §3 启动方式与截图策略

- **截图对比修复**：`/ui-impl ~/Downloads/screenshot.png` — Read 运行截图 → 判定页面 → Read `design-truth/{pageId}.png` 与 `.md` 逐项对比并结合 PRD 核对冲突 → 仅改 UI 样式 → 重新截图验证。
- **按页面编号实现**：`/ui-impl 01`；**只审查不修改**：`/ui-impl 01 audit`。
- **截图命名与清理**（抓图命令见 `references/{stack}.md §3`）：统一 `{页面编号}_before.png` / `{页面编号}_after.png`（不累积 v2/v3）；抓新图前清旧版，确认对齐后删 `_after.png`，提交前确保 `.ai-workspace/screenshots/` < 5MB。

---

## §4 阶段 0:页面关系识别(强制)

先读 `<docs-hub>/design/page-relation.yaml`（协调端管辖，Dev 只读），把目标页本身及其 `states`、`children`、`next`、`parent` 纳入视野：

| type | 含义 | 实现动作 |
|---|---|---|
| `page` | 独立页 | 改对应 `<stack>.file` |
| `modal` | 弹窗 / Sheet / 浮层 | 改对应 file（不是新页） |
| `state` | 同页状态分支 | **禁止新建文件**，改 `state-of` 宿主文件加条件渲染 |
| `dialog` | 系统对话框 | 改 dialog 布局 |

- **图谱缺项**（`status=todo` 或 `file=??`）：按命名规律初判；有产品映射歧义时展示依据由用户自然语言或宿主原生选择；确定后由当前 Agent 在边界内更新或路由给协调 Agent 的受管后续任务，再回读继续。
- **白名单边界**：只改目标页 `<stack>.file`、其 `states` 宿主、流程 `next` 文件，以及 core-ui 共享 Token（仅追加，不改既有）；白名单外一律不碰。

---

## §5 数据源优先级与 §6 冲突处理

冲突优先级：**PRD > 实施文档 > UI 适配规范 > `design-truth/{pageId}.md + .png` > `{pageId}-resources/` > 运行截图 > Design Tokens**。禁用已废弃的 `ui-spec.json` / `figma-raw.json` 与旧 Figma 脚本。

**核心原则：设计稿取样式（颜色/字号/间距/圆角），PRD 与现有代码取内容和行为（组件数量、功能存在性、文案、交互、加载/空/错误态）。**

- **绝对禁止**：删除已有业务逻辑（state machine/reducer/store）、事件监听、状态管理、数据绑定、导航跳转、网络请求/轮询或已实现功能。
- **允许范围**：调整布局容器层级、视觉属性、尺寸/padding/margin、shape/drawable、浮层定位、文案样式与设计稿要求的纯视觉装饰。
- **修改前检查**：完整读取文件，标记业务逻辑“保护区”后再改样式。

---

## §7 设计稿定位与 §8 分支身份映射

- 口语化描述通过 `<docs-hub>/design/page-name-mapping.yaml` 或 design-truth 文件名定位；缺失则写 handoff 请求协调端生成。
- 依据 `.sulde-config.yaml: team[]` 与 `<docs-hub>/page-owner-map.yaml` 切到对应分支 `dev/{用户名}/{模块名}`；完成后由 Agent 按任务合同以对应 `git as-<alias>` 提交（涉及多模块时分开提交）；合同不含提交时仅报告未提交状态。

---

## §9 执行流程(5 步)

1. **Step 0**：读 `<docs-hub>/00_shared-rules/verify-build.md` 与 `<docs-hub>/UI适配规范.md`（如有），以及 `references/{stack}.md §0`，抓取修复前基线截图。
2. **Step 1**：Read `<docs-hub>/design-truth/{pageId}.md` + `.png`，如有 `{pageId}-resources/` 先集成。
3. **Step 2**：从结构、数值、定位三维度审查代码偏差，写入 `.ai-workspace/ui-audit/{页面编号}.md`（模板见 `references/ui-checklists-and-mappings.md §10`）。
4. **Step 3**：按 `references/{stack}.md §4` 逐项修复。
5. **Step 4 自查**：全部使用 `AppColors` / `AppTypography` / `AppSpacing` Token；浮层容器与对齐精确；圆角/FILL/文案/Tab 数量/自定义底栏全部匹配；表达符合项目习惯，保留 API/模型名称、许可证和生成来源，不按关键词判质量。
6. **Step 5 截图验证（必过）**：重新编译安装并截图，对照 `design-truth/{pageId}.md` 逐节点复核直至无明显偏差，归档至 `.ai-workspace/ui-audit/`。

---

## §10-§14 报告模板、通用规范、图标与状态映射

偏差报告格式（§10）、18 项通用 UI 规范速查表（§11）、Lucide 图标 Token 映射（§12）、底栏/Tab/按钮/点赞交互状态（§13）及边界情况处理（§14）统一维护于 `references/ui-checklists-and-mappings.md`，实施时按需查阅。

---

## §15 职责边界与 §16 规则

本 skill 仅负责 UI 视觉实现，不处理业务逻辑、网络请求、数据持久化、路由跳转或状态管理（由 `/assign` 或 `/parallel-dev` 处理）。

1. 完成验证后按任务合同由 Agent 提交；需要扩大范围时走原生确认，不要求用户执行 Git。
2. 颜色 / 字号 / 间距必须用 Design Token；图标用 Vector / SVG / SF Symbol 并通过 tint 着色。
3. commit message 遵循项目语言约定。
4. 用任务和项目依据审查差异；保留合法 API 名称与来源，不靠隐藏 AI 归属或删除必要保护逻辑改善表达。
