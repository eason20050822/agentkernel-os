# AgentKernel-OS 系统架构与源码导读

支付网关的 P95 延迟从 182 ms 升到 846 ms，发布记录显示连接池上限从 100 降到了 40。负责评估回滚的 `mitigation` 已经拿到模型回复，进程在提交步骤时退出。**重启后还要调一次模型吗？**

先查这个步骤的 `llm.completed` 是否已经提交。若已提交，运行时直接读出结果，补做步骤提交。若只有 `llm.started`，本地无法确认上游是否完成，下一次请求要沿用原操作键。这个区别贯穿整个内核。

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
    EFF --> POOL["Router 与缓存"]
    EFF --> ADP["Tools / Provider"]
    EFF --> STORE
    MEM --> DB[("SQLite · 日志和归档")]
    STORE --> DB
    DB --> OBS["事件流 · 时间线 · 总览"]
```

[main.py](../backend/main.py) 的 `POST /api/runs` 接收场景参数或完整 `RunSpec`。前者交给 `scenario()` 展开，后者允许自定义 DAG。[models.py](../backend/models.py) 的 `RunSpec.valid_graph()` 在执行前检查步骤数、重复键、未知依赖、环、固定页预算和故障目标。服务先用 `EventStore.create()` 写入初始记录，再由 [Supervisor.start()](../backend/supervisor.py) 启动后台任务。HTTP 202 只表示已受理。

| 生命周期 | 内容 | 重启后如何处理 |
| --- | --- | --- |
| SQLite 文件 | 运行规格、事件、投影、输入检查点、内存镜像和页版本 | 初次启动待执行任务，对中断任务校验日志后续跑 |
| 同一个 `Runtime` | 就绪堆、令牌桶、模型连接池、熔断器和缓存 | 全部重新建立，已提交回执仍可复用 |
| 一次 `Execution` | 节点、祖先集合、深度和故障配置 | 从规格重建，无需序列化协程栈 |

[durable.py](../backend/kernel/durable.py) 的 `Runtime._active` 在本实例内拒绝重复执行。服务按**一个数据库对应一个调度进程**设计。SQLite 可以串行化写事务，无法协调两个独立调度器在事务外发起的模型请求。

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
    state exit <<choice>>
    running --> exit
    pending --> exit
    crashed --> exit
    exit --> failed : run.failed
    exit --> cancelled : run.cancelled
```

菱形汇合了三种未结束状态都允许的失败和取消路径。`running → running` 是硬中断恢复的关键。进程消失前未必能写入崩溃事件。启动时 `lifespan()` 扫描 `EventStore.pending()`，其中包括 `pending`、`running` 和 `crashed`。初次启动走 `run.started`，后两种由 `Runtime._begin()` 先做完整回放，再检查恢复上限。用户主动取消会写 `run.cancelled`。服务关闭时 `Supervisor.shutdown()` 只取消后台协程，未完任务留待重启。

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

**保证止于已提交的回执。** 若外部服务已处理请求、本地还没提交回执就断开，恢复时可能重发。[Effects.tool() 和 Effects.model()](../backend/kernel/effects.py) 为同一操作沿用 `run_id:step:tool` 或 `run_id:step:llm`。外部写操作需要接收端按键持久去重，跨端点重试还要共享去重记录。这里的真实 Kill 验证了文件 WAL 上的两个进程故障窗口。工具与推理仍用本地适配器，测试未覆盖整机断电或远程扣费。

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
    X -->|成功| D["done 解锁后继"]
    D --> R
    X -->|失败| C["取消并等待同图其余任务"]
```

- `_enqueue()` 压入 `(-priority, sequence, run, node)`。同优先级按就绪顺序。若有 Q 个就绪节点，每次入堆、出堆为 `O(log Q)`。
- `_dispatch()` 在拿到并发槽和令牌时才弹出节点。等待补充令牌期间，新来的高优先级节点能排到前面，已经运行的任务会继续执行。没有优先级老化，持续的高优先级流量可能拖慢低优先级任务。
- [服务默认配置](../backend/config.py) 是 8 个槽、每秒 50 枚令牌、桶容量 12。每次**节点派发**扣一枚，节点内部重试沿用原槽，退避时也占槽。因此这个速率不能当成上游 HTTP 请求数或模型 token 配额。
- `_finish()` 在成功时解锁后继。在异常路径，`Scheduler.run()` 从共享堆移除本图剩余项并等待在途兄弟任务清理，其他运行继续。跨图插队、补充令牌后重选和取消清理见 [test_scheduler.py](../tests/test_scheduler.py)。

## 分页与检索

[Execution._prepare()](../backend/kernel/durable.py) 通过两条路径构造输入。**工具输入**从直接依赖的完成事件读取，[Tools.execute()](../backend/kernel/tools.py) 可读取预设证据、聚合每项依赖的前 90 个字符或核验依赖是否齐全。**模型上下文**只取固定的 `system` 和仍在 L1 的祖先页，按规格里的顺序拼接。并发兄弟即使先提交也不会直接进入这段文本。恢复同一步骤时，沿用首条 `step.started.payload.context`，避免换页改变重试输入。

[VMM.put()](../backend/kernel/vmm.py) 将每份步骤输出写成 `step.<key>`。L1 存整页，L2 提供未驻留页的首尾摘要，L3 由 `_Archive` 保留非固定页的版本化全文。非固定页在写入时就归档，离开 L1 后无需再写一份全文。`system` 固定驻留，所有固定页加起来超过预算时写入失败。

```mermaid
flowchart TB
    Q["recall 查询"] --> A["BM25 排序 L1 与 L2"]
    A --> B{"候选少于 k？"}
    B -->|是| C["补查仍未命中的压缩页全文"]
    C --> D["追加候选，取前 k 页"]
    B -->|否| D
    D -->|无结果| M["miss"]
    D -->|已驻留| H["hit，更新访问历史"]
    D -->|冷页| F["fault，按 L3 版本读全文"]
    F --> I{"能装入整页？"}
    I -->|是| E["按需淘汰，再 swap_in"]
    I -->|否| O["保留当前工作集"]
    E --> R["返回原文"]
    O --> R
    H --> R
```

### 置换时看哪个分数

`_admit()` 先选出足够的可淘汰页，确认能装下才执行淘汰。FIFO 按载入时间，LRU 按最近访问时间。`importance` 取下式的低分页，平分时先淘汰较早载入者。

```text
score = 0.7 × importance + 0.2 / (1 + clock - touched) + 0.1 × min(hits, 4) / 4
```

普通写入时新页也参与重要性比较，分低时可直接留在冷层。显式召回时优先尝试装入，请求中排名更高的已选页受到保护。候选页排序最多约为 `O(F log F)`，F 为驻留页数。`importance` 控制驻留，和决定运行先后的 `priority` 各自独立。

### 为什么召回正确却看不到证据

`_terms()` 先做 NFKC 归一化和大小写折叠。文档中的汉字同时按单字和相邻双字建词，连续多字查询取双字，单字查询保留单字。`_rank()` 在本轮文档集合上计算 BM25，参数为 `k1=1.2`、`b=0.75`。查询词去重，同分按页键排序。重复词有收益，文档长度参与归一化。

```python
from backend.kernel.vmm import VMM

vm = VMM(4, "fifo")
vm.put("system", "规则")
vm.put("working", "现在")
large = vm.put("big", "首" * 60 + "独特中段标记" + "末" * 60)
assert vm.recall("中段标记") == [large]
assert vm.context() == "规则\n现在"
assert (vm.stats()["faults"], vm.stats()["swap_ins"]) == (1, 0)
```

查询词藏在长文中段，首尾摘要找不到，第二轮全文扫描找到了原页。该页大于可用预算，`recall()` 仍把整页交给调用者，`_prepare()` 构建上下文时只会看到实际驻留的页。因此 `recalled` 中出现页键、发生 `fault`、完成 `swap_in` 是三个不同的观察点。

另一个边界在首轮排序。若 `k=1` 且一条同服务巡检记录已经匹配，冷页中段的准确值可能根本没机会进入第二轮。每次查询要重新分词和评分，补查可能遍历全部未命中的压缩页，补查结果排在首轮之后，不会与首轮共同重排。[独立内存实验](../backend/chaos/memory_bench.py) 因而分别统计 L1 命中、目标页与答案同时正确、检索后答案仍驻留。更多边界见 [test_vmm.py](../tests/test_vmm.py)。

预算只约束 L1 页的[估算 token 数](../backend/kernel/tokens.py)。提示词、角色和工具证据还会进入 [Request.message](../backend/providers/base.py)，完整请求可能超过该预算。

## 语义缓存与回执的一致性

在 [Effects.model()](../backend/kernel/effects.py) 里，检查本步回执排在路由和缓存之前。回执回答“这一步已经得到过什么结果”，缓存判断“这一次能否复用别的请求的结果”。

```mermaid
flowchart TB
    A{"已有本步模型回执？"}
    A -->|有| B["直接读取原回执"]
    A -->|无| C["Router.choose 选档"]
    C --> D{"本步骤有显式模型故障？"}
    D -->|有| F["调用 Provider"]
    D -->|无| E{"同一范围和版本下命中？"}
    E -->|否| F
    E -->|是| H["记录 cache.hit，释放路由"]
    H --> K["llm.completed 记零费"]
    F -->|成功| P["写入 llm.completed"]
    P --> W["提交后写入缓存"]
    F -->|失败| L["llm.failed 后重试或结束"]
```

[SemanticCache](../backend/kernel/cache.py) 在单进程内做词面近似匹配。没有向量服务。具体检查顺序如下。

1. **隔离范围。** 精确键为 `(scope, version, normalized_prompt)`。`scope` 来自 `RunSpec.cache_scope`，默认 `local`。`version` 是 `[provider.version, tier, agent, context, tool_result]` 的摘要。角色、档位、上下文或工具证据变化都会阻断旧结果。不同运行默认可以共享缓存，调用方要自行区分租户范围。
2. **精确查找。** `_normalize()` 统一全半角、大小写、部分空白和尾部标点。默认容量 256，TTL 从最近写入起算 300 秒。读取更新 LRU 顺序，不会延长有效期。
3. **近似查找。** `_nearest()` 按最近使用顺序扫描候选，以字符三元组集合的 `2 × 交集大小 / 两集合大小之和` 评分。默认接纳区间为 `[0.9, 1)`，同分取最近使用者。不同字符串碰巧有相同三元组集合时会被拒绝。`AK_CACHE_THRESHOLD=1` 仅启用归一化精确匹配。
4. **敏感差异。** 少于四字符或命中否定词规则的文本不做近似匹配。`_facts()` 对照有序数字、比较符和相邻单位。测试中的“请分析生产环境最近的部署错误并汇总原因”可以复用去掉“请”的版本，`24 ms` 改为 `24 s` 则不行。规则仍可能漏掉语义变化，详见 [test_cache.py](../tests/test_cache.py)。

精确查找主要是字典访问，近似查找最多扫描整个缓存并做集合运算。并发冷请求可能同时发出，进程重启会清空缓存。显式注入模型故障的步骤会绕过缓存查找，按概率抽取的模型故障只在真正调用 Provider 时才有机会出现。

## 模型路由、退避与半开熔断

[Router.choose()](../backend/kernel/router.py) 按输入特征给两档模型排序。执行器传入 `d = max(0, 节点深度 - 1)`，根节点深度为 0，`t` 是是否带工具的 0 或 1。`L` 是提示词字符数，`H` 为前 4096 个字符的经验熵。

```text
score = min(1, 0.20 × min(d, 3) + 0.15 × min(t, 4)
             + 0.40 × min(L / 2048, 1) + 0.25 × min(H / 6, 1))
```

得分四舍五入到六位小数，达到 0.55 优先 `strong`。支付网关示例中的 `triage` 得 0.519792，首选 `fast`，下一层 `impact` 得 0.561374，首选 `strong`。若 `strong` 的输入、输出单价均不高于 `fast` 且至少一项更低，自动路由也优先 `strong`。首选不可用时尝试另一档。手动指定 `tier` 会严格锁定这一档。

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
3. `VMM.restore(..., namespace=子运行ID)` 只读取镜像引用的归档版本，再把对应页复制到新命名空间。父运行后来写入的页或同名新版本不会混入。代价是复制切点已有的归档内容。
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
        UI->>API: 携带 Last-Event-ID
        API->>DB: 取两个游标的较大值继续读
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

- [hooks.ts](../frontend/src/hooks.ts) 的 `useTrace()` 把消息作为刷新通知，约 100 ms 合并一次请求。`bundle()` 每次读取完整事件并重新生成时间线，长运行要承担重复传输和计算成本。
- [telemetry.py](../backend/telemetry.py) 的 `derive_spans()` 将步骤尝试作为父区间，工具、模型和退避作为子区间。硬中断后在恢复前最后一条已知事件处收尾，避免把停机时间记入调用。费用记在调用上，继承步骤耗时和费用均为零。
- 总览走另一条读取路径。`useFleet()` 轮询 `/api/runtime` 和 `/api/runs`。[Fleet.sample()](../backend/fleet.py) 从全局游标增量累计，速率取最近一秒。总览的 `llm_calls` 对应 `llm.started`，压测报告中的实际模型调用数还要扣掉 `cache.hit`。
- `GET /api/runs/{id}/verify` 做完整回放校验。`GET /api/runs/{id}/trace.json` 导出按步骤分轨、以微秒计时的 Chrome Trace。原始事件、运行详情和分支对比可含上下文、提示词与证据。区间导出省去了这些正文，仍会保留名称等元数据。核账断言见 [test_telemetry.py](../tests/test_telemetry.py)。

## 工作台的数据来源

[App.tsx](../frontend/src/App.tsx) 仅在本机地址且查询参数为 `local=1` 时启用实时模式。[data.ts](../frontend/src/data.ts) 将本机 API 默认指向 `127.0.0.1:8000`。先确认工作台上的数据来源，再解读结果。

| 操作 | 实际执行路径 | 能验证什么 |
| --- | --- | --- |
| 静态总览、追踪与预设分支 | [record()](../scripts/export_demo.py) 跑 Python 模拟器，导出 15 次运行和 3 条预设分支 | 录制时发生的事件、费用与分支结果 |
| 静态模式修改分支参数 | 若与预设完全一致就加载录制，否则走 [projectFork()](../frontend/src/sim/fork.ts) | 假定父请求缓存已热，略去随机故障和后台排队。预览无有效事件哈希，不写入 SQLite |
| 静态混沌实验室 | 初始加载已发布的基准摘要，调整参数并运行后调用 [simulateChaos()](../frontend/src/sim/chaos.ts) | 基于估算用量、分页与延迟的浏览器推演，不能据此推断本机 WAL 性能 |
| 本机新建运行或分支 | `POST /api/runs` 或 `POST /api/runs/{id}/fork` | Python 调度、数据库提交、回放和 SSE。是否调用外部模型取决于 Provider 配置 |
| 本机启动压测 | [Supervisor._benchmark()](../backend/supervisor.py) 在独立线程使用新的事件循环、数据库和模拟器 | 重新测量三组执行器，不会使用交互运行的模型密钥，也不会写入交互运行历史 |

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
```
