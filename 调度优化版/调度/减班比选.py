"""双流向减班的稳健决策。输入仅为已有点估计、原情景树与班次模板。"""

from collections import defaultdict
from itertools import product
from math import inf

from 调度.小组报价 import two_line_cost
from 调度.联合配载 import intentions
from 调度.计费 import ceildiv


def select_tag(prices):
    """两种计价口径各自扣去同预算最低价，然后最小化两者中较大的机会损失。"""
    expected = min(a for a, _ in prices.values())
    nominal = min(b for _, b in prices.values())

    def key(tag):
        a, b = prices[tag]
        return max(a - expected, b - nominal), a, b, tag

    return min(prices, key=key)


def _price(sh, book, leaves):
    total = 0
    for weight, demand in leaves:
        fee = two_line_cost(sh, book, demand)
        if fee is None:
            return inf
        total += weight * fee
    return total / sum(w for w, _ in leaves)


def pair_reserve(sh, point, branches):
    """D−2 只登记减班标签。D−1 同一更新分支的所有叶子必须共享一份订车方案。

    以 n 为可用上限，各分支可在此上限内分别选车。先选择稳健的标签，再把
    该标签在原情景树上的期望价交给车队模型，后悔值不计入运输成本。
    """
    if len(sh.direct) != 2 or len(sh.combos) != 1:
        return None
    demands = [point, *(q for _, leaves in branches for _, q in leaves)]
    maximum = tuple(map(max, zip(*demands, strict=True)))
    upper = ceildiv(sum(maximum), sh.capacity)
    if upper > 12:
        return None
    # 直达已经能独立装完该线路的最大量时，继续增加同线路直达不会更便宜。
    ranges = [range(1 + ceildiv(q, sh.capacity)) for q in maximum]
    candidates = defaultdict(list)
    for book in product(*ranges, range(upper + 1)):
        candidates[sum(book)].append(book)
    best = {}
    frontier, details = {}, {}
    last = inf
    for n, books in sorted(candidates.items()):
        witnesses = {}
        for book in books:
            tag = intentions(sh, book)
            witnesses[tag] = book
            row = best.setdefault(tag, [inf] * (len(branches) + 1))
            for i, (_, leaves) in enumerate(branches):
                row[i] = min(row[i], _price(sh, book, leaves))
            fee = two_line_cost(sh, book, point)
            if fee is not None:
                row[-1] = min(row[-1], fee)
        prices = {}
        for tag, costs in best.items():
            if inf in costs:
                continue
            expected = sum(w * costs[i] for i, (w, _) in enumerate(branches))
            prices[tag] = int(expected / sum(w for w, _ in branches) + 0.5), costs[-1]
        if not prices:
            continue
        chosen = select_tag(prices)
        expected, nominal = prices[chosen]
        # 车数用来占用 D−2 预算，见证车单只传递标签，不提前锁路线。
        if chosen not in witnesses or expected >= last:
            continue
        cheapest = min(prices, key=lambda t: (*prices[t], t))
        frontier[n] = expected, witnesses[chosen]
        details[n] = dict(
            预算辆数=n,
            情景最低成本承诺="|".join(cheapest),
            选定承诺="|".join(chosen),
            情景最低元=prices[cheapest][0] / 100,
            选定情景预计元=expected / 100,
            点估计最低元=min(b for _, b in prices.values()) / 100,
            选定点估计元=nominal / 100,
        )
        last = expected
    return (frontier, details) if frontier else None
