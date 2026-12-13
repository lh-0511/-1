"""锁车前扩大交叠串点搜索。用容量下界剔除无望的车单，保留整趟外包计价。"""

from functools import lru_cache
from math import comb

from 调度.小组报价 import capacity_cost
from 调度.联合配载 import COMBO, KEEP
from 调度.计费 import ceildiv


def extend_commitment(sh, book):
    """同价时把直达换成覆盖它的串点。只在 D−2 登记，后续仍须兑现全部覆盖。"""
    paths = sh.paths
    result = list(book)
    for i, line in enumerate(sh.direct):
        if not book[i]:
            continue
        matches = [
            (len(p.lines), -p.km, j)
            for j, p in enumerate(paths)
            if len(p.lines) > 1 and line.name in p.lines and p.fare == line.fare
        ]
        if matches:
            j = max(matches)[2]
            result[j] += result[i]
            result[i] = 0
    return tuple(result)


@lru_cache(256)
def _routes(sh, tags):
    """按价格和覆盖共同筛选。只有同价或更便宜的超集才能替代原路线。"""
    mandatory = tuple(int(t == KEEP) for t in tags) + (0,) * len(sh.combos)
    options = []
    for j, path in enumerate(sh.paths):
        if j < len(tags) and tags[j] != KEEP:
            continue
        if any(set(path.lines) < set(p.lines) and p.fare <= path.fare for p in sh.combos):
            continue
        options.append(j)
    return mandatory, tuple(options)


@lru_cache(1024)
def _cuts(sh, active):
    """对每个路线子集，找出只能由这个子集接运的线路。"""
    masks = [
        sum(1 << j for j, idx in enumerate(active) if p.name in sh.paths[idx].lines)
        for p in sh.direct
    ]
    if not all(masks):
        return None
    cuts = []
    for mask in range(1, (1 << len(active)) - 1):
        lines = tuple(i for i, m in enumerate(masks) if m & mask == m)
        if lines:
            positions = tuple(j for j in range(len(active)) if mask & (1 << j))
            cuts.append((positions, lines))
    cuts.append((tuple(range(len(active))), tuple(range(len(sh.direct)))))
    return tuple(cuts)


def _counts(n, width):
    if width == 1:
        yield (n,)
        return
    for i in range(n + 1):
        for tail in _counts(n - i, width - 1):
            yield (i, *tail)


def _profile(sh, book, leaves):
    """各情景下的外包笼量下界，及点估计在局部瓶颈处的剩余笼位。"""
    active = tuple(j for j, n in enumerate(book) if n)
    cuts = _cuts(sh, active)
    if cuts is None:
        return None
    cap = sh.capacity
    full = sum(book) * cap
    gaps = [max(0, sum(q) - full) for _, q in leaves]
    room = full
    for positions, lines in cuts[:-1]:
        seats = cap * sum(book[active[j]] for j in positions)
        for idx, (_, demand) in enumerate(leaves):
            missing = sum(demand[i] for i in lines) - seats
            if idx == 0:
                room = min(room, -missing)
            gaps[idx] = max(gaps[idx], missing)
    return gaps, room, active, cuts


def _score(sh, book, leaves, cutoff, unit, incumbent_room):
    """先以最低外包单价、总体欠装及容量缺口剪枝，再按子集容量和整趟外包精算。"""
    base = sum(n * p.fare for p, n in zip(sh.paths, book, strict=True))
    if base > cutoff:
        return None
    profile = _profile(sh, book, leaves)
    if profile is None:
        return None
    gaps, room, active, cuts = profile
    threshold = sum(book) * (7 * sh.capacity // 10)
    weights = sum(w for w, _ in leaves)
    lower = sum(
        w * (1000 * g + unit * ceildiv(g, sh.capacity) + 800 * max(0, threshold - sum(q) + g))
        for (w, q), g in zip(leaves, gaps, strict=True)
    )
    if (base + int(lower / weights + 0.5), -room) >= (cutoff, -incumbent_room):
        return None
    total = 0
    for w, q in leaves:
        price = capacity_cost(sh, book, q, active, cuts)
        if price is None:
            return None
        total += w * price
    return int(total / weights + 0.5), room


def expand_menu(sh, tags, leaves, table):
    """补齐临界车数及其邻域。限制枚举工作量，大组和极端输入仍保留原报价。"""
    if len(sh.direct) <= 2 or not sh.combos or not set(tags) <= {COMBO, KEEP}:
        return table
    fixed, options = _routes(sh, tags)
    if not options or len(options) + sum(fixed) > 6:
        return table
    cap = sh.capacity
    # 扩展搜索针对有机会免掉最后一趟外包的车数。各情景连总容量都不够时，
    # 继续使用既有分区、交叠报价，防止为极小运价差把缺车集中到一个时窗。
    lo = max(sum(fixed), 1, min(ceildiv(sum(q), cap) for _, q in leaves))
    hi = max(max(table, default=0), max(ceildiv(sum(q), cap) for _, q in leaves) + 1)
    if hi < lo or comb(hi - sum(fixed) + len(options), len(options)) > 30000:
        return table
    result = dict(table)
    unit = min(3 * p.fare // 2 for p in sh.direct)
    for n in range(lo, hi + 1):
        # 凡不优于已有较少车辆方案的候选，无需提交车队。
        limit = min((fee for m, (fee, _) in result.items() if m < n), default=float("inf"))
        value, book = result.get(n, (limit, None))
        if value >= limit:
            value, book = limit, None
        room = _profile(sh, book, leaves)[1] if book else -float("inf")
        for counts in _counts(n - sum(fixed), len(options)):
            alt = list(fixed)
            for j, count in zip(options, counts, strict=True):
                alt[j] += count
            alt = tuple(alt)
            if alt == book:
                continue
            score = _score(sh, alt, leaves, value, unit, room)
            if score is not None and (score[0], -score[1]) < (value, -room):
                value, room = score
                book = alt
        if book and value < limit:
            result[n] = value, book
    best = float("inf")
    frontier = {}
    for n, (fee, book) in sorted(result.items()):
        if fee < best:
            frontier[n] = fee, book
            best = fee
    return frontier
