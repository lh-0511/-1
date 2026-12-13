"""以小型手算例核对纯发布流估计器的权重及信息边界。"""

import unittest
from math import sqrt

from 调度.预测校准 import history_pair, pooled_estimate


class PooledForecastTests(unittest.TestCase):
    def test_revision_requires_both_releases(self):
        self.assertEqual(history_pair({"A": 5}, None), ({}, {}))
        self.assertEqual(history_pair({"A": 7, "B": 3}, {"A": 4, "C": 6}), ({"A": 5.5}, {"A": 3}))

    def test_new_flow_and_partial_update(self):
        first = {"A": 7, "B": 3}
        self.assertEqual(pooled_estimate(first, None, []), (first, {"A": 1, "B": 1}, 0))
        self.assertEqual(
            pooled_estimate(first, {"A": 4, "C": 6}, []),
            ({"A": 6, "B": 3, "C": 6}, {"A": 1, "B": 1, "C": 1}, 0),
        )

    def test_matched_members_set_daily_scale(self):
        # 历史仅 A、B 与当前共同开行，历史均值 10、30 被换算到本日总量 80。
        prior = history_pair({"A": 12, "B": 27, "C": 900}, {"A": 8, "B": 33, "C": 900})
        point, weights, dispersion = pooled_estimate({"A": 32, "B": 48, "D": 100}, None, [prior])
        self.assertEqual(point, {"A": 24, "B": 56, "D": 100})
        self.assertAlmostEqual(weights["A"], 1 / 3)
        self.assertEqual(weights["D"], 1)
        self.assertEqual(dispersion, 0)

    def test_empirical_shrinkage_with_one_or_two_batches(self):
        prior = history_pair({"A": 12, "B": 8}, {"A": 8, "B": 12})
        x = {"A": 15, "B": 5}
        for one, w, expected in [(None, 1 / 5, {"A": 11, "B": 9}), (x, 1 / 3, {"A": 12, "B": 8})]:
            with self.subTest(one=one):
                point, weights, dispersion = pooled_estimate(x, one, [prior, prior])
                self.assertAlmostEqual(dispersion, sqrt(0.08))
                self.assertAlmostEqual(weights["A"], w)
                self.assertAlmostEqual(weights["B"], w)
                self.assertEqual(point, expected)

    def test_no_revision_but_changing_shares(self):
        base = {"A": 2, "B": 9}
        revised = {"A": 9, "B": 2}
        hist = [history_pair(base, base), history_pair(revised, revised)]
        self.assertEqual(pooled_estimate(base, None, hist), (base, {"A": 1, "B": 1}, 0))

    def test_empty_zero_and_missing_history(self):
        history = [({}, {}), ({"X": 1}, {}), ({"X": 0}, {"X": 0})]
        self.assertEqual(pooled_estimate({}, None, history), ({}, {}, 0))
        self.assertEqual(pooled_estimate({"X": 0}, None, history), ({"X": 0}, {"X": 1}, 0))
        self.assertEqual(pooled_estimate({"X": 5}, None, history), ({"X": 5}, {"X": 1}, 0))
        # 全部当前预测为零时不能因历史比例缩放而产生正估计。
        self.assertEqual(
            pooled_estimate({"X": 0}, None, [({"X": 20}, {"X": 4})]), ({"X": 0}, {"X": 1}, 0)
        )

    def test_scale_invariance_of_weights(self):
        hist = [({"A": 2, "B": 3}, {"A": 2, "B": 0}), ({"A": 3, "B": 2}, {"A": 0, "B": 2})]
        _, w1, d1 = pooled_estimate({"A": 11, "B": 9}, None, hist)
        _, w2, d2 = pooled_estimate({"A": 110, "B": 90}, None, hist)
        self.assertAlmostEqual(d1, d2)
        self.assertAlmostEqual(w1["A"], w2["A"])
