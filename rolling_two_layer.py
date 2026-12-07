# -*- coding: utf-8 -*-
"""
赛题 1.2 滚动核心 —— 两层分解（内层成本前沿 + 外层轮休状态机）
================================================================
内层：对每个 (中心,车型,班次窗口)，用预测货量把直达/串点/外包一起算，
      输出“恰用 k 辆车 → 最低成本 + 每服务趟数”的精确帕累托前沿（CP-SAT）。
      前沿只保留真实可达的整数点，不做插值、不做向上补齐，
      因此每个点都满足 Σ趟数 == k，锁定后可直接执行。
外层：轮休状态机 available=[limit-sum(duty), *duty]，在 7 天窗口里选
      “每天用几辆车”，并落实题面的两级提前期锁定：
        * 减车(D-2)：按“线路+班次”锁定预排班车的取消与否（0/1），不可倒改；
        * 加车(D-1)：在减车锁定的约束下锁定精确趟数与每趟路线。
第 1 天增减均已锁定；第 2 天仅减车已锁定（不可减、可在第 1 天 18:00 追加）。
口径：d+1 用提前1天预测，d+2 用提前2天预测，d+3 及以后用常态参考笼量做前瞻。
金额统一用“分”。本模块不含跨中心调拨。
"""

import argparse
import csv
import os
import sys
import time
from collections import defaultdict, Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
sys.path.insert(0, r"E:\DS_workspace_比赛\pylibs")
from ortools.sat.python import cp_model  # noqa: E402
import data_model as dm  # noqa: E402
import rolling as ex  # noqa: E402

CAP = {"30T": 120, "14T": 60}
HORIZON = 30
WINDOW = 7
INNER_TIME_LIMIT = 10.0
INNER_RETRY_LIMIT = 30.0
OUTER_TIME_LIMIT = 10.0
BASELINE_OFFICIAL = 8221701.80
WORKERS = max(1, min(8, os.cpu_count() or 2))
STAT_KEYS = ("inner_solves", "inner_nonoptimal", "inner_max_gap",
             "outer_solves", "outer_nonoptimal", "outer_max_gap")


def new_stats():
    return dict.fromkeys(STAT_KEYS, 0)


def merge_stats(dst, src):
    for k in STAT_KEYS:
        if k.endswith("max_gap"):
            dst[k] = max(dst[k], src[k])
        else:
            dst[k] += src[k]


def cents(x):
    return int(round(x * 100))


def plan_cost_cents(qty, capacity, base, own, out_cap):
    """给定货量、用 own 辆自有车时的最低成本（分，直达闭式）。"""
    own_load = min(qty, capacity * own)
    hired_load = qty - own_load
    hired = (hired_load + capacity - 1) // capacity
    if hired > out_cap:
        return None
    shortage = max(0, (7 * capacity // 10) * own - own_load)
    return own * base + hired * (3 * base // 2) + 800 * shortage + 1000 * hired_load


def shift_frontier(services, demand, capacity, routes, pins=None, stats=None):
    """精确前沿 {k: (cost_cents, {service_id: n})}，每点 Σn == k。

    pins: {service_id: (lb, ub)}，用于落实 D-2 已锁定的减车（lb=1 保留 / ub=0 取消）。
    逐次压低 Σn 上界求最优，得到的都是真实可达点；不做插值或补齐。
    """
    pins = pins or {}
    svc_flows = {s["id"]: [f for f in s["flows"] if f in demand] for s in services}
    model = cp_model.CpModel()

    n, drops, shortage, supply = {}, {}, {}, defaultdict(list)
    for s in services:
        sid = s["id"]
        tot = sum(demand[f] for f in svc_flows[sid])
        nmax = (tot + capacity - 1) // capacity if tot > 0 else 0
        lb, ub = pins.get(sid, (0, nmax))
        ub = max(lb, ub)
        n[sid] = model.new_int_var(lb, ub, f"n_{sid}")
        shortage[sid] = model.new_int_var(0, (7 * capacity // 10) * ub, f"sh_{sid}")
        drops[sid] = {}
        for f in svc_flows[sid]:
            drops[sid][f] = model.new_int_var(0, demand[f], f"d_{sid}_{f[0]}_{f[1]}")
            supply[f].append(drops[sid][f])
        model.add(sum(drops[sid].values()) <= capacity * n[sid])
        model.add(shortage[sid] >= (7 * capacity // 10) * n[sid] - sum(drops[sid].values()))

    outsourced, base_fee = {}, {}
    for s in services:
        if s["kind"] == "直达":
            base_fee[s["flows"][0]] = cents(s["fee"])
    for f in demand:
        m = model.new_int_var(0, routes[f]["out_cap"], f"m_{f[0]}_{f[1]}")
        e = model.new_int_var(0, demand[f], f"o_{f[0]}_{f[1]}")
        model.add(e + sum(supply[f]) == demand[f])
        model.add(e <= capacity * m)
        outsourced[f] = (m, e)

    cost = []
    for s in services:
        cost.append(cents(s["fee"]) * n[s["id"]])
        cost.append(800 * shortage[s["id"]])
    for f in demand:
        m, e = outsourced[f]
        cost.append((3 * base_fee[f] // 2) * m)
        cost.append(1000 * e)
    model.minimize(sum(cost))

    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.linearization_level = 2
    solver.parameters.max_time_in_seconds = INNER_TIME_LIMIT

    total_n = sum(n[sid] for sid in n)
    states = {}
    while True:
        solver.parameters.max_time_in_seconds = INNER_TIME_LIMIT
        st = solver.solve(model)
        if st == cp_model.FEASIBLE:
            # 时限内只拿到可行解：放宽时限重解同一模型，尽量取到 OPTIMAL
            solver.parameters.max_time_in_seconds = INNER_RETRY_LIMIT
            st2 = solver.solve(model)
            if st2 in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                st = st2
        if st == cp_model.INFEASIBLE:
            break
        if st not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            break
        if stats is not None:
            stats["inner_solves"] += 1
            if st != cp_model.OPTIMAL:
                stats["inner_nonoptimal"] += 1
                bound = solver.best_objective_bound
                obj = solver.objective_value
                gap = abs(obj - bound) / max(1.0, abs(obj))
                stats["inner_max_gap"] = max(stats["inner_max_gap"], gap)
        vals = {sid: solver.value(var) for sid, var in n.items()}
        used = sum(vals.values())
        trips = {sid: v for sid, v in vals.items() if v > 0}
        if sum(trips.values()) != used:
            raise RuntimeError("前沿点趟数与车数不一致")
        states[used] = (int(round(solver.objective_value)), trips)
        if used == 0:
            break
        model.add(total_n < used)
    if not states:
        raise RuntimeError("班内前沿为空：外包上限与锁定约束无法覆盖需求")
    return states


def day_frontier(shifts, limit):
    """按班次卷积，日内共享同一车池（每车每日最多 1 趟）。"""
    states = {0: (0, {})}
    for opts in shifts:
        new = {}
        for k, (a, ta) in states.items():
            for j, (b, tb) in opts.items():
                if k + j <= limit:
                    nt = a + b
                    if k + j not in new or nt < new[k + j][0]:
                        new[k + j] = (nt, {**ta, **tb})
        states = new
    if not states:
        raise RuntimeError("日内共享车池无法满足需求")
    return states


def decide_group(center, kind, streak_state, frontiers, add_day, reduce_day, stats=None):
    """窗口轮休状态机。返回 (add_day 的精确趟数, reduce_day 的精确趟数)。"""
    window = sorted(frontiers.keys())
    group = streak_state.get((center, kind), Counter())
    limit = sum(group.values())
    model = cp_model.CpModel()
    avail = [group.get(k, 0) for k in range(7)]

    sel, objective = {}, []
    for day in window:
        frontier = frontiers[day]
        cand = {k: model.new_bool_var(f"sel_{day}_{k}") for k in sorted(frontier)}
        model.add_exactly_one(list(cand.values()))
        objective.extend(frontier[k][0] * b for k, b in cand.items())
        sel[day] = cand

    for day in window:
        cand = sel[day]
        duty = [model.new_int_var(0, limit, f"duty_{day}_{k}") for k in range(6)]
        for k in range(6):
            model.add(duty[k] <= avail[k])
        model.add(sum(duty) == sum(k * b for k, b in cand.items()))
        avail = [limit - sum(duty)] + duty

    model.minimize(sum(objective))
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.max_time_in_seconds = OUTER_TIME_LIMIT
    st = solver.solve(model)
    if st not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        raise RuntimeError(f"{center}{kind} 外层 {solver.status_name(st)}")
    if stats is not None:
        stats["outer_solves"] += 1
        if st != cp_model.OPTIMAL:
            stats["outer_nonoptimal"] += 1
        obj = solver.objective_value
        bound = solver.best_objective_bound
        stats["outer_max_gap"] = max(stats["outer_max_gap"],
                                     abs(obj - bound) / max(1.0, abs(obj)))

    def chosen(day):
        for k, b in sel[day].items():
            if solver.value(b):
                return k
        return 0

    trips_add = trips_red = None
    if add_day is not None and add_day in frontiers:
        trips_add = frontiers[add_day][chosen(add_day)][1]
    if reduce_day is not None and reduce_day in frontiers:
        trips_red = frontiers[reduce_day][chosen(reduce_day)][1]
    return trips_add, trips_red


def run_rolling(error_level=5, collect=False, verbose=False, use_combo=True):
    D = dm.load_all()
    if D["errors"]:
        raise RuntimeError(f"数据校验失败: {D['errors']}")
    routes, actual, fleet, param, pairs = D["routes"], D["actual"], D["fleet"], D["param"], D["pairs"]
    forecast_lv = D["forecast"][error_level]
    services_by_day = {}
    for d in range(1, HORIZON + 1):
        svcs = dm.services_on_day(d, routes, pairs)
        services_by_day[d] = svcs if use_combo else [s for s in svcs if s["kind"] == "直达"]
    groups = sorted({(r["center"], r["type"]) for r in routes.values()})
    direct_by_day = defaultdict(lambda: defaultdict(dict))
    for d in range(1, HORIZON + 1):
        for s in services_by_day[d]:
            if s["kind"] == "直达":
                direct_by_day[d][(s["center"], s["type"])][s["id"]] = s

    vehicles = ex.init_vehicles(fleet)
    stats = new_stats()
    stats["inner_max_gap"] = stats["outer_max_gap"] = 0.0

    # 候选服务与班次分组只按天算一次（串点支配过滤与轮次无关）
    svcs_dg, shifts_dg = {}, {}
    for d in range(1, HORIZON + 1):
        fs = {s["id"]: frozenset(s["flows"]) for s in services_by_day[d]}
        by_g = defaultdict(list)
        for s in services_by_day[d]:
            by_g[(s["center"], s["type"])].append(s)
        for g, sl in by_g.items():
            combos = [s for s in sl if s["kind"] == "串点"]
            kept = [p for p in combos
                    if not any(fs[p["id"]] < fs[q["id"]] and q["fee"] <= p["fee"]
                               for q in combos)]
            cand = [s for s in sl if s["kind"] == "直达"] + kept
            svcs_dg[(d, g)] = cand
            bs = defaultdict(list)
            for s in cand:
                bs[s["flows"][0][1]].append(s)
            shifts_dg[(d, g)] = sorted(bs.items())

    # 期初锁定：日1“增减均已锁定”，日2“仅减车已锁定”→ 两天预排班车都保留
    trips_lock = {1: {sid: 1 for g in direct_by_day[1].values() for sid in g}}
    reduce_lock = {}
    for d in (1, 2):
        for g, svcs in direct_by_day[d].items():
            reduce_lock[(d, *g)] = {sid: 0 for sid in svcs}

    def demand_of(day, f, cur):
        if day == cur + 1:
            return forecast_lv.get((day, f[0], f[1], 1), 0)
        if day == cur + 2:
            return forecast_lv.get((day, f[0], f[1], 2), 0)
        return routes[f]["ref"]

    REF_CACHE = {}

    def ref_frontier(day, sh, c, kind, svcs):
        key = (day, sh, c, kind)
        if key in REF_CACHE:
            return REF_CACHE[key]
        K = CAP[kind]
        all_out = base_cost = n_base = 0
        for s in svcs:
            if s["kind"] != "直达":
                continue
            f = s["flows"][0]
            q = routes[f]["ref"]
            base = cents(s["fee"])
            c0 = plan_cost_cents(q, K, base, 0, routes[f]["out_cap"])
            c1 = plan_cost_cents(q, K, base, 1, routes[f]["out_cap"])
            if c0 is None or c1 is None:
                continue
            all_out += c0
            base_cost += c1
            n_base += 1
        if n_base:
            slope = (all_out - base_cost) / n_base
            out = {k: (int(round(all_out - k * slope)), {}) for k in range(n_base + 1)}
        else:
            out = {0: (0, {})}
        REF_CACHE[key] = out
        return out

    def plan_round(cur, dist, pool):
        """一组一个任务：内层前沿 + 外层轮休一起算，避免两道栅栏。"""
        days = list(range(cur + 1, min(cur + WINDOW + 1, HORIZON + 1)))
        add_day = cur + 1
        reduce_day = cur + 2 if cur + 2 <= HORIZON else None

        def work(g):
            c, kind = g
            local = new_stats()
            day_svcs = {day: svcs_dg.get((day, g), []) for day in days}
            if not any(day_svcs.values()):
                return g, None, None, local
            limit = sum(dist.get(g, Counter()).values())
            frontiers = {}
            for day in days:
                svcs = day_svcs[day]
                if not svcs:
                    frontiers[day] = {0: (0, {})}
                    continue
                shift_opts = []
                for sh, sl in shifts_dg[(day, g)]:
                    if day >= cur + 3:
                        shift_opts.append(ref_frontier(day, sh, c, kind, sl))
                        continue
                    dem = {f: demand_of(day, f, cur) for s in sl for f in s["flows"]}
                    pins = None
                    if day == cur + 1:
                        red = reduce_lock.get((day, c, kind), {})
                        pins = {}
                        for s in sl:
                            if s["kind"] != "直达":
                                continue
                            r = red.get(s["id"], 0)
                            tot = sum(dem[f] for f in s["flows"])
                            nmax = (tot + CAP[kind] - 1) // CAP[kind]
                            pins[s["id"]] = (1, max(1, nmax)) if r == 0 else (0, 0)
                    shift_opts.append(shift_frontier(sl, dem, CAP[kind], routes, pins, local))
                frontiers[day] = day_frontier(shift_opts, limit)
            ta, tr = decide_group(c, kind, dist, frontiers, add_day, reduce_day, local)
            return g, ta, tr, local

        out = []
        for g, ta, tr, local in pool.map(work, groups):
            merge_stats(stats, local)
            out.append((g, ta, tr))
        return out

    totals = {k: 0.0 for k in ["obj", "cost_own", "cost_under", "cost_out", "cost_overflow"]}
    cages = {"own": 0.0, "out": 0.0}
    records = {"trips": [], "stops": [], "outs": [], "duty": [], "locks": []}
    daily = []

    def ledger(cur, target, lead, kind_lock, c, kind, sid, value):
        if not collect:
            return
        line, sh = sid.split(":")[1], int(sid.split(":")[2])
        records["locks"].append({
            "决策日序": cur, "决策时点": "18:00", "目标日序": target,
            "提前天数": lead, "锁定类型": kind_lock, "中心": c, "车型": kind,
            "服务ID": sid, "线路": line, "班次": sh, "锁定值": value,
        })

    for g, svcs in direct_by_day[1].items():
        for sid in svcs:
            ledger(0, 1, 0, "期初增减均已锁定", *g, sid, 1)
    for d in (2,):
        for g, svcs in direct_by_day[d].items():
            for sid in svcs:
                ledger(0, d, 0, "期初仅减车已锁定", *g, sid, 0)

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        for d in range(1, HORIZON + 1):
            n_trips = dict(trips_lock.get(d, {}))
            cost, vehicles, detail = ex.execute_day(
                d, services_by_day[d], n_trips, vehicles, routes, actual, param)
            for k in totals:
                totals[k] += cost[k]
            cages["own"] += cost["own_cages"]
            cages["out"] += cost["out_cages"]
            daily.append(dict(日序=d, **{k: cost[k] for k in totals},
                              自有趟=cost["own_trips"], 自有笼=cost["own_cages"],
                              外包笼=cost["out_cages"]))
            if collect:
                for k in detail:
                    records[k].extend(detail[k])
            if verbose:
                print(f"  day{d:02d} 自有趟{cost['own_trips']:4d} 成本{cost['obj']:12,.2f}", flush=True)

            if d >= HORIZON:
                continue
            dist = ex.streak_distribution(vehicles)
            add_day = d + 1
            reduce_day = d + 2 if d + 2 <= HORIZON else None
            for g, ta, tr in plan_round(d, dist, pool):
                if ta is not None:
                    trips_lock.setdefault(add_day, {}).update(ta)
                    for sid, n in ta.items():
                        ledger(d, add_day, 1, "加车/串点趟数锁定", *g, sid, n)
                if tr is not None and reduce_day is not None:
                    red = {sid: int(tr.get(sid, 0) == 0)
                           for sid in direct_by_day[reduce_day].get(g, {})}
                    reduce_lock[(reduce_day, *g)] = red
                    for sid, r in red.items():
                        ledger(d, reduce_day, 2, "减车锁定", *g, sid, r)
    return totals, cages, records, daily, stats


# ---------------------------------------------------------------------------
# 独立复核：只读产出的明细，重新校验题面全部可行条件与五项费用
# ---------------------------------------------------------------------------
def audit(records, D, totals):
    routes, actual, fleet, param = D["routes"], D["actual"], D["fleet"], D["param"]
    pairs = D["pairs"]
    problems = []

    def need(cond, msg):
        if not cond:
            problems.append(msg)

    streak = {v: f["streak"] for v, f in fleet.items()}
    owner = {v: (f["center"], f["type"]) for v, f in fleet.items()}
    duty_by_day = defaultdict(set)
    closed = Counter()
    own_fee = under_fee = out_fee = overflow_fee = 0.0
    load_sum = cap_sum = 0
    stop_ok = stop_all = 0

    for t in records["trips"]:
        d, vid = t["日序"], t["车号"]
        need(vid not in duty_by_day[d], f"日{d} {vid} 一日多趟")
        duty_by_day[d].add(vid)
        need(owner[vid] == (t["中心"], t["车型"]), f"{vid} 归属不符")
        sid = t["路线"]
        if t["运输方式"] == "串点":
            combo, sh = sid.split(":")[1], int(sid.split(":")[2])
            p = pairs[combo]
            lines, offs = p["lines"], p["offsets"]
            km, back_off, fee = p["km"], p["return_offset"], p["fee"]
            dep = routes[(lines[0], sh)]["depart"]
            capacity = p["capacity"]
        else:
            line, sh = sid.split(":")[1], int(sid.split(":")[2])
            r = routes[(line, sh)]
            lines, offs = [line], [r["drive"] + r["unload"]]
            km, fee, dep = r["km"], r["fee"], r["depart"]
            back_off = 2 * r["drive"] + r["unload"]
            capacity = r["capacity"]
        drops = [int(x) for x in t["各站卸笼量"].split("|")]
        legs = [int(x) for x in t["各段在车载笼量"].split("|")]
        onboard = sum(drops)
        need(len(drops) == len(lines), f"{sid} 站数不符")
        need(onboard == t["起运笼量"] <= capacity, f"{sid} 起运量越限")
        need(t["发车分钟"] == dep and t["返场分钟"] == dep + back_off <= 1440,
             f"{sid} 发车/返场时刻不符")
        need(t["计费公里"] == km, f"{sid} 计费公里不符")
        rest = onboard
        for line, off, q, leg in zip(lines, offs, drops, legs):
            r = routes[(line, sh)]
            end = dep + off
            stop_all += 1
            ok = (r["ready"] <= dep and end <= r["latest"] and leg == rest
                  and 0 <= q <= leg <= capacity)
            stop_ok += int(ok)
            need(ok, f"{sid} 站{line} 时效/容量不符")
            closed[(d, line, sh)] += q
            rest -= q
        need(rest == 0, f"{sid} 末站未卸空")
        u = 8.0 * max(0, int(round(0.70 * capacity)) - onboard)
        own_fee += fee
        under_fee += u
        load_sum += onboard
        cap_sum += capacity
        need(abs(t["空载费元"] - u) < 0.01, f"{sid} 空载费不符")
        need(abs(t["自有运费元"] - fee) < 0.01, f"{sid} 趟费不符")

    out_trips = Counter()
    for o in records["outs"]:
        key = (o["日序"], o["线路"], o["班次"])
        r = routes[(o["线路"], o["班次"])]
        out_trips[key] += 1
        closed[key] += o["外包笼量"]
        out_fee += 1.5 * r["fee"]
        overflow_fee += o["外包笼量"] * 10.0
        need(o["外包笼量"] <= r["capacity"], f"{key} 外包单车越限")
    for key, n in out_trips.items():
        need(n <= routes[(key[1], key[2])]["out_cap"], f"{key} 外包超上限")

    for d in range(1, HORIZON + 1):
        for f in dm.flows_on_day(d, routes):
            need(closed[(d, *f)] == actual[(d, *f)],
                 f"日{d} {f} 未守恒 {closed[(d, *f)]}/{actual[(d, *f)]}")
        for v in fleet:
            streak[v] = streak[v] + 1 if v in duty_by_day[d] else 0
            need(streak[v] <= 6, f"{v} 日{d} 连续出勤超6")

    recomputed = own_fee + under_fee + out_fee + overflow_fee
    need(abs(recomputed - totals["obj"]) < 0.05,
         f"明细重算 {recomputed:.2f} 与汇总 {totals['obj']:.2f} 不符")

    direct_n = Counter()
    combo_n = Counter()
    for t in records["trips"]:
        if t["运输方式"] == "直达":
            _, line, sh = t["路线"].split(":")
            direct_n[(t["日序"], line, int(sh))] += 1
        else:
            for f in t["依次线路"].split("|"):
                combo_n[(t["日序"], f, int(t["班次"]))] += 1
    for f in dm.flows_on_day(1, routes):
        need(direct_n[(1, *f)] == 1 and combo_n[(1, *f)] == 0,
             f"日1 {f} 违反增减均已锁定（应恰好1辆预排直达自有车）")
    for f in dm.flows_on_day(2, routes):
        need(direct_n[(2, *f)] >= 1,
             f"日2 {f} 违反仅减车已锁定（预排车不可撤销）")
    for (day, line, sh), lk in D["locks"].items():
        need(lk["vehicles"] == 1, f"{(day, line, sh)} 期初承诺车数不为1")

    svc_n = Counter((t["日序"], t["路线"]) for t in records["trips"])
    seen_lock = {}
    for L in records.get("locks", []):
        key = (L["目标日序"], L["服务ID"], L["锁定类型"])
        need(key not in seen_lock, f"锁定台账重复 {key}")
        seen_lock[key] = L["锁定值"]
        n = svc_n[(L["目标日序"], L["服务ID"])]
        kind = L["锁定类型"]
        if kind == "减车锁定":
            need((n == 0) == (L["锁定值"] == 1),
                 f"减车锁定被倒改 {key} 锁定{L['锁定值']} 实发{n}")
            need(L["提前天数"] == 2 and L["决策日序"] == L["目标日序"] - 2,
                 f"减车提前期不符 {key}")
        elif kind == "加车/串点趟数锁定":
            need(n == L["锁定值"], f"加车锁定被倒改 {key} 锁定{L['锁定值']} 实发{n}")
            need(L["提前天数"] == 1 and L["决策日序"] == L["目标日序"] - 1,
                 f"加车提前期不符 {key}")
        elif kind == "期初增减均已锁定":
            need(n == 1, f"期初锁定被倒改 {key} 实发{n}")
        elif kind == "期初仅减车已锁定":
            need(n >= 1, f"期初预排车被撤销 {key} 实发{n}")

    metrics = {
        "自有趟": len(records["trips"]),
        "外包趟": len(records["outs"]),
        "自有笼": load_sum,
        "平均起运装载率": load_sum / cap_sum if cap_sum else 0.0,
        "时效承诺达成率": stop_ok / stop_all if stop_all else 1.0,
        "重算总成本": recomputed,
        "重算自有": own_fee, "重算空载": under_fee,
        "重算外包": out_fee, "重算爆仓": overflow_fee,
    }
    return problems, metrics


def mape_report(D):
    """线路日 MAPE（主口径）与班次级 MAPE，按误差档×提前期。"""
    routes, actual, forecast = D["routes"], D["actual"], D["forecast"]
    rows = []
    for lv in dm.ERROR_LEVELS:
        for lead in (1, 2):
            shift_err, line_p, line_a = [], defaultdict(int), defaultdict(int)
            for (d, line, sh), q in actual.items():
                p = forecast[lv].get((d, line, sh, lead))
                if p is None:
                    continue
                if q > 0:
                    shift_err.append(abs(p - q) / q)
                line_p[(d, line)] += p
                line_a[(d, line)] += q
            line_err = [abs(line_p[k] - v) / v for k, v in line_a.items() if v > 0]
            rows.append({"误差档%": lv, "提前天数": lead,
                         "班次MAPE%": round(100 * sum(shift_err) / len(shift_err), 3),
                         "线路日MAPE%": round(100 * sum(line_err) / len(line_err), 3)})
    return rows


def write_csv(folder, name, records):
    if not records:
        return
    with (folder / name).open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(records[0]))
        w.writeheader()
        w.writerows(records)


INT_COLS = {"日序", "班次", "站序", "外包趟序", "发车分钟", "返场分钟", "计费公里",
            "起运笼量", "入站段载量", "卸笼量", "卸后余量", "卸毕分钟",
            "最晚卸毕分钟", "卸毕余量分钟", "外包笼量", "出勤", "日末连续出勤天数",
            "决策日序", "目标日序", "提前天数", "锁定值", "预排自有车数"}


def load_records(folder, tag):
    """从已提交的 CSV 还原明细，供独立复核（不依赖求解过程）。"""
    rec = {}
    for key, name in [("trips", "车趟明细"), ("stops", "逐站卸笼"),
                      ("outs", "外包明细"), ("duty", "逐车出勤"), ("locks", "锁定台账")]:
        path = folder / f"{tag}_{name}.csv"
        if not path.exists():
            rec[key] = []
            continue
        with path.open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        for r in rows:
            for k in r:
                if k in INT_COLS:
                    r[k] = int(r[k])
                elif k.endswith("元"):
                    r[k] = float(r[k])
        rec[key] = rows
    return rec


def per_shift_table(records, D):
    """题面九(1)：每日线路级调度计划（策略、车型、车辆数、车辆编号、班次）。"""
    routes, actual = D["routes"], D["actual"]
    direct_trips = defaultdict(list)
    combo_visits = defaultdict(list)
    combo_pass = Counter()
    own_cages = Counter()
    tid_kind = {t["趟次ID"]: t["运输方式"] for t in records["trips"]}
    for t in records["trips"]:
        if t["运输方式"] == "直达":
            _, line, sh = t["路线"].split(":")
            direct_trips[(t["日序"], line, int(sh))].append(t)
    for s in records["stops"]:
        key = (s["日序"], s["线路"], s["班次"])
        own_cages[key] += s["卸笼量"]
        if tid_kind[s["趟次ID"]] == "串点":
            if s["卸笼量"] > 0:
                combo_visits[key].append(s["趟次ID"])
            else:
                combo_pass[key] += 1
    out_trips, out_cages = Counter(), Counter()
    for o in records["outs"]:
        key = (o["日序"], o["线路"], o["班次"])
        out_trips[key] += 1
        out_cages[key] += o["外包笼量"]

    rows = []
    for d in range(1, HORIZON + 1):
        for (line, sh) in sorted(dm.flows_on_day(d, routes)):
            key = (d, line, sh)
            r = routes[(line, sh)]
            dt = direct_trips[key]
            cv = combo_visits[key]
            pre = r["pre"]
            n_own = len(dt)
            delta = n_own - pre
            if cv and delta < 0:
                action = "串点替代"
            elif cv and delta > 0:
                action = "串点+加车提频"
            elif cv:
                action = "串点+维持"
            elif delta > 0:
                action = "加车提频"
            elif delta < 0:
                action = "减车" if actual[key] == 0 else "减车转外包"
            else:
                action = "维持"
            rows.append({
                "日序": d, "线路": line, "班次": sh, "中心": r["center"],
                "车型": r["type"], "策略": action,
                "预排自有车数": pre, "自有直达车数": n_own, "增减车数": delta,
                "串点接运趟": len(cv), "串点经过零卸趟": combo_pass[key],
                "自有车数合计": n_own + len(cv),
                "自有车辆编号": "|".join(t["车号"] for t in dt),
                "串点趟次ID": "|".join(cv),
                "实际笼量": actual[key], "自有承运笼": own_cages[key],
                "外包趟": out_trips[key], "外包笼": out_cages[key],
                "发车分钟": r["depart"], "最晚卸毕分钟": r["latest"],
            })
    return rows


def combo_boundary_table(D):
    """题面八(4)：串点相对独立直达的附加在途时长与承诺时刻余量。"""
    routes, pairs = D["routes"], D["pairs"]
    rows = []
    for combo, p in sorted(pairs.items()):
        for sh in (1, 2):
            if not dm.combo_valid_on_day(1, sh, combo, pairs, routes) and \
               not dm.combo_valid_on_day(2, sh, combo, pairs, routes):
                continue
            dep = routes[(p["lines"][0], sh)]["depart"]
            extra, slack, headroom, direct_end, combo_end = [], [], [], [], []
            for ln, off in zip(p["lines"], p["offsets"]):
                r = routes[(ln, sh)]
                de = dep + r["drive"] + r["unload"]
                ce = dep + off
                direct_end.append(de)
                combo_end.append(ce)
                extra.append(ce - de)
                slack.append(r["latest"] - ce)
                headroom.append(r["latest"] - de)
            tight = min(range(len(slack)), key=lambda i: slack[i])
            sum_direct = sum(routes[(ln, sh)]["fee"] for ln in p["lines"])
            rows.append({
                "组合": combo, "班次": sh, "中心": p["center"], "车型": p["type"],
                "依次线路": "|".join(p["lines"]), "流向数": len(p["lines"]),
                "计费公里": p["km"], "发车分钟": dep,
                "返场分钟": dep + p["return_offset"],
                "各站独立直达卸毕分钟": "|".join(map(str, direct_end)),
                "各站串点卸毕分钟": "|".join(map(str, combo_end)),
                "各站附加在途分钟": "|".join(map(str, extra)),
                "各站原始承诺余量分钟": "|".join(map(str, headroom)),
                "各站串点后余量分钟": "|".join(map(str, slack)),
                "最小串点后余量分钟": min(slack),
                "最大附加在途分钟": max(extra),
                "最紧约束站": p["lines"][tight],
                "串点时效可行": int(min(slack) >= 0 and dep + p["return_offset"] <= 1440),
                "串点基础运费": round(p["fee"], 2),
                "各流向独立直达运费合计": round(sum_direct, 2),
                "合并省运费": round(sum_direct - p["fee"], 2),
                "合并省趟数": len(p["lines"]) - 1,
            })
    return rows


def _summary_row(name, lv, tot, metrics, dt, gap):
    save = BASELINE_OFFICIAL - tot["obj"]
    return {
        "方案": name, "误差档%": lv,
        **{k: round(tot[k], 2) for k in
           ["cost_own", "cost_out", "cost_under", "cost_overflow"]},
        "cost_transfer": 0.0, "总成本": round(tot["obj"], 2),
        "节约元": round(save, 2), "节约%": round(save / BASELINE_OFFICIAL * 100, 3),
        "平均起运装载率": round(metrics["平均起运装载率"], 4),
        "时效承诺达成率": round(metrics["时效承诺达成率"], 4),
        "耗时s": round(dt, 1), "最优性间隙": round(gap, 6)}


def _dump(out, tag, rec, daily=None, stats=None, metrics=None, problems=None, D=None):
    write_csv(out, f"{tag}_车趟明细.csv", rec["trips"])
    write_csv(out, f"{tag}_逐站卸笼.csv", rec["stops"])
    write_csv(out, f"{tag}_外包明细.csv", rec["outs"])
    write_csv(out, f"{tag}_逐车出勤.csv", rec["duty"])
    write_csv(out, f"{tag}_锁定台账.csv", rec.get("locks", []))
    if daily is not None:
        write_csv(out, f"{tag}_逐日成本.csv", daily)
    if stats is not None:
        write_csv(out, f"{tag}_求解质量.csv", [stats])
    if metrics is not None:
        write_csv(out, f"{tag}_复核指标.csv", [metrics])
    if problems is not None:
        write_csv(out, f"{tag}_复核问题.csv", [{"问题": p} for p in problems])
    if D is not None:
        write_csv(out, f"{tag}_逐班配车.csv", per_shift_table(rec, D))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--误差档", default="5,10,20", help="逗号分隔的预测误差档")
    ap.add_argument("--仅直达对比", action="store_true",
                    help="额外跑一遍禁用串点的方案，用于题面八(4)串点/独立加车对比")
    ap.add_argument("--复核", action="store_true",
                    help="不重新求解，只从已提交CSV还原明细并重新复核、重出逐班配车表")
    args = ap.parse_args()
    levels = [int(x) for x in args.误差档.split(",") if x.strip()]

    out = _HERE / "结果_滚动两层"
    out.mkdir(exist_ok=True, parents=True)
    D = dm.load_all()
    write_csv(out, "预测MAPE复核.csv", mape_report(D))
    write_csv(out, "串点边界分析.csv", combo_boundary_table(D))

    if args.复核:
        tags = sorted({p.name.split("_车趟明细.csv")[0]
                       for p in out.glob("*_车趟明细.csv")})
        for tag in tags:
            rec = load_records(out, tag)
            tot = {k: 0.0 for k in ["obj", "cost_own", "cost_under", "cost_out", "cost_overflow"]}
            for t in rec["trips"]:
                tot["cost_own"] += t["自有运费元"]
                tot["cost_under"] += t["空载费元"]
            for o in rec["outs"]:
                tot["cost_out"] += o["外包运费元"]
                tot["cost_overflow"] += o["处置费元"]
            tot["obj"] = sum(tot[k] for k in tot if k != "obj")
            problems, metrics = audit(rec, D, tot)
            write_csv(out, f"{tag}_逐班配车.csv", per_shift_table(rec, D))
            write_csv(out, f"{tag}_复核指标.csv", [metrics])
            write_csv(out, f"{tag}_复核问题.csv", [{"问题": p} for p in problems])
            print(f"{tag} 重算总成本 {tot['obj']:,.2f} 复核问题 {len(problems)}", flush=True)
            for p in problems[:5]:
                print("   ", p)
        return

    t0 = time.time()
    base_tot, base_cages, base_rec = ex.run_fixed_baseline(collect=True)
    base_dt = time.time() - t0
    base_problems, base_metrics = audit(base_rec, D, base_tot)
    print(f"固定基线 总成本 {base_tot['obj']:,.2f}（官方 {BASELINE_OFFICIAL:,.2f}，"
          f"差 {base_tot['obj'] - BASELINE_OFFICIAL:+.2f}） 耗时 {base_dt:.1f}s "
          f"复核问题 {len(base_problems)}", flush=True)
    for p in base_problems[:5]:
        print("   ", p)

    comparison = [_summary_row("固定班次基线", "-", base_tot, base_metrics, base_dt, 0.0)]
    _dump(out, "基线", base_rec, metrics=base_metrics, problems=base_problems, D=D)

    for lv in levels:
        for use_combo in ([True, False] if args.仅直达对比 else [True]):
            name = "滚动两层(直达+串点)" if use_combo else "滚动两层(仅直达加车)"
            tag = f"MAPE{lv:02d}" if use_combo else f"MAPE{lv:02d}_仅直达"
            t0 = time.time()
            tot, cages, rec, daily, stats = run_rolling(lv, collect=True, use_combo=use_combo)
            dt = time.time() - t0
            problems, metrics = audit(rec, D, tot)
            gap = max(stats["inner_max_gap"], stats["outer_max_gap"])
            save = BASELINE_OFFICIAL - tot["obj"]
            print(f"{name} 误差{lv:2d}% 总成本 {tot['obj']:12,.2f} 节约 {save:+10,.2f} "
                  f"({save / BASELINE_OFFICIAL * 100:+.2f}%) "
                  f"清运 {cages['own'] + cages['out']:.0f} "
                  f"耗时 {dt:.0f}s 间隙 {gap * 100:.3f}% 复核问题 {len(problems)}", flush=True)
            for p in problems[:5]:
                print("   ", p)
            comparison.append(_summary_row(name, lv, tot, metrics, dt, gap))
            _dump(out, tag, rec, daily, stats, metrics, problems, D)

    write_csv(out, "五项成本对比.csv", comparison)
    print(f"结果已写入 {out}")


if __name__ == "__main__":
    main()