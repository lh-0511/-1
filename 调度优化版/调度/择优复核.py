"""对完整模型的改线逐情景复算。读原始预测及承诺，用独立的整数规划复核流模型报价。"""

import json
from collections import defaultdict

from 调度.串点配车 import templates
from 调度.交叠估价 import pack_cost
from 调度.同价择优 import stress_demand
from 调度.复核 import result_days
from 调度.数据 import load_inputs, rollout_inputs, service_calendar
from 调度.文件 import read, require
from 调度.滚动决策 import Network, published_for
from 调度.班次决策 import fixed_fee, group_tree
from 调度.计费 import money
from 调度.配置 import Policy
from 调度.预测情景 import scenario_tree, update_history

__all__ = ["recheck"]


def _counts(sh, text):
    counts = dict(field.rsplit("=", 1) for field in text.split("|") if field)
    require(set(counts) <= {p.name for p in sh.paths}, "记录中有不可用路径")
    return tuple(int(counts.get(p.name, 0)) for p in sh.paths)


def recheck(data, level, folder):
    """从首日按时间顺序重建已发布的情景。实际需求仅用于事后检查和次日历史。"""
    days = result_days(folder)
    config = json.loads((folder / "运行配置.json").read_text(encoding="utf-8"))
    policy = Policy(**config["策略"])
    routes, _, _, jobs = load_inputs(data, days)
    direct, combos = templates(data, routes)
    calendar = service_calendar(routes, days)
    arcs, rate, raw, locks = rollout_inputs(data, level, calendar)
    net = Network.build(routes, calendar, direct, combos, locks, arcs, rate, policy)
    actual = defaultdict(dict)
    for (d, _, _), group in jobs.items():
        for a, _ in group:
            actual[d][a["线路"], a["班次"]] = int(a["实际笼量"])
    tags = {(int(r["目标日"]), r["线路"], r["班次"]): r["承诺"] for r in read(folder, "减班台账.csv")}
    records = read(folder, "同价择优.csv") if (folder / "同价择优.csv").is_file() else []
    logs = {(int(r["目标日"]), r["中心"], r["车型"], r["班次"]): r for r in records}
    history = []
    snapshots = {}
    rows = read(folder, "逐班预测.csv")
    preds = {(int(r["目标日"]), int(r["提前天数"]), r["线路"], r["班次"]): r for r in rows}
    require(len(rows) == len(preds), "预测快照有重复记录")
    checked = exceed = compared = 0
    delta = up = down = 0
    for d in calendar:
        released = published_for(raw, d)
        if d == 1:
            snapshots[-1, 1] = scenario_tree(-1, 1, released, [], policy)
        for target in (d, d + 1):
            if target in calendar:
                snapshots[d - 1, target] = scenario_tree(d - 1, target, released, history, policy)
        tree = snapshots[d - 1, d].tree
        for lead in (1, 2):
            snap = snapshots[d - lead, d]
            require(snap.point.keys() == calendar[d], "预测快照开行集合异常")
            for (line, shift), q in snap.point.items():
                row = preds.pop((d, lead, line, shift), None)
                require(
                    row is not None
                    and int(row["模型预测"]) == q
                    and int(row["决策日"]) == d - lead
                    and row["最晚历史日"] == str(max(snap.days, default=""))
                    and float(row["当期预测权重"]) == round(snap.weights[line, shift], 8)
                    and int(row["发布预测"]) == raw[d - lead, d][line, shift]
                    and int(row["实际笼量"]) == actual[d][line, shift],
                    f"预测快照复核不符 {d} {line} {shift}",
                )
        for (c, kind), shifts in net.layouts[d].items():
            for sh in shifts:
                k = d, c, kind, sh.direct[0].shift
                if k not in logs:
                    continue
                r = logs.pop(k)
                leaves = group_tree(sh, tree)[0][1]
                ceiling = stress_demand(
                    sh,
                    d,
                    released,
                    leaves,
                    latest_only=policy.mode == "raw",
                    reserve=snapshots[d - 1, d].reserve,
                )
                label = "|".join(f"{p.name}={q}" for p, q in zip(sh.direct, ceiling, strict=True))
                require(label == r["压力笼量"], f"压力货量复核不符 {k}")
                compared += len(ceiling)
                exceed += sum(
                    actual[d][p.name, p.shift] > q for p, q in zip(sh.direct, ceiling, strict=True)
                )
                if r["同价改线"] != "1":
                    continue
                flags = tuple(tags[d, p.name, p.shift] for p in sh.direct)
                require("|".join(str(w) for w, _ in leaves) == r["情景权数"], f"权数复核不符 {k}")
                before, after = (_counts(sh, r[name]) for name in ("择优前", "择优后"))
                # 事后在同一实际量上重算两份锁车方案，不把这一步的价格交还给决策器。
                realized = tuple(actual[d][p.name, p.shift] for p in sh.direct)
                old, new = (pack_cost(sh, flags, book, realized) for book in (before, after))
                require(old is not None and new is not None, f"同价改线的事后配载不可比 {k}")
                delta += new - old
                up += new > old
                down += new < old
                for (_, demand), fee in zip(leaves, r["原各情景费用分"].split("|"), strict=True):
                    a = fixed_fee(sh, flags, before, demand)
                    b = fixed_fee(sh, flags, after, demand)
                    require(a == b == int(fee), f"独立整数规划复核不同价 {k}")
                    checked += 1
        update_history(history, d, snapshots, raw, actual, routes, policy)
    require(not preds, "多余的预测记录")
    require(not logs, "未匹配的择优记录")
    return dict(
        复算预测快照=len(rows),
        整数规划复算改线情景=checked,
        压力核对班次=compared,
        实际超压力班次=exceed,
        改线后实际涨价组=up,
        改线后实际降价组=down,
        改线后实际费用变化元=money(delta),
    )
