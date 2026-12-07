"""行动牌堆（Action Deck）：弃牌触发洗牌的小牌堆实验台。"""

from .model import Card, GameState, Zone, ZONE_LABELS, face_name, instantiate_faces
from .rng import BoundedRandomSource, SeededRng, ScriptedRng, fisher_yates
from .ledger import Ledger, FlowEntry
from .engine import PhasedEngine, DeckExhaustedError, IllegalMoveError
from .compare import (
    RunResult,
    WholeTransactionEngine,
    execute,
    compare_runs,
    align_ledgers,
    location_diff,
)
from .savecodec import (
    SaveFormatError,
    LoadResult,
    parse_face_sequence,
    state_from_face_sequence,
    export_full_save,
    import_full_save,
    load_any_save,
)
from .scenarios import SCENARIOS, ScenarioSpec, get_scenario, build_state
from .versioning import (
    CURRENT_FORMAT,
    LEGACY_PROJECT_V0,
    FormatInfo,
    detect_format,
    convert as convert_format,
)
from .migration import (
    MigrationResult,
    MigrationError,
    migrate_legacy,
    normalize_legacy,
    attribute_by_zone,
    attribute_by_history,
    attribute_by_evidence,
    compare_attributions,
    reconcile_sources,
    build_field_map,
)

__version__ = "1.0.0"

__all__ = [
    "Card", "GameState", "Zone", "ZONE_LABELS", "face_name", "instantiate_faces",
    "BoundedRandomSource", "SeededRng", "ScriptedRng", "fisher_yates",
    "Ledger", "FlowEntry",
    "PhasedEngine", "DeckExhaustedError", "IllegalMoveError",
    "RunResult", "WholeTransactionEngine", "execute", "compare_runs",
    "align_ledgers", "location_diff",
    "SaveFormatError", "LoadResult", "parse_face_sequence",
    "state_from_face_sequence", "export_full_save", "import_full_save",
    "load_any_save",
    "SCENARIOS", "ScenarioSpec", "get_scenario", "build_state",
    "CURRENT_FORMAT", "LEGACY_PROJECT_V0", "FormatInfo", "detect_format", "convert_format",
    "MigrationResult", "MigrationError", "migrate_legacy", "normalize_legacy",
    "attribute_by_zone", "attribute_by_history", "attribute_by_evidence",
    "compare_attributions", "reconcile_sources", "build_field_map",
]
