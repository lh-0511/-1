"""方案只控制算法。回放长度与资源限制由运行配置单独控制。"""

from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "数据"
DEFAULT_DAYS = 30
LEVELS = ("05", "10", "20")


@dataclass(frozen=True)
class Policy:
    mode: str = "rolling"
    demand_tree: bool = True
    reduction_tree: bool = True
    moves: bool = True
    combos: bool = True
    move_days: int = 7
    nominal_days: int = 4
    overlap: bool = True
    compact: bool = True
    enhanced: bool = False


POLICIES = {
    "联合优化": Policy(enhanced=True),
    "联合优化禁调": Policy(enhanced=True, moves=False),
    "仅直达优化": Policy(enhanced=True, combos=False),
    "仅直达优化禁调": Policy(enhanced=True, combos=False, moves=False),
    "原始预测优化": Policy(mode="raw", demand_tree=False, reduction_tree=False, enhanced=True),
    "原始预测优化禁调": Policy(mode="raw", demand_tree=False, reduction_tree=False, enhanced=True, moves=False),
    "完整模型": Policy(),
    "仅预测流": Policy(mode="releases"),
    "双版均值": Policy(mode="mean", demand_tree=False, reduction_tree=False),
    "原始预测": Policy(mode="raw", demand_tree=False, reduction_tree=False),
    "仅分区报价": Policy(overlap=False),
    "仅直达": Policy(combos=False),
    "禁止调拨": Policy(moves=False),
    "点预测减班": Policy(reduction_tree=False),
    "两时点预测": Policy(demand_tree=False, reduction_tree=False),
    "仅两日试排调拨": Policy(move_days=2),
}


@dataclass(frozen=True)
class RunConfig:
    days: int = DEFAULT_DAYS
    window: int = 7
    fleet_seconds: float = 20.0
    workers: int = 4
    tie_break: bool = True

    def __post_init__(self):
        from math import isfinite

        if not 7 <= self.days <= DEFAULT_DAYS:
            raise ValueError("回放天数须为 7 至 30")
        if not 2 <= self.window <= self.days:
            raise ValueError("展望窗口至少覆盖加车和减车两天，且不超过回放期")
        if not isfinite(self.fleet_seconds) or self.fleet_seconds <= 0 or self.workers < 1:
            raise ValueError("求解时限和配载线程数必须为正")

    def dates(self, day):
        return range(day, min(day + self.window, self.days + 1))


__all__ = ["DATA", "DEFAULT_DAYS", "LEVELS", "POLICIES", "ROOT", "Policy", "RunConfig"]
