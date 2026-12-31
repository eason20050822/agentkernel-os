# AgentKernel-OS

[![CI](https://img.shields.io/github/actions/workflow/status/eason20050822/agentkernel-os/deploy-pages.yml?branch=main&label=CI&logo=githubactions&logoColor=white)](https://github.com/eason20050822/agentkernel-os/actions/workflows/deploy-pages.yml)
[![GitHub Pages](https://img.shields.io/github/deployments/eason20050822/agentkernel-os/github-pages?label=Pages&logo=github)](https://eason20050822.github.io/agentkernel-os/)
![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![TypeScript](https://img.shields.io/badge/TypeScript-3178C6?logo=typescript&logoColor=white)
![SQLite WAL](https://img.shields.io/badge/SQLite-WAL-003B57?logo=sqlite&logoColor=white)
[![MIT License](https://img.shields.io/badge/License-MIT-17866B)](LICENSE)

**面向长程多智能体的 AI Infra 运行时**。v3 用两阶段 Outbox、代次围栏和查单恢复处理外部写操作。在 7,200 单已扣账、未记回执的沙箱对照中，重复入账从 5,449 笔降至 0，1,844 单转人工核实。

支持 Time-Travel 分叉与 L1/L2/L3 上下文虚拟内存，通过 Event Sourcing 复用已提交回执（100 任务模拟压测中**重复成功调用为 0**），通过 Singleflight 让槽与合流使高延迟场景下的**成功任务 P95 降低 40.81%**（四对实验的降幅中位数）。

[在线控制台](https://eason20050822.github.io/agentkernel-os/) · [执行追踪](https://eason20050822.github.io/agentkernel-os/#/trace) · [时间旅行](https://eason20050822.github.io/agentkernel-os/#/fork) · [混沌实验室](https://eason20050822.github.io/agentkernel-os/#/chaos) · [真实 7B 实证](https://eason20050822.github.io/agentkernel-os/#/chaos?evidence=7b) · [副作用围栏](https://eason20050822.github.io/agentkernel-os/#/outbox)

[三天上手指南](docs/STUDY_PLAN_3DAYS.md) · [架构与源码](docs/ARCHITECTURE_AND_WALKTHROUGH.md) · [压测报告与原始数据](docs/CHAOS_BENCHMARK_REPORT.md) · [面试手册](docs/INTERVIEW_PLAYBOOK.md) · [应用接入](examples/README.md)

[![内核总览，查看并发槽位、上下文分页、事件流与模型路由](docs/images/overview.png)](https://eason20050822.github.io/agentkernel-os/)

## 先用 90 秒走完一次故障复盘

1. 打开[执行追踪](https://eason20050822.github.io/agentkernel-os/#/trace)，点「崩溃」。时间线定位到故障节点，右侧显示事件序号、输入检查点和恢复记录。缩放、展开子调用，或切换到 DAG 看并行关系。
2. 打开[时间旅行](https://eason20050822.github.io/agentkernel-os/#/fork)，保留支付网关任务的「提交处置建议」检查点，点「创建分支 B」。选择「从检查点起」，对照两条分支的最终建议、超时重试和新增费用。
3. 在[混沌实验室](https://eason20050822.github.io/agentkernel-os/#/chaos)看三组实测。调高 Worker 中断概率再推演，留意数据来源标签。想把参数真正交给 Python，启动下方的本机模式。
4. 进入[副作用围栏](https://eason20050822.github.io/agentkernel-os/#/outbox)，先看「可查询」组的两份账本，再切到「不可查且不幂等」，检查哪些下游步骤被拦住了。

| 数据来源 | 可以做什么 | 计算发生在哪里 |
| --- | --- | --- |
| 静态回放 | 拖动时间轴、检查事件、对比预先跑出的分支、查看 100 任务报告 | 仓库收录了本机模拟器生成的 15 个任务和 3 个分支，浏览器按需读取 |
| 真实 7B 实证 | 查看六步回执、切换占槽与让槽时间线、导出代理记录 | 本机 Qwen2.5-Coder 7B 实跑后的固定归档，网页不发送推理请求 |
| 副作用围栏 | 对照旧回执、上游账本与 100 单多轮统计，导出归档 | 单笔来自 7B 进程强杀，批量对照来自独立的可控中断实验，浏览器没有扣账能力 |
| 浏览器推演 | 在 Pages 自定义分叉和故障率，离线探索可能的影响 | 浏览器估算，界面和导出均标明来源 |
| 本机执行 | 发起或取消任务、流式观察、从检查点分叉、重跑三组实验 | FastAPI、asyncio 和本机 SQLite WAL。压测固定使用模拟器 |

<details>
<summary>查看执行时间线、分支对比、混沌实验室、真实 7B 实证和 375 px 手机布局</summary>

![包含重试与中断标记的并发执行时间线](docs/images/timeline.png)

![同一输入检查点下的两条真实模拟器分支](docs/images/fork.png)

![混沌实验室的三组生存率、费用和内存实验](docs/images/chaos.png)

[![真实 7B 强杀后的回执、并发计时与应用接入](docs/images/real-llm.png)](https://eason20050822.github.io/agentkernel-os/#/chaos?evidence=7b)

<img src="docs/images/mobile.png" width="375" alt="375 像素宽度下的执行追踪" />

</details>

## v3 · 网关扣账成功，Worker 还没存回执就死了

同一个订单键，数据库里只有一张 `tool.completed`，外部却可能扣了两笔。v3 在发包前把意图、操作键、请求摘要和代次一起写进 WAL。响应回来后，再校验所有权和代次，提交工具回执。两个事务之间没有数据库锁。

| 上游能做什么 | 崩溃后内核怎么做 | 下游何时继续 |
| --- | --- | --- |
| 支持幂等 | 换用新代次，沿用原键和原参数请求已有结果 | 拿到匹配回执 |
| 可以查单 | 先 `RECONCILING`。已入账就直接回填，只有查询同时挡住旧请求并确认未入账时才允许新发 | 回执提交后 |
| 两者都做不到 | 撤销本地许可，记入 `AMBIGUOUS_SIDE_EFFECT` 队列 | 经办人确认原回执后恢复，已补偿或未执行就关闭任务 |

### Study v3 · 真进程强杀，独立 HTTP 代理查账

本机 Qwen2.5-Coder 7B 驱动六步工作流。第 4 步的支付代理截住网关成功响应，父进程只读核对到一笔入账、三张模型回执、零张支付回执，再用 `TerminateProcess` 结束 Worker。六个独立场景共强杀 **6 次**，外部代理记录了 33 次推理 POST 和 11 次网关 POST。金额由沙箱事先固定，模型没有付款权限。

| 可查询网关 | 发出强杀前的间隔 | 恢复请求 | 最终入账 | 本地支付回执 |
| --- | ---: | --- | ---: | ---: |
| v2 | 25.344 ms | 再发一次 `execute` | 2 笔，共 2,500 分 | 1 张 |
| v3 | 23.555 ms | 只发一次 `reconcile` | 1 笔，共 1,250 分 | 1 张 |

间隔从代理读完成功响应算到父进程发出强杀指令，包含两侧读库时间。屏障刻意留住了这个窗口。幂等组两版都收到 `APPLIED → REPLAYED`，重发一次但只记一笔。不可查且不幂等时，v3 只完成 3/6 步，保留一条待裁决记录，恢复后没有再调用网关或模型。每组只做一次实机验证。

[六组强杀现场](docs/REAL_LLM_RECOVERY_REPORT.md#study-v3) · [实机证据 JSON](backend/chaos/real_llm_outbox.json) · [采集脚本](scripts/run_study_v3.py)

### 100 单一批，72 轮同负载对照

每组在同一故障点跑 7,200 单。表中只统计**上游已记账、本地还没有工具回执**这个窗口。模型用模拟器，账本和事件库各自用 SQLite WAL，单独提交和核对。另用[原版 v2.0.0 复核](docs/OUTBOX_PROTOCOL.md#对照组是否还等同于原版)六种负载下的 43,200 单，付款与恢复结果均与兼容路径一致。

| 运行方式 | 实际入账 | 重复入账 | 查询回填 | 待裁决 | 自动完成 | 共同 P95 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Standard-Retry | 12,649 | 5,449 | 0 | 0 | 7,200 | 45.91 ms |
| v2 未标记工具路径 | 12,649 | 5,449 | 0 | 0 | 7,200 | 163.47 ms |
| v3 副作用围栏 | 7,200 | **0** | 3,605 | 1,844 | 5,356 | 181.12 ms |

- **自动完成率**降至 **74.39%**。3,605 笔可查订单全部取回原回执，1,751 笔由幂等网关去重。其余 1,844 笔停在队列里，不能当成成功。
- **P95 的比较**只取三组都适合自动完成的 5,356 单。v3 减 v2 的配对均差为 **+17.65 ms**（95% 区间 −17.55 至 +64.06 ms）。区间跨过零，不能断言谁更快。无故障时为 **+15.89 ms**（95% 区间 −1.81 至 +45.18 ms），全部可查时为 **−6.07 ms**（95% 区间 −64.30 至 +51.31 ms）。计时不含人工等待。
- **无故障时的相对开销**在两批数据里都能看到。逐轮计算 `(v3 P95 / v2 P95 − 1) × 100%` 再取平均，主实验为 +16.97%（95% 区间 +2.08% 至 +42.82%），新种子复核为 +13.87%（95% 区间 +2.14% 至 +31.30%）。每轮基线不同，这个比例不能用两列平均耗时直接相除。
- **含排队的补充分析**从提交整批订单开始计时。无故障时 v3 的 P95 平均多 60.35 ms，95% 区间为 +12.43 至 +126.60 ms。混合故障组反而少 140.59 ms，但 v3 挂起了约四分之一的订单，实际执行的下游工作更少。[查看每组配对区间](docs/OUTBOX_BENCHMARK_REPORT.md#把入场排队也算进去)
- **旧 Worker 苏醒**时，v2 有 3,600 次上游旧写覆盖，另有 3,600 次本地先收下旧回执。v3 的接收端和内核分别拒绝了这两类迟到写入。[按种子看网关流水与本地回执](https://eason20050822.github.io/agentkernel-os/#/outbox?window=ZOMBIE_STALE_WRITE)
- **误挂起**同样要计数。意图已提交、请求尚未发出时强制中断，若上游没有查询和幂等能力，7,200 单即使一笔都没扣，也全部挂起。旧包能否被拦下取决于网关是否检查代次。

**换一批订单复核。** 另外 72 个种子中，已扣账混合组 v2 多扣 5,413 笔，v3 仍为 0，1,850 单转人工。共同 P95 配对差变为 −25.72 ms（95% 区间 −81.45 至 +21.91 ms）。两次测量均未证明稳定提速。无故障时把排队算进去，复核组多 61.71 ms，区间也跨零。[逐项复核](docs/OUTBOX_REPLICATION.md)

**如果恢复进程也死了呢？** [连续两次强杀](docs/OUTBOX_PROTOCOL.md#batch-kill)中，父进程对整批订单拦截响应，先后强杀 288 个进程。两组各 7,200 单，v2 多扣 10,898 笔，v3 多扣 0 笔，仍有 1,844 单必须人工核实。这组实验用模拟模型和真实 WAL，不计入上面的 P95。

**零重复有前提。** 网关必须保留已确认的流水。用旧副本接管同一批 100 单时，沿用原标识却缺失后 50 笔记录，v3 仍会多扣 38 笔。显式标记账本已更换可以阻止重发，代价是 100 单全部转人工。[查看反例与逐单证据](docs/OUTBOX_PROTOCOL.md#gateway-failover)

**本地备份也有恢复边界。** 网关保留全部 100 笔，但内核恢复到写意图前，再跑一个只读任务，代次提高了 8。此时 100 单都显示完成，实际多扣 73 笔。用独立流水核对到意图缺失后，实验脚本在发包前阻断了整个批次。[四种回档结果](docs/OUTBOX_PROTOCOL.md#local-restore)

[打开副作用围栏](https://eason20050822.github.io/agentkernel-os/#/outbox) · [六种负载与置信区间](docs/OUTBOX_BENCHMARK_REPORT.md) · [预设实验方案](docs/OUTBOX_PROTOCOL.md) · [协议与限制](docs/ARCHITECTURE_AND_WALKTHROUGH.md#outbox) · [本机复核](examples/README.md#outbox)

[![网关入账、本地回执与恢复后两版执行路径的逐笔对照](docs/images/outbox.png)](https://eason20050822.github.io/agentkernel-os/#/outbox)

## 本机 Qwen 7B · 进程被杀之后还要再推理吗？

v2 续传实验在 Intel Core i9-14900HX 上用 4 个 CPU 线程运行 Qwen2.5-Coder 7B Instruct Q4_K_M。在支付网关的六步演练中，父进程从 SQLite WAL 确认前三张模型回执，在第四步工具已完成、模型请求尚未发出时用 `TerminateProcess` 终止 Worker。新进程从头重跑需要 **158.44 s**，从断点续传只需 **117.57 s**，本轮少等 **40.87 s**。独立 HTTP 代理记录了强杀前 3 次、恢复后 3 次请求，前三步均未重发。

| 想核实什么 | 实测证据 |
| --- | --- |
| 复用了多少计算 | 前三步串行 HTTP 共 58.84 s，模型服务计时 58.83 s，用量为 547 个输入和 316 个输出 Token。与重启时间差分开计量 |
| 两个执行槽会不会被等待者占满 | 8 个同键请求只发 1 次推理，7 个等待者让槽。两个独立请求的完成时间从占槽时的 77.41 s、79.57 s 提前到 6.57 s、14.72 s，早于共享请求的 77.48 s |
| 改了第 4 步还能复用多少 | 时间旅行分叉继承前三步，仅后半程发出 3 次请求，父运行保持原样 |

[查看实证页与模型原文](https://eason20050822.github.io/agentkernel-os/#/chaos?evidence=7b) · [实测报告与复现命令](docs/REAL_LLM_RECOVERY_REPORT.md) · [原始代理日志和事件摘要](backend/chaos/real_llm_recovery.json) · [采集脚本](scripts/run_real_llm_recovery.py)

原运行第 3 至 6 步的模型回答相同，对应四次独立请求。零重发按步骤操作键统计，不能用文本相似度判断。这轮 CPU 实验测的是本地工具回执已提交后的恢复。网关已执行而本地回执尚未提交的窗口见 [Study v3](docs/REAL_LLM_RECOVERY_REPORT.md#study-v3)。v2 的 100 任务压测与 19,200 条历史任务记录单独保存，数据口径见下方报告。

## 把已有 Agent 接入内核

应用通过 [RunSpec 和 Step](backend/models.py) 声明依赖，将工具和模型适配器传给 [Runtime](backend/kernel/durable.py)。同一套事件日志、上下文分页、调度与分叉逻辑可以服务不同业务。安装 Python 依赖后，在根目录运行以下示例。

| 示例 | 本地命令 | 观察点 |
| --- | --- | --- |
| [多路研究](examples/durable_deepresearch_dag.py) | `python -m examples.durable_deepresearch_dag` | 两份资料年份不同，补查登记表，恢复后只改写报告 |
| [沙箱扣账](examples/durable_outbox.py) | `python -m examples.durable_outbox --policy queryable` | 首次响应丢失，换一个运行时先查账再继续 |
| [只读 SQL 归因](examples/durable_sql_pipeline_dag.py) | `python -m examples.durable_sql_pipeline_dag` | 三次查询拆解渠道贡献，模型重试复用查询回执，来源独立熔断 |

研究与 SQL 工作流使用离线模板，沙箱扣账使用模拟模型。三个示例默认使用临时数据库，便于检查每条回执。接入自有检索、数据源和生成模型前，先读[应用与平台的职责边界](examples/README.md)。

## 在自己的机器上运行

只想离线演示时，将[单文件控制台](https://eason20050822.github.io/agentkernel-os/AgentKernel-OS.html)另存为 HTML 后双击打开。六步模型原文、分叉、时间线和 JSON 导出都在文件内，查阅 GitHub 源码链接才需要联网。

核对版本时，打开[线上发布清单](https://eason20050822.github.io/agentkernel-os/revision.json)。其中的 `commit` 对应构建提交，`sha256` 列出实际上传的页面、资源和单文件版摘要。下载后可用 `Get-FileHash .\AgentKernel-OS.html -Algorithm SHA256` 对照该文件条目。

要启动可执行新任务的本机服务，需要 Python 3.10+、Node.js 24 和 npm。首次启动需要联网安装依赖。默认不配置密钥即可运行，之后可以离线启动。

```powershell
git clone https://github.com/eason20050822/agentkernel-os.git
Set-Location agentkernel-os
.\start_local.ps1
```

脚本管理项目内的 `.venv`、前端依赖和生产构建。默认打开[本机控制台](http://127.0.0.1:5173/?local=1#/overview)，[API 文档](http://127.0.0.1:8000/docs)列出完整请求结构。按 Ctrl+C 停止。若端口占用，可用 `.\start_local.ps1 -ApiPort 8100 -WebPort 5174`。其他系统可在仓库根目录运行 `python3 -m scripts.serve`。

- 已有构建时，`.\start_local.ps1 -SkipInstall` 直接启动。修改前端源码或录制数据后请重新构建。
- 自行生成单文件版时，在安装了前端依赖的仓库根目录运行 `npm --prefix frontend run standalone`，双击 `artifacts/AgentKernel-OS.html`。该文件内嵌五个面板、字体、图标和回放所需的归档，支持断网打开。运行 `npm --prefix frontend run test:standalone` 可用 Playwright 验收。
- `.\start_local.ps1 -SmokeTest` 使用临时数据库、强制模拟器，验证前端资源、SSE 和最终回放后退出。需先完成首次安装和构建。
- 在本机「新建运行」中选择支付网关、推理服务或数据仓库，保留演示故障。等任务完成，选中带工具的步骤，修改观测值并分叉。新分支有独立的运行 ID，父分支仍可核对。

## 实测和复现

<!-- BEGIN MEASURED -->
**v2 默认实测**　2026-12-29，种子 `20261228`。三组分别执行相同的 100 个十二步 DAG，各有 24 个执行槽。使用本地模型模拟器，SQLite、异步调度、失败重试和恢复都实际执行。

| 执行策略 | 完成任务 | 成功 P95 | 重复成功的模型 / 工具调用 | 每成功任务模拟费用 |
| --- | ---: | ---: | ---: | ---: |
| Naive-Runner | 14 / 100 | 1456.483 ms | 0 / 0 | $0.058521071 |
| Standard-Retry | 100 / 100 | 3301.515 ms | 264 / 181 | $0.026230600 |
| AgentKernel-OS | 100 / 100 | 2272.193 ms | 0 / 0 | $0.000815801 |

内核完成 31 次恢复，回放校验 100 条运行链、11,548 条事件。1,208 次逻辑尝试中，精确命中 463 次、相似命中 403 次、同键合流 249 次，实际调用模拟器 93 次。峰值 24 个执行节点，39 个挂起节点，累计让槽 442 次。

**三组额外对照**　每个值取批次中位数，百分比先算每对变化再取中位数。每批 100 个任务。

| 问题 | 样本 | 成功 P95（秒） | 配对 P95 变化 | 配对模拟费用变化 |
| --- | ---: | ---: | ---: | ---: |
| 标准负载 v1 → v2 | 4 对 | 2.61 → 2.27 | −14.97% | −80.22% |
| 高延迟下把占槽等待改成让槽与合流 | 4 对调优样本 | 8.13 → 4.74 | −40.81% | −17.32% |
| 同一最终代码，仅将可挂起数从 0 改为 96 | 6 对独立种子 | 7.86 → 4.23 | −48.50% | +14.32% |

同键请求只共享已提交结果。等待者让出执行槽，取回后重查 TTL、淘汰和写入代次。独立复测中 6 对 P95 都有改善，更多不同请求并行也带来了额外费用。默认挂起上限为执行并发的 4 倍，可用 `AK_MAX_PARKED` 调整。详见 [复盘与全部原始记录](docs/CHAOS_BENCHMARK_REPORT.md) 和 [工作台对照数据](frontend/src/data/tuning.json)。

**VMM**　在 256 token、每策略 500 次独立探测下，FIFO、LRU、Importance 的检索前驻留率分别为 41.6%、49.2%、65.4%。三者均正确召回 500 次，整页留在 L1 的有 478 次，另 22 次由限长摘录把目标带进本次窗口。
<!-- END MEASURED -->

完整[逐任务原始数据](backend/chaos/results.json)、[浏览器摘要](frontend/src/data/benchmark.json)和[统计口径](docs/CHAOS_BENCHMARK_REPORT.md)可交叉核对。延迟包含排队和退避。故障按种子、步骤和尝试号抽样，调度交错、机器负载及缓存填充时机仍会影响观测值。早停较多的组，成功延迟只反映幸存任务。

```powershell
# 首次安装后激活项目虚拟环境
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-dev.txt

# 只在 artifacts 写入试验结果，同时保留 SQLite 便于检查
python -m backend.chaos.run_stress_bench --output-dir artifacts/trial --database events.db

# 只读核对已发布的基准、录制与配对实验，再构建前端
python -m scripts.verify_benchmark
python -m scripts.verify_recordings
python -m scripts.publish_comparisons
npm --prefix frontend run build
```

用 `--help` 查看五类故障、延迟、并发和预算参数。重用同一输出目录时请选择一个新数据库名。首次运行和自定义压测都无需付费模型。

> **维护发布数据时再运行** `python -m backend.chaos.run_stress_bench`（不带 `--output-dir`）和 `python -m scripts.export_demo`。前者重写仓库基准、前端摘要及报告主表，后者覆盖静态录制。练习时将新数据写入 `artifacts/` 即可。

## 从一次请求读懂内核

| 想验证的问题 | 代码入口 |
| --- | --- |
| 如何拒绝环、未知依赖及超过预算的系统页？ | [输入契约](backend/models.py) · [三套示例 DAG](backend/workflows.py) |
| 任务排队、优先级和限流如何协作？ | [跨任务调度器](backend/kernel/scheduler.py) |
| 多个请求如何共用一次推理，让等待者交还执行槽？ | [单飞与二次校验](backend/kernel/cache.py) · [两槽压力测试](tests/test_slot_lending.py) · [边界回归](tests/test_singleflight.py) |
| 崩溃后如何判断某个调用已经完成？ | [执行循环](backend/kernel/durable.py) · [调用与重试](backend/kernel/effects.py) · [事件投影](backend/kernel/journal.py) |
| 库外已执行却丢了响应，谁能决定是否重发？ | [Outbox](backend/kernel/outbox.py) · [代次校验与投影](backend/kernel/intent_log.py) · [HTTP 适配器](backend/kernel/side_effects.py) · [独立账本](backend/chaos/ledger.py) |
| 分叉边界上还有兄弟节点在运行，哪些结果可以继承？ | [存储事务与分叉](backend/kernel/store.py) · [真实进程强杀测试](tests/test_process_recovery.py) |
| 预算只剩 256 token 时，什么内容留在热窗？ | [三级内存](backend/kernel/vmm.py) · [全文排序](backend/kernel/retrieval.py) · [证据摘录](backend/kernel/excerpt.py) · [50 步记忆实验](backend/chaos/memory_bench.py) |
| 路由、熔断、缓存各自节省了什么？ | [路由与熔断](backend/kernel/router.py) · [缓存](backend/kernel/cache.py) · [费用分母](backend/chaos/metrics.py) |
| 如何从事件恢复时间线？ | [SSE 和查询](backend/main.py) · [Span 与 Chrome Trace](backend/telemetry.py) · [火焰图](frontend/src/components/Waterfall.tsx) |

`POST /api/runs` 接受场景配置或只读 `RunSpec`。外部写操作只能由可信宿主显式注入适配器。以下命令在已启动的本机模拟器上发起任务，跟踪到结束后校验日志并创建新分支。

```powershell
$api = 'http://127.0.0.1:8000/api'
$run = Invoke-RestMethod "$api/runs" -Method Post -ContentType 'application/json' -Body '{"scenario":"gateway","inject_demo":true}'
$id = $run.run_id
curl.exe -N "$api/runs/$id/events"
Invoke-RestMethod "$api/runs/$id/verify"
Invoke-RestMethod "$api/runs/$id/fork" -Method Post -ContentType 'application/json' -Body '{"step":"report","tier":"fast","fault":"timeout"}'
```

SSE 的 `id` 是全库单调递增的事件序号。断线后用 `Last-Event-ID` 或 `?after=` 续读，单次运行允许跳号。`GET /api/runs/{id}/trace.json` 可导出 Chrome Trace 格式。项目提供 OpenTelemetry 风格的 Span 视图，未部署分布式采集后端。

## 切换真实模型

复制 [`.env.example`](.env.example) 为根目录 `.env`，配置两档的 `BASE_URL`、`MODEL`、`API_KEY`，设置 `AK_PROVIDER=openai` 后重启。兼容性按 `POST /chat/completions` 协议判断，地址须包含相应版本路径。可将两个档位分别指向兼容该协议的 DeepSeek、Qwen、GLM、OpenAI 或本机 Ollama 端点。远程地址要求 HTTPS 和密钥。本机无密钥服务需要显式选择 `openai`。可用 `AK_FAST_2_*`、`AK_STRONG_2_*` 扩展轮转池。

- `AK_PROVIDER=auto` 在主档位配置密钥后启用远程适配器。强制离线请用 `simulator`。接入真实模型后，普通任务和分叉可能产生费用，演示故障及重试也可能增加请求数。单价由用户配置。
- 兼容适配器有 HTTP 模拟传输单测，也经过[本机 Qwen 真模型实验](docs/REAL_LLM_RECOVERY_REPORT.md)。v2 压测、静态任务和预设分叉继续使用故障模拟器。两组数据都不能推断线上模型质量或账单。
- 任务说明、模型输出和工具观测会持久化到本地。只在可信环境使用，避免在输入和导出文件中包含密钥或敏感信息。前端构建只带公开录制数据。

## 工程边界与检查

**保证范围**由上游能力决定。普通模型请求在回执提交前仍可能重复计费。显式声明 `side_effect` 的工具由 Outbox 托管，可靠去重和强一致查单都需要接收端配合。无法证实结果时只保证不盲目重发。代次在同一个未回退的日志库内递增，独立数据库之间没有选主，不能承诺任意第三方服务端到端恰好一次。沙箱支付只写隔离账本，未接触真实资金。

```powershell
python -m pytest -q
python -m pytest -q --cov=backend --cov-branch --cov-report=term-missing
python -m scripts.run_real_llm_recovery --verify
python -m scripts.run_study_v3 --check
python -m scripts.benchmark_outbox --check
python -m scripts.batch_outbox --check
python -m scripts.replicate_outbox --check
python -m scripts.gateway_failover --check
python -m scripts.local_restore --check
ruff check backend examples scripts tests
ruff format --check backend examples scripts tests
Set-Location frontend
npm ci
npm run lint
npm test
npx tsc --noEmit
npm run build
npx playwright install chromium
npm run test:e2e
npm run test:a11y
npm run standalone
npm run test:standalone
npm run capture
```

端到端测试会自己启动生产预览和临时 API，无需手工启动服务。要检查三个浏览器，先运行 `npx playwright install chromium firefox webkit`，再设置 `$env:AK_ALL_BROWSERS='1'` 并运行 `npm run test:e2e -- --workers=1`。`npm run capture` 从构建产物重新生成上方所有截图。

[CI](.github/workflows/ci.yml) 在合并请求上运行测试。[Pages 工作流](.github/workflows/deploy-pages.yml) 在目标仓库的 `main` 分支通过同一套检查后，部署已验证的 `frontend/dist`。Vite 使用相对资源路径和 Hash 路由，公开页面仅提供静态功能。

## 开源许可

本项目采用 [MIT License](LICENSE)。Copyright © 2026 eason20050822。

## AI Agent 全栈作品集矩阵

| 仓库 | 工程方向 | 在线体验 | 建议先观察 |
| --- | --- | --- | --- |
| [AgentKernel-OS](https://github.com/eason20050822/agentkernel-os) | 运行时与调度 | [内核控制台](https://eason20050822.github.io/agentkernel-os/) | 进程中断后，哪个步骤复用了模型回执？ |
| [DeepResearch-Studio](https://github.com/eason20050822/deepresearch-agent-studio) | 多智能体研究与证据核查 | [研究工作台](https://eason20050822.github.io/deepresearch-agent-studio/) | 引文年份与问题不符时，系统如何补查？ |
| [RepoPilot-Agent](https://github.com/eason20050822/repopilot-coding-agent) | 代码定位、补丁与回归测试 | [修复工作台](https://eason20050822.github.io/repopilot-coding-agent/) | 补丁让已有测试失败时，系统如何回退？ |
| [DataOps-GuardAgent](https://github.com/eason20050822/dataops-guard-agent) | 自然语言问数与只读 SQL | [问数工作台](https://eason20050822.github.io/dataops-guard-agent/#/ask) | 如何从图表追到指标口径与查询证据？ |
