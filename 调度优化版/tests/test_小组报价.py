"""用独立整数规划交叉验证简化报价及外包上限。"""

import unittest
from random import Random

from tests.test_同价择优 import route
from 调度.小组报价 import compact_candidates, cover_cost, two_line_cost
from 调度.班次决策 import fixed_fee
from 调度.联合配载 import COMBO, HIRE, KEEP, Shift


class PriceOracle(unittest.TestCase):
    def test_pairs(self):
        rng = Random(109)
        for case in range(90):
            sh = Shift(
                (route("A", 80, 77000), route("B", 90, 91500)),
                (route("AB", 100),),
                (rng.randrange(4), rng.randrange(4)),
                60,
            )
            counts = tuple(rng.randrange(4) for _ in sh.paths)
            q = tuple(rng.randrange(280) for _ in sh.direct)
            with self.subTest(case=case):
                self.assertEqual(two_line_cost(sh, counts, q), fixed_fee(sh, ("", ""), counts, q))

    def test_multiple_shared_routes(self):
        rng = Random(54)
        for case in range(120):
            paths = ("ABC", "CD", "DE") if case % 2 == 0 else ("ABC", "BCD", "ADE")
            sh = Shift(
                tuple(route(i, 90, rng.randrange(90000, 140000)) for i in "ABCDE"),
                tuple(route(i, 120) for i in paths),
                tuple(rng.randrange(4) for _ in "ABCDE"),
                120,
            )
            q = tuple(rng.randrange(390) for _ in sh.direct)
            book = (0,) * 5 + tuple(rng.randrange(1, 5) for _ in paths)
            with self.subTest(case=case, demand=q, counts=book):
                self.assertEqual(cover_cost(sh, book, q), fixed_fee(sh, (COMBO,) * 5, book, q))

    def test_unsupported_layout_falls_back(self):
        sh = Shift(tuple(route(i, 90) for i in "ABC"), (route("AB", 110),), (3, 3, 3), 120)
        q = (30, 60, 80)
        branches = ((1, ((1, q),)),)
        for tags in (("", "", ""), (COMBO, COMBO, KEEP), (COMBO, COMBO, HIRE)):
            self.assertIsNone(compact_candidates(sh, tags, branches, q))
