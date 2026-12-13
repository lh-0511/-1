"""滚动实绩估计的手算例，不依赖正式算例的误差档及实绩。"""

import unittest
from copy import deepcopy

from 调度.历史估计 import actual_estimate


class ActualEstimateTests(unittest.TestCase):
    def test_cold_start(self):
        early = {"A": 13, "B": 2}
        self.assertEqual(actual_estimate(early, None, []), (early, {"A": 1, "B": 1}, 0))
        self.assertEqual(
            actual_estimate(early, {"A": 14, "C": 5}, []),
            ({"A": 14, "B": 2, "C": 5}, {"A": 1, "B": 1, "C": 1}, 0),
        )

    def test_two_vintages_are_weighted_by_paired_error(self):
        # 两批相对误差分别为 +20% 和 -10%，首批权重为 1/5，合成误差 -4%。
        history = [({"A": 120, "X": 999}, {"A": 90}, {"A": 100, "X": 3})]
        point, weights, dispersion = actual_estimate({"A": 80}, {"A": 100}, history)
        self.assertEqual(point, {"A": 96})
        self.assertEqual(weights, {"A": 1})
        self.assertAlmostEqual(dispersion, 0.04)

    def test_perfect_early_or_late_release(self):
        for a, b, expected in [(100, 120, 80), (120, 100, 90), (100, 100, 85)]:
            with self.subTest(a=a, b=b):
                h = [({"A": a}, {"A": b}, {"A": 100})]
                point, _, noise = actual_estimate({"A": 80}, {"A": 90}, h)
                self.assertEqual(point, {"A": expected})
                self.assertAlmostEqual(noise, 0)

    def test_single_vintage_noise_and_finite_history_penalty(self):
        history = [
            ({"A": 12, "B": 18}, {"A": 8, "B": 12}, {"A": 8, "B": 12}),
            ({"A": 18, "B": 12}, {"A": 12, "B": 8}, {"A": 12, "B": 8}),
        ]
        prior = deepcopy(history)
        point, weights, dispersion = actual_estimate({"A": 15, "B": 5}, None, history)
        # 两个流向的相对样本方差均为 0.08，有限样本修正后为 0.12。
        self.assertAlmostEqual(weights["A"], 0.12 / (0.12 + 0.25))
        self.assertEqual(point, {"A": 12, "B": 8})
        self.assertAlmostEqual(dispersion, 0.5)
        self.assertEqual(history, prior)

    def test_only_overlapping_keys_are_used_to_scale(self):
        history = [
            ({"A": 15, "B": 35}, {"A": 15, "B": 35}, {"A": 10, "B": 30, "C": 100}),
            ({"A": 25, "B": 65}, {"A": 25, "B": 65}, {"A": 20, "B": 60, "C": 10}),
        ]
        point, weights, _ = actual_estimate({"A": 32, "B": 48, "D": 10}, None, history)
        self.assertEqual(point, {"A": 20, "B": 60, "D": 10})
        self.assertEqual(weights, {"A": 0, "B": 0, "D": 1})

    def test_unrevealed_quantities_never_enter_reliability(self):
        h = [({"A": 14, "B": 2}, {"A": 8, "B": 60}, {"A": 10})]
        original = actual_estimate({"A": 100}, {"A": 200}, h)
        h[0][0]["B"] = 2000
        h[0][1]["B"] = 1000
        self.assertEqual(original, actual_estimate({"A": 100}, {"A": 200}, h))

    def test_empty_history_zero_actual_and_missing_observations(self):
        history = [({}, None, {}), ({"A": 5}, {"A": 10}, {"A": 0})]
        self.assertEqual(actual_estimate({}, None, history), ({}, {}, 0))
        self.assertEqual(actual_estimate({"A": 8}, None, history), ({"A": 8}, {"A": 1}, 0))
        self.assertEqual(actual_estimate({"A": 0}, None, history), ({"A": 0}, {"A": 1}, 0))

    def test_scale_invariance(self):
        h = [
            ({"A": 6, "B": 9}, {"A": 7, "B": 8}, {"A": 5, "B": 10}),
            ({"A": 5, "B": 11}, {"A": 6, "B": 8}, {"A": 7, "B": 8}),
        ]
        _, w1, e1 = actual_estimate({"A": 9, "B": 13}, None, h)
        _, w2, e2 = actual_estimate({"A": 90, "B": 130}, None, h)
        self.assertAlmostEqual(w1["A"], w2["A"])
        self.assertAlmostEqual(e1, e2)
