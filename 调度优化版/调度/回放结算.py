"""对已选路线执行同一套发车、逐车审计和费用结算。"""

from 调度.执行审计 import audit_day
from 调度.文件 import write
from 调度.滚动运力 import Block
from 调度.联合配载 import execute_shift
from 调度.计费 import FEES, money


def settle_day(
    day, orders, intent, actual, routes, moves, arcs, cars, rate, logs, pool, *, tie_break=True
):
    services = {}
    tasks = []
    for sh, bookings in orders.items():
        for p, ids in zip(sh.paths, bookings):
            if ids:
                services[Block(p, sh.capacity, (), (), 0)] = ids
                logs["路线承诺"].append(
                    dict(
                        锁定日=day - 1,
                        目标日=day,
                        路线=p.name,
                        班次=p.shift,
                        趟数=len(ids),
                        依次线路="|".join(p.lines),
                        车辆="|".join(ids),
                    )
                )
        q = tuple(actual[p.name, p.shift] for p in sh.direct)
        tasks.append((sh, q, intent[day, sh], bookings))
    # 每个班次组只接收该时窗的笼量，回收顺序固定，保持原车趟编号。
    results = pool.map(lambda task: execute_shift(*task, tie_break=tie_break), tasks)
    trips = [trip for group in results for trip in group]
    return audit_day(day, routes, actual, services, moves, arcs, cars, trips, rate, logs)


def save_result(folder, logs, total, scenario, allow_moves):
    fees = (*FEES, "调拨费元")
    folder.mkdir(exist_ok=True, parents=True)
    for name, rows in logs.items():
        if rows:
            write(folder, name + ".csv", rows)
    if not logs.get("调拨承诺"):
        (folder / "调拨承诺.csv").write_text(
            "锁定日,目标日,车辆,调出,调入,出发分钟,抵达分钟,调拨公里\n", encoding="utf-8-sig"
        )
    summary = dict(
        预测误差档=scenario + "%",
        允许调拨=int(allow_moves),
        有效班次=total["有效班次"],
        清运笼量=total["实际笼量"],
        **{k: total[k] for k in ("自有直达趟", "串点趟", "外包趟", "调拨车次")},
        **{k: money(total[k]) for k in fees},
        总成本元=money(sum(total[f] for f in fees)),
        固定基准元=money(total["固定基准元"]),
        时效达成率=format(total["按时笼数"] / total["实际笼量"], ".2%") if total["实际笼量"] else "",
    )
    write(folder, "全期汇总.csv", [summary])
    return summary
