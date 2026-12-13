"""事后计算先知松弛下界。只读原始输入，任何决策阶段均不得调用。"""

from collections import Counter, defaultdict
from math import floor

from ortools.sat.python import cp_model

from 调度.串点配车 import templates
from 调度.数据 import load_inputs, validate_tariff
from 调度.文件 import read, require
from 调度.计费 import TYPES, ceildiv, plan

__all__ = ["lower_bound"]


def _window(model, paths, demand, limits, minimum, cap):
    """同中心、同车型、同窗的整数配载。保留交叠串点及逐线路外包。"""
    own, fees, hired = [], [], []
    received = defaultdict(list)
    serves = []
    for path in paths:
        low = minimum.get(path.name, 0)
        # 未承诺的车可由同价或更廉价的超集路线代替，额外站允许卸零笼。
        if not low and any(
            set(path.lines) < set(other.lines) and other.fare <= path.fare for other in paths
        ):
            continue
        # 同路径允许整笼重排，超过总需求所需的非承诺趟数可无损删除。
        high = max(low, ceildiv(sum(demand[i] for i in path.lines), cap))
        n = model.new_int_var(low, high, path.name)
        own.append(n)
        serves.append((n, set(path.lines)))
        row = []
        for i in path.lines:
            drop = model.new_int_var(0, demand[i], "自有卸笼")
            received[i].append(drop)
            row.append(drop)
        model.add(sum(row) <= cap * n)
        # 路径总量均分到各车时，各车相差至多一笼，恰好达到总欠装下界。
        loss = model.new_int_var(0, cap * high, "欠装")
        model.add(loss >= 7 * cap // 10 * n - sum(row))
        fees.extend((path.fare * n, 800 * loss))
    direct = {p.name: p for p in paths if len(p.lines) == 1}
    for i, q in demand.items():
        outside = model.new_int_var(0, min(limits[i], ceildiv(q, cap)), "外包趟")
        excess = model.new_int_var(0, q, "外包笼")
        model.add(sum(received[i]) + excess == q)
        model.add(excess <= cap * outside)
        hired.append(outside)
        fees.extend((3 * direct[i].fare // 2 * outside, 1000 * excess))
        model.add(sum(n for n, lines in serves if i in lines) + outside >= ceildiv(q, cap))
    model.add(sum(own) + sum(hired) >= ceildiv(sum(demand.values()), cap))
    return own, fees


def _curve(paths, demand, limits, minimum, cap, available, seconds=1.0):
    """依次收紧车数上限，按占用车辆数递减返回费用前沿。"""
    model = cp_model.CpModel()
    own, fees = _window(model, paths, demand, limits, minimum, cap)
    model.add(sum(own) <= available)
    model.minimize(sum(fees))
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.linearization_level = 2
    solver.parameters.max_time_in_seconds = seconds
    lower = 0
    while True:
        status = solver.solve(model)
        if status == cp_model.INFEASIBLE:
            return
        if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE, cp_model.UNKNOWN):
            raise ValueError("事后松弛模型无效")
        # 限时可行值只能作上界。车数上限降低后，较宽松时的下界仍然成立。
        lower = max(lower, floor(solver.best_objective_bound))
        if status == cp_model.UNKNOWN:
            # 剩余车数区间统一放宽至占用零辆，仅沿用已证明的费用下界。
            yield 0, lower
            return
        # 即使只找到可行解，所有占车数 >= used 的方案仍由 (used, lower) 放松覆盖。
        used = solver.value(sum(own))
        yield used, lower
        if not used:
            return
        model.add(sum(own) < used)


def _share(curves, available):
    """分组背包合并同日同车型各中心、各时窗费用，共享一个全网车数上限。"""
    first = [next(curve, None) for curve in curves]
    require(all(item is not None for item in first), "单个班次组无可行配载")
    if sum(n for n, _ in first) <= available:
        return sum(cost for _, cost in first)
    best = {0: 0}
    for curve, head in zip(curves, first, strict=True):
        choices = [head, *curve]
        nxt = {}
        for n, value in choices:
            for used, prior in best.items():
                count = used + n
                if count <= available and (count not in nxt or prior + value < nxt[count]):
                    nxt[count] = prior + value
        best = nxt
    require(best, "全网车辆不足且外包超限")
    return min(best.values())


def lower_bound(data, days=30):
    """返回事后全期运输成本下界，单位分。假定已知需求且允许同车型在全网免费调动。"""
    routes, fleet, _, jobs = load_inputs(data, days)
    require(validate_tariff(data) >= 0, "调拨费率不得为负")
    direct, combos = templates(data, routes)
    count = Counter()
    for (_, kind), vehicles in fleet.items():
        count[kind] += len(vehicles)
    locks = {}
    for r in read(data, "07_期初锁定班次.csv"):
        key = int(r["目标日序"]), r["线路"], r["班次"]
        require(key not in locks and key[0] in (1, 2), "重复或无效的期初班次")
        require(r["锁定状态"] == ("增减均已锁定" if key[0] == 1 else "仅减车已锁定"), "期初状态有误")
        locks[key] = int(r["期初已承诺自有车数"])
        require(locks[key] >= 0, "期初承诺数不得为负")
    waves = defaultdict(lambda: defaultdict(dict))
    total = 0
    for (day, center, kind), group in jobs.items():
        for a, route in group:
            i, s, q = a["线路"], a["班次"], int(a["实际笼量"])
            if day <= 2:
                require((day, i, s) in locks, "期初承诺缺失")
            if day == 1:
                locked = plan(q, TYPES[kind][0], direct[i, s].fare, locks[day, i, s])
                require(locked.hired <= int(route["应急外包上限辆"]), "期初应急外包上限不足")
                total += locked.total
            else:
                waves[day, kind][center, s][i] = q
    for (day, kind), groups in sorted(waves.items()):
        curves = []
        for (center, s), demand in sorted(groups.items()):
            eligible = [p for p in combos[center, kind, s] if set(p.lines) <= demand.keys()]
            paths = [direct[i, s] for i in demand] + eligible
            limits = {i: int(routes[i, s]["应急外包上限辆"]) for i in demand}
            minimum = {i: locks[day, i, s] for i in demand} if day == 2 else {}
            curves.append(_curve(paths, demand, limits, minimum, TYPES[kind][0], count[kind]))
        total += _share(curves, count[kind])
    return total
