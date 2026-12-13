"""锁车前的同价路线搜索。只依赖当晚的承诺、预测情景及给定路径。"""

from dataclasses import dataclass
from functools import lru_cache
from math import ceil

from ortools.graph.python.max_flow import SimpleMaxFlow

from 调度.交叠估价 import pack_quality
from 调度.联合配载 import COMBO, HIRE, KEEP

__all__ = ["select_equal", "stress_demand"]


def stress_demand(sh, day, released, leaves, *, latest_only=False, reserve=None):
    """取可见发布、当晚各情景和历史低估压力的逐线最大值。第一项情景是点估计。"""
    leads = (1,) if latest_only else (1, 2)
    return tuple(
        max(
            [released[day - lead, day][p.name, p.shift] for lead in leads]
            + [q[i] for weight, q in leaves if weight > 0]
            + (
                [leaves[0][1][i] + ceil(max(1, leaves[0][1][i]) * reserve.get(p.shift, 0))]
                if reserve and leaves
                else []
            )
        )
        for i, p in enumerate(sh.direct)
    )


def _protected(sh, flags, book, alternative, upper):
    """若改线减少接运选择，检查受影响的货在剩余车的 70% 容量内能否全部装下。"""
    paths = sh.paths
    removed = next(p for p, n, m in zip(paths, book, alternative) if m < n)
    added = next(p for p, n, m in zip(paths, book, alternative) if m > n)
    if removed.fare != added.fare:
        return False
    # 新路线仍到访的流向没有损失这个车位。仅需检查其余流向中与失去车位者共用车辆的部分。
    demand = {
        p.name: q
        for p, tag, q in zip(sh.direct, flags, upper, strict=True)
        if tag != HIRE and p.name not in added.lines and q
    }
    affected = set(removed.lines).intersection(demand)
    if not affected:
        return True
    target = 7 * sh.capacity // 10
    routes = [(set(p.lines).intersection(demand), target * n) for p, n in zip(paths, alternative) if n]
    while True:
        before = len(affected)
        for members, _ in routes:
            if members & affected:
                affected.update(members)
        if before == len(affected):
            break
    routes = [(members, cap) for members, cap in routes if members & affected]
    required = sum(demand[line] for line in affected)
    if required > sum(cap for _, cap in routes):
        return False
    if len(affected) == 1:
        return True
    nodes = {line: i for i, line in enumerate(sorted(affected), 1)}
    sink = len(nodes) + len(routes) + 1
    flow = SimpleMaxFlow()
    for line, i in nodes.items():
        flow.add_arc_with_capacity(0, i, demand[line])
    for j, (members, cap) in enumerate(routes, len(nodes) + 1):
        for line in members:
            flow.add_arc_with_capacity(nodes[line], j, demand[line])
        flow.add_arc_with_capacity(j, sink, cap)
    return flow.solve(0, sink) == flow.OPTIMAL and flow.optimal_flow() == required


@dataclass(frozen=True)
class Score:
    cost: int  # 费用分 × 预测情景权数，未取整
    km: int  # 已选自有车去程公里
    empty: int  # 零卸站次 × 预测情景权数
    stops: int  # 全部自有到访站次
    scenario_costs: tuple

    @property
    def priority(self):
        return self.km, self.empty, self.stops


@dataclass(frozen=True)
class Choice:
    book: tuple
    before: Score
    after: Score


def _score(sh, flags, leaves, book, match=None):
    """相同情景、相同车数逐项验价，不允许一档变贵后靠另一档抵消。"""
    costs = []
    value = empty = 0
    for j, (weight, q) in enumerate(leaves):
        result = pack_quality(sh, flags, book, q)
        if result is None:
            return None
        fee, missed = result
        if match is not None and fee != match.scenario_costs[j]:
            return None
        costs.append(fee)
        value += weight * fee
        empty += weight * missed
    km = sum(n * p.km for p, n in zip(sh.paths, book, strict=True))
    stops = sum(n * len(p.lines) for p, n in zip(sh.paths, book, strict=True))
    return Score(value, km, empty, stops, tuple(costs))


@lru_cache(2048)
def _neighbors(sh, flags, book):
    """枚举同数换一趟。保留直达下界、拟串点覆盖和禁止恢复的直达。"""
    direct = len(sh.direct)
    need = {p.name for p, t in zip(sh.direct, flags, strict=True) if t == COMBO}
    paths = sh.paths
    options = []
    for i, (old, n) in enumerate(zip(paths, book, strict=True)):
        if not n or (i < direct and flags[i] == KEEP and n == 1):
            continue
        keep = list(book)
        keep[i] -= 1
        missing = need.difference(
            line for p, m in zip(sh.combos, keep[direct:]) if m for line in p.lines
        )
        for j, new in enumerate(paths):
            if j == i or new.km > old.km:
                continue
            if j < direct and (flags[j] != KEEP or missing):
                continue
            if not missing.issubset(new.lines):
                continue
            candidate = keep.copy()
            candidate[j] += 1
            options.append((new.km - old.km, tuple(candidate)))
    return tuple(sorted(options))


def select_equal(sh, flags, leaves, book, *, upper=None):
    """从原主目标方案出发，按公里、预期零卸站次、总到访站次严格下降。"""
    original = _score(sh, flags, leaves, book)
    if original is None:
        raise ValueError("锁车前原报价在预测情景下不可行")
    current = original
    while True:
        best_plan, best = book, current
        for change, alternative in _neighbors(sh, flags, book):
            if current.km + change > best.km:
                break
            if upper is not None and not _protected(sh, flags, book, alternative, upper):
                continue
            score = _score(sh, flags, leaves, alternative, original)
            if score is not None and score.priority < best.priority:
                best_plan, best = alternative, score
        if best_plan == book:
            return Choice(book, original, current)
        book, current = best_plan, best
