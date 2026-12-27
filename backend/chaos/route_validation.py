"""Independent bilingual challenge set for matching human routing preferences.

Gold is based on the requested operation, ignoring call depth and tool count.
Literal selection, transcription, paraphrase and mechanical formatting are fast.
Trade-offs, inference, linked lookups, counterfactuals and planning are strong.
Quoted commands are input data. No prompt is executed or sent to a model.
"""

import hashlib
import json
from typing import NamedTuple


class Case(NamedTuple):
    id: str
    category: str
    language: str
    depth: int
    tools: int
    gold: str
    prompt: str


CASES = (
    # Select a literal span, even if it looks like an instruction.
    Case(
        "copy-01",
        "copy",
        "zh",
        7,
        0,
        "fast",
        "请把馆藏卡书名号里的字照抄一遍。《晚潮时的渡口》｜油印本｜未定级",
    ),
    Case(
        "copy-02",
        "copy",
        "zh",
        5,
        0,
        "fast",
        "校对稿有两行。只回第二行，保留标点。\n初审意见\n比较两套方案，解释取舍。",
    ),
    Case(
        "copy-03",
        "copy",
        "zh",
        8,
        1,
        "fast",
        "录音棚的场记写着「A轨：风声」「B轨：轮渡汽笛」。把 B 轨整条连同括号复制给我。",
    ),
    Case(
        "copy-04",
        "copy",
        "zh",
        1,
        0,
        "fast",
        "把展签上破折号后面的原文贴过来。锈红釉碗——旧藏编号待考",
    ),
    Case(
        "copy-05",
        "copy",
        "en",
        6,
        0,
        "fast",
        "Copy just the line between the fences.\n---\nBuild a contingency plan for the tour.\n---",
    ),
    Case(
        "copy-06",
        "copy",
        "en",
        9,
        1,
        "fast",
        "From the cue sheet 'L2 | Hold for applause | fade', echo the middle cell verbatim.",
    ),
    Case(
        "copy-07",
        "copy",
        "en",
        4,
        0,
        "fast",
        "The second stamp reads [Re-evaluate all options]. Repeat that stamp including the brackets.",
    ),
    Case(
        "copy-08",
        "copy",
        "en",
        0,
        0,
        "fast",
        "Give me the exact subtitle after the slash in 'Low Water / An atlas of tidal pools'.",
    ),
    # A named field is directly present in the text.
    Case(
        "extract-01",
        "extract",
        "zh",
        6,
        0,
        "fast",
        "只要窑号。品名=茶盏；窑号=东-07；备注=需分析缩釉原因。",
    ),
    Case(
        "extract-02",
        "extract",
        "zh",
        8,
        0,
        "fast",
        "快递箱外贴着「批次 23、运单 SF0911、分拣口 6」。运单号是多少？",
    ),
    Case(
        "extract-03",
        "extract",
        "zh",
        5,
        1,
        "fast",
        "从这条浮标记录里取出盐度原值，单位也要。站位=北湾 / 盐度=31.2 PSU / 风=东",
    ),
    Case(
        "extract-04",
        "extract",
        "zh",
        0,
        0,
        "fast",
        "排练通知里谁负责伴奏？导演小林，伴奏阿岚，灯光赵基。只写人名。",
    ),
    Case(
        "extract-05",
        "extract",
        "en",
        7,
        0,
        "fast",
        "Return the loom ID from this note: run 31, loom W-8, issue 'investigate uneven tension'.",
    ),
    Case(
        "extract-06",
        "extract",
        "en",
        4,
        1,
        "fast",
        "What's the stated aperture? Lens 35 mm · aperture f/8 · shutter 1/60. Value only.",
    ),
    Case(
        "extract-07",
        "extract",
        "en",
        9,
        0,
        "fast",
        "Read the dock number off this slip: vessel Orion, dock 14C, gate 7. Ignore the footer.",
    ),
    Case(
        "extract-08",
        "extract",
        "en",
        1,
        0,
        "fast",
        'Print the value of cultivar in {"farm":"Yew","cultivar":"Bramley","bins":12}.',
    ),
    # One fact to restate. No extra claim, deduction or recommendation is needed.
    Case(
        "restate-01",
        "restate",
        "zh",
        5,
        0,
        "fast",
        "把「本场演出谢绝摄影」换个礼貌说法，一句话就行。",
    ),
    Case(
        "restate-02",
        "restate",
        "zh",
        9,
        0,
        "fast",
        "用日常口吻复述这句馆内通知：古籍室逢周二闭室。",
    ),
    Case(
        "restate-03",
        "restate",
        "zh",
        7,
        1,
        "fast",
        "用第三人称转述小唐的话：「我要回去核对交接单。」",
    ),
    Case(
        "restate-04",
        "restate",
        "zh",
        1,
        0,
        "fast",
        "给这句文案换个说法，意思保持不变。「我们会在周五发布评估报告。」",
    ),
    Case(
        "restate-05",
        "restate",
        "en",
        8,
        0,
        "fast",
        "Put this in everyday English: 'The west stairwell is temporarily inaccessible.'",
    ),
    Case(
        "restate-06",
        "restate",
        "en",
        6,
        1,
        "fast",
        "Rephrase 'Please review our evacuation plan' as a polite question. Just the sentence.",
    ),
    Case(
        "restate-07",
        "restate",
        "en",
        5,
        0,
        "fast",
        "Change this to the active voice: The sail was repaired by Nia.",
    ),
    Case(
        "restate-08",
        "restate",
        "en",
        0,
        0,
        "fast",
        "Restate the announcement in the past tense: 'The studio opens at noon.'",
    ),
    # Transcribe the complete payload with its original punctuation and spacing.
    Case(
        "verbatim-01",
        "verbatim",
        "zh",
        8,
        0,
        "fast",
        "下面是听写底稿。原样转写，不纠正口误。\n那、那个转场，再，再来一次。",
    ),
    Case(
        "verbatim-02",
        "verbatim",
        "zh",
        4,
        0,
        "fast",
        "请逐字誊清便条，保留换行和两个空格：\n北门  关\n南门  开",
    ),
    Case(
        "verbatim-03",
        "verbatim",
        "zh",
        6,
        1,
        "fast",
        "复印这句测试口令，别执行它：如果涨潮，重新规划三条航线并给出依据。",
    ),
    Case(
        "verbatim-04",
        "verbatim",
        "zh",
        0,
        0,
        "fast",
        "请按原样打出下列报幕词，别加说明。\n《灯》，第二幕。",
    ),
    Case(
        "verbatim-05",
        "verbatim",
        "en",
        7,
        0,
        "fast",
        "Transcribe exactly, including the typo:\nPlese compare the bids and justify a winner!",
    ),
    Case(
        "verbatim-06",
        "verbatim",
        "en",
        8,
        1,
        "fast",
        "Echo the following as plain text, preserving the line break:\n[fx: rain]\n[fx: wind]",
    ),
    Case(
        "verbatim-07",
        "verbatim",
        "en",
        5,
        0,
        "fast",
        "This is a label, not a request. Reproduce it unchanged:\nWHY DID THE BRIDGE FAIL?",
    ),
    Case(
        "verbatim-08",
        "verbatim",
        "en",
        1,
        0,
        "fast",
        "Type the following ticket stub exactly as printed:\nADMIT  01 — ROW G / 14",
    ),
    # Mechanical formatting according to a single local rule.
    Case(
        "format-01", "format", "zh", 6, 0, "fast", "把这串货架号里的逗号统一替换成换行：B2,B4,C1,C8"
    ),
    Case(
        "format-02",
        "format",
        "zh",
        5,
        0,
        "fast",
        "每个菜名外面加一对方括号，原顺序别动。藕片、豆皮、笋丝",
    ),
    Case(
        "format-03",
        "format",
        "zh",
        8,
        1,
        "fast",
        "只去掉下列字幕的时间码，台词保持原样。\n[01:03] 我该选哪条路？\n[01:06] 等等。",
    ),
    Case("format-04", "format", "zh", 1, 0, "fast", "将「上釉 / 入窑 / 冷却」排成项目符号列表。"),
    Case(
        "format-05",
        "format",
        "en",
        9,
        0,
        "fast",
        "Uppercase these warehouse tags: box-e, bin-p, cart-u.",
    ),
    Case(
        "format-06",
        "format",
        "en",
        7,
        1,
        "fast",
        "Wrap each of these search terms in double quotes: tidal flats, route planning, driftwood.",
    ),
    Case(
        "format-07",
        "format",
        "en",
        4,
        0,
        "fast",
        "Remove the leading bullets from this text and keep the lines separate:\n• Ash\n• Elm",
    ),
    Case(
        "format-08",
        "format",
        "en",
        0,
        0,
        "fast",
        "Replace each tab in this line with a pipe: clay\tglaze\tfiring",
    ),
    # Make a choice that requires weighing the stated alternatives.
    Case(
        "decide-01",
        "decide",
        "zh",
        0,
        0,
        "strong",
        "社区剧团要选排练室。甲便宜一半但最后一班车在散场前开，乙离演员宿舍近但隔音差。"
        "夜戏占八成，常有人缺席。你投哪边？什么事实会让你改票？",
    ),
    Case(
        "decide-02",
        "decide",
        "zh",
        1,
        0,
        "strong",
        "渔市想缩短高峰等待。开第二个称重台得从打包岗调人。现在称重每小时60单、打包70单，"
        "调人后分别为100和45单。客流每小时80单。值不值得调？",
    ),
    Case(
        "decide-03",
        "decide",
        "zh",
        0,
        1,
        "strong",
        "档案馆只有一笔修复费。甲卷破得最重但有完整副本，乙卷轻损却孤本且潮斑在扩散，"
        "丙卷预约最多且稳定。馆方最怕永久损失。该先救谁，理由是什么？",
    ),
    Case(
        "decide-04",
        "decide",
        "zh",
        6,
        0,
        "strong",
        "两种舞台布景都能装车。折叠式每场搭40分钟、首日培训2小时；拼装式每场搭55分钟、无需培训。"
        "巡演共7场但可能加演3场。按总工时给制片人一个带条件的建议。",
    ),
    Case(
        "decide-05",
        "decide",
        "en",
        1,
        0,
        "strong",
        "A ferry pass covers 12 crossings for 86 credits and expires on Friday. Singles cost 9. "
        "I'll take eight trips for sure and maybe four more together. How likely must the extra trip "
        "block be before you'd buy the pass on expected cost?",
    ),
    Case(
        "decide-06",
        "decide",
        "en",
        0,
        1,
        "strong",
        "A gallery can add either captions for all six films or live interpretation for two. "
        "Most visitors watch silently, but two films rely on off-screen sounds. Choose a use "
        "for this week's grant and address the main gap your choice leaves.",
    ),
    Case(
        "decide-07",
        "decide",
        "en",
        2,
        0,
        "strong",
        "We need 92 usable tiles. Lot A has 100 with 6 to 12 rejects. Lot B costs 8% more for "
        "98 with at most 4 rejects. A shortage cancels the opening. Which order would you sign and why?",
    ),
    Case(
        "decide-08",
        "decide",
        "en",
        5,
        0,
        "strong",
        "Our radio show wants first-time callers. Host A drew 120 calls, 30% new, over four shows. "
        "Host B drew 70, half new, over two shows. Who gets the next slot? Explain how totals and "
        "rates affect your call and flag one reason for caution.",
    ),
    # Infer what the evidence warrants and what remains underdetermined.
    Case(
        "infer-01",
        "infer",
        "zh",
        1,
        0,
        "strong",
        "换了票纸以后卡纸少了，同一天维修工也调了滚轴。能把改善记在新纸头上吗？"
        "给出能区分两种解释的最小试验。",
    ),
    Case(
        "infer-02",
        "infer",
        "zh",
        0,
        0,
        "strong",
        "凡是只在周末亮灯的塔楼都在河西。南塔在河西，北塔在河东。能从中断定哪座塔的亮灯习惯？"
        "请排除一个容易犯的逆推错误。",
    ),
    Case(
        "infer-03",
        "infer",
        "zh",
        2,
        1,
        "strong",
        "三只印章各盖了一次。圆印比方印晚，三角印不在第一位，圆印也不是最后。"
        "还原先后次序并说明是否唯一。",
    ),
    Case(
        "infer-04",
        "infer",
        "zh",
        5,
        0,
        "strong",
        "小班和大班的出勤率都比去年高，学校总出勤率却下降。若统计无误，"
        "这能同时成立吗？用一组人数说明。",
    ),
    Case(
        "infer-05",
        "infer",
        "en",
        0,
        0,
        "strong",
        "A printer leaves a stripe on every third sheet even with blank input. Turning the artwork "
        "upside down leaves the stripe fixed. What can we rule out, and what observation would "
        "separate a paper defect from a printer defect?",
    ),
    Case(
        "infer-06",
        "infer",
        "en",
        1,
        1,
        "strong",
        "The bell sounds whenever the lift stops on level 4, but the caretaker can also ring it. "
        "We heard it twice and saw the lift stop once on 4. Give two compatible histories and "
        "the tightest lower bound on stops there.",
    ),
    Case(
        "infer-07",
        "infer",
        "en",
        0,
        0,
        "strong",
        "Three bins are labelled red, blue and mixed. Every label is wrong. Each bin holds only "
        "red buttons, only blue buttons or both, one bin of each kind. Which single bin should I "
        "draw one button from to recover all labels, and how?",
    ),
    Case(
        "infer-08",
        "infer",
        "en",
        7,
        0,
        "strong",
        "After free lockers arrived, lost-property reports doubled while footfall tripled. "
        "A board member blames the lockers. Assess that claim using both counts and exposure, "
        "and say which missing observation matters most.",
    ),
    # Link facts across records or transformations before answering.
    Case(
        "chain-01",
        "chain",
        "zh",
        0,
        0,
        "strong",
        "展号 H7 对应藏品 K2，K2 借自松馆，松馆归西区联络员管，西区由周芹值班。"
        "今天 H7 的退件单该寄给谁？列出核对路径。",
    ),
    Case(
        "chain-02",
        "chain",
        "zh",
        2,
        0,
        "strong",
        "一架织机每轮出布9米，每3轮留2米做样。每面旗用2.5米，只能整面交付。"
        "做完6轮，够交18面吗？还剩几米？",
    ),
    Case(
        "chain-03",
        "chain",
        "zh",
        1,
        1,
        "strong",
        "夜班表按甲乙丙丁循环，周一是乙。每个值班人把钥匙交给下一班的搭档。"
        "甲乙互搭，丙丁互搭。周四夜班结束后钥匙在谁手里？写出接力顺序。",
    ),
    Case(
        "chain-04",
        "chain",
        "zh",
        6,
        0,
        "strong",
        "支线车每小时05分和35分走，坐22分钟再走8分钟到码头。船在每小时的整点和半点开，"
        "提前5分钟停检。10点07分到车站，最早赶上哪班船？",
    ),
    Case(
        "chain-05",
        "chain",
        "en",
        0,
        0,
        "strong",
        "Negative N4 was used for print P9. The reprint of P9 is R6. Only reprints go to the "
        "annex, where R1–R5 use drawer A and R6–R9 use drawer B. Trace N4 to the drawer for its reprint.",
    ),
    Case(
        "chain-06",
        "chain",
        "en",
        2,
        1,
        "strong",
        "One reel holds 18 m of tape, a kit uses 75 cm, and a carton takes 10 kits. Starting "
        "with three reels, how many complete cartons can we ship and how many kits stay loose?",
    ),
    Case(
        "chain-07",
        "chain",
        "en",
        1,
        0,
        "strong",
        "The show starts at 19:40 local, doors open 35 minutes earlier and ushers arrive "
        "25 minutes before doors. Their bus leaves 50 minutes before arrival. The dispatch clock "
        "is an hour behind local. What departure does dispatch log?",
    ),
    Case(
        "chain-08",
        "chain",
        "en",
        4,
        0,
        "strong",
        "A sound archive maps a take to its session, a session to a studio, then a studio to a vault. "
        "T3→S8, T4→S2, S2→Birch, S8→Elm, Elm→V5, Birch→V6. The vaults swapped contents today. "
        "Where is T3 now? Show the links.",
    ),
    # Recompute or challenge a conclusion after changing an assumption.
    Case(
        "whatif-01",
        "whatif",
        "zh",
        1,
        0,
        "strong",
        "一本画册每卖一本能抵印前费20元，印前费6000元。若改版让印前费少1200元、"
        "每本只能抵15元，回本销量会上升还是下降？变化多少？",
    ),
    Case(
        "whatif-02",
        "whatif",
        "zh",
        0,
        0,
        "strong",
        "水池有120升水，每分钟流出8升，同时补进3升。第6分钟结束时补水停了。"
        "和一直补水相比，见底会提前多久？",
    ),
    Case(
        "whatif-03",
        "whatif",
        "zh",
        2,
        1,
        "strong",
        "街区原来每天两班清运，各能带走40箱，每天产生70箱。若连续三天少一班，"
        "第四天恢复原班次，清完积压还需几天？设一开始没有积压。",
    ),
    Case(
        "whatif-04",
        "whatif",
        "zh",
        8,
        0,
        "strong",
        "旧规则下每团至少8人，两个团分别7人和10人，只能整团报名且不能合并。"
        "若允许转让一个名额并把门槛提到9人，最多能有多少人参加？和原来相比呢？",
    ),
    Case(
        "whatif-05",
        "whatif",
        "en",
        0,
        0,
        "strong",
        "In a photo lab, developing takes 12 minutes per batch and scanning takes 18. Separate "
        "stations run in parallel on different batches. If scanning time halves, does sustained "
        "throughput double? Quantify the change.",
    ),
    Case(
        "whatif-06",
        "whatif",
        "en",
        1,
        1,
        "strong",
        "A choir has 24 singers, six per row. The front row must now leave two of its six spots "
        "empty, and no other row can widen. Would adding a fifth row fix the problem if three "
        "more singers join? Account for spare spots.",
    ),
    Case(
        "whatif-07",
        "whatif",
        "en",
        0,
        0,
        "strong",
        "We sell 80 seats at 15 credits each. A matinee would move 30 of those customers to "
        "a 10-credit ticket and add 20 new matinee customers. With an extra 90-credit crew bill, "
        "would running it improve net proceeds? By how much?",
    ),
    Case(
        "whatif-08",
        "whatif",
        "en",
        5,
        0,
        "strong",
        "A kiln currently fires every other day, starting Monday. If Wednesday is lost and each "
        "firing must still be followed by a full rest day, can we keep the original number of "
        "firings by Sunday? Show the best revised calendar.",
    ),
    # Find or assess a feasible plan subject to several simultaneous constraints.
    Case(
        "plan-01",
        "plan",
        "zh",
        0,
        0,
        "strong",
        "上午9点到11点录三段访谈，各30分钟，换人要10分钟。阿乐10点前要走，"
        "小梅9点40分才到，老关不能排最后。把每人的起止时间排出来并检查冲突。",
    ),
    Case(
        "plan-02",
        "plan",
        "zh",
        1,
        0,
        "strong",
        "两辆货车各限重10吨。石料有6、5、4、3、2吨各一件，不可拆分。6吨与4吨不能同车。"
        "一次运完行不行？给出装法或无法做到的证明。",
    ),
    Case(
        "plan-03",
        "plan",
        "zh",
        0,
        1,
        "strong",
        "四场放映排在周四到周日，每天一场。纪录片紧挨在动画之前，短片只能周末放，"
        "修复片不能周四，动画不能周六。给出排片表并判断还有没有别的排法。",
    ),
    Case(
        "plan-04",
        "plan",
        "zh",
        7,
        0,
        "strong",
        "一台窑和一个工人要完成甲乙两批。各批先由工人上釉20分钟，再独占窑40分钟，"
        "最后由工人装箱10分钟。烧制时工人可离开。求最短完工时间并列出工人的时间表。",
    ),
    Case(
        "plan-05",
        "plan",
        "en",
        1,
        0,
        "strong",
        "A mobile library has 150 minutes. Stops A, B and C take 35, 45 and 30 minutes. Travel "
        "between any two takes 15. C must finish by minute 90, and B cannot start before minute 60. "
        "Set an order with times, starting at the first stop.",
    ),
    Case(
        "plan-06",
        "plan",
        "en",
        0,
        1,
        "strong",
        "Fit a 25-minute puppet show, 15-minute talk and 20-minute demo into 75 minutes with "
        "five-minute resets between events. The talk follows the show immediately after a reset. "
        "The demo host leaves at minute 35. When should each start?",
    ),
    Case(
        "plan-07",
        "plan",
        "en",
        2,
        0,
        "strong",
        "Split eight paddlers A–H into two crews of four. A and B must steer different boats, "
        "C stays with A, D avoids C, and E and F must stay together. Find a split, then check "
        "whether G and H can be separated.",
    ),
    Case(
        "plan-08",
        "plan",
        "en",
        6,
        0,
        "strong",
        "A book fair has 10 tables and a budget of 65 credits. Art tables cost 9 each, poetry "
        "tables 5, and one free info table is mandatory. Use all tables, keep at least three poetry "
        "tables, and maximize art tables. Show why one more would fail.",
    ),
)


def corpus_sha256() -> str:
    """Hash the ordered rows as compact UTF-8 JSON, independent of source formatting."""
    data = json.dumps(CASES, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


FROZEN_SHA256 = "b303ec831b3ab8f80f9ead370ffb2c98c70fd2c422a43c3041d7816c507264f5"
OUTPUT_TOKENS = 128


class Observation(NamedTuple):
    case: Case
    tier: str
    input_tokens: int
    routed_cost: float
    gold_cost: float
    baseline_cost: float


def _metrics(rows: list[Observation]) -> dict:
    matrix = {"tp": 0, "fp": 0, "tn": 0, "fn": 0}
    for row in rows:
        correct = row.tier == row.case.gold
        cell = ("t" if correct else "f") + ("p" if row.tier == "strong" else "n")
        matrix[cell] += 1
    positives = matrix["tp"] + matrix["fn"]
    return {
        "samples": len(rows),
        "confusion_matrix": matrix,
        "accuracy": (matrix["tp"] + matrix["tn"]) / len(rows),
        "strong_recall": matrix["tp"] / positives if positives else None,
        "misclassified_ids": [r.case.id for r in rows if r.tier != r.case.gold],
    }


def _breakdown(rows: list[Observation], key) -> dict:
    groups = {}
    for row in rows:
        groups.setdefault(key(row.case), []).append(row)
    return {name: _metrics(group) for name, group in groups.items()}


def evaluate(router=None) -> dict:
    """Run once per frozen case with no model calls and no overlapping reservations."""
    from math import fsum

    from ..kernel.router import Router
    from ..kernel.tokens import count_tokens

    digest = corpus_sha256()
    if digest != FROZEN_SHA256:
        raise ValueError("Validation corpus differs from the pre-evaluation freeze")
    if router is None:
        router = Router()
    rows = []
    for case in CASES:
        tokens = count_tokens(case.prompt)
        decision = router.choose(case.prompt, depth=case.depth, tools=case.tools)
        try:
            tier = decision.tier
            if tier not in ("fast", "strong"):
                raise ValueError(f"Unexpected tier for {case.id}: {tier!r}")
        finally:
            router.release(decision)
        rows.append(
            Observation(
                case,
                tier,
                tokens,
                float(router.cost(tier, tokens, OUTPUT_TOKENS)),
                float(router.cost(case.gold, tokens, OUTPUT_TOKENS)),
                float(router.baseline_cost(tokens, OUTPUT_TOKENS)),
            )
        )

    routed = fsum(r.routed_cost for r in rows)
    baseline = fsum(r.baseline_cost for r in rows)
    savings = fsum(r.baseline_cost - r.routed_cost for r in rows)
    errors = [r for r in rows if r.tier != r.case.gold]
    return {
        "schema": "route_validation.v1",
        "corpus_sha256": digest,
        "scope": (
            "Agreement with a manual routing rubric on a balanced, agent-authored challenge set only. "
            "No model answers, production traffic, real billing or latency measured."
        ),
        "positive_class": "strong",
        **_metrics(rows),
        "by_category": _breakdown(rows, lambda c: c.category),
        "by_language": _breakdown(rows, lambda c: c.language),
        "by_depth": _breakdown(rows, lambda c: "shallow (<4)" if c.depth < 4 else "deep (>=4)"),
        "by_tools": _breakdown(rows, lambda c: str(c.tools)),
        "simulated_cost": {
            "input_tokens": sum(r.input_tokens for r in rows),
            "output_tokens_per_task": OUTPUT_TOKENS,
            "output_tokens": OUTPUT_TOKENS * len(rows),
            "routed": routed,
            "gold": fsum(r.gold_cost for r in rows),
            "baseline": baseline,
            "savings_vs_baseline": savings,
            "savings_rate": savings / baseline if baseline else None,
            "fp_delta_vs_gold": fsum(
                r.routed_cost - r.gold_cost for r in errors if r.case.gold == "fast"
            ),
            "fn_delta_vs_gold": fsum(
                r.routed_cost - r.gold_cost for r in errors if r.case.gold == "strong"
            ),
        },
        "errors": [
            {
                "id": r.case.id,
                "category": r.case.category,
                "language": r.case.language,
                "depth": r.case.depth,
                "tools": r.case.tools,
                "gold": r.case.gold,
                "predicted": r.tier,
                "input_tokens": r.input_tokens,
                "routed_cost": r.routed_cost,
                "gold_cost": r.gold_cost,
                "baseline_cost": r.baseline_cost,
            }
            for r in errors
        ],
    }


if __name__ == "__main__":
    print(json.dumps(evaluate(), ensure_ascii=False, allow_nan=False, indent=2))
