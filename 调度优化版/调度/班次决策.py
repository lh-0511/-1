"""按整条串点同时比较原班次的承诺；同一预测更新下锁定同一趟数。成本单位为分。"""

from functools import lru_cache
from math import ceil

from ortools.sat.python import cp_model

from 调度.滚动运力 import Block, loading
from 调度.联合配载 import COMBO, HIRE, KEEP, shift_model, solver_for_shift


@lru_cache(160000)
def route_cost(block, q, count):
    if len(q) == 1:
        cap = block.capacity
        ext = max(0, q[0] - cap * count)
        trips = (ext + cap - 1) // cap
        if trips > block.limits[0]:
            return None
        return (
            count * block.route.fare
            + trips * block.hire_fares[0]
            + 1000 * ext
            + 800 * max(0, count * (7 * cap // 10) - q[0])
        )
    packed = loading(block, q, count)
    return packed[0] if packed is not None else None


def fee_curve(block, branches, can_wait, minimum):
    """D−2 的 n 是共同的车数预算。每个更新分支可在 [minimum,n] 内选趟数。"""
    upper = max(minimum, max(ceil(sum(q) / block.capacity) for _, leaves in branches for _, q in leaves))
    result = {}
    best_by_update = [float("inf")] * len(branches)
    for n in range(minimum, upper + 1):
        total = 0.0
        for j, (update_weight, leaves) in enumerate(branches):
            costs = [route_cost(block, q, n) for _, q in leaves]
            value = float("inf")
            if None not in costs:
                value = sum(w * c for (w, _), c in zip(leaves, costs)) / sum(w for w, _ in leaves)
            if can_wait:
                best_by_update[j] = min(best_by_update[j], value)
                value = best_by_update[j]
            total += update_weight * value
        if total != float("inf"):
            result[n] = total / sum(w for w, _ in branches)
    return result


def group_tree(shift, tree):
    return tuple(
        (w, tuple((v, tuple(q[p.name, p.shift] for p in shift.direct)) for v, q in leaves))
        for w, leaves in tree
    )


@lru_cache(16000)
def menu(shift, flags, branches, can_wait, allow_empty=False):
    """对合法不重叠覆盖和车数做集合动态规划，保留所有不被支配的前沿点。"""
    choices = []
    idx = {p.name: i for i, p in enumerate(shift.direct)}
    for j, path in enumerate(shift.paths):
        members = tuple(idx[line] for line in path.lines)
        single = len(members) == 1
        if not single and any(flags[i] in (KEEP, HIRE) for i in members):
            continue
        if single and flags[members[0]] == COMBO:
            continue
        block = Block(
            path,
            shift.capacity,
            tuple(3 * shift.direct[i].fare // 2 for i in members),
            tuple(shift.limits[i] for i in members),
            0,
        )
        sub = [(w, [(v, tuple(q[i] for i in members)) for v, q in leaves]) for w, leaves in branches]
        mask = sum(1 << i for i in members)
        options = {}
        if single and flags[members[0]] != KEEP:
            costs = [(w, [(v, route_cost(block, q, 0)) for v, q in leaves]) for w, leaves in sub]
            if all(c is not None for _, ls in costs for _, c in ls):
                options[0] = sum(
                    w * sum(v * c for v, c in ls) / sum(v for v, _ in ls) for w, ls in costs
                ) / sum(w for w, _ in costs)
        if not single or flags[members[0]] != HIRE:
            options.update(fee_curve(block, sub, can_wait, 1))
        choices.append((mask, j, options))

    @lru_cache(None)
    def cover(mask):
        if not mask:
            return {0: (0.0, ())}
        ans = {}
        first = mask & -mask
        for subset, j, options in choices:
            if not first & subset or mask & subset != subset:
                continue
            for m, (tail, prev) in cover(mask ^ subset).items():
                for n, fee in options.items():
                    used = m + n
                    if used not in ans or tail + fee < ans[used][0]:
                        ans[used] = (tail + fee, (*prev, (j, n)))
        return ans

    result = {}
    best = float("inf")
    for used, (fee, assignments) in sorted(cover((1 << len(flags)) - 1).items()):
        cents = int(fee + 0.5)
        if cents < best:
            plan = [0] * len(shift.paths)
            for j, n in assignments:
                plan[j] = n
            result[used] = cents, tuple(plan)
            best = cents
    if not result and not allow_empty:
        raise ValueError("给定承诺在正权重场景与外包上限下无可行覆盖")
    return result


def combine(options):
    states = {0: (0, ())}
    for table in options:
        nxt = {}
        for m, (cost, path) in states.items():
            for n, (fee, book) in table.items():
                key = m + n
                if key not in nxt or cost + fee < nxt[key][0]:
                    nxt[key] = cost + fee, (*path, book)
        states = nxt
    best = float("inf")
    result = {}
    for n, (cost, path) in sorted(states.items()):
        if cost < best:
            result[n] = cost, path
            best = cost
    return result


def refine(shift, flags, point, leaves, incumbent, *, stable=False):
    """车数锁定前，用同车数的交叠路线挑战分区解，按共同情景费用择优。"""
    n = sum(incumbent)
    if not n or not shift.combos:
        return incumbent
    model, counts, _, _ = shift_model(shift, point, flags, planning_limit=n, price_only=True)
    model.add(sum(counts) == n)
    solver = solver_for_shift()
    solver.parameters.max_time_in_seconds = 0.5 if stable else 0.04
    if stable:
        solver.parameters.max_deterministic_time = 0.05
    status = solver.solve(model)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return incumbent
    alt = tuple(solver.value(v) for v in counts)
    if alt == incumbent:
        return incumbent

    def score(book):
        value = 0
        for weight, q in leaves:
            fee = fixed_fee(shift, flags, book, q)
            if fee is None:
                return float("inf")
            value += weight * fee
        return value

    return alt if score(alt) < score(incumbent) else incumbent


@lru_cache(24000)
def fixed_fee(sh, flags, book, q):
    model, _, _, _ = shift_model(sh, q, flags, booked=book)
    solver = solver_for_shift()
    status = solver.solve(model)
    if status == cp_model.INFEASIBLE:
        return None
    if status != cp_model.OPTIMAL:
        raise RuntimeError("固定路线情景配载未证最优")
    return round(solver.objective_value)
