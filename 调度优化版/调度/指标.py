"""回放后的逐班运输核对、预测误差与分段统计。"""

from collections import Counter, defaultdict
from datetime import date, timedelta

from 调度.文件 import read, require, write
from 调度.计费 import TYPES

# 《数据说明》日序 1 的公历日期。锁定日 0 代表期初。
FIRST_DAY = date(2026, 11, 2)


def line_results(folder, actual, routes):
    counters = defaultdict(Counter)
    for row in read(folder, "车趟实绩.csv"):
        for line, drop in zip(row["依次线路"].split("|"), map(int, row["各站卸笼"].split("|"))):
            key = int(row["日序"]), line, row["班次"]
            counters[key][row["方式"]] += drop
            if row["方式"] == "串点":
                counters[key]["到访"] += 1
    records = []
    for r in read(folder, "减班台账.csv"):
        d, i, s = int(r["目标日"]), r["线路"], r["班次"]
        rec = counters[d, i, s]
        q = actual[d][i, s]
        if sum(rec[m] for m in ("自有直达", "串点", "外包")) != q:
            raise ValueError("逐站卸量和与实际需求不符")
        records.append(
            dict(
                日序=d,
                线路=i,
                班次=s,
                车型=routes[i, s]["车型"],
                承诺=r["承诺"],
                实际笼量=q,
                直达笼=rec["自有直达"],
                串点笼=rec["串点"],
                外包笼=rec["外包"],
                串点到访趟=rec["到访"],
                串点接运率=round(rec["串点"] / q, 6) if q else "",
                有货到访零接运=int(q > 0 and rec["到访"] > 0 and rec["串点"] == 0),
            )
        )
    write(folder, "逐班接运.csv", records)


def forecast_metrics(rows):
    result = []
    for lead in (1, 2):
        part = [r for r in rows if r["提前天数"] == lead]
        for col in ("发布预测", "模型预测"):
            line = defaultdict(Counter)
            errors = []
            wrong = 0
            for r in part:
                q, p = r["实际笼量"], r[col]
                a = line[r["目标日"], r["线路"]]
                a["q"] += q
                a["p"] += p
                if q:
                    errors.append(abs(q - p) / q)
                cap = TYPES[r["车型"]][0]
                wrong += (p + cap - 1) // cap != (q + cap - 1) // cap
            daily = [abs(a["q"] - a["p"]) / a["q"] for a in line.values() if a["q"]]
            result.append(
                dict(
                    提前天数=lead,
                    口径=col,
                    班次MAPE百分数=100 * sum(errors) / len(errors) if errors else "",
                    线路日MAPE百分数=100 * sum(daily) / len(daily) if daily else "",
                    整车档位误判=wrong,
                    班次MAPE有效样本数=len(errors),
                    线路日MAPE有效样本数=len(daily),
                )
            )
    return result


def dispatch_plan(folder, routes):
    """仅从两份承诺与线路模板还原前置计划，支持在货量和外包实绩揭示之前单独调用。

    直达动作相对原预排。串点每趟按到访的流向分别登记，共享到访不可跨行累加为发车数。
    """
    commitments = {}
    for row in read(folder, "减班台账.csv"):
        d, line, shift = int(row["目标日"]), row["线路"], row["班次"]
        key = d, line, shift
        require(key not in commitments and (line, shift) in routes, f"减班记录重复或无线路模板 {key}")
        require(int(row["锁定日"]) == max(0, d - 2), f"减班提前期错误 {key}")
        commitments[key] = row

    direct = Counter()
    shared = defaultdict(Counter)
    for row in read(folder, "路线承诺.csv"):
        d, shift, n = int(row["目标日"]), row["班次"], int(row["趟数"])
        lines = row["依次线路"].split("|")
        require(int(row["锁定日"]) == d - 1 and n > 0, f"路线锁定日或趟数异常 {row['路线']}")
        for line in lines:
            key = d, line, shift
            require(key in commitments, f"已锁路线缺少减班记录 {key}")
            if len(lines) == 1:
                direct[key] += n
            else:
                shared[key][row["路线"]] += n

    plans = []
    for key, row in commitments.items():
        d, line, shift = key
        route = routes[line, shift]
        departure = int(route["发车分钟"])
        base = int(route["预排自有车"])
        retained = base if row["承诺"] == "保留直达" else 0
        locked = direct[key]
        visits = shared[key]
        require(locked >= retained and (retained > 0 or locked == 0), f"直达趟数违反承诺 {key}")
        require(row["承诺"] != "取消转串点" or visits, f"拟串点班次未安排到访 {key}")
        delta = locked - base
        plans.append(
            dict(
                日期=(FIRST_DAY + timedelta(days=d - 1)).isoformat(),
                日序=d,
                中心=route["中心"],
                线路=line,
                班次=shift,
                车型=route["车型"],
                计划发车分钟=departure,
                计划发车时刻=f"{departure // 60:02d}:{departure % 60:02d}",
                减班锁定日=int(row["锁定日"]),
                减班承诺=row["承诺"],
                增车与路线锁定日=d - 1,
                原预排直达趟=base,
                保留原直达趟=retained,
                减少直达趟=base - retained,
                追加直达趟=locked - retained,
                锁定直达趟=locked,
                直达趟数变化=delta,
                直达动作="提频" if delta > 0 else "减车" if delta < 0 else "维持",
                串点共享到访趟=visits.total(),
                可接运串点趟=0 if row["承诺"] == "取消转外包" else visits.total(),
                串点明细_路线及趟数="|".join(f"{name}={n}" for name, n in sorted(visits.items())),
            )
        )
    write(folder, "线路发运计划.csv", plans)


def dispatch_details(folder, routes):
    """报告共享路径和直达增减，保留原始车趟及计费结果。"""
    dispatch_plan(folder, routes)
    legs, changes = [], []
    counts = defaultdict(Counter)
    services = defaultdict(list)
    multi = single = empty = 0
    no_drop = 0
    for r in read(folder, "车趟实绩.csv"):
        day, shift = r["日序"], r["班次"]
        lines = r["依次线路"].split("|")
        drops = list(map(int, r["各站卸笼"].split("|")))
        ends = map(int, r["各站卸毕分钟"].split("|"))
        remaining = int(r["起运笼量"])
        if r["方式"] == "串点":
            stops = sum(q > 0 for q in drops)
            multi += stops >= 2
            single += stops == 1
            empty += stops == 0
            no_drop += drops.count(0)
        capacity = TYPES[r["车型"]][0]
        for j, (line, drop, end) in enumerate(zip(lines, drops, ends, strict=True), 1):
            key = day, line, shift
            counts[key][r["方式"]] += 1
            if r["方式"] == "串点":
                counts[key]["正卸"] += drop > 0
                services[key].append(f"{r['路线']}/{r['车辆']}/{drop}")
            if not 0 <= drop <= remaining <= capacity:
                raise ValueError(f"分段载量不符 {key}")
            legs.append(
                dict(
                    日序=day,
                    班次=shift,
                    趟号=r["趟号"],
                    车辆=r["车辆"],
                    车型=r["车型"],
                    方式=r["方式"],
                    路线=r["路线"],
                    段序=j,
                    驶往线路=line,
                    段上笼数=remaining,
                    容量=capacity,
                    装载率百分数=round(remaining * 100 / capacity, 3),
                    本站卸笼=drop,
                    卸毕分钟=end,
                    卸毕余量分钟=int(routes[line, shift]["最晚卸毕分钟"]) - end,
                )
            )
            remaining -= drop
        if remaining:
            raise ValueError("末站未卸清")
    gaps = 0
    for r in read(folder, "逐班接运.csv"):
        key = r["日序"], r["线路"], r["班次"]
        route = routes[key[1:]]
        a = counts[key]
        orig = int(route["预排自有车"])
        delta = a["自有直达"] - orig
        gaps += r["承诺"] == "取消转串点" and r["有货到访零接运"] == "1"
        changes.append(
            dict(
                **r,
                中心=route["中心"],
                原预排直达趟=orig,
                锁定直达趟=a["自有直达"],
                直达趟数变化=delta,
                直达动作="加车" if delta > 0 else "减车" if delta < 0 else "维持",
                串点实卸趟=a["正卸"],
                串点明细_路线及车号及卸笼="|".join(services[key]),
                外包趟=a["外包"],
            )
        )
    write(folder, "逐班决策.csv", changes)
    write(folder, "逐段载笼.csv", legs)
    write(
        folder,
        "串点统计.csv",
        [
            dict(
                串点路线趟=multi + single + empty,
                实际多站卸货趟=multi,
                仅一站卸货趟=single,
                全程未卸货趟=empty,
                串点零卸站次=no_drop,
                取消转串点但全外包班次=gaps,
            )
        ],
    )
