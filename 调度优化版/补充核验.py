"""额外验证历史与参考量的作用，并在物理截断文件上重新发出第 8 日晚计划。"""

import argparse
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from 日晚决策 import decide
from 调度.复核 import verify
from 调度.文件 import read, require, write
from 调度.配置 import DATA, LEVELS, ROOT


def cutoff(main, dest, as_of=8, level="20", *, method="完整模型"):
    """临时数据仅含一档，去掉实绩中的日型，完全不写入未来实绩及未发布预测。"""
    ref = main / method / (level + "档")
    with TemporaryDirectory() as tmp:
        data = Path(tmp)
        for f in sorted(DATA.glob("*.csv")):
            if f.name.startswith("05_") and f.name != f"05_预测_{level}%.csv":
                continue
            rows = read(DATA, f.name)
            if f.name.startswith("01_"):
                ready = {(r["线路"], r["班次"]): int(r["备货完成分钟"]) for r in rows}
            if f.name.startswith("05_"):
                rows = [r for r in rows if int(r["发布日序"]) <= as_of]
                published = len(rows)
            if f.name.startswith("04_"):
                visible = []
                for r in rows:
                    d = int(r["日序"])
                    if d < as_of or (d == as_of and ready[r["线路"], r["班次"]] <= 1080):
                        r.pop("日型", None)
                        visible.append(r)
                rows = visible
                revealed = len(rows)
            write(data, f.name, rows)
        target = dest / "截断日晚计划"
        decide(data, level, as_of, target, method=method)
        audit = []
        checks = [
            ("次日既有减班承诺", "目标日", as_of + 1),
            ("减班台账", "锁定日", as_of),
            ("路线承诺", "锁定日", as_of),
            ("调拨承诺", "锁定日", as_of),
            ("班次锁车", "锁定日", as_of),
            ("同价择优", "锁定日", as_of),
            ("情景审计", "决策日", as_of),
            ("求解质量", "决策日", as_of),
            ("逐班预测", "决策日", as_of),
            ("线路发运计划", "日序", as_of + 1),
        ]
        for name in ("调拨诊断", "减班比选", "串点比选"):
            if (ref / (name + ".csv")).is_file():
                checks.append((name, "决策日", as_of))
        for name, column, day in checks:
            key = "减班台账" if name == "次日既有减班承诺" else name
            before = [r for r in read(ref, key + ".csv") if int(r[column]) == day]
            if key == "逐班预测":
                for r in before:
                    r.pop("实际笼量")
            after = read(target, name + ".csv")
            require(before == after, f"截至当晚与整月回放的 {name} 不一致")
            audit.append(
                dict(
                    决策日=as_of,
                    档=level + "%",
                    输入实绩数=revealed,
                    输入预测数=published,
                    表=name,
                    比对行数=len(after),
                    逐行一致="是",
                )
            )
        write(dest, "截断复核.csv", audit)


def compare(main, dest):
    reports = []
    for level in LEVELS:
        tag = level + "档"
        full = main / "完整模型" / tag
        short = dest / "两天窗口" / "完整模型" / tag
        avg = dest / "均值对照" / "双版均值" / tag
        shots = read(full, "逐班预测.csv")
        require(shots == read(short, "逐班预测.csv"), "远期参考量影响了近期需求估计")
        merged = {(r["目标日"], r["线路"], r["班次"], r["提前天数"]): int(r["发布预测"]) for r in shots}
        for row in read(avg, "逐班预测.csv"):
            key = row["目标日"], row["线路"], row["班次"]
            a = merged[(*key, "2")]
            value = a if row["提前天数"] == "2" else (a + merged[(*key, "1")] + 1) // 2
            require(value == int(row["模型预测"]), "两版均值对照不符")
        a, b, c = [Decimal(verify(DATA, folder)["复算总成本元"]) for folder in (full, short, avg)]
        reports.append(
            dict(
                预测档=level + "%",
                七天展望元=a,
                两天展望元=b,
                两天减七天元=b - a,
                近期预测逐条一致="是",
                两批简单平均元=c,
                完整模型较简单平均节省元=c - a,
            )
        )
    write(dest, "补充对照.csv", reports)
    cutoff(main, dest)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--结果", type=Path, default=ROOT / "滚动验证")
    p.add_argument("--输出", type=Path, required=True)
    p.add_argument("--仅核验", action="store_true", help="已有两天窗口和均值对照时只做比对和截断试验")
    args = p.parse_args()
    if args.输出.resolve().is_relative_to(DATA.resolve()):
        p.error("不得写入原始数据目录")
    if not args.仅核验:
        for subfolder, policy, window in (("均值对照", "双版均值", "7"), ("两天窗口", "完整模型", "2")):
            subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "运行新版.py"),
                    "--方案",
                    policy,
                    "--展望天数",
                    window,
                    "--输出",
                    str(args.输出 / subfolder),
                ],
                check=True,
            )
    compare(args.结果, args.输出)
    print("两天窗口、两批预测均值和截断核对通过。")


if __name__ == "__main__":
    main()
