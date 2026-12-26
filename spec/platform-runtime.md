# 平台能力适配

`scripts/kb/platform_runtime.py` 是安装与执行共用的后端选择规则。它不创建业务授权，不批准工具，不引入审批合同、全局锁或历史债务门禁。接口存在、选中实现、实际操作成功分别记录。

## 事实与分类

`runtime_facts()` 只读当前解释器的系统族、平台、Python 版本/实现、目录描述符/文件标志和进程管理接口，不扫描用户文件或启动命令。调用方在一个稳定区间复用一次观察；文件是否存在、权限、占用、内容变化及子进程状态仍由原操作检查。流编码每次输出时读取，不缓存安装时的控制台状态。

分类固定为 `available`（已有接口可选）、`alternative`（实际选择等价通路）、`unavailable`（已知不满足）、`unknown`（事实不足或尚未加载可选实现）。每项包含 `operation`、`backend`、`reason`、`scope=backend-selection`、`operation_verified=false`、`business_authority=false`。`available` 不能升级为业务成功、宿主已采用或所有功能兼容。

| 操作 | Windows | macOS / Linux | 原有责任边界 |
| --- | --- | --- | --- |
| 源码/常规文件读取 | `windows_source_io` 的 pinned Win32 实现 | 描述符、nofollow、nonblock；目录操作要求 dir_fd | 原读写器校验目标、字节上限、变化并释放句柄；不退回跟随链接的读法 |
| 验证/受管进程 | 保留原控制台标志，先把私有启动包装器纳入 Job，再交付目标 argv | 保留独立进程组与原终止/回收逻辑 | `process_lifecycle` 复用现有 Job 创建；启动交接限时，退出/超时/取消收回自有后代，查询 active=0 才确认回收 |
| 上下文缓存写入 | 私有目录句柄、共享容量锁、CAS、原子发布 | 原描述符后端 | 新旧引用先受保护，再切指针；失败保留现有对象，不自动驱逐；读查询不创建状态 |
| 执行辅助记录 | 复用安全存储/原生文件锁，追加不可变回执 | 原描述符后端 | 同请求幂等、冲突/期限/来源变化不追加；不改任务/授权语义 |
| 后台调度 | Task Scheduler | macOS launchd；Linux 尚未集成 | 只是后端选择，不证明登录环境、服务注册/执行；普通工程查询独立可用 |
| JSON 输出 | UTF-8 流 / 二进制 UTF-8 / 文本 ASCII JSON | 同一协议 | `guardian_advisory.emit_context`；不重配整个 stdout，不产生权限字段，PermissionRequest 保持宿主所有 |
| TOML | stdlib tomllib，或管理环境中已有 pip vendored tomli | 同一选择规则 | 通知安装器保留解析错误、备份、CAS、写后核验；缺依赖不自动安装 |
| 预测检查点、纠偏锁 | `sulde/platform/correction_lock.py` 的 pinned 私有目录句柄、非阻塞排他锁与原子发布 | 原描述符后端（`O_NOFOLLOW` + `dir_fd` + 非阻塞排他锁） | 校验锁叶节点（拒绝符号链接/重解析点/硬链接）、同请求幂等与持久化回读、CAS 冲突拒绝、不创建未开启任务的账本；操作不可用或失败不锁住其他任务 |
| 密封投影 | 不可用 | 仅 macOS CPython 3.10 有候选实现 | 原生 I/O 证明仍必须实际执行；共享模块加入原有证据源码绑定 |

`platform_profile()` 不加载 TOML 解析器，避免普通查询承担可选依赖导入成本。Python 3.10 的 TOML 初始分类为 unknown；真正读取时，`toml_parser()` 才返回已加载的 available/alternative，或明确的缺解析器错误。它不把未加载等同于不存在。

## 真实消费者

- `install_codex_plugin.install()` 在宿主、部署锁和生产写入之前检查目标系统族及 Python/安全源码读取/进程必需能力。foreign target 不可安装，跨平台 staging 仍允许。通过检查后继续原事务、回滚和动态重检，不声称事务已成功。
- `python_environment.inspect_python()` 在显式选定的子解释器内运行同一规则，并把无私人路径的平台观察加入原有依赖身份。它不把父进程环境当作子解释器证据，不搜索替代 Python。
- `runtime_adapters._read_file`、`requirement_evidence._read_bytes`、`sealed_projection.file_bytes` 使用共同选择，保留现有文件类型、字节、预算和句柄检查。
- `verification_plan` 以原证据入口保留平台选择与进程失败分类。缺必需接口时没有 spawn；其余 OSError 不凭退出/异常猜测外部效果。
- `verification_plan` 与 `release_capture` 使用共同的进程生命周期入口；受管 `ExecutionBackend` 转移同一个自有 Job 给原 RunHandle，无额外执行日志或授权。Windows 启动包装器通过单独句柄读取有界 argv，不占用业务 stdin；Job 失败不投递目标，交接阻塞会有界终止并回收发送线程。父进程退出后由 KILL_ON_JOB_CLOSE 处理后代；不扫描同名进程，不悄悄切回仅杀父进程。
- 普通 v3 测试回执增加 `executor_inputs`，绑定平台、生命周期与执行后端；运行前后核对，消费方严格回读。密封复用 key 也绑定其验证器，不能反复返回已被新验证器判为过期的旧回执。
- 完整安装要求所需调度后端可选；Linux 无实现时在宿主/数据写入前明确返回。既有显式 `SULDE_LAUNCHCTL` 配置作为 alternative 保留，但仍须实际预检/事务验证，不能冒充原生 Linux 后台成功。仅有后端声明不提升 operational ready。
- `engineering_entry query describe` 增加 `payload.platform`，CLI/MCP 消费同一函数。原 `operations` 仍是实现声明，当前平台是否可用需同时读取 `platform.capabilities`。平台规则纳入工程源码身份、包依赖和 MCP 启动/安装源比较；变化不触发自动重连、写入重放或权限放行。
- 预测/纠偏操作返回不可用只结束该辅助操作；其错误不能锁住调用者的普通开发工作。

`classify_failure()` 只记录受控原因、异常种类、errno/winerror：缺文件、缺依赖、编码、权限、占用、参数长度、不支持及未知。它不记录原错误字符串/私人目标，不自动重试。只有调用方确证尚未执行时才能写 `effect=not_started`；其他情况为 unknown。

## 验收与变更

新功能按需求验证正常、缺接口、未知平台和替代通路；不得把旧版本缺少本模块当作旧缺陷反例。外部接口事实可注入，实际分类器、文件读取、进程创建/回收、序列化和调用方须保留。GBK 流的 UTF-8 JSON 回读、实际进程 marker/终态证据、foreign install 的零宿主访问/零数据创建、实际三种包布局缺库存错误及 MCP 源漂移是可观察结果。

本机通过只证明当前原生系统；平台形状夹具不证明 Windows/Linux 原生行为。既有 CI 的各原生 job 包含此模块及消费链测试，启用和实际运行状态另报。生产安装使用新的发布身份，保留既有回滚；源码通过不表示已更新任何安装代际。

Windows 原生补验由对应 Agent 经标准隔离入口运行 `tests.test_platform_write_paths.WindowsWriteNativeTests` 与 `tests.test_process_lifecycle.WindowsTreeNativeTests`：真实 CLI 写入/新 MCP 读取、正常退出后回收后代且邻居存活、显式取消、父进程硬退出。macOS 外部服务夹具只证明调用/发布协议，不能替代这些结果。调度状态继续由既有原生安装与任务执行证据确认，不为查询启动后台作业。

进程设计依据：[Windows Job Objects](https://learn.microsoft.com/en-us/windows/win32/procthread/job-objects)、[TerminateJobObject](https://learn.microsoft.com/en-us/windows/win32/api/jobapi2/nf-jobapi2-terminatejobobject)、[Job accounting](https://learn.microsoft.com/en-us/windows/win32/api/winnt/ns-winnt-jobobject_basic_accounting_information)、[Python 3.11 handle inheritance](https://docs.python.org/3.11/library/subprocess.html#windows-popen-helpers)。不使用未公开的进程恢复 API或额外运行时依赖。
