"""单条候选路径的配载费用及空驶通道。"""

from dataclasses import dataclass
from itertools import product

from 调度.串点配车 import Route
from 调度.计费 import ceildiv


@dataclass(frozen=True)
class Block:
    route: Route
    capacity: int
    hire_fares: tuple
    limits: tuple
    minimum: int  # 已承诺的直达趟，或事先选定的串点至少一趟


def loading(block, quantities, count):
    """同路线同车型的 count 趟已固定。返回最小成本及逐站外包笼数。"""
    capacity = block.capacity
    own = min(sum(quantities), capacity * count)
    excess = sum(quantities) - own
    fee = block.route.fare * count + 800 * max(0, count * (7 * capacity // 10) - own) + 1000 * excess
    if not excess:
        return fee, (0,) * len(quantities)
    # 各线直达外包价格可不同。枚举可用外包趟数，选能容纳尾量的最低趟费。
    bounds = [
        range(1 + min(limit, ceildiv(min(q, excess), capacity)))
        for limit, q in zip(block.limits, quantities)
    ]
    best = None
    for counts in product(*bounds):
        room = [min(q, n * capacity) for q, n in zip(quantities, counts)]
        if sum(room) < excess:
            continue
        hire = sum(n * f for n, f in zip(counts, block.hire_fares))
        if best is None or hire < best[0]:
            best = hire, room
    if best is None:
        return None
    left, hired = excess, []
    for room in best[1]:
        hired.append(min(left, room))
        left -= hired[-1]
    return fee + best[0], tuple(hired)


@dataclass(frozen=True)
class Arc:
    origin: str
    dest: str
    km: int
    depart: int
    arrive: int
