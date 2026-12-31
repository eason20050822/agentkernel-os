# 寒假三天啃透 AgentKernel-OS

支付网关变慢了。排障 Agent 已经拿到模型建议，进程却在提交步骤前退出。再次启动时要不要付第二次钱？如果 100 个任务都在等这份结果，另一个紧急任务能不能先跑？如果后来才知道回滚没有获批，能从哪里改写结论？

用三天回答这三个问题。每天约 90 分钟，读几段代码，**先写预测，再运行故障版和修复版，最后合上代码复述**。读不懂类型注解时，先跟着一个 `run_id` 和一个 `step` 找数据。

| 今天 | 先打开 | 精读 | 收工前交给自己 |
| --- | --- | --- | --- |
| Day 1 · 恢复 | [执行追踪](https://eason20050822.github.io/agentkernel-os/#/trace) | `durable.py`、`effects.py`、`store.py` | 一条标明提交边界的事件时间线 |
| Day 2 · 并发 | [混沌实验室](https://eason20050822.github.io/agentkernel-os/#/chaos) | `scheduler.py`、`cache.py`、`test_slot_lending.py` | 两行 P95 和费用数据，一张两槽时序图 |
| Day 3 · 记忆与分叉 | [时间旅行](https://eason20050822.github.io/agentkernel-os/#/fork) | `vmm.py`、`retrieval.py`、`ForkLab.tsx` | 一份可见性检查和一组父子运行对照 |

**先认清边界。** 这是一套单进程、多协程的持久化运行时。一个 DAG 是一张带先后依赖、没有环的任务图。多个 DAG 共用调度器。SQLite 文件保存进度，进程重启后可以重建执行现场。多机调度还需要租约、所有权与失效写入隔离，当前实验没有部署集群。

## 开始前的 10 分钟

在仓库根目录打开 PowerShell。使用 Python 3.10 或更新版本。已有开发环境可以跳过安装。下面的命令不要求激活虚拟环境。

```powershell
Set-Location 'D:\智能体项目\agentkernel-os'
$py = '.\.venv\Scripts\python.exe'
if (-not (Test-Path $py)) { python -m venv .venv }
& $py -m pip install -r requirements-dev.txt
& $py -m scripts.study_lab --help
```

每天换终端时，重新进入项目目录并设置 `$py`。在 macOS 或 Linux 上，进入仓库后用虚拟环境里的 `python` 替换各条命令开头的 `& $py`。

- [五个微实验的源码](../scripts/study_lab.py) 只使用本地模拟器、临时库或内存库，不读取个人 `.env`，不需要模型密钥。每次命令都从干净状态开始。加 `--broken` 复现问题，去掉它运行修复路径。实验不会改仓库代码、正式数据库、静态录制或冻结基准。
- 真正关闭数据库索引的操作只发生在实验 1 的临时事务中，退出前回滚。**不要把实验 SQL 复制到自己的数据库。**
- 网页用来观察已有记录。每次在终端运行的实验都有自己的数据，序号不会和网页完全相同。只学这三天无需启动前端或安装 Node.js。

## Day 1 · 进程退出后，恢复程序相信什么？

**10 分钟看现场。** 在执行追踪里选「支付网关延迟突增」，点「崩溃」，找到 `mitigation`（评估回滚）。看同一行的模型子调用和整步状态。模型调用成功后，整步仍然可能失败。

**25 分钟沿调用链精读。** 打开以下四处，每处只找一个答案。

| 入口 | 找什么 |
| --- | --- |
| [durable.py · execute_node](../backend/kernel/durable.py#L100) | 先调工具，再调模型，最后进入提交阶段。`worker_kill` 落在模型成功之后的哪一行？ |
| [effects.py · tool](../backend/kernel/effects.py#L85) 和 [model](../backend/kernel/effects.py#L177) | 看函数开头。如果 `info` 已经指向成功回执，哪一次外部调用会被跳过？ |
| [store.py · edit](../backend/kernel/store.py#L267) 和 [replay](../backend/kernel/store.py#L535) | 哪些修改一起提交？回放只执行状态转换，为什么不用再请求模型？ |
| [durable.py · _begin](../backend/kernel/durable.py#L225) | 恢复时，哪些节点直接标成已完成？哪些节点还要补一次提交？ |

**把这三件事分开记。** SQLite WAL（预写日志）帮助数据库在重开后保持事务一致性。Event Sourcing（事件溯源）按业务事件重建状态。回执是持久化的工具或模型结果，告诉执行器哪些成功调用可以复用。只有一条 `llm.started` 时，远端究竟有没有完成仍然未知。

### 实验 1 · 临时移除唯一索引，分清回执数和调用数（25 分钟）

先猜一猜，如果同一个成功事件能被重复插入，模型会自动被调用两遍吗？

```powershell
& $py -m scripts.study_lab 1 --broken
& $py -m scripts.study_lab 1
```

[实验代码](../scripts/study_lab.py#L32) 让一个步骤在模型回执已提交后中断。故障版临时移除 [`single_receipt` 唯一索引](../backend/kernel/schema.sql#L52)，直接向 SQLite 再插入一条同键回执，专门检验数据库约束。修复版保留索引。两边都先回滚试探写入，再关闭文件，用新建的运行时恢复。

| 输出字段 | 故障版 | 修复版 | 你能证明什么 |
| --- | ---: | ---: | --- |
| `receipt_rows_in_probe` | 2 | 1 | 唯一索引拦住了重复写入 |
| `receipts_after_rollback` | 1 | 1 | 临时写入没有污染已提交历史 |
| `model_calls_before` | 1 | 1 | 中断前只执行一次推理 |
| `model_calls_on_resume` | 0 | 0 | 新运行时从原回执续跑 |
| `after_reopen` | completed | completed | 两次都能完成原运行 |

**用手画出来。** 在 [支付网关录制](../frontend/src/data/traces/05763c5beb9f5946a38a52e97cce1f4c.json) 中依次圈出 `#606 llm.completed`、`#608 worker.killed`、`#616 run.recovered`、`#697 step.resumed`、`#701 step.completed`。找到两个 `reuse_` 字段，再数一次 `mitigation` 的 `llm.started`。全库统一编号，其他任务会占用中间序号。

**20 分钟做独立验证。** 上面的 SQL 试探特意绕过了正常应用写入路径。[事件投影](../backend/kernel/journal.py#L72) 还有自己的重复回执检查。下面的测试额外启动真实子进程，在两个尚未提交的事务中终止它，用库外 `.calls` 记录核对实际成功调用。只会终止测试自己启动的进程。

```powershell
& $py -m pytest -q tests/test_durable.py::test_crash_reopen_exact_receipts
& $py -m pytest -q "tests/test_process_recovery.py::test_recover_after_process_kill[after-tool-then-llm]"
```

**最后 10 分钟，给复盘加一张外部账单。** 打开[副作用围栏](https://eason20050822.github.io/agentkernel-os/#/outbox)。按「可查询」「支持幂等」「不可查且不幂等」逐个切换。先猜恢复进程会再扣一笔、只查单，还是停下来。再运行下面的命令，对照 `upstream`、`debits`、`downstream` 三列。

```powershell
& $py -m examples.durable_outbox --policy queryable
& $py -m examples.durable_outbox --policy idempotent
& $py -m examples.durable_outbox --policy non_idempotent
```

合上代码解释为什么三组都只有一笔入账，最后一组却不能恢复。再想想，若进程写完意图就死了，连包都没发出去，本地能看出区别吗？去界面切到「已准备，尚未发包」，找出保守策略误挂起了多少单。[对照账本与人工裁决](../examples/README.md#outbox)

## Day 2 · 为什么只发一次推理，整个队列还会变慢？

**先用 10 分钟画两个槽。** A 是第一个请求，B 请求相同内容，C 需要另一个模型结果。Singleflight 让同一个键同时只有一个生产者。B 只等 A 的结果，但如果 B 一直占着第二个槽，C 就进不来。

```text
占槽等待    槽 1   A 调用模型 ────────────────────── 完成
            槽 2   B 等 A ────────────────────────── 继续 → C 开始

让出槽位    槽 1   A 调用模型 ────────────────────── 完成
            槽 2   B 挂起 → C 调用并完成 ─────────── B 取回槽并复核
```

**20 分钟精读三个文件。**

1. [test_slot_lending.py](../tests/test_slot_lending.py#L63) 先读断言。两个槽、100 个相同请求、1 个独立请求。测试显式设置 99 个挂起名额，独立任务在生产者返回前就能完成，总共调用提供方两次。两槽的默认上限只有 8。
2. [scheduler.py · wait_shared](../backend/kernel/scheduler.py#L166) 把等待者从 `running` 移到 `parked`。[`_schedule`](../backend/kernel/scheduler.py#L248) 优先让已经入场的节点按唤醒登记顺序取回空槽，不再扣一次令牌。取消时读 [`_finish`](../backend/kernel/scheduler.py#L282)，看它如何避免多释放一次。
3. [cache.py · reserve](../backend/kernel/cache.py#L253) 查找作用域、版本与规范化提示词组成的精确键。相似请求可以等待既有生产者发布，但要丢弃其返回值，再按正常规则查缓存。先等待、后登记生产者可以避免相互等待。

### 实验 2 · 关掉让槽，再恢复 96 个挂起名额（25 分钟）

[这两次运行](../scripts/study_lab.py#L88) 都实际提交 100 个 DAG，使用 24 个执行槽、120–420 ms 的模型延迟和相同种子 `20270117`。先关掉让槽，再恢复默认的 `4 × 24`。两边都保留同键合流。

```powershell
& $py -m scripts.study_lab 2 --broken
& $py -m scripts.study_lab 2
& $py -m pytest -q tests/test_slot_lending.py
```

把输出填进这张表。`slot_yields` 是累计让槽次数，可以大于同时允许挂起的节点数。

| 挂起上限 | `completed` | `success_p95_ms` | `slot_yields` | `peak_running` | `model_calls` | `cost_usd` |
| --- | --- | --- | --- | --- | --- | --- |
| 0 | | | | | | |
| 96 | | | | | | |

- **先看约束。** 两组 `peak_running` 都应不超过 24。上限为 0 时 `slot_yields` 应为 0。检查 `duplicate_llm`，再比较模型总调用数。重试、不同输入或不同版本产生的调用不一定是重复成功。
- **再算收益。** P95 是成功任务按延迟排序后第 `ceil(0.95 × 成功数)` 个值，包含排队。单对降幅按 `(占槽 P95 − 让槽 P95) / 占槽 P95` 计算。机器负载和缓存预热会改变结果，单次跑不到两倍差距也有分析价值。
- **分清两种对照。** README 的 **40.81%** 来自四对高延迟组合调优，同时改进了让槽与缓存合流。这里只改挂起上限，对应[独立六对复测](data/grid/holdout/summary.json)中的一个种子。六对的 P95 配对中位降幅为 **48.50%**，模拟费用却上升 **14.32%**。先逐对算变化，再取中位数。别把自己刚跑的一对当成发布基准。

### 实验 3 · 让旧答案在取回槽位前失效（25 分钟）

[实验代码](../scripts/study_lab.py#L106) 用事件精确控制顺序。生产者发布 `90 ms`，等待者取回槽之前，同一个键换成 `42 ms`。故障版模拟错误的消费方，直接使用自己保存的旧通知值。修复版使用内核重新校验后的 `reservation.hit`。生产代码中的检查始终保留。

```powershell
& $py -m scripts.study_lab 3 --broken
& $py -m scripts.study_lab 3
& $py -m pytest -q tests/test_singleflight.py::test_parked_follower_revalidates_the_published_value_before_receipt
```

盯住 `used` 和 `stale`。两边 `published` 都是 `90 ms`、`current` 都是 `42 ms`。修复后 `used` 应为 `42 ms`、`stale` 应为 `false`。

回到 [cache.py 的写入代次判断](../backend/kernel/cache.py#L301)。先清除过期条目，再比较 `_Entry` 是否还是原来的对象。请自己解释[四个回归样例](../tests/test_singleflight.py#L107)。

| 变化 | 取回槽以后 |
| --- | --- |
| TTL 到期 | 不复用已过期答案，重新查找或选主 |
| LRU 淘汰 | 原条目不存在，不能消费旧通知 |
| 同键覆盖 | 读到最新值，归入普通命中 |
| 用同一个值再次发布 | 文本相同，写入代次仍然不同，不能计为原来的合流命中 |

**最后 10 分钟合上代码。** 指出图中 C 在哪一刻得到槽位，再解释“等待者拿到通知”和“现在仍能使用这个答案”之间差了哪几步。用[面试手册第 31 题](INTERVIEW_PLAYBOOK.md)核对自己的回答。

## Day 3 · 找到了证据，模型为什么还会看不到？

**20 分钟精读记忆路径。** 把同一份报告在三个位置的形态画下来。

| 位置 | 存的内容 | 先读哪段代码 |
| --- | --- | --- |
| L1 工作窗 | 受 token 预算约束的驻留整页，固定页受保护 | [vmm.py · _admit](../backend/kernel/vmm.py#L292) |
| L2 摘要 | 非驻留页的首尾摘要，长文中段可能缺失 | [vmm.py · put](../backend/kernel/vmm.py#L323) |
| L3 归档 | 非固定页的版本化原文，写入时就归档 | [vmm.py · recall](../backend/kernel/vmm.py#L363) |

[retrieval.py · TermIndex.rank](../backend/kernel/retrieval.py#L56) 用 BM25 比较可见范围内的全文词项。并行兄弟即使已完成，也不应改变当前步骤的检索排名。检索选出首选页后，[`VMM.window`](../backend/kernel/vmm.py#L405) 先放固定页，再按剩余预算尝试摘录，最后填入能放下的普通驻留页。

### 实验 4 · 把超长页的命中结果丢在窗口外（20 分钟）

在 38 token 的工作窗里，找到一篇很长的巡检报告。冷却时间藏在中段。故障版丢掉 `recall` 返回的匹配页，修复版把它传给 `window`。两边都不增加预算。

```powershell
& $py -m scripts.study_lab 4 --broken
& $py -m scripts.study_lab 4
& $py -m pytest -q tests/test_retrieval.py tests/test_context_windows.py
```

两边 `recalled` 都是 `source`，`resident` 都是 `false`。只有修复版的 `window` 包含「237 秒」，`visible` 从 `false` 变成 `true`。打开[实验代码](../scripts/study_lab.py#L136)，圈出被丢掉的那个参数。

现在可以解释[内存实验](CHAOS_BENCHMARK_REPORT.md)了。每种置换策略的 500 次探测中，478 次保留整页，22 次靠临时摘录让答案进入请求窗口。输入可见性不代表最终回答一定正确。

### 实验 5 · 从一个根本不存在的检查点分叉（30 分钟）

[实验代码](../scripts/study_lab.py#L153) 在支付网关的 `mitigation` 工具上注入一次崩溃，把尝试上限设为 1。父任务失败，依赖它的 `watch` 和 `report` 没机会启动。先尝试从最后的 `report` 分叉，再改到实际开始过的 `mitigation`，提供新的审批证据。

```powershell
& $py -m scripts.study_lab 5 --broken
& $py -m scripts.study_lab 5
& $py -m pytest -q tests/test_durable.py::test_fork_can_repair_failed_run
```

1. 故障版返回 `no input checkpoint for report`。规格里有这个步骤，并不代表历史里有它的输入检查点。
2. 修复版应看到 `parent=failed`、`child=completed`、`parent_unchanged=true`。画出继承的 9 个节点和重新运行的 `mitigation → watch → report`。重新运行节点仍可能命中共享缓存。
3. 对照 [store.py · fork](../backend/kernel/store.py#L407)。切点取 `step.started` 应用前的状态，由 [`VMM.restore`](../backend/kernel/vmm.py#L504) 恢复到子运行的命名空间。只继承切点前已完成的步骤。父运行之后的事件不会倒灌进分支。

**10 分钟把 Python 对到界面。** 打开[时间旅行](https://eason20050822.github.io/agentkernel-os/#/fork)，保留默认检查点，点击「创建分支 B」。默认示例的父任务已经完成，所以可以从 `report` 分叉。选「从检查点起」对齐两侧计费范围，再改一次提示词，注意来源标签如何变化。

| 在 [ForkLab.tsx](../frontend/src/views/ForkLab.tsx) 找到 | 说清楚什么 |
| --- | --- |
| [`source` 和 `exact`](../frontend/src/views/ForkLab.tsx#L322) | 预置参数完全匹配才会加载真实录制，自定义静态分支走浏览器推演 |
| [`run()`](../frontend/src/views/ForkLab.tsx#L348) | 本机模式何时通过 API 创建新运行 |
| [`Comparison`](../frontend/src/views/ForkLab.tsx#L188) 和 [`Cost`](../frontend/src/views/ForkLab.tsx#L117) | 为什么对比新增费用时，父分支也要从切点开始算 |

## 最后 10 分钟 · 闭卷验收

```powershell
& $py -m pytest -q tests/test_study_lab.py
& $py -m scripts.verify_benchmark
& $py -m scripts.verify_recordings
& $py -m scripts.publish_comparisons
```

五条实验回归应全部通过。为避免机器速度影响判分，回归中的调度用例缩短了负载，只检查配置和计数。测延迟用实验 2 的完整命令。

给自己录一段 90 秒的讲解。每 30 秒只回答一个问题。

- [ ] **恢复**　哪一张已经提交的回执让我跳过推理？哪个故障窗口仍可能重复扣费？
- [ ] **并发**　一个等待者如何让槽、取回槽、确认缓存代次？哪组实验降低了 P95 却多花了钱？
- [ ] **记忆与分叉**　为什么没驻留也能把「237 秒」交给模型？为什么失败任务能从 `mitigation` 分叉，却无法从 `report` 分叉？

卡住时，先用[架构图与源码导读](ARCHITECTURE_AND_WALKTHROUGH.md)定位一行代码，再用[面试手册](INTERVIEW_PLAYBOOK.md)中的 Q02、Q09、Q13、Q26、Q31 核对自己能否讲清边界。[返回项目首页](../README.md)
