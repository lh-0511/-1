"""锁车前的路线比较与锁车后的实际配载分开测试。"""

import unittest
from dataclasses import replace
from random import Random

from 调度.串点配车 import Route
from 调度.交叠估价 import pack_cost, pack_quality
from 调度.同价择优 import _protected, select_equal, stress_demand
from 调度.班次决策 import fixed_fee
from 调度.联合配载 import COMBO, HIRE, KEEP, Shift, execute_shift, split_balanced


def route(lines, km, fare=110000):
    return Route(
        lines, "1", tuple(lines), km, 360, tuple(400 + 20 * i for i in range(len(lines))), 550, fare
    )


class TieBreakTests(unittest.TestCase):
    def setUp(self):
        self.direct = (route("A", 80), route("B", 90), route("C", 100))
        self.sh = Shift(self.direct, (route("AB", 96), route("ABC", 115)), (4, 4, 4), 120)
        self.flags = (COMBO, COMBO, KEEP)
        self.long = (0, 0, 1, 0, 1)
        self.short = (0, 0, 1, 1, 0)
        self.leaves = ((1, (50, 50, 100)), (3, (51, 52, 99)))

    def test_shorter_subroute_survives_equal_price_superset(self):
        result = select_equal(self.sh, self.flags, self.leaves, self.long)
        self.assertEqual(result.book, self.short)
        self.assertEqual(result.before.cost, result.after.cost)
        self.assertEqual(result.before.km - result.after.km, 19)

    def test_one_cent_more_never_wins(self):
        sh = replace(self.sh, combos=(replace(self.sh.combos[0], fare=110001), self.sh.combos[1]))
        self.assertEqual(select_equal(sh, self.flags, self.leaves, self.long).book, self.long)

    def test_equal_km_avoids_empty_stop(self):
        sh = replace(self.sh, combos=(route("AB", 115), route("ABC", 115)))
        r = select_equal(sh, self.flags, ((1, (60, 60, 120)),), self.long)
        self.assertEqual(r.book, self.short)
        self.assertLess(r.after.empty, r.before.empty)

    def test_expensive_scenario_prevents_bad_switch(self):
        leaves = (*self.leaves, (1, (40, 40, 150)))
        self.assertEqual(select_equal(self.sh, self.flags, leaves, self.long).book, self.long)

    def test_two_releases_only_and_rounding(self):
        early = {("A", "1"): 55, ("B", "1"): 50, ("C", "1"): 61}
        late = {("A", "1"): 52, ("B", "1"): 53, ("C", "1"): 58}
        inputs = {(2, 4): early, (3, 4): late, (4, 4): {}}
        scenarios = ((1, (52, 57, 59)),)
        self.assertEqual(stress_demand(self.sh, 4, inputs, scenarios), (55, 57, 61))
        self.assertEqual(stress_demand(self.sh, 4, inputs, scenarios, reserve={"1": 0.25}), (65, 72, 74))
        self.assertEqual(stress_demand(self.sh, 4, inputs, (), latest_only=True), (52, 53, 58))

    def test_reserve_can_veto_shortcut(self):
        leaves = ((1, (50, 50, 80)),)
        safe = select_equal(self.sh, self.flags, leaves, self.long, upper=(60, 60, 84))
        risk = select_equal(self.sh, self.flags, leaves, self.long, upper=(60, 60, 85))
        self.assertEqual(safe.book, self.short)
        self.assertEqual(risk.book, self.long)

    def test_shared_capacity_cannot_be_used_twice(self):
        sh = Shift(self.direct, (route("AB", 96), route("ABC", 115)), (4, 4, 4), 120)
        tags = (COMBO, COMBO, KEEP)
        old, new = (0, 0, 1, 1, 1), (0, 0, 2, 1, 0)
        self.assertTrue(_protected(sh, tags, old, new, (40, 44, 95)))
        self.assertFalse(_protected(sh, tags, old, new, (40, 45, 95)))
        # 共三辆车，A 只能装在 AB 上。总运力有余也不能把 B 的空位当成 A 的。
        old, new = (0, 2, 1, 1, 1), (0, 2, 2, 1, 0)
        self.assertFalse(_protected(sh, (COMBO, KEEP, KEEP), old, new, (85, 10, 10)))

    def test_balance_overlapping_paths_after_cost_and_zero_count(self):
        sh = Shift(self.direct, (route("AB", 96), route("BC", 96)), (4, 4, 4), 120)
        trips = execute_shift(sh, (50, 100, 50), (COMBO,) * 3, ((), (), (), ("X",), ("Y",)))
        self.assertEqual([t.loads for _, t in trips], [(50, 50), (50, 50)])

    def test_extra_direct_when_permitted(self):
        sh = Shift(self.direct[:2], (route("AB", 96),), (4, 4), 120)
        flags = (KEEP, KEEP)
        self.assertEqual(select_equal(sh, flags, ((1, (200, 100)),), (1, 1, 1)).book, (2, 1, 0))

    def test_no_cancelled_direct_reinstatement_or_broken_visit(self):
        sh = Shift(self.direct[:2], (route("AB", 96),), (4, 4), 120)
        r = select_equal(sh, (COMBO, COMBO), ((1, (100, 0)),), (0, 0, 1))
        self.assertEqual(r.book, (0, 0, 1))
        trips = execute_shift(sh, (100, 0), (COMBO, COMBO), ((), (), ("V",)), tie_break=True)
        self.assertEqual(trips[0][1].loads, (100, 0))

    def test_execution_does_not_change_locked_route_or_fees(self):
        sh = Shift(self.direct[:2], (route("AB", 96),), (4, 4), 120)
        args = (sh, (180, 180), (COMBO, COMBO), ((), (), ("X", "Y", "Z")))
        old = execute_shift(*args, tie_break=False)
        new = execute_shift(*args, tie_break=True)
        self.assertEqual(
            [(v, t.route.name, t.total) for v, t in old], [(v, t.route.name, t.total) for v, t in new]
        )
        self.assertEqual([t.loads for _, t in new], [(60, 60)] * 3)

    def test_one_cage_is_soft_and_subordinate_to_zero_count(self):
        sh = Shift(self.direct, (route("AB", 96), route("BC", 96)), (4, 4, 4), 120)

        def loads(b):
            trips = execute_shift(sh, (100, b, 100), (COMBO,) * 3, ((), (), (), ("X",), ("Y",)))
            return sorted((trips[0][1].loads[1], trips[1][1].loads[0]))

        self.assertEqual(loads(1), [0, 1])
        self.assertEqual(loads(2), [1, 1])
        self.assertEqual(loads(4), [2, 2])

    def test_minimum_cost_then_empty_visits_random(self):
        rng = Random(175)
        for i in range(48):
            flags = (HIRE, "", "") if i % 3 == 0 else ("",) * 3
            book = tuple(
                0 if j == 0 and flags[0] == HIRE else rng.randrange(3) for j in range(len(self.sh.paths))
            )
            q = tuple(rng.randrange(0, 650) for _ in self.sh.direct)
            with self.subTest(book=book, demand=q):
                expected = fixed_fee(self.sh, flags, book, q)
                self.assertEqual(pack_cost(self.sh, flags, book, q), expected)
                quality = pack_quality(self.sh, flags, book, q)
                if expected is None:
                    self.assertIsNone(quality)
                    continue
                bookings = tuple(tuple(f"{j}/{i}" for i in range(n)) for j, n in enumerate(book))
                out = execute_shift(self.sh, q, flags, bookings, tie_break=True)
                self.assertEqual(sum(t.total for _, t in out), expected)
                self.assertEqual(
                    quality, (expected, sum(t.loads.count(0) for _, t in out if len(t.loads) > 1))
                )

    def test_balanced_splitting_keeps_integers_and_zero(self):
        for group, n in [((0, 0), 2), ((1, 0, 2), 5), ((95, 6, 112, 18), 2), ((120, 119, 1), 3)]:
            rows = split_balanced(group, n)
            self.assertEqual(tuple(map(sum, zip(*rows))), group)
            self.assertLessEqual(max(map(sum, rows)) - min(map(sum, rows)), 1)
            self.assertEqual(sum(row.count(0) for row in rows), sum(max(0, n - q) for q in group))
