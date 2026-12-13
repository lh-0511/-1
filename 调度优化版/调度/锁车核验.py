"""用同一次回放的实绩复核锁车、同价改线及站次，无需以往方案或求解器。"""

import json
from collections import Counter, defaultdict
from decimal import Decimal

from 调度.文件 import read, require
from 调度.计费 import FEES

__all__ = ["audit_log"]


def _key(row, day="目标日"):
    return row[day], row["中心"], row["车型"], row["班次"]


def _trips(folder, paths):
    """按日、中心、车型、班次汇总实发趟数及费用。外包费用计入结算，但不计入自有锁车数。"""
    stats = Counter()
    costs = Counter()
    bookings = defaultdict(Counter)
    for r in read(folder, "车趟实绩.csv"):
        k = _key(r, "日序")
        costs[k] += sum(Decimal(r[name]) for name in FEES)
        if not r["车辆"]:
            stats["外包笼量"] += int(r["起运笼量"])
            continue
        p = paths[r["路线"], r["班次"]]
        bookings[k][p.name] += 1
        stats["自有去程公里"] += p.km
        stats["自有到访站次"] += len(p.lines)
        if len(p.lines) > 1:
            q = list(map(int, r["各站卸笼"].split("|")))
            stats["串点趟"] += 1
            stats["零卸站次"] += q.count(0)
            stats["一笼站次"] += q.count(1)
            stats["含零卸趟"] += 0 in q
            stats["仅一站实卸趟"] += sum(x > 0 for x in q) == 1
    stats["拟串点全外包班次"] = sum(
        r["承诺"] == "取消转串点" and r["有货到访零接运"] == "1" for r in read(folder, "逐班接运.csv")
    )
    return stats, costs, bookings


def _parse(text):
    counts = Counter()
    if not text:
        return counts
    for pair in text.split("|"):
        name, qty = pair.rsplit("=", 1)
        require(name and name not in counts and int(qty) > 0, f"锁车趟次重复或非正数 {pair}")
        counts[name] = int(qty)
    return counts


def _check_locks(folder, booked, lines):
    locks = {}
    for row in read(folder, "班次锁车.csv"):
        k = _key(row)
        require(k not in locks and int(row["锁定日"]) + 1 == int(k[0]), f"锁车记录日期或唯一性错误 {k}")
        counts = _parse(row["已锁趟数"])
        require(
            counts == booked.get(k, Counter()) and counts.total() == int(row["占用辆数"]),
            f"锁车与实绩不符 {k}",
        )
        locks[k] = row
    require(locks.keys() == {k for k in lines if int(k[0]) > 1}, "锁车记录覆盖不全或有多余记录")
    return locks


def audit_log(folder, paths, booked=None):
    """复核全部班次锁车，逐组对照择优记录、实发趟数、原始输入里程与站次。"""
    if booked is None:
        _, _, booked = _trips(folder, paths)
    lines = defaultdict(set)
    for r in read(folder, "减班台账.csv"):
        lines[_key(r)].add(r["线路"])
    locks = _check_locks(folder, booked, lines)
    combos = defaultdict(list)
    for p in paths.values():
        if len(p.lines) > 1:
            combos[p.shift].append(set(p.lines))
    config = json.loads((folder / "运行配置.json").read_text(encoding="utf-8"))
    enabled = config["运行配置"]["tie_break"] and config["策略"]["combos"]
    expected = {
        k for k in locks if enabled and booked.get(k) and any(path <= lines[k] for path in combos[k[3]])
    }
    seen = set()
    total = Counter(
        核验锁车组=len(locks), 检查班次组=0, 逐项同价情景=0, 同价改线组=0, 改线减少公里=0, 改线减少站次=0
    )
    rows = read(folder, "同价择优.csv") if (folder / "同价择优.csv").is_file() else []
    for r in rows:
        k = _key(r)
        require(
            k in expected and k not in seen and int(r["锁定日"]) + 1 == int(k[0]),
            f"择优记录日期、班次或唯一性错误 {k}",
        )
        seen.add(k)
        lock = locks[k]
        a, b = _parse(r["择优前"]), _parse(r["择优后"])
        require(b == booked[k], f"择优与锁车或实绩不符 {k}")
        require(a.total() == b.total(), f"改线改变车数 {k}")
        weights = list(map(int, r["情景权数"].split("|")))
        orig = r["原各情景费用分"].split("|")
        require(
            len(orig) == len(weights) == int(lock["共同需求情景数"])
            and min(weights) > 0
            and all(int(x) >= 0 for x in orig),
            f"情景记录缺失 {k}",
        )
        require(orig == r["新各情景费用分"].split("|"), f"预测情景不同价 {k}")

        def priority(label, counts):
            require(
                all(
                    (name, k[3]) in paths and set(paths[name, k[3]].lines) <= lines[k] for name in counts
                ),
                f"改线路径不在同窗可行集合 {k}",
            )
            km = sum(paths[name, k[3]].km * n for name, n in counts.items())
            stops = sum(len(paths[name, k[3]].lines) * n for name, n in counts.items())
            require(
                (km, stops) == (int(r[label + "去程公里"]), int(r[label + "到访站次"])),
                f"改线里程或站次不符 {k}",
            )
            empty = int(r[label + "加权零卸站次"])
            require(0 <= empty <= sum(weights) * stops, f"加权零卸站次越界 {k}")
            return km, empty, stops

        old, new = priority("原", a), priority("新", b)
        changed = a != b
        require(
            int(r["同价改线"]) == changed and (new < old if changed else new == old), f"择优顺序不符 {k}"
        )
        total["检查班次组"] += 1
        total["逐项同价情景"] += len(orig)
        total["同价改线组"] += changed
        total["改线减少公里"] += old[0] - new[0]
        total["改线减少站次"] += old[2] - new[2]
    require(seen == expected, "择优记录覆盖不全或有多余记录")
    return dict(total)
