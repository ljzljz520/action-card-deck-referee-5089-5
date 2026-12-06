"""旧版牌面序号 → 稳定「牌种 + 实例」双标识的迁移。

旧版只保存牌面序号（印刷序号）。它对“同名重复印刷牌”天生无法区分：
同一个编号 N 出现几次，就有几个物理实例，但旧版不记录哪一个是哪一次印刷。
本模块把旧序号迁成两层标识：

- 牌种 species：sp-NN，只取决于“这张牌是什么”，与第几次印刷无关，必然可定；
- 实例 instance：in-NN-K，取决于它是该牌第几次印刷的副本，只靠序号无法定。

实例归属按两种策略评定：

1. region-first（先按手牌区域识别实例）
   从“区域”直接观察得到的证据：某牌面出现次数恰好等于其印刷份数时，逐个
   区域里独立存在的副本可以确定（例如弃牌堆里单独一张 F07#1 不会与桌面
   的同名牌混淆）；而同时出现在多个区域的同名牌，无法用区域区分是哪次印刷。

2. history-first（借历史抽牌事件恢复归属）
   借助旧版的抽牌历史事件（“某次抽牌抽到牌面 N”）来恢复实例：若该牌面
   独立副本只有一份，抽牌来源可锁定；若历史缺失或同名牌在多区域并存，
   则证据不足，显式未定。

关键约束：证据不足时必须显式「未定」（print_index=None），绝不臆测，
更不得在同一牌面的不同实例之间交换两位私人持有者（手牌）。

设计上不复制随机数、不移动容器里的牌；迁移只产出标识与对照证据。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from .model import Card, GameState, Zone, key_of, key_label, instance_of, species_of

EVIDENCE_SUFFICIENT = "sufficient"
EVIDENCE_NONE = "none"
EVIDENCE_AMBIGUOUS = "ambiguous"


def zone_label(key: str) -> str:
    return key_label(key)


def _occurrence_count(cards: list[Card]) -> dict[int, int]:
    counts: dict[int, int] = {}
    for card in cards:
        counts[card.face] = counts.get(card.face, 0) + 1
    return counts


@dataclass
class InstanceDecision:
    """单个旧实例的迁移判定。"""

    old_iid: str
    old_face: int
    old_zone: str
    old_player: Optional[str]
    new_species: str
    new_instance: Optional[str]    # None 表示实例未定
    print_index: Optional[int]     # 同上
    status: str                    # decided | undetermined
    strategy: str                  # region-first | history-first
    evidence: str                  # sufficient | none | ambiguous
    evidence_note: str
    confidence: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "old_iid": self.old_iid,
            "old_face": self.old_face,
            "old_zone": self.old_zone,
            "old_player": self.old_player,
            "new_species": self.new_species,
            "new_instance": self.new_instance,
            "print_index": self.print_index,
            "status": self.status,
            "strategy": self.strategy,
            "evidence": self.evidence,
            "evidence_note": self.evidence_note,
            "confidence": self.confidence,
        }


def _enumerate_old_instances(state: GameState) -> list[dict[str, Any]]:
    """按旧版容器顺序枚举每个物理牌位，记下它来自哪个旧字段。"""
    rows: list[dict[str, Any]] = []

    def add(old_iid: str, zone_key: str, player: Optional[str], position: int,
            field_path: str) -> None:
        card = state.cards.get(old_iid)
        face = card.face if card is not None else int(old_iid[1:3])
        rows.append({
            "old_iid": old_iid,
            "old_face": face,
            "old_zone": zone_key,
            "old_player": player,
            "position": position,
            "field_path": field_path,
        })

    # 与 state 里各容器的存储顺序一致（列表末尾为牌顶，这里保留实际位置）
    for pos, iid in enumerate(state.draw):
        add(iid, "draw", None, pos, f"state.draw[{pos}]")
    for pos, iid in enumerate(state.discard):
        add(iid, "discard", None, pos, f"state.discard[{pos}]")
    for pos, iid in enumerate(state.table):
        add(iid, "table", None, pos, f"state.table[{pos}]")
    for pos, iid in enumerate(state.exile):
        add(iid, "exile", None, pos, f"state.exile[{pos}]")
    for player, ids in state.hands.items():
        for pos, iid in enumerate(ids):
            add(iid, f"hand:{player}", player, pos, f"state.hands[{player!r}][{pos}]")
    return rows


def _history_draw_faces(history: Optional[dict[str, Any]]) -> list[int]:
    """从旧版历史里抽出“抽牌事件”的牌面序列（按事件顺序）。"""
    if not history:
        return []
    events = history.get("draw_events") or history.get("draws") or []
    faces: list[int] = []
    for ev in events:
        if isinstance(ev, int):
            faces.append(int(ev))
        elif isinstance(ev, dict):
            for k in ("face", "face_id", "number", "drawn_face"):
                if isinstance(ev.get(k), int):
                    faces.append(int(ev[k]))
                    break
    return faces


def _assign_independent_copies(
    rows: list[dict[str, Any]], total_copies: dict[int, int],
) -> dict[int, int]:
    """给“该牌面全牌局只有一份副本”的实例分配 print_index=0。

    这类牌面在任何区域里都不会与同名牌混淆，区域识别与抽牌历史都足以定案。
    """
    resolved: dict[int, int] = {}
    for idx, row in enumerate(rows):
        face = row["old_face"]
        if total_copies.get(face, 0) == 1:
            resolved[idx] = 0
    return resolved


def _same_face_cards(rows: list[dict[str, Any]]) -> dict[int, list[int]]:
    by_face: dict[int, list[int]] = {}
    for idx, row in enumerate(rows):
        by_face.setdefault(row["old_face"], []).append(idx)
    return by_face


def _private_holder_conflicts(decisions: list[InstanceDecision]) -> list[str]:
    """检查“不存在同一牌面不同实例之间的私人持有者交换”。

    对同一牌面，把最终 print_index 归一后，若两个明显不同的旧牌位被并到
    相同的实例，说明发生了实例交换/合并，属于禁止行为。
    """
    conflicts: list[str] = []
    seen: dict[tuple[int, int], InstanceDecision] = {}
    for d in decisions:
        if d.print_index is None:
            continue
        key = (d.old_face, d.print_index)
        if key in seen:
            prev = seen[key]
            conflicts.append(
                f"旧牌位 {prev.old_iid}（{prev.old_zone}）与 {d.old_iid}（{d.old_zone}）"
                f"被并到同一实例 {d.new_instance}，违反实例唯一/不得交换持有者"
            )
        else:
            seen[key] = d
    return conflicts


PUBLIC_ZONE_ORDER = {"draw": 0, "discard": 1, "table": 2, "exile": 3}


def _region_first(rows, total_copies, by_face):
    """策略一：先按手牌区域识别实例。

    - 单副本牌面：区域直接可见唯一副本，定 print_index=0。
    - 多副本牌面：
        * 全部位于互不相同的公开区（draw/discard/table/exile）：占区可唯一
          区分每个副本，按公开区固定次序（牌库→弃牌→桌面→移出）确定实例，
          不会交换私牌持有者；
        * 有任何副本落在手牌（私人区）：不凭占区强行分配，显式未定，
          以免交换两位私人持有者；
        * 同区存在多份副本：占区无法区分，显式未定。
    """
    decisions: list[InstanceDecision] = []
    for idx, row in enumerate(rows):
        face = row["old_face"]
        copies = total_copies.get(face, 0)
        species = species_of(face)
        if copies == 1:
            pi: Optional[int] = 0
            status = "decided"
            evidence = EVIDENCE_SUFFICIENT
            note = "该牌面全牌局仅此一份副本，按区域直接识别"
            confidence = 1.0
        else:
            zones = [rows[i]["old_zone"] for i in by_face[face]]
            has_hand = any(z.startswith("hand:") for z in zones)
            distinct = len(set(zones))
            if distinct == copies and not has_hand:
                pi = PUBLIC_ZONE_ORDER.get(row["old_zone"])
                if pi is not None:
                    status = "decided"
                    evidence = EVIDENCE_SUFFICIENT
                    note = (
                        f"牌面 {face} 的 {copies} 份副本各占一个公开区"
                        f"（{', '.join(zones)}），按公开区次序确定实例"
                    )
                    confidence = 0.9
                else:
                    pi = None
                    status = "undetermined"
                    evidence = EVIDENCE_AMBIGUOUS
                    note = f"牌面 {face} 副本落在未知公开区，无法按占区定案"
                    confidence = 0.2
            elif has_hand:
                pi = None
                status = "undetermined"
                evidence = EVIDENCE_AMBIGUOUS
                note = (
                    f"牌面 {face} 的副本含手牌（私人区，{', '.join(zones)}）："
                    "占区区分会交换私人持有者，故显式未定，需历史事件恢复"
                )
                confidence = 0.15
            else:
                pi = None
                status = "undetermined"
                evidence = EVIDENCE_AMBIGUOUS
                note = (
                    f"牌面 {face} 的 {copies} 份副本存在同区多份"
                    f"（{', '.join(zones)}），占区无法区分，显式未定"
                )
                confidence = 0.2
        decisions.append(InstanceDecision(
            old_iid=row["old_iid"],
            old_face=face,
            old_zone=row["old_zone"],
            old_player=row["old_player"],
            new_species=species,
            new_instance=instance_of(face, pi) if pi is not None else None,
            print_index=pi,
            status=status,
            strategy="region-first",
            evidence=evidence,
            evidence_note=note,
            confidence=confidence,
        ))
    return decisions


def _history_binding(rows, by_face, history):
    """解析历史事件，尝试把事件绑定到某个具体副本 iid。"""
    raw_events = []
    if history:
        raw_events = history.get("draw_events") or history.get("draws") or []
    bound: dict[int, set[str]] = {}   # face -> 被事件明确绑定的 iid 集合
    order: dict[int, list[str]] = {}  # face -> 事件绑定的 iid 顺序
    for idx, ev in enumerate(raw_events):
        if not isinstance(ev, dict):
            continue
        face = None
        for k in ("face", "face_id", "number", "drawn_face"):
            if isinstance(ev.get(k), int):
                face = int(ev[k])
                break
        if face is None:
            continue
        target = None
        if isinstance(ev.get("iid"), str):
            candidate = ev["iid"]
            if candidate in {r["old_iid"] for r in rows}:
                target = candidate
        elif isinstance(ev.get("zone"), str):
            same_zone = [r for r in rows
                         if r["old_face"] == face and r["old_zone"] == ev["zone"]]
            if len(same_zone) == 1:
                target = same_zone[0]["old_iid"]
        elif isinstance(ev.get("player"), str):
            same_hand = [r for r in rows if r["old_face"] == face
                         and r["old_zone"] == f"hand:{ev['player']}"]
            if len(same_hand) == 1:
                target = same_hand[0]["old_iid"]
        if target is not None:
            bound.setdefault(face, set()).add(target)
            order.setdefault(face, []).append(target)
    return bound, order


def _history_first(rows, total_copies, by_face, history):
    """策略二：借历史抽牌事件恢复归属。

    - 单副本牌面：区域/历史一致可定。
    - 多副本牌面：只有当历史为**每一份**副本都提供了可唯一绑定的抽牌事件时，
      才按事件次序确定实例；否则显式未定（不臆测、不交换私人持有者）。
    """
    bound, order = _history_binding(rows, by_face, history)
    decisions: list[InstanceDecision] = []
    for idx, row in enumerate(rows):
        face = row["old_face"]
        copies = total_copies.get(face, 0)
        species = species_of(face)
        if copies == 1:
            pi: Optional[int] = 0
            status = "decided"
            evidence = EVIDENCE_SUFFICIENT
            note = "该牌面全牌局仅此一份副本，区域/历史均一致可定"
            confidence = 1.0
        else:
            copy_iids = {rows[i]["old_iid"] for i in by_face[face]}
            bound_for_face = bound.get(face, set())
            all_bound = copy_iids <= bound_for_face and len(bound_for_face) == len(copy_iids)
            if not history or not bound.get(face):
                pi = None
                status = "undetermined"
                evidence = EVIDENCE_NONE
                reason = "旧档未提供可绑定到具体副本的抽牌/弃牌历史事件"
                note = f"牌面 {face} 有 {copies} 份副本，{reason}，实例显式未定"
                confidence = 0.0 if not history else 0.1
            elif not all_bound:
                pi = None
                status = "undetermined"
                evidence = EVIDENCE_AMBIGUOUS
                note = (
                    f"牌面 {face} 有 {copies} 份副本，历史仅绑定 {len(bound_for_face)} 份，"
                    "证据不足以覆盖全部副本，实例显式未定"
                )
                confidence = 0.3
            else:
                seq = order.get(face, [])
                pi = seq.index(row["old_iid"])
                status = "decided"
                evidence = EVIDENCE_SUFFICIENT
                note = (
                    f"牌面 {face} 的 {copies} 份副本均由历史抽牌/弃牌事件唯一绑定，"
                    "按事件次序恢复实例"
                )
                confidence = 0.95
        decisions.append(InstanceDecision(
            old_iid=row["old_iid"],
            old_face=face,
            old_zone=row["old_zone"],
            old_player=row["old_player"],
            new_species=species,
            new_instance=instance_of(face, pi) if pi is not None else None,
            print_index=pi,
            status=status,
            strategy="history-first",
            evidence=evidence,
            evidence_note=note,
            confidence=confidence,
        ))
    return decisions


@dataclass
class MigrationResult:
    strategy: str
    decisions: list[InstanceDecision]
    mappings: list[dict[str, Any]]
    summary: dict[str, Any]
    conflicts: list[str] = field(default_factory=list)

    def correlated(self) -> dict[str, Any]:
        return {
            "strategy": self.strategy,
            "decisions": [d.to_dict() for d in self.decisions],
            "mappings": list(self.mappings),
            "summary": dict(self.summary),
            "conflicts": list(self.conflicts),
            "notices": [
                "旧序号已迁移为稳定牌种+实例双标识；牌种必然可定，"
                "重印牌实例在证据不足处显式标记为未定，未交换私人持有者。"
            ] + list(self.conflicts),
        }


def migrate_legacy_state(
    state: GameState,
    strategy: str = "region-first",
    history: Optional[dict[str, Any]] = None,
) -> MigrationResult:
    """把旧版按牌面序号建出的 GameState 迁移成双标识。

    返回 MigrationResult，且会就地更新 state.cards 的 print_index（证据充足处），
    为未定处置 None；同时在 state.migration 记录与两种策略对照的对应关系。
    不改动任何容器、不移动牌，因此各区域张数恒定。
    """
    if strategy not in ("region-first", "history-first"):
        raise ValueError(f"未知迁移策略：{strategy!r}")

    rows = _enumerate_old_instances(state)
    all_cards = list(state.cards.values())
    total_copies = _occurrence_count(all_cards)
    by_face = _same_face_cards(rows)

    if strategy == "region-first":
        decisions = _region_first(rows, total_copies, by_face)
    else:
        decisions = _history_first(rows, total_copies, by_face, history)

    conflicts = _private_holder_conflicts(decisions)

    mappings: list[dict[str, Any]] = []
    for row, d in zip(rows, decisions):
        mappings.append({
            "old_iid": row["old_iid"],
            "old_face": row["old_face"],
            "old_zone": row["old_zone"],
            "old_player": row["old_player"],
            "old_position": row["position"],
            "field_path": row["field_path"],
            "new_species": d.new_species,
            "new_instance": d.new_instance,
            "status": d.status,
            "strategy": d.strategy,
            "evidence": d.evidence,
            "evidence_note": d.evidence_note,
        })

    decided = sum(1 for d in decisions if d.status == "decided")
    undetermined = len(decisions) - decided
    summary = {
        "total": len(decisions),
        "decided": decided,
        "undetermined": undetermined,
        "species_resolved": len({d.old_face for d in decisions}),
        "strategy": strategy,
        "history_available": bool(_history_draw_faces(history)),
        "invariant_ok": not state.validate(),
    }

    # 就地更新牌实例序号（只改标识，不挪动容器）。
    resolved_by_iid = {d.old_iid: d for d in decisions}
    new_cards: dict[str, Card] = {}
    for iid, card in state.cards.items():
        d = resolved_by_iid.get(iid)
        new_cards[iid] = Card(
            iid=card.iid,
            face=card.face,
            name=card.name,
            print_index=d.print_index if d is not None else card.print_index,
        )
    state.cards = new_cards

    state.migratable = True
    state.migration = {
        "strategy": strategy,
        "summary": summary,
        "mappings": mappings,
        "conflicts": conflicts,
    }

    return MigrationResult(
        strategy=strategy,
        decisions=decisions,
        mappings=mappings,
        summary=summary,
        conflicts=conflicts,
    )


def compare_strategies(
    state: GameState,
    history: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """在同一旧局面上并排比较两种实例归属策略。

    返回结构：
      - region_first / history_first：两种策略的关联证据
      - instance_diff：逐旧实例（按 field_path）看两种策略给出的实例
    """
    # 用一份 pure 状态副本分别迁移，避免就地更新互相污染。
    def clone() -> GameState:
        return GameState(
            cards=dict(state.cards),
            draw=list(state.draw),
            discard=list(state.discard),
            table=list(state.table),
            exile=list(state.exile),
            hands={p: list(ids) for p, ids in state.hands.items()},
            round_no=state.round_no,
            phase=state.phase,
            original_faces=list(state.original_faces),
            original_iids=list(state.original_iids),
            scenario_key=state.scenario_key,
        )

    region = migrate_legacy_state(clone(), "region-first", history)
    hist = migrate_legacy_state(clone(), "history-first", history)

    diff: list[dict[str, Any]] = []
    for r, h in zip(region.mappings, hist.mappings):
        diff.append({
            "old_iid": r["old_iid"],
            "old_face": r["old_face"],
            "old_zone": r["old_zone"],
            "field_path": r["field_path"],
            "region_instance": r["new_instance"],
            "region_status": r["status"],
            "region_note": r["evidence_note"],
            "history_instance": h["new_instance"],
            "history_status": h["status"],
            "history_note": h["evidence_note"],
            "same": (r["new_instance"] == h["new_instance"]
                     and r["status"] == h["status"]),
        })

    region_undet = sum(1 for d in region.decisions if d.status == "undetermined")
    hist_undet = sum(1 for d in hist.decisions if d.status == "undetermined")
    return {
        "region_first": region.correlated(),
        "history_first": hist.correlated(),
        "instance_diff": diff,
        "summary": {
            "total": len(diff),
            "region_undetermined": region_undet,
            "history_undetermined": hist_undet,
            "differing": sum(1 for d in diff if not d["same"]),
            "different_faces": sorted({
                d["old_face"] for d in diff if not d["same"]
            }),
            "history_available": bool(_history_draw_faces(history)),
        },
        "notices": [
            "并排比较两种实例归属策略：证据不足处两种策略都显式未定，"
            "且均未交换私人持有者。",
        ],
    }


def legacy_face_sequence(state: GameState) -> dict[str, Any]:
    """生成“旧版闸口”：完全按旧序号、不带实例序号的只读字段视图。

    这是虚拟桌面读取的旧存档入口数据；真正的迁移对照请用 migrate_legacy_state
    / compare_strategies，并保留每个牌位到原字段（field_path）的对应关系。
    """
    rows = _enumerate_old_instances(state)
    return {
        "kind": "legacy-face-sequence",
        "faces": [row["old_face"] for row in rows],
        "containers": {
            "draw": [r["old_iid"] for r in rows if r["old_zone"] == "draw"],
            "discard": [r["old_iid"] for r in rows if r["old_zone"] == "discard"],
            "table": [r["old_iid"] for r in rows if r["old_zone"] == "table"],
            "exile": [r["old_iid"] for r in rows if r["old_zone"] == "exile"],
            "hands": {
                p: [r["old_iid"] for r in rows if r["old_zone"] == f"hand:{p}"]
                for p in state.hands
            },
        },
        "field_map": [
            {"old_iid": r["old_iid"], "old_face": r["old_face"],
             "old_zone": r["old_zone"], "old_player": r["old_player"],
             "field_path": r["field_path"]}
            for r in rows
        ],
    }
