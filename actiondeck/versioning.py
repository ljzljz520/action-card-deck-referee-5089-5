"""行动牌堆存档的版本识别与转换注册。

历史上存在三类输入：
1. ``face-seq``：只给牌面编号的序列（如 ``[7,7,1]``），重复数字即重复印刷牌；
2. ``actiondeck-save/v1``：当前完整核验存档（双标识 iid + 容器 + 台账）；
3. ``actiondeck-project/v0`` / ``actiondeck-save/v0``：旧版工程文件，
   牌只以“旧牌面序号”（``no`` / ``serial`` 等字段）出现，重复印刷牌无法
   仅凭序号区分实例，需要 :mod:`actiondeck.migration` 依据占区与抽牌历史迁移。

本模块只做**识别与分派**，不依赖模型/存档模块，避免循环导入。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Optional

CURRENT_FORMAT = "actiondeck-save/v1"
MIGRATION_CONVERTER = "actiondeck-migration/1"

LEGACY_PROJECT_V0 = "actiondeck-project/v0"
LEGACY_SAVE_V0 = "actiondeck-save/v0"
LEGACY_ALIASES = (
    LEGACY_PROJECT_V0,
    LEGACY_SAVE_V0,
    "actiondeck-legacy/v0",
    "actiondeck-project/0.9",
)

# 旧版应用可能使用的 app 标记。
LEGACY_APP_MARKERS = {"action-deck", "action-deck-table", "actiondeck", "行动牌堆"}

# 旧版容器字段别名 -> 现行稳定容器键。
CONTAINER_KEY_ALIASES: dict[str, str] = {
    "draw_pile": "draw",
    "drawpile": "draw",
    "deck": "draw",
    "draw": "draw",
    "牌库": "draw",
    "牌堆": "draw",
    "discard_pile": "discard",
    "discardpile": "discard",
    "discard": "discard",
    "弃牌堆": "discard",
    "弃堆": "discard",
    "table_area": "table",
    "table": "table",
    "桌面": "table",
    "在场": "table",
    "exile_zone": "exile",
    "exile": "exile",
    "removed": "exile",
    "out_of_game": "exile",
    "移出游戏区": "exile",
    "移出游戏": "exile",
}

HAND_PLAYER_ALIASES: dict[str, str] = {
    "p1": "P1", "player1": "P1", "player_1": "P1", "hand_p1": "P1",
    "hand:P1": "P1", "P1": "P1", "玩家1": "P1", "红方": "P1",
    "p2": "P2", "player2": "P2", "player_2": "P2", "hand_p2": "P2",
    "hand:P2": "P2", "P2": "P2", "玩家2": "P2", "蓝方": "P2",
}


class FormatDetectionError(ValueError):
    """无法识别输入的行动牌堆格式。"""


@dataclass
class FormatInfo:
    family: str                 # "full-v1" | "legacy-v0" | "face-seq" | "unknown"
    format_id: Optional[str]   # 数据中声明的 format（若有）
    version: Optional[str]
    detected_by: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def is_legacy(self) -> bool:
        return self.family == "legacy-v0"

    def to_dict(self) -> dict[str, Any]:
        return {
            "family": self.family,
            "format": self.format_id,
            "version": self.version,
            "detected_by": self.detected_by,
            "notes": self.notes,
        }


def _is_int_like(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def detect_format(data: Any) -> FormatInfo:
    """识别任意读入数据属于哪一代行动牌堆格式。"""
    if isinstance(data, list):
        return FormatInfo(
            family="face-seq", format_id=None, version=None,
            detected_by=["top-level-list"],
            notes=["顶层为牌面序号列表，按纯序号存档处理。"],
        )

    if not isinstance(data, dict):
        return FormatInfo(family="unknown", format_id=None, version=None,
                          notes=[f"根节点类型 {type(data).__name__} 无法识别。"])

    fmt = data.get("format")
    fmt_str = str(fmt) if fmt is not None else None
    app = str(data.get("app", "")).strip()
    version = data.get("version")
    version_str = str(version) if version is not None else None

    # 1) 当前完整核验存档。
    if fmt_str == CURRENT_FORMAT and ("containers" in data or "original_instances" in data):
        return FormatInfo(
            family="full-v1", format_id=fmt_str, version="1",
            detected_by=["format==actiondeck-save/v1"],
            notes=["当前完整核验存档，含双标识实例、容器与台账。"],
        )
    if fmt_str == CURRENT_FORMAT:
        return FormatInfo(
            family="full-v1", format_id=fmt_str, version="1",
            detected_by=["format==actiondeck-save/v1"],
            notes=["声明为 v1，但缺少 containers/original_instances，按完整存档路径尝试恢复。"],
        )

    # 2) 旧版工程/存档：显式 format 别名。
    if fmt_str in LEGACY_ALIASES:
        return FormatInfo(
            family="legacy-v0", format_id=fmt_str, version=version_str or "0",
            detected_by=[f"format=={fmt_str}"],
            notes=["旧版行动牌堆工程：牌以旧牌面序号表示，需要迁移为牌种+实例双标识。"],
        )

    # 3) 旧版 app 标记 + 旧版字段形态（旧文件可能没有 format 字段）。
    legacy_shape_keys = (
        "print_order", "print_sequence", "deck_no_sequence", "original_serial_order",
        "snapshot", "layout_v0", "table_layout",
    )
    legacy_container_keys = (
        "draw_pile", "discard_pile", "table_area", "exile_zone",
        "deck", "discard", "hands", "hand",
    )
    has_legacy_shape = any(k in data for k in legacy_shape_keys)
    has_legacy_containers = any(k in data for k in legacy_container_keys)
    app_marker = app in LEGACY_APP_MARKERS or app.startswith("action-deck") or app.startswith("actiondeck")
    old_version = version_str in ("0", "0.9", "0.9.0", "0.9.3", "v0", "0.x") or _is_int_like(version) and int(version) == 0

    if (app_marker and (old_version or has_legacy_containers or has_legacy_shape)) or \
       (has_legacy_shape and has_legacy_containers):
        by = []
        if app_marker:
            by.append(f"app=={app!r}")
        if old_version:
            by.append(f"version=={version_str!r}")
        if has_legacy_shape:
            by.append("含旧版牌序字段(print_order/snapshot 等)")
        if has_legacy_containers:
            by.append("含旧版容器字段(draw_pile/discard_pile/hands 等)")
        return FormatInfo(
            family="legacy-v0", format_id=fmt_str or LEGACY_PROJECT_V0,
            version=version_str or "0.9",
            detected_by=by,
            notes=["按旧版 v0 工程识别：将依据占区与抽牌历史迁移重印牌实例。"],
        )

    # 4) 只给牌面编号的对象存档。
    for key in ("faces", "face_sequence", "deck", "cards", "sequence", "order"):
        value = data.get(key)
        if isinstance(value, list) and value and all(
            _is_int_like(x) or (isinstance(x, dict) and any(
                _is_int_like(x.get(k)) for k in ("face", "face_id", "number", "face_number", "no", "id")
            ))
            for x in value
        ):
            return FormatInfo(
                family="face-seq", format_id=fmt_str, version=None,
                detected_by=[f"list-field:{key}"],
                notes=[f"含纯牌面序号列表字段 {key}，按序号序列实例化。"],
            )

    # 5) 声明了未知 format。
    if fmt_str:
        return FormatInfo(
            family="unknown", format_id=fmt_str, version=version_str,
            detected_by=["declared-format"],
            notes=[f"未登记的格式标识 {fmt_str!r}；可在 versioning.CONVERTERS 注册转换器。"],
        )
    return FormatInfo(family="unknown", format_id=None, version=None,
                      notes=["无法识别的存档结构。"])


# 转换注册表：format family -> 转换函数（由 migration 模块注册，避免循环导入）。
CONVERTERS: dict[str, Callable[[Any], Any]] = {}


def register_converter(family: str, fn: Callable[[Any], Any]) -> None:
    CONVERTERS[family] = fn


def convert(data: Any) -> Any:
    """按识别结果分派到已注册转换器；返回值由具体转换器定义。"""
    info = detect_format(data)
    if info.family in CONVERTERS:
        return CONVERTERS[info.family](data)
    raise FormatDetectionError(
        f"没有可用的 {info.family} 转换器（format={info.format_id}）；"
        "legacy-v0 由 actiondeck.migration 提供转换。"
    )
