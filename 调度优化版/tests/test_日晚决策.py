"""裁掉未发布的预测及未备妥货量，仍能还原当晚决策。"""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from tests.test_回放 import make_small_case
from 日晚决策 import decide
from 调度.回放 import replay
from 调度.数据 import load_inputs, rollout_inputs, service_calendar
from 调度.文件 import read, write
from 调度.配置 import POLICIES, RunConfig


class EveningDecision(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / "输入"
        self.out = self.root / "当晚"
        self.full = self.root / "全期"
        self.config = RunConfig(days=7, workers=1)
        make_small_case(self.data)

    def _trim(self, day):
        routes = {
            (r["线路"], r["班次"]): int(r["备货完成分钟"]) for r in read(self.data, "01_线路班次.csv")
        }
        actual = [
            r
            for r in read(self.data, "04_实际需求.csv")
            if int(r["日序"]) < day or int(r["日序"]) == day and routes[r["线路"], r["班次"]] <= 1080
        ]
        write(self.data, "04_实际需求.csv", actual)
        rows = [r for r in read(self.data, "05_预测_05%.csv") if int(r["发布日序"]) <= day]
        write(self.data, "05_预测_05%.csv", rows)

    def _match(self, day):
        # 对照组先用完整输入回放。待测组物理删除所有当时还不存在的行。
        replay(self.data, "05", POLICIES["完整模型"], self.full, self.config)
        self._trim(day)
        summary = decide(self.data, "05", day, self.out, self.config)
        for name in (
            "班次锁车",
            "减班台账",
            "路线承诺",
            "调拨承诺",
            "同价择优",
            "求解质量",
            "情景审计",
            "逐班预测",
        ):
            col = "决策日" if name in ("求解质量", "情景审计", "逐班预测") else "锁定日"
            expected = [r for r in read(self.full, name + ".csv") if int(r[col]) == day]
            if name == "逐班预测":
                for r in expected:
                    r.pop("实际笼量")
            with self.subTest(name=name):
                self.assertEqual(read(self.out, name + ".csv"), expected)
        self.assertEqual(
            read(self.out, "线路发运计划.csv"),
            [r for r in read(self.full, "线路发运计划.csv") if int(r["日序"]) == day + 1],
        )
        self.assertFalse((self.out / "车趟实绩.csv").exists())
        self.assertFalse((self.out / "全期汇总.csv").exists())
        return summary

    def test_truncated_matches_full_and_keeps_late_freight_hidden(self):
        routes = read(self.data, "01_线路班次.csv")
        for r in routes:
            if r["线路"] in ("R0101", "R0102") and r["班次"] == "2":
                r.update(备货完成分钟=1095, 发车分钟=1110, 最晚卸毕分钟=1380)
        write(self.data, "01_线路班次.csv", routes)
        summary = self._match(4)
        self.assertEqual(len(read(self.data, "04_实际需求.csv")), 22)
        self.assertEqual((summary["锁车目标日"], summary["减班目标日"], summary["预估班次"]), (5, 6, 12))
        with self.assertRaises(FileExistsError):
            decide(self.data, "05", 4, self.out, self.config)

    def test_last_evening_has_no_reduction_for_day_eight(self):
        summary = self._match(6)
        self.assertIsNone(summary["减班目标日"])
        self.assertEqual(summary["预估班次"], 6)
        self.assertEqual(read(self.out, "减班台账.csv"), [])
        with self.assertRaisesRegex(ValueError, "决策日"):
            decide(self.data, "05", 7, self.root / "第七晚", self.config)

    def test_missing_published_rows_are_rejected(self):
        self._trim(3)
        with self.assertRaisesRegex(ValueError, "缺少有效班次需求"):
            load_inputs(self.data, 7)
        routes, *_ = load_inputs(self.data, 7, as_of=3)
        calendar = service_calendar(routes, 7)
        with self.assertRaisesRegex(ValueError, "预测不全"):
            rollout_inputs(self.data, "05", calendar)
        forecasts = read(self.data, "05_预测_05%.csv")
        write(self.data, "05_预测_05%.csv", forecasts[:-1])
        with self.assertRaisesRegex(ValueError, "预测不全"):
            decide(self.data, "05", 3, self.out, self.config)
        actual = read(self.data, "04_实际需求.csv")
        write(self.data, "04_实际需求.csv", actual[:-1])
        with self.assertRaisesRegex(ValueError, "缺少有效班次需求"):
            decide(self.data, "05", 3, self.out, self.config)
        self.assertFalse(self.out.exists())

    def test_unavailable_values_not_parsed(self):
        for file, col, qty in (
            ("04_实际需求.csv", "日序", "实际笼量"),
            ("05_预测_05%.csv", "发布日序", "预测笼量"),
        ):
            rows = read(self.data, file)
            for r in rows:
                if int(r[col]) > 1:
                    r[qty] = "尚未知晓"
            write(self.data, file, rows)
        summary = decide(self.data, "05", 1, self.out, self.config)
        self.assertEqual(summary["预估班次"], 12)
        self.assertTrue(all(r["期初"] == "1" for r in read(self.out, "次日既有减班承诺.csv")))
