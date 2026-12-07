# -*- coding: utf-8 -*-
"""
赛题 1.2 滚动核心 —— 执行层（直达 + 串点）
================================================
执行层：给定某天的“服务趟数”方案（直达/串点），用实际货量指派车辆、
做最优装载、算成本、更新车辆连续出勤状态，并产出逐车逐站明细。

服务（service）统一表示，见 data_model.services_on_day：
  {id, kind, center, type, capacity, fee, km, flows, dep, back, stops}
一趟 = 一辆车（自有车每日最多 1 趟载货任务）。串点一趟顺序服务 2~4 个流向，
只收一次趟费，空载只看起运总装载。

执行步骤：
  1) 车辆指派：每个(中心,车型)按“连续出勤最小者先派”，streak=6 强制休息；
  2) 装载：给定趟数，用实际货量解一个小 MIP，把货分给直达/串点/外包，
     使“空载+外包+处置”最小（趟费已由趟数决定）；
  3) 把服务级装载量还原成逐趟逐站卸笼量（先填到 70% 门槛再补满，
     可精确达到 MIP 的合计欠装下界）；
  4) 更新 streak，校验时效/返场/容量/守恒。
"""

import os
import sys
from collections import defaultdict, Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
sys.path.insert(0, r"E:\DS_workspace_比赛\pylibs")
import highspy  # noqa: E402
import data_model as dm  # noqa: E402

UNDERLOAD_THRESHOLD = 0.70
UNDERLOAD_UNIT = 8.0
OVERFLOW_UNIT = 10.0
OUTSOURCE_MULT = 1.5
LOAD_WORKERS = max(1, min(8, os.cpu_count() or 2))


def init_vehicles(fleet):
    return [{"id": v["vehicle"], "type": v["type"],
             "center": v["center"], "streak": v["streak"]}
            for v in fleet.values()]


def streak_distribution(vehicles):
    dist = defaultdict(Counter)
    for v in vehicles:
        dist[(v["center"], v["type"])][v["streak"]] += 1
    return dist


def trip_targets(total, n, capacity):
    """把 total 笼分到 n 趟，使 Σmax(0,0.7K-q) 恰等于合计欠装下界。

    先逐趟填到经济门槛 0.7K，再把余量补到额定容量；这样低载趟数最少，
    与执行层 MIP 的聚合空载约束取到同一个值。
    """
    if n <= 0:
        return []
    threshold = int(round(UNDERLOAD_THRESHOLD * capacity))
    q = [0] * n
    rem = total
    for i in range(n):
        take = min(threshold, rem)
        q[i] = take
        rem -= take
    for i in range(n):
        take = min(capacity - q[i], rem)
        q[i] += take
        rem -= take
    if rem:
        raise RuntimeError(f"装载量 {total} 超出 {n} 趟容量 {capacity}")
    return q


def split_loads(service, n, loads):
    """服务级 {流向: 笼量} → n 趟的逐站卸笼量列表。"""
    targets = trip_targets(sum(loads.values()), n, service["capacity"])
    remaining = {f: int(q) for f, q in loads.items()}
    out = []
    for space in targets:
        drops = []
        for st in service["stops"]:
            f = (st["line"], st["shift"])
            take = min(space, remaining.get(f, 0))
            drops.append(take)
            remaining[f] = remaining.get(f, 0) - take
            space -= take
        out.append(drops)
    if any(v for v in remaining.values()):
        raise RuntimeError(f"{service['id']} 逐趟拆分未卸空")
    return out


# ---------------------------------------------------------------------------
# 装载 MIP（给定趟数 x，用实际货量，最小化 空载+外包+处置）
# 服务不跨(中心,车型)、流向也只被同组服务覆盖，故按组拆成互不影响的小 MIP。
# ---------------------------------------------------------------------------
def _load_group(active, flows, n_trips, demand, routes):
    """单个(中心,车型)组。返回 (cost_dict, loads, outs)。"""
    loads = {s["id"]: {} for s in active}
    outs = {}

    if not active:
        out_cost = overflow = out_cages = 0.0
        for f in flows:
            r = routes[f]
            q = demand[f]
            t = (q + r["capacity"] - 1) // r["capacity"]
            if t > r["out_cap"]:
                raise RuntimeError(f"{f} 全外包需{t}趟，超上限{r['out_cap']}")
            out_cost += t * OUTSOURCE_MULT * r["fee"]
            overflow += q * OVERFLOW_UNIT
            out_cages += q
            outs[f] = q
        return ({"trip_fee": 0.0, "under": 0.0, "out": out_cost,
                 "overflow": overflow, "own_cages": 0.0, "out_cages": out_cages},
                loads, outs)

    var = {}
    costs, lowers, uppers, is_int = [], [], [], []

    def addvar(name, lb, ub, cost, integer=False):
        var[name] = len(costs)
        costs.append(cost); lowers.append(lb); uppers.append(ub); is_int.append(integer)

    svc_flows = {}
    for i, s in enumerate(active):
        svc_flows[i] = [f for f in s["flows"] if f in demand]
        addvar((i, "e"), 0, 1e12, 1.0)
        for f in svc_flows[i]:
            addvar((i, f), 0, demand[f], 0.0, integer=True)
    for f in flows:
        r = routes[f]
        addvar((f, "o"), 0, demand[f], OVERFLOW_UNIT, integer=True)
        addvar((f, "t"), 0, r["out_cap"], OUTSOURCE_MULT * r["fee"], integer=True)

    flow_services = defaultdict(list)
    for i, s in enumerate(active):
        for f in s["flows"]:
            if f in demand:
                flow_services[f].append(i)

    h = highspy.Highs()
    h.setOptionValue("output_flag", False)
    h.setOptionValue("threads", 1)
    h.changeObjectiveSense(highspy.ObjSense.kMinimize)
    for lb, ub in zip(lowers, uppers):
        h.addVar(lb, ub)
    h.changeColsCost(len(costs), list(range(len(costs))), costs)
    int_idx = [k for k, v in enumerate(is_int) if v]
    if int_idx:
        h.changeColsIntegrality(len(int_idx), int_idx,
                                [highspy.HighsVarType.kInteger] * len(int_idx))
    inf = highspy.kHighsInf

    def addrow(lb, ub, indices, values):
        h.addRow(lb, ub, len(indices), indices, values)

    # ① 守恒：Σ覆盖f的服务装载 + 外包 = D_f
    for f in flows:
        idxs = [var[(f, "o")]]; vals = [1.0]
        for i in flow_services[f]:
            idxs.append(var[(i, f)]); vals.append(1.0)
        addrow(demand[f], demand[f], idxs, vals)

    # ② 容量：Σ_y <= K * x  ③ 空载：e + 8Σ_y >= 8*0.7*K*x
    for i, s in enumerate(active):
        K = s["capacity"]; x = n_trips[s["id"]]
        threshold = int(round(UNDERLOAD_THRESHOLD * K))
        y_idx = [var[(i, f)] for f in svc_flows[i]]
        addrow(-inf, float(K * x), y_idx, [1.0] * len(y_idx))
        addrow(float(UNDERLOAD_UNIT * threshold * x), inf,
               [var[(i, "e")]] + y_idx, [1.0] + [UNDERLOAD_UNIT] * len(y_idx))

    # ④ 外包：o - K*t <= 0
    for f in flows:
        addrow(-inf, 0.0, [var[(f, "o")], var[(f, "t")]],
               [1.0, -float(routes[f]["capacity"])])

    h.run()
    if h.modelStatusToString(h.getModelStatus()) != "Optimal":
        raise RuntimeError("装载MIP不可行")
    sol = h.getSolution().col_value

    for i, s in enumerate(active):
        for f in svc_flows[i]:
            q = int(round(sol[var[(i, f)]]))
            if q:
                loads[s["id"]][f] = q
    for f in flows:
        outs[f] = int(round(sol[var[(f, "o")]]))

    under = sum(sol[var[(i, "e")]] for i in range(len(active)))
    out_cost = sum(sol[var[(f, "t")]] * OUTSOURCE_MULT * routes[f]["fee"] for f in flows)
    overflow = sum(outs[f] * OVERFLOW_UNIT for f in flows)
    own_cages = sum(sum(loads[s["id"]].values()) for s in active)
    out_cages = sum(outs.values())
    trip_fee = sum(n_trips[s["id"]] * s["fee"] for s in active)

    return ({"trip_fee": trip_fee, "under": under, "out": out_cost,
             "overflow": overflow, "own_cages": own_cages, "out_cages": out_cages},
            loads, outs)


def load_and_cost(services, n_trips, demand, routes, param):
    """
    services: 服务列表；n_trips: {service_id: 趟数}；demand: {(线路,班次): 实际笼量}
    返回 (cost_dict, loads, outs)
      loads: {service_id: {(线路,班次): 整数笼量}}
      outs : {(线路,班次): 外包笼量}
    """
    active_by, flows_by = defaultdict(list), defaultdict(list)
    for s in services:
        if n_trips.get(s["id"], 0) > 0:
            active_by[(s["center"], s["type"])].append(s)
    for f in sorted(demand.keys()):
        r = routes[f]
        flows_by[(r["center"], r["type"])].append(f)

    keys = ["trip_fee", "under", "out", "overflow", "own_cages", "out_cages"]
    tot = dict.fromkeys(keys, 0.0)
    loads, outs = {}, {}
    args = [(active_by.get(g, []), flows_by.get(g, []), n_trips, demand, routes)
            for g in sorted(set(active_by) | set(flows_by))]
    with ThreadPoolExecutor(max_workers=min(LOAD_WORKERS, len(args))) as pool:
        results = list(pool.map(lambda a: _load_group(*a), args))
    for part, ld, ot in results:
        for k in keys:
            tot[k] += part[k]
        loads.update(ld)
        outs.update(ot)
    return tot, loads, outs


# ---------------------------------------------------------------------------
# 执行一天
# ---------------------------------------------------------------------------
def execute_day(d, services, n_trips, vehicles, routes, actual, param):
    """返回 (cost, vehicles, detail)。detail 含逐趟明细、外包明细与逐车出勤。"""
    flows = dm.flows_on_day(d, routes)
    demand = {f: actual.get((d, *f), 0) for f in flows}

    used = [s for s in services if n_trips.get(s["id"], 0) > 0]
    for s in used:
        if s["back"] > 1440:
            raise RuntimeError(f"day{d} {s['id']} 返场 {s['back']} 超 24:00")
        for st in s["stops"]:
            if st["ready"] > s["dep"] or s["dep"] + st["off"] > st["latest"]:
                raise RuntimeError(f"day{d} {s['id']} 站点 {st['line']} 时效不可行")

    # 1) 每(中心,车型)需要多少辆车
    need = Counter()
    for s in used:
        need[(s["center"], s["type"])] += n_trips[s["id"]]

    # 2) 指派车辆（连续出勤最小者先派，每车每日最多 1 趟）
    avail_by = defaultdict(list)
    for v in vehicles:
        if v["streak"] <= 5:
            avail_by[(v["center"], v["type"])].append((v["streak"], v["id"]))
    pool = {}
    for g, k in need.items():
        lst = sorted(avail_by.get(g, []))
        if k > len(lst):
            raise RuntimeError(f"day{d} {g} 缺车：需{k} 可用{len(lst)}")
        pool[g] = [vid for _, vid in lst[:k]]
    cursor = Counter()
    worked = set()
    for g in need:
        worked.update(pool[g])

    # 3) 装载 + 成本
    lc, loads, outs = load_and_cost(services, n_trips, demand, routes, param)

    # 4) 还原逐趟逐站明细
    trips, stops_rows = [], []
    under_check = 0.0
    for s in sorted(used, key=lambda x: (x["center"], x["type"], x["dep"], x["id"])):
        n = n_trips[s["id"]]
        per_trip = split_loads(s, n, loads[s["id"]])
        g = (s["center"], s["type"])
        for seq, drops in enumerate(per_trip):
            vid = pool[g][cursor[g]]
            cursor[g] += 1
            onboard = sum(drops)
            if onboard > s["capacity"]:
                raise RuntimeError(f"day{d} {s['id']} 起运 {onboard} 超容量")
            under = UNDERLOAD_UNIT * max(0, int(round(UNDERLOAD_THRESHOLD * s["capacity"])) - onboard)
            under_check += under
            tid = f"{d:02d}-{s['center']}-{s['type']}-{vid}"
            mode = "串点" if s["kind"] == "串点" else "直达"
            leg_loads, rest = [], onboard
            for q in drops:
                leg_loads.append(rest)
                rest -= q
            trips.append({
                "日序": d, "中心": s["center"], "车型": s["type"],
                "班次": s["stops"][0]["shift"], "趟次ID": tid, "运输方式": mode,
                "车号": vid, "路线": s["id"], "依次线路": "|".join(f[0] for f in s["flows"]),
                "发车分钟": s["dep"], "返场分钟": s["back"], "计费公里": s["km"],
                "起运笼量": onboard, "各站卸笼量": "|".join(map(str, drops)),
                "各段在车载笼量": "|".join(map(str, leg_loads)),
                "自有运费元": round(s["fee"], 2), "空载费元": round(under, 2),
                "合计元": round(s["fee"] + under, 2),
            })
            rest = onboard
            for idx, (st, q) in enumerate(zip(s["stops"], drops), 1):
                end = s["dep"] + st["off"]
                if rest > s["capacity"] or q > onboard:
                    raise RuntimeError(f"{tid} 区段容量越限")
                stops_rows.append({
                    "趟次ID": tid, "日序": d, "站序": idx, "线路": st["line"],
                    "班次": st["shift"], "入站段载量": rest, "卸笼量": q,
                    "卸后余量": rest - q, "卸毕分钟": end,
                    "最晚卸毕分钟": st["latest"], "卸毕余量分钟": st["latest"] - end,
                })
                rest -= q
            if rest:
                raise RuntimeError(f"{tid} 末站未卸空")
    if abs(under_check - lc["under"]) > 1e-6:
        raise RuntimeError(f"day{d} 逐趟空载 {under_check} 与MIP {lc['under']} 不符")

    out_rows = []
    for f in sorted(outs):
        q = outs[f]
        if not q:
            continue
        r = routes[f]
        t = (q + r["capacity"] - 1) // r["capacity"]
        if t > r["out_cap"]:
            raise RuntimeError(f"day{d} {f} 外包{t}趟超上限{r['out_cap']}")
        base = OUTSOURCE_MULT * r["fee"]
        for i in range(t):
            loaded = min(r["capacity"], q - i * r["capacity"])
            out_rows.append({
                "日序": d, "线路": f[0], "班次": f[1], "中心": r["center"],
                "车型": r["type"], "外包趟序": i + 1, "外包笼量": loaded,
                "发车分钟": r["depart"], "外包运费元": round(base, 2),
                "处置费元": round(loaded * OVERFLOW_UNIT, 2),
            })

    # 5) 更新 streak
    duty = []
    for v in vehicles:
        if v["id"] in worked:
            v["streak"] += 1
            if v["streak"] > 6:
                raise RuntimeError(f"day{d} {v['id']} 连续出勤超6")
        else:
            v["streak"] = 0
        duty.append({"日序": d, "车辆": v["id"], "中心": v["center"],
                     "车型": v["type"], "出勤": int(v["id"] in worked),
                     "日末连续出勤天数": v["streak"]})

    # 6) 逐班守恒
    closed = Counter()
    for row in stops_rows:
        closed[(row["日序"], row["线路"], row["班次"])] += row["卸笼量"]
    for row in out_rows:
        closed[(row["日序"], row["线路"], row["班次"])] += row["外包笼量"]
    for f in flows:
        if closed[(d, *f)] != demand[f]:
            raise RuntimeError(f"day{d} {f} 未守恒：{closed[(d, *f)]} != {demand[f]}")

    cost = {
        "obj": lc["trip_fee"] + lc["under"] + lc["out"] + lc["overflow"],
        "cost_own": lc["trip_fee"],
        "cost_under": lc["under"],
        "cost_out": lc["out"],
        "cost_overflow": lc["overflow"],
        "own_trips": sum(n_trips.get(s["id"], 0) for s in services),
        "own_cages": lc["own_cages"],
        "out_cages": lc["out_cages"],
    }
    detail = {"trips": trips, "stops": stops_rows, "outs": out_rows, "duty": duty}
    return cost, vehicles, detail


def run_fixed_baseline(collect=False):
    """固定班次基线：每个有效班次 1 辆自有车，缺口当日紧急外包。"""
    D = dm.load_all()
    routes, actual, fleet, param, pairs = D["routes"], D["actual"], D["fleet"], D["param"], D["pairs"]
    vehicles = init_vehicles(fleet)
    tot = {k: 0.0 for k in ["obj", "cost_own", "cost_under", "cost_out", "cost_overflow"]}
    cages = {"own": 0.0, "out": 0.0}
    records = {"trips": [], "stops": [], "outs": [], "duty": []}
    for d in range(1, 31):
        services = [s for s in dm.services_on_day(d, routes, pairs) if s["kind"] == "直达"]
        n_trips = {s["id"]: 1 for s in services}
        cost, vehicles, detail = execute_day(d, services, n_trips, vehicles, routes, actual, param)
        for k in tot:
            tot[k] += cost[k]
        cages["own"] += cost["own_cages"]
        cages["out"] += cost["out_cages"]
        if collect:
            for k in records:
                records[k].extend(detail[k])
    return (tot, cages, records) if collect else tot


if __name__ == "__main__":
    tot = run_fixed_baseline()
    print("固定班次基线（执行层复现）30天:")
    print(f"  总成本   {tot['obj']:>12,.2f}   (官方 8221701.80)")
    print(f"  自有 {tot['cost_own']:>12,.2f}  空载 {tot['cost_under']:>12,.2f}  "
          f"外包 {tot['cost_out']:>12,.2f}  爆仓 {tot['cost_overflow']:>12,.2f}")
    print(f"  差异 {tot['obj'] - 8221701.80:+.2f}")