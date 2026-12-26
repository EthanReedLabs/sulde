# Bounded release capture

`scripts/release/release_capture.py`收编任务级`capture.py`与
`docs/agent-report-evidence/release_capture.py`的独占记录方式，以及activation-01
按摘要复制实际runner/计划的恢复方式。它只执行显式Python argv，不构造安装命令，
不解释业务风险、产生授权、重置候选回执或替代candidate/installer/journal。

## Prepare and execute

使用当前专用Python、`-B`和`PYTHONDONTWRITEBYTECODE=1`调用。控制根必须已经存在且
路径canonical；每次指定新的小写`execution-id`。输入必须是普通文件，runner为Python。
读取以非阻塞方式open，再对实际descriptor做fstat；FIFO等非普通文件不会等待writer。

```text
python -B scripts/release/release_capture.py prepare
  --root <existing-control-root> --execution-id <new-id>
  --runner <runner.py> --runner-sha256 <frozen-sha256>
  --plan <PLAN.json> --plan-sha256 <frozen-sha256>
```

先核对两份输入摘要，再独占创建`<root>/<new-id>`，将runner和计划按原basename复制到
此目录，重新读取源与副本后写`capture/prepared.json`。原basename是既有runner契约：
`Path(__file__).parent`及其同目录计划必须共同指向新目录，不能只移动外层stdout。
拒绝大小写重名输入和保留目录名`capture`；原有只读预检、计划和备份不复制或改写。
copy或记录失败时保留不完整目录，后续用新身份，不自动清理或续跑。

prepare返回`execution`、明确的`runner_argv`前缀和隔离计划路径。调用者追加runner原有
业务参数，然后提交完整显式argv：

```text
python -B scripts/release/release_capture.py run
  --execution <prepared-directory> --cwd <existing-cwd> --timeout 180 --
  <same-python> -B <prepared-directory>/<runner.py> <explicit-runner-arguments...>
```

执行前重读准备记录及副本摘要，只接受当前Python解释器、`-B`和该目录runner组成的
真实入口前缀。旧runner路径、`python -c`加附带文件名或只改变cwd均不能冒充隔离入口。
runner仍拥有计划校验、效果、资源及业务结果消费；通用工具不替它推断成功。

`capture/`固定保存`prepared.json`、`started.json`、原始`stdout.txt`/`stderr.txt`及
`result.json`，输出均独占创建，文件0600、目录0700。原输入留在执行目录根，与捕获器
输出分目录。记录显式argv、cwd、输入/输出摘要、时间、timeout和真实子进程返回码。
传给子进程的环境固定加入`PYTHONDONTWRITEBYTECODE=1`。

## Outcomes and recovery

- 正常结束为`exited`，保留真实`returncode`；非零仍是实际返回，不自动重试。
- 超时为`timed_out`，工具退出124；取消为`cancelled`，退出130。先停止并回收子进程，
  保留实际终止码和原始输出；两者都不能证明runner未产生业务效果。
- 启动OS错误为`spawn_failed`，退出126，保存errno和空/已有输出。
- 记录失败明确返回阶段和errno，保留已有记录；已观测到的子进程结果可在错误输出中
  展示，但持久化结果缺失仍不能报已完成。

`inspect --execution <directory>`只回读，核对准备/启动/输出摘要。没有启动记录时区分
`prepared`与`capture_incomplete`；started存在但结果缺失/损坏/摘要不符时返回
`outcome_unknown`，不声称零效果，也不授予重放。终态必须具有完整字段、允许的status、
准确的返回码类型/对应关系、有效的完成时间及非负有限耗时；spawn失败必须带errno。
缺失/非法终态降为unknown，不填造child returncode或exit_code。inspect对unknown或
incomplete返回查询退出1；prepared查询返回0，有效终态返回原已记录退出码。
输入损坏明确报错，原件保留。
同一身份第二次prepare/run始终拒绝，不覆写；新身份也不意味着允许重做业务效果。
未知安装效果先读candidate show、既有安装事务和原生登记，再按已有授权选择恢复；
`recover-only`是恢复写入，不当作只读诊断，不重置`promotion_consumed`。

POSIX下timeout/取消终止子进程组；正常退出后的后台生命周期由runner负责，输出后续
变化会使inspect降为unknown。捕获器被SIGKILL时不能执行清理；保留started-only，
运维先核对仍存活的runner及实际效果。Windows仅有直接子进程kill分支，尚无原生验收，
不声称已验证进程树清理或原生持久化保障。

## Verification boundary

旧命名缺陷以冻结任务runner blob及同一大小写碰撞fixture复现；dev没有新增工具不算
旧缺陷。新工具按新增功能验收：实际副本runner消费自己的计划/预检/备份目录，正常、
非零、超时、取消、记录失败及started-only均覆盖。测试仅以隔离文件系统和替代provider
覆盖外部副作用边界，不运行正式安装或业务模型，也不据此宣称生产采用或独立accepted。
