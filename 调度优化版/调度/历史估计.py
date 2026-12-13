"""用已揭示的历史需求估计流向份额和两批预测的可靠程度。"""

from collections import defaultdict
from math import floor, sqrt
from statistics import fmean

__all__ = ["actual_estimate"]


def _accuracy(history):
    """历史同一班次的两版相对均方误差，及其合成后的误差。"""
    early, late, pairs = [], [], []
    for two, one, actual in history:
        one = one or {}
        for key, q in actual.items():
            if q <= 0:
                continue
            if key in two:
                early.append((two[key] - q) / q)
            if key in one:
                late.append((one[key] - q) / q)
            if key in two and key in one:
                pairs.append((early[-1], late[-1]))
    # 比较可靠程度时只用同一组已揭示且两版齐全的班次，避免班期差异偏向某一版。
    a = sum(u * u for u, _ in pairs)
    b = sum(v * v for _, v in pairs)
    first_weight = b / (a + b) if a + b else 0.5
    # 直接估算加权后历史误差，允许两批预测误差相关。
    variance = {
        "early": fmean(x * x for x in early) if early else 0.0,
        "late": fmean(x * x for x in late) if late else 0.0,
        "both": fmean((first_weight * u + (1 - first_weight) * v) ** 2 for u, v in pairs)
        if pairs
        else 0.0,
    }
    return first_weight, variance


def actual_estimate(two, one, history):
    """返回整数估计、各键当批权重及历史相对误差均方根。

    history 的每一项是两版历史预测和当时已揭示的实绩字典。当前仅发布第一批时 one 传 None。
    """
    history = tuple(history)
    first, errors = _accuracy(history)
    one = one or {}
    x, noise = {}, {}
    for k in {**two, **one}:
        if k in two and k in one:
            x[k] = first * two[k] + (1 - first) * one[k]
            noise[k] = errors["both"]
        elif k in two:
            x[k] = two[k]
            noise[k] = errors["early"]
        else:
            x[k] = one[k]
            noise[k] = errors["late"]

    rows = defaultdict(list)
    for _, _, actual in history:
        # 只在当期与历史都有记录的开行集合中比较时窗份额。
        shared = [k for k in x if k in actual]
        past = sum(actual[k] for k in shared)
        if past <= 0:
            continue
        scale = sum(x[k] for k in shared) / past
        for k in shared:
            rows[k].append(actual[k] * scale)

    means = {k: fmean(rows[k]) for k in x if rows[k]}
    # 各流向样本较少，合并相对样本方差，按可用自由度加权。
    squares = 0.0
    degrees = 0
    for k, center in means.items():
        if center > 0 and len(rows[k]) > 1:
            squares += sum(((q - center) / center) ** 2 for q in rows[k])
            degrees += len(rows[k]) - 1

    point, weights = {}, {}
    for k, current in x.items():
        h = len(rows[k])
        center = means.get(k, current)
        weight = 1.0
        if degrees and h and center > 0 and noise[k] > 0:
            # 新一期份额本身的变化，加上用 h 条历史估计均值的不确定性。
            prior = (squares / degrees) * (1 + 1 / h)
            weight = prior / (prior + noise[k])
        point[k] = max(0, floor(weight * current + (1 - weight) * center + 0.5))
        weights[k] = weight
    return point, weights, sqrt(fmean(noise.values())) if noise else 0.0
