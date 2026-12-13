"""以整数最小费用流评估已锁路线；仅对部分使用的外包车做分枝。"""

from functools import lru_cache

from ortools.graph.python import min_cost_flow
from ortools.sat.python import cp_model

from 调度.小组报价 import compact_candidates, cover_cost, two_line_cost
from 调度.联合配载 import HIRE, intentions, shift_model, solver_for_shift


@lru_cache(180000)
def pack_cost(sh, flags, book, demand):
    return _pack(sh, flags, book, demand, False)


@lru_cache(16000)
def pack_quality(sh, flags, book, demand):
    """按分计价，返回 (最低费用分, 此费用下最少串点零卸站次)。不可行返回 None。"""
    return _pack(sh, flags, book, demand, True)


def _pack(sh, flags, book, demand, with_visits):
    cap = sh.capacity
    count = len(demand)
    routes = [(p, n) for p, n in zip(sh.paths, book) if n]
    visits = sum(len(p.lines) * n for p, n in routes if len(p.lines) > 1) if with_visits else 0
    # 最多省 visits 个空站，不能抵消一分钱。流费用另乘 cap 以精确表达外包松弛。
    scale = visits + 1
    sink = count + len(routes)
    threshold = cap * 7 // 10
    fare = tuple((3 * p.fare // 2) * scale for p in sh.direct)
    index = {p.name: i for i, p in enumerate(sh.direct)}
    fixed = scale * sum((p.fare + 800 * threshold) * n for p, n in routes) + visits
    allowed = []
    for j, (p, n) in enumerate(routes):
        for line in p.lines:
            i = index[line]
            if flags[i] != HIRE:
                # 同路径 n 趟的某站共有 q 笼，最多 min(n,q) 趟可以在该站实卸。
                first = min(n, demand[i]) if with_visits and len(p.lines) > 1 else 0
                if first:
                    allowed.append((i, count + j, first, -cap))
                allowed.append((i, count + j, demand[i] - first, 0))
        allowed.extend(
            (
                (count + j, sink, threshold * n, -800 * cap * scale),
                (count + j, sink, (cap - threshold) * n, 0),
            )
        )
    upper = tuple(min(limit, (q + cap - 1) // cap) for q, limit in zip(demand, sh.limits))
    if not routes:
        if any(q > lim * cap for q, lim in zip(demand, upper)):
            return None
        fee = sum(q * 1000 + n * f for q, n, f in zip(demand, upper, fare))
        return (fee, 0) if with_visits else fee
    best = None

    def visit(lo, hi):
        nonlocal best
        flow = min_cost_flow.SimpleMinCostFlow()
        for start, end, capacity, cost in allowed:
            flow.add_arc_with_capacity_and_unit_cost(start, end, capacity, cost)
        extra = []
        for i, (low, high) in enumerate(zip(lo, hi)):
            flow.add_arc_with_capacity_and_unit_cost(i, sink, low * cap, 1000 * cap * scale)
            edge = flow.add_arc_with_capacity_and_unit_cost(
                i, sink, (high - low) * cap, 1000 * cap * scale + fare[i]
            )
            extra.append(edge)
            flow.set_node_supply(i, demand[i])
        flow.set_node_supply(sink, -sum(demand))
        if flow.solve() != flow.OPTIMAL:
            return
        # 流费用乘容量后为整数。未固定的外包趟费按笼线性松弛。
        lower = (fixed + sum(n * f for n, f in zip(lo, fare))) * cap + flow.optimal_cost()
        if best is not None and lower >= best * cap:
            return
        gaps = []
        for i, edge in enumerate(extra):
            extension = flow.flow(edge)
            rem = extension % cap
            if rem:
                gaps.append(((cap - rem) * fare[i], i, lo[i] + extension // cap))
        candidate = (lower + sum(g for g, _, _ in gaps)) // cap
        best = candidate if best is None else min(best, candidate)
        if gaps:
            _, i, split = max(gaps)
            hi2 = list(hi)
            hi2[i] = split
            visit(lo, tuple(hi2))
            lo2 = list(lo)
            lo2[i] = split + 1
            visit(tuple(lo2), hi)

    visit((0,) * count, upper)
    return divmod(best, scale) if with_visits and best is not None else best


@lru_cache(18000)
def joint_candidates(sh, q, flags, stable=False):
    """按名义货量生成交叠解与逐次压低车数的候选；外包上限始终生效。"""
    model, counts, _, _ = shift_model(sh, q, flags, price_only=True)
    solver = solver_for_shift()
    solver.parameters.max_time_in_seconds = 0.75 if stable else 0.08
    if stable:
        solver.parameters.max_deterministic_time = 0.08
    plans = []
    for _ in range(4):
        status = solver.solve(model)
        if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            break
        book = tuple(solver.value(x) for x in counts)
        plans.append(book)
        if sum(book) == 0:
            break
        model.add(sum(counts) < sum(book))
    return tuple(plans)


def score(sh, flags, book, leaves, *, evaluator=None):
    total = 0
    for weight, q in leaves:
        cost = evaluator(sh, book, q) if evaluator else pack_cost(sh, flags, book, q)
        if cost is None:
            return float("inf")
        total += weight * cost
    return total / sum(w for w, _ in leaves)


def overlap_menu(sh, flags, branches, point, reserve, table, *, compact=False):
    if not sh.combos:
        return table
    by_flags = {}
    small = compact_candidates(sh, flags, branches, point) if compact else None
    evaluator = None
    if small is not None:
        options, pair = small
        evaluator = two_line_cost if pair else cover_cost
    else:
        options = set(joint_candidates(sh, point, flags, compact))
        # 让不同的预测更新提名不同锁车路线。供 D−2 选择的承诺对所有分支共享。
        for _, leaves in branches:
            center = leaves[0][1]
            if center != point:
                options.update(joint_candidates(sh, center, flags, compact)[:2])
    for book in sorted(options):
        tag = intentions(sh, book) if reserve else flags
        by_flags.setdefault(tag, set()).add(book)
    result = dict(table)
    for tag, books in by_flags.items():
        # 为每个更新保留同一承诺下的追加车选项。D−1 车数必须在需求揭示前锁定。
        for book in tuple(books) if small is None else ():
            active = [j for j, n in enumerate(book) if n]
            if active:
                qty = {p.name: q for p, q in zip(sh.direct, point)}
                j = max(active, key=lambda i: sum(qty[line] for line in sh.paths[i].lines) / book[i])
                extra = list(book)
                extra[j] += 1
                books.add(tuple(extra))
        points = {}
        for book in sorted(books):
            n = sum(book)
            vals = [score(sh, tag, book, leaves, evaluator=evaluator) for _, leaves in branches]
            points.setdefault(n, []).append((book, vals))
        best_values = [float("inf")] * len(branches)
        for n, plans in sorted(points.items()):
            values = [min(v[j] for _, v in plans) for j in range(len(branches))]
            if reserve:
                best_values = list(map(min, best_values, values))
                values = best_values
            if float("inf") in values:
                continue
            fee = int(
                sum(w * v for (w, _), v in zip(branches, values)) / sum(w for w, _ in branches) + 0.5
            )
            if n not in result or fee < result[n][0]:
                # 减班表返回一份同标签的见证方案；该日只有标签会进入承诺台账。
                witness = plans[0][0] if reserve else min(plans, key=lambda p: p[1][0])[0]
                result[n] = (fee, witness)
    frontier = {}
    best = float("inf")
    for n, (fee, book) in sorted(result.items()):
        if fee < best:
            frontier[n] = fee, book
            best = fee
    return frontier
