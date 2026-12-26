# ui-impl 参考：偏差报告模板、通用 UI 规范、图标与状态映射

## §10 偏差报告格式

写入 `.ai-workspace/ui-audit/{页面编号}.md`：

```markdown
# UI 审查报告:{页面名}

审查时间:{时间}
模式:{audit / fix}
Stack:{android / ios / flutter / harmony}

## 偏差统计
- 检查项:N 项
- 通过:N 项
- 偏差:N 项(已修复 / 待修复)

## 偏差明细
| # | 组件 | 属性 | 设计稿 | 代码 | 状态 |
|---|---|---|---|---|---|
| 1 | Tab 栏 | 数量 | 2 个 | 3 个 | 已修复 |

## 修改的文件
- {stack-specific file paths}
```

## §11 通用 UI 规范（stack 通用约束）

| 维度 | 通用约束 | stack 特定实施详见 `references/{stack}.md §6` |
|---|---|---|
| 安全区 | scaffold 容器处理 status / nav / keyboard inset | §6.1 |
| 屏幕适配 | 设计稿 402×874 → 容器跟屏幕走、组件跟设计稿走 | §6.2 |
| 触控热区 | 最小 44~48 单位 | §6.3 |
| 文字适配 | 多语言膨胀(德语 +30% / 日语 -20%)+ 结构性 vs 内容性文字 | §6.4 |
| 键盘处理 | adjustResize / scroll-on-focus | §6.5 |
| 状态栏样式 | 暗色主题全局 | §6.6 |
| 手势冲突 | ViewPager / List / NestedScroll | §6.7 |
| 列表性能 | RecyclerView / LazyVStack / DiffUtil 等 | §6.8 |
| 动效 | 页面切换 / 弹窗 / 点赞 / Tab / 列表 / 加载 | §6.9 |
| 图片加载态 | 暗色占位 + shimmer + fade | §6.10 |
| 无障碍 | contentDescription / accessibilityLabel | §6.11 |
| 分割线 | 暗色主题间距分隔为主 | §6.12 |
| Toast / Snackbar | 底栏上方,自定义 Token | §6.13 |
| 弹窗 dim 背景 | 50% 黑 | §6.14 |
| Badge 角标 | 16dp / 8sp 文字 | §6.15 |
| 空 / 加载 / 错误态结构 | 4 态统一容器 | §6.16 |
| 多窗口 / 分屏 | 禁分屏(保证 UI 不变形) | §6.17 |
| 暗色主题防泄漏 | App 入口 force dark | §6.18 |

## §12 图标资源映射（Lucide → 项目内 Token）

| Lucide 名 | 项目内 token 名 | 尺寸 | 常见颜色 |
|---|---|---|---|
| volume-x | `iconVolumeOff` | 16 | textPrimaryTransparent |
| heart | `iconHeart` | 18 | textPrimary |
| share-2 | `iconShare` | 18 | textPrimary |
| download | `iconDownload` | 18 | textPrimary |
| sparkles | `iconSparkles` | 18 | accentPrimary(Remix) |
| house | `iconHome` | 18 | 底栏选中 / 未选中 |
| search | `iconSearch` | 18 | 底栏 |
| plus | `iconPlus` | 18 | accentPrimary(Create) |
| bell | `iconBell` | 18 | 底栏 |
| user | `iconUser` | 18 | 底栏 |
| play | `iconPlay` | 16 | textPrimary |
| arrow-down | `iconArrowDown` | 24 | textPrimary |
| arrow-right | `iconArrowRight` | 18 | accentPrimary |
| check | `iconCheck` | 12 | navActiveText |
| chevron-right | `iconChevronRight` | 16 | textSecondary |
| ellipsis | `iconMore` | 20 | textPrimary |
| link | `iconLink` | 20 | textPrimary |
| mail | `iconMail` | 20 | textPrimary |
| message-circle-more | `iconMessage` | 20 | textPrimary |
| send | `iconSend` | 22 | textPrimary |
| trash-2 | `iconTrash` | 16 | textPrimary |
| folder | `iconFolder` | 16 | textTertiary |
| image | `iconImage` | 16 | textTertiary |
| corner-down-left | `iconCornerDownLeft` | 16 | textSecondary |

图标 tint 颜色必须用 AppColors Token，具体 API 见 `references/{stack}.md §7`。

## §13 交互状态映射

- **底栏 Tab**：选中 `accentPrimary #3CFF52` + `navActiveText #08100B` (cr=26)；未选中透明 + `navInactive #737C87`；Create 常驻 `accentPrimaryBg #18221A` + `accentPrimary` (cr=28)。
- **Tab 栏**：选中 `textPrimary #FFFFFF` (700) + `28×3 accentPrimary` 指示条；未选中 `textSecondary #7F8893` (600) + `40×2 borderDefault`。
- **按钮**：正常默认 / 按压 0.7 或 ripple / 禁用 0.4 不可点 / 加载中 ProgressBar 14dp。
- **点赞**：未点赞空心 `textPrimary` / 已点赞实心 `accentLike #FF6B6B`。

## §14 边界情况处理

| 场景 | 处理 |
|---|---|
| 文字超长(用户名 / 标题) | 1 行 + 末尾省略号 |
| 列表为空 | EmptyStateView(插图 + 文案 + CTA) |
| 图片加载失败 | 暗色占位 bgCard,不显示错误图标 |
| 网络断开 | 顶部 Snackbar 提示,保留上次缓存数据 |
| 视频不可播放 | 显示封面图 + "Video unavailable" 文案 |
| 列表数据量大(100+) | stack-specific 列表组件 + DiffUtil 等价 |
| 快速连续点击 | 按钮 debounce 300ms / 列表项 throttle |
