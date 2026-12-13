"""同窗直达、交叠串点与逐线外包。计划阶段求用车成本前沿，执行阶段固定趟数。"""

from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache

from ortools.sat.python import cp_model

from 调度.串点配车 import Trip
from 调度.计费 import balanced, ceildiv


@dataclass(frozen=True)
class Shift:
    direct: tuple
    combos: tuple
    limits: tuple
    capacity: int

    @property
    def paths(self):
        return self.direct + self.combos


# D-2承诺：保留直达、取消直达并拟串点接运、取消直达并预走外包。
KEEP, COMBO, HIRE = "保留直达", "取消转串点", "取消转外包"


def intentions(sh, book):
    visited = {line for p, n in zip(sh.combos, book[len(sh.direct) :]) if n for line in p.lines}
    return tuple(KEEP if n else COMBO if p.name in visited else HIRE for p, n in zip(sh.direct, book))


def shift_model(
    shift,
    demand,
    intentions,
    booked=None,
    gap_builder=None,
    planning_limit=None,
    *,
    price_only=False,
    tie_break=False,
):
    model = cp_model.CpModel()
    cap = shift.capacity
    index = {p.name: i for i, p in enumerate(shift.direct)}
    allowed = [
        tuple(index[line] for line in p.lines if intentions[index[line]] != HIRE) for p in shift.paths
    ]
    counts, drops, hired, fees = [], [], [], []
    supplies, visits = defaultdict(list), defaultdict(list)
    for j, (p, members) in enumerate(zip(shift.paths, allowed)):
        direct = j < len(demand)
        low = int(direct and intentions[j] == KEEP)
        high = max(low, ceildiv(sum(demand[i] for i in members), cap))
        if not direct and any(intentions[i] == COMBO for i in members):
            high = max(1, high)
        if planning_limit is not None:
            high = planning_limit if members else low
        if direct and intentions[j] in (COMBO, HIRE):
            high = 0
        # 同价超集只用于加速主费用报价。锁车前的同价搜索重新检查全部合法路径。
        if booked is not None:
            if booked[j] < low or (direct and intentions[j] in (COMBO, HIRE) and booked[j]):
                raise ValueError("执行趟数违反减班承诺")
            low = high = booked[j]
        elif gap_builder is None and any(
            set(p.lines) < set(other.lines)
            and (other.fare < p.fare or (price_only and other.fare == p.fare))
            for other in shift.combos
        ):
            high = low
        n = model.new_int_var(low, high, p.name)
        row = {}
        if high:
            for i in members:
                row[i] = model.new_int_var(0, demand[i], "卸笼")
                supplies[i].append(row[i])
                if not direct:
                    visits[i].append(n)
            model.add(sum(row.values()) <= cap * n)
            under = model.new_int_var(0, cap * high, "欠装")
            model.add(under >= (7 * cap // 10) * n - sum(row.values()))
            fees += [p.fare * n, 800 * under]
        counts.append(n)
        drops.append(row)
    # 容差实验只通过 D-2 的入口传入。缺口进入站点守恒，不占用车上笼位。
    gaps = gap_builder(model, shift, counts, drops) if gap_builder else {}
    hire_counts = []
    for i, (q, p, limit) in enumerate(zip(demand, shift.direct, shift.limits)):
        if intentions[i] == COMBO:
            model.add(sum(visits[i]) >= 1)
        m = model.new_int_var(0, limit, "外包趟")
        e = model.new_int_var(0, q, "外包笼")
        model.add(sum(supplies[i]) + e + sum(gaps.get(i, ())) == q)
        model.add(e <= cap * m)
        fees += [(3 * p.fare // 2) * m, 1000 * e]
        hired.append(e)
        hire_counts.append(m)
    if gaps:
        model.add(
            cap * (sum(counts) + sum(hire_counts)) + sum(x for xs in gaps.values() for x in xs)
            >= sum(demand)
        )
    else:
        model.add(sum(counts) + sum(hire_counts) >= ceildiv(sum(demand), cap))
    if tie_break and booked is not None:
        zeros, shortfalls = [], []
        for path, n, row in zip(shift.paths, booked, drops, strict=True):
            if n and len(path.lines) > 1:
                for line in path.lines:
                    amount = row.get(index[line], 0)
                    missed = model.new_int_var(0, n, "零卸站次")
                    model.add(missed >= n - amount)
                    zeros.append(missed)
                    short = model.new_int_var(0, 2 * n, "不足两笼的差额")
                    model.add(short >= 2 * n - amount)
                    shortfalls.append(short)
        # 允许 q=0。所有零卸站次加起来也不能换取一分钱的费用增加。
        scale = visit_scale(shift, booked)
        ranked = sum(fees) * scale + sum(zeros)
        # 同路径均分后，两笼差额 = 2 × 零卸站次 + 一笼站次。
        # 在零卸已最小时再减一笼拆分，仍允许零笼和一笼。
        ranked = ranked * (2 * scale - 1) + sum(shortfalls)
        # 最后减少同一流向过度集中在少数路线上的笼数。超出均值的笼数至多为总需求。
        excess = []
        for i, q in enumerate(demand):
            choices = [(n, row[i]) for n, row in zip(booked, drops) if n and i in row]
            if len(choices) < 2:
                continue
            share = q // sum(n for n, _ in choices)
            for n, amount in choices:
                extra = model.new_int_var(0, q, "超过均分笼量")
                model.add(extra >= amount - n * share)
                excess.append(extra)
        model.minimize(ranked * (sum(demand) + 1) + sum(excess))
    else:
        model.minimize(sum(fees))
    return model, counts, drops, hired


def visit_scale(shift, booked):
    return 1 + sum(
        n * len(p.lines) for p, n in zip(shift.paths, booked, strict=True) if len(p.lines) > 1
    )


def solver_for_shift():
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.linearization_level = 2
    return solver


@lru_cache(maxsize=8192)
def frontier(shift, demand, intentions):
    """每次压低自有车上限，保留不受支配的整数点；缓存只按本班可见输入查找。"""
    model, counts, _, _ = shift_model(shift, demand, intentions)
    return solve_frontier(model, counts)


def solve_frontier(model, counts, describe=None):
    solver = solver_for_shift()
    options = {}
    while True:
        status = solver.solve(model)
        if status == cp_model.INFEASIBLE:
            break
        if status != cp_model.OPTIMAL:
            raise RuntimeError("未求得班内最优成本")
        booked = tuple(solver.value(n) for n in counts)
        used = sum(booked)
        result = describe(solver, booked) if describe else booked
        options[used] = round(solver.objective_value), result
        if used == 0:
            break
        model.add(sum(counts) < used)
    if not options:
        raise ValueError("本班预测无法由承诺路线与合法外包覆盖")
    return options


def split_balanced(quantities, n):
    """各站均分，余数轮流接续。既均衡起运量，又能实现每站 min(n,q) 个正卸车次。"""
    rows = [[] for _ in range(n)]
    start = 0
    for q in quantities:
        base, extra = divmod(q, n)
        for index, row in enumerate(rows):
            row.append(base + int((index - start) % n < extra))
        start = (start + extra) % n
    return [tuple(row) for row in rows]


def execute_shift(shift, demand, intentions, bookings, *, tie_break=True):
    """只传入一个备货时窗的实际量。锁定路线、车号及空车趟全部保留。"""
    booked = tuple(len(vs) for vs in bookings)
    model, _, drops, hired = shift_model(shift, demand, intentions, booked, tie_break=tie_break)
    solver = solver_for_shift()
    if solver.solve(model) != cp_model.OPTIMAL:
        raise ValueError("实际货量超出已锁运力与应急外包上限")
    trips = []
    index = {p.name: i for i, p in enumerate(shift.direct)}
    for p, row, cars in zip(shift.paths, drops, bookings):
        remaining = [solver.value(row[index[i]]) if index[i] in row else 0 for i in p.lines]
        if tie_break and cars and len(p.lines) > 1:
            for car, loads in zip(cars, split_balanced(remaining, len(cars)), strict=True):
                trips.append((car, Trip(p, loads, False, shift.capacity)))
            continue
        for car, space in zip(cars, balanced(sum(remaining), len(cars))):
            loads = []
            for i, q in enumerate(remaining):
                take = min(q, space)
                loads.append(take)
                space -= take
                remaining[i] -= take
            trips.append((car, Trip(p, tuple(loads), False, shift.capacity)))
    for p, e in zip(shift.direct, hired):
        q = solver.value(e)
        for load in balanced(q, ceildiv(q, shift.capacity)):
            trips.append(("", Trip(p, (load,), True, shift.capacity)))
    cents = sum(t.total for _, t in trips)
    objective = cents
    solved = round(solver.objective_value)
    if tie_break:
        scale = visit_scale(shift, booked)
        combo = [t.loads for _, t in trips if len(t.loads) > 1]
        empty = sum(loads.count(0) for loads in combo)
        ones = sum(loads.count(1) for loads in combo)
        objective = (cents * scale + empty) * (2 * scale - 1) + 2 * empty + ones
        solved //= sum(demand) + 1
    if objective != solved:
        raise ValueError("整笼分车后成本与装载模型不符")
    return trips
