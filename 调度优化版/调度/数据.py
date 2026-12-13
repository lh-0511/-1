"""载入并校验输入。预测和实绩由回放层按时点交付。"""

from collections import defaultdict
from decimal import Decimal

from 调度.文件 import read, require
from 调度.滚动运力 import Arc
from 调度.计费 import TYPES
from 调度.配置 import DEFAULT_DAYS


def service_calendar(routes, days):
    return {
        d: {key for key, r in routes.items() if r["班期"] in ("每日", "单日序" if d % 2 else "双日序")}
        for d in range(1, days + 1)
    }


def initial_streak(history):
    n = 0
    for duty in history:
        n = n + 1 if duty else 0
    return n


def load_inputs(data, days=DEFAULT_DAYS, *, as_of=None):
    """as_of 为决策日，指定后仅要求截至当日 18:00 已备妥的实绩。"""
    if not 7 <= days <= DEFAULT_DAYS:
        raise ValueError("回放天数须为 7 至 30")
    if as_of is not None:
        require(1 <= as_of < days, "决策日应在首日至倒数第二日之间")
    routes = {}
    for r in read(data, "01_线路班次.csv"):
        key = r["线路"], r["班次"]
        if key in routes or r["班期"] not in ("每日", "单日序", "双日序"):
            raise ValueError(f"重复模板或未知班期 {key}")
        dep, travel, dwell = (int(r[k]) for k in ("发车分钟", "直达驾驶分钟", "卸货分钟"))
        finish = dep + travel + dwell
        if not (
            int(r["备货完成分钟"]) <= dep
            and finish <= int(r["最晚卸毕分钟"])
            and finish + travel <= 1440
        ):
            raise ValueError(f"直达时窗不可行 {key}")
        require(r["车型"] in TYPES, f"未知车型 {key}")
        require(int(r["预排自有车"]) == 1, f"当前版本仅支持每班预排一辆自有车 {key}")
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
    calendar = service_calendar(routes, days)
    expected = {
        (d, *key)
        for d, keys in calendar.items()
        for key in keys
        if as_of is None or d < as_of or d == as_of and int(routes[key]["备货完成分钟"]) <= 18 * 60
    }
    groups = defaultdict(list)
    for row in actual:
        day, line, shift = int(row["日序"]), row["线路"], row["班次"]
        if as_of is not None:
            if day > as_of:
                continue
            if (
                day == as_of
                and (line, shift) in calendar[day]
                and int(routes[line, shift]["备货完成分钟"]) > 18 * 60
            ):
                continue
        if days < day <= DEFAULT_DAYS:
            continue
        key = day, line, shift
        if key not in expected or int(row["实际笼量"]) < 0:
            raise ValueError(f"需求重复、班期不符或负需求 {key}")
        expected.remove(key)
        r = routes[line, shift]
        groups[day, r["中心"], r["车型"]].append((row, r))
    if expected:
        raise ValueError(f"缺少有效班次需求 {min(expected)}")
    return routes, fleet, history, groups


def validate_tariff(data):
    params_dir = data if (data / "赛题一_成本与车型参数.csv").exists() else data.parent
    params = {
        (r["参数编码"], r["车型"]): Decimal(r["数值"])
        for r in read(params_dir, "赛题一_成本与车型参数.csv")
    }
    for kind, (k, rate, base) in TYPES.items():
        require(
            (
                params["capacity", kind],
                100 * params["rate_per_km", kind],
                100 * params["min_trip_cost", kind],
            )
            == (k, rate, base),
            "车型参数与计费函数不符",
        )
    for key, val in (
        ("outsourcing_multiplier", "1.5"),
        ("underload_threshold", "0.7"),
        ("underload_unit_cost", "8"),
        ("overflow_unit_cost", "10"),
    ):
        require(params[key, "通用"] == Decimal(val), f"{key} 与计费函数不符")
    transfer_rate = int(params["transfer_per_km", "通用"] * 100)
    return transfer_rate


def rollout_inputs(data, scenario, calendar, *, as_of=None):
    """as_of 指定后只读取到该日晚已发布的预测，网络和期初约束仍按完整规划期校验。"""
    if as_of is not None:
        require(1 <= as_of < len(calendar), "决策日应在首日至倒数第二日之间")
    transfer_rate = validate_tariff(data)
    arcs = []
    for r in read(data, "03_空车调拨.csv"):
        dep = int(r["调拨出发分钟"])
        a = Arc(r["调出中心"], r["调入中心"], int(r["空驶公里"]), dep, dep + int(r["空驶分钟"]))
        require(a.km > 0 and 0 <= dep < a.arrive <= int(r["最晚调入分钟"]) <= 1440, "调拨通道时效错误")
        arcs.append(a)
    require(len(set(arcs)) == len(arcs), "重复调拨通道")
    forecast = defaultdict(dict)
    for r in read(data, f"05_预测_{scenario}%.csv"):
        if as_of is not None and int(r["发布日序"]) > as_of:
            continue
        day, lead, issued = (int(r[k]) for k in ("目标日序", "提前天数", "发布日序"))
        if len(calendar) < day <= DEFAULT_DAYS:
            continue
        key, q = (r["线路"], r["班次"]), int(r["预测笼量"])
        batch = forecast[issued, day]
        require(
            lead in (1, 2)
            and issued == day - lead
            and q >= 0
            and key not in batch
            and key in calendar.get(day, set()),
            "预测键、发布日期或笼量错误",
        )
        batch[key] = q
    for day, keys in calendar.items():
        for lead in (1, 2):
            if as_of is not None and day - lead > as_of:
                continue
            require(forecast[day - lead, day].keys() == keys, f"日{day}提前{lead}天预测不全")
    locks = {1: {}, 2: {}}
    for r in read(data, "07_期初锁定班次.csv"):
        d, key = int(r["目标日序"]), (r["线路"], r["班次"])
        n = int(r["期初已承诺自有车数"])
        require(
            d in locks
            and key not in locks[d]
            and n == 1
            and r["锁定状态"] == ("增减均已锁定" if d == 1 else "仅减车已锁定"),
            "期初承诺不符",
        )
        locks[d][key] = n
    require(all(locks[d].keys() == calendar[d] for d in locks), "期初锁定班次缺失")
    return arcs, transfer_rate, forecast, locks
