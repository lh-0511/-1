"""独立从落盘 CSV 回放。复核只使用输入参数和路线，不调用滚动求解器。"""

from collections import Counter, defaultdict
from decimal import Decimal

from 调度.串点配车 import templates
from 调度.数据 import initial_streak, load_inputs, validate_tariff
from 调度.文件 import read
from 调度.文件 import require as check
from 调度.计费 import FEES, TYPES, money
from 调度.配置 import DEFAULT_DAYS


def verify(data, folder, days=DEFAULT_DAYS):
    routes, fleet, history, groups = load_inputs(data, days)
    direct, combos = templates(data, routes)
    paths = {**direct, **{(p.name, p.shift): p for group in combos.values() for p in group}}
    actual = {
        (d, a["线路"], a["班次"]): int(a["实际笼量"])
        for (d, c, k), group in groups.items()
        for a, r in group
    }
    keep, booked = _commitments(data, folder, actual, paths)
    moved = _transfers(data, folder)
    fees, vehicle_days = _vehicle_days(
        folder, days, fleet, history, routes, booked, moved, validate_tariff(data)
    )
    carried, services, modes, on_time = _trips(folder, routes, paths, actual, keep, booked, fees)
    _summary(folder, actual, fees, moved, modes, on_time)
    return dict(
        复算总成本元=money(sum(fees.values())),
        班次=len(actual),
        整笼=sum(carried.values()),
        逐车日=vehicle_days,
        调拨车次=len(moved),
        多条自有路线共同接运班次=sum(len(s) > 1 for s in services.values()),
    )


def _commitments(data, folder, actual, paths):
    locks = {
        (int(r["目标日序"]), r["线路"], r["班次"]): int(r["期初已承诺自有车数"])
        for r in read(data, "07_期初锁定班次.csv")
    }
    keep = {}
    for r in read(folder, "减班台账.csv"):
        d = int(r["目标日"])
        key = d, r["线路"], r["班次"]
        check(key not in keep and key in actual and int(r["锁定日"]) == max(0, d - 2), "减班登记错误")
        check(r["承诺"] in ("保留直达", "取消转串点", "取消转外包"), "未知减班动作")
        keep[key] = r["承诺"]
    check(keep.keys() == actual.keys(), "减班台账覆盖不全")
    booked, counts, visits = {}, Counter(), Counter()
    for r in read(folder, "路线承诺.csv"):
        d = int(r["目标日"])
        p = paths[r["路线"], r["班次"]]
        ids = r["车辆"].split("|")
        check(
            int(r["锁定日"]) == d - 1
            and int(r["趟数"]) == len(ids)
            and tuple(r["依次线路"].split("|")) == p.lines,
            "路线锁定时点或站序不符",
        )
        for v in ids:
            check((d, v) not in booked, "同车承诺多趟")
            booked[d, v] = p
        for i in p.lines:
            key = d, i, p.shift
            check(key in actual, "承诺了停开线路")
            if len(p.lines) == 1:
                counts[key] += len(ids)
            else:
                visits[key] += len(ids)
    for key, flag in keep.items():
        n = counts[key]
        check((n > 0) == (flag == "保留直达"), f"减班被倒改 {key}")
        if flag == "取消转串点":
            check(visits[key] > 0, f"拟串点班次未覆盖 {key}")
        if key[0] == 1:
            check(n == locks[key] and visits[key] == 0, "第1天变动")
        if key[0] == 2:
            check(n >= locks[key], "第2天期初承诺减少")
    return keep, booked


def _transfers(data, folder):
    arcs = {(r["调出中心"], r["调入中心"]): r for r in read(data, "03_空车调拨.csv")}
    moved = {}
    for r in read(folder, "调拨承诺.csv"):
        d, v = int(r["目标日"]), r["车辆"]
        a = arcs[r["调出"], r["调入"]]
        dep, arr, km = (int(r[k]) for k in ("出发分钟", "抵达分钟", "调拨公里"))
        check(
            (d, v) not in moved
            and d > 1
            and int(r["锁定日"]) == d - 1
            and km == int(a["空驶公里"])
            and dep == int(a["调拨出发分钟"])
            and arr == dep + int(a["空驶分钟"]) <= int(a["最晚调入分钟"]),
            "调拨通道、次数或提前期错误",
        )
        moved[d, v] = r["调出"], r["调入"], km, dep, arr
    return moved


def _vehicle_days(folder, days, fleet, history, routes, booked, moved, rate):
    state = {v: (c, k, initial_streak(history[v])) for (c, k), vs in fleet.items() for v in vs}
    duty = {}
    for r in read(folder, "车辆逐日.csv"):
        key = int(r["日序"]), r["车辆"]
        check(key not in duty, "重复车辆记录")
        duty[key] = r
    fees = Counter()
    for d in range(1, days + 1):
        for v, (c, k, s) in list(state.items()):
            r = duty.pop((d, v))
            a, p = moved.get((d, v)), booked.get((d, v))
            dest, km, dep, arr = c, 0, "", ""
            if a:
                check(a[0] == c, "日初车辆位置无法调出")
                dest, km, dep, arr = a[1:]
                fees["调拨费元"] += int(rate * km)
            if p:
                route = routes[p.lines[0], p.shift]
                check(
                    route["中心"] == dest and route["车型"] == k and (not a or arr <= p.dep),
                    "已锁车辆无法按时发车",
                )
            end = s + 1 if a or p else 0
            check(
                end <= 6
                and (r["日初中心"], r["日末中心"], r["车型"]) == (c, dest, k)
                and int(r["日初连续出勤"]) == s
                and int(r["日末连续出勤"]) == end
                and int(r["出勤"]) == int(bool(a or p))
                and int(r["调拨公里"]) == km
                and (r["调出分钟"], r["调入分钟"]) == (str(dep), str(arr))
                and r["载货路线"] == (p.name if p else ""),
                "车辆履历不符",
            )
            state[v] = dest, k, end
    check(not duty and all(v in state and 1 <= d <= days for d, v in moved), "未知车辆或日期")
    check(all(v in state and 1 <= d <= days for d, v in booked), "承诺中存在未知车辆或日期")
    return fees, len(state) * days


def _trips(folder, routes, paths, actual, keep, booked, fees):
    carried, outs, executed = Counter(), Counter(), {}
    services = defaultdict(set)
    modes = Counter()
    on_time = 0
    for r in read(folder, "车趟实绩.csv"):
        d = int(r["日序"])
        p = paths[r["路线"], r["班次"]]
        drops = tuple(map(int, r["各站卸笼"].split("|")))
        q = sum(drops)
        k = routes[p.lines[0], p.shift]["车型"]
        cap, km_rate, minimum = TYPES[k]
        fare = max(km_rate * p.km, minimum)
        check(
            len(drops) == len(p.lines)
            and min(drops) >= 0
            and q == int(r["起运笼量"]) <= cap
            and r["车型"] == k
            and r["中心"] == routes[p.lines[0], p.shift]["中心"]
            and tuple(r["依次线路"].split("|")) == p.lines
            and int(r["发车分钟"]) == p.dep
            and int(r["返场分钟"]) == p.back <= 1440
            and tuple(map(int, r["各站卸毕分钟"].split("|"))) == p.finish,
            "实绩站序、载量、车型或时刻错误",
        )
        hired = r["方式"] == "外包"
        modes[r["方式"]] += 1
        if hired:
            check(len(p.lines) == 1 and not r["车辆"], "非法外包")
            outs[d, p.name, p.shift] += 1
            cost = (0, fare * 3 // 2, 0, q * 1000)
        else:
            key = d, r["车辆"]
            check(
                key not in executed
                and booked.get(key) == p
                and r["方式"] == ("串点" if len(p.lines) > 1 else "自有直达"),
                "实发与锁车不符",
            )
            executed[key] = p
            cost = (fare, 0, 800 * max(0, 7 * cap // 10 - q), 0)
        for label, amount in zip(FEES, cost):
            check(Decimal(r[label]) * 100 == amount, "车趟计费错误")
            fees[label] += amount
        for i, drop, end in zip(p.lines, drops, p.finish):
            key = d, i, p.shift
            route = routes[i, p.shift]
            check(
                key in actual
                and int(route["备货完成分钟"]) <= p.dep
                and end <= int(route["最晚卸毕分钟"]),
                "站点时效不符",
            )
            if not hired and drop:
                check(keep[key] != "取消转外包", "非承诺覆盖")
                services[key].add(p.name)
            carried[key] += drop
            on_time += drop if end <= int(route["最晚卸毕分钟"]) else 0
    check(executed == booked and all(carried[key] == q for key, q in actual.items()), "实发或清运不守恒")
    check(all(n <= int(routes[i, s]["应急外包上限辆"]) for (d, i, s), n in outs.items()), "外包次数越限")
    return carried, services, modes, on_time


def _summary(folder, actual, fees, moved, modes, on_time):
    (summary,) = read(folder, "全期汇总.csv")
    for f in (*FEES, "调拨费元"):
        check(Decimal(summary[f]) * 100 == fees[f], f + "汇总不符")
    check(
        Decimal(summary["总成本元"]) * 100 == sum(fees.values())
        and int(summary["调拨车次"]) == len(moved)
        and int(summary["有效班次"]) == len(actual)
        and int(summary["清运笼量"]) == sum(actual.values())
        and all(int(summary[k + "趟"]) == modes[k] for k in ("自有直达", "串点", "外包")),
        "总表不符",
    )
    check(
        summary["时效达成率"]
        == (format(on_time / sum(actual.values()), ".2%") if sum(actual.values()) else ""),
        "时效汇总不符",
    )


def result_days(folder):
    """原版没有运行配置，使用其固定的 30 天口径。"""
    import json

    path = folder / "运行配置.json"
    if not path.exists():
        return DEFAULT_DAYS
    return int(json.loads(path.read_text(encoding="utf-8"))["运行配置"]["days"])
