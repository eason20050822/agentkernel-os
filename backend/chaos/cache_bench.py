"""Offline, bilingual pairwise cache benchmark. Run with python -m backend.chaos.cache_bench.

Use --calibration-only while developing. Freeze the matcher and threshold policy
before revealing the holdout. The full sweep on the latter is diagnostic only.
Once used to guide changes, it is no longer independent validation.

A positive means the previous answer can be reused, given identical evidence and
context. A negative changes the task or the namespace, even if the wording is
nearly identical. Assume case-sensitive paths and identifiers. Every probe has
one candidate. No action mentioned in a prompt is executed.
"""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass

from ..kernel.cache import SemanticCache

THRESHOLDS = (0.70, 0.80, 0.85, 0.88, 0.90, 0.92, 0.94, 0.95, 0.97, 0.98, 0.99, 1.0)
SCOPE = "team.A"
VERSION = "evidence-v1"


@dataclass(frozen=True)
class Probe:
    id: str
    category: str
    reusable: bool
    stored: str
    query: str
    scope: str = SCOPE
    version: str = VERSION


def _edit(id_: str, category: str, reusable: bool, frame: str, old: str, new: str) -> Probe:
    """Write a minimal pair once, making the changed span easy to audit."""
    return Probe(id_, category, reusable, frame.format(old), frame.format(new))


CALIBRATION = (
    Probe("c01", "repeat", True, "列出回放队列", "列出回放队列"),
    Probe("c02", "repeat", True, "Explain retry jitter", "Explain retry jitter"),
    Probe("c03", "format", True, "  查看   日志摘要。", "查看日志摘要"),
    Probe("c04", "format", True, "SHOW ERROR RATES", "show error rates"),
    Probe("c05", "format", True, "最近的发布记录？", "最近的发布记录"),
    Probe("c06", "format", True, "Explain the\t  daily bill", "Explain the daily bill."),
    Probe("c07", "format", True, "列出最近２４小时的告警", "列出最近24小时的告警"),
    Probe("c08", "format", True, "What is tail latency?", "What is tail latency"),
    _edit("c09", "courtesy", True, "{}列出昨晚支付网关的高延时请求", "", "请"),
    _edit("c10", "courtesy", True, "Show the active quota for the export queue{}", "", " please"),
    _edit("c11", "courtesy", True, "{}总结本轮灰度发布各个批次的异常并标注影响范围", "麻烦", ""),
    _edit("c12", "courtesy", True, "{}list failed health checks by region", "please ", ""),
    _edit("c13", "courtesy", True, "按节点汇总采集器的丢包次数{}", "", "，谢谢"),
    _edit(
        "c14", "courtesy", True, "{}compare the two archive retention policies", "", "Could you "
    ),
    _edit("c15", "courtesy", True, "{}查下主库负载", "", "帮我"),
    _edit("c16", "courtesy", True, "List job owners{}", ", thanks!", ""),
    _edit("c17", "filler", True, "{}本周值班日志中提到的超时原因有哪些", "", "我想了解一下，"),
    _edit("c18", "filler", True, "{}what caused the last billing delay?", "", "Just wondering, "),
    _edit("c19", "number", True, "{}统计耗时超过 500 毫秒的请求数", "请", ""),
    _edit("c20", "unit", True, "Count payloads larger than 32{}MB", " ", ""),
    Probe("c21", "paraphrase", True, "哪些实例已下线", "列出已下线的实例"),
    Probe(
        "c22",
        "paraphrase",
        True,
        "Who owns the alerts queue?",
        "Name the owner of the alerts queue.",
    ),
    Probe("c23", "paraphrase", True, "对比新旧配置差异", "新旧配置哪里不一样"),
    Probe("c24", "paraphrase", True, "Count queued builds", "How many builds are queued?"),
    _edit("c25", "negation", True, "{}汇总未完成的导出任务", "", "请"),
    _edit("c26", "negation", True, "List users without a mailbox{}", "", " please"),
    _edit("c27", "identifier", True, "{}解释变量 CacheKey 的用途", "", "请"),
    _edit("c28", "identifier", True, "Describe the fields returned by /api/UserInfo{}", "", "."),
    _edit("c29", "number", False, "汇总最近{}小时内各渠道主动取消订单的数量", "12", "21"),
    _edit(
        "c30",
        "number",
        False,
        "Report hosts with load above {} for the entire audit period",
        "1.5",
        "1.05",
    ),
    _edit("c31", "number", False, "按时间列出室外探头读数低于{}度的记录", "-5", "5"),
    _edit(
        "c32",
        "number",
        False,
        "Find batches with {} missing receipts in the final export",
        "two",
        "three",
    ),
    _edit("c33", "unit", False, "列出响应时间超过30{}的所有慢查询并附执行计划", "毫秒", "秒"),
    _edit(
        "c34", "unit", False, "List all regions with a backup window of 12 {}", "hours", "minutes"
    ),
    _edit("c35", "unit", False, "按设备统计入口平均速率超过80{}的时间段", "Mbps", "MBps"),
    _edit("c36", "unit", False, "List the racks where inlet temperature exceeded 40 °{}", "C", "F"),
    _edit(
        "c37",
        "location",
        False,
        "按服务汇总{}机房上周每天凌晨的网关错误并给出受影响的业务列表",
        "北京",
        "南京",
    ),
    _edit(
        "c38",
        "location",
        False,
        "Summarize power consumption in the {} server room over the last quarter",
        "east",
        "west",
    ),
    _edit(
        "c39",
        "location",
        False,
        "根据最近的巡查报告列出{}机房所有温度异常的机柜并标明所属业务和负责人",
        "浦东",
        "浦西",
    ),
    _edit(
        "c40",
        "location",
        False,
        "For the weekly operations review, list all pending disk replacements in data center {}",
        "A",
        "B",
    ),
    _edit(
        "c41",
        "state",
        False,
        "从昨夜的审批日志中筛选所有{}的权限申请，按申请人归类并附对应的工单号",
        "通过",
        "驳回",
    ),
    _edit(
        "c42",
        "state",
        False,
        "List all {} support tickets assigned to the database reliability team during the migration",
        "open",
        "closed",
    ),
    _edit(
        "c43",
        "state",
        False,
        "根据本周执行记录按队列名称汇总所有状态为{}的作业并列出每个作业的提交人",
        "成功",
        "失败",
    ),
    _edit(
        "c44",
        "state",
        False,
        "Using the latest snapshot, show the owners of {} subscriptions in the partner portal",
        "active",
        "inactive",
    ),
    _edit(
        "c45",
        "reversal",
        False,
        "请根据调用链追踪报告统计本周{}的请求次数并按接口名称和响应时间排序",
        "网关调用目录",
        "目录调用网关",
    ),
    _edit(
        "c46",
        "reversal",
        False,
        "Report the total number of messages sent {} during the maintenance window, grouped by topic",
        "from red to blue",
        "from blue to red",
    ),
    _edit(
        "c47",
        "reversal",
        False,
        "从财务系统归档的流水中找出{}的转账记录并给出每笔转账对应的业务凭证",
        "甲付给乙",
        "乙付给甲",
    ),
    _edit(
        "c48",
        "reversal",
        False,
        "According to the incident timeline, which resources did {} during the emergency?",
        "Alice grant to Bob",
        "Bob grant to Alice",
    ),
    _edit("c49", "negation", False, "列出所有{}允许跨区复制的归档任务和对应的存储桶", "", "不"),
    _edit(
        "c50",
        "negation",
        False,
        "List every release that did {}pass all the checks in the quality report",
        "",
        "not ",
    ),
    _edit(
        "c51",
        "negation",
        False,
        "给出本轮发布的操作清单，要求{}，并注明验证步骤",
        "升级主库但不升级备库",
        "不升级主库但升级备库",
    ),
    _edit(
        "c52",
        "negation",
        False,
        "Summarize failures in the nightly job {} the preview tenants",
        "including",
        "excluding",
    ),
    _edit(
        "c53",
        "action",
        False,
        "根据团队的归档手册，描述如何{}目前正在运行的跨区日志复制任务并验证操作结果",
        "暂停",
        "重启",
    ),
    _edit(
        "c54",
        "action",
        False,
        "Explain how to {} access to the reporting console for the new audit team after onboarding",
        "grant",
        "revoke",
    ),
    _edit(
        "c55",
        "action",
        False,
        "请生成一份操作手册，详细说明如何{}生产环境的用户索引以及执行后需要核对的指标",
        "创建",
        "删除",
    ),
    _edit(
        "c56",
        "action",
        False,
        "Write a checklist to {} the regional service configuration using the latest management console",
        "import",
        "export",
    ),
    _edit("c57", "identifier", False, "说明字段 {} 的取值范围", "userId", "userid"),
    _edit("c58", "identifier", False, "Describe the Linux file /srv/{}", "Config", "config"),
    _edit("c59", "identifier", False, "列出环境变量 {} 在哪些脚本中使用", "HOME", "home"),
    _edit("c60", "identifier", False, "List all references to the function {}", "Init", "init"),
    Probe("c61", "scope", False, "查看工单队列积压", "查看工单队列积压", scope="team.a"),
    Probe(
        "c62",
        "scope",
        False,
        "List overdue compliance tasks by project",
        "List overdue compliance tasks by project please",
        scope="team.B",
    ),
    Probe("c63", "version", False, "查看报销上限", "查看报销上限", version="evidence-v2"),
    Probe(
        "c64",
        "version",
        False,
        "Explain the checkout validation rules",
        "Explain the checkout validation rules please",
        version="Evidence-v1",
    ),
)

HOLDOUT = (
    Probe("h01", "repeat", True, "提取报表标题", "提取报表标题"),
    Probe("h02", "repeat", True, "Define replica lag", "Define replica lag"),
    Probe("h03", "format", True, "  按地区\n汇总提交量", "按地区汇总提交量。"),
    Probe("h04", "format", True, "WHAT IS BACKPRESSURE?", "What is backpressure?"),
    Probe("h05", "format", True, "分配策略有哪些", "分配策略有哪些！"),
    Probe("h06", "format", True, "Group   invoices\nby vendor", "Group invoices by vendor"),
    Probe("h07", "format", True, "比较第３批和第６批样本", "比较第3批和第6批样本"),
    Probe("h08", "format", True, "Summarize the handover notes.", "Summarize the handover notes"),
    _edit("h09", "courtesy", True, "{}概括移动端最近一次更新的主要改动", "请", ""),
    _edit(
        "h10",
        "courtesy",
        True,
        "Explain the retention settings for uploaded images{}",
        " please",
        "",
    ),
    _edit("h11", "courtesy", True, "{}统计周末各条公交线路的客流峰值并注明出现时间", "", "劳烦"),
    _edit(
        "h12", "courtesy", True, "{}list the owners of stalled research proposals", "", "please "
    ),
    _edit("h13", "courtesy", True, "概括这次产品评审的结论{}", "，多谢", ""),
    _edit(
        "h14", "courtesy", True, "{}summarize the terms of the supplier contract", "Would you ", ""
    ),
    _edit("h15", "courtesy", True, "{}查一下运费", "麻烦你", ""),
    _edit("h16", "courtesy", True, "Show branch names{}", "", ", please"),
    _edit("h17", "filler", True, "{}本月各渠道收到的反馈主要涉及哪些功能", "想问一下，", ""),
    _edit(
        "h18", "filler", True, "{}which server handled the final upload?", "Out of curiosity, ", ""
    ),
    _edit("h19", "unit", True, "找出体积超过8{}GB的素材", "", " "),
    _edit("h20", "number", True, "{}list the top 10 customer requests by frequency", "", "please "),
    Probe("h21", "paraphrase", True, "这次招标哪家公司中标", "本次招标的中标企业是哪家"),
    Probe(
        "h22", "paraphrase", True, "List the slowest endpoints", "Which endpoints are the slowest?"
    ),
    Probe("h23", "paraphrase", True, "最近一次演练用了多久", "上次演练的时长是多少"),
    Probe("h24", "paraphrase", True, "When does support expire?", "Give the support end date."),
    _edit("h25", "negation", True, "{}列出尚未签署协议的供应商", "请", ""),
    _edit("h26", "negation", True, "{}show devices that have never connected", "please ", ""),
    _edit("h27", "identifier", True, "介绍表 EventLog 的主键{}", "。", ""),
    _edit("h28", "identifier", True, "List callers of the calculateFee function{}", "", " please"),
    _edit("h29", "number", False, "统计当前网络抖动超过{}的链路总数并按区域归类", "5%", "50%"),
    _edit(
        "h30",
        "number",
        False,
        "Count transactions with a total {} 100 in the settlement report",
        "<",
        ">",
    ),
    _edit("h31", "number", False, "请从历史分区中提取最近{}个月的温度曲线", "九", "六"),
    _edit(
        "h32",
        "number",
        False,
        "Summarize all upgrades {} by application name and customer tier",
        "from 2.1 to 2.3",
        "from 2.3 to 2.1",
    ),
    _edit("h33", "unit", False, "列出运维记录中排队时间超过15{}的全部渲染任务", "分钟", "小时"),
    _edit(
        "h34",
        "unit",
        False,
        "From the usage logs, identify every archive larger than 20 {}",
        "GB",
        "TB",
    ),
    _edit("h35", "unit", False, "请找出峰值功率超过10{}的所有传感器并附采样日期", "MW", "mW"),
    _edit(
        "h36",
        "unit",
        False,
        "Find appliances where a sensor recorded a current of 50 {} during the test run",
        "mA",
        "A",
    ),
    _edit(
        "h37",
        "location",
        False,
        "请依据交接班记录按供电回路列出{}机房本周要检修的全部设备并标注预计中断时间",
        "城南",
        "城北",
    ),
    _edit(
        "h38",
        "location",
        False,
        "Use the facilities inventory to report the number of free rack slots in the {} server room",
        "north",
        "south",
    ),
    _edit(
        "h39",
        "location",
        False,
        "根据最新的网络拓扑图列出{}机房接入层设备的管理地址并按所属的业务线排序",
        "苏州",
        "杭州",
    ),
    _edit(
        "h40",
        "location",
        False,
        "Which cooling units at the {} data center require an inspection before the holiday shutdown?",
        "Dublin",
        "Berlin",
    ),
    _edit(
        "h41",
        "state",
        False,
        "从售后服务系统导出本月所有{}的质保申请，按销售渠道逐项列出客户反馈和对接人",
        "有效",
        "过期",
    ),
    _edit(
        "h42",
        "state",
        False,
        "Using the current status report, count the {} build agents in each of the continuous delivery pools",
        "online",
        "offline",
    ),
    _edit(
        "h43",
        "state",
        False,
        "查询交通管理平台中状态为{}的高速出入口并按照所属行政区给出相邻道路的通行情况",
        "开放",
        "关闭",
    ),
    _edit(
        "h44",
        "state",
        False,
        "Summarize the {} applications in the travel reimbursement report by department and submission date",
        "approved",
        "rejected",
    ),
    _edit(
        "h45",
        "reversal",
        False,
        "请在采购平台的历史合同中查找{}的交易并按签署日期列出每份合同约定的交付时间",
        "商户向平台供货",
        "平台向商户供货",
    ),
    _edit(
        "h46",
        "reversal",
        False,
        "Which projects in the annual research report describe {} and how much did each project cost?",
        "teachers evaluating students",
        "students evaluating teachers",
    ),
    _edit(
        "h47",
        "reversal",
        False,
        "根据培训记录统计{}的总时长，并列出每次培训的讲师、地点以及对应的课程资料",
        "总部培训分部",
        "分部培训总部",
    ),
    _edit(
        "h48",
        "reversal",
        False,
        "For the entire conference, list the interview sessions in which {} and identify the venue for each session",
        "Kim interviewed Sam",
        "Sam interviewed Kim",
    ),
    _edit(
        "h49", "negation", False, "请按院系统计本学期{}提交结题报告的学生人数并附上名单", "已", "未"
    ),
    _edit(
        "h50",
        "negation",
        False,
        "Which orders in the backlog can{} be fulfilled from the central depot by Friday?",
        "",
        "not",
    ),
    _edit(
        "h51",
        "negation",
        False,
        "整理本次财务复核的处理流程，要求{}，并在末尾注明需要保留的材料",
        "查发票不查合同",
        "查合同不查发票",
    ),
    _edit(
        "h52",
        "negation",
        False,
        "Show all employees {} a valid parking permit in the downtown office directory",
        "with",
        "without",
    ),
    _edit(
        "h53",
        "action",
        False,
        "请根据设施管理手册给出现场工程师{}备用冷却水阀的操作步骤和检查清单",
        "打开",
        "关闭",
    ),
    _edit(
        "h54",
        "action",
        False,
        "Write the procedure to {} a device with the corporate fleet management service after servicing",
        "register",
        "unregister",
    ),
    _edit(
        "h55",
        "action",
        False,
        "按操作顺序说明本季度例行维护期间如何{}公共资源池的计算配额并通知所有使用方",
        "提高",
        "降低",
    ),
    _edit(
        "h56",
        "action",
        False,
        "Give instructions to {} the monthly balance statement using the new partner file exchange portal",
        "upload",
        "download",
    ),
    _edit("h57", "identifier", False, "在区分大小写的对象存储中查找键 {}", "Logo.png", "logo.png"),
    _edit(
        "h58", "identifier", False, "Where is the git branch {} referenced?", "Release", "release"
    ),
    _edit("h59", "identifier", False, "说明类 {} 的继承结构", "Parser", "parser"),
    _edit(
        "h60",
        "identifier",
        False,
        "List all entries in the Linux directory /opt/{}",
        "Data",
        "data",
    ),
    Probe(
        "h61",
        "scope",
        False,
        "汇总本月的人员流动情况",
        "请汇总本月的人员流动情况",
        scope="division.A",
    ),
    Probe(
        "h62",
        "scope",
        False,
        "Describe the overtime policy",
        "Describe the overtime policy",
        scope="Team.A",
    ),
    Probe(
        "h63",
        "version",
        False,
        "概括本月研发支出和预算之间的差异",
        "请概括本月研发支出和预算之间的差异",
        version="evidence-v3",
    ),
    Probe(
        "h64",
        "version",
        False,
        "Show enrollment dates",
        "Show enrollment dates",
        version="evidence-V1",
    ),
)


def _matrix() -> dict[str, int]:
    return dict.fromkeys(("tp", "fp", "tn", "fn"), 0)


def score(probes: tuple[Probe, ...], threshold: float) -> dict:
    """Score one lookup against one candidate. Undefined rates are JSON null."""
    counts = _matrix()
    groups: dict[str, dict[str, int]] = {}
    errors: dict[str, list[str]] = {"fp": [], "fn": []}
    for probe in probes:
        cache = SemanticCache(threshold=threshold)
        cache.put(probe.stored, probe.id, scope=SCOPE, version=VERSION)
        hit = cache.lookup(probe.query, scope=probe.scope, version=probe.version)
        if hit is not None and hit.value != probe.id:
            raise RuntimeError(f"Unexpected cache payload for {probe.id}")
        if probe.reusable:
            outcome = "tp" if hit is not None else "fn"
        else:
            outcome = "fp" if hit is not None else "tn"
        counts[outcome] += 1
        groups.setdefault(probe.category, _matrix())[outcome] += 1
        if outcome in errors:
            errors[outcome].append(probe.id)

    positives = counts["tp"] + counts["fn"]
    negatives = counts["tn"] + counts["fp"]
    predicted = counts["tp"] + counts["fp"]
    return {
        "threshold": threshold,
        "probes": len(probes),
        **counts,
        "recall": counts["tp"] / positives if positives else None,
        "precision": counts["tp"] / predicted if predicted else None,
        "fpr": counts["fp"] / negatives if negatives else None,
        "by_category": groups,
        "fp_ids": errors["fp"],
        "fn_ids": errors["fn"],
    }


def select_threshold(calibration: list[dict]) -> float | None:
    """Prefer zero observed false hits, then most true hits, then stricter matching."""
    eligible = (row for row in calibration if row["fp"] == 0)
    best = max(eligible, key=lambda row: (row["tp"], row["threshold"]), default=None)
    return best["threshold"] if best is not None else None


def run_cache_bench(*, calibration_only: bool = False) -> dict:
    calibration = [score(CALIBRATION, threshold) for threshold in THRESHOLDS]
    selected = select_threshold(calibration)
    report = {
        "selection_rule": (
            "Use only calibration rows with zero false positives. Maximize true positives, "
            "then choose the highest threshold. Null means no candidate qualified."
        ),
        "limitations": (
            "Small hand-written Chinese and English contrasts with artificial class balance. "
            "One candidate per fresh cache. No traffic, ranking, TTL or eviction simulation. "
            "Zero observed false positives does not guarantee safe reuse. Holdout sweeps "
            "are diagnostic only. Retuning on them requires a new independent holdout."
        ),
        "selected_threshold": selected,
        "calibration": calibration,
    }
    if not calibration_only:
        report["holdout"] = [score(HOLDOUT, threshold) for threshold in THRESHOLDS]
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--calibration-only", action="store_true", help="Do not run holdout probes")
    args = parser.parse_args()
    print(json.dumps(run_cache_bench(calibration_only=args.calibration_only), allow_nan=False))


if __name__ == "__main__":
    main()
