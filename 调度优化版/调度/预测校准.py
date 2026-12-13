"""以已经发布的两批预测学习相对份额及修订幅度，估计当前班次笼量。"""

from collections import defaultdict
from math import floor
from statistics import fmean

__all__ = ["history_pair", "pooled_estimate"]


def history_pair(two, one):
    """历史只收录两批均可见的键，保留均值与首次发布减更新发布的差额。"""
    if not two or not one:
        return {}, {}
    keys = [k for k in two if k in one]
    return {k: (two[k] + one[k]) / 2 for k in keys}, {k: two[k] - one[k] for k in keys}


def pooled_estimate(two, one, history):
    """返回整数笼量、各键当批权重和相对修订波动代理。未更新时 one 为 None。"""
    paired, _ = history_pair(two, one)
    x = {**two, **(one or {}), **paired}
    rows = defaultdict(list)
    for old, revisions in history:
        # 班期可能变化，仅在共同开行集合计算新旧总量的比例。
        shared = [k for k in x if k in old and k in revisions]
        denom = sum(old[k] for k in shared)
        if denom <= 0:
            continue
        scale = sum(x[k] for k in shared) / denom
        for k in shared:
            rows[k].append((old[k] * scale, revisions[k] * scale))

    center = {k: fmean(v for v, _ in rows[k]) if rows[k] else x[k] for k in x}
    eligible = [k for k in x if len(rows[k]) >= 2 and center[k] > 0]
    noise = signal = 0.0
    if eligible:
        # 将两批视作精度近似相当的重复观测，用差值平方的一半估计单批波动。
        # 预测误差相关时这一估计有偏，只作为权重代理，不当作真实误差率。
        noise = fmean(fmean(d * d / 2 for _, d in rows[k]) / center[k] ** 2 for k in eligible)
        variance = fmean(
            sum((v - center[k]) ** 2 for v, _ in rows[k]) / (len(rows[k]) - 1) / center[k] ** 2
            for k in eligible
        )
        signal = max(0.0, variance - noise / 2)

    point, weights = {}, {}
    for k, v in x.items():
        n = 2 if k in paired else 1
        h = len(rows[k])
        if not h or center[k] == 0:
            weight = 1.0
        elif h < 2 or noise + signal == 0:
            weight = n / (n + 2 * h)
        else:
            # 新预测的噪声为 noise/n，历史均值还要承担份额本身的变化。
            prior = signal + (signal + noise / 2) / h
            weight = prior / (prior + noise / n)
        point[k] = max(0, floor(weight * v + (1 - weight) * center[k] + 0.5))
        weights[k] = weight
    return point, weights, noise**0.5
