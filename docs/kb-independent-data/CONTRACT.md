# 独立知识数据源契约

本契约替代旧“安装包内 Markdown 是唯一真源”的运行假设；不改变五类容器、单写者判重、
脱敏、证据状态或四类正反样本标准。

## 数据边界

`SULDE_KB_HOME/kb.db`（默认 `~/.sulde/data/kb/kb.db`）保存：

- `knowledge_documents`：当前完整原文、稳定 doc_id、规范化内容摘要、来源和版本。
- `knowledge_revisions`：每次显式内容更正的原文版本；更新不抹掉旧结论。
- `chunks/chunks_fts/vectors/edges/manifest`：可重建检索投影。

安装包知识只用于空库初始化和旧索引的精确迁移。迁移必须找到每条旧 manifest 的摘要一致
原文；不从分块拼凑原文。迁移后普通 build 以及 --full 都只重建当前数据库知识；包新增或
同 ID 异内容单列为待处理差异，不自动入库、删除或覆盖。`--full` 不等于删除知识原文。

MCP kb_get 优先返回数据库原文、摘要、版本和来源。迁移前的文件回读需匹配索引摘要；
数据损坏不能退回另一份看似正常的文件掩盖问题。仓库文档仍可用于审稿和源码种子，不能代表
数据库已经更新。旧版本程序本身不遵守本契约；迁移前必须启用兼容消费者，不能只更换数据库。

## 显式增量入库

跨项目首选 MCP `kb_ingest`，直接提交正文，不要求项目进程写共享目录或服务读取项目文件。
CLI 入口仍为 `kb-index ingest <import.json> --dry-run`，验证通过后移除 `--dry-run`；
CLI 进程须有目标目录权限。两个入口共用原文与索引事务。

服务目标固定为启动时的 `SULDE_KB_HOME/kb.db`，未配置时为 `~/.sulde/data/kb/kb.db`。
MCP 请求不能提供数据库路径、项目 root、导入文件路径、环境变量或命令。
服务由宿主启动并获得知识库**目录**写权限（SQLite journal/WAL、离线模型缓存也在该目录），
项目的 shell 沙箱可继续只写项目目录。MCP 不授予目录权限；若宿主把服务放在同一个受限
沙箱里，必须通过宿主配置赋予目录权限后才能入库，不能靠换入口绕过。

MCP 与 CLI 均返回实际目标路径；只有该路径与任务声明的正式库一致，才是正式操作。
跨项目时不要用项目 shell 的环境值代替服务实际返回的 `database`。

MCP 参数如下；默认 `dry_run: false`，预览时显式设为 `true`：

```json
{
  "documents": [{
    "source_path": "knowledge/tech-docs/example.md",
    "content": "带完整 frontmatter 与 v2 语义段的 Markdown 原文",
    "source_ref": "可核查的来源、证据引用和审阅版本"
  }],
  "dry_run": true
}
```

`source_path` 是知识的逻辑标识，不用于读写源文件。更新时另外传入 `expected_sha256`。
每个 MCP JSON 请求（含转义、封套及换行）最多 8 MiB，超限须拆成更小的批次；跨批次不保证
原子性，有相互引用的文档应同批提交。其他 MCP 工具仍保留 64 KiB 请求限制。
MCP 只对已初始化、已迁移且索引 schema 匹配的库增量入库，不隐式建库、迁移或灌入安装包。

CLI 导入文件使用以下封套：

```json
{
  "schema": "sulde-knowledge-import-v1",
  "documents": [{
    "source_path": "knowledge/tech-docs/example.md",
    "content": "带完整 frontmatter 与 v2 语义段的 Markdown 原文",
    "source_ref": "可核查的来源、证据引用和审阅版本",
    "expected_sha256": "修改已有条目时必须匹配起草依据的旧摘要；新增省略"
  }]
}
```

JSON 只是可审阅传输工件，不是日常内容真源。每批上限 100 篇，单篇上限 1 MB；元数据、
四类样本、related 目标和身份唯一性通过后才入库。相同 ID/内容重复请求不增加版本；同 ID
异内容必须 CAS，冲突后重新读取并语义合并，不能直接换成新的摘要盲重试。

所有原文、版本记录、块、FTS、向量和关系同事务提交。嵌入计算在写锁外完成；进入写事务后
再次校验数据库版本，另一写者已推进则拒绝旧计划。任一索引写入失败回滚整批，不发布半成品。
--dry-run 使用内存快照，不写正式数据库、不运行嵌入计算。

MCP 成功返回 `sulde-kb-ingest-result-v1`：`database`、`knowledge_revision`、
`counts.inserted/updated/unchanged`、每篇的 `doc_id/sha256/revision/action` 及索引统计。
预览返回 `dry_run: true, commit_status: not_started`，数量与文档版本表示计划，
`knowledge_revision` 是预览时的库版本；实际写入仍重新验证，不把预览当作锁或授权回执。
实际提交返回 `commit_status: committed`。内容重复可能报告 `unchanged`，不增加版本。

参数无效或后端加载失败返回 `isError: true, commit_status: not_started`。
进入写入实现后发生异常，保守返回 `commit_status: unverified`；可能已回滚，也可能是提交后
响应丢失，不能把它当成已入库或未入库的证明。服务不自动重放、不转 CLI 再写、不保留阻塞锁。
调用者先用 `kb_get` 对照本批预期原文与摘要；存在更改冲突时重新审阅合并，不盲目更新摘要重试。
没有收到响应同样先回读。失败不影响后续有效请求和读取工具。

Sulde 不另设人工回执或历史状态门禁。Agent 在已有用户授权内完成审阅、判重和提交；
风险或范围超出授权才主动询问。数据格式、摘要冲突与事务错误是本次入库的结果，不能扩展成
对其他任务的执行否决。`memory_annotate` 仍只写记忆图谱，不能替代正式知识入库。

## 迁移与验收

1. 只读 inventory：确认路径、390 篇等实际数量、schema、manifest 摘要和完整性。
2. 用 SQLite backup 获取一致快照；不得把打开中的 WAL 数据库按主文件直接复制作为备份。
3. 在隔离副本通过精确迁移、增量入库、真实 CLI/MCP 全文、搜索和重建保留测试。
4. 正式启用兼容程序、确认没有旧写者，再在授权范围迁移正式库；不得手改不可变缓存。
5. 独立 SQL 核对正文摘要、旧条目/版本保留、分块与向量计数、关系；正常入口检索和全文回读。

原始会话记忆、审批/effect 日志、运行状态数据库不是知识文档，不能直接拼入 kb.db。
旧项目索引只用于识别可能遗漏的 doc_id/版本；存在同 ID 不能证明内容无损覆盖，异内容须比较
一手源与有效差集，不自动用旧版本覆盖当前知识。

完成报告至少分开：审稿文件、隔离验证、程序启用、正式迁移、实际入库/并入/跳过数量及检索证据。
