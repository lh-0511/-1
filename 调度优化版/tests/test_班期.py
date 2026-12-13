"""不同时窗、整日停开与仅保有车辆的中心。使用原表结构回放前七天。"""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from 调度.串点配车 import templates
from 调度.回放 import replay
from 调度.数据 import load_inputs, service_calendar
from 调度.文件 import read, write
from 调度.汇总 import collect
from 调度.滚动决策 import _layouts
from 调度.配置 import DATA, POLICIES, RunConfig


def make_calendar(data, selected):
    data.mkdir()
    lines = {line for line, _ in selected}
    for f in DATA.glob("*.csv"):
        original = read(DATA, f.name)
        if f.name.startswith("02_"):
            rows = [r for r in original if set(r["依次线路"].split("|")) <= lines]
        elif f.name.startswith("03_"):
            rows = [r for r in original if {r["调出中心"], r["调入中心"]} == {"C01", "C02"}]
        elif f.name.startswith("06_"):
            rows = [r for r in original if r["第1天初中心"] in ("C01", "C02")]
        elif "线路" in original[0]:
            rows = [r for r in original if (r["线路"], r["班次"]) in selected]
        else:
            rows = original
        if rows:
            write(data, f.name, rows)
        else:
            (data / f.name).write_text(",".join(original[0]) + "\n", encoding="utf-8-sig")


class CalendarTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / "输入"
        self.out = self.root / "完整模型" / "05档"

    def run_seven_days(self):
        summary, _ = replay(
            self.data, "05", POLICIES["完整模型"], self.out, RunConfig(days=7, workers=1)
        )
        self.assertEqual(summary["时效达成率"], "100.00%")
        (row,) = collect(self.root, self.data)
        return row

    def test_nonuniform_shifts_and_odd_day_vehicle(self):
        make_calendar(self.data, {("R0101", "1"), ("R0101", "2"), ("R0102", "1"), ("R0109", "1")})
        routes, *_ = load_inputs(self.data, 7)
        _, combos = templates(self.data, routes)
        self.assertEqual([p.name for p in combos["C01", "30T", "1"]], ["S010102"])
        self.assertFalse(combos["C01", "30T", "2"])
        totals = self.run_seven_days()
        self.assertEqual(totals["窗口总数"], 12)
        decisions = read(self.out, "逐班决策.csv")
        self.assertEqual(len(decisions), 7 * 3 + 4)
        self.assertEqual({int(r["日序"]) for r in decisions if r["车型"] == "14T"}, {1, 3, 5, 7})
        self.assertFalse(any(r["线路"] == "R0102" and r["班次"] == "2" for r in decisions))
        commitments = read(self.out, "减班台账.csv")
        self.assertEqual(
            [(r["目标日"], r["锁定日"]) for r in commitments if r["车型"] == "14T"],
            [("1", "0"), ("3", "1"), ("5", "3"), ("7", "5")],
        )
        self.assertFalse(
            any(r["车型"] == "14T" and int(r["日序"]) % 2 == 0 for r in read(self.out, "车趟实绩.csv"))
        )

    def test_no_service_on_even_dates(self):
        make_calendar(self.data, {("R0109", "1")})
        self.assertEqual(self.run_seven_days()["窗口总数"], 6)
        self.assertEqual({r["日序"] for r in read(self.out, "车趟实绩.csv")}, {"1", "3", "5", "7"})
        for r in read(self.out, "车辆逐日.csv"):
            if int(r["日序"]) % 2 == 0:
                self.assertEqual((r["出勤"], r["日末连续出勤"]), ("0", "0"))

    def test_stock_only_center_can_transfer_without_departing(self):
        make_calendar(self.data, {("R0101", "1")})
        # C01 唯一车辆首日发车后连续出勤六天，第二天必须从无班次的 C02 调车。
        vehicles = [
            r for r in read(self.data, "06_车辆期初.csv") if r["车辆"] in ("C01-30T-01", "C02-30T-01")
        ]
        for r in vehicles:
            for day in range(-5, 1):
                r[f"日序{day}出勤"] = int(r["第1天初中心"] == "C01" and day > -5)
        write(self.data, "06_车辆期初.csv", vehicles)
        self.assertEqual(self.run_seven_days()["窗口总数"], 6)
        moves = read(self.out, "调拨承诺.csv")
        self.assertTrue(any((r["目标日"], r["调出"], r["调入"]) == ("2", "C02", "C01") for r in moves))
        self.assertTrue(all(r["中心"] == "C01" for r in read(self.out, "车趟实绩.csv")))

    def test_mismatched_departure_and_unknown_line(self):
        make_calendar(self.data, {("R0101", "1"), ("R0102", "1")})
        routes, *_ = load_inputs(self.data, 7)
        routes["R0102", "1"]["发车分钟"] = "365"
        self.assertFalse(templates(self.data, routes)[1]["C01", "30T", "1"])
        del routes["R0102", "1"]
        with self.assertRaisesRegex(ValueError, "未知线路"):
            templates(self.data, routes)

    def test_official_templates_and_daily_order(self):
        routes, *_ = load_inputs(DATA)
        direct, combos = templates(DATA, routes)
        self.assertEqual(sum(map(len, combos.values())), 220)
        calendar = service_calendar(routes, 30)
        layouts = _layouts(routes, calendar, direct, combos, True)
        for day, groups in layouts.items():
            self.assertEqual(
                list(groups), sorted({(routes[k]["中心"], routes[k]["车型"]) for k in calendar[day]})
            )
            self.assertTrue(all(len(shifts) == 2 for shifts in groups.values()))
            self.assertEqual(sum(len(sh.direct) for shifts in groups.values() for sh in shifts), 180)
