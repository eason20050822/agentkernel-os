# 把应用交给持久化运行时

在仓库根目录安装 `requirements.txt` 后运行。默认使用一次性临时目录。无需数据库服务、API Key、联网或 GPU。

```powershell
python -m examples.durable_deepresearch_dag
python -m examples.durable_sql_pipeline_dag
python -m examples.durable_outbox --policy queryable
```

前两个示例借鉴 [DeepResearch-Studio](https://github.com/eason20050822/deepresearch-agent-studio) 的证据核查流程和 [DataOps-GuardAgent](https://github.com/eason20050822/dataops-guard-agent) 的只读问数边界。它们是可独立运行的接入范例，使用虚构档案和临时销售表，没有连接另外两个项目的线上服务。[TemplateWriter](_writer.py) 只做模板替换。真实模型的实验、用量和强杀证明见[独立报告](../docs/REAL_LLM_RECOVERY_REPORT.md)。

## 哪一层负责什么

```mermaid
flowchart TD
  R["研究应用 · durable_deepresearch_dag.py"] --> D["RunSpec / Step · backend/models.py"]
  S["归因应用 · durable_sql_pipeline_dag.py"] --> D
  P1["沙箱扣账 · durable_outbox.py"] --> D
  K --> O["Outbox · backend/kernel/outbox.py"]
  O --> W
  O --> L["独立账本 · backend/chaos/ledger.py"]
  D --> K["Runtime · backend/kernel/durable.py"]
  K --> P["Scheduler · backend/kernel/scheduler.py"]
  K --> E["Effects · backend/kernel/effects.py"]
  K --> W["EventStore · backend/kernel/store.py"]
  W --> M["VMM · backend/kernel/vmm.py"]
  E --> T["Tools.execute · Research / ReadOnlySQL"]
  E --> B["Router · backend/kernel/router.py"]
  B --> C["Provider.complete · TemplateWriter / OpenAICompatibleProvider"]
```

多团队共用 Agent 平台时，领域规则变化快，故障语义需要保持稳定。应用团队能独立调整检索范围、归因口径或审批策略，平台团队只需在一处维护调度上限、回执提交、回放和分叉。两边用可序列化任务图和窄接口对接。换模型无需重写 SQL，增加应用也无需复制一次恢复逻辑。这是平台分层的工程动机。本仓库采用单进程调度和 SQLite，不提供跨机租约或多租户权限系统。

可以对照两种公开实现。[LangGraph 的持久化文档](https://docs.langchain.com/oss/python/langgraph/persistence) 将状态保存交给检查点组件。[Temporal 的 Activity 文档](https://docs.temporal.io/activities) 将可重试的外部操作封装为执行单元。这里采用相同的职责划分思路，具体提交点和重试契约由本仓库定义。

| 接口 | 应用交付 | 运行时承担 |
| --- | --- | --- |
| [RunSpec 与 Step](../backend/models.py) | 稳定步骤键、依赖、提示、证据与检索词 | 拒绝环和悬空依赖，按拓扑调度，控制上下文预算 |
| [Tools.execute](../backend/kernel/tools.py) | 授权数据源或只读查询，按业务定义工具输出 | 持久化工具回执，向适配器传入 `run_id:step:tool` |
| [SideEffectAdapter](../backend/kernel/side_effects.py) | 可信工具地址、执行接口和查单能力 | 先写意图，透传稳定键与代次，验证回执，必要时挂起 |
| [Provider.complete](../backend/providers/base.py) | 选用模板或批准的模型端点，返回文本及用量 | 选择档位、限制重试、合流、提交模型回执 |
| [Runtime.fork](../backend/kernel/durable.py) | 选一个已经启动的检查点，给出变更 | 恢复切点状态和页版本，继承已经完成的步骤，保留父运行 |

## 研究应用 · 两条来源怎样互相纠错

[完整代码](durable_deepresearch_dag.py) 将 `plan → (archive ∥ catalog) → check → report` 交给内核。两个读取步骤没有相互依赖，可以同时运行。档案写着 2023 年，目录写着 2024 年。只有发现差异时才补查登记表，区分首次公开与收录。

- **断点续传。** 教学故障在 `check` 已提交模型回执后触发 `WorkerKilled`。示例关闭数据库、重建运行时再执行 `recover_pending()`。观察 `step.resumed` 中的两个复用标志。这里用异常演示恢复，真实 OS 终止见 7B 实验。
- **上下文分页。** 64 Token 的 L1 工作窗令旧页换出，L2 保存摘要，L3 归档原文。写报告时按 `Atlas` 检索计划页，打印 `memory.swap_out` 和 `memory.fault` 事件数。把预算改大，比较相同任务的换页次数。
- **时间旅行。** 在 `report` 输入检查点更改提示。`revision` 继承四步，只新增一份报告。把 `catalog` 年份改为 2023 再运行，观察一致时补查分支被跳过。

## SQL 归因 · 为什么重试模型不会重复查库

[完整代码](durable_sql_pipeline_dag.py) 先构造两行测试数据，再用 `mode=ro` 打开来源，启用 `query_only`，三个查询共用一个读取快照。事件库使用另一个文件。执行器只通过步骤键选择三个固定查询，不执行提示词、模型输出或用户拼接的 SQL。

1. `total` 读出总额从 100 变为 80。工具回执已提交后，故障注入令首个 fast 模板调用返回可重试错误。路由熔断后，strong 档位重试复用同一张工具回执。
2. `drivers` 分解渠道贡献，搜索 −25、直达 +5。`check` 再从来源独立读取行数与净变化，核对总额、渠道贡献之和及来源差额。结果为 −20。模型尝试四次，SQL 只执行三次。
3. 来源有独立的 [CircuitBreaker](../backend/kernel/router.py)。数据库失败时拒绝后续查询。模型熔断由 Router 管理，两者互不替代。真实数据源宜使用异步客户端、查询超时和固定快照，避免多次查询读到不同版本。

<a id="outbox"></a>
## 沙箱扣账 · 手上只有一张意图，该不该再发？

[扣账示例](durable_outbox.py) 用两个数据库保存两份独立证据。它在沙箱交易提交后抛出 `WorkerKilled`，丢弃第一次响应，再重开本地日志。模型使用模拟器。要看真实进程被终止时的证据，打开 [Study v3](../docs/REAL_LLM_RECOVERY_REPORT.md#study-v3)。

```powershell
python -m examples.durable_outbox --policy queryable
python -m examples.durable_outbox --policy idempotent
python -m examples.durable_outbox --policy non_idempotent --save artifacts/review-demo
python -m scripts.review_outbox --db artifacts/review-demo/local.db
```

| 工具能力 | 账本操作顺序 | 入账 | 会继续写草稿吗 |
| --- | --- | ---: | --- |
| 可以查单 | `APPLIED → FOUND` | 1 | 会，取回原回执 |
| 按键去重 | `APPLIED → REPLAYED` | 1 | 会，重发得到同一张回执 |
| 不能查也不去重 | `APPLIED` | 1 | 停在 `AMBIGUOUS_SIDE_EFFECT`，不再发包 |

`--save` 只接受新目录，重复做实验时换个目录名。最后一条命令用只读连接列出待裁决队列。`local.db` 无法告诉你这笔钱是否已经扣过。演练时，假设你能从财务侧取得另一份对账单，读出沙箱中的真实记录。

```powershell
python -c "import sqlite3 as s; db=s.connect('file:artifacts/review-demo/sandbox.db?mode=ro',uri=True); print(db.execute('SELECT key,cents,receipt FROM debits').fetchall())"
```

**只在确认外部事实之后才登记裁决。** 对照委托键、金额与原回执。把裁决保存到 `artifacts/review-demo/ticket.json`。下面是本例初次运行的格式，`fencing_token` 必须取当前队列的值，`output` 必须逐字取自外部回执。原始发送代次不能用于裁决。

```json
{
  "run_id": "0",
  "step": "pay",
  "review": {
    "actor": "lab-operator",
    "evidence_ref": "ledger-row-1",
    "fencing_token": 8,
    "decision": "CONFIRMED",
    "output": "{\"cents\":1250,\"order\":\"0:pay:tool\",\"receipt\":1}"
  }
}
```

```powershell
python -m scripts.review_outbox --db artifacts/review-demo/local.db --resolve artifacts/review-demo/ticket.json
python -m scripts.review_outbox --db artifacts/review-demo/local.db
```

确认后本例进入 `pending`，队列为空。队列里的 `stop_after_review` 若为 `run.cancelled` 或 `run.failed`，说明此前已经取消或失败。确认外部事实仍会保存回执，但任务不会恢复。对同一单再次提交旧票据会报错。业务进程另行调用 `Runtime.recover_pending()` 才会跑剩下的草稿。若核实未执行或已在外部补偿，分别用 `NOT_APPLIED` 或 `COMPENSATED`，不填 `output`，待全部裁决完成后关闭任务。事实仍不清楚时保留挂起。这个本地命令信任有文件写权限的经办人，只记录结论，不验证票据来源、不退款、不重试。真实接入还需独立授权、审计与补偿流程。[三种裁决的测试](../tests/test_outbox_review_cli.py)

### 只在演练库恢复草稿

确认后可在仓库根目录执行下段 PowerShell。它只读取演练目录中的运行 `0`，不给 Worker 注入写工具。没有人工确认回执就退出。最后应看到 `completed`，并且只有一条来源为 `manual` 的工具回执。

```powershell
@'
import asyncio
from pathlib import Path
from backend.kernel.durable import Runtime
from backend.kernel.store import EventStore
from backend.providers.simulator import Simulator

db = Path("artifacts/review-demo/local.db").resolve(strict=True)
with EventStore(db, full_sync=True) as store:
    state = store.replay("0")
    def sources():
        events = store.events("0")
        return [e["payload"].get("source") for e in events if e["kind"] == "tool.completed"]
    if state["status"] != "pending" or sources() != ["manual"]:
        raise SystemExit("Expected one reviewed sandbox order awaiting resumption")
    asyncio.run(Runtime(store, Simulator(0, 0)).execute("0"))
    print(store.replay("0")["status"], sources())
'@ | python -X utf8 -
```

再次查询独立账本，仍应只有原来那一笔。本机控制台会显示当前待核实项，页面不能登记裁决。即使发生取消，核实外部账本这一步也不能省略。

## 替换为业务插件

保留任务键与依赖，把 `Research.execute` 换成授权检索客户端，或把 `ReadOnlySQL` 的固定查询映射到业务指标层。通过 `Runtime(store, provider, tools=adapter)` 注入插件。对接真实生成模型时，先定义并校验结构化输出契约，再让下游解析数值。当前示例依赖模板的确定性格式。真实工具还要实现超时和最小权限，写操作需要下游幂等与对账。传递新凭据前应单独审查源数据和日志脱敏。

安装 `requirements-dev.txt` 后执行 `python -m pytest -q tests/test_examples.py`，可验证并行顺序、回执、分页、分叉、只读限制和两类熔断。[回到首页](../README.md)
