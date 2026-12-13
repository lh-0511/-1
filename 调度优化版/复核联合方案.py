"""从输入和已落盘的结果独立复核，仅读取文件。"""

import argparse
from pathlib import Path

from 调度.复核 import result_days, verify
from 调度.配置 import DATA


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("结果目录", type=Path)
    p.add_argument("--data", "--数据", type=Path, default=DATA, dest="data")
    args = p.parse_args()
    print(verify(args.data, args.结果目录, result_days(args.结果目录)))


if __name__ == "__main__":
    main()
