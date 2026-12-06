"""旧版牌面序号 → 稳定「牌种 + 实例」双标识迁移的回归。

覆盖需求要点：
- 旧序号迁移为双标识，牌种必可定；重印牌实例在证据不足时显式未定；
- 「先按手牌区域识别实例」与「借历史抽牌事件恢复归属」的对照；
- 证据不足不得交换私人持有者（手牌）；
- 旧版弃牌触发洗牌小牌堆经正常入口读取，保留到原字段的对应关系；
- 洗牌前一手的逐张来源对照；重开后读出流转清单；
- 保存后重载，新增的洗回处理仍指向原输入，并能重新取得流转清单。
"""
import json
import unittest

from actiondeck.compare import execute
from actiondeck.engine import PhasedEngine
from actiondeck.legacy import (
    compare_strategies,
    legacy_face_sequence,
    migrate_legacy_state,
)
from actiondeck.ledger import Ledger
from actiondeck.model import Card, GameState, species_of, instance_of
from actiondeck.rng import ScriptedRng
from actiondeck.savecodec import export_full_save, import_full_save, load_any_save
from actiondeck.scenarios import build_state, get_scenario


class TestDualIdentityModel(unittest.TestCase):
    def test_species_and_instance_properties(self):
        card = Card(iid="F07#1", face=7, name="掩护", print_index=1)
        self.assertEqual(card.species, "sp-07")
        self.assertEqual(card.instance, "in-07-1")
        self.assertEqual(card.badge, "F07#1")
        # 同牌种不同实例彼此区分
        other = Card(iid="F07#0", face=7, name="掩护", print_index=0)
        self.assertEqual(card.species, other.species)
        self.assertNotEqual(card.instance, other.instance)
        # 实例未定: instance=None
        undet = Card(iid="F07#0", face=7, name="掩护", print_index=None)
        self.assertIsNone(undet.instance)

    def test_container_map_exposes_species_and_instance(self):
        state = build_state(get_scenario("small_reshuffle"))
        row = next(r for r in state.container_map() if r["iid"] == "F07#1")
        self.assertEqual(row["species"], "sp-07")
        self.assertEqual(row["instance"], "in-07-1")


class TestLegacyMigrationRegionFirst(unittest.TestCase):
    def setUp(self):
        self.spec = get_scenario("legacy_seq")
        self.state = build_state(self.spec)
        self.result = migrate_legacy_state(self.state, "region-first")

    def test_species_always_resolved(self):
        for d in self.result.decisions:
            self.assertEqual(d.new_species, species_of(d.old_face))
            self.assertIsNotNone(d.new_species)

    def test_duplicates_without_evidence_are_explicitly_undetermined(self):
        dup = [d for d in self.result.decisions if d.old_face == 7]
        self.assertEqual(len(dup), 2)
        for d in dup:
            self.assertEqual(d.status, "undetermined")
            self.assertIsNone(d.print_index)
            self.assertIsNone(d.new_instance)
            self.assertEqual(d.evidence, "ambiguous")
        self.assertEqual(self.result.summary["undetermined"], 2)
        self.assertEqual(self.result.summary["decided"], 7)

    def test_containers_are_not_moved_and_invariant_holds(self):
        self.assertEqual(self.state.validate(), [])
        self.assertEqual(self.state.discard, ["F07#0"])
        self.assertEqual(self.state.table, ["F07#1"])
        self.assertEqual(sum(self.state.zone_counts().values()), 9)
        self.assertEqual(self.result.conflicts, [])

    def test_no_private_holder_swap(self):
        hands = {p: list(ids) for p, ids in self.state.hands.items()}
        self.assertEqual(hands["P1"], ["F05#0"])
        self.assertEqual(hands["P2"], ["F06#0"])
        # 迁移后手牌实例仍是各自原来唯一实例
        for iid in ("F05#0", "F06#0"):
            card = self.state.cards[iid]
            self.assertIsNotNone(card.instance)
        self.assertEqual(self.result.conflicts, [])

    def test_mappings_trace_back_to_original_field(self):
        paths = [m["field_path"] for m in self.result.mappings]
        self.assertIn("state.discard[0]", paths)
        self.assertIn("state.table[0]", paths)
        self.assertIn("state.hands['P1'][0]", paths)
        self.assertEqual(len(paths), 9)
        # 未定的映射仍然可追回原序号
        undet = [m for m in self.result.mappings if m["status"] == "undetermined"]
        self.assertEqual({m["old_face"] for m in undet}, {7})


class TestStrategyComparison(unittest.TestCase):
    def test_region_and_history_agree_that_duplicates_are_determined(self):
        state = build_state(get_scenario("legacy_seq"))
        data = compare_strategies(state)  # 无历史
        self.assertEqual(data["summary"]["history_available"], False)
        self.assertEqual(data["summary"]["region_undetermined"], 2)
        self.assertEqual(data["summary"]["history_undetermined"], 2)
        # 在本旧局面里两种策略都因证据不足显式未定，没有臆造差异
        self.assertEqual(data["summary"]["differing"], 0)
        undet = [d for d in data["instance_diff"] if d["old_face"] == 7]
        for d in undet:
            self.assertIsNone(d["region_instance"])
            self.assertIsNone(d["history_instance"])
            self.assertEqual(d["region_status"], "undetermined")
            self.assertEqual(d["history_status"], "undetermined")

    def test_history_insufficient_still_undetermined(self):
        state = build_state(get_scenario("legacy_seq"))
        # 历史里抽到 F07 两次，但旧事件未绑定到具体实例 -> 仍显式未定。
        history = {"draw_events": [{"face": 7}, {"face": 7}]}
        data = compare_strategies(state, history=history)
        self.assertEqual(data["summary"]["history_available"], True)
        for d in data["instance_diff"]:
            if d["old_face"] == 7:
                self.assertIsNone(d["history_instance"])
                self.assertEqual(d["history_status"], "undetermined")

    def test_region_strategy_identifies_single_copy_by_region(self):
        state = build_state(get_scenario("legacy_seq"))
        result = migrate_legacy_state(state, "region-first")
        single = [d for d in result.decisions if d.old_face != 7]
        self.assertEqual(len(single), 7)
        for d in single:
            self.assertEqual(d.status, "decided")
            self.assertEqual(d.new_instance, instance_of(d.old_face, 0))

    def test_no_strategy_swaps_private_holders(self):
        state = build_state(get_scenario("legacy_seq"))
        data = compare_strategies(state, history={"draw_events": [{"face": 7}]})
        self.assertEqual(data["region_first"]["conflicts"], [])
        self.assertEqual(data["history_first"]["conflicts"], [])


class TestLegacyEntryAndFlow(unittest.TestCase):
    def test_legacy_face_view_keeps_field_map(self):
        state = build_state(get_scenario("legacy_seq"))
        view = legacy_face_sequence(state)
        self.assertEqual(len(view["field_map"]), 9)
        self.assertEqual(sorted(view["faces"]), [1, 2, 3, 4, 5, 6, 7, 7, 9])
        for row in view["field_map"]:
            self.assertIn(row["field_path"], {
                "state.draw[0]", "state.draw[1]", "state.draw[2]", "state.draw[3]",
                "state.discard[0]", "state.table[0]", "state.exile[0]",
                "state.hands['P1'][0]", "state.hands['P2'][0]",
            })

    def test_legacy_scenario_draws_trigger_reshuffle_and_association(self):
        result = execute("legacy_seq", rng_values=[0])
        self.assertIsNone(result.error, result.error)
        self.assertTrue(result.state.migratable)
        assoc = [e for e in result.ledger.entries if e.kind == "conversion-association"]
        self.assertEqual(len(assoc), 1)
        a = assoc[0]
        # 被洗回的是 F07#0，它的实例未定，但原字段可追。
        undet = a.detail["undetermined_instances"]
        self.assertIn("F07#0", undet)
        row = next(x for x in a.detail["associations"] if x["iid"] == "F07#0")
        self.assertEqual(row["source_field"], "state.discard[0]")
        self.assertEqual(row["species"], "sp-07")
        self.assertIsNone(row["instance"])

    def test_before_after_shuffle_sources_match(self):
        result = execute("legacy_seq", rng_values=[0])
        entries = result.ledger.entries
        reshuffle = [e for e in entries if e.kind == "reshuffle"][0]
        pool = reshuffle.detail["pool"]
        self.assertEqual(pool, ["F07#0"])
        moves = [e for e in entries if e.kind == "reshuffle-move"]
        self.assertEqual([e.iid for e in moves], ["F07#0"])
        draws = [e for e in entries if e.kind == "move" and e.phase == "抽牌"]
        # 洗牌后抽牌来源为 draw，且只在这一处换到该实例
        for d in draws:
            self.assertEqual(d.from_key, "draw")
        self.assertEqual(result.state.validate(), [])
        self.assertEqual(sum(result.state.zone_counts().values()), 9)


class TestSaveReloadKeepsAssociation(unittest.TestCase):
    def test_roundtrip_keeps_migration_and_new_reshuffle_points_to_input(self):
        result = execute("legacy_seq", rng_values=[0])
        save = export_full_save(result.state, scenario=result.key, ledger=result.ledger)
        self.assertTrue(save["migratable"])
        self.assertIn("mappings", save["migration"])
        self.assertIn("conversion-association",
                      [e["kind"] for e in save["ledger"]])
        # 未定实例以 null 保存
        inst = {i["iid"]: i for i in save["original_instances"]}
        self.assertIsNone(inst["F07#0"]["print_index"])
        self.assertIsNone(inst["F07#0"]["instance"])

        state2, ledger2 = import_full_save(json.loads(json.dumps(save)))
        self.assertTrue(state2.migratable)
        self.assertEqual(state2.migration["strategy"], "region-first")
        self.assertIsNone(state2.cards["F07#0"].instance)
        self.assertEqual(state2.validate(), [])
        self.assertEqual(sum(state2.zone_counts().values()), 9)
        kinds = [e.kind for e in ledger2.entries]
        self.assertIn("conversion-association", kinds)
        assoc = [e for e in ledger2.entries if e.kind == "conversion-association"][0]
        self.assertEqual(
            next(x for x in assoc.detail["associations"] if x["iid"] == "F07#0")["source_field"],
            "state.discard[0]",
        )

    def test_loading_face_sequence_via_legacy_entry_migrates(self):
        loaded = load_any_save([7, 7, 1, 3, 1], migrate_legacy=True)
        self.assertEqual(loaded.kind, "face-seq")
        self.assertTrue(loaded.state.migratable)
        self.assertIsNotNone(loaded.migration)
        self.assertFalse(loaded.history_used)
        # 两个 7 与两个 1 都在牌库同区、证据不足 -> 共 4 张显式未定。
        self.assertEqual(loaded.migration["result"]["summary"]["undetermined"], 4)
        self.assertTrue(any("未定" in n for n in loaded.notices))


if __name__ == "__main__":
    unittest.main()
