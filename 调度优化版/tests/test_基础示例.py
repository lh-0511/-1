"""题面教学算例端到端复算与货量扰动。"""

import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from 基础示例 import generate, solve_pair, solve_week
from 调度.串点配车 import templates
from 调度.数据 import load_inputs
from 调度.文件 import read
from 调度.计费 import FEES
from 调度.配置 import DATA


class TeachingExamples(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / "示例核对"
        generate(self.folder)
        self.costs = {r["方案"]: r for r in read(self.folder, "基础示例对照.csv")}

    def test_weekly_rotation_and_loads(self):
        rows = read(self.folder, "示例一逐日排班.csv")
        self.assertEqual(len(rows), 14)
        for name, counts in (("固定班次", [3] * 7), ("动态加减车", [3, 3, 3, 4, 4, 3, 2])):
            daily = [r for r in rows if r["方案"] == name]
            self.assertEqual([int(r["自有趟"]) for r in daily], counts)
            ages = dict.fromkeys("ABCD", 0)
            for row in daily:
                loads = dict(x.split("=") for x in row["车号及装载笼"].split("|"))
                self.assertEqual(len(loads), int(row["自有趟"]))
                self.assertEqual(set(ages) - set(loads), set(row["休车"].split("|")) - {"无"})
                ages = {v: a + 1 if v in loads else 0 for v, a in ages.items()}
                self.assertLessEqual(max(ages.values()), 6)
                self.assertEqual(sum(map(int, loads.values())) + int(row["外包笼"]), int(row["需求笼"]))
                self.assertLessEqual(max(map(int, loads.values())), 120)
        self.assertEqual(self.costs["固定班次"]["总成本元"], "27616.00")
        self.assertEqual(self.costs["动态加减车"]["总成本元"], "24200.00")
        self.assertEqual(self.costs["动态加减车"]["较对照节省元"], "3416.00")

    def test_pair_capacity_timing_and_saving(self):
        rows = read(self.folder, "示例二逐车配载.csv")
        direct = [r for r in rows if r["方案"] == "独立加车"]
        combined = [r for r in rows if r["方案"] == "提频串点"]
        self.assertEqual([r["各站卸笼"] for r in direct], ["90"] * 4)
        self.assertEqual([r["各站卸笼"] for r in combined], ["60|60"] * 3)
        self.assertTrue(
            all(
                r["各段载笼"] == "120|60" and r["各站卸毕分钟"] == "465|495" and r["返场分钟"] == "597"
                for r in combined
            )
        )
        self.assertEqual(self.costs["独立加车"]["总成本元"], "4400.00")
        self.assertEqual(self.costs["提频串点"]["总成本元"], "3300.00")
        self.assertEqual(self.costs["提频串点"]["节省比例"], "25.00%")

    def test_first_shift_and_cost_breakdown(self):
        (row,) = read(self.folder, "首日R0102早班复算.csv")
        self.assertEqual(
            (row["实际笼量"], row["欠装费元"], row["总成本元"]), ("70", "112.00", "1212.00")
        )
        for item in (row, *self.costs.values()):
            self.assertEqual(
                sum(Decimal(item[f]) for f in (*FEES, "调拨费元")), Decimal(item["总成本元"])
            )
        with self.assertRaises(FileExistsError):
            generate(self.folder)

    def test_solution_reacts_to_changed_demand(self):
        routes, *_ = load_inputs(DATA)
        direct, combos = templates(DATA, routes)
        pair = (direct["R0101", "1"], direct["R0102", "1"])
        combo = next(p for p in combos["C01", "30T", "1"] if p.name == "S010102")
        _, week = solve_week(pair[0], (120,) * 7)
        _, both = solve_pair(pair, combo, (4, 4), (60, 60))
        self.assertEqual(week[1]["自有趟"], 7)
        self.assertEqual([p["自有趟"] for p in both], [2, 1])
