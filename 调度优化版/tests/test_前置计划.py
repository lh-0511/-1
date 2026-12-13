"""前置发运计划只允许读取锁定台账和线路模板。"""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from 调度.指标 import dispatch_details, dispatch_plan, forecast_metrics
from 调度.文件 import read, write


class PlanTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.routes = {
            (k, "1"): dict(中心="C01", 车型="30T", 预排自有车=1, 发车分钟=360, 最晚卸毕分钟=600)
            for k in ("A", "B", "C", "D")
        }
        tags = {"A": "保留直达", "B": "取消转串点", "C": "取消转外包", "D": "保留直达"}
        commitments = [dict(锁定日=1, 目标日=3, 线路=k, 班次=1, 承诺=tag) for k, tag in tags.items()]
        commitments.append(dict(锁定日=0, 目标日=1, 线路="A", 班次=1, 承诺="保留直达"))
        write(self.folder, "减班台账.csv", commitments)
        bookings = [
            dict(锁定日=2, 目标日=3, 路线=name, 班次=1, 趟数=count, 依次线路=lines)
            for name, count, lines in (
                ("A", 2, "A"),
                ("D", 1, "D"),
                ("S1", 2, "A|B|C"),
                ("S2", 1, "B|D"),
            )
        ]
        bookings.append(dict(锁定日=0, 目标日=1, 路线="A", 班次=1, 趟数=1, 依次线路="A"))
        write(self.folder, "路线承诺.csv", bookings)

    def test_pre_dispatch_only_uses_commitments(self):
        dispatch_plan(self.folder, self.routes)
        plan = read(self.folder, "线路发运计划.csv")
        self.assertEqual(len(plan), 5)
        a, b, c, d, opening = plan
        self.assertEqual((a["日期"], a["计划发车时刻"]), ("2026-11-04", "06:00"))
        self.assertEqual((a["减班锁定日"], a["增车与路线锁定日"]), ("1", "2"))
        self.assertEqual((opening["日期"], opening["增车与路线锁定日"]), ("2026-11-02", "0"))
        self.assertEqual((a["保留原直达趟"], a["追加直达趟"], a["锁定直达趟"]), ("1", "1", "2"))
        self.assertEqual([x["直达动作"] for x in plan], ["提频", "减车", "减车", "维持", "维持"])
        self.assertEqual((b["减少直达趟"], b["直达趟数变化"]), ("1", "-1"))
        self.assertEqual((b["串点共享到访趟"], b["串点明细_路线及趟数"]), ("3", "S1=2|S2=1"))
        self.assertEqual((c["串点共享到访趟"], c["可接运串点趟"]), ("2", "0"))
        self.assertEqual(d["可接运串点趟"], "1")
        self.assertFalse(any("实际" in col or "外包" in col or "卸笼" in col for col in a))

    def test_details_publishes_the_same_plan_with_different_realizations(self):
        dispatch_plan(self.folder, self.routes)
        expected = (self.folder / "线路发运计划.csv").read_bytes()
        for q in (10, 40):
            write(
                self.folder,
                "车趟实绩.csv",
                [
                    dict(
                        日序=3,
                        班次=1,
                        依次线路="C",
                        各站卸笼=q,
                        各站卸毕分钟=500,
                        起运笼量=q,
                        方式="外包",
                        车型="30T",
                        车辆="",
                        趟号=1,
                        路线="C",
                    )
                ],
            )
            write(
                self.folder,
                "逐班接运.csv",
                [dict(日序=3, 班次=1, 线路="C", 实际笼量=q, 承诺="取消转外包")],
            )
            dispatch_details(self.folder, self.routes)
            self.assertEqual((self.folder / "线路发运计划.csv").read_bytes(), expected)

    def test_late_lock_is_rejected(self):
        records = read(self.folder, "路线承诺.csv")
        records[0]["锁定日"] = "3"
        write(self.folder, "路线承诺.csv", records)
        with self.assertRaisesRegex(ValueError, "路线锁定日"):
            dispatch_plan(self.folder, self.routes)

    def test_mape_sample_counts_by_aggregation_level(self):
        rows = [
            dict(
                提前天数=1,
                目标日=1,
                线路=line,
                班次=slot,
                车型="30T",
                实际笼量=q,
                发布预测=p,
                模型预测=q,
            )
            for line, slot, q, p in (
                ("A", 1, 100, 50),
                ("A", 2, 100, 150),
                ("B", 1, 0, 1),
                ("C", 1, 0, 10),
                ("C", 2, 100, 90),
            )
        ]
        published, model, *no_data = forecast_metrics(rows)
        for r in (published, model):
            self.assertEqual((r["班次MAPE有效样本数"], r["线路日MAPE有效样本数"]), (3, 2))
            self.assertEqual(r["线路日MAPE百分数"], 0)
        self.assertAlmostEqual(published["班次MAPE百分数"], 110 / 3)
        for r in no_data:
            self.assertEqual((r["班次MAPE有效样本数"], r["线路日MAPE有效样本数"]), (0, 0))
            self.assertEqual((r["班次MAPE百分数"], r["线路日MAPE百分数"]), ("", ""))
