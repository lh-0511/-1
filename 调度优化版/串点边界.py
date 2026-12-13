"""按候选、班次、班期检查固定发车后串点相对直达的附加时长和额外延误边界。"""

import argparse
from itertools import accumulate
from pathlib import Path

from 调度.数据 import service_calendar
from 调度.文件 import read, require, write
from 调度.配置 import DATA, DEFAULT_DAYS, ROOT

DELAYS = (0, 5, 10, 15, 20, 25, 30, 31, 32, 33, 40, 45, 49, 50, 51, 60, 61, 65, 70, 73, 74)


def _evaluate(candidate, shift, routes, calendar):
    """从原始候选表逐条核查，保留停开、缺班和不符合时刻要求的记录。"""
    name = candidate["组合"]
    lines = candidate["依次线路"].split("|")
    keys = [(line, shift) for line in lines]
    days = sum(all(k in opening for k in keys) for opening in calendar.values())
    row = dict(
        组合=name,
        始发中心=candidate["始发中心"],
        车型=candidate["车型"],
        班次=shift,
        依次线路=candidate["依次线路"],
        站数=len(lines),
        共同开行天数=days,
        发车分钟="",
        最小备货余量分钟="",
        最大附加卸毕分钟="",
        最小卸毕余量分钟="",
        返场分钟="",
        返场余量分钟="",
        可再延误分钟="",
        限制环节="",
        基础可行=0,
        不可用原因="",
    )
    missing = [line for line, s in keys if (line, s) not in routes]
    if missing:
        row["不可用原因"] = "缺少同班直达记录 " + "|".join(missing)
        return row, []
    members = [routes[k] for k in keys]
    drive = list(map(int, candidate["各段驾驶分钟"].split("|")))
    offsets = list(map(int, candidate["各站卸毕距发车分钟"].split("|")))
    back = int(candidate["回到始发中心距发车分钟"])
    require(
        2 <= len(lines) <= 4 and len(lines) == len(set(lines)) == len(drive) == len(offsets),
        f"站序或段数异常 {name}",
    )
    calculated = list(accumulate(t + int(m["卸货分钟"]) for t, m in zip(drive, members, strict=True)))
    require(
        offsets == calculated and back == offsets[-1] + int(members[-1]["直达驾驶分钟"]),
        f"卸毕或返场偏移不符 {name} 班次 {shift}",
    )
    dep = int(members[0]["发车分钟"])
    problems, detail = [], []
    if not days:
        problems.append("无共同开行日")
    if any(m["中心"] != row["始发中心"] or m["车型"] != row["车型"] for m in members):
        problems.append("中心或车型不符")
    if any(int(m["发车分钟"]) != dep for m in members):
        problems.append("发车时刻不一致")
    for pos, (m, offset) in enumerate(zip(members, offsets, strict=True), 1):
        direct = int(m["发车分钟"]) + int(m["直达驾驶分钟"]) + int(m["卸货分钟"])
        finish = dep + offset
        latest = int(m["最晚卸毕分钟"])
        detail.append(
            dict(
                组合=name,
                班次=shift,
                站序=pos,
                线路=m["线路"],
                备货余量分钟=dep - int(m["备货完成分钟"]),
                直达卸毕分钟=direct,
                串点卸毕分钟=finish,
                附加卸毕分钟=finish - direct,
                最晚卸毕分钟=latest,
                卸毕余量分钟=latest - finish,
            )
        )
    ready = min(x["备货余量分钟"] for x in detail)
    balance = {x["线路"]: x["卸毕余量分钟"] for x in detail}
    returned = dep + back
    margin = min(min(balance.values()), 1440 - returned)
    if ready < 0:
        problems.append("发车前未备妥")
    if min(balance.values()) < 0:
        problems.append("卸毕超时")
    if returned > 1440:
        problems.append("返场跨日")
    limit = {**balance, "返场": 1440 - returned}
    row.update(
        发车分钟=dep,
        最小备货余量分钟=ready,
        最大附加卸毕分钟=max(x["附加卸毕分钟"] for x in detail),
        最小卸毕余量分钟=min(balance.values()),
        返场分钟=returned,
        返场余量分钟=1440 - returned,
        可再延误分钟="" if problems else margin,
        限制环节="|".join(k for k, v in limit.items() if v == margin),
        基础可行=int(not problems),
        不可用原因="|".join(problems),
    )
    return row, detail


def boundaries(data=DATA, days=DEFAULT_DAYS):
    """只读班次、班期及候选，不读取任何预测、实际货量和车趟结果。"""
    lines = read(data, "01_线路班次.csv")
    routes = {(r["线路"], r["班次"]): r for r in lines}
    candidates = read(data, "02_串点候选.csv")
    require(len(routes) == len(lines) and bool(lines), "班次表为空或有重复线路班次")
    require(
        len({c["组合"] for c in candidates}) == len(candidates) and bool(candidates),
        "缺少候选或组合编号重复",
    )
    calendar = service_calendar(routes, days)
    rows, stations = [], []
    for c in candidates:
        shifts = {s for line, s in routes if line in c["依次线路"].split("|")}
        for s in sorted(shifts or {""}):
            row, detail = _evaluate(c, s, routes, calendar)
            rows.append(row)
            stations.extend(detail)
    return rows, stations


def sensitivity(rows, delays=DELAYS):
    """两种独立试验，一种在原行程上增加耗时，另一种限制相对直达的附加时长。"""
    out = []
    eligible = [r for r in rows if r["基础可行"]]
    for delta in delays:
        require(delta >= 0, "时长必须非负")
        for label, selected in (
            ("统一额外延误", [r for r in eligible if r["可再延误分钟"] >= delta]),
            ("相对直达附加时长上限", [r for r in eligible if r["最大附加卸毕分钟"] <= delta]),
        ):
            out.append(
                dict(
                    试验=label,
                    时长分钟=delta,
                    可行组合数=len({r["组合"] for r in selected}),
                    可行组合班次数=len(selected),
                    全期可行开行次数=sum(r["共同开行天数"] for r in selected),
                    **{f"{n}站可行组合班次数": sum(r["站数"] == n for r in selected) for n in (2, 3, 4)},
                )
            )
    return out


def analyze(data, output, days=DEFAULT_DAYS):
    rows, stations = boundaries(data, days)
    series = sensitivity(rows)
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise FileExistsError(f"输出位置已占用 {output}，请指定空目录")
    output.mkdir(exist_ok=True, parents=True)
    write(output, "候选边界.csv", rows)
    if stations:
        write(output, "逐站时长.csv", stations)
    write(output, "时长敏感性.csv", series)
    valid = [r for r in rows if r["基础可行"]]
    report = [
        "# 串点时长边界",
        "",
        f"共 {len({r['组合'] for r in rows})} 个候选，展开为 {len(rows)} 个组合班次。"
        f"其中 {len(valid)} 个通过检查，{len(rows) - len(valid)} 个不可用。"
        f"按 {days} 天共同开行日展开，可行 {sum(r['共同开行天数'] for r in valid):,} 次。",
        "",
        "每条路线按成员线路班次号的并集展开。缺班、班期不相交或时窗不符的记录保留在 [候选边界](候选边界.csv) 中。"
        "组合数按路线编号去重，任一班可行即计入。组合班次按路线编号和班次号计数。"
        "全期开行次数按日序、路线编号和班次号计数，同一候选只在所有成员都开行的日期计入。"
        "它表示备选路线的可用机会，不能作为实际车趟数或可同时派车的数量。",
        "",
        "## 固定发车后的额外延误",
        "",
        "发车时各站货物均须备妥，且成员的发车时间一致。假定发车后整趟一次性增加耗时，"
        "每站卸毕和最终返场同步推迟相同分钟数。最大可再延误取各站最晚卸毕减计划卸毕、"
        "1440 减计划返场的最小值，等于边界仍可行。备货余量只检查能否准时发车。",
        "",
        "| 延误（分钟） | 可行组合 | 可行组合班次 | 全期可行开行次数 |",
        "|---:|---:|---:|---:|",
        *(
            f"| {r['时长分钟']} | {r['可行组合数']} | {r['可行组合班次数']} | {r['全期可行开行次数']:,} |"
            for r in series
            if r["试验"] == "统一额外延误"
        ),
        "",
        "## 相对直达的附加时长",
        "",
        "每站用串点计划卸毕减去该流向同班直达卸毕。直达卸毕等于直达发车加驾驶和卸货分钟。"
        "在基本时窗可行的前提下，所有站的附加时长都不超过给定上限才保留该组合班次。"
        "此试验与统一延误分别计算。[敏感性表](时长敏感性.csv) 同时列出这两组结果和各站数分组。",
        "",
        "时刻以当日零点为起点，时长与时刻均用分钟表示。分析只使用班次与候选两张输入表，未改变回放中的路线、货量或费用。",
    ]
    (output / "边界说明.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    return rows, series


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--输出", type=Path, default=ROOT / "串点边界结果")
    parser.add_argument("--数据", type=Path, default=DATA)
    parser.add_argument("--天数", type=int, choices=range(7, DEFAULT_DAYS + 1), default=DEFAULT_DAYS)
    args = parser.parse_args()
    try:
        rows, series = analyze(args.数据, args.输出, args.天数)
    except (FileExistsError, ValueError) as exc:
        parser.error(str(exc))
    print(
        f"已检查 {len(rows)} 个组合班次，基础可行 {series[0]['可行组合班次数']} 个，见 {args.输出 / '边界说明.md'}"
    )


if __name__ == "__main__":
    main()
