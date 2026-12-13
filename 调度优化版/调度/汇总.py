"""只使用输入参数、班次实绩和可复核的固定班次基准。"""

from collections import Counter
from decimal import Decimal

from 调度.串点配车 import templates
from 调度.复核 import result_days, verify
from 调度.数据 import load_inputs
from 调度.文件 import read, require, write
from 调度.计费 import FEES, TYPES, money, plan

__all__ = ["fixed_baseline", "collect"]


def fixed_baseline(data, days):
    """按原预排直达车数计算基准五项成本，独立于任何预测档。"""
    routes, _, _, groups = load_inputs(data, days)
    direct, _ = templates(data, routes)
    costs = Counter()
    loaded = capacity = hired = 0
    for group in groups.values():
        for a, r in group:
            key = r["线路"], r["班次"]
            cap = TYPES[r["车型"]][0]
            quote = plan(int(a["实际笼量"]), cap, direct[key].fare, int(r["预排自有车"]))
            require(quote.hired <= int(r["应急外包上限辆"]), f"基准超出外包上限 {key}")
            loaded += quote.own_load
            capacity += cap * quote.own
            hired += quote.hired
            costs.update(dict(zip(FEES, quote.fees, strict=True)))
    return dict(
        回放天数=days,
        有效班次=sum(len(group) for group in groups.values()),
        清运笼量=sum(int(a["实际笼量"]) for group in groups.values() for a, _ in group),
        总成本元=money(sum(costs.values())),
        自有起运装载率=round(loaded / capacity, 6),
        外包趟=hired,
        **{k: money(costs[k]) for k in (*FEES, "调拨费元")},
    )


def _audit_windows(hist, quality, days, kinds):
    """核对每次决策时间和车型覆盖，防止漏一日又重复另一日。"""
    decisions = Counter((int(r["决策日"]), int(r["目标日"])) for r in hist)
    expected = Counter((d, d + lead) for d in range(1, days) for lead in (1, 2) if d + lead <= days)
    require(decisions == expected, "情景审计的决策日与目标日覆盖错误")
    for r in hist:
        # 只允许决策日及以前的历史，不能使用目标日实绩。
        issued, target = int(r["决策日"]), int(r["目标日"])
        for item in r["历史日"].split("|"):
            if item:
                require(1 <= int(item) <= issued < target, "使用了尚未揭示的历史记录")
    windows = Counter((int(r["决策日"]), r["车型"]) for r in quality)
    require(windows == Counter((d, k) for d in range(1, days) for k in kinds), "车队窗口覆盖错误")
    gaps = []
    for r in quality:
        require(r["全窗口可调预计元"] != "" and r["全窗口可调下界元"] != "", "缺少窗口报价或下界")
        gap = Decimal(r["全窗口可调预计元"]) - Decimal(r["全窗口可调下界元"])
        require(gap >= 0, "窗口下界高于预计费用")
        gaps.append(gap)
    return gaps.count(0), max(gaps, default=Decimal(0))


def _collect_case(folder, data, days, base):
    proof = verify(data, folder, days)
    require(
        {k: str(v) for k, v in proof.items()} == read(folder, "独立复核.csv")[0],
        f"复核记录不一致 {folder}",
    )
    (s,) = read(folder, "全期汇总.csv")
    (metrics,) = read(folder, "运行指标.csv")
    level = folder.name[:-1]
    require(s["预测误差档"] == level + "%", f"目录名与预测档不一致 {folder}")
    baseline = Decimal(base["总成本元"])
    require(Decimal(s["固定基准元"]) == baseline, "固定班次成本与输入不符")
    cost = Decimal(s["总成本元"])
    delivery = read(folder, "逐班接运.csv")
    gaps = sum(int(x["有货到访零接运"]) for x in delivery)
    missed = sum(x["承诺"] == "取消转串点" and int(x["有货到访零接运"]) for x in delivery)
    loads = [
        list(map(int, r["各站卸笼"].split("|")))
        for r in read(folder, "车趟实绩.csv")
        if r["方式"] == "串点"
    ]
    multi = sum(sum(q > 0 for q in row) >= 2 for row in loads)
    quality = read(folder, "求解质量.csv")
    hist = read(folder, "情景审计.csv")
    kinds = {r["车型"] for r in delivery}
    closed, largest = _audit_windows(hist, quality, days, kinds)
    elapsed = Decimal(metrics["回放及复核秒"])
    require(elapsed >= 0 and metrics["五分钟内"] in ("0", "1"), "计时记录无效")
    require(elapsed == 300 or int(metrics["五分钟内"]) == (elapsed < 300), "五分钟标志与耗时不符")
    return dict(
        方案=folder.parent.name,
        档=level,
        回放天数=days,
        有效班次=proof["班次"],
        清运笼量=proof["整笼"],
        总成本元=cost,
        固定基准元=baseline,
        较固定节省元=baseline - cost,
        较固定节省百分数=round(100 * (baseline - cost) / baseline, 3),
        时效达成率=s["时效达成率"],
        调拨车次=s["调拨车次"],
        外包趟=s["外包趟"],
        串点趟=s["串点趟"],
        实际多站卸货趟=multi,
        串点零卸站次=sum(row.count(0) for row in loads),
        串点一笼站次=sum(row.count(1) for row in loads),
        有货到访零接运班次=gaps,
        取消转串点但全外包班次=missed,
        **{k: s[k] for k in (*FEES, "调拨费元")},
        **metrics,
        达到下界窗口数=closed,
        窗口总数=len(quality),
        最大窗口差额元=largest,
    )


def collect(root, data, *, folders=None):
    if folders is None:
        folders = sorted(p.parent for p in root.glob("*/*档/独立复核.csv"))
    require(folders, "未找到已完成的回放")
    days = result_days(folders[0])
    require(all(result_days(f) == days for f in folders), "比较方案须使用同一回放天数")
    base = fixed_baseline(data, days)
    rows = [_collect_case(f, data, days, base) for f in folders]
    write(root, "固定基准.csv", [base])
    write(root, "三档成本对照.csv", rows)
    report = [
        "# 顺丰赛题 1.2 回放结果",
        "",
        f"本次回放 {days} 天，固定基准为 {Decimal(base['总成本元']):,.2f} 元。每个方案均已逐车复核。",
        "",
        "| 方案 | 预测档 | 总成本（元） | 较固定节省 | 时效达成率 | 自有起运装载率 | 串点路线趟 | 多站实卸趟 | 用时（秒） |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in rows:
        load = format(float(r["自有起运装载率"]), ".2%") if r["自有起运装载率"] else "无自有趟"
        report.append(
            f"| {r['方案']} | {int(r['档'])}% | {r['总成本元']:,.2f} | {r['较固定节省百分数']}% | "
            f"{r['时效达成率']} | {load} | {r['串点趟']} | "
            f"{r['实际多站卸货趟']} | {r['回放及复核秒']} |"
        )
    report += [
        "",
        "多站实卸要求同一趟至少向两个不同流向实际卸货。五项费用、外包和调拨见同目录 CSV。",
        "达到下界仅指对应候选报价下的车队窗口。用时包含回放、写表及独立复核。",
    ]
    (root / "结果说明.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    return rows
