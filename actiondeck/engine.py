"""行动牌堆引擎：分阶段（phased）结算。

关键规则：
1. 只有抽牌这一原子步骤发现牌库为空时，才把弃牌堆洗回；不会主动洗牌。
2. 洗回的池**只包含弃牌堆容器内已经结算的牌**；本事务后续步骤才要
   弃置/移动的“尚未结算”牌不在弃牌堆中，因此不可能被纳入。
3. 移出游戏区（exile）与弃置区完全独立，永不进入洗回池。
4. 每次抽一张都是独立阶段，各自提交；连抽 n 张 = n 个原子阶段，
   中途耗尽时在当次抽牌前触发洗回。
"""
from __future__ import annotations

from typing import Any, Optional

from .ledger import Ledger
from .model import GameState, Zone, key_of, key_label, species_of
from .rng import BoundedRandomSource, fisher_yates


class DeckExhaustedError(RuntimeError):
    """牌库与弃牌堆都为空，无法继续抽牌（移出游戏区不会被回收）。"""


class IllegalMoveError(RuntimeError):
    """非法容器移动（例如试图把牌库里的牌直接弃置）。"""


def draw_reveal(round_no: int, phase: str, player: str) -> str:
    return f"第{round_no}轮·{phase}：{player} 取得该牌，牌面暂不公开"


class PhasedEngine:
    """所有操作都是立即结算的原子阶段；GUI 每次按钮调用一个原子操作。"""

    def __init__(self, state: GameState, rng: BoundedRandomSource, ledger: Optional[Ledger] = None):
        self.state = state
        self.rng = rng
        self.ledger = ledger or Ledger()

    # ---------- 基础容器操作 ----------

    def _remove(self, iid: str) -> str:
        zone, player = self.state.location(iid)
        if zone is None:
            raise IllegalMoveError(f"实例 {iid} 不在任何容器中")
        key = key_of(zone, player)
        if zone is Zone.DRAW:
            self.state.draw.remove(iid)
        elif zone is Zone.DISCARD:
            self.state.discard.remove(iid)
        elif zone is Zone.TABLE:
            self.state.table.remove(iid)
        elif zone is Zone.EXILE:
            self.state.exile.remove(iid)
        else:
            self.state.hands[player].remove(iid)
        return key

    def record_setup(self) -> None:
        """把小牌堆的初始布置逐牌写入流转清单（本轮次序从 1 开始）。"""
        ordered = self.state.original_iids or list(self.state.cards.keys())
        for iid in ordered:
            card = self.state.cards.get(iid)
            zone, player = self.state.location(iid)
            if zone is None or card is None:
                continue
            to_key = key_of(zone, player)
            if zone is Zone.DRAW:
                reveal = "初始牌序：位于牌库，次序保密"
            elif zone is Zone.DISCARD:
                reveal = "开局即位于弃牌堆：牌面公开（公开时点＝开局）"
            elif zone is Zone.TABLE:
                reveal = "开局即在场：桌面公开（公开时点＝开局）"
            elif zone is Zone.EXILE:
                reveal = "开局即移出游戏区：独立容器，不参与洗回"
            else:
                reveal = f"初始持有人 {player}：进入手牌，牌面未公开"
            self.ledger.add(
                phase="初始布置",
                kind="setup",
                reason="弃牌触发洗牌的小牌堆·初始布局",
                reveal=reveal,
                iid=iid,
                card=card,
                player=player,
                from_key=None,
                to_key=to_key,
            )
        self.state.phase = "运行"

    # ---------- 公开操作 ----------

    def discard_card(
        self,
        iid: str,
        player: Optional[str] = None,
        reason: str = "窗口直接弃置",
    ):
        card = self.state.cards.get(iid)
        if card is None:
            raise IllegalMoveError(f"未知牌实例：{iid}")
        zone, owner = self.state.location(iid)
        if zone not in (Zone.HAND, Zone.TABLE):
            raise IllegalMoveError(
                f"{card.badge} 当前位于{key_label(self.state.location_key(iid))}，"
                "只能从手牌或桌面放入弃牌堆"
            )
        actor = player or owner or "P1"
        from_key = self._remove(iid)
        self.state.discard.append(iid)
        entry = self.ledger.add(
            phase="弃置",
            kind="move",
            reason=reason,
            reveal=f"第{self.state.round_no}轮·弃置时点：{actor} 弃置 {card.name}，牌面随即公开",
            card=card,
            player=actor,
            from_key=from_key,
            to_key=key_of(Zone.DISCARD),
            detail={"settled": True, "settlement": "phased-atomic"},
        )
        self.state.phase = "弃置"
        return entry

    def exile_card(
        self,
        iid: str,
        player: Optional[str] = None,
        reason: str = "移入游戏区",
    ):
        card = self.state.cards.get(iid)
        if card is None:
            raise IllegalMoveError(f"未知牌实例：{iid}")
        zone, owner = self.state.location(iid)
        if zone not in (Zone.HAND, Zone.TABLE):
            raise IllegalMoveError(
                f"{card.badge} 当前位于{key_label(self.state.location_key(iid))}，不能移入游戏区"
            )
        actor = player or owner or "P1"
        from_key = self._remove(iid)
        self.state.exile.append(iid)
        entry = self.ledger.add(
            phase="移出游戏",
            kind="move",
            reason=reason,
            reveal=f"第{self.state.round_no}轮·移出时点：{actor} 将 {card.name} 移出游戏，公开且永不洗回",
            card=card,
            player=actor,
            from_key=from_key,
            to_key=key_of(Zone.EXILE),
            detail={"settled": True, "independent_zone": True},
        )
        self.state.phase = "移出游戏"
        return entry

    def draw(self, player: str = "P1", n: int = 1, reason: str = "抽牌") -> list:
        if n < 1:
            raise ValueError("抽牌张数必须 >= 1")
        entries = []
        for step in range(1, n + 1):
            entries.append(self.draw_one(player, reason=reason, step_index=step, step_total=n))
        return entries

    def draw_one(
        self,
        player: str = "P1",
        reason: str = "抽牌",
        step_index: int = 1,
        step_total: int = 1,
    ):
        self.state.phase = "抽牌"
        # 唯一的洗回触发点：牌库（抽牌堆）为空。
        if not self.state.draw:
            self.reshuffle_discard(reason="牌库耗尽：把已结算弃牌洗回牌库")
        if not self.state.draw:
            raise DeckExhaustedError(
                "牌库与弃牌堆均为空，无牌可抽；移出游戏区是独立区域，不会洗回"
            )
        iid = self.state.draw.pop()  # 列表末尾即牌顶
        self.state.hands.setdefault(player, []).append(iid)
        card = self.state.cards[iid]
        suffix = f"（连抽 {step_index}/{step_total}）" if step_total > 1 else ""
        return self.ledger.add(
            phase="抽牌",
            kind="move",
            reason=f"{reason}{suffix}",
            reveal=draw_reveal(self.state.round_no, "抽牌", player),
            card=card,
            player=player,
            from_key=key_of(Zone.DRAW),
            to_key=key_of(Zone.HAND, player),
            detail={"settled": True, "step_index": step_index, "step_total": step_total},
        )

    def reshuffle_discard(self, reason: str = "牌库耗尽，弃牌洗回"):
        """把弃牌堆整体用有界随机源洗牌后放回牌库。

        前置条件：牌库已空。池严格等于当前弃牌堆——其中每一张都已经
        完成结算（在之前的原子阶段进入弃牌堆）。
        """
        if not self.state.discard:
            return None
        pool = list(self.state.discard)
        order, picks = fisher_yates(pool, self.rng)
        self.ledger.add(
            phase="洗牌",
            kind="reshuffle",
            reason=reason,
            reveal=f"第{self.state.round_no}轮·耗尽洗回：{len(pool)} 张已结算弃牌经有界随机源重洗",
            player=None,
            from_key=key_of(Zone.DISCARD),
            to_key=key_of(Zone.DRAW),
            detail={
                "mode": "phased",
                "rng": type(self.rng).__name__,
                "pool": pool,
                "picks": picks,
                "result": order,
                "included_unsettled": [],
            },
        )
        # 触发时牌库必为空；洗牌结果成为新的牌库（列表末尾为牌顶）。
        self.state.discard.clear()
        self.state.draw = list(order)
        for iid in order:
            card = self.state.cards[iid]
            self.ledger.add(
                phase="洗牌",
                kind="reshuffle-move",
                reason="弃牌洗回牌库（按实例核对）",
                reveal=f"第{self.state.round_no}轮·洗回流转：{card.badge} 弃牌堆 → 牌库",
                card=card,
                player=None,
                from_key=key_of(Zone.DISCARD),
                to_key=key_of(Zone.DRAW),
                detail={"settled_at_phase": "before-reshuffle", "instance_verified": True},
            )
        self.state.phase = "洗牌"
        self._record_conversion_association(order)
        return None

    def _record_conversion_association(self, order: list[str]) -> None:
        """洗回完成后补一条“双标识 ↔ 原输入字段”的关联记录。

        仅当局面来自旧序号迁移（state.migratable）时写入：把本次被洗回的
        每个实例的稳定牌种/实例（未定则明确标注）与原旧字段 field_path 对齐，
        使“行动牌堆新增的洗回处理”在保存/重载后仍指向原来的输入。
        """
        if not self.state.migratable:
            return
        mappings = self.state.migration.get("mappings") or []
        by_iid = {m["old_iid"]: m for m in mappings}
        assoc = []
        for iid in order:
            card = self.state.cards.get(iid)
            if card is None:
                continue
            m = by_iid.get(iid, {})
            assoc.append({
                "iid": iid,
                "species": species_of(card.face),
                "instance": card.instance,
                "instance_status": "decided" if card.instance else "undetermined",
                "source_field": m.get("field_path"),
                "source_zone": m.get("old_zone"),
                "source_player": m.get("old_player"),
            })
        self.ledger.add(
            phase="洗牌",
            kind="conversion-association",
            reason="洗回处理与旧序号迁移双标识关联（可追到原字段）",
            reveal=f"第{self.state.round_no}轮·洗回关联：{len(assoc)} 张洗回牌的稳定牌种/实例 ↔ 原旧字段",
            player=None,
            from_key=key_of(Zone.DISCARD),
            to_key=key_of(Zone.DRAW),
            detail={
                "migration_strategy": self.state.migration.get("strategy"),
                "associations": assoc,
                "undetermined_instances": [
                    a["iid"] for a in assoc if a["instance"] is None
                ],
            },
        )

    # ---------- 脚本（用于一键演练 / 回归） ----------

    def run_steps(self, steps: list[dict[str, Any]]) -> list:
        done = []
        for index, step in enumerate(steps):
            op = step.get("op")
            if op == "draw":
                done.extend(
                    self.draw(
                        player=step.get("player", "P1"),
                        n=int(step.get("n", 1)),
                        reason=step.get("reason", "脚本抽牌"),
                    )
                )
            elif op == "discard":
                done.append(
                    self.discard_card(
                        step["iid"],
                        player=step.get("player"),
                        reason=step.get("reason", "脚本弃置"),
                    )
                )
            elif op == "exile":
                done.append(
                    self.exile_card(
                        step["iid"],
                        player=step.get("player"),
                        reason=step.get("reason", "脚本移出游戏"),
                    )
                )
            elif op == "new_round":
                self.state.round_no = int(step.get("round", self.state.round_no + 1))
                self.ledger.begin_round(self.state.round_no)
            else:
                raise ValueError(f"未知脚本操作：{op!r}（第 {index} 步）")
        return done

    def check_invariant(self) -> list[str]:
        return self.state.validate()
