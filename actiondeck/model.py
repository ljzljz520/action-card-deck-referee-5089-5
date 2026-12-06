"""行动牌堆核心域模型。

每张物理牌都是一个唯一实例（Card.iid），即使两张牌印刷牌面编号相同
（同名重复印刷牌）也是两个独立实例。容器（区域）之间互斥，任何时刻
每个实例恰好位于一个容器中，因此“各区域合计张数”恒等于实例总数。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

DEFAULT_FACE_NAMES: dict[int, str] = {
    1: "打击",
    2: "防御",
    3: "侦查",
    4: "治疗",
    5: "突袭",
    6: "休整",
    7: "掩护",
    8: "疾行",
    9: "爆破",
    10: "支援",
    11: "伏击",
    12: "断后",
}


def face_name(face: int, catalog: Optional[dict[int, str]] = None) -> str:
    if catalog and face in catalog:
        return catalog[face]
    return DEFAULT_FACE_NAMES.get(int(face), f"行动牌·{int(face):02d}")


def species_of(face: int) -> str:
    """稳定牌种标识：只取决于“这张牌是什么”，与第几次印刷无关。"""
    return f"sp-{int(face):02d}"


def instance_of(face: int, print_index: int) -> str:
    """稳定实例标识：同一牌种的每次印刷（重复印刷牌）互不相同。"""
    return f"in-{int(face):02d}-{int(print_index)}"


class Zone(str, Enum):
    DRAW = "draw"        # 牌库（抽牌堆）：列表末尾为牌顶
    DISCARD = "discard"  # 弃牌堆：列表末尾为最近弃置的牌（牌顶）
    TABLE = "table"      # 桌面 / 在场：公开区
    EXILE = "exile"      # 移出游戏区：与弃置区独立，永不参与洗回
    HAND = "hand"        # 手牌：按玩家持有


ZONE_LABELS: dict[Zone, str] = {
    Zone.DRAW: "牌库",
    Zone.DISCARD: "弃牌堆",
    Zone.TABLE: "桌面",
    Zone.EXILE: "移出游戏区",
    Zone.HAND: "手牌",
}


def key_of(zone: Zone, player: Optional[str] = None) -> str:
    """容器的稳定键，用于流转清单与存档。"""
    if zone is Zone.HAND:
        return f"hand:{player or 'P1'}"
    return zone.value


def key_label(key: Optional[str]) -> str:
    if key is None:
        return "牌面序列"
    if key.startswith("hand:"):
        return f"手牌·{key.split(':', 1)[1]}"
    return {
        "draw": "牌库",
        "discard": "弃牌堆",
        "table": "桌面",
        "exile": "移出游戏区",
    }.get(key, key)


@dataclass(frozen=True)
class Card:
    iid: str                 # 实例唯一编号，如 F07#0 / F07#1
    face: int                # 牌面编号（印刷序号），同名牌相同
    name: str                # 牌面名称
    print_index: Optional[int] = None  # 同一牌面第几张重复印刷（从 0 起）；证据不足时为 None

    @property
    def badge(self) -> str:
        # 实例序号未定时沿用旧标识（旧 iid 本身即含原字段的牌面序号），
        # 既可显示又保留可追到原字段的对应关系。
        if self.print_index is None:
            return self.iid
        return f"F{self.face:02d}#{self.print_index}"

    @property
    def species(self) -> str:
        """稳定牌种（与印刷批次无关）。"""
        return species_of(self.face)

    @property
    def instance(self) -> Optional[str]:
        """稳定实例标识；实例序号未定时明确返回 None。"""
        if self.print_index is None:
            return None
        return instance_of(self.face, self.print_index)


def instantiate_faces(
    faces: list[int],
    catalog: Optional[dict[int, str]] = None,
    names: Optional[dict[int, str]] = None,
) -> tuple[dict[str, Card], list[str]]:
    """把只给牌面编号的序列展开为带独立实例号的牌。

    序列中重复出现的同一牌面会得到不同实例（F07#0、F07#1 …）。
    返回 (iid -> Card, 按输入顺序排列的 iid 列表)。
    """
    name_catalog = dict(DEFAULT_FACE_NAMES)
    if catalog:
        name_catalog.update(catalog)
    if names:
        name_catalog.update(names)

    cards: dict[str, Card] = {}
    order: list[str] = []
    counters: dict[int, int] = {}
    for face in faces:
        face = int(face)
        idx = counters.get(face, 0)
        counters[face] = idx + 1
        iid = f"F{face:02d}#{idx}"
        cards[iid] = Card(iid=iid, face=face, name=face_name(face, name_catalog), print_index=idx)
        order.append(iid)
    return cards, order


@dataclass
class GameState:
    cards: dict[str, Card] = field(default_factory=dict)
    draw: list[str] = field(default_factory=list)
    discard: list[str] = field(default_factory=list)
    table: list[str] = field(default_factory=list)
    exile: list[str] = field(default_factory=list)
    hands: dict[str, list[str]] = field(default_factory=lambda: {"P1": [], "P2": []})
    round_no: int = 1
    phase: str = "setup"
    original_faces: list[int] = field(default_factory=list)
    original_iids: list[str] = field(default_factory=list)
    scenario_key: str = "custom"
    migratable: bool = False
    migration: dict = field(default_factory=dict)

    def hand(self, player: str) -> list[str]:
        return self.hands.setdefault(player, [])

    def location(self, iid: str) -> tuple[Optional[Zone], Optional[str]]:
        if iid in self.draw:
            return Zone.DRAW, None
        if iid in self.discard:
            return Zone.DISCARD, None
        if iid in self.table:
            return Zone.TABLE, None
        if iid in self.exile:
            return Zone.EXILE, None
        for player, ids in self.hands.items():
            if iid in ids:
                return Zone.HAND, player
        return None, None

    def location_key(self, iid: str) -> Optional[str]:
        zone, player = self.location(iid)
        return key_of(zone, player) if zone is not None else None

    def zone_counts(self) -> dict[str, int]:
        counts = {
            Zone.DRAW.value: len(self.draw),
            Zone.DISCARD.value: len(self.discard),
            Zone.TABLE.value: len(self.table),
            Zone.EXILE.value: len(self.exile),
        }
        for player, ids in self.hands.items():
            counts[f"hand:{player}"] = len(ids)
        return counts

    def total_instances(self) -> int:
        return len(self.cards)

    def validate(self) -> list[str]:
        """恒等不变量校验：每个实例恰好存在于一个容器，且无未知实例。"""
        issues: list[str] = []
        seen: dict[str, str] = {}
        placements: list[tuple[str, Optional[str], list[str]]] = [
            ("draw", None, self.draw),
            ("discard", None, self.discard),
            ("table", None, self.table),
            ("exile", None, self.exile),
        ]
        for player, ids in self.hands.items():
            placements.append((f"hand:{player}", player, ids))

        for key, _player, ids in placements:
            for iid in ids:
                if iid not in self.cards:
                    issues.append(f"未知实例 {iid} 出现在容器 {key}")
                elif iid in seen:
                    issues.append(f"实例 {iid} 同时位于 {seen[iid]} 与 {key}")
                else:
                    seen[iid] = key

        for iid in self.cards:
            if iid not in seen:
                issues.append(f"实例 {iid} 不属于任何容器")
        return issues

    def container_map(self) -> list[dict]:
        """逐牌容器对照（含容器内位置，牌顶/队首为 position=0）。"""
        rows: list[dict] = []
        specs: list[tuple[str, Optional[str], list[str], bool]] = [
            ("draw", None, list(reversed(self.draw)), True),
            ("discard", None, list(reversed(self.discard)), True),
            ("table", None, self.table, False),
            ("exile", None, self.exile, False),
        ]
        for player, ids in self.hands.items():
            specs.append((f"hand:{player}", player, ids, False))

        for key, player, display_ids, _top_first in specs:
            for position, iid in enumerate(display_ids):
                card = self.cards.get(iid)
                rows.append({
                    "iid": iid,
                    "face": card.face if card else None,
                    "name": card.name if card else None,
                    "print_index": card.print_index if card else None,
                    "badge": card.badge if card else iid,
                    "species": card.species if card else None,
                    "instance": card.instance if card else None,
                    "zone": key.split(":", 1)[0],
                    "player": player,
                    "key": key,
                    "container_label": key_label(key),
                    "position": position,
                })
        return rows
