"""组织回放顺序。各日先锁车，再按时窗配载并记入历史。"""

import json
import platform
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
from time import perf_counter

import ortools

from 调度.串点配车 import templates
from 调度.回放结算 import save_result, settle_day
from 调度.复核 import verify
from 调度.指标 import dispatch_details, forecast_metrics, line_results
from 调度.数据 import initial_streak, load_inputs, rollout_inputs, service_calendar
from 调度.文件 import write
from 调度.滚动决策 import Dispatcher, Network, published_for
from 调度.计费 import TYPES, plan
from 调度.配置 import LEVELS, Policy, RunConfig
from 调度.预测情景 import update_history

__all__ = ["replay"]


def _record_day(day, demand, raw, routes, direct, snapshots, logs, daily):
    two, one = raw[day - 2, day], raw[day - 1, day]
    first, latest = snapshots[day - 2, day], snapshots[day - 1, day]
    for key, q in demand.items():
        r = routes[key]
        daily["固定基准元"] += plan(q, TYPES[r["车型"]][0], direct[key].fare, int(r["预排自有车"])).total
        for lead, snap, source in ((1, latest, one), (2, first, two)):
            logs["逐班预测"].append(
                dict(
                    目标日=day,
                    线路=key[0],
                    班次=key[1],
                    车型=r["车型"],
                    提前天数=lead,
                    发布预测=source[key],
                    模型预测=snap.point[key],
                    决策日=day - lead,
                    当期预测权重=round(snap.weights[key], 8),
                    最晚历史日=max(snap.days, default=""),
                    期初已锁定=int(day <= lead),
                    实际笼量=q,
                )
            )


def _run(data, level, policy, config):
    routes, initial, attendance, jobs = load_inputs(data, config.days)
    direct, combos = templates(data, routes)
    calendar = service_calendar(routes, config.days)
    arcs, rate, raw, locks = rollout_inputs(data, level, calendar)
    network = Network.build(routes, calendar, direct, combos, locks, arcs, rate, policy)
    cars = {v: (c, k, initial_streak(attendance[v])) for (c, k), vs in initial.items() for v in vs}
    actual = defaultdict(dict)
    for (d, _, _), group in jobs.items():
        for a, _ in group:
            actual[d][a["线路"], a["班次"]] = int(a["实际笼量"])
    logs = defaultdict(list)
    history, totals = [], Counter()
    plan_logs = defaultdict(list)
    dispatcher = Dispatcher(network, policy, config, plan_logs)
    with ThreadPoolExecutor(config.workers) as pool:
        for d in calendar:
            released = published_for(raw, d)
            orders, moves = dispatcher.plan(d, cars, released, history)
            demand = actual[d]
            daily = settle_day(
                d,
                orders,
                dispatcher.flags,
                demand,
                routes,
                moves,
                arcs,
                cars,
                rate,
                logs,
                pool,
                tie_break=config.tie_break,
            )
            _record_day(d, demand, released, routes, direct, dispatcher.snapshots, logs, daily)
            update_history(history, d, dispatcher.snapshots, raw, actual, routes, policy)
            totals.update(daily)
    if logs.keys() & plan_logs.keys():
        raise ValueError("前置计划与执行日志重名")
    logs.update(plan_logs)
    return routes, actual, logs, totals


def replay(data: Path, level: str, policy: Policy, output: Path, config: RunConfig = RunConfig()):
    """运行单档。写入新目录，完整校验通过后由命令行入口发布。"""
    if level not in LEVELS:
        raise ValueError(f"无效预测档 {level}")
    if output.exists() and any(output.iterdir()):
        raise FileExistsError(f"{output} 非空")
    start = perf_counter()
    routes, actual, logs, totals = _run(data, level, policy, config)
    summary = save_result(output, logs, totals, level, policy.moves)
    line_results(output, actual, routes)
    write(output, "预测误差.csv", forecast_metrics(logs["逐班预测"]))
    proof = verify(data, output, config.days)
    write(output, "独立复核.csv", [proof])
    dispatch_details(output, routes)
    own = [r for r in logs["车趟实绩"] if r["车辆"]]
    capacity = sum(TYPES[r["车型"]][0] for r in own)
    manifest = {
        "误差档": level,
        "运行配置": asdict(config),
        "策略": asdict(policy),
        "Python": platform.python_version(),
        "OR-Tools": ortools.__version__,
    }
    (output / "运行配置.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    elapsed = perf_counter() - start
    metrics = dict(
        自有起运装载率=round(sum(r["起运笼量"] for r in own) / capacity, 6) if capacity else "",
        回放及复核秒=round(elapsed, 3),
        五分钟内=int(elapsed <= 300),
    )
    write(output, "运行指标.csv", [metrics])
    return summary, metrics
