"""旧版行动牌堆工程 -> 现行“牌种 + 实例”双标识的迁移。

旧版 ``actiondeck-project/v0`` 只记录旧牌面序号（``no`` 等），重复印刷牌
共享同一序号，无法仅凭序号区分物理实例。本模块提供三种归属口径并并排比较：

- ``zone``（先按手牌/占区识别实例）：只看迁移时点各容器的序号排列，按
  固定容器扫描顺序给重复序号依次分配 ``F{face:02d}#{k}``。它总能给出答案，
  但会把“实例的印刷/历史身份”按扫描顺序贴到现有槽位上，可能在两张同名
  私人持有牌之间交换稳定标识。
- ``history``（借历史抽牌事件恢复归属）：用旧档的初始发牌流水（与印刷
  序列逐条对齐的 placements）为每个印刷 occurrence 播种令牌，再按事件里
  的位置/洗牌轨迹做顺序保持回放，还原每个实例在快照中的槽位。
- ``evidence``（生产口径）：以占区为硬约束（持有人/容器绝不改变），用历史
  回放消除重印歧义；证据不足以唯一确定时显式标记 ``undetermined`` 并列出
  候选，绝不臆断、绝不交换私人持有者。

迁移结果同时产出：可直接进入现行引擎的 :class:`GameState`、由旧历史转换
而来的 :class:`Ledger`、可追到原字段的 ``field_map`` / ``provenance``、
两种策略的对照 ``comparison`` 以及逐张 ``source_audit``。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from .ledger import Ledger
from .model import DEFAULT_FACE_NAMES, Card, GameState, Zone, key_label, key_of
from .versioning import (
    CONTAINER_KEY_ALIASES,
    HAND_PLAYER_ALIASES,
    CURRENT_FORMAT,
    LEGACY_PROJECT_V0,
    MIGRATION_CONVERTER,
    detect_format,
    register_converter,
)


class MigrationError(ValueError):
    pass


# 容器扫描优先级：手牌区域最先（呼应“先按手牌区域识别实例”的朴素口径），
# 其余按旧版工程的常见字段顺序。
ZONE_SCAN_ORDER = [
    "hand:P1", "hand:P2",
    "draw", "discard", "table", "exile",
]

PILE_KEYS = {"draw", "discard"}  # 旧档中这两类数组为“牌顶在前”。


def face_iid(face: int, print_index: int) -> str:
    return f"F{int(face):02d}#{int(print_index)}"


def _serial_of(item: Any) -> Optional[int]:
    if isinstance(item, bool):
        return None
    if isinstance(item, int):
        return item
    if isinstance(item, dict):
        for key in ("no", "serial", "serial_no", "face", "face_id", "number", "face_number", "card_no"):
            value = item.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                return value
    return None


def _player_alias(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    text = str(raw).strip()
    if text in HAND_PLAYER_ALIASES:
        return HAND_PLAYER_ALIASES[text]
    if text.startswith("hand:"):
        return HAND_PLAYER_ALIASES.get(text.split(":", 1)[1], text.split(":", 1)[1].upper())
    return HAND_PLAYER_ALIASES.get(text.lower(), text.upper() if text else None)


def _container_key(raw_key: str) -> Optional[str]:
    if raw_key in ("draw", "discard", "table", "exile"):
        return raw_key
    if raw_key.startswith("hand:"):
        player = _player_alias(raw_key.split(":", 1)[1])
        return key_of(Zone.HAND,player or "P1")
    mapped = CONTAINER_KEY_ALIASES.get(raw_key) or CONTAINER_KEY_ALIASES.get(str(raw_key).lower())
    if mapped == "hand":
        return None
    return mapped


@dataclass
class Slot:
    key: str
    player: Optional[str]
    zone: str
    position: int          # 旧档数组中的下标（牌堆为牌顶在前）
    serial: int
    raw_path: str

    @property
    def is_private(self) -> bool:
        return self.key.startswith("hand:")


@dataclass
class Placement:
    serial: int
    key: str
    position: int
    raw_path: str
    event_seq: int = 0


@dataclass
class LegacyEvent:
    seq: int
    type: str
    raw: dict[str, Any]
    player: Optional[str] = None
    serial: Optional[int] = None


@dataclass
class NormalizedLegacy:
    raw: dict[str, Any]
    format_id: str
    title: str
    seed: Optional[int]
    catalog: dict[int, str]
    print_order: list[int]
    slots: list[Slot]
    placements: list[Placement]
    events: list[LegacyEvent]
    orientation: dict[str, str] = field(default_factory=dict)
    notices: list[str] = field(default_factory=list)


def _catalog_from(data: dict[str, Any]) -> dict[int, str]:
    catalog = dict(DEFAULT_FACE_NAMES)
    raw_catalog = data.get("face_catalog") or data.get("catalog") or data.get("card_catalog")
    if isinstance(raw_catalog, list):
        for item in raw_catalog:
            if isinstance(item, dict):
                no = _serial_of(item)
                name = item.get("name") or item.get("title")
                if no is not None and isinstance(name, str):
                    catalog[no] = name
            elif isinstance(item, (list, tuple)) and len(item) == 2:
                catalog[int(item[0])] = str(item[1])
    elif isinstance(raw_catalog, dict):
        for key, name in raw_catalog.items():
            try:
                catalog[int(key)] = str(name)
            except (TypeError, ValueError):
                continue
    return catalog


def _blob(data: dict[str, Any]) -> dict[str, Any]:
    for key in ("snapshot", "state", "layout", "table_layout", "current"):
        value = data.get(key)
        if isinstance(value, dict) and any(
            k in value for k in CONTAINER_KEY_ALIASES or ("hands",)
        ):
            return value
    return data


def _extract_slots(blob: dict[str, Any], data: dict[str, Any]) -> list[Slot]:
    slots: list[Slot] = []

    def add_container(raw_key: str, value: Any, path_prefix: str) -> None:
        key = _container_key(raw_key)
        if key is None:
            return
        if key.startswith("hand:"):
            player = key.split(":", 1)[1]
        else:
            player = None
        if isinstance(value, dict):
            # 也接受 {"P1": [...], ...} 之外的 {iids/cards: [...]} 形态。
            if "cards" in value or "iids" in value or "serial" in value:
                value = value.get("cards") or value.get("iids") or [value.get("serial")]
            else:
                value = list(value.values())[0] if value else []
        if not isinstance(value, list):
            return
        for pos, item in enumerate(value):
            serial = _serial_of(item)
            if serial is None:
                continue
            slots.append(Slot(
                key=key, player=player, zone=key.split(":", 1)[0],
                position=pos, serial=serial,
                raw_path=f"{path_prefix}[{pos}]" if not isinstance(item, dict) else f"{path_prefix}[{pos}]",
            ))

    # 非手牌容器：遍历已知别名，取第一个存在的字段。
    seen_zones: set[str] = set()
    for raw_key, zone in CONTAINER_KEY_ALIASES.items():
        if zone in seen_zones:
            continue
        if raw_key in blob:
            add_container(raw_key, blob[raw_key], f"snapshot.{raw_key}")
            seen_zones.add(zone)
        elif raw_key in data and blob is not data:
            add_container(raw_key, data[raw_key], raw_key)
            seen_zones.add(zone)

    # 手牌容器。
    hands = blob.get("hands") or blob.get("hand") or data.get("hands") or data.get("hand")
    if isinstance(hands, dict):
        for raw_player, ids in hands.items():
            player = _player_alias(raw_player) or str(raw_player).upper()
            key = key_of(Zone.HAND,player)
            if isinstance(ids, dict):
                ids = ids.get("cards") or ids.get("iids") or []
            if isinstance(ids, list):
                for pos, item in enumerate(ids):
                    serial = _serial_of(item)
                    if serial is None:
                        continue
                    slots.append(Slot(
                        key=key, player=player, zone="hand", position=pos, serial=serial,
                        raw_path=f"snapshot.hands.{raw_player}[{pos}]",
                    ))
    elif isinstance(hands, list):
        for pos, item in enumerate(hands):
            if isinstance(item, dict):
                player = _player_alias(item.get("player") or item.get("owner")) or "P1"
                ids = item.get("cards") or item.get("serials") or []
                for j, card in enumerate(ids):
                    serial = _serial_of(card)
                    if serial is not None:
                        key = key_of(Zone.HAND,player)
                        slots.append(Slot(key=key, player=player, zone="hand", position=j,
                                          serial=serial, raw_path=f"snapshot.hands[{pos}].cards[{j}]"))
    return slots


def _extract_print_order(data: dict[str, Any], placements: list[Placement]) -> list[int]:
    for key in ("print_order", "print_sequence", "deck_no_sequence", "original_serial_order",
                "original_faces", "faces"):
        value = data.get(key)
        if isinstance(value, list) and value and all(_serial_of(x) is not None for x in value):
            return [_serial_of(x) for x in value]  # type: ignore[misc]
    if placements:
        return [p.serial for p in placements]
    return []


def _extract_placements(data: dict[str, Any], events: list[LegacyEvent]) -> list[Placement]:
    placements: list[Placement] = []
    raw_lists: list[tuple[Any, int]] = []
    for ev in events:
        if ev.type == "setup":
            pl = ev.raw.get("placements") or ev.raw.get("deal") or ev.raw.get("deal_order")
            if isinstance(pl, list):
                raw_lists.append((pl, ev.seq))
    for key in ("setup_placements", "deal_order", "placements"):
        if isinstance(data.get(key), list):
            raw_lists.append((data[key], 0))
    for raw_list, event_seq in raw_lists:
        for i, item in enumerate(raw_list):
            if not isinstance(item, dict):
                continue
            serial = _serial_of(item)
            raw_key = item.get("to") or item.get("key") or item.get("container") or item.get("zone")
            position = item.get("position", item.get("index", item.get("slot", i)))
            key = _container_key(str(raw_key)) if raw_key is not None else None
            player = _player_alias(item.get("player") or item.get("owner"))
            if key is None and player is not None:
                key = key_of(Zone.HAND,player)
            if serial is None or key is None:
                continue
            placements.append(Placement(
                serial=serial, key=key, position=int(position),
                raw_path=f"history.setup.placements[{i}]", event_seq=event_seq,
            ))
    return placements


_EVENT_TYPE_MAP = {
    "setup": "setup", "初始布置": "setup", "deal": "setup", "发牌": "setup",
    "draw": "draw", "draw_card": "draw", "摸牌": "draw", "抽牌": "draw", "draw-cards": "draw",
    "discard": "discard", "discard_card": "discard", "弃置": "discard", "弃牌": "discard",
    "exile": "exile", "remove": "exile", "移出游戏": "exile", "移出": "exile",
    "reshuffle": "reshuffle", "shuffle": "reshuffle", "洗牌": "reshuffle", "重洗": "reshuffle",
    "new_round": "new_round", "round": "new_round", "新回合": "new_round",
}


def _extract_events(data: dict[str, Any]) -> list[LegacyEvent]:
    raw_events = data.get("history") or data.get("events") or data.get("event_log") or data.get("log")
    if not isinstance(raw_events, list):
        return []
    events: list[LegacyEvent] = []
    for i, row in enumerate(raw_events):
        if not isinstance(row, dict):
            continue
        raw_type = str(row.get("type") or row.get("op") or row.get("kind") or row.get("event") or "")
        etype = _EVENT_TYPE_MAP.get(raw_type, _EVENT_TYPE_MAP.get(raw_type.lower(), raw_type or "unknown"))
        events.append(LegacyEvent(
            seq=int(row.get("seq", i + 1)),
            type=etype,
            raw=row,
            player=_player_alias(row.get("player") or row.get("owner") or row.get("actor") or row.get("to_player")),
            serial=_serial_of(row.get("no") or row.get("serial") or row.get("card") or row.get("face")),
        ))
    events.sort(key=lambda e: e.seq)
    return events


def normalize_legacy(data: dict[str, Any]) -> NormalizedLegacy:
    info = detect_format(data)
    if info.family != "legacy-v0":
        raise MigrationError(f"不是旧版 v0 工程：识别结果为 {info.family}（{info.format_id}）")
    events = _extract_events(data)
    placements = _extract_placements(data, events)
    blob = _blob(data)
    slots = _extract_slots(blob, data)
    if not slots:
        raise MigrationError("旧档中没有解析到任何容器牌槽（期望 snapshot.draw_pile/discard_pile/hands 等字段）")
    print_order = _extract_print_order(data, placements)

    seed = data.get("seed")
    if seed is None:
        seed = data.get("rng_seed")
    seed_int = int(seed) if isinstance(seed, int) and not isinstance(seed, bool) else None

    orientation = {key: ("top-first" if key in PILE_KEYS else "as-listed")
                   for key in {s.key for s in slots}}
    norm = NormalizedLegacy(
        raw=data,
        format_id=info.format_id or LEGACY_PROJECT_V0,
        title=str(data.get("project_title") or data.get("title") or "旧版小牌堆工程"),
        seed=seed_int,
        catalog=_catalog_from(data),
        print_order=print_order,
        slots=slots,
        placements=placements,
        events=events,
        orientation=orientation,
        notices=list(info.notes),
    )
    _validate_counts(norm)
    return norm


def _validate_counts(norm: NormalizedLegacy) -> None:
    """占区序号总数应与印刷序列（若有）一致；不一致只告警不臆造。"""
    slot_counts: dict[int, int] = {}
    for s in norm.slots:
        slot_counts[s.serial] = slot_counts.get(s.serial, 0) + 1
    if norm.print_order:
        print_counts: dict[int, int] = {}
        for f in norm.print_order:
            print_counts[f] = print_counts.get(f, 0) + 1
        if print_counts != slot_counts:
            norm.notices.append(
                "印刷序列与快照占区的序号 multiset 不一致："
                f"print_order={print_counts} vs snapshot={slot_counts}；"
                "迁移以占区为硬约束，历史仅用于消歧。"
            )
    if norm.placements and norm.print_order and [p.serial for p in norm.placements] != norm.print_order:
        norm.notices.append("setup.placements 顺序与 print_order 不完全一致；历史回放以 placements 播种为准。")


# ---------------- 标识命名空间 ----------------

def namespace_tokens(print_order: list[int]) -> dict[int, list[str]]:
    counters: dict[int, int] = {}
    tokens: dict[int, list[str]] = {}
    for face in print_order:
        k = counters.get(face, 0)
        counters[face] = k + 1
        tokens.setdefault(face, []).append(face_iid(face, k))
    return tokens


def all_canonical_iids(norm: NormalizedLegacy) -> list[str]:
    """按印刷序列顺序的规范 iid；无印刷序列时按占区首次出现顺序补号。"""
    if norm.print_order:
        return [face_iid(f, [x for x in norm.print_order[:i]].count(f))
                for i, f in enumerate(norm.print_order)]
    seen: dict[int, int] = {}
    out: list[str] = []
    for slot in norm.slots:
        k = seen.get(slot.serial, 0)
        seen[slot.serial] = k + 1
        out.append(face_iid(slot.serial, k))
    return out


# ---------------- 策略一：先按占区/手牌扫描 ----------------

def attribute_by_zone(norm: NormalizedLegacy) -> list[dict[str, Any]]:
    """朴素占区口径：按 ZONE_SCAN_ORDER 扫描槽位，重复序号依次分配实例号。"""
    by_key: dict[str, list[Slot]] = {}
    for slot in norm.slots:
        by_key.setdefault(slot.key, []).append(slot)
    rows: list[dict[str, Any]] = []
    counters: dict[int, int] = {}
    ordered_keys = [k for k in ZONE_SCAN_ORDER if k in by_key]
    ordered_keys += sorted(k for k in by_key if k not in ordered_keys)
    for key in ordered_keys:
        for slot in sorted(by_key[key], key=lambda s: s.position):
            k = counters.get(slot.serial, 0)
            counters[slot.serial] = k + 1
            iid = face_iid(slot.serial, k)
            rows.append({
                "key": slot.key, "player": slot.player, "zone": slot.zone,
                "position": slot.position, "serial": slot.serial,
                "raw_path": slot.raw_path,
                "iid": iid, "print_index": k,
                "status": "inferred-zone",
                "evidence": ["仅依据迁移时点占区排列；按手牌优先、容器扫描次序分配实例号"],
                "candidates": [],
            })
    return rows


# ---------------- 策略二：历史抽牌事件回放 ----------------

class HistoryTracker:
    """在旧档的“牌顶在前”数组约定上做顺序保持的令牌回放。"""

    def __init__(self, norm: NormalizedLegacy):
        self.norm = norm
        self.containers: dict[str, list[str]] = {}
        self.paths: dict[str, list[dict[str, Any]]] = {}
        self.seed_evidence: dict[str, list[str]] = {}
        self._seed()

    def _place(self, key: str, position: int, token: str, evidence: str) -> None:
        arr = self.containers.setdefault(key, [])
        while len(arr) <= position:
            arr.append(None)  # type: ignore[arg-type]
        if arr[position] is not None and arr[position] != token:
            raise MigrationError(f"播种位置冲突：{key}[{position}] 同时映射 {arr[position]} 与 {token}")
        arr[position] = token
        self.paths.setdefault(token, []).append({"stage": "setup", "key": key, "position": position,
                                                 "evidence": evidence})
        self.seed_evidence.setdefault(token, []).append(evidence)

    def _seed(self) -> None:
        if not self.norm.placements:
            return
        counters: dict[int, int] = {}
        for p in self.norm.placements:
            k = counters.get(p.serial, 0)
            counters[p.serial] = k + 1
            token = face_iid(p.serial, k)
            self._place(p.key, p.position, token,
                        f"setup.placements 第 {p.event_seq or '?'} 条：旧序号 {p.serial} → {p.raw_path}")

    def _drop_none(self) -> None:
        for key, arr in list(self.containers.items()):
            self.containers[key] = [t for t in arr if t is not None]

    def location_of(self, token: str) -> tuple[Optional[str], Optional[int]]:
        for key, arr in self.containers.items():
            for pos, t in enumerate(arr):
                if t == token:
                    return key, pos
        return None, None

    def apply(self, ev: LegacyEvent) -> None:
        raw = ev.raw
        if ev.type == "setup":
            return
        if ev.type == "draw":
            source = _container_key(str(raw.get("source") or raw.get("from") or raw.get("from_key") or "draw")) or "draw"
            player = ev.player or raw.get("player") or "P1"
            target = key_of(Zone.HAND,player)
            index = int(raw.get("drawn_index", raw.get("position", raw.get("top_index", 0))) or 0)
            arr = self.containers.get(source, [])
            if not arr or index >= len(arr) or arr[index] is None:
                # 播种不完整时无法位置追踪：记录为不可回放事件，交由证据融合标未定。
                self.unplayable.append(ev.seq)
                return
            token = arr.pop(index)
            self.containers.setdefault(target, []).append(token)
            self.paths.setdefault(token, []).append({
                "stage": "draw", "event_seq": ev.seq, "player": player,
                "from_key": source, "to_key": target, "position": index,
                "evidence": f"history[{ev.seq}] 抽牌事件：{player} 从 {source}[{index}] 取得",
            })
        elif ev.type == "discard":
            source = _container_key(str(raw.get("from_key") or raw.get("from") or raw.get("source") or ""))
            target = _container_key(str(raw.get("to_key") or raw.get("to") or raw.get("target") or "discard")) or "discard"
            index = raw.get("from_index", raw.get("position"))
            token = None
            if source and source in self.containers and index is not None:
                arr = self.containers[source]
                idx = int(index)
                if 0 <= idx < len(arr) and arr[idx] is not None:
                    token = arr.pop(idx)
            elif ev.serial is not None:
                for key in ([source] if source else list(self.containers)):
                    arr = self.containers.get(key, [])
                    for pos, t in enumerate(arr):
                        if t and t.startswith(f"F{ev.serial:02d}#"):
                            token = arr.pop(pos)
                            source = key
                            break
                    if token:
                        break
            if token is None:
                self.unplayable.append(ev.seq)
                return
            self.containers.setdefault(target, []).insert(0, token) if target in PILE_KEYS else \
                self.containers.setdefault(target, []).append(token)
            self.paths.setdefault(token, []).append({
                "stage": "discard", "event_seq": ev.seq, "player": ev.player,
                "from_key": source, "to_key": target,
                "evidence": f"history[{ev.seq}] 弃置事件：{source} → {target}",
            })
        elif ev.type == "exile":
            source = _container_key(str(raw.get("from_key") or raw.get("from") or ""))
            target = "exile"
            token = None
            if source and source in self.containers:
                arr = self.containers[source]
                for pos, t in enumerate(arr):
                    if t is not None and (ev.serial is None or t.startswith(f"F{ev.serial:02d}#")):
                        token = arr.pop(pos)
                        break
            if token is None:
                self.unplayable.append(ev.seq)
                return
            self.containers.setdefault(target, []).append(token)
            self.paths.setdefault(token, []).append({
                "stage": "exile", "event_seq": ev.seq,
                "from_key": source, "to_key": target,
                "evidence": f"history[{ev.seq}] 移出游戏事件：{source} → exile",
            })
        elif ev.type == "reshuffle":
            source = _container_key(str(raw.get("from_key") or raw.get("from") or "discard")) or "discard"
            target = _container_key(str(raw.get("to_key") or raw.get("to") or "draw")) or "draw"
            arr = [t for t in self.containers.get(source, []) if t is not None]
            picks = raw.get("picks") or raw.get("rng_picks") or []
            for pick in picks:
                i = int(pick["i"])
                j = int(pick["j"])
                if 0 < i < len(arr) and 0 <= j <= i:
                    arr[i], arr[j] = arr[j], arr[i]
            result = raw.get("result")
            if isinstance(result, list) and len(result) == len(arr) and all(isinstance(x, int) for x in result):
                # 只有序号结果、没有令牌轨迹时无法把重复序号对回令牌；保留 picks 回放结果。
                pass
            self.containers[source] = []
            self.containers[target] = list(arr)
            for token in arr:
                self.paths.setdefault(token, []).append({
                    "stage": "reshuffle", "event_seq": ev.seq,
                    "from_key": source, "to_key": target,
                    "evidence": f"history[{ev.seq}] 洗牌事件：{source} → {target}（按记录 picks 回放）",
                })

    def replay(self) -> None:
        self.unplayable: list[int] = []
        for ev in self.norm.events:
            self.apply(ev)
        self._drop_none()


def attribute_by_history(norm: NormalizedLegacy) -> tuple[list[dict[str, Any]], Optional[HistoryTracker]]:
    """用历史事件回放恢复每个快照槽位的实例；证据不全的重印槽位显式未定。"""
    tracker = HistoryTracker(norm)
    tracker.replay()

    # 回放终态：(key, position) -> token（旧档数组方向）。
    replay_slot_token: dict[tuple[str, int], str] = {}
    for key, arr in tracker.containers.items():
        for pos, token in enumerate(arr):
            if token is not None:
                replay_slot_token[(key, pos)] = token

    rows: list[dict[str, Any]] = []
    dup_faces = {f for f, count in _face_counts(norm.slots).items() if count > 1}
    namespace = namespace_tokens(norm.print_order) if norm.print_order else {}

    for slot in norm.slots:
        token = replay_slot_token.get((slot.key, slot.position))
        chain = tracker.paths.get(token or "", []) if token else []
        if token is not None and int(token.split("#")[0][1:]) == slot.serial:
            k = int(token.split("#")[1])
            rows.append({
                "key": slot.key, "player": slot.player, "zone": slot.zone,
                "position": slot.position, "serial": slot.serial,
                "raw_path": slot.raw_path,
                "iid": token, "print_index": k, "status": "resolved",
                "evidence": [c["evidence"] for c in chain if c.get("evidence")]
                            + [f"历史回放终态与占区槽位 {slot.key}[{slot.position}] 一致"],
                "candidates": [],
                "chain": chain,
            })
            continue

        # 回放没有覆盖该槽位。唯一牌面可由占区直接确定；重印牌证据不足。
        candidates = namespace.get(slot.serial, [face_iid(slot.serial, k)
                                                 for k in range(_face_counts(norm.slots).get(slot.serial, 1))])
        if slot.serial in dup_faces:
            touched = [e.seq for e in norm.events
                       if e.serial == slot.serial and e.type in ("draw", "discard", "reshuffle")]
            evidence = ["历史事件缺少可位置追踪的发牌/移动载荷，无法把重复序号对到具体印刷实例"]
            if touched:
                evidence.append(f"相关历史事件序号：{touched}（仅记录旧序号，不能区分重复印刷）")
            rows.append({
                "key": slot.key, "player": slot.player, "zone": slot.zone,
                "position": slot.position, "serial": slot.serial,
                "raw_path": slot.raw_path,
                "iid": None, "print_index": None, "status": "undetermined",
                "evidence": evidence, "candidates": candidates, "chain": [],
            })
        else:
            iid = candidates[0] if candidates else face_iid(slot.serial, 0)
            rows.append({
                "key": slot.key, "player": slot.player, "zone": slot.zone,
                "position": slot.position, "serial": slot.serial,
                "raw_path": slot.raw_path,
                "iid": iid, "print_index": int(iid.split("#")[1]),
                "status": "resolved",
                "evidence": ["该牌面全场仅一个实例，占区即可唯一确定双标识"],
                "candidates": [], "chain": [],
            })
    return rows, tracker


def _face_counts(slots: list[Slot]) -> dict[int, int]:
    counts: dict[int, int] = {}
    for s in slots:
        counts[s.serial] = counts.get(s.serial, 0) + 1
    return counts


# ---------------- 策略三：占区 + 历史融合（生产口径） ----------------

def attribute_by_evidence(
    norm: NormalizedLegacy,
    history_rows: list[dict[str, Any]],
    zone_rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """融合裁决：历史唯一且与占区一致则采纳；否则重印槽位显式未定。

    占区是不可破坏的硬约束：输出槽位的容器/持有人永远等于旧档快照，
    融合只决定“哪个稳定实例号贴到这个既有槽位”。
    """
    zone_by_slot = {(r["key"], r["position"]): r for r in zone_rows}
    hist_by_slot = {(r["key"], r["position"]): r for r in history_rows}
    fused: list[dict[str, Any]] = []
    for slot in norm.slots:
        h = hist_by_slot[(slot.key, slot.position)]
        z = zone_by_slot[(slot.key, slot.position)]
        row = dict(h)
        if h["status"] == "resolved" and h["iid"]:
            row["strategy"] = "evidence"
            row["fusion"] = "历史回放唯一追踪 + 占区锚定一致"
            fused.append(row)
            continue
        # 证据不足：保留占区槽位与私人持有人，临时贴一个扫描号仅用于可玩状态，
        # 但状态显式标 undetermined 并保留全部候选，绝不据此交换归属。
        provisional = z["iid"]
        row.update({
            "iid": provisional,
            "print_index": z["print_index"],
            "status": "undetermined",
            "strategy": "evidence",
            "fusion": "历史证据不足；保留旧档占区/持有人，实例号未定（临时扫描标识仅用于继续操作）",
            "candidates": h["candidates"] or z["candidates"] or [provisional],
            "zone_provisional_iid": provisional,
        })
        fused.append(row)
    return fused


def compare_attributions(norm: NormalizedLegacy) -> dict[str, Any]:
    zone_rows = attribute_by_zone(norm)
    history_rows, tracker = attribute_by_history(norm)
    evidence_rows = attribute_by_evidence(norm, history_rows, zone_rows)

    def slim(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{k: r[k] for k in ("key", "player", "position", "serial", "iid",
                                   "print_index", "status", "candidates")} for r in rows]

    z_map = {(r["key"], r["position"]): r for r in zone_rows}
    h_map = {(r["key"], r["position"]): r for r in history_rows}
    pair_diffs: list[dict[str, Any]] = []
    swap_risks: list[dict[str, Any]] = []
    zone_misassign = 0
    for face, count in sorted(_face_counts(norm.slots).items()):
        if count <= 1:
            continue
        slots_f = [s for s in norm.slots if s.serial == face]
        slot_rows = []
        for s in slots_f:
            zr, hr, er = z_map[(s.key, s.position)], h_map[(s.key, s.position)], \
                next(r for r in evidence_rows if r["key"] == s.key and r["position"] == s.position)
            agree = zr["iid"] == hr["iid"]
            if hr["status"] == "resolved" and not agree:
                zone_misassign += 1
                if s.is_private:
                    swap_risks.append({
                        "face": face, "key": s.key, "player": s.player,
                        "serial": face,
                        "zone_iid": zr["iid"], "history_iid": hr["iid"],
                        "detail": (f"朴素占区口径把 {s.player} 持有槽位标为 {zr['iid']}，"
                                   f"而抽牌历史回放指向 {hr['iid']}；若直接采用 zone 口径"
                                   "会在两名私人持有者之间交换稳定实例标识。"),
                    })
            slot_rows.append({
                "key": s.key, "player": s.player, "position": s.position,
                "raw_path": s.raw_path,
                "zone_iid": zr["iid"], "zone_status": zr["status"],
                "history_iid": hr["iid"], "history_status": hr["status"],
                "evidence_iid": er["iid"], "evidence_status": er["status"],
                "zone_history_agree": agree,
            })
        pair_diffs.append({
            "face": face, "name": norm.catalog.get(face, f"行动牌·{face:02d}"),
            "copies": count, "slots": slot_rows,
            "zone_history_diverges": any(not r["zone_history_agree"] and r["history_iid"]
                                        for r in slot_rows),
        })

    unresolved = [r for r in evidence_rows if r["status"] == "undetermined"]
    return {
        "strategies": {
            "zone": {"label": "先按手牌/占区识别实例", "rows": slim(zone_rows),
                     "resolved": len(zone_rows), "undetermined": 0},
            "history": {"label": "借历史抽牌事件恢复归属", "rows": slim(history_rows),
                        "resolved": sum(1 for r in history_rows if r["status"] == "resolved"),
                        "undetermined": sum(1 for r in history_rows if r["status"] == "undetermined")},
            "evidence": {"label": "占区 + 抽牌历史融合（生产迁移）", "rows": slim(evidence_rows),
                        "resolved": sum(1 for r in evidence_rows if r["status"] == "resolved"),
                        "undetermined": len(unresolved)},
        },
        "pair_diffs": pair_diffs,
        "swap_risks": swap_risks,
        "summary": {
            "slots": len(norm.slots),
            "duplicate_faces": [f for f, c in _face_counts(norm.slots).items() if c > 1],
            "zone_misassignments_vs_history": zone_misassign,
            "undetermined_slots": len(unresolved),
            "holder_integrity": True,
            "holder_integrity_note": "融合迁移逐槽保留旧档容器与私人持有人；未定实例只挂候选，不交换持有者。",
            "tracked_events": len(norm.events),
            "unplayable_events": getattr(tracker, "unplayable", []),
        },
    }


# ---------------- 来源逐张核对 ----------------

def reconcile_sources(norm: NormalizedLegacy, history_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    audit: list[dict[str, Any]] = []
    for row in history_rows:
        chain = row.get("chain") or []
        draw_step = next((c for c in reversed(chain) if c.get("stage") == "draw"), None)
        discard_step = next((c for c in reversed(chain) if c.get("stage") == "discard"), None)
        setup_step = next((c for c in chain if c.get("stage") == "setup"), None)
        if row["key"] == "discard":
            origin = (discard_step or setup_step or {}).get("evidence", "旧档弃牌堆既有牌（无更早移动事件）")
            origin_kind = "弃置事件来源" if discard_step else "开局占区"
        elif row["key"].startswith("hand:"):
            origin = (draw_step or setup_step or {}).get("evidence", "开局手牌")
            origin_kind = "历史摸牌来源" if draw_step else "开局持有"
        elif row["key"] == "draw":
            origin = (setup_step or {}).get("evidence", "牌库初始次序")
            origin_kind = "牌库占区"
        elif row["key"] == "exile":
            origin = (setup_step or {}).get("evidence", "开局移出游戏区")
            origin_kind = "独立区域占区"
        else:
            origin = (setup_step or {}).get("evidence", "桌面开局占区")
            origin_kind = "桌面占区"
        audit.append({
            "iid": row["iid"],
            "serial": row["serial"],
            "name": norm.catalog.get(row["serial"], f"行动牌·{row['serial']:02d}"),
            "current_key": row["key"],
            "container_label": key_label(row["key"]),
            "player": row["player"],
            "status": row["status"],
            "source_kind": origin_kind,
            "source_chain": [c.get("evidence", "") for c in chain if c.get("evidence")],
            "draw_source": (f"{draw_step['player']} 于历史事件 #{draw_step['event_seq']} "
                            f"从 {draw_step['from_key']} 摸得（位置 {draw_step['position']}）") if draw_step else None,
            "discard_source": (f"历史事件 #{discard_step['event_seq']} 弃置入 {discard_step['to_key']}")
                               if discard_step else ("开局即在弃牌堆（setup 占区）" if row["key"] == "discard" else None),
            "evidence": row["evidence"],
        })
    return audit


# ---------------- 字段对应表 ----------------

def build_field_map(norm: NormalizedLegacy) -> list[dict[str, str]]:
    return [
        {"legacy_path": "format / app+version", "target_path": "format",
         "transform": f"识别为 {norm.format_id}，转换声明为 {CURRENT_FORMAT}", "note": "版本识别由 actiondeck.versioning 完成"},
        {"legacy_path": "print_order / print_sequence[]（旧牌面序号）",
         "target_path": "original_faces[] + original_instances[].face/print_index/iid",
         "transform": "第 k 次出现的同序号 -> F{face:02d}#{k}",
         "note": "牌种=印刷序号对应的牌面；实例=同牌种第几张重复印刷"},
        {"legacy_path": "face_catalog[].no/name", "target_path": "cards.<iid>.face/name",
         "transform": "序号 no 关联牌种名称，缺失时用内置 1..12 目录", "note": "名称可追溯到旧目录字段"},
        {"legacy_path": "snapshot.draw_pile[]（牌顶在前）", "target_path": "containers.draw[]（导出仍牌顶在前）/ state.draw（内部末尾为牌顶，读取时反转）",
         "transform": "数组反转后装入内部列表", "note": "方向转换，避免牌顶颠倒"},
        {"legacy_path": "snapshot.discard_pile[]（牌顶/最近在前）", "target_path": "containers.discard[] / state.discard（反转）",
         "transform": "数组反转后装入内部列表", "note": "最近弃置对应内部列表末尾"},
        {"legacy_path": "snapshot.table[]", "target_path": "containers.table[] / state.table[]",
         "transform": "顺序直传", "note": "桌面公开区"},
        {"legacy_path": "snapshot.exile[]", "target_path": "containers.exile[] / state.exile[]",
         "transform": "顺序直传", "note": "移出游戏区独立，不参与洗回"},
        {"legacy_path": "snapshot.hands.P1/P2（别名 p1/玩家1 等）",
         "target_path": "containers.hands.P1/P2 / state.hands",
         "transform": "玩家别名归一为 P1/P2，顺序直传", "note": "私人持有者逐槽保留，不交换"},
        {"legacy_path": "history[] / events[]（旧事件类型与字段）",
         "target_path": "ledger[]（FlowEntry）",
         "transform": "旧 draw/discard/reshuffle/setup 映射为现行 phase/kind，detail.migrated_from 保留原事件序号",
         "note": "流转清单可追到原事件字段"},
        {"legacy_path": "history[setup].placements[]（no/to/position）",
         "target_path": "original_instances[].iid 与 setup 台账条目 detail.legacy_path",
         "transform": "与印刷序列逐条对齐播种实例令牌", "note": "重印牌区分实例的首要占区证据"},
        {"legacy_path": "seed / rng_seed", "target_path": "save.seed / 会话 SeededRng",
         "transform": "整数直传；缺省由会话给确定种子", "note": "迁移后的后续洗牌仍可复现"},
    ]


# ---------------- 旧台账 -> 现行 Ledger ----------------

def convert_ledger(norm: NormalizedLegacy, cards: dict[str, Card],
                   evidence_rows: list[dict[str, Any]]) -> Ledger:
    ledger = Ledger()
    row_by_slot = {(r["key"], r["position"]): r for r in evidence_rows}

    def card_for_iid(iid: Optional[str], serial: int) -> Card:
        if iid and iid in cards:
            return cards[iid]
        return cards[face_iid(serial, 0)]

    # setup placements 逐条转成初始布置台账（与现行 record_setup 同构）。
    for i, p in enumerate(norm.placements):
        counters: dict[int, int] = {}
        # placements 自身的 occurrence 序号即迁移播种序号。
        k = sum(1 for q in norm.placements[:i] if q.serial == p.serial)
        iid = face_iid(p.serial, k)
        card = cards.get(iid) or Card(iid=iid, face=p.serial,
                                       name=norm.catalog.get(p.serial, f"行动牌·{p.serial:02d}"),
                                       print_index=k)
        player = p.key.split(":", 1)[1] if p.key.startswith("hand:") else None
        if p.key == "draw":
            reveal = "旧档初始牌序：位于牌库，次序保密（v0 迁移）"
        elif p.key == "discard":
            reveal = "旧档开局即位于弃牌堆：牌面公开（v0 迁移）"
        elif p.key == "table":
            reveal = "旧档开局即在场：桌面公开（v0 迁移）"
        elif p.key == "exile":
            reveal = "旧档开局即移出游戏区：独立容器（v0 迁移）"
        else:
            reveal = f"旧档初始持有人 {player}：进入手牌，牌面未公开（v0 迁移）"
        ledger.add(
            phase="初始布置", kind="setup",
            reason="旧版 v0 工程迁移·初始布局（原字段 setup.placements）",
            reveal=reveal, card=card, player=player,
            from_key=None, to_key=p.key,
            detail={"migrated_from": norm.format_id, "converter": MIGRATION_CONVERTER,
                    "legacy_path": p.raw_path, "legacy_serial": p.serial,
                    "legacy_position": p.position},
        )

    # 其余历史事件：用融合行携带的回放链路把事件映射到实例；
    # 链路无法追踪的旧事件也原样保留为 legacy-event 条目，不丢历史。
    def rows_for_event(ev: LegacyEvent, stage: str) -> list[dict[str, Any]]:
        return [r for r in evidence_rows
                if any(c.get("event_seq") == ev.seq and c.get("stage") == stage
                       for c in r.get("chain", []))]

    def add_legacy_fallback(ev: LegacyEvent, label: str) -> None:
        ledger.add(
            phase="旧版历史", kind="legacy-event",
            reason=f"旧档{label}事件 #{ev.seq}（v0 迁移，实例未能位置追踪）",
            reveal=f"旧档记录：{ev.raw.get('note') or ev.type}（旧序号 {ev.serial}，玩家 {ev.player or '—'}）",
            player=ev.player,
            detail={"migrated_from": norm.format_id, "converter": MIGRATION_CONVERTER,
                    "legacy_event_seq": ev.seq, "legacy_type": ev.type,
                    "legacy_serial": ev.serial, "legacy_raw": ev.raw},
        )

    current_round = 1
    for ev in norm.events:
        raw_round = ev.raw.get("round")
        if raw_round is not None and int(raw_round) != current_round:
            current_round = int(raw_round)
            ledger.begin_round(current_round)
        if ev.type == "setup":
            continue
        if ev.type == "new_round":
            ledger.begin_round(int(ev.raw.get("round", current_round + 1)))
            continue
        if ev.type == "draw":
            player = ev.player or ev.raw.get("player") or "P1"
            target = key_of(Zone.HAND, player)
            affected = rows_for_event(ev, "draw")
            if not affected:
                add_legacy_fallback(ev, "抽牌")
                continue
            for r in affected:
                iid = r["iid"]
                card = cards.get(iid) if iid else None
                if card is None and ev.serial is not None:
                    card = card_for_iid(iid, ev.serial)
                if card is None:
                    add_legacy_fallback(ev, "抽牌")
                    continue
                step = next(c for c in r["chain"]
                            if c.get("event_seq") == ev.seq and c.get("stage") == "draw")
                unresolved = r["status"] == "undetermined"
                ledger.add(
                    phase="抽牌", kind="move",
                    reason=f"旧档历史抽牌事件 #{ev.seq}（v0 迁移）"
                           + ("；实例归属证据不足，按占区临时标识" if unresolved else ""),
                    reveal=f"旧档记录：第{ev.raw.get('round', 1)}轮·抽牌：{player} 取得 {card.badge}"
                           + ("（实例未定）" if unresolved else "（迁移还原）"),
                    card=card, player=player,
                    from_key=step.get("from_key", "draw"), to_key=target,
                    detail={"migrated_from": norm.format_id, "converter": MIGRATION_CONVERTER,
                            "legacy_event_seq": ev.seq, "legacy_type": ev.type,
                            "identity_status": r["status"], "candidates": r.get("candidates", [])},
                )
        elif ev.type in ("discard", "exile"):
            target = "exile" if ev.type == "exile" else "discard"
            affected = rows_for_event(ev, ev.type)
            if not affected:
                add_legacy_fallback(ev, "移出" if ev.type == "exile" else "弃置")
                continue
            for r in affected:
                iid = r["iid"]
                card = cards.get(iid) if iid else card_for_iid(iid, ev.serial or int(iid.split("#")[0][1:]))
                step = next(c for c in r["chain"]
                            if c.get("event_seq") == ev.seq and c.get("stage") == ev.type)
                ledger.add(
                    phase="移出游戏" if ev.type == "exile" else "弃置",
                    kind="move",
                    reason=f"旧档历史{('移出' if ev.type == 'exile' else '弃置')}事件 #{ev.seq}（v0 迁移）",
                    reveal=f"旧档记录事件 #{ev.seq}：{card.badge} 的容器流转（迁移还原）",
                    card=card, player=ev.player,
                    from_key=step.get("from_key"), to_key=target,
                    detail={"migrated_from": norm.format_id, "legacy_event_seq": ev.seq,
                            "legacy_type": ev.type, "identity_status": r["status"]},
                )
        elif ev.type == "reshuffle":
            ledger.add(
                phase="洗牌", kind="reshuffle",
                reason=f"旧档历史洗牌事件 #{ev.seq}（v0 迁移）",
                reveal=f"旧档记录的弃牌洗回（{len(ev.raw.get('pool') or ev.raw.get('result') or [])} 张）",
                from_key="discard", to_key="draw",
                detail={"migrated_from": norm.format_id, "legacy_event_seq": ev.seq,
                        "legacy_raw": ev.raw},
            )
        else:
            add_legacy_fallback(ev, "未映射")
    snap_round = norm.raw.get("snapshot", {}).get("round") if isinstance(norm.raw.get("snapshot"), dict) else None
    ledger.begin_round(int(snap_round or norm.raw.get("round", current_round)))
    return ledger


# ---------------- 主入口 ----------------

@dataclass
class MigrationResult:
    state: GameState
    ledger: Ledger
    report: dict[str, Any]
    seed: Optional[int]
    notices: list[str]


def _build_state(norm: NormalizedLegacy, evidence_rows: list[dict[str, Any]],
                 cards: dict[str, Card], original_iids: list[str]) -> GameState:
    state = GameState(
        cards=cards,
        original_faces=list(norm.print_order) if norm.print_order
        else [r["serial"] for r in evidence_rows],
        original_iids=original_iids,
        scenario_key=f"legacy-v0:{norm.title}"[:120],
    )
    # 按槽位把融合后的 iid 放入现行内部列表（牌堆内部末尾=牌顶，需反转方向）。
    for key in ("draw", "discard", "table", "exile"):
        slots_k = sorted((r for r in evidence_rows if r["key"] == key), key=lambda r: r["position"])
        legacy_order = [r["iid"] for r in slots_k]  # 旧档数组方向
        if key in PILE_KEYS:
            setattr(state, key, list(reversed(legacy_order)))
        else:
            setattr(state, key, legacy_order)
    hands: dict[str, list[str]] = {"P1": [], "P2": []}
    for r in sorted((r for r in evidence_rows if r["key"].startswith("hand:")),
                    key=lambda r: (r["key"], r["position"])):
        player = r["player"] or r["key"].split(":", 1)[1]
        hands.setdefault(player, []).append(r["iid"])
    state.hands = hands
    state.round_no = int((norm.raw.get("snapshot") or {}).get("round", 1)) if isinstance(
        norm.raw.get("snapshot"), dict) else int(norm.raw.get("round", 1))
    state.phase = "迁移载入"
    issues = state.validate()
    if issues:
        raise MigrationError("迁移结果不变量失败：" + "; ".join(issues))
    return state


def migrate_legacy(data: dict[str, Any], *, strategy: str = "evidence") -> MigrationResult:
    if strategy not in ("zone", "history", "evidence"):
        raise MigrationError(f"未知归属口径：{strategy!r}（可选 zone/history/evidence）")
    norm = normalize_legacy(data)
    comparison = compare_attributions(norm)
    history_rows = comparison["strategies"]["history"]["rows"]
    # compare_attributions 的 history rows 是 slim 版（无 chain）；重新取带 chain 的行做审计/台账。
    full_history_rows, tracker = attribute_by_history(norm)
    evidence_rows = attribute_by_evidence(
        norm, full_history_rows, attribute_by_zone(norm),
    )
    source_audit = reconcile_sources(norm, evidence_rows)
    field_map = build_field_map(norm)

    namespace = namespace_tokens(norm.print_order) if norm.print_order else {}
    cards: dict[str, Card] = {}
    original_iids: list[str] = []
    if norm.print_order:
        for face in norm.print_order:
            for iid in namespace.get(face, []):
                k = int(iid.split("#")[1])
                cards[iid] = Card(iid=iid, face=face,
                                  name=norm.catalog.get(face, f"行动牌·{face:02d}"),
                                  print_index=k)
        original_iids = [face_iid(f, sum(1 for x in norm.print_order[:i] if x == f))
                         for i, f in enumerate(norm.print_order)]
    else:
        original_iids = all_canonical_iids(norm)
        for iid in original_iids:
            face = int(iid.split("#")[0][1:])
            k = int(iid.split("#")[1])
            cards[iid] = Card(iid=iid, face=face,
                              name=norm.catalog.get(face, f"行动牌·{face:02d}"), print_index=k)

    state = _build_state(norm, evidence_rows, cards, original_iids)
    ledger = convert_ledger(norm, cards, evidence_rows)

    provenance = []
    for r in evidence_rows:
        candidates = r.get("candidates") or []
        provenance.append({
            "iid": r["iid"],
            "face": r["serial"],
            "name": norm.catalog.get(r["serial"], f"行动牌·{r['serial']:02d}"),
            "print_index": (int(r["iid"].split("#")[1]) if r["iid"] and "#" in r["iid"] else r.get("print_index")),
            "key": r["key"], "player": r["player"], "position": r["position"],
            "legacy_serial": r["serial"],
            "legacy_field": r["raw_path"],
            "resolution": r["status"],
            "fusion": r.get("fusion", ""),
            "candidates": candidates,
            "evidence": r.get("evidence", []),
        })

    unresolved = [p for p in provenance if p["resolution"] == "undetermined"]
    notices = list(norm.notices)
    notices.append(
        f"已识别旧版格式 {norm.format_id}，并经 {MIGRATION_CONVERTER} 转换为 {CURRENT_FORMAT} 双标识工程："
        f"{len(norm.slots)} 个牌槽、{len(norm.print_order) or len(norm.slots)} 张物理牌。"
    )
    dup_faces = comparison["summary"]["duplicate_faces"]
    if dup_faces:
        notices.append(
            "重印牌牌种：" + "、".join(f"F{f:02d}×{_face_counts(norm.slots)[f]}" for f in dup_faces)
            + "；融合口径依据占区 + 抽牌历史区分实例。"
        )
    if comparison["summary"]["zone_misassignments_vs_history"]:
        notices.append(
            f"朴素占区口径与历史回放有 {comparison['summary']['zone_misassignments_vs_history']} 个槽位的实例标识不一致"
            "（见归属对照）；生产迁移采纳历史证据，避免私人持有者标识被交换。"
        )
    if unresolved:
        notices.append(
            f"有 {len(unresolved)} 个重印槽位证据不足，已显式标记“未定”并保留候选；"
            "旧档中的私人持有人与占区原样保留，未做交换。"
        )
    else:
        notices.append("全部重印牌实例均由占区与抽牌历史唯一恢复，原持有者/容器保持不变。")

    report = {
        "converter": MIGRATION_CONVERTER,
        "source_format": norm.format_id,
        "target_format": CURRENT_FORMAT,
        "title": norm.title,
        "source": {
            "title": norm.title,
            "format": norm.format_id,
            "seed": norm.seed,
            "slot_count": len(norm.slots),
            "event_count": len(norm.events),
            "placement_count": len(norm.placements),
            "print_order": list(norm.print_order),
            "orientation": norm.orientation,
        },
        "field_map": field_map,
        "provenance": provenance,
        "attribution": comparison,
        "source_audit": source_audit,
        "unresolved": unresolved,
        "notices": notices,
        "requested_strategy": strategy,
    }
    state.migration = report
    return MigrationResult(state=state, ledger=ledger, report=report,
                           seed=norm.seed, notices=notices)


# 注册到版本转换注册表，供 versioning.convert 分派。
def _convert_legacy_dispatch(data: Any) -> MigrationResult:
    return migrate_legacy(data if isinstance(data, dict) else {})


register_converter("legacy-v0", _convert_legacy_dispatch)
