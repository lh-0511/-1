"""相同报价表和日初状态下，比较不调、等待更新与开放调拨。"""

from collections import Counter, defaultdict
from dataclasses import dataclass

from ortools.sat.python import cp_model


@dataclass
class FleetPlan:
    cost: int
    bound: int
    counts: list
    available: dict
    moves: dict
    state: str


def local_schedule(days, cars, centers, bound):
    state = cars.copy()
    cost, decisions = 0, []
    first = {}
    for day_index, tables in enumerate(days):
        used = set()
        counts = {}
        for c in centers:
            pool = sorted((s, v) for v, (loc, _, s) in state.items() if loc == c and s < 6)
            allowed = [n for n in tables[c] if n <= len(pool)]
            if not allowed:
                return None
            n = min(allowed, key=lambda i: (tables[c][i][0], i))
            ids = [v for _, v in pool[:n]]
            used.update(ids)
            if not day_index:
                first[c] = ids
            counts[c] = n
            cost += tables[c][n][0]
        decisions.append(counts)
        state = {v: (c, k, s + 1 if v in used else 0) for v, (c, k, s) in state.items()}
    return FleetPlan(cost, bound, decisions, first, {}, "可行留场方案")


def _day_bound(tables, capacity, stock=None, prices=None):
    """每中心必选一档报价，所有中心合计的出车数不超过 capacity。费用单位为分。"""
    groups = []
    cheapest = needed = 0
    for center, table in tables.items():
        options = []
        for n, (fee, _) in table.items():
            if n > capacity:
                continue
            if stock is not None and n > stock[center]:
                if center not in prices:
                    continue
                fee += (n - stock[center]) * prices[center]
            options.append((fee, n))
        if not options:
            return None
        cost, count = min(options)
        cheapest += cost
        needed += count
        groups.append(options)
    # 各自的最低报价可以同时装入背包时，已经得到该日松弛问题的最优值。
    if needed <= capacity:
        return cheapest

    previous = {0: 0}
    for options in groups:
        current = {}
        for used, subtotal in previous.items():
            for fee, n in options:
                total = used + n
                if total <= capacity and (total not in current or subtotal + fee < current[total]):
                    current[total] = subtotal + fee
        if not current:
            return None
        previous = current
    return min(previous.values())


def fleet_bounds(days, cars, arcs, rate, earliest, move_days):
    """分别返回首日禁调和首日可调的窗口下界。None 表示松弛后仍无解。

    首日每个中心超出本地可用数的任务必由按时到达的调入车执行，每辆至少支付
    该中心最便宜的可达运费。忽略供应中心的调出损失和仅调入留场的费用。之后
    每天允许全车池免费跨中心重分配，忽略轮休。故每个真实方案在逐日背包内均有
    一个不更贵的选项组合。未来调拨是否开放不影响这个松弛下界。
    """
    stock = Counter(c for c, _, age in cars.values() if age < 6)
    prices = {}
    if move_days > 0:
        for a in arcs:
            if stock[a.origin] and a.arrive <= earliest[0][a.dest]:
                fare = rate * a.km
                prices[a.dest] = min(prices.get(a.dest, fare), fare)
    tail = 0
    for tables in days[1:]:
        cost = _day_bound(tables, len(cars))
        if cost is None:
            return None, None
        tail += cost

    def window(incoming):
        cost = _day_bound(days[0], sum(stock.values()), stock, incoming)
        return None if cost is None else cost + tail

    closed = window({})
    return closed, window(prices) if prices else closed


def solve_window(
    days, cars, arcs, rate, earliest, forbid, fallback, seconds, move_days, stable=False,
    *, knapsack_bound=None,
):
    model = cp_model.CpModel()
    centers = sorted(days[0])
    buckets = defaultdict(list)
    for v, (c, _, s) in sorted(cars.items()):
        buckets[c, s].append(v)
    size = len(cars)
    stock = {(c, s): len(buckets[c, s]) for c in centers for s in range(7)}
    objective, choices = [], []
    first_local, first_move = {}, {}

    def number(bound=size):
        return model.new_int_var(0, bound, "")

    for t, tables in enumerate(days):
        selected = {}
        incoming, outgoing, ready = defaultdict(list), defaultdict(list), defaultdict(list)
        local = {}
        for c in centers:
            opts = {n: model.new_bool_var("") for n in tables[c]}
            selected[c] = opts
            model.add_exactly_one(opts.values())
            # 保留常数项，让下界、可行解和独立复算使用相同单位。
            objective.extend(tables[c][n][0] * x for n, x in opts.items())
            for s in range(6):
                limit = size if t else len(buckets[c, s])
                local[c, s] = number(limit)
                if not limit or t < forbid or t >= move_days:
                    continue
                for a in arcs:
                    if a.origin != c:
                        continue
                    x = number(limit)
                    outgoing[c, s].append(x)
                    incoming[a.dest, s].append(x)
                    if a.arrive <= earliest[t][a.dest]:
                        ready[a.dest, s].append(x)
                    objective.append(rate * a.km * x)
                    if t == 0:
                        first_move[a, s] = x
        nxt = {}
        loads = []
        for c in centers:
            loc = sum(local[c, s] for s in range(6))
            service = sum(n * x for n, x in selected[c].items())
            loads.append(service)
            model.add(loc <= service)
            model.add(service <= loc + sum(x for s in range(6) for x in ready[c, s]))
            for s in range(6):
                model.add(local[c, s] + sum(outgoing[c, s]) <= stock[c, s])
                nxt[c, s + 1] = number()
                model.add(nxt[c, s + 1] == local[c, s] + sum(incoming[c, s]))
            nxt[c, 0] = number()
            model.add(
                nxt[c, 0]
                == sum(stock[c, s] for s in range(7))
                - loc
                - sum(x for s in range(6) for x in outgoing[c, s])
            )
        if stable:
            # 显式写出全网车池守恒和可出勤量，帮助求解器识别多中心同时缺车的高峰。
            model.add(sum(nxt.values()) == size)
            model.add(sum(loads) <= size)
            model.add(sum(loads) + sum(stock[c, 6] for c in centers) <= size)
        stock = nxt
        choices.append(selected)
        if t == 0:
            first_local = local
    independent = lower_bound(days)
    bound = independent if knapsack_bound is None else knapsack_bound
    model.minimize(sum(objective))
    if bound > independent:
        model.add(sum(objective) >= bound)
    if fallback:
        model.add(sum(objective) <= fallback.cost)
        for t, tables in enumerate(choices):
            for c, opts in tables.items():
                for n, x in opts.items():
                    model.add_hint(x, int(n == fallback.counts[t][c]))
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1 if stable else 2
    if stable:
        # 先用确定性工作量限制搜索，保留外层秒数上限作为机器过载保护。
        solver.parameters.linearization_level = 2
        solver.parameters.max_deterministic_time = 3.0
    solver.parameters.random_seed = 19
    solver.parameters.max_time_in_seconds = seconds
    # 只有达到当前权限的有效下界才提前停止。
    class StopAtBound(cp_model.CpSolverSolutionCallback):
        def on_solution_callback(self):
            if round(self.objective_value) == bound:
                self.stop_search()

    status = solver.solve(model, StopAtBound())
    if status not in (cp_model.FEASIBLE, cp_model.OPTIMAL):
        if fallback:
            # 更严格问题的下界不能移用到更宽松的动作集合。
            return FleetPlan(
                fallback.cost,
                bound,
                fallback.counts,
                fallback.available,
                fallback.moves,
                "限时沿用已验证方案",
            )
        # 单个条件最多使用一次配置时限，找不到可行解则交给外层继续放宽权限。
        return None
    counts = [
        {c: next(n for n, x in opts.items() if solver.value(x)) for c, opts in selected.items()}
        for selected in choices
    ]
    available = {c: [] for c in centers}
    moved = {}
    for c in centers:
        for s in range(6):
            pool = iter(buckets[c, s])
            for a in arcs:
                x = first_move.get((a, s)) if a.origin == c else None
                if x is not None:
                    for _ in range(solver.value(x)):
                        moved[next(pool)] = a
            available[c].extend(next(pool) for _ in range(solver.value(first_local[c, s])))
    for v, a in moved.items():
        if a.arrive <= earliest[0][a.dest]:
            available[a.dest].append(v)
    cost = round(solver.objective_value)
    certified = cost == bound
    proof = "达到车队背包下界" if bound > independent else "达到窗口独立下界"
    return FleetPlan(
        cost,
        bound if certified else max(bound, round(solver.best_objective_bound)),
        counts,
        available,
        moved,
        proof if certified else solver.status_name(status),
    )


def lower_bound(days):
    return sum(min(v[0] for v in m.values()) for day in days for m in day.values())


def fleet(
    days, cars, arcs, rate, earliest, seconds=20.0, move_days=7, *, stable=False, strengthen=False
):
    independent = lower_bound(days)
    best = local_schedule(days, cars, sorted(days[0]), independent)
    closed = opened = independent
    if strengthen and (best is None or best.cost > independent):
        closed, opened = fleet_bounds(days, cars, arcs, rate, earliest, move_days)
    record = {"条件求解时限秒": seconds}
    # 这是全网首两日权限对照。留场两日、只等一日、首日可调的可行域逐层扩大。
    for label, forbid in (("前两日禁调", 2), ("首日禁调", 1), ("全窗口可调", 0)):
        bound = closed if forbid else opened
        if bound is None:
            record[label + "预计元"] = ""
            record[label + "下界元"] = independent / 100
            record[label + "状态"] = "车队背包判定不可行"
            continue
        if best and best.cost == bound:
            best.state = "达到车队背包下界" if bound > independent else "达到窗口独立下界"
            best.bound = bound
        elif arcs or best is None or label == "前两日禁调":
            candidate = solve_window(
                days, cars, arcs, rate, earliest, forbid, best, seconds, move_days, stable,
                knapsack_bound=bound if strengthen else None,
            )
            if candidate is None:
                record[label + "预计元"] = ""
                record[label + "下界元"] = bound / 100
                record[label + "状态"] = "未返回可行解"
                continue
            if best is None or candidate.cost < best.cost:
                best = candidate
            else:
                best = FleetPlan(
                    best.cost,
                    candidate.bound,
                    best.counts,
                    best.available,
                    best.moves,
                    candidate.state if candidate.cost == best.cost else "保留较优可行解",
                )
        record[label + "预计元"] = best.cost / 100
        record[label + "下界元"] = best.bound / 100
        record[label + "状态"] = best.state
    if best is None:
        raise ValueError("所有首日调拨选项均未找到车队可行解")
    return best, record
