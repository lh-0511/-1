"""成对回放同一小网络，检查前置决策与事后配载的信息边界。"""

import unittest
from collections import defaultdict
from dataclasses import replace
from pathlib import Path
from shutil import copyfile, copytree, ignore_patterns
from tempfile import TemporaryDirectory

from tests.test_回放 import make_small_case
from 调度.回放 import replay
from 调度.文件 import read, write
from 调度.滚动决策 import Dispatcher, Network
from 调度.配置 import DATA, POLICIES, RunConfig


class Visibility(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.original = cls.root / "原始输入"
        cls.base = cls.root / "初次回放"
        cls.config = RunConfig(days=7, workers=1)
        make_small_case(cls.original)
        # 给 C01 留足首日已锁的四辆 30T，次日这四辆都须轮休。
        # C02 仅供车，确保对照确实比较到调拨，而非两份空调拨表。
        fleet = read(cls.original, "06_车辆期初.csv")
        heavy = [v for v in fleet if v["车型"] == "30T"]
        for i, v in enumerate(heavy):
            v["第1天初中心"] = "C01" if i < 4 else "C02"
            for d in range(-5, 1):
                v[f"日序{d}出勤"] = int(i < 4 and d > -5)
        write(cls.original, "06_车辆期初.csv", fleet)
        arcs = [
            r for r in read(DATA, "03_空车调拨.csv") if (r["调出中心"], r["调入中心"]) == ("C02", "C01")
        ]
        write(cls.original, "03_空车调拨.csv", arcs)
        replay(cls.original, "05", POLICIES["完整模型"], cls.base, cls.config)

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name) / "再回放"
        self.data = Path(tmp.name) / "输入"
        # 仅放一份预测，防止出现隐式的跨档输入。
        copytree(self.original, self.data, ignore=ignore_patterns("05_预测_*"))

    def _replay(self, level="05", policy="完整模型", forecasts=None):
        name = f"05_预测_{level}%.csv"
        if forecasts is None:
            copyfile(self.original / "05_预测_05%.csv", self.data / name)
        else:
            write(self.data, name, forecasts)
        replay(self.data, level, POLICIES[policy], self.out, self.config)

    @staticmethod
    def _forecasts(folder, cutoff):
        return {
            (r["目标日"], r["线路"], r["班次"], r["提前天数"]): (r["发布预测"], r["模型预测"])
            for r in read(folder, "逐班预测.csv")
            if int(r["目标日"]) - int(r["提前天数"]) <= cutoff
        }

    def _same_plans(self, cutoff=7):
        # 按发布日比较，才能检查同一目标日第二批预测是否泄漏到第一批决策。
        original = self._forecasts(self.base, cutoff)
        self.assertTrue(original)
        self.assertTrue(read(self.base, "调拨承诺.csv"))
        self.assertEqual(original, self._forecasts(self.out, cutoff))
        for name in ("减班台账", "班次锁车", "路线承诺", "调拨承诺", "同价择优", "情景审计", "求解质量"):
            column = "决策日" if name in ("情景审计", "求解质量") else "锁定日"

            def visible(folder):
                return [r for r in read(folder, name + ".csv") if int(r[column]) <= cutoff]

            with self.subTest(table=name):
                self.assertEqual(visible(self.base), visible(self.out))
        if cutoff >= self.config.days:
            self.assertEqual(read(self.base, "线路发运计划.csv"), read(self.out, "线路发运计划.csv"))

    def test_unpublished_batches_cannot_rewrite_earlier_locks(self):
        rows = read(self.original, "05_预测_05%.csv")
        # 第 4 天晚已锁第 5 天的车趟与第 6 天的减班。第 6 天第二版尚未发布。
        for r in rows:
            if int(r["发布日序"]) >= 5:
                r["预测笼量"] = str(int(r["预测笼量"]) + 90)
        self._replay(forecasts=rows)
        self._same_plans(cutoff=4)
        self.assertNotEqual(self._forecasts(self.base, 7), self._forecasts(self.out, 7))
        self._same_early_execution()

    def _same_early_execution(self):
        for name in ("车趟实绩", "车辆逐日"):

            def early(folder):
                return [r for r in read(folder, name + ".csv") if int(r["日序"]) <= 4]

            self.assertEqual(early(self.base), early(self.out))

    def test_full_policy_learns_only_after_actuals_are_visible(self):
        rows = read(self.data, "04_实际需求.csv")
        for r in rows:
            if int(r["日序"]) >= 5:
                r["实际笼量"] = str(int(r["实际笼量"]) + 47)
        write(self.data, "04_实际需求.csv", rows)
        self._replay()
        self._same_plans(cutoff=4)
        self._same_early_execution()
        before = self._forecasts(self.base, 7)
        after = self._forecasts(self.out, 7)
        self.assertTrue(any(before[k][1] != after[k][1] for k in before if int(k[0]) - int(k[3]) >= 5))

    def test_after_cutoff_shift_actual_is_not_visible_that_evening(self):
        # 把同中心两条晚班都移到 18:15 备妥、18:30 发车，保持串点路线可用。
        rows = read(self.data, "01_线路班次.csv")
        lines = {"R0101", "R0102"}
        for r in rows:
            if r["线路"] in lines and r["班次"] == "2":
                r.update(备货完成分钟=1095, 发车分钟=1110, 最晚卸毕分钟=1380)
        write(self.data, "01_线路班次.csv", rows)
        self.base = self.out.parent / "较晚备妥"
        name = "05_预测_05%.csv"
        copyfile(self.original / name, self.data / name)
        replay(self.data, "05", POLICIES["完整模型"], self.base, self.config)
        actual = read(self.data, "04_实际需求.csv")
        for r in actual:
            if r["日序"] == "4" and r["班次"] == "2" and r["线路"] in lines:
                r["实际笼量"] = str(int(r["实际笼量"]) + 47)
        write(self.data, "04_实际需求.csv", actual)
        self._replay()
        self._same_plans(cutoff=4)
        # 每天六条记录，最后一天的两条晚班要到下一日晚才能一并进入样本。
        counts = {int(r["决策日"]): int(r["历史实绩样本数"]) for r in read(self.out, "情景审计.csv")}
        self.assertEqual((counts[4], counts[5]), (22, 28))
        before = self._forecasts(self.base, 7)
        after = self._forecasts(self.out, 7)
        self.assertTrue(any(before[k][1] != after[k][1] for k in before if int(k[0]) - int(k[3]) == 5))
        self.assertNotEqual(read(self.base, "车趟实绩.csv"), read(self.out, "车趟实绩.csv"))

    def test_forecast_only_policy_never_uses_actuals_to_plan(self):
        self.base = self.out.parent / "仅预测流对照"
        replay(self.original, "05", POLICIES["仅预测流"], self.base, self.config)
        rows = read(self.data, "04_实际需求.csv")
        for r in rows:
            r["实际笼量"] = str(int(r["实际笼量"]) + 47)
        write(self.data, "04_实际需求.csv", rows)
        self._replay(policy="仅预测流")
        self._same_plans()
        self.assertNotEqual(read(self.base, "车趟实绩.csv"), read(self.out, "车趟实绩.csv"))
        self.assertNotEqual(
            read(self.base, "全期汇总.csv")[0]["总成本元"], read(self.out, "全期汇总.csv")[0]["总成本元"]
        )

    def test_no_day_type_column_needed(self):
        rows = read(self.data, "04_实际需求.csv")
        for r in rows:
            r.pop("日型")
        write(self.data, "04_实际需求.csv", rows)
        self._replay()
        self._same_plans()

    def test_two_day_window_does_not_need_reference(self):
        self.config = replace(self.config, window=2)
        self.base = self.out.parent / "两天对照"
        replay(self.original, "05", POLICIES["完整模型"], self.base, self.config)
        rows = read(self.data, "01_线路班次.csv")
        for r in rows:
            r.pop("常态参考笼量")
        write(self.data, "01_线路班次.csv", rows)
        self._replay()
        self._same_plans()
        with self.assertRaisesRegex(ValueError, "远期展望缺少"):
            replay(
                self.data,
                "05",
                POLICIES["完整模型"],
                self.out.parent / "七天缺少参考",
                replace(self.config, window=7),
            )

    def test_reference_affects_only_unpublished_tail(self):
        # 第 1 晚已有第 2 天的两版和第 3 天的第一版，只有第 4 天尚无预测。
        key = ("A", "1")
        released = {(0, 2): {key: 50}, (1, 2): {key: 60}, (1, 3): {key: 70}}

        def snapshots(ref):
            net = Network({key: ref}, {d: {} for d in range(1, 5)}, {1: {}, 2: {}}, (), 300)
            dispatcher = Dispatcher(net, POLICIES["完整模型"], self.config, defaultdict(list))
            return [dispatcher._scenarios(2, target, released, []) for target in (2, 3, 4)]

        first, second = snapshots(10), snapshots(150)
        self.assertEqual(first[:2], second[:2])
        self.assertEqual((first[2][1][key], second[2][1][key]), (10, 150))

    def test_name_of_forecast_file_is_not_a_feature(self):
        self._replay(level="20")
        self._same_plans()
        self.assertEqual(read(self.base, "车趟实绩.csv"), read(self.out, "车趟实绩.csv"))

    def test_changed_releases_affect_plans_but_not_opening_routes(self):
        rows = read(self.original, "05_预测_05%.csv")
        for r in rows:
            r["预测笼量"] = str(int(r["预测笼量"]) + 100)
        self._replay(forecasts=rows)
        before = self._forecasts(self.base, 7)
        after = self._forecasts(self.out, 7)
        self.assertTrue(any(before[k][1] != after[k][1] for k in before if int(k[0]) > 1))

        def routes(folder, opening):
            return [r for r in read(folder, "路线承诺.csv") if (r["目标日"] == "1") == opening]

        self.assertTrue(routes(self.base, True))
        self.assertEqual(routes(self.base, True), routes(self.out, True))
        self.assertNotEqual(routes(self.base, False), routes(self.out, False))

    def test_raw_control_uses_each_published_batch_verbatim(self):
        self._replay(policy="原始预测")
        rows = read(self.out, "逐班预测.csv")
        self.assertEqual(len(rows), 84)
        self.assertEqual({r["提前天数"] for r in rows}, {"1", "2"})
        for r in rows:
            self.assertEqual(r["模型预测"], r["发布预测"])
