"""独立运行四种调度策略、三档预测误差，事后汇总十二组实绩与下界。"""

import argparse
import json
import subprocess
import sys
from dataclasses import asdict
from decimal import Decimal
from pathlib import Path

from 串点边界 import analyze
from 基础示例 import generate
from 调度.成本下界 import lower_bound
from 调度.指标 import forecast_metrics
from 调度.数据 import load_inputs, rollout_inputs, service_calendar
from 调度.文件 import read, require, write
from 调度.汇总 import collect
from 调度.计费 import FEES, money
from 调度.配置 import DATA, DEFAULT_DAYS, LEVELS, POLICIES, ROOT

MODELS = ("完整模型", "仅直达", "原始预测", "仅预测流")


def _expected_forecasts(level):
    """仅用于事后核对。按日、线路、时窗和提前期还原官方发布值与实绩。"""
    routes, _, _, groups = load_inputs(DATA, DEFAULT_DAYS)
    calendar = service_calendar(routes, DEFAULT_DAYS)
    _, _, raw, _ = rollout_inputs(DATA, level, calendar)
    actual = {
        (day, a["线路"], a["班次"]): (kind, int(a["实际笼量"]))
        for (day, _, kind), group in groups.items()
        for a, _ in group
    }
    shape = len({line for _, line, _ in actual}), len(actual), sum(q for _, q in actual.values())
    require(shape == (100, 5400, 451230), f"正式算例线路数、班次数或总笼量不符 {shape}")
    return {
        (d, line, s, lead): (kind, raw[d - lead, d][line, s], qty)
        for (d, line, s), (kind, qty) in actual.items()
        for lead in (1, 2)
    }


def _validate_forecasts(rows, expected, model):
    """核验所有样本，包括原始预测组两版发布值均不允许调整。"""
    predictions = {}
    normalized = []
    for r in rows:
        day, lead = int(r["目标日"]), int(r["提前天数"])
        key = day, r["线路"], r["班次"], lead
        require(int(r["决策日"]) == day - lead, f"{model} 预测时点不符 {key}")
        if r["最晚历史日"]:
            require(1 <= int(r["最晚历史日"]) <= day - lead, f"{model} 预测使用未来历史 {key}")
        raw, actual, guess = int(r["发布预测"]), int(r["实际笼量"]), int(r["模型预测"])
        require(key not in predictions, f"{model} 预测样本重复 {key}")
        require(expected.get(key) == (r["车型"], raw, actual), f"{model} 发布值或实绩与输入不符 {key}")
        require(guess >= 0, f"{model} 预测笼量不能为负 {key}")
        if model == "原始预测":
            require(guess == raw, f"原始预测组改动了提前 {lead} 天的发布值 {key}")
            require(not r["最晚历史日"], f"原始预测不应使用历史 {key}")
        predictions[key] = guess
        normalized.append(
            {
                **r,
                "目标日": day,
                "提前天数": lead,
                "发布预测": raw,
                "实际笼量": actual,
                "模型预测": guess,
            }
        )
    require(predictions.keys() == expected.keys(), f"{model} 缺少预测样本")
    return predictions, forecast_metrics(normalized)


def _check_history(rows, model):
    mode = POLICIES[model].mode
    for r in rows:
        target, issued = int(r["目标日"]), int(r["决策日"])
        require(
            mode == r["预测方式"] and int(r["提前天数"]) == target - issued,
            f"{model} 预测方式或提前期不符",
        )
        expected = "|".join(str(i) for i in range(target - 2, issued + 1))
        require(r["当晚可用发布日"] == expected, f"{model} 已发布预测范围错误")
        require(int(r["常态参考用于本目标日"]) == 0, f"{model} 近两日不得使用常态参考量")
        if mode != "rolling":
            require(int(r["历史实绩样本数"]) == 0, f"{model} 不得使用历史实绩")
        if model == "原始预测":
            require(
                int(r["更新分支数"]) == 1 and r["每分支需求数"] == "1",
                "原始预测组中存在额外更新或需求情景",
            )


def _check_level(root, level):
    expected = _expected_forecasts(level)
    reference_config = main_predictions = None
    metrics = []
    for model in MODELS:
        folder = root / model / (level + "档")
        manifest = json.loads((folder / "运行配置.json").read_text(encoding="utf-8-sig"))
        config = manifest["运行配置"]
        require(
            config["days"] == DEFAULT_DAYS and manifest["误差档"] == level,
            f"预测档或回放天数不符 {folder}",
        )
        # 原版存档没有新增的求解策略开关。
        require({"enhanced": False, **manifest["策略"]} == asdict(POLICIES[model]), f"策略不符 {folder}")
        if reference_config is None:
            reference_config = config
        require(reference_config == config, f"同档策略运行配置不一致 {folder}")
        guesses, measurements = _validate_forecasts(read(folder, "逐班预测.csv"), expected, model)
        if model == "完整模型":
            main_predictions = guesses
        elif model == "仅直达":
            require(guesses == main_predictions, f"仅直达和完整模型的预测不同 {level}")
        _check_history(read(folder, "情景审计.csv"), model)
        saved = read(folder, "预测误差.csv")
        require(
            saved == [{k: str(v) for k, v in row.items()} for row in measurements],
            f"预测误差复算不符 {folder}",
        )
        metrics.extend(dict(误差档=level + "%", 方案=model, **row) for row in measurements)
    return metrics


def _compare_level(level, cases, bound):
    active, direct, raw, stream = (cases[model, level] for model in MODELS)
    require(not int(direct["串点趟"]), "仅直达结果出现串点车")
    cost, independent, published, forecast_only = (r["总成本元"] for r in (active, direct, raw, stream))
    require(0 < bound <= min(cost, independent, published, forecast_only), "事后成本下界异常")
    return dict(
        误差档=level + "%",
        固定基准元=active["固定基准元"],
        原始预测元=published,
        仅预测流元=forecast_only,
        独立加减车元=independent,
        完整模型元=cost,
        较固定节省元=active["较固定节省元"],
        较固定节省百分数=active["较固定节省百分数"],
        较原始预测节省元=published - cost,
        较原始预测节省百分数=round(100 * (published - cost) / published, 3),
        较仅预测流节省元=forecast_only - cost,
        较仅预测流节省百分数=round(100 * (forecast_only - cost) / forecast_only, 3),
        较仅直达节省元=independent - cost,
        较仅直达节省百分数=round(100 * (independent - cost) / independent, 3),
        全期事后下界元=bound,
        较下界高百分数=round(100 * (cost - bound) / bound, 4),
        时效达成率=active["时效达成率"],
        自有起运装载率=active["自有起运装载率"],
        完整模型耗时秒=active["回放及复核秒"],
        独立加减车耗时秒=direct["回放及复核秒"],
        原始预测耗时秒=raw["回放及复核秒"],
        仅预测流耗时秒=stream["回放及复核秒"],
        四案均在五分钟内=int(all(int(r["五分钟内"]) for r in (direct, active, raw, stream))),
        达到下界窗口数=active["达到下界窗口数"],
        窗口总数=active["窗口总数"],
        串点趟=active["串点趟"],
        串点零卸站次=active["串点零卸站次"],
        串点一笼站次=active["串点一笼站次"],
    )


def _report(root, summary, cases, base, bound, accuracy):
    report = [
        "# 顺丰杯赛题 1.2　纯滚动调度验证",
        "",
        f"固定班次成本为 {Decimal(base['总成本元']):,.2f} 元，自有车起运装载率为 {float(base['自有起运装载率']):.2%}。每个方案从期初独立回放 {base['回放天数']} 天，覆盖 {int(base['有效班次']):,} 个有效班次和 {int(base['清运笼量']):,} 笼。",
        "",
        "完整模型利用已发布预测及决策前已揭示的历史笼量。仅预测流保留两版预测的滚动更新，估计需求时排除历史实绩。仅直达沿用完整模型的预测，关闭串点。原始预测保留串点，减班取提前两天发布值，前一晚锁车直接取提前一天发布值，无额外需求情景。四种策略分别重新排班，差额包含调拨和外包的变化。",
        "",
        "常态参考量仅供超过两个提前期的远期车队排班使用。误差档只确定输入文件。各档分别从期初滚动更新，费用按实际履约结果结算。",
        "",
        "## 实际结算",
        "",
        "| 误差档 | 原始预测（元） | 仅预测流（元） | 仅直达（元） | 完整模型（元） | 较原始预测节省（元） | 较仅预测流节省（元） | 较仅直达节省 | 较固定节省 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in summary:
        report.append(
            f"| {r['误差档']} | {r['原始预测元']:,.2f} | {r['仅预测流元']:,.2f} | {r['独立加减车元']:,.2f} | {r['完整模型元']:,.2f} | {r['较原始预测节省元']:+,.2f} | {r['较仅预测流节省元']:+,.2f} | {r['较仅直达节省百分数']:.3f}% | {r['较固定节省百分数']:.3f}% |"
        )
    report.extend(
        [
            "",
            "节省额为对照成本减去完整模型成本。负值表示完整模型在该档费用更高。同一份实际需求分别搭配三档独立发布预测，各档费用不能叠加。",
            "",
            "## 预测指标",
            "",
            "| 误差档 | 提前天数 | 发布值线路日 MAPE | 仅预测流线路日 MAPE | 完整模型线路日 MAPE | 发布值班次 MAPE | 仅预测流班次 MAPE | 完整模型班次 MAPE | 有效线路日 | 有效班次 |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    metrics = {(r["误差档"], r["提前天数"], r["口径"], r["方案"]): r for r in accuracy}
    for r in summary:
        level = r["误差档"]
        for lead in (2, 1):
            original, adjusted = (
                metrics[level, lead, name, "完整模型"] for name in ("发布预测", "模型预测")
            )
            stream = metrics[level, lead, "模型预测", "仅预测流"]
            report.append(
                f"| {level} | {lead} | {original['线路日MAPE百分数']:.3f}% | {stream['线路日MAPE百分数']:.3f}% | {adjusted['线路日MAPE百分数']:.3f}% | {original['班次MAPE百分数']:.3f}% | {stream['班次MAPE百分数']:.3f}% | {adjusted['班次MAPE百分数']:.3f}% | {original['线路日MAPE有效样本数']:,} | {original['班次MAPE有效样本数']:,} |"
            )
    report.extend(
        [
            "",
            "同一误差档、同一提前期内，先按线路与运行日分别求预测和实际总量，再平均实际总量大于零时的绝对百分比误差。班次级误差另按实际笼量大于零的班次计算。期初锁定的班次计入预测统计，锁定限制仍然有效。各方案的发布值和实绩已逐项核对输入文件。",
            "",
            "## 履约和求解质量",
            "",
            "| 误差档 | 方案 | 时效达成率 | 自有起运装载率 | 耗时（秒） | 五分钟内 | 达到下界的车队窗口 | 最大窗口差额（元） | 高于全月下界 |",
            "|---|---|---:|---:|---:|---|---:|---:|---:|",
        ]
    )
    for r in cases.values():
        load = format(float(r["自有起运装载率"]), ".2%") if r["自有起运装载率"] else "无自有趟"
        ok = "是" if int(r["五分钟内"]) else "否"
        report.append(
            f"| {r['档']}% | {r['方案']} | {r['时效达成率']} | {load} | {r['回放及复核秒']} | {ok} | {r['达到下界窗口数']}/{r['窗口总数']} | {r['最大窗口差额元']:,.2f} | {100 * (r['总成本元'] - bound) / bound:.4f}% |"
        )
    report.extend(
        [
            "",
            f"统一的事后松弛下界为 {bound:,.2f} 元。全部回放结束后才用真实需求计算，保留期初锁定、每日同车型全网总车数和逐线外包上限，放宽后续提前期、轮休及车辆位置，允许免费调拨和可行串点。相对差距按（方案成本 − 下界）÷ 下界计算。该下界不参与滚动决策，不能视为可执行方案。",
            "",
            "车队窗口差额为给定候选报价下的窗口预计费用与其求解下界之差。窗口间有重叠，不能把差额相加推算全月最优值。每次耗时含排班、配载、落盘和独立复核。横向汇总、事后下界及教学示例单独执行。",
            "",
            "## 核对文件",
            "",
            "- [五项成本](五项费用.csv)、[正式对照](正式实验对照.csv)、[逐案指标](三档成本对照.csv)、[预测误差与样本](预测误差对照.csv)。",
            "- [教学算例](基础示例/基础示例对照.csv) 与 [串点时效边界](串点边界/边界说明.md)。",
            "- 线路发运计划按承诺和模板生成，串点共享到访不能跨行合计为车趟数。以下为完整模型的逐档记录。",
        ]
    )
    for level in LEVELS:
        path = f"完整模型/{level}档"
        report.append(
            f"- {int(level)}% 档的 [发运计划]({path}/线路发运计划.csv)、[逐段载笼]({path}/逐段载笼.csv)、[逐趟实绩]({path}/车趟实绩.csv)、[复核记录]({path}/独立复核.csv)。"
        )
    (root / "实验报告.md").write_text("\n".join(report) + "\n", encoding="utf8")


def compare(root):
    accuracy = [row for level in LEVELS for row in _check_level(root, level)]
    folders = [root / model / (level + "档") for level in LEVELS for model in MODELS]
    cases = {(r["方案"], r["档"]): r for r in collect(root, DATA, folders=folders)}
    base = read(root, "固定基准.csv")[0]
    bound = Decimal(money(lower_bound(DATA, DEFAULT_DAYS)))
    summary = [_compare_level(level, cases, bound) for level in LEVELS]
    labels = (*FEES, "调拨费元", "总成本元")
    fees = [dict(误差档="通用", 方案="固定班次", **{k: base[k] for k in labels})]
    for row in cases.values():
        fees.append(dict(误差档=row["档"] + "%", 方案=row["方案"], **{k: row[k] for k in labels}))
    write(root, "正式实验对照.csv", summary)
    write(root, "五项费用.csv", fees)
    write(root, "预测误差对照.csv", accuracy)
    _report(root, summary, cases, base, bound, accuracy)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--输出", type=Path, required=True, help="指定新目录，或配合 --仅汇总 指向已完成的十二组结果"
    )
    parser.add_argument("--仅汇总", action="store_true", help="重新复核并汇总十二组已有结果")
    args = parser.parse_args()
    root = args.输出.resolve()
    if root.is_relative_to(DATA.resolve()):
        parser.error("请选择数据目录以外的输出位置")
    if not args.仅汇总:
        if root.exists() and (not root.is_dir() or any(root.iterdir())):
            parser.error("请使用空目录，以保留已有结果")
        for model in MODELS:
            for level in LEVELS:
                subprocess.run(
                    [
                        sys.executable,
                        str(ROOT / "运行新版.py"),
                        "--方案",
                        model,
                        "--误差",
                        level,
                        "--输出",
                        str(root),
                    ],
                    check=True,
                )
    missing = [
        str(root / model / (level + "档"))
        for model in MODELS
        for level in LEVELS
        if not (root / model / (level + "档") / "独立复核.csv").is_file()
    ]
    if missing:
        parser.error("缺少已复核结果 " + "、".join(missing))
    if not (root / "基础示例").exists():
        generate(root / "基础示例")
    if not (root / "串点边界").exists():
        analyze(DATA, root / "串点边界")
    rows = compare(root)
    print(f"已复核三档十二组结果，见 {root / '实验报告.md'}")
    if not all(r["四案均在五分钟内"] for r in rows):
        raise SystemExit("有单次回放超过五分钟，详见正式实验对照.csv")


if __name__ == "__main__":
    main()
