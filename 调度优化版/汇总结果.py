"""逐一核验已完成的方案，计算固定基准、五项成本和串点实卸表现。"""

import argparse
from pathlib import Path

from 调度.汇总 import collect
from 调度.配置 import DATA, ROOT


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--结果", type=Path, default=ROOT / "结果")
    p.add_argument("--数据", type=Path, default=DATA)
    args = p.parse_args()
    if args.结果.resolve().is_relative_to((ROOT / "版本基准").resolve()):
        p.error("版本基准只读，请汇总新的回放目录")
    rows = collect(args.结果, args.数据)
    print(f"复核完成，共 {len(rows)} 项，见 {args.结果 / '结果说明.md'}")


if __name__ == "__main__":
    main()
