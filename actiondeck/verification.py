"""逐原子步骤的恒等复核：在虚拟桌面/验收脚本里逐步核对“各区域合计张数恒定”。

与 :mod:`actiondeck.compare` 的整局执行不同，这里把复合脚本（如连抽 n 张）
拆成每个原子阶段，记录每一步之后的分区计数、合计、实例总数与不变量问题，
并标注哪一步触发了弃牌洗回。内置 ``mid_draw`` 用例正是“抽牌途中耗尽牌库”。
"""
from __future__ import annotations

from typing import Any, Optional

from .engine import DeckExhaustedError, IllegalMoveError, PhasedEngine
from .ledger import Ledger
from .model import GameState
from .rng import BoundedRandomSource, ScriptedRng, SeededRng
from .scenarios import get_scenario


def _checkpoint(index: int, stage: str, state: GameState, *,
                 detail: Optional[str] = None, drew_iid: Optional[str] = None,
                 reshuffle_seqs: Optional[list[int]] = None) -> dict[str, Any]:
    counts = state.zone_counts()
    issues = state.validate()
    return {
        "index": index,
        "stage": stage,
        "detail": detail or "",
        "drew_iid": drew_iid,
        "counts": counts,
        "sum_zones": sum(counts.values()),
        "total_instances": state.total_instances(),
        "invariant_ok": not issues,
        "issues": issues,
        "reshuffle_seqs": list(reshuffle_seqs or []),
    }


def verify_scenario(
    scenario_key: str = "mid_draw",
    *,
    rng_values: Optional[list[int]] = [0],
    steps: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    """按场景默认脚本逐原子阶段回放，返回检查点序列与汇总。

    ``rng_values`` 默认 ``[0]``（脚本随机源），使 ``mid_draw`` 的唯一一次
    二选洗牌取 j=0，得到与回归测试一致的手工推导次序；传 ``None`` 则用
    场景种子的确定性种子源。
    """
    spec = get_scenario(scenario_key)
    use_steps = list(steps) if steps is not None else list(spec.steps)
    from .scenarios import build_state

    state = build_state(spec)
    rng: BoundedRandomSource = ScriptedRng(list(rng_values)) if rng_values is not None else SeededRng(spec.seed)
    ledger = Ledger()
    engine = PhasedEngine(state, rng, ledger)
    engine.record_setup()

    checkpoints: list[dict[str, Any]] = [
        _checkpoint(0, "初始布置", state, detail=f"{spec.title}：初始布局完成")
    ]
    reshuffle_seen: list[int] = []
    cp_index = 0
    error: Optional[str] = None

    def new_reshuffles(before_seq: int) -> list[int]:
        return [e.seq for e in ledger.entries
                if e.kind == "reshuffle" and e.seq > before_seq]

    try:
        for step in use_steps:
            op = step.get("op")
            if op == "draw":
                player = step.get("player", "P1")
                n = int(step.get("n", 1))
                for sub in range(1, n + 1):
                    before_seq = ledger.last_seq
                    entry = engine.draw_one(
                        player=player, reason=step.get("reason", "复核抽牌"),
                        step_index=sub, step_total=n,
                    )
                    cp_index += 1
                    rs = new_reshuffles(before_seq)
                    reshuffle_seen.extend(rs)
                    detail = f"抽牌 {sub}/{n}：{entry.iid} → hand:{player}"
                    if rs:
                        detail += "；本步触发弃牌洗回"
                    checkpoints.append(_checkpoint(
                        cp_index, "抽牌", state, detail=detail,
                        drew_iid=entry.iid, reshuffle_seqs=rs,
                    ))
            elif op == "discard":
                before_seq = ledger.last_seq
                entry = engine.discard_card(
                    step["iid"], player=step.get("player"),
                    reason=step.get("reason", "复核弃置"),
                )
                cp_index += 1
                checkpoints.append(_checkpoint(
                    cp_index, "弃置", state,
                    detail=f"{entry.iid} → discard（{step.get('reason', '')}）",
                    reshuffle_seqs=new_reshuffles(before_seq),
                ))
            elif op == "exile":
                before_seq = ledger.last_seq
                entry = engine.exile_card(
                    step["iid"], player=step.get("player"),
                    reason=step.get("reason", "复核移出游戏"),
                )
                cp_index += 1
                checkpoints.append(_checkpoint(
                    cp_index, "移出游戏", state,
                    detail=f"{entry.iid} → exile",
                    reshuffle_seqs=new_reshuffles(before_seq),
                ))
            elif op == "new_round":
                state.round_no = int(step.get("round", state.round_no + 1))
                ledger.begin_round(state.round_no)
            else:
                raise ValueError(f"未知脚本操作：{op!r}")
    except (DeckExhaustedError, IllegalMoveError, ValueError, KeyError) as exc:
        error = f"{type(exc).__name__}: {exc}"
        cp_index += 1
        checkpoints.append(_checkpoint(
            cp_index, "停止", state, detail=f"脚本在原子阶段停止：{error}",
        ))

    final_counts = state.zone_counts()
    total = state.total_instances()
    invariants_constant = all(cp["sum_zones"] == total and cp["invariant_ok"] for cp in checkpoints)
    return {
        "scenario": spec.key,
        "title": spec.title,
        "seed": getattr(rng, "seed", None),
        "rng": type(rng).__name__,
        "error": error,
        "checkpoints": checkpoints,
        "reshuffle_count": len([e for e in ledger.entries if e.kind == "reshuffle"]),
        "reshuffle_event_seqs": reshuffle_seen,
        "final_counts": final_counts,
        "sum_zones": sum(final_counts.values()),
        "total_instances": total,
        "invariants_constant_every_step": invariants_constant,
        "ledger": ledger.to_list(),
    }
