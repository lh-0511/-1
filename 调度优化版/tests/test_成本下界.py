"""事后下界用人工可算的小例验证，不运行全月调度。"""

import unittest
from unittest.mock import patch

from ortools.sat.python import cp_model

from 调度.串点配车 import Route
from 调度.成本下界 import _curve, _share, lower_bound
from 调度.计费 import plan


def route(name):
    return Route(name, "1", tuple(name), 80, 360, (470,) * len(name), 560, 110000)


class LowerBoundTests(unittest.TestCase):
    def test_shared_fleet_forces_one_outsource(self):
        curves = [_curve([route(i)], {i: 120}, {i: 4}, {}, 120, 1) for i in "AB"]
        self.assertEqual(_share(curves, 1), 110000 + 165000 + 120000)

    def test_combo_and_initial_minimum(self):
        paths = [route(i) for i in ("A", "B", "AB")]
        demand, limits = {"A": 60, "B": 60}, {"A": 4, "B": 4}
        free = _curve(paths, demand, limits, {}, 120, 2)
        locked = _curve(paths, demand, limits, {"A": 1, "B": 1}, 120, 2)
        self.assertEqual(next(free), (1, 110000))
        self.assertEqual(next(locked), (2, 2 * plan(60, 120, 110000, 1).total))

    def test_no_capacity_or_hire(self):
        curve = _curve([route("A")], {"A": 1}, {"A": 0}, {}, 120, 0)
        with self.assertRaisesRegex(ValueError, "无可行配载"):
            _share([curve], 0)

    def test_timeout_uses_proven_bound_only(self):
        with patch("调度.成本下界.cp_model.CpSolver") as cls:
            solver = cls.return_value
            solver.solve.side_effect = [cp_model.FEASIBLE, cp_model.UNKNOWN]
            solver.best_objective_bound = 90000.6
            solver.objective_value = 110000.0
            solver.value.return_value = 1
            curve = _curve([route("A")], {"A": 120}, {"A": 4}, {}, 120, 1)
            self.assertEqual(list(curve), [(1, 90000), (0, 90000)])

    def test_first_day_fixed_next_day_minimum_then_free(self):
        info = {"应急外包上限辆": "4"}
        groups = {
            (d, "C", "30T"): [({"线路": "A", "班次": "1", "实际笼量": str(q)}, info)]
            for d, q in ((1, 240), (2, 0), (3, 0))
        }
        table = {("A", "1"): info}, {("C", "30T"): ["X", "Y"]}, {}, groups
        paths = {("A", "1"): route("A")}, {("C", "30T", "1"): []}
        locks = [
            dict(目标日序=str(day), 线路="A", 班次="1", 期初已承诺自有车数="1", 锁定状态=label)
            for day, label in ((1, "增减均已锁定"), (2, "仅减车已锁定"))
        ]
        with (
            patch("调度.成本下界.load_inputs", return_value=table),
            patch("调度.成本下界.templates", return_value=paths),
            patch("调度.成本下界.validate_tariff", return_value=300),
            patch("调度.成本下界.read", return_value=locks) as source,
        ):
            value = lower_bound("data")
        source.assert_called_once_with("data", "07_期初锁定班次.csv")
        self.assertEqual(value, plan(240, 120, 110000, 1).total + plan(0, 120, 110000, 1).total)
