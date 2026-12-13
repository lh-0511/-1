import unittest

from 调度.七日车队 import fleet
from 调度.串点配车 import Route
from 调度.交叠估价 import pack_cost
from 调度.滚动运力 import Arc, Block
from 调度.班次决策 import fee_curve, fixed_fee, menu, route_cost
from 调度.联合配载 import HIRE, Shift
from 调度.配置 import Policy
from 调度.预测情景 import record, scenario_tree


class DecisionTests(unittest.TestCase):
    def setUp(self):
        self.path = Route("A", "1", ("A",), 80, 360, (470,), 560, 110000)
        self.block = Block(self.path, 120, (165000,), (4,), 0)

    def test_document_example(self):
        block = self.block
        self.assertEqual(7 * route_cost(block, (0,), 1) + 3 * route_cost(block, (100,), 1), 1570400)
        self.assertEqual(7 * route_cost(block, (0,), 0) + 3 * route_cost(block, (100,), 0), 795000)
        self.assertGreater(route_cost(block, (30,), 0), route_cost(block, (30,), 1))

    def test_nonanticipativity(self):
        same_signal = [(1, [(1, (120,)), (1, (240,))])]
        two_signals = [(1, [(1, (120,))]), (1, [(1, (240,))])]
        uniform = fee_curve(self.block, same_signal, True, 1)[2]
        adaptive = fee_curve(self.block, two_signals, True, 1)[2]
        self.assertEqual(uniform, 239200)
        self.assertEqual(adaptive, 165000)

    def test_outsource_limit(self):
        sh = Shift((self.path,), (), (4,), 120)
        with self.assertRaises(ValueError):
            menu(sh, (HIRE,), ((1, ((4, (100,)), (1, (481,)))),), False)

    def test_overlap_flow_agrees_with_integer_model(self):
        from dataclasses import replace
        from random import Random

        rng = Random(84)
        direct = tuple(
            replace(self.path, name=i, lines=(i,), fare=f)
            for i, f in zip("ABC", (110000, 116000, 120000))
        )
        combos = tuple(
            replace(self.path, name=name, lines=tuple(name), fare=123000) for name in ("AB", "BC")
        )
        sh = Shift(direct, combos, (1, 2, 1), 120)
        for _ in range(45):
            book = tuple(rng.randrange(3) for _ in sh.paths)
            q = tuple(rng.randrange(0, 390) for _ in sh.direct)
            self.assertEqual(pack_cost(sh, ("",) * 3, book, q), fixed_fee(sh, ("",) * 3, book, q))
        flags = (HIRE, "", "")
        self.assertEqual(
            pack_cost(sh, flags, (0, 0, 0, 2, 1), (110, 51, 280)),
            fixed_fee(sh, flags, (0, 0, 0, 2, 1), (110, 51, 280)),
        )

    def test_forecast_cutoff(self):
        a, b = ("A", "1"), ("B", "1")
        f = {(1, 3): {a: 100, b: 140}}
        first = scenario_tree(1, 3, f, [], Policy())
        f[2, 3] = {a: 999, b: 999}
        self.assertEqual(first, scenario_tree(1, 3, f, [], Policy()))
        self.assertEqual(first.point, f[1, 3])
        self.assertEqual(first.days, ())
        self.assertEqual(scenario_tree(2, 3, f, [], Policy(mode="raw")).point, f[2, 3])

    def test_visible_shifts(self):
        a, b = ("A", "1"), ("B", "2")
        q = {a: 50, b: 80}
        h = record(
            1,
            q,
            q,
            q,
            q,
            {a: 49, b: 42},
            {a: {"备货完成分钟": 330}, b: {"备货完成分钟": 1100}},
            "rolling",
        )
        self.assertEqual(set(h.residual), {a})

    def test_transfer_and_rest(self):
        days = [{"A": {0: (0, ())}, "B": {0: (800, ()), 1: (0, ())}}]
        arc = Arc("A", "B", 2, 100, 150)
        dep = [{"A": 360, "B": 360}]
        best, quality = fleet(days, {"car": ("A", "30T", 4)}, (arc,), 100, dep, seconds=1)
        self.assertEqual(best.cost, 200)
        self.assertEqual(best.moves, {"car": arc})
        self.assertEqual(quality["首日禁调预计元"], 8)
        self.assertEqual(fleet(days, {"car": ("A", "30T", 6)}, (arc,), 100, dep)[0].cost, 800)


if __name__ == "__main__":
    unittest.main()
