"""按同一班次联合装载，按全天共享车池配车，并在30天内安排轮休。"""
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from itertools import accumulate
from os import cpu_count

from ortools.sat.python import cp_model
from 配车模型 import (TYPES, FEES, read, write, load_inputs, audit_roster,
                  schedule_month, balanced, ceildiv, money, plan)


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
        return (self.route.fare, 0, 800 * max(0, 7*self.capacity//10 - qty), 0)

    @property
    def total(self):
        return sum(self.fees)


def make_route(name, members, km, offsets, back):
    dep = int(members[0]["发车分钟"])
    _, rate, minimum = TYPES[members[0]["车型"]]
    return Route(name, members[0]["班次"], tuple(r["线路"] for r in members), km, dep,
                 tuple(dep + t for t in offsets), dep + back, max(minimum, rate * km))


def templates(data, routes):
    direct, combos = {}, defaultdict(list)
    for key, r in routes.items():
        t = int(r["直达驾驶分钟"])
        end = t + int(r["卸货分钟"])
        direct[key] = make_route(key[0], [r], int(r["直达公里"]), [end], end+t)
    seen = set()
    shifts = sorted({s for _, s in routes})
    for p in read(data, "02_串点候选.csv"):
        name = p["组合"]
        lines = p["依次线路"].split("|")
        legs, drive, offsets = [list(map(int, p[k].split("|"))) for k in
                               ("各段公里", "各段驾驶分钟", "各站卸毕距发车分钟")]
        km, back = int(p["计费公里"]), int(p["回到始发中心距发车分钟"])
        if (name in seen or not 2 <= len(lines) <= 4 or len(set(lines)) != len(lines)
                or any(len(v) != len(lines) for v in (legs, drive, offsets))
                or min(legs + drive) <= 0 or sum(legs) != km):
            raise ValueError(f"{name}：重复编号、站序、段长或计费公里有误")
        seen.add(name)
        for s in shifts:
            if any((line, s) not in routes for line in lines):
                raise ValueError(f"{name}：无法匹配班次 {s}")
            members = [routes[line, s] for line in lines]
            if any((r["中心"], r["车型"]) != (p["始发中心"], p["车型"]) for r in members):
                raise ValueError(f"{name}：始发中心或车型矛盾")
            if (offsets != list(accumulate(t+int(r["卸货分钟"]) for t,r in zip(drive,members)))
                    or back != offsets[-1]+int(members[-1]["直达驾驶分钟"])):
                raise ValueError(f"{name}：累计卸毕或返场偏移矛盾")
            path = make_route(name, members, km, offsets, back)
            if path.back <= 1440 and all(int(r["备货完成分钟"]) <= path.dep == int(r["发车分钟"])
                    and end <= int(r["最晚卸毕分钟"]) for r,end in zip(members,path.finish)):
                combos[p["始发中心"], p["车型"], s].append(path)
    return direct, combos


def shift_states(jobs, paths, direct, capacity, limit):
    """求所有未被支配的车数/费用组合。每次降低上限至上次实际用车数减一。"""
    qty = {a["线路"]: int(a["实际笼量"]) for a,r in jobs}
    # 只卸货时，同价或更便宜、可覆盖更多站的合法路线能模拟其子集。
    all_paths = list(paths)
    paths = [p for p in paths if not any(set(p.lines) < set(q.lines) and q.fare <= p.fare
                                          for q in paths)]
    model = cp_model.CpModel()
    supply = defaultdict(list)
    counts, unloading, fees = [], [], []
    for p in paths:
        n = model.new_int_var(0, min(limit, ceildiv(sum(qty[i] for i in p.lines), capacity)), p.name)
        drops = [model.new_int_var(0, qty[i], f"{p.name}_{i}") for i in p.lines]
        for i, x in zip(p.lines, drops):
            supply[i].append(x)
        load = sum(drops)
        model.add(load <= capacity*n)
        h = model.new_int_var(0, limit*capacity, "欠装")
        model.add(h >= (7*capacity//10)*n-load)
        fees.extend([p.fare*n, 800*h])
        counts.append(n)
        unloading.append(drops)
    outsourced, hire_counts = {}, []
    for a,r in jobs:
        i = a["线路"]
        m = model.new_int_var(0, int(r["应急外包上限辆"]), "外包趟")
        e = model.new_int_var(0, qty[i], "外包笼")
        model.add(e + sum(supply[i]) == qty[i])
        model.add(e <= capacity*m)
        fees.extend([m*(3*direct[i].fare//2), 1000*e])
        outsourced[i] = e
        hire_counts.append(m)
    model.add(sum(counts) <= limit)
    model.add(sum(counts) + sum(hire_counts) >= ceildiv(sum(qty.values()), capacity))
    model.minimize(sum(fees))
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.linearization_level = 2
    states = {}
    while True:
        status = solver.solve(model)
        if status == cp_model.INFEASIBLE:
            break
        if status != cp_model.OPTIMAL:
            raise RuntimeError(f"班内成本未证明最优：{solver.status_name(status)}")
        trips = []
        used = sum(solver.value(n) for n in counts)
        for p,n,x in zip(paths, counts, unloading):
            remaining = [solver.value(v) for v in x]
            # 同路线车辆均衡起运，逐站整笼切分可实现模型中的合计欠装费。
            for space in balanced(sum(remaining), solver.value(n)):
                loads = {}
                for i,line in enumerate(p.lines):
                    take = min(space, remaining[i])
                    if take:
                        loads[line] = take
                    space -= take
                    remaining[i] -= take
                actual = min((q for q in all_paths if q.fare == p.fare and loads.keys() <= set(q.lines)),
                             key=lambda q: (len(q.lines), q.km, q.name))
                trips.append(Trip(actual, tuple(loads.get(i, 0) for i in actual.lines), False, capacity))
        for i,e in outsourced.items():
            q = solver.value(e)
            trips.extend(Trip(direct[i], (part,), True, capacity)
                         for part in balanced(q, ceildiv(q, capacity)))
        cost = sum(t.total for t in trips)
        if cost != round(solver.objective_value):
            raise ValueError("逐趟计费与班内最优成本不符")
        states[used] = cost, tuple(trips)
        if used == 0:
            break
        model.add(sum(counts) < used)
    return states


def solve_group(task):
    center, kind, days, roster, history, direct, combos = task
    capacity = TYPES[kind][0]
    tables, eligible = [], 0
    for jobs in days:
        shifts = defaultdict(list)
        for a,r in jobs:
            shifts[a["班次"]].append((a,r))
        options = []
        for s,batch in sorted(shifts.items()):
            single = {a["线路"]: direct[a["线路"], s] for a,r in batch}
            valid = [p for p in combos[center,kind,s] if set(p.lines) <= single.keys()]
            eligible += len(valid)
            options.append(shift_states(batch, [*single.values(), *valid], single, capacity, len(roster)))
        tables.append(day_states(options, len(roster)))
    schedule, lower, cost = schedule_month(tables, roster, history)
    return center, kind, schedule, lower, cost, eligible


def run_joint(data, out):
    routes, fleet, history, groups = load_inputs(data)
    direct, combos = templates(data, routes)
    tasks = [(c,k,[groups[d,c,k] for d in range(1,31)], fleet[c,k], history, direct, combos)
             for c,k in sorted(fleet.keys() | {(c,k) for d,c,k in groups})]
    with ProcessPoolExecutor(max_workers=min(4, cpu_count() or 1)) as pool:
        results = list(pool.map(solve_group, tasks))
    trips, stops, proofs, audit = [], [], [], []
    lines, links, shift_counts = {}, defaultdict(list), defaultdict(Counter)
    days = defaultdict(Counter)
    for (day,center,kind), jobs in groups.items():
        for a,r in jobs:
            key = day,a["线路"],a["班次"]
            lines[key] = dict(**a, 中心=center, 车型=kind)
            p = direct[key[1:]]
            ref = plan(int(a["实际笼量"]), TYPES[kind][0], p.fare, int(r["预排自有车"]))
            days[day,center].update({"固定成本元": ref.total, "实际笼量": int(a["实际笼量"]),
                                     "有效班次": 1})
    for center,kind,schedule,lower,cost,eligible in results:
        proofs.append(dict(中心=center,车型=kind,有效串点选项=eligible,求解状态="OPTIMAL",
                           无休息约束成本元=money(lower),模型成本元=money(cost)))
        group_cost = 0
        for day,(path,chosen) in enumerate(schedule,1):
            cars = iter(chosen)
            for seq,t in enumerate(path,1):
                p = t.route
                s = p.shift
                date = lines[day,p.lines[0],s]["日期"]
                tid = f"{day:02}-{center}-{kind}-{seq:02}"
                car = f"E-{tid}" if t.hired else next(cars)
                mode = "外包" if t.hired else "串点" if len(p.lines)>1 else "直达"
                if t.hired and len(p.lines)!=1:
                    raise ValueError("外包仅允许直达")
                load = sum(t.loads)
                trips.append(dict(日序=day,日期=date,中心=center,车型=kind,班次=s,趟次ID=tid,
                                  运输方式=mode,车号=car,路线=p.name,依次线路="|".join(p.lines),
                                  发车分钟=p.dep,返场分钟=p.back,计费公里=p.km,起运笼量=load,
                                  **dict(zip(FEES,map(money,t.fees))),合计元=money(t.total)))
                if not t.hired:
                    audit.append(dict(日序=day,中心=center,车型=kind,班次=s,线路=p.name,自有趟=1,自有车号=car))
                group_cost += t.total
                days[day,center].update({mode+"趟":1,mode+"笼":load,"模型成本元":t.total,
                                         **dict(zip(FEES,t.fees))})
                for index,(i,q,end) in enumerate(zip(p.lines,t.loads,p.finish),1):
                    key = day,i,s
                    r = routes[i,s]
                    deadline = int(r["最晚卸毕分钟"])
                    if not (0 <= q <= load <= t.capacity and int(r["备货完成分钟"]) <= p.dep
                            and end <= deadline and p.back <= 1440):
                        raise ValueError(f"{tid} {i} 时效或容量不符")
                    stops.append(dict(趟次ID=tid,站序=index,线路=i,入站段载量=load,卸笼量=q,
                                      卸后余量=load-q,卸毕分钟=end,最晚卸毕分钟=deadline,
                                      卸毕余量分钟=deadline-end,相对直达附加分钟=end-direct[i,s].finish[0]))
                    load -= q
                    shift_counts[key][mode+"笼"] += q
                    shift_counts[key][mode+"趟"] += 1
                    links[key].append(tid)
                if load:
                    raise ValueError(f"{tid} 末站未卸空")
        if cost != group_cost:
            raise ValueError("月度调度与车趟成本不符")
    for key,row in lines.items():
        c = shift_counts[key]
        baseline = int(routes[key[1:]]["预排自有车"])
        if (sum(c[m+"笼"] for m in ("直达","串点","外包")) != int(row["实际笼量"])
                or c["外包趟"] > int(routes[key[1:]]["应急外包上限辆"])):
            raise ValueError(f"{key} 逐班守恒或外包上限不符")
        row.update({m+"笼":c[m+"笼"] for m in ("直达","串点","外包")})
        row.update(自有直达趟=c["直达趟"],预排自有趟=baseline,直达增减趟=c["直达趟"]-baseline,
                   串点到访趟=c["串点趟"],外包趟=c["外包趟"],关联趟次ID="|".join(links[key]))
    attendance = audit_roster(audit, fleet, history)
    def summary(counter):
        keys = ["有效班次","实际笼量","直达趟","串点趟","外包趟","直达笼","串点笼","外包笼",
                *FEES,"模型成本元","固定成本元"]
        return {k:money(counter[k]) if k.endswith("元") else counter[k] for k in keys}
    total = Counter()
    for c in days.values():
        total.update(c)
    out.mkdir(exist_ok=True, parents=True)
    write(out,"车趟明细.csv",trips)
    write(out,"逐站卸笼.csv",stops)
    write(out,"逐班配车.csv",[lines[k] for k in sorted(lines)])
    write(out,"逐车出勤.csv",attendance)
    write(out,"分组最优成本.csv",proofs)
    write(out,"中心逐日汇总.csv",[dict(日序=d,中心=c,**summary(v)) for (d,c),v in sorted(days.items())])
    write(out,"全期汇总.csv",[summary(total)])
    print(summary(total))


def day_states(shifts, limit):
    states = {0: (0, ())}
    for options in shifts:
        new = {}
        for k,(a, left) in states.items():
            for j,(b, right) in options.items():
                n = k+j
                if n <= limit and (n not in new or a+b < new[n][0]):
                    new[n] = a+b, left+right
        states = new
    if not states:
        raise ValueError("日内共享车池无法满足需求")
    return states
