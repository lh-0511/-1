"""统一读取带或不带 BOM 的 UTF-8 表格，输出兼容 Windows 的 CSV。"""

import csv
from time import sleep


def read(folder, name):
    with (folder / name).open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def write(folder, name, records):
    # Windows 实时文件扫描偶尔会短暂占用新建文件。失败仍显式上抛。
    for delay in (0, 0.25, 0.5, 1, 2, 4):
        if delay:
            sleep(delay)
        try:
            with (folder / name).open("w", encoding="utf-8-sig", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=list(records[0]))
                writer.writeheader()
                writer.writerows(records)
            return
        except PermissionError:
            if delay == 4:
                raise


def require(condition, message):
    if not condition:
        raise ValueError(message)
