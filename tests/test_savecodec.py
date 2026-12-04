"""存档读取/保存回归：纯牌面序号存档与完整核验存档。"""
import json
import unittest

from actiondeck.compare import execute
from actiondeck.savecodec import (
    SaveFormatError,
    export_full_save,
    import_full_save,
    load_any_save,
    parse_face_sequence,
    state_from_face_sequence,
)


class TestFaceSequenceSave(unittest.TestCase):
    def test_bare_list_with_duplicates_instantiates_distinct_instances(self):
        faces = parse_face_sequence([7, 7, 1])
        self.assertEqual(faces, [7, 7, 1])
        state = state_from_face_sequence(faces)
        self.assertEqual(sorted(state.cards), ["F01#0", "F07#0", "F07#1"])
        # 约定首项为牌顶：第一次抽牌得到序列第一张 F07#0
        self.assertEqual(state.draw[-1], "F07#0")
        self.assertEqual(state.validate(), [])

    def test_object_forms(self):
        self.assertEqual(parse_face_sequence({"faces": [2, 2]}), [2, 2])
        self.assertEqual(parse_face_sequence({"cards": [{"face": 3}, {"face_id": 3}]}), [3, 3])
        self.assertEqual(parse_face_sequence({"deck": [{"number": 9}]}), [9])

    def test_load_any_save_reports_duplicates_notice(self):
        result = load_any_save([7, 7, 1, 3, 1])
        self.assertEqual(result.kind, "face-seq")
        self.assertEqual(result.state.total_instances(), 5)
        self.assertTrue(any("重复印刷牌" in n for n in result.notices))

    def test_garbage_rejected(self):
        with self.assertRaises(SaveFormatError):
            parse_face_sequence({"unknown": 1})
        with self.assertRaises(SaveFormatError):
            load_any_save({"format": "weird"})


class TestFullVerificationSave(unittest.TestCase):
    def test_export_import_roundtrip_preserves_original_order_and_holders(self):
        result = execute("small_reshuffle", rng_values=[0])
        save = export_full_save(
            result.state, scenario=result.key, seed=result.seed, ledger=result.ledger
        )
        # 含重复印刷牌的原始牌序
        self.assertEqual(save["format"], "actiondeck-save/v1")
        self.assertEqual(save["original_faces"], [1, 2, 3, 4, 5, 7, 7, 9])
        self.assertEqual(save["original_faces"].count(7), 2)
        self.assertEqual(len(save["original_instances"]), 8)
        # 持有人/容器清单覆盖每个实例
        self.assertEqual(len(save["holders"]), 8)
        holders = {h["iid"]: h for h in save["holders"]}
        self.assertEqual(holders["F07#0"]["zone"], "table")
        self.assertEqual(holders["F07#1"]["zone"], "hand")
        self.assertEqual(holders["F07#1"]["player"], "P1")
        self.assertEqual(holders["F09#0"]["zone"], "exile")

        # 重新恢复
        state2, ledger2 = import_full_save(save)
        self.assertEqual(state2.validate(), [])
        self.assertEqual(state2.draw, result.state.draw)
        self.assertEqual(state2.discard, result.state.discard)
        self.assertEqual(state2.table, result.state.table)
        self.assertEqual(state2.exile, result.state.exile)
        self.assertEqual(state2.hands, result.state.hands)
        self.assertEqual(state2.original_faces, result.state.original_faces)
        self.assertEqual(len(ledger2.entries), len(result.ledger.entries))
        self.assertEqual([e.seq for e in ledger2.entries],
                         [e.seq for e in result.ledger.entries])

        # load_any_save 自动识别完整存档
        loaded = load_any_save(json.loads(json.dumps(save)))
        self.assertEqual(loaded.kind, "full")
        self.assertIsNotNone(loaded.ledger)
        self.assertEqual(loaded.state.location_key("F07#0"), "table")

    def test_export_is_json_serializable(self):
        result = execute("single_discard")
        save = export_full_save(result.state, scenario=result.key, seed=result.seed,
                                ledger=result.ledger)
        text = json.dumps(save, ensure_ascii=False)
        self.assertIn("F07#1", text)
        self.assertIn("holders", text)


if __name__ == "__main__":
    unittest.main()
