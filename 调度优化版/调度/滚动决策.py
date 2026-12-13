"""计划阶段。只接收班表、初始承诺、车池、当晚已发布预测和已结算历史。"""

from collections import defaultdict
from dataclasses import dataclass

from 调度.七日车队 import fleet
from 调度.串点比选 import expand_menu, extend_commitment
from 调度.交叠估价 import overlap_menu
from 调度.减班比选 import pair_reserve
from 调度.同价择优 import select_equal, stress_demand
from 调度.班次决策 import combine, group_tree, menu, refine
from 调度.联合配载 import Shift, intentions
from 调度.计费 import TYPES
from 调度.调拨诊断 import transfer_rows
from 调度.配置 import Policy, RunConfig
from 调度.预测情景 import scenario_tree

__all__ = ["Network", "Dispatcher", "published_for"]


def published_for(batches, day):
    """第 day-1 日晚只传入明天的两次预测和后天的首版预测。"""
    issued = day - 1
    return {
        key: batch for key, batch in batches.items() if key[0] <= issued and key[1] in (day, day + 1)
    }


def _layouts(routes, calendar, direct, combos, enabled):
    """相同开行集合共享班次对象，不依赖日期奇偶来选择缓存。"""
    result, cache = {}, {}
    # 停开日仍保留空班组，使车池、轮休和下一日减班承诺跨日衔接。
    groups_by_fleet = sorted({(r["中心"], r["车型"]) for r in routes.values()})
    for day, keys in calendar.items():
        pattern = frozenset(keys)
        if pattern not in cache:
            groups = defaultdict(list)
            for key in sorted(keys):
                r = routes[key]
                groups[r["中心"], r["车型"], key[1]].append(key)
            daily = defaultdict(list)
            for (c, k, s), members in sorted(groups.items()):
                lines = {i for i, _ in members}
                paths = tuple(p for p in combos[c, k, s] if set(p.lines) <= lines) if enabled else ()
                daily[c, k].append(
                    Shift(
                        tuple(direct[key] for key in members),
                        paths,
                        tuple(int(routes[key]["应急外包上限辆"]) for key in members),
                        TYPES[k][0],
                    )
                )
            cache[pattern] = {key: tuple(daily[key]) for key in groups_by_fleet}
        result[day] = cache[pattern]
    return result


@dataclass(frozen=True)
class Network:
    reference: dict
    layouts: dict
    locks: dict
    arcs: tuple
    transfer_rate: int

    @classmethod
    def build(cls, routes, calendar, direct, combos, locks, arcs, rate, policy):
        return cls(
            {key: int(r["常态参考笼量"]) for key, r in routes.items() if r.get("常态参考笼量")},
            _layouts(routes, calendar, direct, combos, policy.combos),
            locks,
            tuple(arcs) if policy.moves else (),
            rate,
        )


@dataclass
class Window:
    dates: range
    costs: dict
    departures: dict
    quotes: dict


class Dispatcher:
    """每次回放单独持有减班承诺与参考报价。锁车后不接受实绩回写。"""

    def __init__(self, network: Network, policy: Policy, config: RunConfig, logs):
        self.snapshots = {}
        self.net = network
        self.policy = policy
        self.config = config
        self.logs = logs
        self.flags = {}
        self._tail = {}
        self._comparisons = {}
        for d in (1, 2):
            for (c, k), shifts in network.layouts[d].items():
                for sh in shifts:
                    book = tuple(network.locks[d][p.name, p.shift] for p in sh.direct) + (0,) * len(
                        sh.combos
                    )
                    self._register(d, 0, sh, book, c, k)

    def _register(self, d, issued, sh, book, c, k):
        if (d, sh) in self.flags or issued != max(0, d - 2):
            raise ValueError(f"班次重复锁定或减班日期错误，目标日 {d}")
        tags = intentions(sh, book)
        self.flags[d, sh] = tags
        for p, tag in zip(sh.direct, tags, strict=True):
            self.logs["减班台账"].append(
                dict(
                    锁定日=issued,
                    目标日=d,
                    中心=c,
                    车型=k,
                    班次=p.shift,
                    线路=p.name,
                    承诺=tag,
                    期初=int(issued == 0),
                )
            )

    def _opening(self, cars):
        orders = {}
        for (c, k), shifts in self.net.layouts[1].items():
            available = sorted(
                (age, v) for v, (loc, kind, age) in cars.items() if loc == c and kind == k and age < 6
            )
            if len(available) < sum(len(sh.direct) for sh in shifts):
                raise ValueError(f"期初可用车辆不足 {c}/{k}")
            ids = iter(v for _, v in available)
            for sh in shifts:
                orders[sh] = tuple((next(ids),) for _ in sh.direct) + ((),) * len(sh.combos)
        return orders, {}

    def _scenarios(self, day, target, released, history):
        if target > day + 1:
            if any(
                (p.name, p.shift) not in self.net.reference
                for shifts in self.net.layouts[target].values()
                for sh in shifts
                for p in sh.direct
            ):
                raise ValueError("远期展望缺少常态参考笼量，可指定 --展望天数 2")
            return [(1, [(1, self.net.reference)])], self.net.reference
        snap = scenario_tree(day - 1, target, released, history, self.policy)
        self.snapshots[day - 1, target] = snap
        tree, point, ds = snap.tree, snap.point, snap.days
        self.logs["情景审计"].append(
            dict(
                决策日=day - 1,
                目标日=target,
                提前天数=target - day + 1,
                预测方式=self.policy.mode,
                当晚可用发布日="|".join(str(i) for i in range(target - 2, day)),
                历史实绩样本数=sum(len(h.actual) for h in history)
                if self.policy.mode == "rolling"
                else 0,
                历史波动估计=round(snap.dispersion, 8),
                常态参考用于本目标日=0,
                历史日="|".join(map(str, ds)),
                更新分支数=len(tree),
                每分支需求数="|".join(str(len(ls)) for _, ls in tree),
                各更新权数="|".join(str(w) for w, _ in tree),
                各分支需求权数=";".join("|".join(str(v) for v, _ in ls) for _, ls in tree),
            )
        )
        return tree, point

    def _quote(self, day, target, shifts, tree, point, quotes):
        tables = []
        reserve = target == day + 1
        for sh in shifts:
            tags = self.flags[day, sh] if target == day else ("",) * len(sh.direct)
            branches = group_tree(sh, tree)
            nominal = tuple(point[p.name, p.shift] for p in sh.direct)
            enhanced = self.policy.enhanced and self.policy.overlap
            pair = pair_reserve(sh, nominal, branches) if enhanced and reserve else None
            if pair:
                table, self._comparisons[target, sh] = pair
            else:
                table = menu(sh, tags, branches, reserve, allow_empty=self.policy.overlap)
                if self.policy.overlap:
                    table = overlap_menu(
                        sh, tags, branches, nominal, reserve, table, compact=self.policy.compact
                    )
                if enhanced and reserve and len(sh.direct) > 2:
                    table = {n: (fee, extend_commitment(sh, b)) for n, (fee, b) in table.items()}
                if enhanced and target == day and len(sh.direct) > 2 and sh.combos:
                    original = table
                    table = expand_menu(sh, tags, branches[0][1], table)
                    self._comparisons[target, sh] = {
                        n: dict(
                            选用辆数=n,
                            原同车数预计元=original[n][0] / 100 if n in original else "",
                            扩展后预计元=fee / 100,
                            更换组合=int(n not in original or original[n][1] != book),
                        )
                        for n, (fee, book) in table.items()
                    }
            if not table:
                raise ValueError(f"无可行报价，目标日 {target}，首线路 {sh.direct[0].name}，承诺 {tags}")
            tables.append(table)
            if target == day:
                quotes[sh] = nominal, branches[0][1]
        return combine(tables)

    def _window(self, day, released, history):
        work = Window(self.config.dates(day), {}, {}, {})
        for target in work.dates:
            tree, point = self._scenarios(day, target, released, history)
            for (c, k), shifts in self.net.layouts[target].items():
                key = target, c, k
                if not shifts:
                    work.departures[key] = 0
                    work.costs[key] = {0: (0, ())}
                    continue
                work.departures[key] = min(p.dep for sh in shifts for p in sh.direct)
                if target > day + 1 and shifts in self._tail:
                    work.costs[key] = self._tail[shifts]
                    continue
                work.costs[key] = self._quote(day, target, shifts, tree, point, work.quotes)
                if target > day + 1:
                    self._tail[shifts] = work.costs[key]
        return work

    def _tiebreak(self, day, c, k, sh, leaves, book, released):
        upper = stress_demand(
            sh,
            day,
            released,
            leaves,
            latest_only=self.policy.mode == "raw",
            reserve=self.snapshots[day - 1, day].reserve,
        )
        choice = select_equal(sh, self.flags[day, sh], leaves, book, upper=upper)
        before, after = choice.before, choice.after

        def describe(counts):
            return "|".join(f"{p.name}={n}" for p, n in zip(sh.paths, counts, strict=True) if n)

        self.logs["同价择优"].append(
            dict(
                锁定日=day - 1,
                目标日=day,
                中心=c,
                车型=k,
                班次=sh.direct[0].shift,
                同价改线=int(choice.book != book),
                择优前=describe(book),
                择优后=describe(choice.book),
                压力笼量="|".join(f"{p.name}={q}" for p, q in zip(sh.direct, upper, strict=True)),
                情景权数="|".join(str(w) for w, _ in leaves),
                原各情景费用分="|".join(map(str, before.scenario_costs)),
                新各情景费用分="|".join(map(str, after.scenario_costs)),
                原去程公里=before.km,
                新去程公里=after.km,
                原加权零卸站次=before.empty,
                新加权零卸站次=after.empty,
                原到访站次=before.stops,
                新到访站次=after.stops,
            )
        )
        return choice.book

    def _lock(self, day, c, k, chosen, tables, quotes, orders, released):
        ids = iter(chosen.available[c])
        n = chosen.counts[0][c]
        for sh, book in zip(self.net.layouts[day][c, k], tables[0][c][n][1], strict=True):
            point, leaves = quotes[sh]
            detail = self._comparisons.pop((day, sh), None)
            if detail:
                self.logs["串点比选"].append(
                    dict(
                        决策日=day - 1, 目标日=day, 中心=c, 车型=k, 班次=sh.direct[0].shift,
                        **detail[sum(book)],
                    )
                )
            selected = (
                book
                if self.policy.compact and len(sh.direct) == 2 and len(sh.combos) == 1
                else refine(sh, self.flags[day, sh], point, leaves, book, stable=self.policy.compact)
            )
            if self.config.tie_break and sh.combos and sum(selected):
                selected = self._tiebreak(day, c, k, sh, leaves, selected, released)
            self.logs["班次锁车"].append(
                dict(
                    锁定日=day - 1,
                    目标日=day,
                    中心=c,
                    车型=k,
                    班次=sh.direct[0].shift,
                    占用辆数=sum(selected),
                    共同需求情景数=len(leaves),
                    锁车前同数改线=int(selected != book),
                    已锁趟数="|".join(
                        f"{p.name}={cnt}" for p, cnt in zip(sh.paths, selected, strict=True) if cnt
                    ),
                )
            )
            orders[sh] = tuple(tuple(next(ids) for _ in range(cnt)) for cnt in selected)
        if len(tables) > 1:
            nxt = chosen.counts[1][c]
            for sh, book in zip(self.net.layouts[day + 1][c, k], tables[1][c][nxt][1], strict=True):
                detail = self._comparisons.pop((day + 1, sh), None)
                if detail:
                    self.logs["减班比选"].append(
                        dict(
                            决策日=day - 1, 目标日=day + 1, 中心=c, 车型=k, 班次=sh.direct[0].shift,
                            **detail[sum(book)],
                        )
                    )
                self._register(day + 1, day - 1, sh, book, c, k)

    def plan(self, day, cars, released, history):
        if any(issued >= day for issued, _ in released) or any(h.day >= day for h in history):
            raise ValueError("决策输入含未来信息")
        if day == 1:
            # 期初三批预测仅供误差统计与之后的历史学习。第 1 天及第 2 天减班不得重排。
            for issued, target in ((-1, 1), (0, 1), (0, 2)):
                self.snapshots[issued, target] = scenario_tree(issued, target, released, [], self.policy)
            return self._opening(cars)
        orders, moves = {}, {}
        work = self._window(day, released, history)
        hubs = {loc for a in self.net.arcs for loc in (a.origin, a.dest)}
        for k in TYPES:
            scheduled = {c for c, kind in self.net.layouts[day] if kind == k}
            if not scheduled:
                continue
            # 纯库存或调拨中心也保留车辆状态，只允许零趟载货。
            pool = {v: r for v, r in cars.items() if r[1] == k}
            centers = sorted(scheduled | hubs | {r[0] for r in pool.values()})
            tables = [
                {c: work.costs[t, c, k] if c in scheduled else {0: (0, ())} for c in centers}
                for t in work.dates
            ]
            deps = [{c: work.departures.get((t, c, k), 0) for c in centers} for t in work.dates]
            chosen, quality = fleet(
                tables,
                pool,
                self.net.arcs,
                self.net.transfer_rate,
                deps,
                seconds=self.config.fleet_seconds,
                move_days=self.policy.move_days,
                stable=self.policy.compact,
                strengthen=self.policy.enhanced,
            )
            if self.policy.enhanced and self.net.arcs:
                self.logs["调拨诊断"].extend(
                    transfer_rows(
                        day, k, tables, pool, self.net.arcs, self.net.transfer_rate,
                        deps, chosen, quality,
                    )
                )
            moves.update(chosen.moves)
            self.logs["求解质量"].append(
                dict(
                    决策日=day - 1,
                    车型=k,
                    展望至=work.dates[-1],
                    首日调拨=len(chosen.moves),
                    窗口预计元=chosen.cost / 100,
                    **quality,
                )
            )
            for c in chosen.counts[0]:
                if c in scheduled:
                    self._lock(day, c, k, chosen, tables, work.quotes, orders, released)
        for v, a in moves.items():
            self.logs["调拨承诺"].append(
                dict(
                    锁定日=day - 1,
                    目标日=day,
                    车辆=v,
                    调出=a.origin,
                    调入=a.dest,
                    出发分钟=a.depart,
                    抵达分钟=a.arrive,
                    调拨公里=a.km,
                )
            )
        return orders, moves
