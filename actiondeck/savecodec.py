"""存档读写。

两类存档：
1. 只给牌面编序号的存档：例如 [1,2,1,3] 或 {"faces":[7,7,1]}。
   重复数字代表重复印刷牌；读取时按出现顺序实例化为 F07#0、F07#1 …，
   并按给定顺序（首项＝牌顶）全部放入牌库。
2. 完整核验存档 actiondeck-save/v1：保存含重复印刷牌的原始牌序
   （original_faces / original_instances）、各容器布局与持有人清单
   （containers / holders）以及流转清单，可原样恢复一局。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from .ledger import Ledger
from .model import Card, GameState, instantiate_faces


SAVE_FORMAT = "actiondeck-save/v1"


class SaveFormatError(ValueError):
    pass


@dataclass
class LoadResult:
    state: GameState
    ledger: Optional[Ledger]
    kind: str                 # "face-seq" | "full"
    notices: list[str]
    seed: Optional[int] = None
    raw: dict[str, Any] = None
    migration: Optional[dict[str, Any]] = None
    history_used: Optional[bool] = None


def _face_item(item: Any) -> int:
    if isinstance(item, bool):
        raise SaveFormatError("牌面序号不能是布尔值")
    if isinstance(item, int):
        return item
    if isinstance(item, dict):
        for key in ("face", "face_id", "number", "face_number", "id"):
            if key in item and isinstance(item[key], int):
                return item[key]
    raise SaveFormatError(f"无法识别的牌面条目：{item!r}")


def parse_face_sequence(data: Any) -> list[int]:
    """从只含牌面编号的存档中提取有序牌面序列。"""
    if isinstance(data, list):
        return [_face_item(x) for x in data]
    if isinstance(data, dict):
        if data.get("format") == SAVE_FORMAT and "containers" in data:
            raise SaveFormatError("这是完整核验存档，应走完整存档恢复路径")
        for key in ("faces", "face_sequence", "deck", "cards", "sequence", "order"):
            value = data.get(key)
            if isinstance(value, list):
                return [_face_item(x) for x in value]
    raise SaveFormatError(
        "无法识别存档：期望牌面序号列表（如 [1,2,1,3]）或含 faces/cards 的对象"
    )


def state_from_face_sequence(faces: list[int]) -> GameState:
    cards, order_iids = instantiate_faces(faces)
    state = GameState(
        cards=cards,
        original_faces=list(faces),
        original_iids=order_iids,
        scenario_key="face-seq-save",
    )
    # 约定：序号列表首项为牌顶；内部列表末尾为牌顶，故反转存放。
    state.draw = list(reversed(order_iids))
    state.hands.setdefault("P1", [])
    state.hands.setdefault("P2", [])
    issues = state.validate()
    if issues:
        raise SaveFormatError("牌面序列实例化后不变量失败：" + "; ".join(issues))
    return state


def _top_first(ids: list[str]) -> list[str]:
    return list(reversed(ids))


def export_full_save(
    state: GameState,
    *,
    scenario: Optional[str] = None,
    seed: Optional[int] = None,
    ledger: Optional[Ledger] = None,
) -> dict[str, Any]:
    """导出完整核验存档：原始牌序（含重复印刷）+ 持有人/容器清单 + 台账。"""
    ordered_iids = state.original_iids or list(state.cards.keys())
    original_instances = []
    original_faces: list[int] = []
    for iid in ordered_iids:
        card = state.cards.get(iid)
        if card is None:
            continue
        original_faces.append(card.face)
        original_instances.append({
            "iid": card.iid,
            "face": card.face,
            "name": card.name,
            "print_index": card.print_index,
            "species": card.species,
            "instance": card.instance,
        })

    holders: list[dict[str, Any]] = []
    for row in state.container_map():
        holders.append({
            "iid": row["iid"],
            "face": row["face"],
            "name": row["name"],
            "print_index": row["print_index"],
            "species": row["species"],
            "instance": row["instance"],
            "zone": row["zone"],
            "player": row["player"],
            "container": row["key"],
        })

    return {
        "format": SAVE_FORMAT,
        "kind": "full",
        "saved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "scenario": scenario or state.scenario_key,
        "seed": seed,
        "invariant_ok": not state.validate(),
        "original_faces": original_faces,
        "original_instances": original_instances,
        "migratable": bool(state.migratable),
        "migration": state.migration,
        "containers": {
            "draw": _top_first(state.draw),
            "discard": _top_first(state.discard),
            "table": list(state.table),
            "exile": list(state.exile),
            "hands": {p: list(ids) for p, ids in state.hands.items()},
        },
        "holders": holders,
        "ledger": ledger.to_list() if ledger is not None else [],
    }


def import_full_save(data: dict[str, Any]) -> tuple[GameState, Optional[Ledger]]:
    if not isinstance(data, dict) or data.get("format") != SAVE_FORMAT:
        raise SaveFormatError("不是 actiondeck-save/v1 完整存档")

    instances = data.get("original_instances")
    cards: dict[str, Card] = {}
    original_iids: list[str] = []
    if isinstance(instances, list) and instances:
        for item in instances:
            raw_pi = item.get("print_index")
            card = Card(
                iid=str(item["iid"]),
                face=int(item["face"]),
                name=str(item.get("name") or f"行动牌·{int(item['face']):02d}"),
                print_index=None if raw_pi is None else int(raw_pi),
            )
            cards[card.iid] = card
            original_iids.append(card.iid)
    else:
        faces = [int(x) for x in data.get("original_faces", [])]
        cards, original_iids = instantiate_faces(faces)

    state = GameState(
        cards=cards,
        original_faces=[c.face for c in cards.values()],
        original_iids=original_iids,
        scenario_key=str(data.get("scenario", "full-save")),
        migratable=bool(data.get("migratable", False)),
        migration=dict(data.get("migration") or {}),
    )
    containers = data.get("containers", {}) or {}
    state.draw = list(reversed(containers.get("draw", []) or []))
    state.discard = list(reversed(containers.get("discard", []) or []))
    state.table = list(containers.get("table", []) or [])
    state.exile = list(containers.get("exile", []) or [])
    hands = containers.get("hands", {}) or {}
    state.hands = {
        "P1": list(hands.get("P1", []) or []),
        "P2": list(hands.get("P2", []) or []),
    }
    for player, ids in hands.items():
        if player not in state.hands:
            state.hands[player] = list(ids or [])

    issues = state.validate()
    if issues:
        raise SaveFormatError("完整存档恢复后不变量失败：" + "; ".join(issues))

    ledger = Ledger.from_dicts(data["ledger"]) if isinstance(data.get("ledger"), list) else None
    return state, ledger


def load_any_save(
    data: Any,
    *,
    migrate_legacy: bool = False,
    legacy_history: Optional[dict[str, Any]] = None,
) -> LoadResult:
    """自动识别纯牌面序号存档或完整核验存档。

    migrate_legacy=True 时，纯牌面序号存档被视作“旧版闸口”存档：读取后经
    正常入口迁移到稳定「牌种 + 实例」双标识，返回迁移对照证据。旧序号档
    没有历史抽牌事件，因此重印牌实例会显式未定（不臆测、不交换持有者）。
    """
    if isinstance(data, dict) and data.get("format") == SAVE_FORMAT and "containers" in data:
        state, ledger = import_full_save(data)
        return LoadResult(
            state=state,
            ledger=ledger,
            kind="full",
            notices=["已恢复完整核验存档：原始牌序、持有人清单与流转清单均已载入。"],
            seed=data.get("seed") if isinstance(data.get("seed"), int) else None,
            raw=data,
        )

    faces = parse_face_sequence(data)
    if not faces:
        raise SaveFormatError("存档牌面序列为空")
    state = state_from_face_sequence(faces)
    n_dup = len(faces) - len(set(faces))
    notices = [
        f"读取到只给牌面编号的存档：{len(faces)} 张牌面序号"
        + (f"，其中 {n_dup} 张为重复印刷牌，已分配独立实例号。" if n_dup else "。")
        + " 按首项为牌顶的顺序全部放入牌库。",
    ]
    migration = None
    if migrate_legacy:
        from .legacy import compare_strategies, migrate_legacy_state

        migrated = migrate_legacy_state(state, "region-first", legacy_history)
        evidence = compare_strategies(state, history=legacy_history)
        migration = {
            "result": migrated.correlated(),
            "compare": evidence,
        }
        if legacy_history:
            # 有历史时再用历史策略尝试恢复重印牌实例（不足处仍显式未定）。
            migrate_legacy_state(state, "history-first", legacy_history)
        notices.extend(migrated.correlated()["notices"])
    return LoadResult(
        state=state,
        ledger=None,
        kind="face-seq",
        notices=notices,
        raw=None,
        migration=migration,
        history_used=bool(legacy_history) if migrate_legacy else None,
    )
