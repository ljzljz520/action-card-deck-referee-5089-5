"""有界随机源与洗牌。

洗牌只依赖 BoundedRandomSource.next_bounded(upper) -> [0, upper)，
生产/界面使用确定性种子源（可复现），回归测试使用脚本源推导期望值。
"""
from __future__ import annotations

from typing import Protocol


class BoundedRandomSource(Protocol):
    def next_bounded(self, upper: int) -> int:
        """返回 0 <= result < upper 的有界整数。"""
        ...


class SeededRng:
    """mulberry32 确定性随机源；同一 seed 的洗牌结果完全可复现。"""

    def __init__(self, seed: int):
        self.seed = int(seed) & 0xFFFFFFFF
        self._state = self.seed
        self.calls = 0

    def _next_u32(self) -> int:
        self._state = (self._state + 0x6D2B79F5) & 0xFFFFFFFF
        t = self._state
        t = ((t ^ (t >> 15)) * (t | 1)) & 0xFFFFFFFF
        t ^= (t + ((t ^ (t >> 7)) * (t | 61))) & 0xFFFFFFFF
        return (t ^ (t >> 14)) & 0xFFFFFFFF

    def next_bounded(self, upper: int) -> int:
        if upper <= 0:
            raise ValueError("next_bounded 的上界必须为正整数")
        self.calls += 1
        return self._next_u32() % upper


class ScriptedRng:
    """按预设脚本依次吐出有界整数，供回归用例手工推导洗牌次序。"""

    def __init__(self, values: list[int], name: str = "scripted"):
        self.values = list(values)
        self.idx = 0
        self.calls = 0
        self.name = name

    def next_bounded(self, upper: int) -> int:
        if upper <= 0:
            raise ValueError("next_bounded 的上界必须为正整数")
        if self.idx >= len(self.values):
            raise RuntimeError(
                f"ScriptedRng({self.name}) 脚本已耗尽：还需要第 {self.calls + 1} 个随机值"
            )
        value = self.values[self.idx]
        self.idx += 1
        self.calls += 1
        if not (0 <= value < upper):
            raise ValueError(f"脚本值 {value} 不满足 0 <= v < {upper}")
        return value

    @property
    def remaining(self) -> int:
        return len(self.values) - self.idx


def fisher_yates(ids: list[str], rng: BoundedRandomSource) -> tuple[list[str], list[dict]]:
    """Fisher–Yates 洗牌。

    从末尾向前，对位置 i 抽取 j = rng.next_bounded(i+1) 并交换。
    返回 (新次序, 交换轨迹)；轨迹按 i 从 n-1 到 1 的发生顺序记录。
    长度为 0/1 时不调用随机源。
    """
    order = list(ids)
    picks: list[dict] = []
    for i in range(len(order) - 1, 0, -1):
        j = rng.next_bounded(i + 1)
        picks.append({"i": i, "j": j})
        order[i], order[j] = order[j], order[i]
    return order, picks
