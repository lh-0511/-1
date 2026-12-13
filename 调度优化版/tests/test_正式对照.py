"""正式对照的输入一致性、时点和差额方向。不执行全月求解。"""

import json
import unittest
from dataclasses import asdict
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import 赛题实验 as experiment
from 调度.文件 import read, write
from 调度.汇总 import _audit_windows
from 调度.配置 import DEFAULT_DAYS, POLICIES


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        self.expected = {
            (3, "A", "1", 2): ("30T", 130, 100),
            (3, "A", "1", 1): ("30T", 95, 100),
            (3, "A", "2", 2): ("30T", 60, 60),
            (3, "A", "2", 1): ("30T", 65, 60),
        }
        self.rows = [
            dict(
                目标日=str(d),
                决策日=str(d - lead),
                最晚历史日="",
                线路=line,
                班次=s,
                提前天数=str(lead),
                车型=kind,
                发布预测=str(raw),
                实际笼量=str(actual),
                模型预测=str(raw),
            )
            for (d, line, s, lead), (kind, raw, actual) in self.expected.items()
        ]

    def test_raw_values_unchanged_for_both_leads(self):
        _, stats = experiment._validate_forecasts(self.rows, self.expected, "原始预测")
        self.assertEqual(len(stats), 4)
        self.assertEqual(stats[0]["线路日MAPE百分数"], 0)
        self.assertGreater(stats[0]["班次MAPE百分数"], 0)
        for i in (0, 1):
            with self.subTest(lead=self.rows[i]["提前天数"]):
                altered = self.rows.copy()
                altered[i] = {**altered[i], "模型预测": "110"}
                with self.assertRaisesRegex(ValueError, "原始预测组改动"):
                    experiment._validate_forecasts(altered, self.expected, "原始预测")

    def test_duplicate_missing_or_wrong_input(self):
        for records in (
            self.rows[:-1],
            [*self.rows, self.rows[0]],
            [{**self.rows[0], "发布预测": "131"}, *self.rows[1:]],
            [{**self.rows[0], "实际笼量": "90"}, *self.rows[1:]],
        ):
            with self.assertRaises(ValueError):
                experiment._validate_forecasts(records, self.expected, "完整模型")

    def test_four_forecast_policies(self):
        with (
            TemporaryDirectory() as td,
            patch.object(experiment, "_expected_forecasts", return_value=self.expected),
        ):
            root = Path(td)
            for model in experiment.MODELS:
                folder = root / model / "05档"
                folder.mkdir(parents=True)
                manifest = {
                    "运行配置": {"days": DEFAULT_DAYS},
                    "误差档": "05",
                    "策略": asdict(POLICIES[model]),
                }
                (folder / "运行配置.json").write_text(json.dumps(manifest), encoding="utf8")
                rows = self.rows.copy()
                if model != "原始预测":
                    rows[1] = {**rows[1], "模型预测": "101"}
                write(folder, "逐班预测.csv", rows)
                write(
                    folder, "预测误差.csv", experiment._validate_forecasts(rows, self.expected, model)[1]
                )
                write(folder, "情景审计.csv", [self._snapshot(model)])
            self.assertEqual(len(experiment._check_level(root, "05")), 16)
            write(
                root / "原始预测" / "05档",
                "情景审计.csv",
                [{**self._snapshot("原始预测"), "每分支需求数": "2"}],
            )
            with self.assertRaisesRegex(ValueError, "额外"):
                experiment._check_level(root, "05")
            write(root / "仅直达" / "05档", "逐班预测.csv", self.rows)
            with self.assertRaisesRegex(ValueError, "预测不同"):
                experiment._check_level(root, "05")

    @staticmethod
    def _snapshot(name):
        return dict(
            预测方式=POLICIES[name].mode,
            目标日=3,
            决策日=2,
            提前天数=1,
            当晚可用发布日="1|2",
            常态参考用于本目标日=0,
            历史实绩样本数=0,
            更新分支数=1,
            每分支需求数="1",
        )

    def test_release_only_cannot_access_actuals_or_extra_batches(self):
        row = self._snapshot("仅预测流")
        for change in (
            dict(历史实绩样本数=1),
            dict(常态参考用于本目标日=1),
            dict(当晚可用发布日="1|2|3"),
        ):
            with self.assertRaises(ValueError):
                experiment._check_history([{**row, **change}], "仅预测流")
        self.rows[0]["最晚历史日"] = "2"
        with self.assertRaisesRegex(ValueError, "未来历史"):
            experiment._validate_forecasts(self.rows, self.expected, "完整模型")

    def test_more_expensive_is_negative_saving(self):
        common = dict(
            固定基准元=Decimal(150),
            较固定节省元=Decimal(40),
            较固定节省百分数=26.667,
            时效达成率="100.00%",
            自有起运装载率="0.8",
            回放及复核秒=100,
            达到下界窗口数=10,
            窗口总数=12,
            串点趟=0,
            串点零卸站次=0,
            串点一笼站次=0,
        )
        cases = {
            (name, "05"): dict(**common, 总成本元=Decimal(amount), 五分钟内=int(name != "原始预测"))
            for name, amount in (
                ("完整模型", 110),
                ("原始预测", 100),
                ("仅直达", 140),
                ("仅预测流", 108),
            )
        }
        rec = experiment._compare_level("05", cases, Decimal(85))
        self.assertEqual(rec["较原始预测节省元"], -10)
        self.assertEqual(rec["较原始预测节省百分数"], -10)
        self.assertEqual(rec["较仅预测流节省元"], -2)
        self.assertEqual(rec["较仅预测流节省百分数"], Decimal("-1.852"))
        self.assertEqual(rec["四案均在五分钟内"], 0)

    def test_twelve_case_export(self):
        base = dict(
            回放天数=DEFAULT_DAYS,
            有效班次=2,
            清运笼量=160,
            自有起运装载率=0.83,
            自有运费元=100,
            外包运费元=10,
            欠装费元=8,
            处置费元=10,
            调拨费元=2,
            总成本元=130,
        )
        detail = dict(
            固定基准元=130,
            较固定节省元=30,
            较固定节省百分数=23.077,
            时效达成率="100.00%",
            回放及复核秒=40,
            五分钟内=1,
            最大窗口差额元=0,
            达到下界窗口数=10,
            窗口总数=10,
            串点趟=0,
            串点零卸站次=0,
            串点一笼站次=0,
        )
        records = [
            {**base, **detail, "方案": model, "档": level, "总成本元": Decimal(100)}
            for model in experiment.MODELS
            for level in experiment.LEVELS
        ]

        def metrics(root, level):
            _, rows = experiment._validate_forecasts(self.rows, self.expected, "原始预测")
            return [
                dict(误差档=level + "%", 方案=name, **row) for name in experiment.MODELS for row in rows
            ]

        with (
            TemporaryDirectory() as tmp,
            patch.object(experiment, "_check_level", side_effect=metrics),
            patch.object(experiment, "collect", return_value=records),
            patch.object(experiment, "lower_bound", return_value=8000),
        ):
            root = Path(tmp)
            write(root, "固定基准.csv", [base])
            self.assertEqual(len(experiment.compare(root)), 3)
            self.assertEqual(len(read(root, "五项费用.csv")), 13)
            self.assertEqual(len(read(root, "预测误差对照.csv")), 48)
            self.assertIn("原始预测", (root / "实验报告.md").read_text(encoding="utf8"))

    def test_audit_detects_future_updates_and_duplicate_days(self):
        hist = [
            dict(决策日=d, 目标日=t, 历史日=days)
            for d, t, days in ((1, 2, ""), (1, 3, "1"), (2, 3, "1|2"))
        ]
        windows = [
            dict(决策日=i, 车型="30T", 全窗口可调预计元="20.0", 全窗口可调下界元=amount)
            for i, amount in ((1, "19.8"), (2, "20.0"))
        ]
        self.assertEqual(_audit_windows(hist, windows, 3, {"30T"}), (1, Decimal("0.2")))
        with self.assertRaisesRegex(ValueError, "窗口覆盖"):
            _audit_windows(hist, [windows[0]] * 2, 3, {"30T"})
        hist[1]["历史日"] = "2"
        with self.assertRaisesRegex(ValueError, "尚未揭示"):
            _audit_windows(hist, windows, 3, {"30T"})
