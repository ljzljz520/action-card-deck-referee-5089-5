"""v0 旧版行动牌堆迁移、双口径归属对照、恒等复核与新 Web 路由的回归测试。

旧档样例位于仓库 fixtures/legacy/（自造的、带完整字段对应设计的 v0 档案）：
- actiondeck-project-v0-pre-reshuffle.json：洗牌前一手，含 F07/F02 两对重印牌，
  朴素占区与历史回放存在 4 槽分歧，其中 F02 是两名私人持有者之间的标识交换风险。
- actiondeck-project-v0-ambiguous-private.json：无布置、粗粒度事件，证据不足，
  两个 P1/P2 重印槽必须显式未定且不得交换持有人。
"""
import json
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from actiondeck import (
    detect_format,
    load_any_save,
    migrate_legacy,
    attribute_by_zone,
    attribute_by_history,
    compare_attributions,
    export_full_save,
    import_full_save,
)
from actiondeck.verification import verify_scenario
from actiondeck.web import make_server

ROOT = Path(__file__).resolve().parent.parent
FIXTURE_DIR = ROOT / "fixtures" / "legacy"
MAIN = FIXTURE_DIR / "actiondeck-project-v0-pre-reshuffle.json"
AMBIGUOUS = FIXTURE_DIR / "actiondeck-project-v0-ambiguous-private.json"


def load_fixture(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


class FormatDetectionTest(unittest.TestCase):
    def test_detect_legacy_explicit_formats(self):
        for fmt in ("actiondeck-project/v0", "actiondeck-save/v0",
                    "actiondeck-legacy/v0", "actiondeck-project/0.9"):
            info = detect_format({"format": fmt, "snapshot": {}})
            self.assertEqual(info.family, "legacy-v0", fmt)
            self.assertTrue(info.is_legacy)

    def test_detect_current_v1_and_face_sequence(self):
        info = detect_format({"format": "actiondeck-save/v1", "containers": {}})
        self.assertEqual(info.family, "full-v1")
        self.assertFalse(info.is_legacy)

        info = detect_format([3, 7, 7, 1])
        self.assertEqual(info.family, "face-seq")
        info = detect_format({"faces": [1, 2, 1], "note": "旧序号"})
        self.assertEqual(info.family, "face-seq")

    def test_app_marker_heuristic_detects_legacy(self):
        info = detect_format({"app": "action-deck-table", "version": "0.9.3",
                              "draw_pile": [], "discard_pile": [1]})
        self.assertEqual(info.family, "legacy-v0")


class MainLegacyMigrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = load_fixture(MAIN)
        cls.result = migrate_legacy(cls.data)
        cls.report = cls.result.report
        cls.state = cls.result.state

    def test_format_and_source_facts(self):
        self.assertEqual(self.report["source_format"], "actiondeck-project/v0")
        self.assertEqual(self.report["target_format"], "actiondeck-save/v1")
        self.assertEqual(self.report["converter"], "actiondeck-migration/1")
        self.assertEqual(self.report["source"]["print_order"],
                         [3, 7, 7, 1, 5, 6, 2, 2, 9, 8])
        self.assertEqual(self.report["source"]["slot_count"], 10)
        self.assertEqual(self.report["source"]["event_count"], 4)
        self.assertEqual(self.report["source"]["placement_count"], 10)

    def test_converted_state_dual_identity_layout(self):
        st = self.state
        self.assertEqual(st.draw, [])
        # v0 弃牌数组顶在前 [1,7]，反转后内部列表末尾（牌顶）为 F01#0。
        self.assertEqual(st.discard, ["F07#1", "F01#0"])
        self.assertEqual(st.table, ["F07#0"])
        self.assertEqual(st.exile, ["F09#0"])
        self.assertEqual(st.hands["P1"], ["F05#0", "F06#0", "F03#0", "F02#1"])
        self.assertEqual(st.hands["P2"], ["F08#0", "F02#0"])
        self.assertEqual(st.validate(), [])
        self.assertEqual(st.zone_counts and sum(st.zone_counts().values()), 10)
        self.assertEqual(st.total_instances(), 10)
        self.assertIs(st.migration, self.report)

    def test_converted_ledger_has_setup_and_three_draws(self):
        entries = self.result.ledger.entries
        self.assertEqual(len(entries), 13)
        self.assertEqual(sum(1 for e in entries if e.kind == "setup"), 10)
        moves = [e for e in entries if e.kind == "move" and e.to_key and e.to_key.startswith("hand:")]
        self.assertEqual([(e.iid, e.player) for e in moves], [
            ("F03#0", "P1"),
            ("F02#0", "P2"),
            ("F02#1", "P1"),
        ])
        # 迁移台账条目保留旧事件可追溯字段。
        draw_moves = [e for e in moves if e.detail.get("migrated_from")]
        self.assertEqual(len(draw_moves), 3)
        self.assertTrue(all(e.detail["legacy_event_seq"] in (2, 3, 4) for e in draw_moves))

    def test_three_strategy_comparison_and_swap_risks(self):
        comp = self.report["attribution"]
        summary = comp["summary"]
        self.assertEqual(summary["slots"], 10)
        self.assertEqual(summary["duplicate_faces"], [7, 2])
        self.assertEqual(summary["zone_misassignments_vs_history"], 4)
        self.assertEqual(summary["undetermined_slots"], 0)
        self.assertTrue(summary["holder_integrity"])
        self.assertEqual(summary["unplayable_events"], [])
        self.assertEqual(comp["strategies"]["zone"]["resolved"], 10)
        self.assertEqual(comp["strategies"]["history"]["resolved"], 10)
        self.assertEqual(comp["strategies"]["evidence"]["resolved"], 10)

        faces = {pd["face"]: pd for pd in comp["pair_diffs"]}
        self.assertTrue(faces[7]["zone_history_diverges"])
        self.assertTrue(faces[2]["zone_history_diverges"])
        f2_slots = {(s["player"], s["raw_path"]): s for s in faces[2]["slots"]}
        p1 = f2_slots[("P1", "snapshot.hands.P1[3]")]
        p2 = f2_slots[("P2", "snapshot.hands.P2[1]")]
        self.assertEqual((p1["zone_iid"], p1["history_iid"], p1["evidence_iid"]),
                         ("F02#0", "F02#1", "F02#1"))
        self.assertEqual((p2["zone_iid"], p2["history_iid"], p2["evidence_iid"]),
                         ("F02#1", "F02#0", "F02#0"))
        self.assertFalse(p1["zone_history_agree"])

        risks = comp["swap_risks"]
        self.assertEqual(len(risks), 2)
        self.assertEqual({r["player"] for r in risks}, {"P1", "P2"})
        for r in risks:
            self.assertEqual(r["face"], 2)
            self.assertNotEqual(r["zone_iid"], r["history_iid"])

    def test_direct_strategy_apis_are_consistent(self):
        norm = self.result and __import__("actiondeck.migration", fromlist=["normalize_legacy"]).normalize_legacy(self.data)
        zone_rows = attribute_by_zone(norm)
        self.assertEqual(len(zone_rows), 10)
        self.assertTrue(all(r["status"] == "inferred-zone" for r in zone_rows))
        history_rows, tracker = attribute_by_history(norm)
        self.assertEqual(len(history_rows), 10)
        self.assertEqual(tracker.unplayable, [])
        comp = compare_attributions(norm)
        self.assertEqual(len(comp["pair_diffs"]), 2)

    def test_provenance_and_field_map_traceability(self):
        prov = self.report["provenance"]
        self.assertEqual(len(prov), 10)
        by_field = {(p["legacy_field"], p["position"]): p for p in prov}
        p1 = next(p for p in prov if p["legacy_field"] == "snapshot.hands.P1[3]")
        p2 = next(p for p in prov if p["legacy_field"] == "snapshot.hands.P2[1]")
        self.assertEqual(p1["iid"], "F02#1")
        self.assertEqual(p2["iid"], "F02#0")
        self.assertEqual(p1["legacy_serial"], 2)
        self.assertEqual(p1["resolution"], "resolved")
        self.assertTrue(p1["evidence"])
        for p in prov:
            self.assertTrue(p["legacy_field"])
        self.assertEqual(
            {p["legacy_field"] for p in prov},
            {
                "snapshot.discard_pile[0]", "snapshot.discard_pile[1]",
                "snapshot.table[0]", "snapshot.exile[0]",
                "snapshot.hands.P1[0]", "snapshot.hands.P1[1]",
                "snapshot.hands.P1[2]", "snapshot.hands.P1[3]",
                "snapshot.hands.P2[0]", "snapshot.hands.P2[1]",
            },
        )

        fmap = self.report["field_map"]
        self.assertGreaterEqual(len(fmap), 10)
        for row in fmap:
            self.assertTrue(row["legacy_path"] and row["target_path"] and row["transform"] and row["note"])
        joined = json.dumps(fmap, ensure_ascii=False)
        self.assertIn("print_order", joined)
        self.assertIn("history", joined)
        self.assertIn("draw_pile", joined)

    def test_source_audit_compares_draw_and_discard_sources(self):
        audit = self.report["source_audit"]
        self.assertEqual(len(audit), 10)
        p1_f03 = next(a for a in audit if a["iid"] == "F03#0")
        self.assertEqual(p1_f03["current_key"], "hand:P1")
        self.assertIn("历史事件 #2", p1_f03["draw_source"])
        self.assertIn("P1", p1_f03["draw_source"])
        self.assertIsNone(p1_f03["discard_source"])
        f01 = next(a for a in audit if a["iid"] == "F01#0")
        self.assertEqual(f01["current_key"], "discard")
        self.assertIn("开局即在弃牌堆", f01["discard_source"])
        # F02#0 经历史 seq3 由 P2 摸得；F02#1 经 seq4 由 P1 摸得。
        f020 = next(a for a in audit if a["iid"] == "F02#0")
        f021 = next(a for a in audit if a["iid"] == "F02#1")
        self.assertIn("#3", f020["draw_source"])
        self.assertIn("P2", f020["draw_source"])
        self.assertIn("#4", f021["draw_source"])
        self.assertIn("P1", f021["draw_source"])

    def test_legacy_to_v1_save_roundtrip_keeps_provenance_and_ledger(self):
        save = export_full_save(self.state, seed=self.result.seed, ledger=self.result.ledger)
        self.assertEqual(save["format"], "actiondeck-save/v1")
        self.assertIsNotNone(save["migration"])
        self.assertEqual(save["migration"]["source_format"], "actiondeck-project/v0")
        self.assertEqual(len(save["migration"]["provenance"]), 10)
        self.assertEqual(len(save["ledger"]), 13)

        state2, ledger2 = import_full_save(save)
        self.assertEqual(state2.zone_counts(), self.state.zone_counts())
        self.assertEqual(len(ledger2.entries), 13)
        self.assertEqual(state2.migration["provenance"], self.report["provenance"])

        # 经统一读取入口再次载入 v1 存档：迁移报告仍指向原始 v0 输入。
        loaded = load_any_save(save)
        self.assertEqual(loaded.kind, "full")
        self.assertEqual(loaded.migration["source_format"], "actiondeck-project/v0")
        self.assertEqual(len(loaded.ledger.entries), 13)


class AmbiguousLegacyMigrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = load_fixture(AMBIGUOUS)
        cls.result = migrate_legacy(cls.data)
        cls.report = cls.result.report

    def test_two_private_slots_explicitly_undetermined_with_candidates(self):
        unresolved = self.report["unresolved"]
        self.assertEqual(len(unresolved), 2)
        paths = sorted(p["legacy_field"] for p in unresolved)
        self.assertEqual(paths, ["snapshot.hands.P1[0]", "snapshot.hands.P2[0]"])
        for p in unresolved:
            self.assertEqual(p["resolution"], "undetermined")
            self.assertEqual(sorted(p["candidates"]), ["F02#0", "F02#1"])
            self.assertIn("未定", p["fusion"])

        comp = self.report["attribution"]
        self.assertEqual(comp["summary"]["undetermined_slots"], 2)
        self.assertEqual(comp["strategies"]["history"]["undetermined"], 2)
        self.assertEqual(comp["strategies"]["evidence"]["undetermined"], 2)
        # 系统弃权：没有任何交换风险。
        self.assertEqual(comp["swap_risks"], [])
        self.assertTrue(comp["summary"]["holder_integrity"])

    def test_holders_and_invariant_preserved_under_provisional_ids(self):
        st = self.result.state
        self.assertEqual(st.hands["P1"], ["F02#0"])
        self.assertEqual(st.hands["P2"], ["F02#1"])
        self.assertEqual(st.discard, ["F01#0"])
        self.assertEqual(st.exile, ["F09#0"])
        self.assertEqual(st.validate(), [])
        self.assertEqual(sum(st.zone_counts().values()), 4)
        # 无法回放的粗粒度事件以 legacy-event 兜底保留，历史不丢失。
        kinds = [e.kind for e in self.result.ledger.entries]
        self.assertIn("legacy-event", kinds)
        self.assertEqual(self.report["attribution"]["summary"]["unplayable_events"], [2, 3])

    def test_roundtrip_keeps_undetermined_report(self):
        save = export_full_save(self.result.state, ledger=self.result.ledger)
        state2, _ledger2 = import_full_save(save)
        self.assertEqual(len(state2.migration["unresolved"]), 2)
        loaded = load_any_save(save)
        self.assertEqual(len(loaded.migration["unresolved"]), 2)


class VerifyScenarioTest(unittest.TestCase):
    def test_mid_draw_checkpoints_keep_total_constant_and_mark_reshuffle(self):
        report = verify_scenario("mid_draw")
        self.assertIsNone(report["error"])
        self.assertTrue(report["invariants_constant_every_step"])
        self.assertEqual(report["total_instances"], 8)
        self.assertEqual(report["reshuffle_count"], 1)
        sums = [cp["sum_zones"] for cp in report["checkpoints"]]
        self.assertEqual(sums, [8, 8, 8, 8])
        self.assertTrue(all(cp["invariant_ok"] for cp in report["checkpoints"]))
        # 第 2 个抽牌原子步（检查点 index=2）触发弃牌洗回。
        reshuffle_cps = [cp for cp in report["checkpoints"] if cp["reshuffle_seqs"]]
        self.assertEqual(len(reshuffle_cps), 1)
        self.assertEqual(reshuffle_cps[0]["index"], 2)
        self.assertEqual(reshuffle_cps[0]["counts"]["draw"], 1)

    def test_mid_draw_overdraw_captures_exhaustion_without_breaking_invariant(self):
        # 自定义连抽 5 张：初始牌库 1 + 弃牌洗回 2 = 3 张可抽，第 4 张途中耗尽。
        report = verify_scenario("mid_draw", rng_values=[0],
                                 steps=[{"op": "draw", "player": "P1", "n": 5}])
        self.assertIsNotNone(report["error"])
        self.assertIn("DeckExhaustedError", report["error"])
        self.assertTrue(report["invariants_constant_every_step"])
        self.assertEqual(report["total_instances"], 8)
        stop = report["checkpoints"][-1]
        self.assertEqual(stop["stage"], "停止")
        self.assertTrue(stop["invariant_ok"])
        self.assertEqual(stop["sum_zones"], 8)

    def test_seeded_rng_mode_also_constant(self):
        report = verify_scenario("mid_draw", rng_values=None)
        self.assertTrue(report["invariants_constant_every_step"])
        self.assertIsNone(report["error"])


class MigrationWebApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = make_server("127.0.0.1", 0)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=3)

    def request(self, method, path, body=None, raw=None):
        data = None
        headers = {}
        if raw is not None:
            data = raw.encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_legacy_samples_routes_and_traversal_guard(self):
        status, payload = self.request("GET", "/api/legacy-samples")
        self.assertEqual(status, 200)
        names = {s["name"] for s in payload["samples"]}
        self.assertIn(MAIN.name, names)
        self.assertIn(AMBIGUOUS.name, names)
        titles = {s["name"]: s["title"] for s in payload["samples"]}
        self.assertIn("洗牌前一手", titles[MAIN.name])

        status, payload = self.request("GET", f"/api/legacy-samples/{MAIN.name}")
        self.assertEqual(status, 200)
        self.assertEqual(payload["format"], "actiondeck-project/v0")

        status, payload = self.request("GET", "/api/legacy-samples/..%2F..%2Fetc%2Fpasswd")
        self.assertIn(status, (400, 404, 403))

    def test_load_main_legacy_via_normal_entry_and_action_delta(self):
        data = load_fixture(MAIN)
        status, report = self.request("POST", "/api/load", {"save": data})
        self.assertEqual(status, 201, report)
        self.assertTrue(report["migration"])
        self.assertEqual(report["migration"]["source_format"], "actiondeck-project/v0")
        self.assertEqual(report["sum_zones"], 10)
        self.assertTrue(report["invariant"]["ok"])
        sid = report["session_id"]
        self.assertEqual(len(report["ledger"]), 13)

        # 在迁移后的“洗牌前一手”局面直接抽牌：牌库为空 -> 弃牌洗回，
        # 响应必须带台账前后差别，且新条目在完整清单中可查。
        status, acted = self.request("POST", f"/api/sessions/{sid}/action",
                                     {"action": "draw", "player": "P1", "n": 1})
        self.assertEqual(status, 200, acted)
        delta = acted["ledger_delta"]
        self.assertEqual(delta["before_seq"], 13)
        self.assertGreater(delta["added_count"], 0)
        self.assertTrue(any(f["kind"] == "reshuffle-move" for f in delta["card_flows"])
                        or any(e["kind"] == "reshuffle" for e in delta["added"]))
        self.assertTrue(any(e["kind"] == "reshuffle" for e in acted["ledger"]))
        self.assertEqual(acted["sum_zones"], 10)

        # 保存 -> 重新载入：迁移溯源仍指向原始 v0 输入，台账可重新取得。
        status, saved = self.request("GET", f"/api/sessions/{sid}/save")
        self.assertEqual(status, 200)
        self.assertEqual(saved["format"], "actiondeck-save/v1")
        self.assertEqual(saved["migration"]["source_format"], "actiondeck-project/v0")
        status, reloaded = self.request("POST", "/api/load", {"save": saved})
        self.assertEqual(status, 201, reloaded)
        self.assertEqual(reloaded["migration"]["source_format"], "actiondeck-project/v0")
        self.assertEqual(len(reloaded["ledger"]), len(saved["ledger"]))
        self.assertEqual(reloaded["sum_zones"], 10)
        sid2 = reloaded["session_id"]
        status, again = self.request("POST", f"/api/sessions/{sid2}/action",
                                      {"action": "draw", "player": "P2", "n": 1})
        self.assertEqual(status, 200, again)
        self.assertTrue(again["invariant"]["ok"])

    def test_load_ambiguous_legacy_via_api_shows_undetermined(self):
        data = load_fixture(AMBIGUOUS)
        status, report = self.request("POST", "/api/load", {"save": data})
        self.assertEqual(status, 201, report)
        self.assertEqual(len(report["migration"]["unresolved"]), 2)
        self.assertEqual(report["zones"]["hands"]["P1"]["count"], 1)
        self.assertEqual(report["zones"]["hands"]["P2"]["count"], 1)
        self.assertTrue(report["invariant"]["ok"])

    def test_verify_endpoint_mid_draw(self):
        status, payload = self.request("POST", "/api/verify", {"scenario": "mid_draw"})
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["invariants_constant_every_step"])
        self.assertEqual(payload["total_instances"], 8)
        self.assertGreaterEqual(len(payload["checkpoints"]), 4)

        status, payload = self.request("POST", "/api/verify", {"scenario": "not-a-scenario"})
        self.assertEqual(status, 400)


if __name__ == "__main__":
    unittest.main()
