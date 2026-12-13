"""只用截至指定日晚 18:00 的预测和实绩，重建出勤并生成当晚两项决策。"""

import argparse
import json
from collections import defaultdict
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

from 调度.串点配车 import templates
from 调度.指标 import dispatch_plan
from 调度.数据 import initial_streak, load_inputs, rollout_inputs, service_calendar
from 调度.文件 import require, write
from 调度.滚动决策 import Dispatcher, Network, published_for
from 调度.配置 import DATA, LEVELS, POLICIES, RunConfig
from 调度.预测情景 import update_history


def _advance(cars, orders, moves, routes):
    """已锁自有车即使空发也算出勤，空车调拨和载货同日只算一次。"""
    booked = {}
    for sh, assignments in orders.items():
        for route, ids in zip(sh.paths, assignments, strict=True):
            for car in ids:
                require(car not in booked, f"重复锁车 {car}")
                booked[car] = route
    require(booked.keys() <= cars.keys() and moves.keys() <= cars.keys(), "出现未知车辆")
    for car, (origin, kind, streak) in cars.items():
        move, route = moves.get(car), booked.get(car)
        if move:
            require(move.origin == origin, f"调拨出发地不符 {car}")
        dest = move.dest if move else origin
        if route:
            template = routes[route.lines[0], route.shift]
            require(
                template["中心"] == dest
                and template["车型"] == kind
                and (not move or move.arrive <= route.dep),
                f"锁车发车地、车型或时间不符 {car}",
            )
        duty = streak + 1 if move or route else 0
        require(duty <= 6, f"车辆应轮休 {car}")
        cars[car] = dest, kind, duty


def _assignments(day, orders):
    for sh, groups in orders.items():
        for path, ids in zip(sh.paths, groups, strict=True):
            if ids:
                yield dict(
                    锁定日=day - 1,
                    目标日=day,
                    路线=path.name,
                    班次=path.shift,
                    趟数=len(ids),
                    依次线路="|".join(path.lines),
                    车辆="|".join(ids),
                )


def _forecasts(as_of, days, dispatch, batches, routes):
    for target in range(as_of + 1, min(days, as_of + 2) + 1):
        snap = dispatch.snapshots[as_of, target]
        for key, q in batches[as_of, target].items():
            yield dict(
                目标日=target,
                线路=key[0],
                班次=key[1],
                车型=routes[key]["车型"],
                提前天数=target - as_of,
                发布预测=q,
                模型预测=snap.point[key],
                决策日=as_of,
                当期预测权重=round(snap.weights[key], 8),
                最晚历史日=max(snap.days, default=""),
                期初已锁定=0,
            )


def _table(folder, name, rows, columns):
    if rows:
        write(folder, name + ".csv", rows)
    else:
        (folder / (name + ".csv")).write_text(columns + "\n", encoding="utf-8-sig")


def _save(folder, as_of, level, config, logs, routes, orders, moves, forecasts, method):
    """只导出当晚形成的决定。次日继承的提前两天承诺单独留档。"""

    def today(name):
        return [r for r in logs[name] if r["锁定日"] == as_of]

    prior = [r for r in logs["减班台账"] if r["目标日"] == as_of + 1]
    changes = today("减班台账")
    paths = list(_assignments(as_of + 1, orders))
    _table(folder, "路线承诺", paths, "锁定日,目标日,路线,班次,趟数,依次线路,车辆")
    if prior:
        # 沿用整月回放的线路报表函数。它需要次日已有减班承诺，而非今晚为后天生成的承诺。
        write(folder, "减班台账.csv", prior)
        dispatch_plan(folder, routes)
        (folder / "减班台账.csv").rename(folder / "次日既有减班承诺.csv")
    _table(folder, "减班台账", changes, "锁定日,目标日,中心,车型,班次,线路,承诺,期初")
    _table(
        folder, "调拨承诺", today("调拨承诺"), "锁定日,目标日,车辆,调出,调入,出发分钟,抵达分钟,调拨公里"
    )
    _table(
        folder,
        "班次锁车",
        today("班次锁车"),
        "锁定日,目标日,中心,车型,班次,占用辆数,共同需求情景数,锁车前同数改线,已锁趟数",
    )
    _table(
        folder,
        "逐班预测",
        forecasts,
        "目标日,线路,班次,车型,提前天数,发布预测,模型预测,决策日,当期预测权重,最晚历史日,期初已锁定",
    )
    if today("同价择优"):
        write(folder, "同价择优.csv", today("同价择优"))
    for name in ("求解质量", "情景审计"):
        write(folder, name + ".csv", [r for r in logs[name] if r["决策日"] == as_of])
    for name in ("调拨诊断", "减班比选", "串点比选"):
        rows = [r for r in logs.get(name, []) if r["决策日"] == as_of]
        if rows:
            write(folder, name + ".csv", rows)
    summary = dict(
        决策日=as_of,
        截止时刻="18:00",
        误差档=level,
        方案=method,
        运行配置=asdict(config),
        锁车目标日=as_of + 1,
        次日有效班次=len(prior),
        次日锁车趟=sum(r["趟数"] for r in paths),
        次日调拨=len(moves),
        减班目标日=as_of + 2 if as_of + 2 <= config.days else None,
        后天登记班次=len(changes),
        后天减车班次=sum(r["承诺"] != "保留直达" for r in changes),
        预估班次=len(forecasts),
    )
    (folder / "决策摘要.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return summary


def decide(data, level, as_of, output, config=RunConfig(), *, method="完整模型"):
    """从期初按正式调度器重演，适用于此前逐日执行同一模型、配置和期初状态的算例。"""
    data, output = Path(data), Path(output)
    require(level in LEVELS, "未知误差档")
    require(1 <= as_of < config.days, "决策日应在首日至倒数第二日之间")
    if output.exists():
        raise FileExistsError(f"{output} 已存在，请指定新目录")
    policy = POLICIES[method]
    routes, initial, attendance, jobs = load_inputs(data, config.days, as_of=as_of)
    calendar = service_calendar(routes, config.days)
    direct, combos = templates(data, routes)
    arcs, rate, batches, locks = rollout_inputs(data, level, calendar, as_of=as_of)
    net = Network.build(routes, calendar, direct, combos, locks, arcs, rate, policy)
    cars = {
        v: (c, k, initial_streak(attendance[v]))
        for (c, k), vehicles in initial.items()
        for v in vehicles
    }
    actual = defaultdict(dict)
    for (d, _, _), group in jobs.items():
        for r, _ in group:
            actual[d][r["线路"], r["班次"]] = int(r["实际笼量"])
    logs = defaultdict(list)
    dispatch = Dispatcher(net, policy, config, logs)
    history = []
    for day in range(1, as_of + 1):
        orders, moves = dispatch.plan(day, cars, published_for(batches, day), history)
        _advance(cars, orders, moves, routes)
        update_history(history, day, dispatch.snapshots, batches, actual, routes, policy)
    orders, moves = dispatch.plan(as_of + 1, cars, published_for(batches, as_of + 1), history)
    _advance(cars.copy(), orders, moves, routes)
    forecasts = list(_forecasts(as_of, config.days, dispatch, batches, routes))
    output.parent.mkdir(exist_ok=True, parents=True)
    with TemporaryDirectory(dir=output.parent, prefix=".日晚决策-") as tmp:
        folder = Path(tmp) / "结果"
        folder.mkdir()
        summary = _save(folder, as_of, level, config, logs, routes, orders, moves, forecasts, method)
        folder.rename(output)
    return summary


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--决策日", type=int, required=True, help="首日到倒数第二日，输入可截断到当晚 18:00")
    p.add_argument("--误差", choices=LEVELS, required=True)
    p.add_argument("--方案", choices=POLICIES, default="完整模型")
    p.add_argument("--天数", type=int, default=RunConfig.days, help="整个规划期长度，默认 30 天")
    p.add_argument("--展望天数", type=int, default=RunConfig.window)
    p.add_argument("--数据", type=Path, default=DATA)
    p.add_argument("--输出", type=Path, required=True, help="新的决策结果目录")
    args = p.parse_args()
    try:
        summary = decide(
            args.数据, args.误差, args.决策日, args.输出, RunConfig(days=args.天数, window=args.展望天数),
            method=args.方案,
        )
    except (ValueError, FileExistsError, FileNotFoundError) as exc:
        p.error(str(exc))
    print(
        f"第{args.决策日}日晚已锁定次日 {summary['次日锁车趟']} 趟自有车，调拨 {summary['次日调拨']} 辆。"
    )
    if summary["减班目标日"] is not None:
        print(
            f"已登记第{summary['减班目标日']}日 {summary['后天登记班次']} 个班次，减车 {summary['后天减车班次']} 班。"
        )
    print(f"见 {args.输出}")


if __name__ == "__main__":
    main()
