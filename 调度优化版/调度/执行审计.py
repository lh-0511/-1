"""逐车执行检查，包括期初位置、调拨、轮休、清运、时窗和费用。"""

from collections import Counter

from 调度.文件 import require
from 调度.计费 import FEES, TYPES, money


def audit_day(day, routes, actual, services, moves, arcs, cars, trips, rate, logs):
    """从逐车、逐趟动作独立回放车辆位置、站点货量、排班与五项费用。"""
    booked = {}
    for b, ids in services.items():
        require(len(ids) >= b.minimum, "已承诺运力减少")
        for v in ids:
            require(v not in booked, "车号重复锁定")
            booked[v] = b.route
    seen, delivered, hires = set(), Counter(), Counter()
    totals = Counter()
    for seq, (vehicle, trip) in enumerate(trips, 1):
        p = trip.route
        key = p.lines[0], p.shift
        c, k = routes[key]["中心"], routes[key]["车型"]
        qty = sum(trip.loads)
        require(
            len(p.lines) == len(trip.loads)
            and min(trip.loads) >= 0
            and qty <= TYPES[k][0] == trip.capacity,
            "载量或车型容量不符",
        )
        require(
            all(
                routes[i, p.shift]["车型"] == k
                and routes[i, p.shift]["中心"] == c
                and int(routes[i, p.shift]["备货完成分钟"]) <= p.dep
                and end <= int(routes[i, p.shift]["最晚卸毕分钟"])
                for i, end in zip(p.lines, p.finish)
            )
            and p.back <= 1440,
            "站点或时效不符",
        )
        if trip.hired:
            require(len(p.lines) == 1 and not vehicle, "外包车必须直达")
            hires[key] += 1
        else:
            require(vehicle not in seen and booked.get(vehicle) == p, "执行路线与锁车计划不符")
            seen.add(vehicle)
        for line, load in zip(p.lines, trip.loads):
            delivered[line, p.shift] += load
        totals["按时笼数"] += sum(
            load
            for line, load, finish in zip(p.lines, trip.loads, p.finish)
            if finish <= int(routes[line, p.shift]["最晚卸毕分钟"])
        )
        cap, km_rate, floor = TYPES[k]
        fare = max(km_rate * p.km, floor)
        fees = (
            (0, fare * 3 // 2, 0, 1000 * qty)
            if trip.hired
            else (fare, 0, 800 * max(0, cap * 7 // 10 - qty), 0)
        )
        require(fees == trip.fees, "运费复算不符")
        totals.update(dict(zip(FEES, fees)))
        mode = "外包" if trip.hired else "串点" if len(p.lines) > 1 else "自有直达"
        totals[mode + "趟"] += 1
        logs["车趟实绩"].append(
            dict(
                日序=day,
                趟号=seq,
                车辆=vehicle,
                中心=c,
                车型=k,
                方式=mode,
                班次=p.shift,
                路线=p.name,
                依次线路="|".join(p.lines),
                各站卸笼="|".join(map(str, trip.loads)),
                发车分钟=p.dep,
                各站卸毕分钟="|".join(map(str, p.finish)),
                返场分钟=p.back,
                起运笼量=qty,
                **dict(zip(FEES, map(money, fees))),
            )
        )
    require(
        set(booked) == seen
        and all(delivered[key] == q for key, q in actual.items())
        and set(delivered) <= set(actual),
        "锁车未执行或逐班货量不守恒",
    )
    require(all(n <= int(routes[key]["应急外包上限辆"]) for key, n in hires.items()), "外包超过上限")
    require(moves.keys() <= cars.keys(), "调拨车号无效")
    for v, (origin, kind, previous) in list(cars.items()):
        arc, route = moves.get(v), booked.get(v)
        dest = origin
        if arc:
            require(arc in arcs and arc.origin == origin, "调出中心或通道不符")
            dest = arc.dest
            totals["调拨费元"] += rate * arc.km
            totals["调拨车次"] += 1
        if route:
            r = routes[route.lines[0], route.shift]
            require(
                r["中心"] == dest and r["车型"] == kind and (not arc or arc.arrive <= route.dep),
                "发车时车辆位置或车型错误",
            )
        worked = bool(arc or route)
        streak = previous + 1 if worked else 0
        require(streak <= 6, "连续出勤超过6天")
        cars[v] = dest, kind, streak
        logs["车辆逐日"].append(
            dict(
                日序=day,
                车辆=v,
                车型=kind,
                日初中心=origin,
                日末中心=dest,
                调拨公里=arc.km if arc else 0,
                调出分钟=arc.depart if arc else "",
                调入分钟=arc.arrive if arc else "",
                载货路线=route.name if route else "",
                日初连续出勤=previous,
                日末连续出勤=streak,
                出勤=int(worked),
            )
        )
    totals.update(有效班次=len(actual), 实际笼量=sum(actual.values()))
    return totals
