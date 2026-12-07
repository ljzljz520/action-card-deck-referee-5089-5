"""牌的流转清单（append-only 台账）。

每条 FlowEntry 记录一次（或一组）牌的流转，并标注：
- round_no / order_in_round：所属轮次与本轮内次序；
- player：所属玩家（持有人/行动者）；
- reveal：公开时点（何时对谁公开）；
- from_key -> to_key：容器级流转；
- iid + face + name：按实例核对（同名牌也能区分）。
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Any, Optional


def visibility_of(to_key: Optional[str]) -> str:
    if to_key is None:
        return "system"
    if to_key.startswith("hand:"):
        return "private"      # 手牌：仅持有人可见
    if to_key in ("table", "discard", "exile"):
        return "public"       # 公开区域
    if to_key == "draw":
        return "secret"       # 牌库次序保密
    return "system"


@dataclass
class FlowEntry:
    seq: int
    round_no: int
    order_in_round: int
    phase: str
    kind: str
    player: Optional[str]
    reveal: str
    visibility: str
    iid: Optional[str]
    face: Optional[int]
    name: Optional[str]
    badge: Optional[str]
    from_key: Optional[str]
    to_key: Optional[str]
    reason: str
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class Ledger:
    def __init__(self) -> None:
        self.entries: list[FlowEntry] = []
        self._seq = 0
        self._round = 1
        self._order_in_round = 0

    def begin_round(self, round_no: int) -> None:
        self._round = int(round_no)
        self._order_in_round = 0

    @property
    def last_seq(self) -> int:
        return self._seq

    def entries_after(self, seq: int) -> list[FlowEntry]:
        return [e for e in self.entries if e.seq > seq]

    def add(
        self,
        *,
        phase: str,
        kind: str,
        reason: str,
        reveal: str,
        iid: Optional[str] = None,
        card: Any = None,
        player: Optional[str] = None,
        from_key: Optional[str] = None,
        to_key: Optional[str] = None,
        visibility: Optional[str] = None,
        detail: Optional[dict[str, Any]] = None,
    ) -> FlowEntry:
        self._seq += 1
        self._order_in_round += 1
        entry = FlowEntry(
            seq=self._seq,
            round_no=self._round,
            order_in_round=self._order_in_round,
            phase=phase,
            kind=kind,
            player=player,
            reveal=reveal,
            visibility=visibility or visibility_of(to_key),
            iid=iid or (card.iid if card is not None else None),
            face=card.face if card is not None else None,
            name=card.name if card is not None else None,
            badge=card.badge if card is not None else None,
            from_key=from_key,
            to_key=to_key,
            reason=reason,
            detail=dict(detail or {}),
        )
        self.entries.append(entry)
        return entry

    def to_list(self) -> list[dict[str, Any]]:
        return [e.to_dict() for e in self.entries]

    @classmethod
    def from_dicts(cls, rows: list[dict[str, Any]]) -> "Ledger":
        ledger = cls()
        for row in rows:
            ledger._seq = max(ledger._seq, int(row.get("seq", 0)))
            ledger._round = int(row.get("round_no", 1))
            ledger._order_in_round = max(ledger._order_in_round, int(row.get("order_in_round", 0)))
            ledger.entries.append(FlowEntry(
                seq=int(row["seq"]),
                round_no=int(row.get("round_no", 1)),
                order_in_round=int(row.get("order_in_round", 0)),
                phase=row.get("phase", ""),
                kind=row.get("kind", ""),
                player=row.get("player"),
                reveal=row.get("reveal", ""),
                visibility=row.get("visibility", "system"),
                iid=row.get("iid"),
                face=row.get("face"),
                name=row.get("name"),
                badge=row.get("badge"),
                from_key=row.get("from_key"),
                to_key=row.get("to_key"),
                reason=row.get("reason", ""),
                detail=row.get("detail", {}) or {},
            ))
        return ledger
