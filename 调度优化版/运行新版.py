"""顺丰赛题 1.2。逐档回放，完成复核后写入新的结果目录。"""

import argparse
from pathlib import Path
from tempfile import TemporaryDirectory

from 调度.回放 import replay
from 调度.配置 import DATA, LEVELS, POLICIES, ROOT, RunConfig


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--误差", choices=LEVELS, nargs="+", default=LEVELS)
    p.add_argument("--方案", choices=POLICIES, default="完整模型")
    p.add_argument("--数据", type=Path, default=DATA)
    p.add_argument("--输出", type=Path, default=ROOT / "结果")
    p.add_argument("--天数", type=int, default=RunConfig.days, help="回放前 7 至 30 天，默认 30 天")
    p.add_argument("--展望天数", type=int, default=RunConfig.window)
    p.add_argument(
        "--车队时限", type=float, default=RunConfig.fleet_seconds, help="每次车队条件求解的秒数"
    )
    p.add_argument("--配载线程", type=int, default=RunConfig.workers)
    p.add_argument("--关闭同价择优", action="store_true", help="仅关闭所选方案的同价改线和分笼择优")
    args = p.parse_args()
    try:
        config = RunConfig(
            args.天数, args.展望天数, args.车队时限, args.配载线程, tie_break=not args.关闭同价择优
        )
    except ValueError as exc:
        p.error(str(exc))
    if len(set(args.误差)) != len(args.误差):
        p.error("存在重复误差档")
    if (
        args.输出.resolve() == (ROOT / "版本基准").resolve()
        or (ROOT / "版本基准").resolve() in args.输出.resolve().parents
    ):
        p.error("请选择版本基准以外的输出目录")
    root = args.输出 / args.方案
    root.mkdir(parents=True, exist_ok=True)
    for level in args.误差:
        dest = root / (level + "档")
        if dest.exists():
            p.error(f"{dest} 已存在，请指定新目录")
    for level in args.误差:
        dest = root / (level + "档")
        print(f"计算 {args.方案} {level}% 档，共 {config.days} 天", flush=True)
        with TemporaryDirectory(dir=root, prefix=".计算-") as tmp:
            out = Path(tmp) / "结果"
            summary, metrics = replay(args.数据, level, POLICIES[args.方案], out, config)
            out.rename(dest)
        print(
            f"复核通过，总成本 {summary['总成本元']} 元，用时 {metrics['回放及复核秒']} 秒，见 {dest}",
            flush=True,
        )


if __name__ == "__main__":
    main()
