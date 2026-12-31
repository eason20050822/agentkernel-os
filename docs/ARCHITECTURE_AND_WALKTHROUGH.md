# AgentKernel-OS 系统架构与源码导读

支付网关的 P95 延迟从 182 ms 升到 846 ms，发布记录显示连接池上限从 100 降到了 40。负责评估回滚的 `mitigation` 已经拿到模型回复，进程在提交步骤时退出。**重启后还要调一次模型吗？**

先查这个步骤的 `llm.completed` 是否已经提交。若已提交，运行时直接读出结果，补做步骤提交。若只有 `llm.started`，本地无法确认上游是否完成，下一次请求要沿用原操作键。这个区别贯穿整个内核。

如果外部写入已经发生，先看[网关已扣账怎么办](#outbox)。这里用独立的沙箱账本验证第 4 步扣账，和下面的只读排障工作流分开。

下文沿 [支付网关工作流](../backend/workflows.py) 读代码。可以先跑[分支示例](#跑一次支付网关演练)，再看[两次真实进程终止](#两次真实进程终止)、[分页与检索](#分页与检索)或[工作台的数据来源](#工作台的数据来源)。

## 先看运行边界

```mermaid
flowchart TB
    UI["React 本机工作台"] --> API["FastAPI · Supervisor"]
    API --> RT["Runtime · 启动与恢复"]
    RT --> SCH["Scheduler · 就绪堆"]
    SCH --> STEP["Execution.execute_node"]
    STEP --> EFF["Effects · 工具与模型"]
    STEP --> STORE["EventStore · 短事务"]
    STEP --> MEM["VMM · 上下文分页"]
    POOL -->|等待共享结果| SCH
    MEM --> IDX["TermIndex · 全文倒排"]
    MEM --> EX["window · 单次摘录"]
    EFF --> POOL["Router 与缓存"]
    EFF --> ADP["只读 Tools / Provider"]
    EFF -->|已声明写操作| BOX["Outbox · prepare 与 commit"]
    BOX --> STORE
    BOX --> WIRE["SideEffectAdapter"]
    WIRE --> BANK[("上游独立账本")]
    STORE --> REVIEW["本机复核队列"]
    EFF --> STORE
    MEM --> DB[("SQLite · 日志和归档")]
    STORE --> DB
    DB --> OBS["事件流 · 时间线 · 总览"]
```

[main.py](../backend/main.py) 的 `POST /api/runs` 接收场景参数或完整 `RunSpec`。前者交给 `scenario()` 展开，后者允许自定义 DAG。[models.py](../backend/models.py) 的 `RunSpec.valid_graph()` 在执行前检查步骤数、重复键、未知依赖、环、固定页预算和故障目标。服务先用 `EventStore.create()` 写入初始记录，再由 [Supervisor.start()](../backend/supervisor.py) 启动后台任务。HTTP 202 只表示已受理。带 `side_effect` 的规格会被这个公开入口拒绝（422）。只有可信代码能给 `Runtime` 注入外部写适配器，网页无法配置任意写入端点。

| 生命周期 | 内容 | 重启后如何处理 |
| --- | --- | --- |
| SQLite 文件 | 运行规格、事件、投影、输入检查点、内存镜像和页版本 | 初次启动待执行任务，对中断任务校验日志后续跑 |
| 同一个 `Runtime` | 就绪堆、令牌桶、模型连接池、熔断器和缓存 | 全部重新建立，已提交回执仍可复用 |
| 一次 `Execution` | 节点、祖先集合、深度和故障配置 | 从规格重建，无需序列化协程栈 |

[durable.py](../backend/kernel/durable.py) 的 `Runtime._active` 在本实例内拒绝重复执行。服务按**一个数据库对应一个调度进程**设计。SQLite 的写事务不约束已经发到库外的请求。v3 为标记了副作用的 DAG 加入接管代次，同时要求网关核对代次。它没有给任意模型端点增加排他执行能力，也没有引入跨机器选主。

| 从图上往下查 | 源码入口 |
| --- | --- |
| 接入、后台监管、工作流定义 | [main.py](../backend/main.py) · [supervisor.py](../backend/supervisor.py) · [workflows.py](../backend/workflows.py) |
| 调度、执行、外部调用 | [scheduler.py](../backend/kernel/scheduler.py) · [durable.py](../backend/kernel/durable.py) 内的 `Execution` · [effects.py](../backend/kernel/effects.py) |
| 外部写入、复核、协议、接收端 | [outbox.py](../backend/kernel/outbox.py) · [intent_log.py](../backend/kernel/intent_log.py) · [side_effects.py](../backend/kernel/side_effects.py) · [ledger.py](../backend/chaos/ledger.py) |
| 提交、投影、约束 | [store.py](../backend/kernel/store.py) · [journal.py](../backend/kernel/journal.py) · [schema.sql](../backend/kernel/schema.sql) |
| 分页、全文排序、摘录 | [vmm.py](../backend/kernel/vmm.py) · [retrieval.py](../backend/kernel/retrieval.py) · [excerpt.py](../backend/kernel/excerpt.py) |
| 同键合流与选档 | [cache.py](../backend/kernel/cache.py) · [router.py](../backend/kernel/router.py) |
| 追踪与总览 | [telemetry.py](../backend/telemetry.py) · [fleet.py](../backend/fleet.py) · [hooks.ts](../frontend/src/hooks.ts) |

## 跑一次支付网关演练

在仓库根目录使用装好 [开发依赖](../requirements-dev.txt) 的 Python 环境。将下例作为一段完整的 Python 脚本运行。它显式选用零延迟模拟器和内存数据库，不读取 `.env`。后面的进程终止测试会用文件数据库验证持久化。

```python
import asyncio
from backend.kernel.durable import Runtime
from backend.kernel.effects import RetryPolicy
from backend.kernel.store import EventStore
from backend.kernel.tools import Tools
from backend.models import ForkRequest
from backend.providers.simulator import Simulator
from backend.workflows import scenario

async def demo():
    with EventStore() as db:
        rt = Runtime(db, Simulator(0, 0), tools=Tools(0), retry=RetryPolicy(base_ms=0))
        a = await rt.run(scenario("gateway"), run_id="A")
        original = db.get(a)
        cut, before = db.checkpoint(a, "mitigation")
        assert db.replay(a, through=cut - 1) == before
        assert (rt.provider.calls, rt.tools.calls) == (13, 9)
        patch = ForkRequest(step="mitigation", tool_result="尚未取得审批，暂缓回滚")
        b = await rt.fork(a, patch, run_id="B")
        assert db.get(a) == original
        assert sum(e["kind"] == "step.inherited" for e in db.events(b)) == 9
        for rid in (a, b):
            state = db.replay(rid)
            assert state["status"] == "completed"
            seq = state["steps"]["report"]["completed"]
            print(rid, state["recoveries"], db.event(rid, seq)["payload"]["output"])

asyncio.run(demo())
```

观察打印出的恢复次数和最终建议。A 为 `1`，建议先小流量回滚。B 为 `0`，保留 v3.8 发布记录，因审批尚未取得而建议暂不变更。示例中的数据和建议均来自演练脚本。

| A 的首轮故障 | 日志线索 | 为什么调用数是 13 和 9 |
| --- | --- | --- |
| `metrics` 遇到限流 | `llm.failed → retry.scheduled` | 12 个模型步骤多做 1 次尝试 |
| `triage` 工具失败 | `tool.failed → retry.scheduled` | 8 个带工具的步骤多做 1 次尝试 |
| `mitigation` 提交中断 | `worker.killed → run.crashed → run.recovered → step.resumed` | 两张回执都在，只重试提交 |

以上计数以冷缓存启动、只跑 A 为准。可在 [test_workflows.py](../tests/test_workflows.py) 对照另外两个场景 `inference` 和 `warehouse`。

## 事件溯源与状态机

[store.py](../backend/kernel/store.py) 的 `EventStore.edit()` 在 `BEGIN IMMEDIATE` 内构造 `WriteBatch`。`append()` 给事件分配全库 `seq_id`，用 [journal.apply()](../backend/kernel/journal.py) 更新内存中的投影，写入事件及关联快照。`flush()` 把状态和链头写回 `runs`，随后提交。异常会回滚整个批次，包括同一连接写入的归档页。等待工具、网络或重试定时器的 `await` 都在事务之外。

```mermaid
stateDiagram-v2
    [*] --> new
    new --> pending : run.created
    pending --> running : run.started
    running --> running : run.recovered
    running --> crashed : run.crashed
    crashed --> running : run.recovered
    running --> completed : run.completed
    state "AMBIGUOUS_SIDE_EFFECT" as review
    running --> review : run.suspended
    crashed --> review : run.suspended
    review --> pending : run.reviewed
    review --> cancelled : run.cancelled
    state exit <<choice>>
    running --> exit
    pending --> exit
    crashed --> exit
    exit --> failed : run.failed
    exit --> cancelled : run.cancelled
```

菱形汇合了三种未结束状态都允许的失败和取消路径。`running → running` 是硬中断恢复的关键。进程消失前未必能写入崩溃事件。启动时 `lifespan()` 扫描 `EventStore.pending()`，其中包括 `pending`、`running` 和 `crashed`。初次启动走 `run.started`，后两种由 `Runtime._begin()` 先做完整回放，再检查恢复上限。没有悬而未决的外部写入时，用户主动取消会写 `run.cancelled`。如果视图里还有未决意图，取消、失败和恢复次数耗尽都要先进入人工队列。服务关闭时 `Supervisor.shutdown()` 只取消后台协程，未完任务留待重启。

### 三个容易混淆的持久化点

| 数据 | 写入时刻 | 用途 |
| --- | --- | --- |
| `checkpoints.state` | 在 `apply(step.started)` **之前**捕获，主键使用该事件的序号 | 分支回到输入准备前，尚未应用本步的召回结果 |
| `tool.completed`、`llm.completed` | 每项调用成功后分别提交 | 本步尚未完成时仍能独立复用工具或模型结果 |
| `step.completed` 和 `memory_images` | 正常提交时与 `commit.started`、换页事件和页写入同批 | 该步骤可以跳过，依赖它的节点可继续 |

[表结构](../backend/kernel/schema.sql) 里最直接的约束是下面这个部分唯一索引。它允许同一步骤多次尝试，限制首次输入和各类成功记录各一条。

```sql
CREATE UNIQUE INDEX IF NOT EXISTS single_receipt ON events(run_id, step, kind)
    WHERE kind IN ('step.started', 'tool.completed', 'llm.completed', 'step.completed');
```

- **序号全库递增，哈希链按运行独立。** 并发运行会让某条链的序号跳跃。`prev_hash` 引用同一运行的前一条事件，首条从 64 个零开始。
- **投影只保留指针和摘要。** 例如 `state["steps"]["mitigation"]["llm"]` 指向回执的 `seq_id`。取原文时 `EventStore.event()` 同时匹配运行 ID 和序号。`apply()` 拒绝给已完成步骤追加工作，并校验步骤输出与模型回执的摘要相同。`Runtime._drive()` 在所有节点都已提交后才写 `run.completed`。
- **写入与回放共用一套状态转换。** `EventStore.replay()` 从空状态依次检查事件链、输入检查点、逐事件状态摘要和关联内存镜像。完整回放还核对链头、物化状态、状态名与规格摘要。传 `through=n` 会包括第 n 条事件，省略最终链头对照，全程不执行工具或模型。
- **永久拒绝也要持久化。** `llm.failed` 的 `retryable=false` 将首条不可重试失败序号记入 `terminal_failure`。即便进程在 `run.failed` 之前消失，恢复也不会重新发送已被拒绝的请求。对于没有这个字段的旧日志，保持原来的投影和摘要。见 [test_terminal_receipt.py](../tests/test_terminal_receipt.py)。
- **失败批次不可部分提交。** 写操作出错后，即使上层在 `edit()` 内捕获异常，已标记回滚的批次也不能把更早的改动带出事务。测试见 [test_write_batch.py](../tests/test_write_batch.py)。

每次追加要编码状态并计算摘要，每次完整回放要遍历该运行的全部事件和关联快照。快照保存的是当时驻留页和归档版本引用。回放核验镜像，读取归档正文则在恢复或取页时发生。触发器拒绝普通修改和删除，哈希校验用于发现不一致，未提供独立的外部签名。事务回滚和日志损坏用例见 [test_store.py](../tests/test_store.py)。

## 两次真实进程终止

[进程恢复测试](../tests/test_process_recovery.py) 使用更小的 `read → check → report` 链。运行下列命令只选双次终止用例，子进程和临时数据库均由测试创建。

```sh
python -m pytest -q "tests/test_process_recovery.py::test_recover_after_process_kill[after-tool-then-llm]"
```

[crash_worker.py](../tests/helpers/crash_worker.py) 的 `PausingStore.edit()` 在事件已写入当前事务、外层事务尚未提交时暂停。父进程用独立只读连接确认可见的最后一条事件，然后只对自己创建的子进程调用 `Popen.kill()`。每个新进程都重新打开同一个 `journal.db` 并调用 `Runtime.recover_pending()`。

```mermaid
sequenceDiagram
    participant P as 测试父进程
    participant W as 当前工作进程
    participant D as SQLite 文件与 WAL
    P->>W: 启动进程 1
    W->>D: 提交 read 和 check 的工具回执
    W->>W: 暂停在未提交的 llm.started
    P->>D: 只读确认尾部是 tool.completed
    P->>W: 第一次 kill
    P->>W: 启动进程 2
    W->>D: run.recovered，复用 check 工具结果
    W->>D: 提交 check 的 llm.completed
    W->>W: 暂停在未提交的 step.completed
    P->>D: 只读确认尾部是 llm.completed
    P->>W: 第二次 kill
    P->>W: 启动进程 3
    W->>D: run.recovered，复用工具和模型结果
    W->>D: 提交 check，执行 report，完成运行
```

| 重启点 | 可跳过的完整步骤 | `check` 的 `reuse_tool / reuse_llm` | 库外 `.calls` 累计行数 |
| --- | --- | --- | ---: |
| 第一次终止后 | `read` | `true / false` | 3 |
| 第二次终止后 | `read` | `true / true` | 4 |
| 最后完成 | 全部 | 无待恢复步骤 | 6 |

`RecordingTools` 和 `RecordingModel` 把成功调用的操作键另写一份并执行 `fsync`。检查文件可以发现“实际调用两次、数据库只收下一条”的情况。测试还断言两次 `run.recovered` 事件的 `prev_hash` 都与终止前观察到的尾部摘要吻合，最终状态等于完整回放，SQLite 完整性及外键检查通过，三份模型回执的用量之和与总账一致。

**以上只读工作流和模型路径的保证止于已提交的回执。** 若外部服务已处理请求、本地还没提交回执就断开，恢复时可能重发。[Effects.tool() 和 Effects.model()](../backend/kernel/effects.py) 为同一操作沿用 `run_id:step:tool` 或 `run_id:step:llm`。外部写操作需要接收端按键持久去重，跨端点重试还要共享去重记录。这里的真实 Kill 验证了文件 WAL 上的两个进程故障窗口。工具与推理仍用本地适配器，测试未覆盖整机断电或远程扣费。

<a id="outbox"></a>

## 网关已扣账怎么办

一笔写操作要回答三个不同的问题。**打算发什么**由本地意图回答，**实际发生过什么**由上游账本回答，**下游现在能不能继续**由本地回执回答。两阶段指本地的准备与提交，中间没有横跨网络的 SQLite 写锁，也没有让两个数据库共同参加 XA 提交。

```mermaid
sequenceDiagram
    participant A as Worker A
    participant K as EventStore
    participant G as 沙箱网关
    participant B as Worker B
    A->>K: 事务 1 写 INTENT_PREPARED 与 tool.started
    K-->>A: 提交意图与代次 t1
    A->>G: execute 操作键与 t1
    G->>G: 入账和流水同事务提交
    Note over A,G: HTTP 代理截住响应，父进程强杀 A
    B->>K: 回放日志，提交 run.recovered
    alt 可查
        B->>K: 新代次 t2 与 RECONCILING
        B->>G: reconcile 原操作键与 t2
        G-->>B: 已入账，返回原回执
        B->>K: 事务 2 校验 t2，提交 tool.completed
    else 幂等
        B->>K: 以新代次重新准备
        B->>G: execute 同键同参
        G-->>B: 返回原回执
        B->>K: 事务 2 校验代次，提交回执
    else 不可查且不幂等
        B->>K: AMBIGUOUS_SIDE_EFFECT 与 run.suspended
        Note over B,K: 队列等待独立证据，停止后续步骤
    end
```

### 一次提交里究竟有什么

1. [Outbox.prepare](../backend/kernel/outbox.py) 把目的地、工具、能力、证据和依赖输入编码成规范 JSON。稳定操作键是 `run_id:step:tool`，请求摘要覆盖该 JSON，代次不参与摘要。同键变参或改投其他目的地会停下复核。不同运行要表示同一真实订单时，业务入口还需把订单映射到同一运行，不能每次重试都新建 ID。
2. [WriteBatch.next_seq](../backend/kernel/store.py) 在 `BEGIN IMMEDIATE` 持有的写事务内取全库下一个事件序号。`INTENT_PREPARED` 的序号就是 `fencing_token`。意图事件、`side_effect_outbox`、必要的 `RECONCILING` 和 `tool.started` 要么一起提交，要么一起回滚。允许序号有间隔。未提交的序号不会传给上游。SQLite 的立即事务会先争用写权限，另一写者仍可能遇到 `SQLITE_BUSY`。[SQLite 事务说明](https://www.sqlite.org/lang_transaction.html)
3. 标记任务在接管和发送前检查文件 WAL，并把当前写连接升到 `FULL`。撤销许可和提交人工裁决也要单独检查，尤其是[新启动的管理进程](../backend/supervisor.py)。FULL 会在 WAL 模式的每次事务提交后增加一次同步，不能拿普通 NORMAL 连接的性能来估计这里的成本。两条持久化压测路径都用 FULL。[SQLite 同步级别](https://www.sqlite.org/pragma.html#pragma_synchronous)
4. 退出事务才允许 [HttpSideEffects](../backend/kernel/side_effects.py) 调用 `POST /execute` 或 `POST /reconcile`。两者都带 `Idempotency-Key`、`X-Fencing-Token` 和 `X-Request-SHA256`。客户端关闭跳转和环境代理。成功回执须携带同一操作键、请求摘要、当前代次以及非空结果。
5. [Outbox.commit](../backend/kernel/outbox.py) 在新的短事务内校验所有权和代次。[persist](../backend/kernel/intent_log.py) 用旧代次、状态、摘要和事件序号做条件更新，且要求尚无回执。`tool.completed`、唯一回执与 `COMMITTED` 投影一并提交。故障注入会在写入后、提交前再杀一次进程，验证重启时看不到半笔回执。[多次进程强杀测试](../tests/test_outbox_process.py)

### 谁拦住迟到的 Worker

`owner_epoch` 和 `fencing_token` 有不同职责。前者在任务启动或恢复时更新，旧调度器的协程即使早已排队，也不能再为这个运行追加事件。后者跟随单笔操作，网关将已经见过的最高代次与流水放在同一事务内。两边分别检查，才能覆盖“本地最后一次检查已通过，包还在路上”这段空隙。代次由提交顺序决定，不依赖时钟和超时。这和 Chubby 论文中由接收端检查锁代次的思路相通。[Burrows，Chubby 论文第 5 页](https://storage.googleapis.com/gweb-research2023-media/pubtools/4444.pdf#page=5)

| 网关观察 | 内核处理 | 重发条件 |
| --- | --- | --- |
| 已入账并返回匹配的 `APPLIED` | 校验回执后直接回填 | 无需重发 |
| 同一事务内核实未入账、提高代次并为当前代次留出一次执行许可 | 记 `ABSENT_FENCED`，再次核对所有权后发送 | 旧代次已被网关拒绝 |
| 幂等上游能持久去重 | 新代次、原键和原摘要重放 | 上游去重记录在恢复期仍有效 |
| 仅查不到、404、摘要不符、重试耗尽或不透明上游丢失结果 | 挂起整条 DAG，撤销未决兄弟节点的本地许可 | 不自动重发 |

[两条屏障测试](../tests/test_fencing.py) 分开卡住旧请求与旧回执。前者在新代次到达后被网关拒绝，后者即使抢在新回执之前返回，也会被本地所有权校验挡住。上游只知道已经抵达的代次。若它既不支持围栏也不支持可靠查询，旧包可能在挂起后才入账。**队列保证不盲目再发，无法撤回一份已经发出的请求。** 恢复旧副本或跨独立库复用同一代次空间，需要另外的协调措施。[网关接管反例](OUTBOX_PROTOCOL.md#gateway-failover)里，同一份内核快照分别接到完整和落后的账本。两边各自动完成 73 单，落后的同名副本却多记了 38 笔。切换前要先验证上游记录连续性。

连续接管两次会发生什么？[三代 Worker 测试](../tests/test_outbox_interleavings.py)分别让第二代停在同键重放、等待查询和拿到未入账许可后发包这三个位置。每种情况都让三个请求按 6 种顺序到达账本，再按 6 种顺序交付响应。108 种受控时序中，先到的旧请求有可能合法入账，但都只扣一笔，只有第三代能提交本地回执和执行后续步骤。这个枚举只覆盖指定的停顿位置。

**进程重启和从备份恢复要分开处理。** 进程被杀后，SQLite 从已提交的 WAL 继续。恢复到意图提交前的旧备份时，连“这个操作是否发过”都可能丢失。在[本地回档实验](OUTBOX_PROTOCOL.md#local-restore)中，仅仅先执行一个只读任务就足以让代次增加 8。网关保留完整历史，仍多扣 73 笔。恢复前需要隔离写入者，核对独立流水。示例脚本的 [`missing_intents()`](../scripts/local_restore.py) 只核对这批已知支付，检查不通过就不启动调度。它不参与常规进程重启。

### 裁决后怎样继续

`EventStore.review_queue()` 只展示未决项，`pending()` 不会把它们送回调度器。经办人先核实独立证据，再用当前队列代次提交 `Review`。`CONFIRMED` 必须带原回执，正常挂起的未决项都确认后记 `run.reviewed`，等待重新调度。`COMPENSATED` 或 `NOT_APPLIED` 只登记已经核实的外部结论，清完所有未决项后关闭任务。两位复核人竞争同一代次只允许一个提交。命令见[本机复核示例](../examples/README.md#outbox)。

**取消不能被审核撤销。** [Supervisor.cancel](../backend/supervisor.py) 对有外部写入的任务先在一个事务里挂起未决项并记 `run.stop_requested`，再取消并等待子协程。经办人即使确认外部确实扣过钱，也只回填回执。停止请求跨重启保留，最后一项裁决提交后进入 `cancelled`。超过恢复上限产生的停止请求保留 `failed`。与主动取消分开处理的服务停机，仍按未完成任务的正常恢复规则处理。

核实当前代次要看 `review_queue()` 或[执行追踪中的待裁决区域](../frontend/src/views/TraceView.tsx)。`AMBIGUOUS_SIDE_EFFECT` 的事件载荷记录被撤销的发送代次，事件自己的序号才是新的裁决代次。两者不可混用。[人工确认事务的进程测试](../tests/test_outbox_process.py)在提交前后分别强杀经办进程。提交前，原票据和停止决定仍在。提交后，回执和去向必须同时可见。无论哪一种，重启不再扣账。

[浏览器实测](../frontend/e2e/review.spec.ts)走同一条本机路径。[HTTP 集成测试](../tests/test_outbox_api.py)直接提交标记为写操作的任务和不安全的分叉，验证服务端拒绝它们。裁决在另一个有文件权限的进程中完成，网页只读。待裁决时内核结束 SSE，控制台每 5 秒读取一次状态。确认原回执并由可信 Worker 恢复后，页面自动显示完成。即使手工把分叉地址改成扣账步骤，界面也只开放回执之后的纯计算节点，服务端会独立检查检查点。

### 从强杀现场追到数字

[独立支付代理](../scripts/real_llm/payment_proxy.py) 收到网关响应后不立即交给 Worker。[父进程](../scripts/real_llm/payment_experiment.py) 以只读连接确认两份数据库状态，拿自己创建的进程句柄调用 `Popen.kill()`。Windows 上该调用会走 `TerminateProcess`，POSIX 上为 `SIGKILL`。[Python 子进程接口](https://docs.python.org/3.11/library/subprocess.html#subprocess.Popen.kill)

[双进程 HTTP 竞争测试](../tests/test_zombie_http.py) 把旧 Worker 保持在存活状态，停住它已经发出的包或已返回的响应。第二个进程用独立连接接管同一 WAL。恢复响应仍被拦住时先唤醒旧 Worker，这时唯一索引还没有支付回执，旧进程仍然必须被挡住。对不能查单的非幂等工具，恢复进程不会发出新请求，旧包却仍可能迟到入账。因此挂起后还要核查外部最终结果。

[整批强杀](OUTBOX_PROTOCOL.md#batch-kill)同时截住 100 单的所有成功响应，第一个恢复进程也被杀。每个进程只从 WAL 接管，父进程从独立连接验证前两次中断时均无工具回执。第三代恢复后，用[校验器](../scripts/batch_outbox_audit.py)按事件序号切回当时，重建两份库的状态摘要。这里的 288 次中断使用模拟模型，与 Study v3 的 6 次真实 7B 工作流中断分开计数。

[网关进程强杀测试](../tests/test_gateway_process.py) 则把内核留在线上，分别在网关写完流水但事务未提交、事务已提交但响应未送达时终止记账子进程。断开同一类 HTTP 连接后，用新连接读库。前一种情况中金额、代次、流水全部回滚，后一种全部保留。三类契约共 6 种组合。不透明上游在两种情况下都入队，其中一单并未扣账。这里用模拟模型，只测试进程退出和 WAL 恢复，不覆盖机器掉电。

[本地写入失败测试](../tests/test_outbox_storage.py) 在事件、投影和任务头都写入同一未提交事务后，用临时库页数上限触发 `SQLITE_FULL`，或由延迟外键约束在 `COMMIT` 时拒绝提交。两个写入点 × 两种错误 × 三种上游能力共 12 组。准备失败时网关收到 0 次请求。回执写入失败时网关已经入账，换连接恢复后，查单、幂等重放、挂起各走自己的路径，12 组最终均只有一笔入账。页数上限只作用于测试库，没有填满物理磁盘。另有两个经办人同时提交相同回执的测试，只有一人能写入裁决事件。

这组测试还发现，新的管理进程如果从未执行过任务，取消时会沿用它自己连接的 `NORMAL` 设置。修复后在 `run.stop_requested` 插入瞬间读到的 `PRAGMA synchronous` 从 1 变为 2。验证的是写入策略，未模拟整机断电。

在 [Study v3](REAL_LLM_RECOVERY_REPORT.md#study-v3) 里先查 `workers.kill.ledger_before` 和 `local_before`，再按 `payment_proxy` 的请求序号核对 `ledger.operations` 与 `ledger.debits`。本地的 `local.events` 用于重新计算每一个状态哈希。独立的 `model_proxy` 只记录推理，不能拿推理次数代替扣账次数。

## DAG 调度与优先级

```mermaid
flowchart TB
    P["plan"] --> M["metrics · 10"]
    P --> C["change · 9"]
    P --> K["capacity · 8"]
    P --> L["logs · 6"]
    M --> T["triage"]
    C --> T
    K --> T
    L --> T
    T --> I["impact"]
    T --> H["countercheck"]
    I --> V["verify"]
    H --> V
    V --> G["mitigation"]
    G --> W["watch"]
    G --> R["report"]
    W --> R
```

图中数字是 `priority`。四个探针同时就绪且只有一个空槽时，`metrics` 先拿到执行机会。四个探针都提交后，`triage` 才能启动。限流会让最早启动的 `metrics` 最晚完成。`report` 同时依赖 `mitigation` 和 `watch`，两份输出都能作为直接工具输入。

[调度器](../backend/kernel/scheduler.py) 的 `_Run` 将已提交的节点从待执行图中剔除，视其他节点对它们的依赖为已满足。每个运行有独立的 `TopologicalSorter` 和结果集，多个运行共用同一个就绪堆。

```mermaid
flowchart TB
    R["各 DAG 的 get_ready"] --> H["就绪堆"]
    H --> S{"槽与令牌都可用？"}
    S -->|缺槽| F["节点释放后重选"]
    S -->|缺令牌| W["定时唤醒后重选"]
    S -->|是| X["弹出堆顶并执行"]
    X -->|等待且仍有挂起名额| P["parked 让出槽位"]
    P -->|结果可用| G["按唤醒顺序等槽"]
    G -->|不再扣令牌| Y["重新校验缓存"]
    Y --> X
    X -->|成功| D["done 解锁后继"]
    D --> R
    X -->|失败| C["取消并等待同图其余任务"]
```

- `_enqueue()` 压入 `(-priority, sequence, run, node)`。同优先级按就绪顺序。若有 Q 个就绪节点，每次入堆、出堆为 `O(log Q)`。
- `_dispatch()` 在拿到并发槽和令牌时才弹出节点。等待补充令牌期间，新来的高优先级节点能排到前面，已经运行的任务会继续执行。没有优先级老化，持续的高优先级流量可能拖慢低优先级任务。
- [服务默认配置](../backend/config.py) 是 8 个槽、每秒 50 枚令牌、桶容量 12。每次**节点派发**扣一枚，节点内部重试沿用原槽，退避时也占槽。因此这个速率不能当成上游 HTTP 请求数或模型 token 配额。
- `_finish()` 在成功时解锁后继。在异常路径，`Scheduler.run()` 从共享堆移除本图剩余项并等待在途兄弟任务清理，其他运行继续。跨图插队、补充令牌后重选和取消清理见 [test_scheduler.py](../tests/test_scheduler.py)。
- `wait_shared()` 只让本调度器管理的等待者借出槽。挂起时从 `running` 移入 `parked`，保留协程栈，不执行模型、工具或数据库操作。结果发布后，`_schedule()` 先按登记顺序给 `_resuming` 中的续体分配空槽，再调度新节点。`asyncio.shield` 隔离跟随者取消。`_finish()` 区分“仍挂起”和“已取回槽”，避免重复释放。
- 默认 `max_parked = 4 × concurrency`。本机 8 槽对应 32 个可挂起请求，基准 24 槽对应 96 个。`AK_MAX_PARKED=0` 禁止让槽，仍合并同键请求。上限已满时新等待者保留原槽。上限控制内存与公平性的折中，不承诺任意队列都无饥饿。[两个槽位的确定性测试](../tests/test_slot_lending.py) 特意把上限设为 99，100 个同键任务中只有一个访问提供方，其余 99 个挂起，独立任务在首个请求返回前完成。

## 分页与检索

[Execution._prepare()](../backend/kernel/durable.py) 分开构造工具输入和模型上下文。[Tools.execute()](../backend/kernel/tools.py) 从直接依赖的完成事件读取输出，按配置取证、汇总前 90 个字符或核验完整性。模型上下文按规格顺序列出可见祖先。`recall(allowed=...)` 与 `window(order=...)` 共用这个范围，已经完成的并行兄弟不会进入检索统计或推理窗口。恢复同一步骤时沿用首条 `step.started.payload.context`。

[VMM.put()](../backend/kernel/vmm.py) 将每份步骤输出写成 `step.<key>`。L1 存整页，L2 提供未驻留页的首尾摘要，L3 由 `_Archive` 保留非固定页的版本化全文。非固定页在写入时就归档，离开 L1 后无需再写一份全文。`system` 固定驻留，所有固定页加起来超过预算时写入失败。

```mermaid
flowchart TB
    Q["recall 查询"] --> A["首次构建全文索引，写入时增量替换"]
    A --> B["按可见页计算 BM25，取前 k 个"]
    B -->|无结果| M["miss"]
    B -->|已驻留| H["hit，更新访问历史"]
    B -->|冷页| F["fault，按 L3 版本读全文"]
    F --> I{"整页可装入？"}
    I -->|是| E["按需淘汰，再 swap_in"]
    I -->|否| O["保留工作集，仍返回原页"]
    O -->|首选为当前可见冷页| T["按可用预算摘取证据"]
    T --> R["window 组装单次推理文本"]
    H --> R
    E --> R
```

### 置换时看哪个分数

`_admit()` 先选出足够的可淘汰页，确认能装下才执行淘汰。FIFO 按载入时间，LRU 按最近访问时间。`importance` 取下式的低分页，平分时先淘汰较早载入者。

```text
value = importance + 0.08 / (1 + clock - touched) + 0.18 × min(hits, 4) / 4
score = value / max(1, 6 × page.tokens / budget)^0.15
```

普通写入时新页也参与重要性比较，分低时可直接留在冷层。显式召回时优先尝试装入，请求中排名更高的已选页受到保护。候选页排序最多约为 `O(F log F)`，F 为驻留页数。`importance` 控制驻留，和决定运行先后的 `priority` 各自独立。

### 召回、整页保留和推理可见怎样区分

[terms() 和 TermIndex.rank()](../backend/kernel/retrieval.py) 使用 NFKC 和大小写折叠。文档建单字与双字汉字索引，连续多字查询取双字，单字查询保留单字。每个 VMM 视图在首次有效查询时为当前页版本构建全文倒排索引，随后更新时替换旧词频。计算文档数、平均长度及词频文档数时只纳入可见集合。BM25 参数为 `k1=1.2` 和 `b=0.75`，查询去重，同分按页键排序。L2 摘要仍用于压缩存储，首尾之外的目标与干扰项现在能共同排序。首次建索引要读全文，跨视图重建也有成本。

```python
from backend.kernel.vmm import VMM

vm = VMM(32, "fifo")
vm.put("system", "规则")
vm.put("working", "现在")
large = vm.put("big", "首" * 60 + "独特中段标记" + "末" * 60)
assert vm.recall("中段标记") == [large]
assert vm.context() == "规则\n现在"
assert (vm.stats()["faults"], vm.stats()["swap_ins"]) == (1, 0)
view = vm.window("中段标记", large)
assert view.excerpt_key == "big" and "中段标记" in view.text
assert "现在" not in view.text and "现在" in vm.context()
```

这个例子中，`recall()` 找到中段原文，记一次缺页。整页装不下，`swap_ins` 仍为零。[evidence_excerpt()](../backend/kernel/excerpt.py) 按剩余预算选取查询附近的原文。`window()` 先留固定页，再尝试取当前版本、仍可见且没有驻留的首选页摘录，最后按顺序填入装得下的普通驻留页。它不改 `context()` 或 L1。执行器记录 `memory.excerpt`，可以核对实际提交的文本和取用量。

[内存独立实验](CHAOS_BENCHMARK_REPORT.md) 每种策略做 500 次探测，其中 22 次超长报告无法整页保留，22 次均在请求窗口看到答案。只有命中页键和答案才算召回正确。推理可见只说明输入中出现了答案，无法证明模型会答对。边界测试见 [索引](../tests/test_retrieval.py)、[摘录](../tests/test_excerpt.py) 和 [窗口](../tests/test_context_windows.py)。

预算约束 L1 与单次窗口使用的估算页 token 数。拼接分隔符、提示词、角色和工具证据仍有额外开销，完整的 [Request.message](../backend/providers/base.py) 可能超过页预算。

## 语义缓存与回执的一致性

在 [Effects.model()](../backend/kernel/effects.py) 里，检查本步回执排在路由和缓存之前。回执回答“这一步已经得到过什么结果”，缓存判断“这一次能否复用别的请求的结果”。

```mermaid
flowchart TB
    A{"已有本步模型回执？"}
    A -->|有| B["直接读取原回执"]
    A -->|无| C["Router.choose 选档"]
    C --> D{"显式模型故障？"}
    D -->|有| F["调用 Provider"]
    D -->|无| E{"允许等待在途请求？"}
    E -->|是| S["cache.wait · 可让槽，等待发布"]
    S --> R["持槽后查 TTL、淘汰与写入代次"]
    E -->|否| J{"常规已完成条目查找"}
    R -->|同一精确键且同一代| H["cache.hit 与零费回执"]
    R -->|失效或仅为相似请求| J
    J -->|命中| H
    J -->|未命中且无同键生产者| F
    H --> K["释放路由探测名额"]
    F -->|成功| P["先提交 llm.completed"]
    P --> W["写缓存，唤醒等待者"]
    F -->|失败| L["唤醒重选，按策略重试或结束"]
```

[SemanticCache](../backend/kernel/cache.py) 在单进程内做词面近似匹配。没有向量服务。具体检查顺序如下。

1. **隔离范围。** 精确键为 `(scope, version, normalized_prompt)`。`scope` 来自 `RunSpec.cache_scope`，默认 `local`。`version` 是 `[provider.version, tier, agent, context, tool_result]` 的摘要。角色、档位、上下文或工具证据变化都会阻断旧结果。不同运行默认可以共享缓存，调用方要自行区分租户范围。
2. **精确命中。** `_normalize()` 处理 NFKC、空白和尾部标点。路径、代码、含汉字的标识符和大小写敏感的单位保留大小写。默认容量 256，写入后 300 秒过期。读取更新 LRU，不续期。
3. **相似命中。** 完整指令只剥离首尾礼貌语，要求有序核心相同。`_facts()` 比较有序数字、比较符和单位。`_nearest()` 在同组内按字符三元组的 Dice 系数排序，允许区间为 `[0.70, 1)`，同分优先最近使用项。不同文本即便三元组集合完全相同也不认作近似命中。单个小写英文词另有 0.90 下限、长度差和否定词保护。`AK_CACHE_THRESHOLD=1` 可关闭近似匹配。详见 [test_cache.py](../tests/test_cache.py)。
4. **单飞与提交。** `reserve()` 只对同一规范化精确键共享在途结果。生产者先提交模型回执，再 `publish()`。跟随者有自己的零费回执。作用域、版本和有序核心均相同，且事实与相似度门槛通过的礼貌变体可延后查找。`_warming` 只记录可以等待谁，不能提供答案。变体必须重走普通查找。等待前不登记自己为生产者，可避免两个未命中请求相互等待。
5. **取回槽再判定。** `_expire()` 先清过期项。只有 `_entries.get(key) is result` 才算同代合流。等待期间即使原键被相同对象覆盖，新的 `_Entry` 仍属于不同写入。失效时重新检查在途请求或当前缓存，必要时重选生产者。显式模型故障绕开缓存，未成功的生产者在 `finally` 唤醒等待者。测试见 [test_singleflight.py](../tests/test_singleflight.py)。

精确查找主要是字典访问，近似查找最坏仍需扫描组内候选并做集合运算。跨进程没有合流，重启会清空缓存。按概率注入的模型故障只会在实际调用提供方时发生。对比让槽、合流和故障预算时，须同时看总调用、重复成功次数与费用。

## 模型路由、退避与半开熔断

[Router.choose()](../backend/kernel/router.py) 按输入特征给两档模型排序。执行器传入 `d = max(0, 节点深度 - 1)`，根节点深度为 0，`t` 是是否带工具的 0 或 1。`L` 是提示词字符数，`H` 为前 4096 个字符的经验熵。

```text
score = min(1, 0.20 × min(d, 3) + 0.15 × min(t, 4)
             + 0.40 × min(L / 2048, 1) + 0.25 × min(H / 6, 1))
```

[router.py](../backend/kernel/router.py) 根据意图修正基础分。推理类取 `max(score, 0.60 + 0.2 × score)`，工具数不超过 1 的提取类取 `min(score, 0.45)`。最终分数保留六位小数，默认达到 `0.50` 优先 `strong`。[支付网关录制](../frontend/src/data/traces/05763c5beb9f5946a38a52e97cce1f4c.json) 的 `triage` 为 0.703958，`impact` 为 0.712275，均选 `strong`。`watch` 为 0.450000，选 `fast`。若 `strong` 输入、输出单价均不高于 `fast` 且至少一项更低，自动路由也优先 `strong`。首选不可用时尝试另一档。手动指定 `tier` 会锁定这一档。

```mermaid
flowchart TB
    I["Router.choose 计算分数"] --> O{"手动指定档位？"}
    O -->|是| S["只检查指定档位"]
    O -->|否| A["按阈值和单价排序"]
    S --> C{"首选可用？"}
    A --> C
    C -->|是| D["返回 Decision 和代次"]
    C -->|否| B{"有可用备选？"}
    B -->|有| D
    B -->|无| W["NoRouteAvailable"]
    W --> T["circuit.open 后检查重试预算"]
```

每档各有一个 `CircuitBreaker`，同档所有端点共用健康状态。正常调用成功会清零连续失败次数，默认连续失败三次触发熔断。冷却到期后进入半开状态，最多允许一个在途探测，探测失败会重新开始冷却。

```mermaid
stateDiagram-v2
    [*] --> closed
    closed --> open : 连续失败 3 次
    open --> half_open : 冷却到期
    half_open --> probing : acquire
    probing --> closed : success
    probing --> open : failure
    probing --> half_open : release
```

图中的 `probing` 在 `snapshot()` 里表示为 `state=half_open` 且 `probe_in_flight=true`。`Decision.epoch` 记录获取名额时的代次。熔断打开、探测成功或释放都会推进代次，旧请求迟到的结果不能关闭当前熔断器。缓存命中和请求取消都调用 `release()`，释放后无需再等一轮冷却。[并发探测测试](../tests/test_router.py) 让一个探测占住 `fast`，验证另外 32 个请求都转向 `strong`，再取消探测并重新申请。

没有候选档位时，`Effects._route()` 写入 `circuit.open` 并退避。可重试的工具或模型错误也由 `_backoff()` 安排等待，时长为 `min(cap_ms, base_ms × 2^(attempt-1))`。首次调用计入尝试次数，恢复上限单独按运行计数。以下取 [Settings.build_runtime()](../backend/config.py) 的服务配置。

| 模式 | 每项操作最多尝试 | 退避起点 / 上限 | 熔断冷却 | 每运行最多恢复 |
| --- | ---: | --- | --- | ---: |
| 模拟器 | 4 次 | 40 / 1000 ms | 0.2 秒 | 4 次 |
| 兼容 HTTP 端点 | 5 次 | 400 / 6000 ms | 4 秒 | 4 次 |

[Simulator.complete()](../backend/providers/simulator.py) 依据演练证据和角色生成文本，种子控制延迟。[OpenAICompatibleProvider.complete()](../backend/providers/openai_compatible.py) 按档位轮转端点，每次执行至多发一个非流式 `/chat/completions` 请求，传递 `Idempotency-Key`。429 可重试，401 或 403 以 `authentication` 直接结束。有效响应优先取上游用量，缺失的计数分别估算。端点选择与错误处理可用 [模拟 HTTP 测试](../tests/test_openai_compatible.py) 验证。

**核账先看事件。** `Effects._usage()` 将单价折算为整数 `cost_nano`，十亿单位等于一美元。带有效用量的失败回复也能产生费用。缓存命中将新增用量与费用记零，另记 `saved_tokens`。`baseline_nano` 把原用量按 `strong` 估算，包括缓存返回的用量。回执复用不会再写一份 `llm.completed`。这些是配置单价下的估算，单价见 [环境变量示例](../.env.example)。

## 时间旅行与分支隔离

带有外部写入的父任务多一道约束。`EventStore.fork()` 读取目标步骤开始前的检查点，逐一确认所有标记写操作都已完成。即使某个并行兄弟没有依赖边，只要当时仍在途，也拒绝这次分叉。继承已完成的前缀不会在新运行里重新发包。浏览器的 [safeCheckpoint](../frontend/src/traceUtils.ts) 与 [projectFork](../frontend/src/sim/fork.ts) 同样拦截这些检查点。

在 [EventStore.fork()](../backend/kernel/store.py) 中，父运行须已结束，目标必须有自己的 `step.started`。因此已失败的运行也能从有输入检查点的步骤分叉。仅继承的步骤没有自己的输入检查点。

```mermaid
flowchart TB
    A["A 已完成 9 步"] --> C["mitigation 输入检查点"]
    C --> U["A 读取旧版可切回的证据"]
    U --> V["A 恢复提交后继续执行"]
    V --> R["A 建议小流量回滚"]
    C -.->|父运行结束后创建 B| F["新 ID 与独立命名空间"]
    F --> I["9 条 step.inherited"]
    I --> M["B 修改审批证据"]
    M --> W["重新执行 mitigation、watch、report"]
    W --> B["B 建议暂不变更"]
```

1. `fork_seq` 保存父运行的 `step.started.seq_id`。对应输入检查点等于 `replay(parent, through=fork_seq - 1)`。切点看的是当时已提交的状态，连当时正在运行的并行兄弟也必须重新调度。
2. [ForkRequest.apply()](../backend/models.py) 保持原 DAG，按请求修改目标提示词、档位或工具结果。父运行的一次性注入列表会被清空或替换，概率故障配置和种子保留。
3. `VMM.restore(..., namespace=子运行ID)` 校验镜像和引用版本后，在 `SAVEPOINT vmm_copy` 保护下把已有归档页复制到新命名空间。父运行后来写入的版本不会混入。恢复非法镜像和复制失败的回滚见 [test_vmm_restore.py](../tests/test_vmm_restore.py)。
4. 已完成输出写成子运行自己的 `step.inherited`，通过 `inherited_from` 和 `source_seq` 指回来源，新增费用为零。其余步骤重新调度，仍可在同一 `Runtime` 命中共享缓存。父子各有独立事件链和账本。

在工作台比较费用时，[ForkLab.tsx](../frontend/src/views/ForkLab.tsx) 可只统计 A 从 `fork_seq` 起的事件，与 B 新产生的费用对照。若选择 A 的整条链，差额还包含 B 已继承的工作。父运行保持原样和失败运行修复见 [test_durable.py](../tests/test_durable.py)。

## SSE 断线续读与可观测性

[main.stream_events()](../backend/main.py) 从已提交事件表追尾。一个运行的原始记录、浏览器的事件流和离线回放读取同一份数据。

```mermaid
sequenceDiagram
    participant UI as useTrace
    participant API as FastAPI
    participant DB as EventStore
    UI->>API: GET /api/runs/{id}
    API-->>UI: 规格、状态、events、spans、head_seq
    UI->>API: 未结束时订阅 events?after=head_seq
    API->>DB: 查询本运行游标之后的事件
    DB-->>API: 按 seq_id 排序，每批至多 128 条
    API-->>UI: SSE 消息 id 为 seq_id
    UI->>API: 合并通知后重新读取运行详情
    opt 连接中断后重连
        UI->>UI: 关闭旧流，有限退避
        UI->>API: 重新 GET 运行详情
        API-->>UI: 返回最新已读 head_seq
        UI->>API: 新建 EventSource，after 取该序号
    end
    API-->>UI: 到达终态且读完链头，发送 end
    UI->>API: 关闭订阅并刷新最终详情
```

```sql
SELECT seq_id, step, kind, input_tokens, output_tokens, cost_nano
FROM events
WHERE run_id = :run_id AND seq_id > :after
ORDER BY seq_id LIMIT 128;
```

上面是便于核账的精简查询。`:after` 取 `max(after, Last-Event-ID)`，默认从 0 开始。消费端按已处理的序号续读，不能用已收到的条数代替游标。满批时立即继续，未满时约每 80 ms 检查一次，长连接约每 10 秒发一条保活注释。[重连测试](../tests/test_api.py) 覆盖跨批、全局序号跳跃和两个游标大小互换。

- [hooks.ts](../frontend/src/hooks.ts) 的 `useTrace()` 把消息作为刷新通知，约 100 ms 合并一次请求。连接失败会关闭流并退避，先补读完整详情，再按已读链头另建流。5 秒看门狗处理静默卡住的连接。服务端还支持来自其他客户端的 `Last-Event-ID`。详情每次重建 spans，长运行会有重复传输开销。见 [断线测试](../frontend/e2e/reconnect.spec.ts)。
- [telemetry.py](../backend/telemetry.py) 的 `derive_spans()` 把步骤尝试作为父区间，区分工具、推理、缓存等待和退避。硬中断后按恢复前最后一条已知事件收尾。继承步骤耗时和新增费用均为零。[Waterfall.tsx](../frontend/src/components/Waterfall.tsx) 支持 `F` 聚焦，`0` 复位，`N` / `Shift+N` 按日志顺序定位失败，按住 `Alt` 滚动缩放。见 [导航测试](../frontend/e2e/waterfall-nav.spec.ts)。
- 总览走另一条读取路径。`useFleet()` 轮询 `/api/runtime` 和 `/api/runs`。[Fleet.sample()](../backend/fleet.py) 从全局游标增量累计，速率取最近一秒。总览的 `llm_calls` 对应 `llm.started`，压测报告中的实际模型调用数还要扣掉 `cache.hit`。
- `GET /api/runs/{id}/verify` 做完整回放校验。`GET /api/runs/{id}/trace.json` 导出按步骤分轨、以微秒计时的 Chrome Trace。原始事件、运行详情和分支对比可含上下文、提示词与证据。区间导出省去了这些正文，仍会保留名称等元数据。核账断言见 [test_telemetry.py](../tests/test_telemetry.py)。

## 工作台的数据来源

[App.tsx](../frontend/src/App.tsx) 仅在本机地址且查询参数为 `local=1` 时启用实时模式。[data.ts](../frontend/src/data.ts) 将本机 API 默认指向 `127.0.0.1:8000`。先确认工作台上的数据来源，再解读结果。

| 操作 | 实际执行路径 | 能验证什么 |
| --- | --- | --- |
| 静态总览、追踪与预设分支 | [record()](../scripts/export_demo.py) 跑 Python 模拟器，导出 15 次运行和 3 条预设分支 | 录制时发生的事件、费用与分支结果 |
| 真实 7B 强杀续传实证 | [RealRecovery.tsx](../frontend/src/views/RealRecovery.tsx) 直接读取[独立归档](../backend/chaos/real_llm_recovery.json) | 一轮本机 Qwen 实验的 21 次推理、父进程强杀、代理计数及分叉。静态站和单文件都能导出，切换滑块不会重跑模型 |
| 副作用围栏与崩溃窗口 | [OutboxLab.tsx](../frontend/src/views/OutboxLab.tsx) 读取[实机流水](../backend/chaos/real_llm_outbox.json)和[多轮汇总](../backend/chaos/outbox_results.json) | `#/outbox` 切换上游能力、故障窗口和对照基线。[逐轮图](../frontend/src/views/outbox/RoundChart.tsx)按种子定位，正数表示 v3 耗时更长。选择幽灵写入后，[单笔流水](../frontend/src/views/outbox/WorkerRace.tsx)会显示网关最终流水与内核接纳的回执。即便在本机模式也只查归档，导出保留原始 JSON 字节 |
| 静态模式修改分支参数 | 若与预设完全一致就加载录制，否则走 [projectFork()](../frontend/src/sim/fork.ts) | 假定父请求缓存已热，略去随机故障和后台排队。预览无有效事件哈希，不写入 SQLite |
| 版本与调度对照 | [publish_comparisons.py](../scripts/publish_comparisons.py) 核对逐任务存档并生成 [tuning.json](../frontend/src/data/tuning.json) | 版本对照、调优批次和独立复测使用各自的种子与分母，不随滑块变化 |
| 静态混沌实验室 | 初始加载已发布的基准摘要，调整参数并运行后调用 [simulateChaos()](../frontend/src/sim/chaos.ts) | 基于估算用量、分页与延迟的浏览器推演，不能据此推断本机 WAL 性能 |
| 本机新建运行或分支 | `POST /api/runs` 或 `POST /api/runs/{id}/fork` | Python 调度、数据库提交、回放和 SSE。是否调用外部模型取决于 Provider 配置 |
| 本机启动压测 | [Supervisor._benchmark()](../backend/supervisor.py) 在独立线程使用新的事件循环、数据库和模拟器 | 重新测量三组执行器，不会使用交互运行的模型密钥，也不会写入交互运行历史 |

逐轮图默认画线性差值。若少数慢轮压扁了其他柱子，可打开「放大小差值」。对毫秒差值 $d$，纵坐标按 $\mathrm{sgn}(d)\ln(1+|d|)$ 缩放，正负共用同一上限。坐标标签反算回毫秒，表格始终展示原始数值。点选任一柱子后，可用左右键逐轮核对。[浏览器测试](../frontend/e2e/outbox.spec.ts)直接把每根柱子的方向、高度与归档内两组整数微秒差对照。

### v2 · 沿真实调用链核对一次强杀

[父进程](../scripts/real_llm/experiment.py) 启动临时 llama.cpp 与独立的[计数代理](../scripts/real_llm/service.py)。[子进程](../scripts/real_llm/worker.py) 把两个模型档位接到同一个本地 Qwen 服务。第四步的写事务中，只有写进程看得到尚未提交的 `llm.started`。外部读连接确认前三张模型回执和第四张工具回执后关闭。父进程终止自己拥有的写进程，随后由新进程恢复。这个屏障只存在于实验子类中。

读[v2 实测报告](REAL_LLM_RECOVERY_REPORT.md#study-v2)时，先对照 `workers.kill.receipts` 与 `runs.case.events`，再用操作键把 `proxy` 请求和非缓存回执一一对应。用 `python -m scripts.run_real_llm_recovery --verify` 在没有 GPU 的机器上核对记录。需要替换业务层时，可对照[研究与 SQL 两种插件](../examples/README.md)找出任务图、工具和模型适配器的职责。

### 在本机观察一次恢复

[项目首页](../README.md) 提供一键启动方式。若要单独调试前后端，在仓库根目录打开两个终端。第一个使用已装好依赖的 Python 环境。以下 PowerShell 命令强制离线，使用独立演练库。

```powershell
$env:AK_PROVIDER = "simulator"
$env:AK_DB = "var/walkthrough.db"
python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000
```

第二个终端使用 [前端要求的 Node.js 版本](../frontend/package.json)，首次安装依赖后启动开发服务。

```sh
npm --prefix frontend ci
npm --prefix frontend run dev
```

打开 [本机工作台](http://127.0.0.1:5173/?local=1#/overview)，新建“支付网关延迟突增”，保留“注入演示故障”。在执行追踪中选择 `mitigation`，检查两次步骤尝试是否只有一份模型费用。待运行完成，在时间旅行中从该步骤覆盖工具结果为“尚未取得审批，暂缓回滚”，创建分支 B。对照两份报告和继承步骤数。去掉 `?local=1` 即可回到静态回放。[本机端到端测试](../frontend/e2e/live.spec.ts) 还覆盖了取消与新压测。

### 怎样读压测结果

[run_experiment()](../backend/chaos/experiment.py) 将同一批工作流依次交给三个执行器。[两个基线](../backend/chaos/baselines.py) 都使用完整祖先上下文和 `strong` 档。Naive-Runner 遇错即停，Standard-Retry 支持退避但在工作进程丢失时从头运行。内核组使用分页、分档路由、共享缓存与持久回执。组间费用、成功率和延迟同时受这些因素影响，不能凭三组差值单独推算某一模块的收益。

[Injector.at()](../backend/chaos/injector.py) 按种子、步骤、故障类型和尝试序号抽取故障。相同坐标的抽样可重复，缓存命中、提前停止或重跑会改变实际到达的坐标。这里的 `worker_kill` 是在提交边界抛出 `WorkerKilled`，与前面的双次子进程终止测试分开解读。

[统计实现](../backend/chaos/metrics.py) 从本组批量提交开始计算延迟，包含排队和恢复。全部任务 P95 会包含提前失败的任务，比较成功体验时看 `success_p95`。内核组在计时结束后逐条回放、执行 SQLite `quick_check`，并对照模拟器和工具计数。压测文件库使用 `EventStore` 的默认 `NORMAL` 同步设置，服务和双次终止测试使用 `FULL`。换一台机器或切换同步设置都可能改变耗时。

可运行以下测试复核 100 个任务的三组对照、SSE 续读和模拟器录制。原始结果及分母说明见[混沌压测报告](CHAOS_BENCHMARK_REPORT.md)。

```sh
python -m pytest -q tests/test_experiment.py tests/test_api.py tests/test_demo.py
python -m pytest -q tests/test_singleflight.py tests/test_slot_lending.py tests/test_process_recovery.py
python -m scripts.verify_benchmark
python -m scripts.verify_recordings
python -m scripts.publish_comparisons
```
