"""按中心和车型联合优化30天直达配车与轮休。依赖 ortools，金额以分计。"""
import argparse
import csv
from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from ortools.sat.python import cp_model


HERE = Path(__file__).resolve().parent
# 车型 -> (容量/笼, 费率/分每公里, 单趟保底/分)
TYPES = {"30T": (120, 580, 110000), "14T": (60, 540, 50000)}
FEES = ("自有运费元", "外包运费元", "欠装费元", "处置费元")


def read(folder, name):
    with (folder / name).open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def write(folder, name, records):
    with (folder / name).open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(records[0]))
        writer.writeheader()
        writer.writerows(records)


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


def daily_states(choices, fleet_size):
    # 状态为处理完前若干班、恰用 k 辆自有车时的最低费用及对应方案。
    states = {0: (0, ())}
    for options in choices:
        following = {}
        for used, (cost, path) in states.items():
            for option in options:
                count = used + option.own
                value = cost + option.total
                if count <= fleet_size and (count not in following or value < following[count][0]):
                    following[count] = value, path + (option,)
        states = following
    if not states:
        raise ValueError("自有车池与逐班外包上限无法覆盖本组需求")
    return states


def initial_streak(history):
    n = 0
    for duty in history:
        n = n + 1 if duty else 0
    return n


def schedule_month(days, roster, history):
    """每天从配车费用表选一项，七组连续出勤状态联结各日。"""
    model = cp_model.CpModel()
    streak = {v: initial_streak(history[v]) for v in roster}
    counts = Counter(streak.values())
    available = [counts[k] for k in range(7)]
    limit = len(roster)
    decisions, dispatch, objective = [], [], []
    lower = 0
    for day, states in enumerate(days, 1):
        lower += min(cost for cost, path in states.values())
        # 较少出车且成本更低或相同的方案总能多留车辆休息。
        candidates = {}
        best = None
        for n, (cost, path) in sorted(states.items()):
            if best is None or cost < best:
                candidates[n] = model.new_bool_var(f"day{day}_use{n}")
                best = cost
        model.add_exactly_one(candidates.values())
        objective.extend((states[n][0] - best) * b for n, b in candidates.items())
        duty = [model.new_int_var(0, limit, f"day{day}_streak{k}") for k in range(6)]
        for k, count in enumerate(duty):
            model.add(count <= available[k])
        model.add(sum(duty) == sum(n * b for n, b in candidates.items()))
        available = [limit - sum(duty), *duty]
        decisions.append(candidates)
        dispatch.append(duty)
    model.minimize(sum(objective))
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    status = solver.solve(model)
    if status != cp_model.OPTIMAL:
        raise RuntimeError(f"30天排班未证明最优：{solver.status_name(status)}")

    result = []
    for states, candidates, duty in zip(days, decisions, dispatch):
        n = next(n for n, choice in candidates.items() if solver.value(choice))
        chosen = []
        for k, count in enumerate(duty):
            pool = sorted(v for v in roster if streak[v] == k)
            chosen.extend(pool[:solver.value(count)])
        if len(chosen) != n:
            raise ValueError("分组解无法还原到实际车号")
        work = set(chosen)
        streak = {v: streak[v] + 1 if v in work else 0 for v in roster}
        result.append((states[n][1], chosen))
    cost = sum(sum(p.total for p in path) for path, _ in result)
    if cost != lower + round(solver.objective_value):
        raise ValueError("还原排班成本与求解器不符")
    return result, lower, cost


def audit_roster(details, fleet, history):
    """独立从逐班输出重建车辆出勤并检查所有跨期七日窗口。"""
    assignment = {}
    owner = {v: group for group, roster in fleet.items() for v in roster}
    for r in details:
        ids = r["自有车号"].split("|") if r["自有车号"] else []
        if len(ids) != r["自有趟"]:
            raise ValueError("自有趟数和实际车号数量不符")
        for v in ids:
            key = (int(r["日序"]), v)
            if key in assignment or owner[v] != (r["中心"], r["车型"]):
                raise ValueError(f"重复出车或车辆归属不符 {key}")
            assignment[key] = (r["线路"], r["班次"])
    records = []
    for v, (center, kind) in sorted(owner.items()):
        flags = list(history[v])
        streak = initial_streak(flags)
        for d in range(1, 31):
            trip = assignment.get((d, v))
            flags.append(int(trip is not None))
            streak = streak + 1 if trip else 0
            if sum(flags[-7:]) > 6:
                raise ValueError(f"{v} 在日序 {d} 连续出勤超过6天")
            line, shift = trip or ("", "")
            records.append(dict(日序=d, 车辆=v, 中心=center, 车型=kind,
                                出勤=flags[-1], 线路=line, 班次=shift, 日末连续出勤天数=streak))
    return records


def balanced(qty, n):
    if not n:
        return []
    each, extra = divmod(qty, n)
    return [each + int(i < extra) for i in range(n)]


def load_inputs(data):
    routes = {}
    for r in read(data, "01_线路班次.csv"):
        key = r["线路"], r["班次"]
        if key in routes or r["班期"] not in ("每日", "单日序", "双日序"):
            raise ValueError(f"重复模板或未知班期 {key}")
        dep, travel, dwell = (int(r[k]) for k in ("发车分钟", "直达驾驶分钟", "卸货分钟"))
        finish = dep + travel + dwell
        if not (int(r["备货完成分钟"]) <= dep and finish <= int(r["最晚卸毕分钟"])
                and finish + travel <= 1440):
            raise ValueError(f"直达时窗不可行 {key}")
        routes[key] = r
    fleet = defaultdict(list)
    history = {}
    for v in read(data, "06_车辆期初.csv"):
        if v["车辆"] in history:
            raise ValueError(f"重复车号 {v['车辆']}")
        flags = tuple(int(v[f"日序{d}出勤"]) for d in range(-5, 1))
        if any(x not in (0, 1) for x in flags):
            raise ValueError(f"无效期初出勤标记 {v['车辆']}")
        history[v["车辆"]] = flags
        fleet[v["第1天初中心"], v["车型"]].append(v["车辆"])
    actual = read(data, "04_实际需求.csv")
    expected = {(d, line, shift) for d in range(1, 31) for (line, shift), r in routes.items()
                if r["班期"] in ("每日", "单日序" if d % 2 else "双日序")}
    groups = defaultdict(list)
    for row in actual:
        day, line, shift = int(row["日序"]), row["线路"], row["班次"]
        key = day, line, shift
        if key not in expected or int(row["实际笼量"]) < 0:
            raise ValueError(f"需求重复、班期不符或负需求 {key}")
        expected.remove(key)
        r = routes[line, shift]
        groups[day, r["中心"], r["车型"]].append((row, r))
    if expected:
        raise ValueError(f"缺少有效班次需求 {min(expected)}")
    return routes, fleet, history, groups


def main(data, out):
    routes, fleet, history, groups = load_inputs(data)

    tables, references = {}, {}
    for (day, center, kind), jobs in sorted(groups.items()):
        jobs.sort(key=lambda pair: (pair[0]["班次"], pair[0]["线路"]))
        limit = len(fleet[center, kind])
        capacity, rate, minimum = TYPES[kind]
        choices, fixed = [], []
        for row, r in jobs:
            qty = int(row["实际笼量"])
            base = max(minimum, int(r["直达公里"]) * rate)
            cap = int(r["应急外包上限辆"])
            options = [plan(qty, capacity, base, n)
                       for n in range(min(limit, ceildiv(qty, capacity)) + 1)]
            choices.append([p for p in options if p.hired <= cap])
            fixed.append(plan(qty, capacity, base, int(r["预排自有车"])))
            if fixed[-1].hired > cap:
                raise ValueError("固定班次方案超出外包上限")
        if sum(p.own for p in fixed) > limit:
            raise ValueError("固定班次方案超出车池上限")
        tables[day, center, kind] = daily_states(choices, limit)
        references[day, center, kind] = fixed

    schedules, proofs = {}, []
    for center, kind in sorted(fleet.keys() | {(c, k) for _, c, k in groups}):
        days = [tables.get((day, center, kind), {0: (0, ())}) for day in range(1, 31)]
        schedule, lower, cost = schedule_month(days, fleet[center, kind], history)
        proofs.append(dict(中心=center, 车型=kind, 求解状态="OPTIMAL", 无休息约束成本元=money(lower),
                           含休息约束成本元=money(cost), 休息约束增量元=money(cost-lower)))
        for day, solution in enumerate(schedule, 1):
            schedules[day, center, kind] = solution

    details, summaries = [], defaultdict(Counter)
    for (day, center, kind), jobs in sorted(groups.items()):
        optimal, chosen = schedules[day, center, kind]
        vehicles = iter(chosen)
        capacity = TYPES[kind][0]
        fixed = references[day, center, kind]
        for (row, r), p, ref in zip(jobs, optimal, fixed):
            loads = balanced(p.own_load, p.own)
            hired = balanced(p.hired_load, p.hired)
            qty = int(row["实际笼量"])
            if (sum(loads + hired) != qty or max(loads + hired, default=0) > capacity
                    or sum(max(0, 7 * capacity // 10 - x) for x in loads) * 800 != p.fees[2]):
                raise ValueError("逐车装载与计费不一致")
            delta = p.own - ref.own
            action = "加车" if delta > 0 else "减车" if delta < 0 else "维持"
            saved = ref.total - p.total
            details.append({
                **row, "中心": center, "车型": kind, "发车分钟": r["发车分钟"],
                "预排自有趟": ref.own, "调整": action, "增减趟数": delta,
                "自有趟": p.own, "外包趟": p.hired, "自有笼": p.own_load, "外包笼": p.hired_load,
                "自有车号": "|".join(next(vehicles) for _ in loads),
                "自有逐车笼量": "|".join(map(str, loads)), "外包逐车笼量": "|".join(map(str, hired)),
                **dict(zip(FEES, map(money, p.fees))), "模型成本元": money(p.total),
                "固定成本元": money(ref.total), "节省元": money(saved)})
            s = summaries[day, row["日期"], row["日型"], center]
            s.update({"有效班次": 1, "实际笼量": qty, "自有趟": p.own, "外包趟": p.hired,
                      "自有笼": p.own_load, "外包笼": p.hired_load, "加车班次": int(delta > 0),
                      "减车班次": int(delta < 0), "维持班次": int(delta == 0),
                      **dict(zip(FEES, p.fees)), "模型成本元": p.total,
                      "固定成本元": ref.total, "节省元": saved})
    def formatted(s):
        return {key: money(v) if key.endswith("元") else v for key, v in s.items()}

    daily = [dict(日序=d, 日期=date, 日型=t, 中心=c, **formatted(s))
             for (d, date, t, c), s in sorted(summaries.items())]
    total = Counter()
    for s in summaries.values():
        total.update(s)
    attendance = audit_roster(details, fleet, history)
    lower = sum(Decimal(p["无休息约束成本元"]) for p in proofs)
    total["无休息约束成本元"] = int(lower * 100)
    total["休息约束增量元"] = total["模型成本元"] - total["无休息约束成本元"]
    out.mkdir(exist_ok=True, parents=True)
    write(out, "逐班配车.csv", details)
    write(out, "中心逐日汇总.csv", daily)
    write(out, "全期汇总.csv", [formatted(total)])
    write(out, "逐车出勤.csv", attendance)
    write(out, "分组最优成本.csv", proofs)
    print(formatted(total))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=HERE / "数据")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--仅直达", action="store_true", help="复算含轮休的纯直达基准")
    args = parser.parse_args()
    if args.仅直达:
        main(args.data, args.out or HERE / "结果_含休息约束")
    else:
        from 串点配车 import run_joint
        run_joint(args.data, args.out or HERE / "结果_直达与串点")
