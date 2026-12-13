"""在相同信息下比较原版、联合求解及禁调对照。只在全部回放完成后读取结算。"""

import argparse
import json
import subprocess
import sys
from collections import Counter
from dataclasses import asdict
from decimal import Decimal
from pathlib import Path

from 补充核验 import cutoff
from 调度.复核 import verify
from 调度.文件 import read, require, write
from 调度.汇总 import collect
from 调度.计费 import FEES, TYPES, ceildiv
from 调度.配置 import DATA, LEVELS, POLICIES, ROOT

# 原始预测组逐行沿用比赛发布值。其余两组和原来的完整模型使用相同预测与情景。
PAIRS = {"联合优化": "完整模型", "原始预测优化": "原始预测", "仅直达优化": "仅直达"}


def _check_inputs(old, new, closed, name, level):
    ref = read(old, "逐班预测.csv")
    require(len(ref) == 10800, f"原结果并非完整双提前期 {old}")
    if name == "原始预测优化":
        require(all(r["发布预测"] == r["模型预测"] for r in ref), "原始预测被改动")
    for folder, policy in ((new, name), (closed, name + "禁调")):
        config = json.loads((folder / "运行配置.json").read_text(encoding="utf8"))
        require(config["策略"] == asdict(POLICIES[policy]) and config["误差档"] == level, "策略或档位不符")
        require(read(folder, "逐班预测.csv") == ref, f"与原版预测或实绩不同 {folder}")
        require(read(folder, "情景审计.csv") == read(old, "情景审计.csv"), f"情景口径变化 {folder}")
    require(not read(closed, "调拨承诺.csv"), "禁调对照发生调拨")
    return len(ref)


def _check_transfers(folder):
    rows = read(folder, "调拨诊断.csv")
    expected = Counter(
        (str(day), k, a["调出中心"], a["调入中心"])
        for day in range(2, 31)
        for k in TYPES
        for a in read(DATA, "03_空车调拨.csv")
    )
    seen, counts = Counter(), Counter()
    gains = []
    vehicles = {r["车辆"]: r["车型"] for r in read(DATA, "06_车辆期初.csv")}
    trips = Counter(
        (r["目标日"], vehicles[r["车辆"]], r["调出"], r["调入"])
        for r in read(folder, "调拨承诺.csv")
    )
    for r in rows:
        key = (r["目标日"], r["车型"], r["调出"], r["调入"])
        seen[key] += 1
        counts[key] += int(r["实际调拨辆"])
        if r["单车当日净收益元"]:
            net = Decimal(r["调入多一车节省元"]) - Decimal(r["调出少一车损失元"]) - Decimal(r["调拨费元"])
            require(net == Decimal(r["单车当日净收益元"]), "单车调拨边际收益算术不符")
            gains.append(net)
    require(expected == seen and trips == counts, f"通道覆盖或车次与承诺不符 {folder}")
    return len(rows), max(gains, default="")


def _peak_floor(folder):
    """事后按中心和时窗计整车下界。调拨不能把不同中心、不同班次的笼放进同一车。"""
    fleet = Counter(r["车型"] for r in read(DATA, "06_车辆期初.csv"))
    centers = {(r["线路"], r["班次"]): r["中心"] for r in read(DATA, "01_线路班次.csv")}
    groups = Counter()
    for r in read(folder, "逐班接运.csv"):
        center = centers[r["线路"], r["班次"]]
        groups[int(r["日序"]), r["车型"], center, r["班次"]] += int(r["实际笼量"])
    demand, needed, own, hired, excess = (Counter() for _ in range(5))
    for (d, k, _, _), qty in groups.items():
        demand[d, k] += qty
        needed[d, k] += ceildiv(qty, TYPES[k][0])
    for r in read(folder, "车趟实绩.csv"):
        key = int(r["日序"]), r["车型"]
        if r["方式"] == "外包":
            hired[key] += 1
            excess[key] += int(r["起运笼量"])
        else:
            own[key] += 1
    for (d, k), qty in sorted(demand.items()):
        if qty <= fleet[k] * TYPES[k][0]:
            continue
        yield dict(
            档=folder.name[:-1], 日序=d, 车型=k, 实际笼量=qty, 全网车辆=fleet[k],
            实发自有车=own[d, k], 全网最大自有笼位=fleet[k] * TYPES[k][0],
            外包笼数下界=qty - fleet[k] * TYPES[k][0], 实际外包笼数=excess[d, k],
            外包趟数下界=needed[d, k] - fleet[k], 实际外包趟数=hired[d, k],
        )


def compare(root, original):
    folders = [root / (m + tail) / (l + "档") for m in PAIRS for tail in ("", "禁调") for l in LEVELS]
    require(all((f / "独立复核.csv").exists() for f in folders), "缺少完整的六个方案三档结果")
    results = {(r["方案"], r["档"]): r for r in collect(root, DATA, folders=folders)}
    costs, transfers, peaks = [], [], []
    for name, prior in PAIRS.items():
        for level in LEVELS:
            old, new, closed = (
                path / (level + "档") for path in (original / prior, root / name, root / (name + "禁调"))
            )
            rows = _check_inputs(old, new, closed, name, level)
            checked, best = _check_transfers(new)
            ref = Decimal(verify(DATA, old)["复算总成本元"])
            data = results[name, level]
            active, disabled = data["总成本元"], results[name + "禁调", level]["总成本元"]
            fees = read(old, "全期汇总.csv")[0]
            changes = {k + "节省": Decimal(fees[k]) - Decimal(data[k]) for k in (*FEES, "调拨费元")}
            require(sum(changes.values()) == ref - active, "五项费用差额不符")
            costs.append(dict(
                新方案=name, 原方案=prior, 误差档=level + "%", 原成本元=ref, 新成本元=active,
                较原节省元=ref - active, 较原节省百分数=round(100 * (ref - active) / ref, 4),
                较固定节省百分数=data["较固定节省百分数"], 相同预测记录=rows, **changes,
            ))
            transfers.append(dict(
                方案=name, 误差档=level + "%", 允许调拨元=active, 禁止调拨元=disabled,
                开放调拨净节省元=disabled - active, 调拨车次=data["调拨车次"], 调拨费元=data["调拨费元"],
                逐通道核验行数=checked, 单车当日最高净收益元=best,
            ))
            if name == "联合优化":
                peaks.extend(_peak_floor(new))
    write(root, "同需求算法对照.csv", costs)
    write(root, "调拨开关对照.csv", transfers)
    write(root, "高峰外包下界.csv", peaks)
    if not all(r["五分钟内"] == "1" for r in results.values()):
        raise SystemExit("存在单次超过五分钟的回放，请核对三档成本对照。")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--输出", required=True, type=Path)
    parser.add_argument("--原结果", type=Path, default=ROOT / "滚动验证")
    parser.add_argument("--仅汇总", action="store_true")
    args = parser.parse_args()
    root = args.输出.resolve()
    if root.is_relative_to(DATA.resolve()) or root.is_relative_to(args.原结果.resolve()):
        parser.error("请使用数据与原结果目录以外的位置")
    if not args.仅汇总:
        if root.exists() and (not root.is_dir() or any(root.iterdir())):
            parser.error("请选择空目录或使用 --仅汇总")
        for name in PAIRS:
            for method in (name, name + "禁调"):
                subprocess.run(
                    [sys.executable, str(ROOT / "运行新版.py"), "--方案", method, "--输出", str(root)],
                    check=True,
                )
        cutoff(root, root, as_of=9, method="联合优化")
    compare(root, args.原结果)
    print(f"已完成同需求对照和逐通道核验，见 {root}")


if __name__ == "__main__":
    main()
