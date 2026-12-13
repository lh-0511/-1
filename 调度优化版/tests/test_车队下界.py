import unittest
from random import Random
from unittest.mock import patch

from ortools.sat.python import cp_model

from 调度.七日车队 import fleet, fleet_bounds
from 调度.滚动运力 import Arc


def quotes(*fees):
    return {n: (fee, ()) for n, fee in enumerate(fees) if fee is not None}


def solve(days, cars, arcs=(), *, move_days=7, strengthen=True):
    earliest = [{c: 360 for c in tables} for tables in days]
    args = days, cars, arcs, 100, earliest
    bounds = fleet_bounds(*args, move_days)
    best, quality = fleet(*args, move_days=move_days, stable=True, strengthen=strengthen)
    return bounds, best, quality


class FleetBoundsTests(unittest.TestCase):
    def setUp(self):
        self.cars = {"car": ("A", "30T", 0)}
        self.early = Arc("A", "B", 2, 120, 360)
        self.late = Arc("A", "B", 1, 120, 361)
        self.jobs = {"A": quotes(0), "B": quotes(800, 0)}

    def test_uniform_shortage_proves_local_optimal_without_search(self):
        # 两站都有用第 2 辆车的需求，调过去会失去同样的本地价值。
        days = [{"A": quotes(2200, 1100, 0), "B": quotes(2200, 1100, 0)}]
        cars = {**self.cars, "car2": ("B", "30T", 0)}
        with patch("调度.七日车队.solve_window", side_effect=AssertionError("不应再搜索")):
            bounds, best, quality = solve(days, cars, [self.early])
        self.assertEqual(bounds, (2200, 2200))
        self.assertEqual(best.cost, best.bound)
        self.assertEqual(best.moves, {})
        for label in ("前两日禁调", "首日禁调", "全窗口可调"):
            self.assertEqual(quality[label + "预计元"], 22)
            self.assertEqual(quality[label + "下界元"], 22)
            self.assertEqual(quality[label + "状态"], "达到车队背包下界")

    def test_cheapest_on_time_import_and_disabled_moves(self):
        arcs = [self.late, self.early, Arc("A", "B", 3, 120, 200)]
        bounds, best, quality = solve([self.jobs], self.cars, arcs)
        self.assertEqual(bounds, (800, 200))
        self.assertEqual(best.moves, {"car": self.early})
        self.assertEqual((best.cost, best.bound), (200, 200))
        self.assertEqual(quality["首日禁调下界元"], 8)
        self.assertEqual(quality["全窗口可调下界元"], 2)
        bounds, best, _ = solve([self.jobs], self.cars, arcs, move_days=0)
        self.assertEqual(bounds, (800, 800))
        self.assertEqual(best.moves, {})

    def test_idle_reposition_and_future_free_redistribution(self):
        # 今日调车虽不能装货，明天却能从 B 出发。松弛允许明天免费重分配。
        days = [{"A": quotes(0), "B": quotes(0)}, self.jobs]
        bounds, best, quality = solve(days, self.cars, [self.late])
        self.assertEqual(bounds, (0, 0))
        self.assertEqual(best.moves, {"car": self.late})
        self.assertEqual(best.counts, [{"A": 0, "B": 0}, {"A": 0, "B": 1}])
        self.assertEqual((best.cost, best.bound), (100, 100))
        self.assertEqual(quality["首日禁调预计元"], 8)
        self.assertEqual(quality["全窗口可调预计元"], 1)
        bounds, best, _ = solve(days, self.cars)
        self.assertEqual(bounds, (0, 0))
        self.assertEqual((best.cost, best.moves), (800, {}))

    def test_equal_cost_prefers_waiting_for_update(self):
        days = [{"A": quotes(0), "B": quotes(0)}, self.jobs]
        _, best, quality = solve(days, self.cars, [self.early])
        self.assertEqual(quality["前两日禁调预计元"], 8)
        self.assertEqual(quality["首日禁调预计元"], 2)
        self.assertEqual(quality["全窗口可调预计元"], 2)
        self.assertEqual(best.moves, {})

    def test_mandatory_rest_today_and_new_rest_tomorrow(self):
        days = [{"A": quotes(300, 0), "B": quotes(100, 0)}]
        cars = {**self.cars, "rest": ("B", "30T", 6)}
        bounds, best, _ = solve(days, cars, [Arc("A", "B", 0, 120, 240)])
        self.assertEqual(bounds, (100, 100))
        self.assertEqual(best.counts[0], {"A": 1, "B": 0})
        days = [{"A": quotes(300, 0)}, {"A": quotes(800, 0)}]
        bounds, best, _ = solve(days, {"car": ("A", "30T", 5)})
        self.assertEqual(bounds, (0, 0))
        self.assertEqual(best.cost, 300)
        self.assertEqual(best.counts, [{"A": 0}, {"A": 1}])

    def test_infeasible_closed_permission_does_not_block_import(self):
        days = [{"A": quotes(0), "B": quotes(None, 300)}]
        bounds, best, quality = solve(days, self.cars, [self.early])
        self.assertEqual(bounds, (None, 500))
        self.assertEqual(best.cost, 500)
        self.assertEqual(quality["前两日禁调预计元"], "")
        self.assertEqual(quality["首日禁调状态"], "车队背包判定不可行")
        self.assertEqual(quality["全窗口可调预计元"], 5)

    def test_timeout_preserves_feasible_solution_but_not_tighter_permission_bound(self):
        with patch.object(cp_model.CpSolver, "solve", return_value=cp_model.UNKNOWN):
            bounds, best, quality = solve([self.jobs], self.cars, [self.early])
        self.assertEqual(bounds, (800, 200))
        self.assertEqual((best.cost, best.bound, best.moves), (800, 200, {}))
        self.assertEqual(quality["全窗口可调状态"], "限时沿用已验证方案")

    def test_bounds_and_cost_match_original_small_windows(self):
        rng = Random(173)
        arcs = [self.early, Arc("B", "A", 2, 120, 240)]
        for _ in range(12):
            days = [
                {c: quotes(*(rng.randrange(1500) for _ in range(3))) for c in "AB"}
                for _ in range(3)
            ]
            cars = {c: (c, "30T", rng.randrange(7)) for c in "AB"}
            bounds, best, quality = solve(days, cars, arcs)
            _, original, previous = solve(days, cars, arcs, strengthen=False)
            self.assertEqual(best.cost, original.cost)
            closed, opened = bounds
            for label, bound in (("前两日禁调", closed), ("首日禁调", closed), ("全窗口可调", opened)):
                self.assertLessEqual(bound, round(100 * previous[label + "预计元"]))
                self.assertEqual(quality[label + "预计元"], previous[label + "预计元"])
                self.assertLessEqual(quality[label + "下界元"], quality[label + "预计元"])


if __name__ == "__main__":
    unittest.main()
