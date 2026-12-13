"""沿时间顺序逐条复原预测，再核验锁车、同价改线和各决策阶段实绩。"""

import argparse
import json
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from 调度.串点配车 import templates
from 调度.复核 import result_days, verify
from 调度.择优复核 import recheck
from 调度.指标 import forecast_metrics
from 调度.数据 import load_inputs
from 调度.文件 import read, require, write
from 调度.配置 import DATA, ROOT
from 调度.锁车核验 import audit_log


def audit(folder):
    days = result_days(folder)
    cfg = json.loads((folder / "运行配置.json").read_text(encoding="utf-8"))
    level = cfg["误差档"]
    require(folder.name == level + "档", "误差档目录有误")
    proof = verify(DATA, folder, days)
    routes, *_ = load_inputs(DATA, days)
    direct, combos = templates(DATA, routes)
    paths = {**direct, **{(p.name, p.shift): p for group in combos.values() for p in group}}
    checks = audit_log(folder, paths)
    replayed = recheck(DATA, level, folder)
    title = dict(方案=folder.parent.name, 预测档=level + "%")
    summary = dict(**title, 复算总成本元=proof["复算总成本元"], **checks, **replayed)
    windows = defaultdict(list)
    # 分段仅用于展示冷启动与历史累积的结果。所有预测已在相应发布时点固定。
    for r in read(folder, "逐班预测.csv"):
        day = int(r["目标日"])
        issued = int(r["决策日"])
        require(not r["最晚历史日"] or int(r["最晚历史日"]) <= issued, "历史超前")
        segment = 1 + (day - 1) // 7 * 7
        windows[segment].append(
            dict(
                r,
                目标日=day,
                提前天数=int(r["提前天数"]),
                实际笼量=int(r["实际笼量"]),
                发布预测=int(r["发布预测"]),
                模型预测=int(r["模型预测"]),
            )
        )
    rows = []
    for start, batch in sorted(windows.items()):
        for item in forecast_metrics(batch):
            rows.append(dict(**title, 起始日=start, 截至日=min(start + 6, days), **item))
    return summary, rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--结果", type=Path, default=ROOT / "滚动验证")
    parser.add_argument("--进程", type=int, default=3)
    args = parser.parse_args()
    folders = sorted(p.parent for p in args.结果.glob("*/*档/独立复核.csv"))
    if not folders or args.进程 < 1 or args.结果.resolve().is_relative_to(DATA.resolve()):
        parser.error("请指定有效的结果根目录和正的复核进程数")
    with ProcessPoolExecutor(max_workers=args.进程) as pool:
        results = list(pool.map(audit, folders))
    write(args.结果, "滚动复核.csv", [r for r, _ in results])
    write(args.结果, "分周预测误差.csv", [row for _, batch in results for row in batch])
    print(f"已复核 {len(results)} 组，预测快照 {sum(r['复算预测快照'] for r, _ in results):,} 条。")


if __name__ == "__main__":
    main()
