"""按发布时点预测。估计函数不接收误差档、日型、参考量或未揭示的实绩。"""

from dataclasses import dataclass
from math import floor, sqrt
from statistics import median

from 调度.历史估计 import actual_estimate
from 调度.预测校准 import history_pair, pooled_estimate


@dataclass(frozen=True)
class History:
    day: int
    two: dict
    one: dict
    actual: dict
    update: dict
    residual: dict


@dataclass(frozen=True)
class Snapshot:
    point: dict
    weights: dict
    dispersion: float
    days: tuple
    tree: list
    reserve: dict


def record(day, two, one, early, latest, actual, routes, mode, *, closed=False):
    """两个历史估计都取各自决策时的快照。实绩仅在对应班次备妥后进入历史。"""
    if mode == "rolling":
        seen = {k: q for k, q in actual.items() if closed or int(routes[k]["备货完成分钟"]) <= 18 * 60}
        update = {k: (latest[k] - early[k]) / max(1, early[k]) for k in seen}
        residual = {k: (seen[k] - latest[k]) / max(1, latest[k]) for k in seen}
        return History(day, two, one, seen, update, residual)
    if mode == "releases":
        # 版本差只能用来模拟修订压力，不能当作真实预测误差。
        delta = {k: (one[k] - two[k]) / max(1, one[k] + two[k]) for k in two}
        return History(day, two, one, {}, delta, delta)
    return History(day, {}, {}, {}, {}, {})


def update_history(history, day, snapshots, batches, actual, routes, policy):
    """当晚只记已揭示的需求。上一日晚于 18 时的班次到此时已可补入。"""

    def row(d, closed):
        return record(
            d,
            batches[d - 2, d],
            batches[d - 1, d],
            snapshots[d - 2, d].point,
            snapshots[d - 1, d].point,
            actual[d] if policy.mode == "rolling" else {},
            routes,
            policy.mode,
            closed=closed,
        )

    if policy.mode == "rolling" and history and len(history[-1].actual) < len(actual[day - 1]):
        history[-1] = row(day - 1, True)
    history.append(row(day, False))


def _representatives(rows, count=3):
    n = len(rows)
    size = min(n, count)
    for i in range(size):
        lo, hi = i * n // size, (i + 1) * n // size
        yield rows[(lo + hi - 1) // 2], hi - lo


def _perturb(center, change, weights):
    fallback = median(change.values()) if change else 0
    return {
        k: max(0, floor(q + max(1, q) * change.get(k, fallback) * sqrt(weights.get(k, 1)) + 0.5))
        for k, q in center.items()
    }


def scenario_tree(issued, target, forecasts, history, policy):
    """预测变更和实际需求两层。第一层共享减班，第二层共享已锁路线。"""
    lead = target - issued
    if lead not in (1, 2):
        raise ValueError("提前期仅支持一或两天")
    two = forecasts[target - 2, target]
    one = forecasts[issued, target] if lead == 1 else None
    mode = policy.mode
    past = [h for h in history if h.day <= issued] if mode in ("rolling", "releases") else []
    if mode == "rolling":
        point, weights, disp = actual_estimate(two, one, [(h.two, h.one, h.actual) for h in past])
    elif mode == "releases":
        point, weights, disp = pooled_estimate(two, one, [history_pair(h.two, h.one) for h in past])
    elif mode in ("raw", "mean"):
        point = dict(two if one is None else one)
        if mode == "mean" and one is not None:
            point = {k: (two[k] + one[k] + 1) // 2 for k in two}
        weights = {k: 1.0 for k in point}
        disp = 0.0
    else:
        raise ValueError(f"未知预测方式 {mode}")
    dates = tuple(h.day for h in past)
    # 仅为同价换线做保守检查，不加到需求点估计或正式费用中。
    # 以同班次历史上出现过的最大相对低估为准，未出现过低估时取零。
    reserve = {}
    if mode == "rolling" and lead == 1:
        for h in past:
            for (_, shift), error in h.residual.items():
                reserve[shift] = max(reserve.get(shift, 0), error)
    use_tree = policy.demand_tree if lead == 1 else policy.reduction_tree
    good = [h for h in past if h.residual]
    if not good or not use_tree:
        return Snapshot(point, weights, disp, dates, [(1, [(1, point)])], reserve)
    # 用覆盖相同班期的完整历史向量，保持同一时窗跨线路的共同变动。
    common = [h for h in good if point.keys() <= h.residual.keys()] or good
    samples = list(_representatives(common))
    damp = weights if mode == "releases" else {}
    updates = (
        [(1, point)] if one is not None else [(w, _perturb(point, h.update, damp)) for h, w in samples]
    )
    tree = []
    for weight, center in updates:
        leaves = [(policy.nominal_days, center)]
        leaves.extend((w, _perturb(center, h.residual, damp)) for h, w in samples)
        tree.append((weight, leaves))
    return Snapshot(point, weights, disp, dates, tree, reserve)
