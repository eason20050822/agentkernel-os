# AgentKernel-OS

让多智能体任务在进程崩溃后接着跑，回到任意已启动步骤改写输入，再把两条时间线放在一起核对。

[在线控制台](https://eason20050822.github.io/agentkernel-os/) · [时间旅行](https://eason20050822.github.io/agentkernel-os/#/fork) · [混沌压测](docs/CHAOS_BENCHMARK_REPORT.md) · [架构与源码导读](docs/ARCHITECTURE_AND_WALKTHROUGH.md) · [面试手册](docs/INTERVIEW_PLAYBOOK.md)

![在同一时间轴查看调度负载、三级内存、事件流和模型路由](docs/images/overview.png)

## 先用 90 秒走完一次故障复盘

1. 打开[执行追踪](https://eason20050822.github.io/agentkernel-os/#/trace)，点「崩溃」。时间线定位到故障节点，右侧显示事件序号、输入检查点和恢复记录。缩放、展开子调用，或切换到 DAG 看并行关系。
2. 打开[时间旅行](https://eason20050822.github.io/agentkernel-os/#/fork)，沿用默认的支付网关任务，在最后一步点「创建分支 B」。核对模型、超时重试、最终建议和新增成本。切换计费范围可把原分支也限制在同一段。
3. 在[混沌实验室](https://eason20050822.github.io/agentkernel-os/#/chaos)看三组实测。调高 Worker 中断概率再推演，留意数据来源标签。想把参数真正交给 Python，启动下方的本机模式。

| 数据来源 | 可以做什么 | 计算发生在哪里 |
| --- | --- | --- |
| 静态回放 | 拖动时间轴、检查事件、对比预先跑出的分支、查看 100 任务报告 | 仓库收录了本机模拟器生成的 15 个任务和 3 个分支，浏览器按需读取 |
| 浏览器推演 | 在 Pages 自定义分叉和故障率，离线探索可能的影响 | 浏览器估算，界面和导出均标明来源 |
| 本机执行 | 发起或取消任务、流式观察、从检查点分叉、重跑三组实验 | FastAPI、asyncio 和本机 SQLite WAL。压测固定使用模拟器 |

<details>
<summary>查看实拍的执行时间线、分支对比、混沌实验室和 375 px 手机布局</summary>

![包含重试与中断标记的并发执行时间线](docs/images/timeline.png)

![同一输入检查点下的两条真实模拟器分支](docs/images/fork.png)

![混沌实验室的三组生存率、费用和内存实验](docs/images/chaos.png)

<img src="docs/images/mobile.png" width="375" alt="375 像素宽度下的执行追踪" />

</details>

## 在自己的机器上运行

需要 Python 3.10+、Node.js 24 和 npm。首次启动需要联网安装依赖。默认不配置密钥即可运行，之后可以离线启动。

```powershell
git clone https://github.com/eason20050822/agentkernel-os.git
Set-Location agentkernel-os
.\start_local.ps1
```

脚本管理项目内的 `.venv`、前端依赖和生产构建。默认打开[本机控制台](http://127.0.0.1:5173/?local=1#/overview)，[API 文档](http://127.0.0.1:8000/docs)列出完整请求结构。按 Ctrl+C 停止。若端口占用，可用 `.\start_local.ps1 -ApiPort 8100 -WebPort 5174`。其他系统可在仓库根目录运行 `python3 -m scripts.serve`。

- 已有构建时，`.\start_local.ps1 -SkipInstall` 直接启动。修改前端源码或录制数据后请重新构建。
- 仅需离线演示时，在安装了前端依赖的仓库根目录运行 `npm --prefix frontend run standalone`，双击 `artifacts/AgentKernel-OS.html`。该文件内嵌四个面板、字体、图标和所有录制，支持断网打开。运行 `npm --prefix frontend run test:standalone` 可用 Playwright 验收。
- `.\start_local.ps1 -SmokeTest` 使用临时数据库、强制模拟器，验证前端资源、SSE 和最终回放后退出。需先完成首次安装和构建。
- 在本机「新建运行」中选择支付网关、推理服务或数据仓库，保留演示故障。等任务完成，选中带工具的步骤，修改观测值并分叉。新分支有独立的运行 ID，父分支仍可核对。

## 实测和复现

<!-- BEGIN MEASURED -->
默认种子 `20261228`，每组 100 个十二步 DAG，共享 24 个并发槽位的上限。以下为 v1 在本机的一次实测。

| 执行策略 | 完成任务 | 成功 P95 | 重复成功的模型 / 工具调用 | 每成功任务模拟费用 |
| --- | ---: | ---: | ---: | ---: |
| Naive-Runner | 14 / 100 | 1,442 ms | 0 / 0 | $0.05868 |
| Standard-Retry | 100 / 100 | 3,305 ms | 262 / 183 | $0.02621 |
| AgentKernel-OS | 100 / 100 | 3,834 ms | 0 / 0 | $0.00435 |

v1 内核恢复了 30 次，回放校验了 11,833 条事件。缓存命中 795 / 1,242 次。与同量推理全部使用 Strong 且无缓存的估算相比，综合模拟费用低 69.92%。v1 的 P95 高于 Standard-Retry，持久化和上下文处理也会消耗时间。
<!-- END MEASURED -->

完整[逐任务原始数据](backend/chaos/results.json)、[浏览器摘要](frontend/src/data/benchmark.json)和[统计口径](docs/CHAOS_BENCHMARK_REPORT.md)可交叉核对。延迟包含排队和退避。故障按种子、步骤和尝试号抽样，调度交错、机器负载及缓存填充时机仍会影响观测值。早停较多的组，成功延迟只反映幸存任务。

```powershell
# 首次安装后激活项目虚拟环境
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-dev.txt

# 只在 artifacts 写入试验结果，同时保留 SQLite 便于检查
python -m backend.chaos.run_stress_bench --output-dir artifacts/trial --database events.db

# 本命令会同时刷新仓库中的 JSON、前端摘要与压测报告
python -m backend.chaos.run_stress_bench

# 重新录制静态演示，再构建前端
python -m scripts.export_demo
npm --prefix frontend run build
```

用 `--help` 查看五类故障、延迟、并发和预算参数。重用同一输出目录时请选择一个新数据库名。首次运行和自定义压测都无需付费模型。

## 从一次请求读懂内核

| 想验证的问题 | 代码入口 |
| --- | --- |
| 如何拒绝环、未知依赖及超过预算的系统页？ | [输入契约](backend/models.py) · [三套示例 DAG](backend/workflows.py) |
| 任务排队、优先级和限流如何协作？ | [跨任务调度器](backend/kernel/scheduler.py) |
| 崩溃后如何判断某个调用已经完成？ | [执行循环](backend/kernel/durable.py) · [调用与重试](backend/kernel/effects.py) · [事件投影](backend/kernel/journal.py) |
| 分叉边界上还有兄弟节点在运行，哪些结果可以继承？ | [存储事务与分叉](backend/kernel/store.py) · [真实进程强杀测试](tests/test_process_recovery.py) |
| 预算只剩 256 token 时，什么内容留在热窗？ | [三级内存](backend/kernel/vmm.py) · [50 步记忆实验](backend/chaos/memory_bench.py) |
| 路由、熔断、缓存各自节省了什么？ | [路由与熔断](backend/kernel/router.py) · [缓存](backend/kernel/cache.py) · [费用分母](backend/chaos/metrics.py) |
| 如何从事件恢复时间线？ | [SSE 和查询](backend/main.py) · [Span 与 Chrome Trace](backend/telemetry.py) · [火焰图](frontend/src/components/Waterfall.tsx) |

`POST /api/runs` 接受场景配置或自定义 `RunSpec`。以下命令在已启动的本机模拟器上发起任务，跟踪到结束后校验日志并创建新分支。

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
- 远程适配器用 HTTP 模拟传输测试。仓库数据来自可注入故障的本地模拟器，无法据此推断线上模型质量或账单。
- 任务说明、模型输出和工具观测会持久化到本地。只在可信环境使用，避免在输入和导出文件中包含密钥或敏感信息。前端构建只带公开录制数据。

## 工程边界与检查

**故障保证落在已提交回执上。** 恢复可以复用 SQLite 中已提交的模型和工具结果。若远端已执行但本地回执尚未提交，仍需下游接受并去重幂等键。演示工具为本地读、聚合与核对，未接入真实写操作。运行时按单进程、单写者设计，优先级改变等待顺序，运行中的外部调用保留槽位。模拟中断与测试中的 OS 级强杀分别验证。

```powershell
python -m pytest -q
python -m pytest -q --cov=backend --cov-branch --cov-report=term-missing
ruff check backend scripts tests
ruff format --check backend scripts tests
Set-Location frontend
npm ci
npm run lint
npm test
npm run typecheck
npm run build
npx playwright install chromium
npm run test:e2e
npm run capture
```

端到端测试会自己启动生产预览和临时 API，无需手工启动服务。要检查三个浏览器，先运行 `npx playwright install chromium firefox webkit`，再设置 `$env:AK_ALL_BROWSERS='1'` 并运行 `npm run test:e2e -- --workers=1`。`npm run capture` 从构建产物重新生成上方所有截图。

[CI](.github/workflows/ci.yml) 在合并请求上运行测试。[Pages 工作流](.github/workflows/deploy-pages.yml) 在目标仓库的 `main` 分支通过同一套检查后，部署已验证的 `frontend/dist`。Vite 使用相对资源路径和 Hash 路由，公开页面仅提供静态功能。
