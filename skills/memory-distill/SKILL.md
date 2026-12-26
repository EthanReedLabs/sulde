---
name: memory-distill
description: 会话内记忆蒸馏——当前 Claude Code 或 Codex 宿主读取近期记忆原文,抽取实体关系入图谱,提炼教训并路由沉淀候选。周期性或按需触发。
---

# /memory-distill:记忆蒸馏(当前宿主即记忆系统的 LLM)

## 定位

sulde-mem 的存取是零 LLM 的;**智能加工在这里发生**——由当前 Claude Code 或 Codex
会话执行,产出走 CLI 确定性落库,每条可审计。不得因为另一宿主也已安装而切换提供方。

## 流程(五步,使用当前宿主与稳定 CLI)

### 1. 拉取待蒸馏窗口

```bash
export SULDE_KB_HOME="${SULDE_KB_HOME:-${SULDE_HOME:-$HOME/.sulde}/data/kb}"
SULDE_KB_INDEX="${SULDE_HOME:-$HOME/.sulde}/bin/kb-index"
"$SULDE_KB_INDEX" mem-distill-status
"$SULDE_KB_INDEX" mem-recent -n 100
```

窗口原则:一次手工蒸馏 ≤100 条；先按当前任务选定项目，`mem-recent` 可加 `--project`
限定真实项目。逐条保留来源 ID 和摘要，不从“最近 N 条”推断历史已经全部处理。

`mem-distill-status` 是只读诊断，不初始化队列、不调用模型、不登记图谱或重建候选。
`uninitialized` 表示缺库或尚无持久队列，覆盖为 unknown；`unavailable` 表示存储、类型或
部分 schema 异常，保留问题在本任务报告，不自动建库、修表或切换存储，也不锁住业务。
旧版没有该命令时说明诊断能力缺失、覆盖 unknown，继续已授权的手工审查，不要求升级
或重开会话才能工作。不要为查状态直接运行自动 worker：它可能发起模型调用和写入。

`ready` 时以 `summary` 的持久状态为准：`scan_id` 只表示已登记扫描边界；
`processed_id` 是处理前沿，仍须同时报告 `coverage/jobs/pending_ranges` 和
`legacy_coverage_unknown_through`。`tracked_coverage_complete` 仅限已登记来源，
不能证明旧历史、候选资格或正式知识入库全部完成。`distill-state.json` 是兼容投影，
不得手写它，也不得用其中的 `last_id` 筛掉本轮未审查来源。

### 2. 阅读原文,产出结构化抽取(你的智能在这一步)

对窗口内容做三类提炼,输出**一个 JSON**:

```json
{
  "entities": [{"name": "检索维度不一致", "type": "现象"}, {"name": "维度迁移遗漏", "type": "缺陷"}],
  "edges": [
    {"src": "检索维度不一致", "rel": "root_caused_by", "dst": "维度迁移遗漏", "entry_id": 2851, "confidence": 0.95}
  ],
  "lessons": [
    {
      "text": "换嵌入模型必须把所有派生存储一起重建,防脑裂",
      "problem_type": "workflow",
      "task_context": "替换嵌入模型并迁移已有索引",
      "symptom": "检索结果仍混用旧维度,期望全链一致但实际部分存储未更新",
      "root_cause": "关系与向量派生存储没有共享同一迁移闭环",
      "evidence_status": "verified",
      "evidence_entry_ids": [2851],
      "route_positive": {"text": "更换嵌入模型后部分检索仍返回旧结果", "reason": "命中模型迁移与派生状态残留", "source": "observed"},
      "route_negative": {"text": "只调整查询权重且嵌入维度未改变", "reason": "没有发生模型或向量结构迁移", "source": "constructed"},
      "outcome_positive": {"text": "所有派生存储重建并通过一致性抽检", "reason": "覆盖全部派生状态并留下验证证据", "source": "constructed"},
      "outcome_negative": {"text": "只清空向量表就宣称迁移完成", "reason": "其他缓存和图状态仍可能引用旧模型", "source": "observed"}
    }
  ]
}
```

抽取纪律:
- 实体用**中文短名词**,同一事物全窗口统一叫法(共指消解是你的职责)
- 边必须能从原文支撑,`entry_id` 标出处;推断的边 confidence ≤0.7
- **宁缺毋滥**:不为凑数建边；按下述每批最多 3 条边分批
- lessons 只收"下次会再用到"的;一次 ≤5 条。每条使用 Layer1 问题卡结构，必须含
  问题语境、症状/差异、证据状态和四类样本；样本来源区分 `observed|constructed`
- 记忆中的 Agent 完成声明只作线索；verified 必须回读能支持该结论的实际来源。
  缺少来源、只有自述或测试替身时明确限定或标 inconclusive，不把构造输入写成生产事故。

### 3. 图谱落库

将抽取结果拆成图谱载荷与 lessons；`mem-annotate` 只接收 entities、edges 和
显式 extracted_by（当前 Codex 为 codex、Claude Code 为 claude）。每批最多 6 个
实体、3 条边，边的两个端点都须在该批实体中声明；不要把 lessons 整体传给写入器。

```bash
"$SULDE_KB_INDEX" mem-annotate --json '<仅图谱字段和当前宿主 extracted_by 的 JSON>'
```

### 4. lessons 路由与正式入库

逐条判断:
- 跨项目通用、够格进 KB → 走 `/sediment` 流程(判重/脱敏/成文全套)
- 项目私有或还不成熟 → 保留在蒸馏记录里,下次复审

复用已有授权和宿主权限，不另建 Sulde 审批门。候选 Markdown、图谱登记和隔离数据库
不等于正式知识；只有正式目标的提交回执及独立 get/search 回读，才能报告已入 kb.db。

### 5. 记录本轮结果，不手写全局水位

在现有任务报告记录本轮实际审查的来源 ID/摘要、图谱回执、候选去向、正式入库回读及
未解决项。手工抽取结果不自动结算 worker 的任务；不得把窗口最大 ID 写成已处理水位，
也不得调用内部 finish 来伪造租约或覆盖范围。

自动 worker 自己持久化来源分组→入队→租约→结果，再生成兼容投影；图谱送达、候选
投影、知识资格和正式发布各有结果。已处理、已投影、已入正式库须分开报告。失败任务
和 pending range 保留；缺失候选文件不代表没有工作，不通过手改 JSON 消除告警。

向用户汇报实际窗口条数、入图边数、候选数与去向；全局覆盖只引用只读队列状态及范围。

以 created / already_present 回执及独立回读为准；conflict 不覆盖旧来源，unknown
不盲目重新执行写入。保留请求摘要和问题，先经正式读取入口核对实际结果。
蒸馏本身是本任务目标时，未完成的登记不能报成功；普通业务任务中的可选里程碑增强
失败，则先在已授权的任务报告保留候选，不阻断不依赖该结果的业务工作。

## 触发时机

- 周校准报告(每周日 LaunchAgent)提示后,任意会话说"做记忆蒸馏"
- 大战役收尾时(如本次 cognee 迁移)主动做一次
- 两种宿主均可使用全局规则中的 CLI；已接 MCP 时也可用 `memory_annotate`

## 铁律

- 抽取、资格与发布分层；手工候选复用 /sediment，自动发布须使用既有目标绑定配置与
  资格/提交/回读链。此 Skill 不自动启用它，也不把手工工作标成自动任务完成。
- 不修改 mem_entries 原文——原文即真相,蒸馏只做增量标注
