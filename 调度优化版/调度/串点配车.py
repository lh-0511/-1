"""营运路径、逐车实绩和合法候选的构建。"""

from collections import defaultdict
from dataclasses import dataclass
from itertools import accumulate

from 调度.文件 import read
from 调度.计费 import TYPES


@dataclass(frozen=True)
class Route:
    name: str
    shift: str
    lines: tuple
    km: int
    dep: int
    finish: tuple
    back: int
    fare: int


@dataclass(frozen=True)
class Trip:
    route: Route
    loads: tuple
    hired: bool
    capacity: int

    @property
    def fees(self):
        qty = sum(self.loads)
        if self.hired:
            return (0, 3 * self.route.fare // 2, 0, 1000 * qty)
        return (self.route.fare, 0, 800 * max(0, 7 * self.capacity // 10 - qty), 0)

    @property
    def total(self):
        return sum(self.fees)


def make_route(name, members, km, offsets, back):
    dep = int(members[0]["发车分钟"])
    _, rate, minimum = TYPES[members[0]["车型"]]
    return Route(
        name,
        members[0]["班次"],
        tuple(r["线路"] for r in members),
        km,
        dep,
        tuple(dep + t for t in offsets),
        dep + back,
        max(minimum, rate * km),
    )


def templates(data, routes):
    direct, combos = {}, defaultdict(list)
    shifts = defaultdict(set)
    for key, r in routes.items():
        shifts[key[0]].add(key[1])
        t = int(r["直达驾驶分钟"])
        end = t + int(r["卸货分钟"])
        direct[key] = make_route(key[0], [r], int(r["直达公里"]), [end], end + t)
    seen = set()
    for p in read(data, "02_串点候选.csv"):
        name = p["组合"]
        lines = p["依次线路"].split("|")
        legs, drive, offsets = [
            list(map(int, p[k].split("|"))) for k in ("各段公里", "各段驾驶分钟", "各站卸毕距发车分钟")
        ]
        km, back = int(p["计费公里"]), int(p["回到始发中心距发车分钟"])
        if (
            name in seen
            or not 2 <= len(lines) <= 4
            or len(set(lines)) != len(lines)
            or any(len(v) != len(lines) for v in (legs, drive, offsets))
            or min(legs + drive) <= 0
            or sum(legs) != km
        ):
            raise ValueError(f"{name}：重复编号、站序、段长或计费公里有误")
        seen.add(name)
        if any(line not in shifts for line in lines):
            raise ValueError(f"{name}：串点成员包含未知线路")
        # 不同流向可以有不同的班次数，仅共同班次有可能组成串点。
        for s in sorted(set.intersection(*(shifts[line] for line in lines))):
            members = [routes[line, s] for line in lines]
            if any((r["中心"], r["车型"]) != (p["始发中心"], p["车型"]) for r in members):
                raise ValueError(f"{name}：始发中心或车型矛盾")
            if offsets != list(
                accumulate(t + int(r["卸货分钟"]) for t, r in zip(drive, members))
            ) or back != offsets[-1] + int(members[-1]["直达驾驶分钟"]):
                raise ValueError(f"{name}：累计卸毕或返场偏移矛盾")
            path = make_route(name, members, km, offsets, back)
            if path.back <= 1440 and all(
                int(r["备货完成分钟"]) <= path.dep == int(r["发车分钟"])
                and end <= int(r["最晚卸毕分钟"])
                for r, end in zip(members, path.finish)
            ):
                combos[p["始发中心"], p["车型"], s].append(path)
    return direct, combos
