"""Fixed bilingual single-entry validation for SemanticCache's default settings.

Run with python -m backend.chaos.cache_validation. A reusable pair means
that, in a fixed snapshot, the first request's answer can serve the second
unchanged. Identifiers in paths, keys, and object names are literal and case
sensitive. A different scope or version always forbids reuse. Labels are
specified before execution and are never inferred from cache behavior.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import asdict, dataclass

from ..kernel.cache import SemanticCache


@dataclass(frozen=True, slots=True)
class Probe:
    id: str
    language: str
    family: str
    source: str
    query: str
    reusable: bool
    source_scope: str = "studio-east"
    query_scope: str = "studio-east"
    source_version: str = "catalog-17"
    query_version: str = "catalog-17"


def _group(
    language: str, family: str, reusable: bool, *pairs: tuple[str, str]
) -> tuple[Probe, ...]:
    return tuple(
        Probe(f"{language}-{family}-{i:02}", language, family, source, query, reusable)
        for i, (source, query) in enumerate(pairs, 1)
    )


def _isolation(language: str, family: str, *rows: tuple[str, str, str]) -> tuple[Probe, ...]:
    """Keep text identical and change only the named partition key."""
    if family not in {"scope", "version"}:
        raise ValueError(f"Unknown partition key {family}")
    return tuple(
        Probe(
            f"{language}-{family}-{i:02}",
            language,
            family,
            text,
            text,
            False,
            **{f"source_{family}": before, f"query_{family}": after},
        )
        for i, (text, before, after) in enumerate(rows, 1)
    )


PROBES = (
    *_group(
        "zh",
        "exact",
        True,
        ("夜间开放的阅览室在哪层？", "夜间开放的阅览室在哪层？"),
        ("查一下包裹 PX-741 的签收时间", "查一下包裹 PX-741 的签收时间"),
        ("谁负责雪松展厅的布光？", "谁负责雪松展厅的布光？"),
        ("列出北线 7 月的停靠站", "列出北线 7 月的停靠站"),
    ),
    *_group(
        "zh",
        "format",
        True,
        ("票据扫描仪如何校准？", "  票据扫描仪如何校准？  "),
        ("西门几点停止检票", "西门几点停止检票？"),
        ("查询工单 Ck91 的优先级", "查询工单Ck91的优先级"),
        ("索引重建要多久？", "索引重建要多久?"),
        ("明信片的尺寸是多少", "明信片的尺寸是多少。"),
        ("查询 2025 年的借阅次数", "查询\t2025 年的借阅次数"),
        ("茶室（南楼）如何预约？", "茶室(南楼)如何预约？"),
        ("列出仓库的消防通道", "列出仓库的\n消防通道"),
    ),
    *_group(
        "zh",
        "courtesy",
        True,
        ("照片冲印的费用是多少？", "请问照片冲印的费用是多少？"),
        ("查询白塔站的首班车时间", "麻烦查询白塔站的首班车时间"),
        ("如何更换绘图笔的笔尖？", "你好，如何更换绘图笔的笔尖？"),
        ("列出录音棚的可用话筒", "请列出录音棚的可用话筒，谢谢！"),
        ("退票后多久能收到退款？", "打扰一下，退票后多久能收到退款？"),
        ("帮我查一下木工房的开放时间", "查一下木工房的开放时间"),
        ("能否告诉我东区机房的值班电话？", "东区机房的值班电话？"),
        ("在哪里提交报销单？", "请问，在哪里提交报销单呢？"),
    ),
    *_group(
        "zh",
        "paraphrase",
        True,
        ("怎样修改昵称？", "怎么更改昵称？"),
        ("馆藏目录多久更新一次？", "馆藏目录的更新频率是多少？"),
        ("从车站步行到码头需要多长时间？", "从车站走到码头要多久？"),
        ("纸质门票遗失后如何补办？", "纸质门票丢了怎么补办？"),
        ("展柜的宽度是多少？", "展柜有多宽？"),
        ("本月新增会员有多少人？", "统计这个月新加入的会员人数"),
        ("哪个部门保管备用钥匙？", "备用钥匙由哪个部门保管？"),
        ("如何让视频循环播放？", "怎么让视频反复播放？"),
    ),
    *_group(
        "zh",
        "reordered",
        True,
        ("周六蓝厅有多少场讲座？", "蓝厅周六有多少场讲座？"),
        ("查询东仓上周的到货数量", "查询上周东仓的到货数量"),
        ("在平板上怎样开启字幕？", "怎样在平板上开启字幕？"),
        ("青石桥何时开始施工？", "何时开始修建青石桥？"),
    ),
    *_group(
        "zh",
        "fact",
        False,
        ("列出第 14 批印刷品的抽检结果", "列出第 41 批印刷品的抽检结果"),
        ("查询 3 月 16 日小剧场的演出安排", "查询 3 月 17 日小剧场的演出安排"),
        ("换算 25 毫米厚的板材为英寸", "换算 25 厘米厚的板材为英寸"),
        ("入库温度低于 8 度的箱子有哪些？", "入库温度高于 8 度的箱子有哪些？"),
        ("查询杨柳路公交站的末班时间", "查询杨柳街公交站的末班时间"),
        ("列出折扣不超过 15% 的商品", "列出折扣小于 15% 的商品"),
    ),
    *_group(
        "zh",
        "identifier",
        False,
        ("查询对象键 PhotoBox/May.png 的大小", "查询对象键 photoBox/May.png 的大小"),
        ("读取配置键 LineLimit 的默认值", "读取配置键 lineLimit 的默认值"),
        ("查看分支 release/Zh 的最近提交", "查看分支 release/zh 的最近提交"),
        ("查询文件 /展览/A3/导览.md 的作者", "查询文件 /展览/a3/导览.md 的作者"),
        ("列出名为 阿QBox 的对象的属性", "列出名为 阿qBox 的对象的属性"),
        ("谁创建了对象键 Map.42？", "谁创建了对象键 Map42？"),
    ),
    *_group(
        "zh",
        "relation",
        False,
        ("查找陶然转交给叶青的合同", "查找叶青转交给陶然的合同"),
        ("从松林站到橡树站的班车几点出发？", "从橡树站到松林站的班车几点出发？"),
        ("甲组从乙组借走了几台投影仪？", "乙组从甲组借走了几台投影仪？"),
        ("哪些评论是安平回复小夏的？", "哪些评论是小夏回复安平的？"),
    ),
    *_group(
        "zh",
        "environment",
        False,
        ("测试环境的报表队列长度是多少？", "生产环境的报表队列长度是多少？"),
        ("怎么在安卓端设置离线地图？", "怎么在苹果手机端设置离线地图？"),
        ("查看华东机房的磁盘占用比例", "查看华南机房的磁盘占用比例"),
        ("查询沙盒集群中处于等待状态的任务", "查询预发布集群中处于等待状态的任务"),
    ),
    *_group(
        "zh",
        "intent",
        False,
        ("如何开启出库提醒？", "如何关闭出库提醒？"),
        ("列出已缴费的摊主", "列出未缴费的摊主"),
        ("统计每个分馆的还书数量", "统计所有分馆的还书总量"),
        ("把设备清单导出为 CSV", "把设备清单导出为 PDF"),
    ),
    *_isolation(
        "zh",
        "scope",
        ("本组有哪些可借的相机？", "team-41", "team-42"),
        ("显示我的采购申请进度", "staff/Li", "staff/li"),
        ("哪些工作台空闲？", "workshop", "workshop/west"),
        ("查看当前档案夹的目录", "archive.a", "archive-a"),
    ),
    *_isolation(
        "zh",
        "version",
        ("儿童票适用哪些年龄段？", "policy-3", "policy-4"),
        ("列出西馆的常设展品", "2025-08-01", "2025-08-02"),
        ("木料入库要用哪张表？", "forms-12", "forms-12a"),
        ("通勤车的车费是多少？", "fare-A", "fare-a"),
    ),
    *_group(
        "en",
        "exact",
        True,
        ("Who curates the amber collection?", "Who curates the amber collection?"),
        ("Show the receipt for order BA-502.", "Show the receipt for order BA-502."),
        ("How tall is the north tower?", "How tall is the north tower?"),
        ("List the opening acts for Friday.", "List the opening acts for Friday."),
    ),
    *_group(
        "en",
        "format",
        True,
        ("Where is the loading dock?", "   Where is the loading dock? "),
        ("List the monthly dues.", "List the monthly dues"),
        ("When is the final rehearsal?", "when is the final rehearsal?"),
        ("How long is the coastal path?", "How   long is the coastal   path?"),
        ("Show booking Ta71 for June", "Show booking Ta71\tfor June"),
        ("Where can I park a bicycle?", "Where can I park\na bicycle?"),
        ("How many seats are available?", "HOW MANY SEATS ARE AVAILABLE?"),
        ("What is the artist’s name?", "What is the artist's name?"),
    ),
    *_group(
        "en",
        "courtesy",
        True,
        ("List the guest speakers", "Please list the guest speakers"),
        ("Where do I collect my badge?", "Hi, where do I collect my badge?"),
        ("Show the packing list for crate 83", "Could you show the packing list for crate 83?"),
        ("Find the nearest tram stop", "Find the nearest tram stop, please."),
        ("When does the café close?", "When does the café close? Thanks!"),
        ("Please tell me the name of the ship.", "Tell me the name of the ship."),
        ("What time is the guided tour?", "Excuse me, what time is the guided tour?"),
        ("List the available fabrics", "Would you mind listing the available fabrics?"),
    ),
    *_group(
        "en",
        "paraphrase",
        True,
        ("How much does delivery cost?", "What is the delivery fee?"),
        ("When will my library card expire?", "What is the expiry date of my library card?"),
        ("Who designed the pedestrian bridge?", "Who was the designer of the pedestrian bridge?"),
        ("How do I rename a folder?", "How can I change a folder's name?"),
        ("How often is the roster refreshed?", "What is the roster update frequency?"),
        ("Where is the lost property office?", "Where can I find the lost and found office?"),
        ("How many desks are free?", "Count the unoccupied desks."),
        ("What is the width of the main gate?", "How wide is the main gate?"),
    ),
    *_group(
        "en",
        "reordered",
        True,
        ("On Tuesday, when does the print shop open?", "When does the print shop open on Tuesday?"),
        ("In April, how many bikes were rented?", "How many bikes were rented in April?"),
        (
            "Which films are showing tonight in Hall C?",
            "Which films are showing in Hall C tonight?",
        ),
        ("For the evening shift, who is on call?", "Who is on call for the evening shift?"),
    ),
    *_group(
        "en",
        "fact",
        False,
        ("Show the agenda for room 206.", "Show the agenda for room 260."),
        ("List departures after 17:30.", "List departures after 17:31."),
        ("Convert 12 feet to meters.", "Convert 12 inches to meters."),
        ("Find parcels weighing at least 4 kg.", "Find parcels weighing more than 4 kg."),
        ("Who won the 2023 autumn festival prize?", "Who won the 2024 autumn festival prize?"),
        ("Show the weekly sales for Pine Street.", "Show the weekly sales for Pine Avenue."),
    ),
    *_group(
        "en",
        "identifier",
        False,
        ("Get the size of object key Raft/Log.csv", "Get the size of object key raft/Log.csv"),
        ("Read the value of field ownerID", "Read the value of field ownerId"),
        ("Who owns the branch docs/July?", "Who owns the branch docs/july?"),
        ("Show the date for file /画册/Blue.psd", "Show the date for file /画册/blue.psd"),
        ("List the labels on object Lamp青", "List the labels on object lamp青"),
        ("Describe the key dock_east", "Describe the key dock-east"),
    ),
    *_group(
        "en",
        "relation",
        False,
        ("List parcels sent by Uma to Leo.", "List parcels sent by Leo to Uma."),
        ("When does the ferry leave Cove for Reed?", "When does the ferry leave Reed for Cove?"),
        ("Which files did Ben borrow from Jo?", "Which files did Jo borrow from Ben?"),
        ("Show payments made to Ada by Luis.", "Show payments made to Luis by Ada."),
    ),
    *_group(
        "en",
        "environment",
        False,
        ("Show the staging worker count.", "Show the production worker count."),
        ("How do I set a print margin on Linux?", "How do I set a print margin on Windows?"),
        ("List delayed jobs in the east region.", "List delayed jobs in the west region."),
        ("Show disk capacity on the backup host.", "Show disk capacity on the primary host."),
    ),
    *_group(
        "en",
        "intent",
        False,
        ("How do I enable the preview pane?", "How do I disable the preview pane?"),
        ("Which volunteers have checked in?", "Which volunteers have not checked in?"),
        ("Show average attendance by venue.", "Show total attendance by venue."),
        ("Export the route as a GPX file.", "Export the route as a KML file."),
    ),
    *_isolation(
        "en",
        "scope",
        ("List my active reservations.", "guest-903", "guest-904"),
        ("Show the assigned lockers.", "group/Sky", "group/sky"),
        ("Who is on the mailing list?", "choir", "choir/alto"),
        ("Show all draft invoices.", "shop.w", "shop-w"),
    ),
    *_isolation(
        "en",
        "version",
        ("What is the cancellation window?", "terms-9", "terms-10"),
        ("Show the timetable for the shuttle.", "2026-03", "2026-04"),
        ("How do I open the track mixer?", "v6.2", "v6.2.1"),
        ("Which colors can I order?", "palette-B", "palette-b"),
    ),
)


def corpus_sha256() -> str:
    """Hash the ordered questions, labels and partitions independently of file layout."""
    serialized = json.dumps(
        [asdict(probe) for probe in PROBES],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def observe(probe: Probe) -> bool:
    """Observe a single default cache with no competing entries or shared state."""
    cache = SemanticCache()
    cache.put(probe.source, probe.id, scope=probe.source_scope, version=probe.source_version)
    hit = cache.lookup(probe.query, scope=probe.query_scope, version=probe.query_version)
    return hit is not None


def summarize(rows: Iterable[tuple[Probe, bool]]) -> dict:
    """Rates are fractions. No applicable denominator is reported as JSON null."""
    tp = tn = 0
    fp_ids = []
    fn_ids = []
    for probe, hit in rows:
        if probe.reusable:
            if hit:
                tp += 1
            else:
                fn_ids.append(probe.id)
        elif hit:
            fp_ids.append(probe.id)
        else:
            tn += 1
    fp, fn = len(fp_ids), len(fn_ids)
    positive, negative = tp + fn, tn + fp
    total = positive + negative
    return {
        "total": total,
        "positive": positive,
        "negative": negative,
        "tp": tp,
        "fp": fp,
        "tn": tn,
        "fn": fn,
        "accuracy": (tp + tn) / total if total else None,
        "recall": tp / positive if positive else None,
        "false_hit_rate": fp / negative if negative else None,
        "false_positive_ids": fp_ids,
        "false_negative_ids": fn_ids,
    }


def run_validation() -> dict:
    rows = [(probe, observe(probe)) for probe in PROBES]
    return {
        "corpus_sha256": corpus_sha256(),
        "protocol": "One fresh SemanticCache() per pair, one put and one lookup, default settings.",
        "positive_definition": "The first answer is reusable unchanged for the second request.",
        "rates": {
            "accuracy": "(tp + tn) / total",
            "recall": "tp / positive",
            "false_hit_rate": "fp / negative",
        },
        "overall": summarize(rows),
        "by_language": {
            language: summarize(row for row in rows if row[0].language == language)
            for language in sorted({probe.language for probe in PROBES})
        },
        "by_family": {
            family: summarize(row for row in rows if row[0].family == family)
            for family in sorted({probe.family for probe in PROBES})
        },
        "limitations": [
            "Hand-written, balanced pairs do not estimate production prevalence or external validity.",
            "Each pair assumes a fixed snapshot and literal, case-sensitive object identifiers.",
            "Single-entry hit decisions do not measure ranking, eviction, expiry, or answer quality.",
        ],
    }


if __name__ == "__main__":
    print(json.dumps(run_validation(), indent=2, sort_keys=True))
