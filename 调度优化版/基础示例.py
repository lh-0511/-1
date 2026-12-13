"""求解题面两道教学例，另从正式数据复算首日 R0102 早班。教学例不参与滚动预测。"""

import argparse
from pathlib import Path

from 调度.七日车队 import fleet
from 调度.串点配车 import templates
from 调度.数据 import load_inputs, validate_tariff
from 调度.文件 import read, require, write
from 调度.联合配载 import COMBO, KEEP, Shift, execute_shift, frontier
from 调度.计费 import FEES, TYPES, balanced, money, plan
from 调度.配置 import DATA, ROOT

# 题面第 4 页给出的教学输入。上一周周日全休，本周需求在周前已知。
VEHICLES = "ABCD"
WEEK = (320, 300, 340, 380, 420, 300, 200)
REGULAR = 3
PAIR = (180, 180)
CAPACITY = TYPES["30T"][0]


def _join(items):
    return "|".join(map(str, items))


def _fees(plans):
    components = [sum(row) for row in zip(*(p.fees for p in plans), strict=True)]
    return {
        **dict(zip(FEES, map(money, components), strict=True)),
        "调拨费元": money(0),
        "总成本元": money(sum(components)),
    }


def _comparison(case, name, plans, own, baseline):
    cost = sum(p.total for p in plans)
    return dict(
        示例=case,
        方案=name,
        自有趟=own,
        **_fees(plans),
        较对照节省元=money(baseline - cost),
        节省比例=f"{(baseline - cost) / baseline:.2%}",
    )


def solve_week(route, demand=WEEK):
    """先按各车数形成报价，再由七日车队选择每天车数。按连续出勤从短到长分车。"""
    center = "C01"
    cars = {v: (center, "30T", 0) for v in VEHICLES}
    rows, summary = [], []
    for label, options in (("固定班次", (REGULAR,)), ("动态加减车", range(len(cars) + 1))):
        tables = []
        for q in demand:
            quotes = {n: plan(q, CAPACITY, route.fare, n) for n in options}
            tables.append({center: {n: (p.total, p) for n, p in quotes.items()}})
        solved, _ = fleet(tables, cars, (), 0, [{center: route.dep} for _ in demand])
        streak = dict.fromkeys(cars, 0)
        plans = []
        for day, (q, counts, table) in enumerate(zip(demand, solved.counts, tables, strict=True), 1):
            n = counts[center]
            p = table[center][n][1]
            plans.append(p)
            pool = sorted((s, v) for v, s in streak.items() if s < 6)
            require(n <= len(pool), "排班超出当日可用车数")
            on = sorted(v for _, v in pool[:n])
            streak = {v: s + 1 if v in on else 0 for v, s in streak.items()}
            own = balanced(p.own_load, n)
            ext = balanced(p.hired_load, p.hired)
            require(sum(own + ext) == q and all(0 <= x <= CAPACITY for x in own + ext), "周排班载量不符")
            rows.append(
                dict(
                    方案=label,
                    星期="周" + "一二三四五六日"[day - 1],
                    线路=route.name,
                    班次=route.shift,
                    车型="30T",
                    需求笼=q,
                    日常预排=REGULAR,
                    决策="加车" if n > REGULAR else "减车" if n < REGULAR else "维持",
                    自有趟=n,
                    车号及装载笼=_join(f"{v}={x}" for v, x in zip(on, own, strict=True)),
                    休车=_join(sorted(set(cars) - set(on))) or "无",
                    外包趟=p.hired,
                    外包逐车装载笼=_join(ext),
                    外包笼=p.hired_load,
                    **_fees([p]),
                )
            )
        require(sum(p.total for p in plans) == solved.cost, "排班与逐车计费不符")
        if label == "固定班次":
            baseline = solved.cost
        summary.append(_comparison("一", label, plans, sum(p.own for p in plans), baseline))
    return rows, summary


def solve_pair(direct, combo, limits, demand=PAIR):
    """比较题设两种结构。分别保留两条直达，或都减班转串点，趟数和装卸量均由模型求解。"""
    rows, summary = [], []
    for label, paths, intention in (("独立加车", (), KEEP), ("提频串点", (combo,), COMBO)):
        sh = Shift(direct, paths, limits, CAPACITY)
        flags = (intention,) * len(direct)
        quotes = frontier(sh, demand, flags)
        fee, n, book = min((cost, n, b) for n, (cost, b) in quotes.items() if n <= len(VEHICLES))
        ids = iter(VEHICLES)
        booked = tuple(tuple(next(ids) for _ in range(count)) for count in book)
        result = execute_shift(sh, demand, flags, booked, tie_break=True)
        trips = [trip for _, trip in result]
        require(sum(t.total for t in trips) == fee, "示例二实绩与最优报价不符")
        if label == "独立加车":
            baseline = fee
        summary.append(_comparison("二", label, trips, n, baseline))
        for v, t in result:
            p = t.route
            segments = [sum(t.loads[i:]) for i in range(len(t.loads))]
            require(
                0 <= segments[0] <= CAPACITY and max(p.finish) <= 1440 + 14 * 60 and p.back <= 1440,
                "示例二容量或时效不符",
            )
            rows.append(
                dict(
                    方案=label,
                    车号=v or "应急外包",
                    车型="30T",
                    班次=p.shift,
                    路线=p.name,
                    去程公里=p.km,
                    依次线路=_join(p.lines),
                    各段载笼=_join(segments),
                    各站卸笼=_join(t.loads),
                    起运装载率=f"{segments[0] / CAPACITY:.2%}",
                    发车分钟=p.dep,
                    各站卸毕分钟=_join(p.finish),
                    返场分钟=p.back,
                    **_fees([t]),
                )
            )
    return rows, summary


def _first_shift(data, route):
    def select(file, day):
        (row,) = (
            r
            for r in read(data, file)
            if (r[day], r["线路"], r["班次"]) == ("1", route.name, route.shift)
        )
        return row

    q = int(select("04_实际需求.csv", "日序")["实际笼量"])
    n = int(select("07_期初锁定班次.csv", "目标日序")["期初已承诺自有车数"])
    p = plan(q, CAPACITY, route.fare, n)
    return dict(
        日序=1,
        线路=route.name,
        班次=route.shift,
        车型="30T",
        直达公里=route.km,
        实际笼量=q,
        期初已锁车数=n,
        额定笼位=CAPACITY,
        起运装载率=f"{p.own_load / (n * CAPACITY):.2%}",
        **_fees([p]),
    )


def generate(output, data=DATA):
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise FileExistsError(f"{output} 已有内容，请指定空目录")
    validate_tariff(data)
    routes, *_ = load_inputs(data)
    direct, combos = templates(data, routes)
    pair = tuple(direct[line, "1"] for line in ("R0101", "R0102"))
    combo = next(p for p in combos["C01", "30T", "1"] if p.name == "S010102")
    limits = tuple(int(routes[p.name, p.shift]["应急外包上限辆"]) for p in pair)
    week_rows, week_summary = solve_week(pair[0])
    pair_rows, pair_summary = solve_pair(pair, combo, limits)
    check = _first_shift(data, pair[1])
    output.mkdir(parents=True, exist_ok=True)
    write(output, "示例一逐日排班.csv", week_rows)
    write(output, "示例二逐车配载.csv", pair_rows)
    write(output, "首日R0102早班复算.csv", [check])
    write(output, "基础示例对照.csv", week_summary + pair_summary)
    return week_summary + pair_summary, check


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--输出", type=Path, default=ROOT / "基础示例结果")
    args = parser.parse_args()
    try:
        summary, check = generate(args.输出)
    except FileExistsError as exc:
        parser.error(str(exc))
    for r in summary:
        print(
            f"示例{r['示例']} {r['方案']} {r['总成本元']} 元，节省 {r['较对照节省元']} 元（{r['节省比例']}）"
        )
    print(f"首日 R0102 早班 {check['总成本元']} 元。明细见 {args.输出}")


if __name__ == "__main__":
    main()
