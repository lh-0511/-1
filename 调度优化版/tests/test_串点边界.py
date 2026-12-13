import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from 串点边界 import analyze, boundaries, sensitivity
from 调度.文件 import read, write
from 调度.配置 import DATA


class TimeBoundaryTests(unittest.TestCase):
    def test_official_counts_and_common_calendar(self):
        rows, stations = boundaries()
        self.assertEqual(len(rows), 220)
        self.assertEqual(len(stations), 520)
        tight = [r for r in stations if r["组合"] == "S040104" and r["班次"] == "1"]
        self.assertEqual([r["附加卸毕分钟"] for r in tight], [0, 18, 41, 59])
        self.assertEqual(tight[-1]["卸毕余量分钟"], 31)
        summary = sensitivity(rows)
        actual = {
            r["时长分钟"]: (r["可行组合班次数"], r["全期可行开行次数"])
            for r in summary
            if r["试验"] == "统一额外延误"
        }
        for t, expected in {
            0: (220, 6000),
            31: (220, 6000),
            32: (218, 5940),
            45: (200, 5400),
            60: (160, 4200),
            74: (0, 0),
        }.items():
            self.assertEqual(actual[t], expected)
        relative = {
            r["时长分钟"]: r["可行组合班次数"] for r in summary if r["试验"] == "相对直达附加时长上限"
        }
        self.assertEqual((relative[0], relative[30], relative[60]), (0, 160, 220))

    def _fixture(self, root):
        combo = read(DATA, "02_串点候选.csv")[0]
        lines = [r for r in read(DATA, "01_线路班次.csv") if r["线路"] in combo["依次线路"].split("|")]
        write(root, "02_串点候选.csv", [combo])
        return lines

    def test_unavailable_candidates_preserved(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            lines = self._fixture(root)
            lines[0].update(备货完成分钟="361", 最晚卸毕分钟="450")
            lines.pop()
            write(root, "01_线路班次.csv", lines)
            rows, summary = analyze(root, root / "输出")
            self.assertEqual(len(rows), 2)
            self.assertIn("未备妥", rows[0]["不可用原因"])
            self.assertIn("卸毕超时", rows[0]["不可用原因"])
            self.assertIn("缺少同班", rows[1]["不可用原因"])
            self.assertTrue(all(r["可行组合班次数"] == 0 for r in summary))
            self.assertEqual(len(read(root / "输出", "候选边界.csv")), 2)
            with self.assertRaises(FileExistsError):
                analyze(root, root / "输出")

    def test_return_limit_and_disjoint_calendar(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            lines = self._fixture(root)
            for row in lines:
                if row["班次"] == "1":
                    row.update(班期="单日序" if row["线路"] == "R0101" else "双日序")
                else:
                    row.update(发车分钟="1203", 最晚卸毕分钟="1440")
            write(root, "01_线路班次.csv", lines)
            rows, _ = boundaries(root)
            self.assertEqual(rows[0]["不可用原因"], "无共同开行日")
            self.assertEqual(rows[1]["限制环节"], "返场")
            self.assertEqual(rows[1]["可再延误分钟"], 0)
            for row in lines:
                if row["班次"] == "2":
                    row.update(发车分钟="1204")
            write(root, "01_线路班次.csv", lines)
            rows, _ = boundaries(root)
            self.assertEqual(rows[1]["不可用原因"], "返场跨日")
