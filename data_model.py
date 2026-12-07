# -*- coding: utf-8 -*-
"""
赛题 1.2 —— 数据加载与内部统一格式
====================================
把官方 8 张原始 CSV 读入统一的内部数据表（dict），字段统一为英文键，
距离=公里、时间=当日 0:00 起的累计分钟、笼量=整数。

内部数据表（见 数据字典.md 的完整字段说明）：
  PARAM   : {(参数编码, 车型): float}            成本参数
  ROUTES  : {(线路, 班次): dict}                 线路班次（直达模板）
  PAIRS   : {组合: dict}                         串点候选
  MOVES   : {(调出中心, 调入中心): dict}          空车调拨
  ACTUAL  : {(日序, 线路, 班次): int}            实际需求笼量
  FORECAST: {误差档%: {(目标日序,线路,班次,提前天数): int}}  滚动预测
  FLEET   : {车辆: dict}                         车辆期初
  LOCKS   : {(日序, 线路, 班次): dict}            期初锁定班次

本模块只读数据、不参与求解，可被任意求解器复用。
"""

import csv
from collections import defaultdict
from pathlib import Path

BASE = Path(
    r"E:\课题与教材\顺丰杯比赛\顺丰杯赛道一至赛道五数据材料\赛道一"
    r"\赛道一-赛题1.2-干线集装网络动态加车与减车智能决策模型"
    r"\赛题1.2配套材料\30天滚动算例"
)
PARAM_PATH = BASE.parent / "赛题一_成本与车型参数.csv"

ERROR_LEVELS = [5, 10, 20]   # 三档预测误差


def _rows(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))



# 1. 成本参数

def load_param(path=PARAM_PATH):
    """返回 {(参数编码, 车型): float}。车型取 '30T'/'14T'/'通用'。"""
    p = {}
    for r in _rows(path):
        p[(r["参数编码"], r["车型"])] = float(r["数值"])
    return p


def base_fee(vehicle_type, km, param):
    """基础运费 c = max(保底价, 计费里程 × 公里费率)。"""
    return max(param["min_trip_cost", vehicle_type],
               km * param["rate_per_km", vehicle_type])



# 2. 线路班次（直达模板）

def load_routes(param):
    """返回 {(线路, 班次): dict}，并附带派生字段 capacity/fee。"""
    routes = {}
    for r in _rows(BASE / "01_线路班次.csv"):
        key = (r["线路"], int(r["班次"]))
        vtype = r["车型"]
        km = int(r["直达公里"])
        routes[key] = {
            "line": r["线路"],
            "center": r["中心"],
            "dest": r["目的地"],
            "type": vtype,
            "freq": r["班期"],              # 每日 / 单日序 / 双日序
            "shift": int(r["班次"]),
            "ready": int(r["备货完成分钟"]),
            "depart": int(r["发车分钟"]),
            "latest": int(r["最晚卸毕分钟"]),
            "km": km,
            "drive": int(r["直达驾驶分钟"]),
            "unload": int(r["卸货分钟"]),
            "ref": int(r["常态参考笼量"]),
            "pre": int(r["预排自有车"]),
            "out_cap": int(r["应急外包上限辆"]),
            "capacity": int(param["capacity", vtype]),
            "fee": base_fee(vtype, km, param),
        }
    return routes



# 3. 串点候选

def load_pairs(param):
    """返回 {组合: dict}。依次线路/各段公里/各站卸毕偏移用 '|' 分隔。"""
    pairs = {}
    for r in _rows(BASE / "02_串点候选.csv"):
        combo = r["组合"]
        vtype = r["车型"]
        pairs[combo] = {
            "combo": combo,
            "center": r["始发中心"],
            "type": vtype,
            "lines": r["依次线路"].split("|"),
            "leg_km": [int(x) for x in r["各段公里"].split("|")],
            "leg_drive": [int(x) for x in r["各段驾驶分钟"].split("|")],
            "offsets": [int(x) for x in r["各站卸毕距发车分钟"].split("|")],
            "km": int(r["计费公里"]),
            "return_offset": int(r["回到始发中心距发车分钟"]),
            "capacity": int(param["capacity", vtype]),
            "fee": base_fee(vtype, int(r["计费公里"]), param),
        }
    return pairs



# 4. 空车调拨

def load_moves():
    """返回 {(调出中心, 调入中心): dict}。"""
    moves = {}
    for r in _rows(BASE / "03_空车调拨.csv"):
        moves[(r["调出中心"], r["调入中心"])] = {
            "from": r["调出中心"],
            "to": r["调入中心"],
            "km": int(r["空驶公里"]),
            "min": int(r["空驶分钟"]),
            "depart": int(r["调拨出发分钟"]),
            "latest": int(r["最晚调入分钟"]),
        }
    return moves



# 5. 实际需求

def load_actual():
    """返回 {(日序, 线路, 班次): int 笼量}。"""
    actual = {}
    for r in _rows(BASE / "04_实际需求.csv"):
        key = (int(r["日序"]), r["线路"], int(r["班次"]))
        actual[key] = int(r["实际笼量"])
    return actual



# 6. 滚动预测（三档误差）

def load_forecast():
    """返回 {误差档%: {(目标日序,线路,班次,提前天数): int 笼量}}。"""
    forecast = {}
    for lv in ERROR_LEVELS:
        d = {}
        for r in _rows(BASE / f"05_预测_{lv:02d}%.csv"):
            key = (int(r["目标日序"]), r["线路"], int(r["班次"]), int(r["提前天数"]))
            d[key] = int(r["预测笼量"])
        forecast[lv] = d
    return forecast



# 7. 车辆期初

def load_fleet():
    """返回 {车辆: dict}，含连续出勤 streak（追溯日序 -5..0）。"""
    fleet = {}
    for r in _rows(BASE / "06_车辆期初.csv"):
        streak = 0
        for d in range(-5, 1):
            streak = streak + 1 if int(r[f"日序{d}出勤"]) else 0
        fleet[r["车辆"]] = {
            "vehicle": r["车辆"],
            "type": r["车型"],
            "center": r["第1天初中心"],
            "streak": streak,
        }
    return fleet


# ---------------------------------------------------------------------------
# 8. 期初锁定班次
# ---------------------------------------------------------------------------
def load_locks():
    """返回 {(日序, 线路, 班次): dict}。"""
    locks = {}
    for r in _rows(BASE / "07_期初锁定班次.csv"):
        key = (int(r["目标日序"]), r["线路"], int(r["班次"]))
        locks[key] = {
            "vehicles": int(r["期初已承诺自有车数"]),
            "status": r["锁定状态"],
        }
    return locks


# ---------------------------------------------------------------------------
# 汇总加载 + 校验
# ---------------------------------------------------------------------------
def load_all():
    """一次加载全部数据表，做关键数量校验，返回 dict 汇总。"""
    param = load_param()
    routes = load_routes(param)
    pairs = load_pairs(param)
    moves = load_moves()
    actual = load_actual()
    forecast = load_forecast()
    fleet = load_fleet()
    locks = load_locks()

    errs = []
    def check(cond, msg):
        if not cond:
            errs.append(msg)

    check(len(routes) == 200, f"线路班次模板应为200，实际{len(routes)}")
    check(len(pairs) == 110, f"串点候选应为110，实际{len(pairs)}")
    check(len(moves) == 20, f"调拨通道应为20，实际{len(moves)}")
    check(len(actual) == 5400, f"实际需求应为5400，实际{len(actual)}")
    check(len(fleet) == 280, f"车辆应为280，实际{len(fleet)}")
    check(len(locks) == 360, f"期初锁定应为360，实际{len(locks)}")
    for lv in ERROR_LEVELS:
        check(len(forecast[lv]) == 10800, f"预测{lv}%应为10800，实际{len(forecast[lv])}")
    # 车型容量自洽
    check(param["capacity", "30T"] == 120 and param["capacity", "14T"] == 60, "容量参数异常")
    # 车辆中心/车型分布
    check(len({r["center"] for r in routes.values()}) == 10, "中心数应为10")
    check(sum(1 for v in fleet.values() if v["type"] == "30T") == 190, "30T车数应为190")
    check(sum(1 for v in fleet.values() if v["type"] == "14T") == 90, "14T车数应为90")

    return {
        "param": param,
        "routes": routes,
        "pairs": pairs,
        "moves": moves,
        "actual": actual,
        "forecast": forecast,
        "fleet": fleet,
        "locks": locks,
        "errors": errs,
    }


# ---------------------------------------------------------------------------
# 派生辅助函数
# ---------------------------------------------------------------------------
def active(freq, day):
    """班期是否在 day 开行。"""
    return (freq == "每日"
            or (freq == "单日序" and day % 2 == 1)
            or (freq == "双日序" and day % 2 == 0))


def flows_on_day(day, routes):
    """当天开行的流向（线路,班次），即需要清运的货物单元。"""
    return [key for key, r in routes.items() if active(r["freq"], day)]


def combo_valid_on_day(day, shift, combo, pairs, routes):
    """串点 combo 在 (day, shift) 是否可开：所有成员线路该班次当天都开行。"""
    p = pairs[combo]
    return all(active(routes[(ln, shift)]["freq"], day) for ln in p["lines"])


def services_on_day(day, routes, pairs, param=None):
    """
    生成 day 当天可用的全部“服务”（直达 + 串点），供 MILP 使用。

    返回 list[dict]，每个服务字段：
      id, kind(直达/串点), center, type, capacity, fee, km,
      flows=[(线路,班次), ...]（直达为1个，串点为多个，按停靠顺序）
      dep/back=发车与返场分钟，stops=[{line,shift,off,ready,latest}, ...]
    """
    services = []
    # 直达：每个开行班次一个服务，只服务它自己
    for (line, shift), r in routes.items():
        if active(r["freq"], day):
            off = r["drive"] + r["unload"]
            services.append({
                "id": f"直达:{line}:{shift}",
                "kind": "直达",
                "center": r["center"],
                "type": r["type"],
                "capacity": r["capacity"],
                "fee": r["fee"],
                "km": r["km"],
                "flows": [(line, shift)],
                "dep": r["depart"],
                "back": r["depart"] + 2 * r["drive"] + r["unload"],
                "stops": [{"line": line, "shift": shift, "off": off,
                           "ready": r["ready"], "latest": r["latest"]}],
            })
    # 串点：每个候选在两个班次里，凡成员都开行则该班次可开
    for combo, p in pairs.items():
        for shift in (1, 2):
            if combo_valid_on_day(day, shift, combo, pairs, routes):
                first = routes[(p["lines"][0], shift)]
                services.append({
                    "id": f"串点:{combo}:{shift}",
                    "kind": "串点",
                    "center": p["center"],
                    "type": p["type"],
                    "capacity": p["capacity"],
                    "fee": p["fee"],
                    "km": p["km"],
                    "flows": [(ln, shift) for ln in p["lines"]],
                    "dep": first["depart"],
                    "back": first["depart"] + p["return_offset"],
                    "stops": [{"line": ln, "shift": shift, "off": off,
                               "ready": routes[(ln, shift)]["ready"],
                               "latest": routes[(ln, shift)]["latest"]}
                              for ln, off in zip(p["lines"], p["offsets"])],
                })
    return services


def available_vehicles_day1(fleet):
    """day=1 可用车数按 (中心,车型) 聚合；连续出勤已满6天的车不可用。"""
    avail = defaultdict(int)
    for v in fleet.values():
        if v["streak"] <= 5:
            avail[(v["center"], v["type"])] += 1
    return dict(avail)
