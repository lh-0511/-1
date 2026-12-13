import unittest
from types import SimpleNamespace

from 调度.七日车队 import fleet
from 调度.滚动运力 import Arc
from 调度.调拨诊断 import transfer_rows


class TransferDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.arc = Arc("A", "B", 24, 120, 156)
        self.pool = {"v": ("A", "30T", 0)}
        self.tables = [{"A": {0: (0, ())}, "B": {0: (285000, ()), 1: (110000, ())}}]
        self.deps = [{"A": 0, "B": 360}]

    def row(self, **kwargs):
        chosen = SimpleNamespace(moves={})
        return transfer_rows(
            10, "30T", self.tables, self.pool, [self.arc], 300, self.deps, chosen, kwargs
        )[0]

    def test_stock_center_can_supply_and_transfer_is_executed(self):
        chosen, quality = fleet(self.tables, self.pool, [self.arc], 300, self.deps, stable=True)
        (row,) = transfer_rows(
            10, "30T", self.tables, self.pool, [self.arc], 300, self.deps, chosen, quality
        )
        self.assertEqual((row["决策日"], row["目标日"]), (9, 10))
        self.assertEqual(row["调出少一车损失元"], 0)
        self.assertEqual(row["调入多一车节省元"], 1750)
        self.assertEqual(row["调拨费元"], 72)
        self.assertEqual(row["单车当日净收益元"], 1678)
        self.assertEqual(row["实际调拨辆"], 1)
        self.assertEqual(row["窗口开放首日预计节省元"], 1678)

    def test_equal_margins_and_arrival_at_departure(self):
        self.tables[0]["A"] = self.tables[0]["B"].copy()
        self.deps[0] = {"A": 360, "B": self.arc.arrive}
        self.pool.update(rest=("A", "30T", 6), other=("A", "14T", 2))
        row = self.row()
        self.assertEqual(row["调出可用辆"], 1)
        self.assertEqual(row["调出少一车损失元"], 1750)
        self.assertEqual(row["单车当日净收益元"], -72)
        self.assertEqual(row["诊断"], "可比较")

    def test_late_arrival_may_help_tomorrow(self):
        self.deps = [{"A": 0, "B": 150}] * 2
        self.tables *= 2
        chosen, quality = fleet(self.tables, self.pool, [self.arc], 300, self.deps, stable=True)
        (row,) = transfer_rows(
            10, "30T", self.tables, self.pool, [self.arc], 300, self.deps, chosen, quality
        )
        self.assertIn("仅留场", row["诊断"])
        self.assertEqual(row["调入多一车节省元"], 0)
        self.assertEqual(row["单车当日净收益元"], -72)
        self.assertEqual(row["实际调拨辆"], 1)
        self.assertEqual(row["窗口开放首日预计节省元"], 1678)

    def test_infeasible_comparisons_have_no_net_amount(self):
        self.tables[0]["A"] = {1: (110000, ())}
        row = self.row()
        self.assertEqual(row["诊断"], "调出后无可行报价")
        self.assertEqual(row["单车当日净收益元"], "")
        self.tables[0]["A"] = {0: (0, ())}
        del self.tables[0]["B"][0]
        row = self.row(首日禁调预计元="", 全窗口可调预计元=1172)
        self.assertEqual(row["诊断"], "不调基准不可行")
        self.assertEqual(row["窗口开放首日预计节省元"], "")
        self.assertEqual(row["单车当日净收益元"], "")
        self.pool["v"] = ("A", "30T", 6)
        self.assertEqual(self.row()["诊断"], "调出无可用车")

    def test_stock_only_destination_and_sparse_price_curve(self):
        self.deps[0] = {"A": 360, "B": 0}
        self.tables[0] = {"A": {0: (1000, ()), 2: (0, ())}, "B": {0: (0, ())}}
        row = self.row()
        self.assertEqual(row["调出不调用车"], 0)
        self.assertEqual(row["调入最早发车分钟"], "")
        self.assertEqual(row["诊断"], "调入中心当日无班次")
        self.assertEqual(row["单车当日净收益元"], -72)


if __name__ == "__main__":
    unittest.main()
