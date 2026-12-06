"""“弃牌触发洗牌的小牌堆”场景定义。

每个场景都是一个尽量小的可复现牌局：显式给出含重复印刷牌的原始牌面
序列、各容器初始布局和默认脚本。回归用例与图形界面共用同一份定义，
保证“根据小牌堆推导期望值”与应用行为一致。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .model import Card, GameState, instantiate_faces


@dataclass(frozen=True)
class ScenarioSpec:
    key: str
    title: str
    brief: str
    seed: int
    faces: tuple[int, ...]
    layout: dict[str, tuple[str, ...]]
    steps: tuple[dict[str, Any], ...]
    compare_seed_b: int = 202
    compare_draw_a: int = 3
    compare_draw_b: int = 4
    legacy: bool = False

    def meta(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "title": self.title,
            "brief": self.brief,
            "seed": self.seed,
            "faces": list(self.faces),
            "steps": list(self.steps),
            "legacy": self.legacy,
            "compare_defaults": {
                "seed_a": self.seed,
                "seed_b": self.compare_seed_b,
                "draw_n_a": self.compare_draw_a,
                "draw_n_b": self.compare_draw_b,
            },
        }


SCENARIOS: dict[str, ScenarioSpec] = {
    "small_reshuffle": ScenarioSpec(
        key="small_reshuffle",
        title="小牌堆·双同名牌洗回核对",
        brief=(
            "8 个实例：牌库 3、P1 手牌 1、桌面 1（掩护 F07#0）、"
            "弃牌 2（含同名掩护 F07#1 与打击 F01#0）、移出游戏 1（爆破 F09#0）。"
            "连抽 4 张，第 4 张时牌库耗尽，只洗回弃牌堆中已结算的 2 张；"
            "按实例核对桌面的 F07#0 始终在场且没有第二份。"
        ),
        seed=7,
        faces=(1, 2, 3, 4, 5, 7, 7, 9),
        layout={
            "draw": ("F03#0", "F04#0", "F02#0"),
            "discard": ("F07#1", "F01#0"),
            "table": ("F07#0",),
            "exile": ("F09#0",),
            "hand:P1": ("F05#0",),
            "hand:P2": (),
        },
        steps=(
            {"op": "draw", "player": "P1", "n": 4, "reason": "小牌堆回归脚本：连抽 4 张"},
        ),
        compare_seed_b=2026,
        compare_draw_a=4,
        compare_draw_b=5,
    ),
    "window_flow": ScenarioSpec(
        key="window_flow",
        title="窗口操作·先弃置再抽牌",
        brief=(
            "牌库为空，弃牌堆仅 1 张 F07#1（与桌面 F07#0 同名）。"
            "在窗口把 P1 手牌 F01#0 直接放入弃牌堆，再抽 1 张："
            "此时牌库耗尽，洗回的是两张均已结算的弃牌，流转清单留在操作区旁。"
        ),
        seed=42,
        faces=(1, 7, 7, 9, 2),
        layout={
            "draw": (),
            "discard": ("F07#1",),
            "table": ("F07#0",),
            "exile": ("F09#0",),
            "hand:P1": ("F01#0",),
            "hand:P2": ("F02#0",),
        },
        steps=(
            {"op": "discard", "iid": "F01#0", "player": "P1", "reason": "窗口直接将卡放入弃堆"},
            {"op": "draw", "player": "P1", "n": 1, "reason": "放入弃堆后抽牌"},
        ),
        compare_seed_b=43,
        compare_draw_a=1,
        compare_draw_b=2,
    ),
    "single_discard": ScenarioSpec(
        key="single_discard",
        title="弃堆缩成一张·逐容器对照",
        brief=(
            "弃牌堆刻意缩成唯一一张 F07#1；桌面有同名 F07#0；"
            "牌库为空。抽 1 张触发洗回，洗牌池只有一张牌（不消耗随机源），"
            "重洗后对照每个实例到底在哪个容器。"
        ),
        seed=11,
        faces=(2, 7, 7, 9),
        layout={
            "draw": (),
            "discard": ("F07#1",),
            "table": ("F07#0",),
            "exile": ("F09#0",),
            "hand:P1": ("F02#0",),
            "hand:P2": (),
        },
        steps=(
            {"op": "draw", "player": "P1", "n": 1, "reason": "单张弃牌洗回后抽牌"},
        ),
        compare_seed_b=12,
        compare_draw_a=1,
        compare_draw_b=2,
    ),
    "mid_draw": ScenarioSpec(
        key="mid_draw",
        title="抽牌途中耗尽牌库",
        brief=(
            "牌库仅 1 张 F03#0，弃牌堆 2 张（F07#1、F01#0），桌面有同名 F07#0。"
            "连抽 3 张：第 1 张消耗牌库，第 2 张途中耗尽并洗回弃牌，"
            "第 3 张来自洗回后的牌库。每一步后各区域合计张数恒定为 8。"
        ),
        seed=101,
        faces=(3, 7, 7, 1, 5, 6, 9, 8),
        layout={
            "draw": ("F03#0",),
            "discard": ("F07#1", "F01#0"),
            "table": ("F07#0",),
            "exile": ("F09#0",),
            "hand:P1": ("F05#0", "F06#0"),
            "hand:P2": ("F08#0",),
        },
        steps=(
            {"op": "draw", "player": "P1", "n": 3, "reason": "抽牌途中耗尽牌库"},
        ),
        compare_seed_b=202,
        compare_draw_a=3,
        compare_draw_b=4,
    ),
    "strategy_lab": ScenarioSpec(
        key="strategy_lab",
        title="分阶段 vs 整次事务",
        brief=(
            "复合行动“连抽 2 张，再弃置 F05#0”。分阶段结算时，第 2 张抽牌"
            "触发洗回，池里只有当时已在弃牌堆的 F07#1；F05#0 在之后的弃置"
            "阶段才结算。整次事务对照模式会把本事务尚未结算的 F05#0 提前并入"
            "洗回池，流转清单与最终容器因此不同——并排核对即可看到差异。"
        ),
        seed=1,
        faces=(3, 7, 7, 5, 9),
        layout={
            "draw": ("F03#0",),
            "discard": ("F07#1",),
            "table": ("F07#0",),
            "exile": ("F09#0",),
            "hand:P1": ("F05#0",),
            "hand:P2": (),
        },
        steps=(
            {"op": "draw", "player": "P1", "n": 2, "reason": "复合行动·抽牌段"},
            {"op": "discard", "iid": "F05#0", "player": "P1", "reason": "复合行动·随后弃置"},
        ),
        compare_seed_b=2,
        compare_draw_a=2,
        compare_draw_b=3,
    ),
    "legacy_seq": ScenarioSpec(
        key="legacy_seq",
        title="旧版小牌堆·按旧序号迁移重印牌",
        brief=(
            "旧版只按牌面序号布局：本该是弃牌堆唯一一张掩护序列 F07a（旧序号 7）、"
            "桌面一张掩护 F07b（旧序号 7）；再加牌库四张（F03、F04、F02、F01）、"
            "P1 手牌 F05、P2 手牌 F06、移出游戏 F09，合计 9 个实例。"
            "旧版弃牌堆与桌面各一张同号 7，仅凭序号无法判定哪张是重印牌的重印副本。"
            "迁移时用『先按手牌区域识别实例』（弃牌堆那唯一副本能按区域识别），"
            "抽牌历史证据不足，桌面那张显式未定，绝不交换两位私人持有者；"
            "『借历史抽牌事件恢复归属』在无历史时同样无法定案。"
            "在虚拟桌面显示旧序号迁移结果、未定标记，以及到原字段的对应关系。"
        ),
        seed=7,
        faces=(1, 2, 3, 4, 5, 6, 7, 7, 9),
        layout={
            "draw": ("F01#0", "F02#0", "F03#0", "F04#0"),
            "discard": ("F07#0",),
            "table": ("F07#1",),
            "exile": ("F09#0",),
            "hand:P1": ("F05#0",),
            "hand:P2": ("F06#0",),
        },
        steps=(
            {"op": "draw", "player": "P1", "n": 5, "reason": "旧版牌库抽到耗尽后弃牌洗回"},
        ),
        legacy=True,
        compare_seed_b=8,
        compare_draw_a=5,
        compare_draw_b=6,
    ),
}

DEFAULT_SCENARIO = "small_reshuffle"


def get_scenario(key: str) -> ScenarioSpec:
    if key not in SCENARIOS:
        raise KeyError(f"未知小牌堆场景：{key!r}，可选 {sorted(SCENARIOS)}")
    return SCENARIOS[key]


def build_state(spec: ScenarioSpec) -> GameState:
    cards, order_iids = instantiate_faces(list(spec.faces))
    state = GameState(
        cards=cards,
        original_faces=list(spec.faces),
        original_iids=order_iids,
        scenario_key=spec.key,
    )
    for container, iids in spec.layout.items():
        for iid in iids:
            if iid not in cards:
                raise ValueError(f"场景 {spec.key} 布局引用了不存在的实例 {iid}")
        if container == "draw":
            state.draw = list(iids)
        elif container == "discard":
            state.discard = list(iids)
        elif container == "table":
            state.table = list(iids)
        elif container == "exile":
            state.exile = list(iids)
        elif container.startswith("hand:"):
            player = container.split(":", 1)[1]
            state.hands[player] = list(iids)
        else:
            raise ValueError(f"未知容器键：{container}")
    state.hands.setdefault("P1", [])
    state.hands.setdefault("P2", [])
    issues = state.validate()
    if issues:
        raise RuntimeError(f"场景 {spec.key} 初始布局不满足不变量：{issues}")
    return state


def steps_with_draw_n(steps: list[dict[str, Any]], n: int) -> list[dict[str, Any]]:
    """只替换脚本中第一个 draw 步骤的张数（用于“只改一处输入”对照）。"""
    replaced = False
    out: list[dict[str, Any]] = []
    for step in steps:
        new_step = dict(step)
        if not replaced and step.get("op") == "draw":
            new_step["n"] = int(n)
            replaced = True
        out.append(new_step)
    if not replaced:
        out.append({"op": "draw", "player": "P1", "n": int(n)})
    return out
