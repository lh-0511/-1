import unittest
from collections import defaultdict
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from 调度.串点配车 import templates
from 调度.回放 import replay
from 调度.复核 import result_days, verify
from 调度.择优复核 import recheck
from 调度.指标 import forecast_metrics
from 调度.数据 import load_inputs
from 调度.文件 import read, write
from 调度.汇总 import collect, fixed_baseline
from 调度.滚动决策 import Dispatcher, Network, published_for
from 调度.联合配载 import split_balanced
from 调度.计费 import plan
from 调度.配置 import DATA, POLICIES, RunConfig
from 调度.锁车核验 import _trips, audit_log


class Boundaries(unittest.TestCase):
    def test_days_and_tail(self):
        cfg = RunConfig(days=7)
        self.assertEqual(list(cfg.dates(6)), [6, 7])
        self.assertEqual(list(cfg.dates(7)), [7])
        for kwargs in (
            dict(days=6),
            dict(days=31),
            dict(window=1),
            dict(workers=0),
            dict(fleet_seconds=float("nan")),
        ):
            with self.assertRaises(ValueError):
                replace(cfg, **kwargs)

    def test_forecast_visibility(self):
        batches = {(d - lead, d): {} for d in range(1, 8) for lead in (1, 2)}
        self.assertEqual(set(published_for(batches, 3)), {(1, 3), (2, 3), (2, 4)})
        network = Network({}, {1: {}, 2: {}}, {1: {}, 2: {}}, (), 300)
        dispatcher = Dispatcher(network, POLICIES["完整模型"], RunConfig(), defaultdict(list))
        with self.assertRaisesRegex(ValueError, "未来信息"):
            dispatcher.plan(3, {}, batches, [])

    def test_empty_mape(self):
        self.assertTrue(
            all(r["线路日MAPE百分数"] == r["班次MAPE百分数"] == "" for r in forecast_metrics([]))
        )

    def test_reference_costs(self):
        self.assertEqual(plan(70, 120, 110000, 1).total, 121200)
        cases = [320, 300, 340, 380, 420, 300, 200]
        self.assertEqual(
            sum(plan(q, 120, 110000, n).total for q, n in zip(cases, [3, 3, 3, 4, 4, 3, 2])), 2420000
        )
        self.assertEqual(sum(plan(q, 120, 110000, 3).total for q in cases), 2761600)
        self.assertEqual(fixed_baseline(DATA, 30)["总成本元"], "8221701.80")

    def test_secondary_distribution(self):
        batch = split_balanced((180, 180), 3)
        self.assertEqual(batch, [(60, 60)] * 3)

    def test_official_input_scale(self):
        _, fleet, _, jobs = load_inputs(DATA, 30)
        self.assertEqual(sum(map(len, jobs.values())), 5400)
        self.assertEqual(sum(int(a["实际笼量"]) for group in jobs.values() for a, _ in group), 451230)
        self.assertEqual(sum(map(len, fleet.values())) * 30, 8400)


def make_small_case(target):
    """同一正式表结构，抽取一个中心三条线路、前七天做跨模块回归。"""
    target.mkdir()
    lines = {"R0101", "R0102", "R0108"}
    for f in DATA.glob("*.csv"):
        rows = read(DATA, f.name)
        if f.name.startswith("03_"):
            (target / f.name).write_text(",".join(rows[0]) + "\n", encoding="utf-8-sig")
            continue
        if f.name.startswith("02_"):
            rows = [r for r in rows if r["组合"] == "S010102"]
        elif f.name.startswith("06_"):
            rows = [r for r in rows if r["第1天初中心"] == "C01"]
        elif "线路" in rows[0]:
            rows = [r for r in rows if r["线路"] in lines]
        write(target, f.name, rows)


class ShortReplay(unittest.TestCase):
    def test_tie_break_audit_and_switch(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            data, old, new = root / "数据", root / "旧", root / "新"
            make_small_case(data)
            config = RunConfig(days=7, workers=1)
            before, _ = replay(data, "05", POLICIES["完整模型"], old, replace(config, tie_break=False))
            after, _ = replay(data, "05", POLICIES["完整模型"], new, config)
            self.assertFalse((old / "同价择优.csv").exists())
            self.assertEqual(before["总成本元"], after["总成本元"])
            self.assertEqual(read(old, "减班台账.csv"), read(new, "减班台账.csv"))
            routes, *_ = load_inputs(data, 7)
            direct, combos = templates(data, routes)
            paths = {**direct, **{(p.name, p.shift): p for group in combos.values() for p in group}}
            _, _, booked = _trips(new, paths)
            self.assertEqual(audit_log(old, paths)["检查班次组"], 0)
            self.assertGreater(audit_log(new, paths, booked)["检查班次组"], 0)
            self.assertEqual(audit_log(new, paths)["核验锁车组"], 24)
            self.assertGreater(recheck(data, "05", new)["压力核对班次"], 0)
            predictions = read(new, "逐班预测.csv")
            write(new, "逐班预测.csv", [{**predictions[0], "模型预测": "9999"}, *predictions[1:]])
            with self.assertRaisesRegex(ValueError, "预测快照复核不符"):
                recheck(data, "05", new)
            write(new, "逐班预测.csv", predictions)
            locks = read(new, "班次锁车.csv")
            write(new, "班次锁车.csv", locks + [locks[0]])
            with self.assertRaisesRegex(ValueError, "唯一性"):
                audit_log(new, paths)
            write(new, "班次锁车.csv", [{**locks[0], "占用辆数": "999"}, *locks[1:]])
            with self.assertRaisesRegex(ValueError, "锁车与实绩不符"):
                audit_log(new, paths)
            write(new, "班次锁车.csv", locks)
            rows = read(new, "同价择优.csv")
            write(new, "同价择优.csv", rows[1:])
            with self.assertRaisesRegex(ValueError, "覆盖不全"):
                audit_log(new, paths, booked)
            rows[0]["新各情景费用分"] = "1"
            write(new, "同价择优.csv", rows)
            with self.assertRaisesRegex(ValueError, "不同价"):
                audit_log(new, paths, booked)
            rows[0]["新各情景费用分"] = rows[0]["原各情景费用分"]
            rows[0]["压力笼量"] = "R0101=999"
            write(new, "同价择优.csv", rows)
            with self.assertRaisesRegex(ValueError, "压力货量"):
                recheck(data, "05", new)

    def test_seven_day_replay_and_tamper_detection(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "数据"
            make_small_case(data)
            folder = root / "完整模型" / "05档"
            s, m = replay(data, "05", POLICIES["完整模型"], folder, RunConfig(days=7, workers=1))
            self.assertEqual(s["有效班次"], 42)
            self.assertEqual(s["时效达成率"], "100.00%")
            self.assertEqual(result_days(folder), 7)
            self.assertEqual(len(read(folder, "车辆逐日.csv")), 7 * 28)
            self.assertEqual(len(read(folder, "逐班决策.csv")), 42)
            self.assertTrue(
                all(int(x["段上笼数"]) <= int(x["容量"]) for x in read(folder, "逐段载笼.csv"))
            )
            self.assertEqual(len(collect(root, data)), 1)
            proof = verify(data, folder, 7)
            self.assertEqual(
                (proof["班次"], proof["整笼"], proof["逐车日"]), (42, s["清运笼量"], 7 * 28)
            )
            self.assertEqual(proof["复算总成本元"], s["总成本元"])
            with self.assertRaises(FileExistsError):
                replay(data, "05", POLICIES["完整模型"], folder, RunConfig(days=7))
            trips = read(folder, "车趟实绩.csv")
            trips[0]["起运笼量"] = "9999"
            write(folder, "车趟实绩.csv", trips)
            with self.assertRaisesRegex(ValueError, "实绩站序"):
                verify(data, folder, 7)
