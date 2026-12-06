"""Web/HTTP 端到端回归：启动真实 stdlib 服务器，验证 API 与静态资源。"""
import json
import threading
import unittest
import urllib.error
import urllib.request

from actiondeck.web import make_server


class WebApiTest(unittest.TestCase):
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

    def request(self, method, path, body=None):
        data = None
        headers = {}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read()
                return resp.status, dict(resp.headers), json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                payload = json.loads(raw.decode("utf-8"))
            except Exception:
                payload = {"raw": raw.decode("utf-8", "replace")}
            return exc.code, dict(exc.headers), payload

    def get_raw(self, path):
        req = urllib.request.Request(self.base + path)
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, dict(resp.headers), resp.read().decode("utf-8")

    def test_static_index_and_assets(self):
        status, headers, html = self.get_raw("/")
        self.assertEqual(status, 200)
        self.assertIn("行动牌堆", html)
        self.assertIn("app.js", html)
        for path, ctype_prefix in (("/app.js", "text/javascript"), ("/styles.css", "text/css")):
            status, headers, text = self.get_raw(path)
            self.assertEqual(status, 200, path)
            self.assertTrue(headers.get("Content-Type", "").startswith(ctype_prefix),
                            (path, headers.get("Content-Type")))
            self.assertGreater(len(text), 100)

    def test_health(self):
        status, _h, payload = self.request("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])

    def test_meta_lists_five_small_decks(self):
        status, _h, meta = self.request("GET", "/api/meta")
        self.assertEqual(status, 200)
        keys = {s["key"] for s in meta["scenarios"]}
        self.assertEqual(keys, {
            "small_reshuffle", "window_flow", "single_discard", "mid_draw",
            "strategy_lab", "legacy_seq",
        })
        self.assertTrue(any(f["face"] == 7 for f in meta["faces"]))
        legacy = next(s for s in meta["scenarios"] if s["key"] == "legacy_seq")
        self.assertTrue(legacy["legacy"])

    def test_window_discard_then_draw_via_api(self):
        status, _h, report = self.request("POST", "/api/sessions",
                                          {"scenario": "window_flow", "seed": 42})
        self.assertEqual(status, 201, report)
        sid = report["session_id"]
        self.assertEqual(report["zones"]["discard"]["count"], 1)
        self.assertTrue(report["invariant"]["ok"])

        status, _h, report = self.request("POST", f"/api/sessions/{sid}/action",
                                          {"action": "discard", "iid": "F01#0", "player": "P1"})
        self.assertEqual(status, 200, report)
        self.assertEqual(report["zones"]["discard"]["count"], 2)
        self.assertTrue(any(e["iid"] == "F01#0" and e["kind"] == "move"
                            and e["to_key"] == "discard" for e in report["ledger"]))

        status, _h, report = self.request("POST", f"/api/sessions/{sid}/action",
                                          {"action": "draw", "player": "P1", "n": 1})
        self.assertEqual(status, 200, report)
        self.assertTrue(report["invariant"]["ok"], report["invariant"])
        self.assertTrue(any(e["kind"] == "reshuffle" for e in report["ledger"]))
        self.assertEqual(report["sum_zones"], report["total_instances"])
        # 审计表包含每个实例的容器
        self.assertEqual(len(report["container_map"]), 5)

    def test_draw_many_over_exhaustion_returns_409_but_report_consistent(self):
        status, _h, report = self.request("POST", "/api/sessions", {"scenario": "mid_draw"})
        sid = report["session_id"]
        status, _h, payload = self.request("POST", f"/api/sessions/{sid}/action",
                                           {"action": "draw", "player": "P1", "n": 5})
        self.assertEqual(status, 409)
        self.assertIn("牌库与弃牌堆均为空", payload["error"])
        report = payload["report"]
        self.assertTrue(report["invariant"]["ok"])
        self.assertEqual(report["sum_zones"], report["total_instances"])

    def test_compare_seed_and_strategy(self):
        status, _h, data = self.request("POST", "/api/compare", {
            "scenario": "mid_draw", "axis": "seed", "a_value": 101, "b_value": 202})
        self.assertEqual(status, 200, data)
        self.assertIn("种子", data["axis_label"])
        self.assertTrue(data["a"]["invariant"]["ok"])
        self.assertTrue(data["b"]["invariant"]["ok"])
        self.assertGreater(len(data["alignment"]), 0)
        self.assertIn("location_diff", data)

        status, _h, data = self.request("POST", "/api/compare", {
            "scenario": "strategy_lab", "axis": "strategy"})
        self.assertEqual(status, 200, data)
        whole_kinds = [e["kind"] for e in data["b"]["ledger"]]
        self.assertIn("whole-pending-absorb", whole_kinds)
        phased_kinds = [e["kind"] for e in data["a"]["ledger"]]
        self.assertNotIn("whole-pending-absorb", phased_kinds)
        # 种子 1 的整次路径下 F05 可能回到弃堆，但 F07#1 的容器归属必然不同，
        # 且并排清单一定存在签名差异行。
        self.assertTrue(any(d["changed"] for d in data["location_diff"]))
        self.assertTrue(any(not row["match"] for row in data["alignment"]))

    def test_load_face_sequence_and_download_full_save(self):
        status, _h, report = self.request("POST", "/api/load", {"save": [7, 7, 1, 3, 1]})
        self.assertEqual(status, 201, report)
        self.assertEqual(report["total_instances"], 5)
        self.assertEqual(report["zones"]["draw"]["count"], 5)
        self.assertTrue(any("重复印刷牌" in n for n in report["notices"]))
        sid = report["session_id"]

        status, headers, body = self.request("GET", f"/api/sessions/{sid}/save")
        # request() 会尝试 json 解析；保存接口返回 JSON，故 body 即存档对象
        self.assertEqual(status, 200)
        self.assertIn("attachment", headers.get("Content-Disposition", ""))
        self.assertEqual(body["format"], "actiondeck-save/v1")
        self.assertEqual(body["original_faces"], [7, 7, 1, 3, 1])
        self.assertEqual(len(body["holders"]), 5)

    def test_unknown_session_404(self):
        status, _h, payload = self.request("GET", "/api/sessions/nope")
        self.assertEqual(status, 404)
        self.assertIn("不存在", payload["error"])


if __name__ == "__main__":
    unittest.main()
