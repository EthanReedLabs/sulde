# writing-task-md 参考：契约示例与视觉对齐模板

## 1. Boilerplate vs Contract-based 对比示例

### 禁（boilerplate-based）
给出完整类骨架（例如 200 行 `BaseBottomSheetDialogFragment` 实现）会让 Dev 直接 copy-paste，失去抽象判断机会。

### 强制（contract-based）
```markdown
## 视觉契约
弹窗:居中圆角 sheet,370×699,顶部 56,圆角 20,dimmer 0.76,slide-in-bottom
(详见 design-truth/{pageId}.md §X 节点属性对照表)

## 数据契约
入参:selectedStyleId / 出参:fragment result key + delegate

## 行为契约
close X / Cancel / dimmer tap → 不写回 dismiss
Continue → 写回 selected + dismiss

## 复用思考(强制段 — Dev 必填)
- 公共 UI 模块是否已有同款基类 / RoundedImageView / GradientStrokeFrame?
  有 → 直接复用;无 → 本 task 顺手抽 + 写到公共 widgets/
- 当前视觉模式是否会在其他 picker / 其他页面再用?是 → 必抽公共控件
- handoff §X 必填"抽了哪些公共控件 + 哪些场景能复用"

## 反模式禁区
- 不要直接抄 BottomSheetDialogFragment 配置(此容器先天底部对齐)
- 不要用普通 ImageView(图片不跟随父圆角)— 必 ShapeableImageView
- 不要用 layer-list selector 做 stroke + fill(双层 radius 不一致 → 边角断裂)
```

### 协调端自检命令
```bash
grep -c '^```' <frontend>/.ai-workspace/tasks/{file}.md
grep -E "复用思考|公共控件|抽 .*widgets|widgets/" {file}.md
```

## 2. Android 特化与多端实现路径参考

| 视觉模式 | 必抽控件 / 必约束 | 路径 |
|---|---|---|
| 圆角图片 + centerCrop | `RoundedImageView`(扩展 ShapeableImageView) | `core-ui/widgets/image/` |
| 卡片选中态 gradient stroke + 圆角 | `GradientStrokeFrame`(自定义 FrameLayout) | `core-ui/widgets/card/` |
| 居中圆角 sheet 容器 + dimmer + slide-in | `AppCenterSheetDialogFragment`(基类) | `core-ui/widgets/dialog/` |
| Material Button inset 清零 | values/styles.xml 默认 style | core-ui values/ |
| RecyclerView inline expansion 视觉合并 | 单 ViewType + VH 内嵌 + bind 切 drawable 拆顶/底圆角 + margin=0 + 共享 stroke | drawable XML + Adapter VH |

| 场景 | iOS (Apple HIG / SwiftUI) | Android (Material Design / Jetpack) |
|---|---|---|
| 列表 inline expansion | ForEach / List 内 `if let` 紧贴插入 / `DisclosureGroup` | RecyclerView 单 ViewType + VH 内嵌 |
| modal / 浮层 | `.sheet/.fullScreenCover/ZStack` | BottomSheet/DialogFragment/PopupWindow/inline |
| 圆角图片 | `.clipShape(RoundedRectangle)` | `ShapeableImageView` / Coil transformation |
| 渐变 stroke | `.overlay(stroke: LinearGradient)` | 自定义 FrameLayout dispatchDraw + Shader |

## 3. 视觉对齐任务证据模板（§5）

### 节点属性对照表模板
```markdown
| design-truth 节点 | 关键属性 | 实施值 | 状态 |
|---|---|---|---|
| stepFooter | h=68 / fill=#FFFFFF08 / Text "Step %d of %d" 16/500 / 10 bar | line N | ✅ |
| resultsPanel | cr=16 / fill=#FFFFFF08 / stroke=1pt #3F3F46 | line N | ✅ |
```

### 非 design-truth 元素自审模板
```markdown
## 非 design-truth 元素自审
- 删除:SAVE TO LIBRARY(原因:不在 design-truth,无产品决策依据)
- 保留:close X 按钮(原因:产品决策,handoff 内显式声明)
- 新增:N/A
```

### 动态尺寸规则
- ❌ `layout_height="320dp"` / `.frame(height: 320)`
- ✅ `layout_constraintDimensionRatio="402:558"` / `.aspectRatio(402/558)`
