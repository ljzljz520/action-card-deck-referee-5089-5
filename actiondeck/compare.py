"""分阶段 vs 整次事务的对照执行，以及两份流转清单的并排核对。

- execute(..., strategy="phased")：默认正确语义，每个原子步骤立即结算，
  洗回池只含当前弃牌堆（全部已结算）。
- execute(..., strategy="whole")：把整条复合脚本当作一次事务，洗牌时把
  本事务后续步骤将要弃置的“尚未结算”牌也并入洗回池；这是被需求要求
  对照的整次事务做法，其清单会显式暴露该越界纳入。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from .engine import DeckExhaustedError, IllegalMoveError, PhasedEngine
from .ledger import FlowEntry, Ledger
from .model import GameState, Zone, key_of
from .rng import BoundedRandomSource, SeededRng, ScriptedRng, fisher_yates
from .scenarios import ScenarioSpec, build_state, get_scenario


@dataclass
class RunResult:
    key: str
    strategy: str
    seed: Optional[int]
    rng: BoundedRandomSource
    state: GameState
    ledger: Ledger
    steps: list[dict[str, Any]]
    notes: list[str] = field(default_factory=list)
    error: Optional[str] = None

    def location_map(self) -> dict[str, str]:
        return {row["iid"]: row["key"] for row in self.state.container_map()}


class WholeTransactionEngine(PhasedEngine):
    """整次事务对照引擎：事务内所有弃置目标都视为“本次将进入弃堆”。

    触发耗尽洗回时，洗回池 = 当前弃牌堆 + 本事务尚未结算的弃置目标。
    被提前纳入的在手牌实例会被直接移动到牌库，并在台账中留下
    kind="whole-pending-absorb" 的异常流转；随后真正的弃置步骤合并为
    一条 tx-merge 说明，不再重复移动。
    """

    def __init__(
        self,
        state: GameState,
        rng: BoundedRandomSource,
        ledger: Ledger,
        pending_discard_iids: list[str],
    ):
        super().__init__(state, rng, ledger)
        self.pending_iids = list(dict.fromkeys(pending_discard_iids))
        self.absorbed: set[str] = set()

    def reshuffle_discard(self, reason: str = "牌库耗尽，弃牌洗回"):
        if not self.state.draw:
            pass
        pool = list(self.state.discard)
        extra: list[str] = []
        for iid in self.pending_iids:
            if iid in pool or iid not in self.state.cards:
                continue
            zone, _player = self.state.location(iid)
            if zone is Zone.DISCARD:
                continue
            extra.append(iid)
        pool_all = pool + extra
        if not pool_all:
            return None

        origin = {iid: self.state.location_key(iid) for iid in pool_all}
        order, picks = fisher_yates(pool_all, self.rng)

        self.ledger.add(
            phase="整次事务洗牌",
            kind="reshuffle",
            reason=reason + "（整次事务：洗回池含本次尚未结算的弃置牌）",
            reveal=f"第{self.state.round_no}轮·整次事务批量洗回：池 {len(pool_all)} 张"
                   f"（已结算弃牌 {len(pool)} + 未结算 {len(extra)}）",
            from_key=key_of(Zone.DISCARD),
            to_key=key_of(Zone.DRAW),
            detail={
                "mode": "whole-transaction",
                "rng": type(self.rng).__name__,
                "pool_settled": pool,
                "included_pending": extra,
                "pool": pool_all,
                "picks": picks,
                "result": order,
            },
        )

        for iid in pool_all:
            self._remove(iid)
        self.state.discard.clear()
        self.state.draw = list(order)

        for iid in order:
            card = self.state.cards[iid]
            if iid in extra:
                self.ledger.add(
                    phase="整次事务洗牌",
                    kind="whole-pending-absorb",
                    reason="整次事务把本事务尚未结算的弃置牌提前并入洗回（越界纳入）",
                    reveal=f"第{self.state.round_no}轮·未结算牌 {card.badge} 被批量洗回："
                           f"{origin[iid]} → 牌库（其弃置阶段尚未发生）",
                    card=card,
                    player=None,
                    from_key=origin[iid],
                    to_key=key_of(Zone.DRAW),
                    detail={"pending_unsettled": True, "violates_phased_boundary": True},
                )
            else:
                self.ledger.add(
                    phase="整次事务洗牌",
                    kind="reshuffle-move",
                    reason="弃牌洗回牌库（按实例核对）",
                    reveal=f"第{self.state.round_no}轮·洗回流转：{card.badge} 弃牌堆 → 牌库",
                    card=card,
                    player=None,
                    from_key=key_of(Zone.DISCARD),
                    to_key=key_of(Zone.DRAW),
                    detail={"settled_at_phase": "before-reshuffle"},
                )
        self.state.phase = "洗牌"
        return None

    def discard_card(self, iid: str, player: Optional[str] = None, reason: str = "窗口直接弃置"):
        zone, _owner = self.state.location(iid)
        if iid in self.absorbed or zone is Zone.DRAW:
            card = self.state.cards.get(iid)
            self.absorbed.add(iid)
            return self.ledger.add(
                phase="整次事务结算",
                kind="tx-merge",
                reason="弃置步骤与整次事务的批量洗回合并，不再单独移动",
                reveal=f"第{self.state.round_no}轮·事务合并：{iid} 已在批量洗回中定位到牌库",
                card=card,
                player=player,
                from_key=self.state.location_key(iid),
                to_key=self.state.location_key(iid),
                detail={"merged": True},
            )
        return super().discard_card(iid, player=player, reason=reason)


def _make_rng(seed: Optional[int], rng_values: Optional[list[int]]) -> BoundedRandomSource:
    if rng_values is not None:
        return ScriptedRng(rng_values)
    return SeededRng(1 if seed is None else seed)


def execute(
    scenario_key: str,
    *,
    strategy: str = "phased",
    seed: Optional[int] = None,
    rng_values: Optional[list[int]] = None,
    steps: Optional[list[dict[str, Any]]] = None,
    spec: Optional[ScenarioSpec] = None,
) -> RunResult:
    """按场景定义执行一份完整牌局，返回状态与清单。"""
    scenario = spec or get_scenario(scenario_key)
    use_steps = list(steps) if steps is not None else list(scenario.steps)
    state = build_state(scenario)
    if scenario.legacy:
        # 旧版牌堆走正常入口时先迁移到稳定牌种 + 实例双标识。
        from .legacy import migrate_legacy_state

        migrate_legacy_state(state, "region-first")
    rng = _make_rng(seed if seed is not None else scenario.seed, rng_values)
    ledger = Ledger()
    error: Optional[str] = None

    if strategy == "phased":
        engine: PhasedEngine = PhasedEngine(state, rng, ledger)
        engine.record_setup()
        try:
            engine.run_steps(use_steps)
        except (DeckExhaustedError, IllegalMoveError, ValueError, KeyError) as exc:
            error = f"{type(exc).__name__}: {exc}"
    elif strategy == "whole":
        pending = [s["iid"] for s in use_steps if s.get("op") == "discard" and "iid" in s]
        engine = WholeTransactionEngine(state, rng, ledger, pending)
        engine.record_setup()
        try:
            engine.run_steps(use_steps)
        except (DeckExhaustedError, IllegalMoveError, ValueError, KeyError) as exc:
            error = f"{type(exc).__name__}: {exc}"
    else:
        raise ValueError(f"未知结算策略：{strategy!r}（可选 phased / whole）")

    notes: list[str] = []
    if error:
        notes.append("脚本在某个原子阶段停止（此前各阶段均已提交）：" + error)
    issues = state.validate()
    if issues:
        notes.append("不变量校验失败：" + "; ".join(issues))
    if strategy == "whole":
        absorbed = [
            e.iid for e in ledger.entries if e.kind == "whole-pending-absorb"
        ]
        if absorbed:
            notes.append(
                "整次事务模式把本次尚未结算的牌纳入了洗回池：" + ", ".join(absorbed)
            )
    return RunResult(
        key=scenario.key,
        strategy=strategy,
        seed=getattr(rng, "seed", None),
        rng=rng,
        state=state,
        ledger=ledger,
        steps=use_steps,
        notes=notes,
        error=error,
    )


def entry_signature(entry: FlowEntry) -> str:
    return "|".join([
        entry.kind,
        entry.iid or "",
        entry.from_key or "",
        entry.to_key or "",
        entry.reason,
    ])


def align_ledgers(
    ledger_a: Ledger, ledger_b: Ledger
) -> list[dict[str, Any]]:
    """按条目序号并排对齐两份清单；签名不同即标记差异。"""
    rows: list[dict[str, Any]] = []
    total = max(len(ledger_a.entries), len(ledger_b.entries))
    for index in range(total):
        ea = ledger_a.entries[index] if index < len(ledger_a.entries) else None
        eb = ledger_b.entries[index] if index < len(ledger_b.entries) else None
        rows.append({
            "index": index,
            "a": ea.to_dict() if ea else None,
            "b": eb.to_dict() if eb else None,
            "match": bool(ea and eb and entry_signature(ea) == entry_signature(eb)),
        })
    return rows


def location_diff(result_a: RunResult, result_b: RunResult) -> list[dict[str, Any]]:
    map_a = {row["iid"]: row for row in result_a.state.container_map()}
    map_b = {row["iid"]: row for row in result_b.state.container_map()}
    cards = result_a.state.cards
    rows: list[dict[str, Any]] = []
    for iid in result_a.state.original_iids or sorted(cards):
        card = cards[iid]
        ra = map_a.get(iid, {})
        rb = map_b.get(iid, {})
        ka, kb = ra.get("key"), rb.get("key")
        pa, pb = ra.get("position"), rb.get("position")
        rows.append({
            "iid": iid,
            "face": card.face,
            "name": card.name,
            "badge": card.badge,
            "a": ka,
            "b": kb,
            "a_label": ra.get("container_label"),
            "b_label": rb.get("container_label"),
            "a_position": pa,
            "b_position": pb,
            "changed": ka != kb,
            "order_changed": ka == kb and pa != pb,
        })
    return rows


def compare_runs(
    scenario_key: str,
    *,
    axis: str,
    value_a: Any = None,
    value_b: Any = None,
    seed: Optional[int] = None,
    rng_values: Optional[list[int]] = None,
) -> dict[str, Any]:
    """只改小牌堆的一处输入，产出 A/B 两份结果与并排核对数据。

    axis:
      - "seed"      仅改有界随机源种子（value_a/value_b 为整数种子）
      - "draw_n"    仅改默认脚本第一个抽牌步骤的张数
      - "strategy"  仅改结算边界（phased <-> whole），value 可忽略

    rng_values 非空时两份运行都使用同一脚本随机源（供回归推导期望值）。
    """
    spec = get_scenario(scenario_key)
    axis_label = ""
    if axis == "seed":
        seed_a = int(spec.seed if value_a is None else value_a)
        seed_b = int(spec.compare_seed_b if value_b is None else value_b)
        result_a = execute(scenario_key, strategy="phased", seed=seed_a, rng_values=rng_values)
        result_b = execute(scenario_key, strategy="phased", seed=seed_b, rng_values=rng_values)
        axis_label = f"随机源种子：{seed_a} → {seed_b}（其余输入完全相同）"
    elif axis == "draw_n":
        n_a = int(spec.compare_draw_a if value_a is None else value_a)
        n_b = int(spec.compare_draw_b if value_b is None else value_b)
        steps_a = _replace_draw_n(list(spec.steps), n_a)
        steps_b = _replace_draw_n(list(spec.steps), n_b)
        fixed_seed = seed if seed is not None else spec.seed
        result_a = execute(scenario_key, strategy="phased", seed=fixed_seed,
                           steps=steps_a, rng_values=rng_values)
        result_b = execute(scenario_key, strategy="phased", seed=fixed_seed,
                           steps=steps_b, rng_values=rng_values)
        axis_label = f"抽牌张数：{n_a} → {n_b}（其余输入完全相同）"
    elif axis == "strategy":
        fixed_seed = seed if seed is not None else spec.seed
        result_a = execute(scenario_key, strategy="phased", seed=fixed_seed, rng_values=rng_values)
        result_b = execute(scenario_key, strategy="whole", seed=fixed_seed, rng_values=rng_values)
        axis_label = "结算边界：分阶段（phased）→ 整次事务（whole）"
    else:
        raise ValueError(f"未知对照轴：{axis!r}")

    return {
        "axis": axis,
        "axis_label": axis_label,
        "a": result_a,
        "b": result_b,
        "alignment": align_ledgers(result_a.ledger, result_b.ledger),
        "location_diff": location_diff(result_a, result_b),
    }


def _replace_draw_n(steps: list[dict[str, Any]], n: int) -> list[dict[str, Any]]:
    from .scenarios import steps_with_draw_n
    return steps_with_draw_n(steps, n)
