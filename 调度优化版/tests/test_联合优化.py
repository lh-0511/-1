"""比较新报价与独立整数配载，另查 D−2 的承诺和预测隔离。"""

import unittest
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory

from tests.test_同价择优 import route
from tests.test_回放 import make_small_case
from 日晚决策 import decide
from 调度.串点比选 import _cuts, expand_menu, extend_commitment
from 调度.减班比选 import pair_reserve, select_tag
from 调度.回放 import replay
from 调度.小组报价 import capacity_cost
from 调度.文件 import read, write
from 调度.班次决策 import fixed_fee
from 调度.联合配载 import COMBO, HIRE, KEEP, Shift, intentions
from 调度.配置 import POLICIES, RunConfig


class EnhancedQuotes(unittest.TestCase):
    def setUp(self):
        self.sh = Shift(
            tuple(route(i, 100) for i in "ABC"),
            (route("AB", 110), route("BC", 120), route("ABC", 200, 116000)),
            (4, 4, 4),
            120,
        )

    def test_regret_compares_relative_cost_not_absolute_level(self):
        prices = {"a": (1000, 850), "b": (1020, 750), "c": (1100, 720)}
        self.assertEqual(select_tag(prices), "b")
        self.assertEqual(select_tag({k: (a, b + 5000) for k, (a, b) in prices.items()}), "b")

    def test_shared_commitment_and_waiting_value(self):
        sh = Shift(self.sh.direct[:2], self.sh.combos[:1], (4, 4), 120)
        lo, hi = (60, 60), (100, 100)
        # 看到更新才可以按 1 或 2 辆分别锁车。更新相同时不能逐情景重选。
        adaptive, _ = pair_reserve(sh, lo, ((1, ((1, lo),)), (1, ((1, hi),))))
        shared, _ = pair_reserve(sh, lo, ((1, ((1, lo), (1, hi))),))
        self.assertEqual(adaptive[2][0], 165000)
        self.assertEqual(intentions(sh, adaptive[2][1]), (COMBO, COMBO))
        self.assertGreater(min(v[0] for v in shared.values()), adaptive[2][0])

    def test_equal_price_superset_is_allowed_but_expensive_one_is_not(self):
        sh = self.sh
        plan = extend_commitment(sh, (1, 0, 1, 0, 0, 0))
        self.assertEqual(plan, (0, 0, 0, 1, 1, 0))
        self.assertEqual(intentions(sh, plan), (COMBO,) * 3)

    def test_cheaper_subsets_survive_and_respect_locked_direct(self):
        q = (90, 60, 90)
        for flags, old, target in (
            ((COMBO, COMBO, COMBO), (0, 0, 0, 0, 0, 2), 220000),
            # 锁定直达后 B、C 共 150 笼只能共享一辆车，另付一趟外包及 30 笼处置。
            ((KEEP, COMBO, COMBO), (1, 0, 0, 0, 0, 1), 415000),
        ):
            table = {2: (fixed_fee(self.sh, flags, old, q), old)}
            plans = expand_menu(self.sh, flags, ((1, q),), table)
            fee, chosen = plans[2]
            self.assertEqual(fee, target)
            self.assertEqual(fee, fixed_fee(self.sh, flags, chosen, q))
            self.assertEqual(intentions(self.sh, chosen), flags)
        original = {1: (1234, (0, 0, 0, 1, 0, 0))}
        self.assertIs(expand_menu(self.sh, (COMBO, COMBO, HIRE), ((1, q),), original), original)

    def test_subset_cost_matches_independent_integer_program(self):
        rng = Random(2168)
        for i in range(100):
            sh = Shift(
                tuple(route(s, 100, rng.randrange(90000, 120000)) for s in "ABCDE"),
                tuple(route(s, 130) for s in ("AB", "BC", "BCD", "CDE", "DE")),
                tuple(rng.randrange(4) for _ in range(5)),
                120,
            )
            q = tuple(rng.randrange(450) for _ in sh.direct)
            book = (rng.randrange(2), 0, 0, 0, 0, 1, rng.randrange(3), 1, rng.randrange(3), 1)
            active = tuple(j for j, n in enumerate(book) if n)
            with self.subTest(i=i):
                self.assertEqual(
                    capacity_cost(sh, book, q, active, _cuts(sh, active)),
                    fixed_fee(sh, intentions(sh, book), book, q),
                )


class RiskReplay(unittest.TestCase):
    def test_fixed_forecasts_and_truncated_input(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "数据"
            make_small_case(data)
            config = RunConfig(days=7, workers=1)
            for method in ("完整模型", "联合优化", "原始预测优化"):
                replay(data, "05", POLICIES[method], root / method, config)
            self.assertEqual(
                read(root / "完整模型", "逐班预测.csv"), read(root / "联合优化", "逐班预测.csv")
            )
            for r in read(root / "原始预测优化", "逐班预测.csv"):
                self.assertEqual(r["发布预测"], r["模型预测"])
            for name, field in (("04_实际需求.csv", "日序"), ("05_预测_05%.csv", "发布日序")):
                write(data, name, [r for r in read(data, name) if int(r[field]) <= 4])
            decide(data, "05", 4, root / "当晚", config, method="联合优化")
            for name in ("减班台账", "路线承诺", "调拨承诺", "减班比选"):
                key = "决策日" if name == "减班比选" else "锁定日"
                expected = [r for r in read(root / "联合优化", name + ".csv") if r[key] == "4"]
                self.assertEqual(read(root / "当晚", name + ".csv"), expected)
