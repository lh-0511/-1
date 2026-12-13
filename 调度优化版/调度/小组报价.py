"""小型班次群的交叠报价。所有候选都按共同情景逐项计价，不读取当天实绩。"""

from functools import lru_cache
from itertools import product
from math import prod

from 调度.联合配载 import COMBO, HIRE, KEEP
from 调度.计费 import ceildiv


@lru_cache(64000)
def two_line_cost(sh, book, demand):
    """两条直达与一个串点。优先填满专用直达，可共用的串点车承担剩余。"""
    a, b, c = book
    u, v = demand
    cap = sh.capacity
    t = 7 * cap // 10
    fee = sum(n * p.fare for n, p in zip(book, sh.paths, strict=True))
    # 把每车前 t 个位置视为基础容量。可填满的基础位置由三种非空流向子集限制。
    under = max(0, t * a - u, t * b - v, t * (a + b + c) - u - v)
    fee += 800 * under
    ra, rb = max(0, u - cap * a), max(0, v - cap * b)
    gap = ra + rb - cap * c
    if gap <= 0:
        return fee
    # 对每个可能的第一条线路外包趟数，第二条只需取刚好补齐尾量的最小值。
    fa, fb = (3 * p.fare // 2 for p in sh.direct)
    best = None
    for i in range(min(ceildiv(ra, cap), sh.limits[0]) + 1):
        left = max(0, gap - min(ra, i * cap))
        if left <= min(rb, sh.limits[1] * cap):
            price = i * fa + ceildiv(left, cap) * fb
            best = price if best is None else min(best, price)
    return None if best is None else fee + best + 1000 * gap


def _pairs(sh, flags, maximum):
    cap = sh.capacity
    upper = [ceildiv(q, cap) for q in maximum]
    if HIRE in flags:
        # 转外包的流向不接自运，单条直达已包含在分区报价中。
        return set()
    direct = [
        range(0, 1) if tag == COMBO else range(int(tag == KEEP), max(int(tag == KEEP), n) + 1)
        for tag, n in zip(flags, upper, strict=True)
    ]
    # 不含串点的独立发车已在原分区表中。
    return {
        (a, b, c)
        for a, b in product(*direct)
        for c in range(1, 1 + max(1, ceildiv(sum(maximum), cap) - a - b + 1))
    }


@lru_cache(256)
def _cover(sh):
    """保留按成员关系极大的串点路线。缺线及大型交叠组回到通用报价。"""
    paths = [(i, set(p.lines)) for i, p in enumerate(sh.paths) if len(p.lines) > 1]
    core = [(j, s) for j, s in paths if not any(s < t for _, t in paths)]
    if len(core) > 3 or not core:
        return None
    keys = tuple(p.name for p in sh.direct)
    masks = [sum(1 << j for j, (_, s) in enumerate(core) if key in s) for key in keys]
    if not all(masks):
        return None
    # 只可由给定路线子集承接的需求必须共用这组车辆的容量。
    cuts = []
    for subset in range(1, 1 << len(core)):
        lines = tuple(i for i, m in enumerate(masks) if m & subset == m)
        if lines:
            cuts.append((tuple(j for j in range(len(core)) if subset & (1 << j)), lines))
    return tuple(j for j, _ in core), tuple(cuts)


def _outsource(cuts, demand, cap, limits, fares):
    """为所有超容量的路线子集补足外包笼位，精确计各流向的整趟费。"""
    if not cuts:
        return 0
    # 一趟外包只服务一条线路，同时可释放多个交叠子集中的容量。
    slots = [
        tuple(min(cap, q - j * cap) for j in range(min(limit, ceildiv(q, cap))))
        for q, limit in zip(demand, limits, strict=True)
    ]
    relevant = [
        tuple(j for j, (_, members) in enumerate(cuts) if i in members) for i in range(len(demand))
    ]
    cheapest = min(fares)
    best = float("inf")

    def extend(used, gaps, price):
        nonlocal best
        lower = price + cheapest * ceildiv(max(gaps), cap)
        if lower >= best:
            return
        if not any(gaps):
            best = price
            return
        # 任何完成方案都要为这个集合分配至少一辆车，可先试其中一辆。
        pivot = min((j for j, g in enumerate(gaps) if g), key=lambda j: len(cuts[j][1]))
        moves = []
        for i in cuts[pivot][1]:
            if used[i] >= len(slots[i]):
                continue
            amount = slots[i][used[i]]
            rest = tuple(max(0, g - amount) if j in relevant[i] else g for j, g in enumerate(gaps))
            moves.append((sum(rest), fares[i], rest, i))
        kept = []
        for _, fare, rest, i in sorted(moves):
            # 若先买另一辆更便宜且补足更多笼位的车，任意后续解都可交换到这个分支。
            if any(price0 <= fare and all(a <= b for a, b in zip(prev, rest)) for price0, prev in kept):
                continue
            kept.append((fare, rest))
            used[i] += 1
            extend(used, rest, price + fare)
            used[i] -= 1
            if best == lower:
                break

    extend([0] * len(demand), tuple(q for q, _ in cuts), 0)
    return None if best == float("inf") else best


@lru_cache(90000)
def cover_cost(sh, book, demand):
    """只用于所选极大路径都开行且每条线路都允许接运的小组。"""
    core, cuts = _cover(sh)
    return capacity_cost(sh, book, demand, core, cuts)


def capacity_cost(sh, book, demand, core, cuts):
    """core 为开行路径的索引，cuts 必须覆盖全部非空容量约束，含整个组。"""
    counts = [book[i] for i in core]
    cap = sh.capacity
    t = 7 * cap // 10
    under = t * sum(counts) - sum(demand)
    missed = 0
    gaps = []
    # 容量取额定值时，最大缺口是最少外包量。容量取 70% 时，最大缺口
    # 加上基础笼位减总需求即最少欠装。二分匹配的增广可保留已填的基础位置。
    for positions, indices in cuts:
        n = sum(counts[j] for j in positions)
        q = sum(demand[i] for i in indices)
        missed = max(missed, q - t * n)
        if q > cap * n:
            gaps.append((q - cap * n, indices))
    fee = sum(sh.paths[i].fare * book[i] for i in core) + 800 * (under + missed)
    if not gaps:
        return fee
    fares = tuple(3 * p.fare // 2 for p in sh.direct)
    hire = _outsource(gaps, demand, cap, sh.limits, fares)
    return None if hire is None else fee + hire + 1000 * max(q for q, _ in gaps)


def _rank(sh, core, cuts, point, maximum, keep):
    cap = sh.capacity
    threshold = 7 * cap // 10
    amounts = {p.name: q for p, q in zip(sh.direct, maximum, strict=True)}
    limits = [max(1, ceildiv(sum(amounts[x] for x in sh.paths[i].lines), cap)) for i in core]
    if prod(limits) > 3000:
        return None
    unit = min(3 * p.fare // 2 for p in sh.direct)
    totals = [(routes, sum(point[j] for j in lines)) for routes, lines in cuts]
    base = sum(point)
    high = ceildiv(sum(maximum), cap) + len(core) - 1
    low = max(len(core), ceildiv(base, 2 * cap))
    ranked = {}
    for counts in product(*(range(1, n + 1) for n in limits)):
        n = sum(counts)
        if not low <= n <= high:
            continue
        fixed = sum(sh.paths[i].fare * x for i, x in zip(core, counts, strict=True))
        # 这里只计算排序下界。保留下来的候选仍须逐情景精算整车外包费用。
        deficit = short = 0
        slack = []
        for positions, q in totals:
            avail = sum(counts[i] for i in positions)
            deficit = max(deficit, q - cap * avail)
            short = max(short, q - threshold * avail)
            if len(positions) < len(core):
                slack.append(cap * avail - q)
        price = (
            fixed + 1000 * deficit + unit * ceildiv(deficit, cap) + 800 * (threshold * n - base + short)
        )
        ranked.setdefault(n, []).append((price, -min(slack, default=0), counts))
    result = set()
    for options in ranked.values():
        for _, _, counts in sorted(options)[:keep]:
            book = [0] * len(sh.paths)
            for i, x in zip(core, counts, strict=True):
                book[i] = x
            result.add(tuple(book))
    return result


def compact_candidates(sh, flags, branches, point):
    """返回候选和是否可用两流向闭式估价。None 表示保留通用 CP-SAT 生成器。"""
    leaves = [q for _, ls in branches for _, q in ls]
    maximum = tuple(map(max, zip(*leaves, point, strict=True)))
    if len(sh.direct) == 2 and len(sh.combos) == 1 and sum(maximum) <= sh.capacity * 12:
        if HIRE in flags and COMBO in flags:
            return None
        return _pairs(sh, flags, maximum), True
    if any(tag not in (COMBO, "") for tag in flags):
        return None
    layout = _cover(sh)
    if layout is None:
        return None
    core, cuts = layout
    plans = _rank(sh, core, cuts, point, maximum, 2)
    if not plans:
        return None
    for _, ls in branches:
        if ls[0][1] != point:
            plans.update(_rank(sh, core, cuts, ls[0][1], maximum, 1))
    return plans, False
