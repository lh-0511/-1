"""赛题固定费率和整车计费，所有内部金额均为整数分。"""

from dataclasses import dataclass
from decimal import Decimal

TYPES = {"30T": (120, 580, 110000), "14T": (60, 540, 50000)}


FEES = ("自有运费元", "外包运费元", "欠装费元", "处置费元")


def money(cents):
    return format(Decimal(cents) / 100, ".2f")


def ceildiv(a, b):
    return (a + b - 1) // b


@dataclass(frozen=True)
class Plan:
    own: int
    hired: int
    own_load: int
    hired_load: int
    fees: tuple

    @property
    def total(self):
        return sum(self.fees)


def plan(qty, capacity, base, own):
    # 对给定自有趟数，自运多一笼可少付处置费，且不会增加欠装费或外包趟费。
    own_load = min(qty, capacity * own)
    hired_load = qty - own_load
    hired = ceildiv(hired_load, capacity)
    shortage = max(0, (7 * capacity // 10) * own - own_load)
    fees = (own * base, hired * (3 * base // 2), 800 * shortage, 1000 * hired_load)
    return Plan(own, hired, own_load, hired_load, fees)


def balanced(qty, n):
    if not n:
        return []
    each, extra = divmod(qty, n)
    return [each + int(i < extra) for i in range(n)]
