#!/usr/bin/env python3
"""工单验收走查：在进程内启动真实 HTTP 服务，按用户工作单逐条执行并留证。

运行（在仓库根目录）：
    python3 -I scripts/acceptance_walkthrough.py

产出：
    acceptance-report.json          全链路检查结果与关键证据
    acceptance-roundtrip-save.json  “当前局面存下再重新载入”的 v1 存档样本
"""
from __future__ import annotations

import json
import re
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from actiondeck.web import make_server  # noqa: E402

FIXTURES = ROOT / "fixtures" / "legacy"
MAIN_FIXTURE = FIXTURES / "actiondeck-project-v0-pre-reshuffle.json"
AMBIG_FIXTURE = FIXTURES / "actiondeck-project-v0-ambiguous-private.json"
REPORT_PATH = ROOT / "acceptance-report.json"
ROUNDTRIP_SAVE_PATH = ROOT / "acceptance-roundtrip-save.json"

CHECKS: list[dict] = []
EVIDENCE: dict = {}


def check(name: str, ok: bool, detail: str = "") -> bool:
    CHECKS.append({"name": name, "ok": bool(ok), "detail": detail})
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    return bool(ok)


class Client:
    def __init__(self, base: str):
        self.base = base

    def call(self, method: str, path: str, body=None, raw: bytes | None = None):
        data = None
        headers = {}
        if raw is not None:
            data = raw
            headers["Content-Type"] = "application/json"
        elif body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw_bytes = resp.read()
                ctype = resp.headers.get("Content-Type", "")
                if "json" in ctype:
                    return resp.status, json.loads(raw_bytes.decode("utf-8")), dict(resp.headers)
                return resp.status, raw_bytes, dict(resp.headers)
        except urllib.error.HTTPError as exc:
            raw_bytes = exc.read()
            try:
                payload = json.loads(raw_bytes.decode("utf-8"))
            except Exception:
                payload = {"raw": raw_bytes.decode("utf-8", "replace")}
            return exc.code, payload, dict(exc.headers)


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def main() -> int:
    httpd = make_server("127.0.0.1", 0)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    cli = Client(f"http://127.0.0.1:{port}")
    print(f"== 验收走查服务已启动：http://127.0.0.1:{port} ==")

    try:
        # 0. 前端资源包含新入口与面板。
        _st, html, _h = cli.call("GET", "/")
        _st2, appjs, _h2 = cli.call("GET", "/app.js")
        html_text = html.decode("utf-8") if isinstance(html, bytes) else str(html)
        js_text = appjs.decode("utf-8") if isinstance(appjs, bytes) else str(appjs)
        check("前端含旧档入口/迁移区/恒等复核按钮",
              all(token in html_text for token in
                  ("legacy-sample-select", "legacy-load-btn", "migration-section",
                   "verify-btn", "ledger-delta")))
        check("前端脚本含迁移渲染与增量渲染",
              "renderMigration" in js_text and "renderDelta" in js_text and "runVerify" in js_text)

        # 1. 经正常 /api/load 入口打开“洗牌前一手”旧档。
        main_data = load_json(MAIN_FIXTURE)
        st, rep, _h = cli.call("POST", "/api/load", {"save": main_data})
        check("POST /api/load 主旧档返回 201", st == 201, f"status={st}")
        if st != 201:
            print(json.dumps(rep, ensure_ascii=False)[:800])
            return _finish(1)
        sid = rep["session_id"]
        m = rep["migration"]
        EVIDENCE["main_load"] = {
            "sid": sid,
            "source_format": m["source_format"],
            "target_format": m["target_format"],
            "title": m["title"],
            "counts": rep["counts"],
            "sum_zones": rep["sum_zones"],
            "total_instances": rep["total_instances"],
            "ledger_entries": len(rep["ledger"]),
            "unresolved": len(m["unresolved"]),
            "strategy_summary": m["attribution"]["summary"],
            "swap_risks": m["attribution"]["swap_risks"],
        }
        check("迁移格式识别为 actiondeck-project/v0",
              m["source_format"] == "actiondeck-project/v0", m["source_format"])
        check("迁移后各区域合计 10 = 物理实例 10 且不变量成立",
              rep["sum_zones"] == 10 and rep["total_instances"] == 10 and rep["invariant"]["ok"],
              f"sum={rep['sum_zones']} issues={rep['invariant']['issues']}")
        check("迁移台账可读且含 13 条（10 布置 + 3 历史摸牌）",
              len(rep["ledger"]) == 13, f"entries={len(rep['ledger'])}")
        summary = m["attribution"]["summary"]
        check("双口径对照记录 4 槽占区误配、2 个私人交换风险、0 未定",
              summary["zone_misassignments_vs_history"] == 4
              and len(m["attribution"]["swap_risks"]) == 2
              and summary["undetermined_slots"] == 0,
              f"mis={summary['zone_misassignments_vs_history']} "
              f"risks={len(m['attribution']['swap_risks'])}")
        check("融合归属采纳历史回放：P1 持 F02#1、P2 持 F02#0（不交换持有者）",
              rep["zones"]["hands"]["P1"]["iids"][-1] == "F02#1"
              and rep["zones"]["hands"]["P2"]["iids"][-1] == "F02#0",
              f"P1={rep['zones']['hands']['P1']['iids']} P2={rep['zones']['hands']['P2']['iids']}")

        # 2. 逐张比较弃牌来源与摸牌来源。
        source_rows = []
        for a in m["source_audit"]:
            source_rows.append({
                "iid": a["iid"], "name": a["name"], "current": a["container_label"],
                "player": a["player"], "source_kind": a["source_kind"],
                "draw_source": a["draw_source"], "discard_source": a["discard_source"],
            })
        EVIDENCE["source_audit"] = source_rows
        discard_sources = [r for r in source_rows if r["current"] == "弃牌堆"]
        draw_sources = [r for r in source_rows if r["draw_source"]]
        check("弃牌堆 2 张均有弃牌/开局来源说明",
              len(discard_sources) == 2 and all(r["discard_source"] for r in discard_sources),
              json.dumps(discard_sources, ensure_ascii=False))
        check("手牌中 3 张由历史摸牌事件逐张恢复来源（#2/#3/#4）",
              len(draw_sources) == 3
              and {int(m.group(1)) for r in draw_sources
                   if (m := re.search(r"历史事件 #(\d)", r["draw_source"] or ""))} == {2, 3, 4},
              json.dumps([(r["iid"], r["draw_source"]) for r in draw_sources], ensure_ascii=False))

        # 3. mid_draw 场景：三次单抽 + 恒等复核 + 途中耗尽用例。
        st, sess, _h = cli.call("POST", "/api/sessions", {"scenario": "mid_draw"})
        check("打开 mid_draw（抽牌途中耗尽牌库）201", st == 201, f"status={st}")
        msid = sess["session_id"]
        draw_steps = []
        reshuffle_seen = 0
        for i in range(1, 4):
            st, acted, _h = cli.call("POST", f"/api/sessions/{msid}/action",
                                      {"action": "draw", "player": "P1", "n": 1})
            ok = st == 200 and acted["sum_zones"] == 8 and acted["invariant"]["ok"]
            delta = acted.get("ledger_delta", {})
            rs = [e for e in delta.get("added", []) if e["kind"] == "reshuffle"]
            reshuffle_seen += len(rs)
            drawn = [f["badge"] for f in delta.get("card_flows", [])
                     if f["kind"] == "move" and f["to_key"] == "hand:P1"]
            draw_steps.append({"call": i, "status": st, "sum": acted.get("sum_zones"),
                               "drawn": drawn, "reshuffle_added": len(rs)})
            check(f"mid_draw 第 {i} 次单抽后合计恒为 8", ok,
                  f"sum={acted.get('sum_zones')} drawn={drawn} reshuffle={len(rs)}")
        EVIDENCE["mid_draw_three_single_draws"] = draw_steps
        check("三次单抽中恰有一次在抽牌原子步触发弃牌洗回", reshuffle_seen == 1,
              f"reshuffle_summary_added={reshuffle_seen}")

        st, over, _h = cli.call("POST", "/api/sessions", {"scenario": "mid_draw"})
        osid = over["session_id"]
        st, payload, _h = cli.call("POST", f"/api/sessions/{osid}/action",
                                   {"action": "draw", "player": "P1", "n": 5})
        over_report = payload.get("report", {})
        check("连抽 5 张在牌库+弃牌耗尽时返回 409 且局面仍恒等",
              st == 409 and "牌库与弃牌堆均为空" in payload.get("error", "")
              and over_report.get("sum_zones") == 8
              and over_report.get("invariant", {}).get("ok"),
              f"status={st} error={payload.get('error', '')[:60]}")

        st, verify, _h = cli.call("POST", "/api/verify", {"scenario": "mid_draw"})
        check("/api/verify mid_draw 全部检查点合计恒定（脚本化洗牌轨迹）",
              st == 200 and verify["invariants_constant_every_step"]
              and verify["total_instances"] == 8 and verify["reshuffle_count"] == 1,
              f"checkpoints={len(verify.get('checkpoints', []))}")
        EVIDENCE["verify_mid_draw_checkpoints"] = verify["checkpoints"]

        st, verify_ex, _h = cli.call("POST", "/api/verify",
                                     {"scenario": "mid_draw", "steps": [
                                         {"op": "draw", "player": "P1", "n": 5}]})
        check("/api/verify 自定义连抽 5 张捕获途中耗尽且每步合计仍恒定",
              st == 200 and verify_ex["error"] and "DeckExhaustedError" in verify_ex["error"]
              and verify_ex["invariants_constant_every_step"],
              verify_ex.get("error", ""))
        EVIDENCE["verify_exhaustion_checkpoints"] = verify_ex["checkpoints"]

        # 4. 在迁移后的旧档桌面上直接操作：抽牌触发洗牌，再弃置/移出，看增量清单。
        st, act1, _h = cli.call("POST", f"/api/sessions/{sid}/action",
                               {"action": "draw", "player": "P1", "n": 1,
                                "reason": "验收：在洗牌前一手局面抽牌触发洗回"})
        d1 = act1.get("ledger_delta", {})
        check("旧档会话直接抽牌成功（牌库空 -> 弃牌洗回）",
              st == 200 and any(e["kind"] == "reshuffle" for e in d1.get("added", []))
              and act1["sum_zones"] == 10,
              f"status={st} delta={d1.get('before_seq')}->{d1.get('after_seq')} "
              f"added={d1.get('added_count')}")
        EVIDENCE["legacy_live_draw_delta"] = {
            "before_seq": d1.get("before_seq"), "after_seq": d1.get("after_seq"),
            "added": d1.get("added"),
        }

        st, act2, _h = cli.call("POST", f"/api/sessions/{sid}/action",
                                 {"action": "discard", "iid": "F05#0", "player": "P1"})
        d2 = act2.get("ledger_delta", {})
        check("旧档桌面直接弃置 F05#0 成功且合计仍 10",
              st == 200 and d2.get("added_count") == 1
              and act2["zones"]["discard"]["iids"] and "F05#0" in act2["zones"]["discard"]["iids"]
              and act2["sum_zones"] == 10,
              f"status={st} discard={act2.get('zones', {}).get('discard', {}).get('iids')}")

        st, act3, _h = cli.call("POST", f"/api/sessions/{sid}/action",
                                 {"action": "exile", "iid": "F06#0", "player": "P1"})
        check("旧档桌面直接移出 F06#0 成功且合计仍 10",
              st == 200 and "F06#0" in act3["zones"]["exile"]["iids"]
              and act3["sum_zones"] == 10 and act3["invariant"]["ok"],
              f"exile={act3.get('zones', {}).get('exile', {}).get('iids')}")

        # 5. 保存当前局面 -> 重新载入：迁移处理仍指向原输入，清单可重新取得。
        st, saved, headers = cli.call("GET", f"/api/sessions/{sid}/save")
        check("GET 保存核验存档 200 且为 v1、内嵌 migration",
              st == 200 and isinstance(saved, dict) and saved.get("format") == "actiondeck-save/v1"
              and saved.get("migration", {}).get("source_format") == "actiondeck-project/v0",
              f"status={st}")
        ROUNDTRIP_SAVE_PATH.write_text(json.dumps(saved, ensure_ascii=False, indent=2), encoding="utf-8")
        check("下载头含 ASCII 回退文件名与 RFC5987 中文文件名",
              "filename=" in headers.get("Content-Disposition", "")
              and "filename*=UTF-8''" in headers.get("Content-Disposition", ""),
              headers.get("Content-Disposition", "")[:160])

        st, reloaded, _h = cli.call("POST", "/api/load", {"save": saved})
        check("保存后重新载入 201", st == 201, f"status={st}")
        sid2 = reloaded["session_id"]
        rm = reloaded["migration"]
        saved_ledger_n = len(saved["ledger"])
        check("重载入后迁移仍指向原始 v0 输入且 print_order/原字段对应保留",
              rm["source_format"] == "actiondeck-project/v0"
              and rm["source"]["print_order"] == main_data["print_order"]
              and len(rm["provenance"]) == 10
              and all(p.get("legacy_field") for p in rm["provenance"])
              and len(rm["field_map"]) >= 10,
              f"prov={len(rm['provenance'])} field_map={len(rm['field_map'])}")
        check("重载入后流转清单条数与存档一致并可重新取得",
              len(reloaded["ledger"]) == saved_ledger_n
              and len(reloaded["ledger"]) >= 19,
              f"reloaded={len(reloaded['ledger'])} saved={saved_ledger_n}")
        st, again, _h = cli.call("POST", f"/api/sessions/{sid2}/action",
                                 {"action": "draw", "player": "P2", "n": 1})
        check("重载入后的新会话仍可继续操作且恒等成立（新增处理指向原输入）",
              st == 200 and again["invariant"]["ok"] and again["sum_zones"] == 10
              and again.get("ledger_delta", {}).get("added_count", 0) >= 1,
              f"status={st} sum={again.get('sum_zones')}")

        # 6. 证据不足旧档：显式未定 + 候选 + 持有人不交换。
        ambig = load_json(AMBIG_FIXTURE)
        st, arep, _h = cli.call("POST", "/api/load", {"save": ambig})
        am = arep.get("migration") or {}
        check("证据不足旧档加载 201", st == 201, f"status={st}")
        check("2 个私人重印槽显式未定且各带 F02#0/F02#1 候选",
              len(am.get("unresolved", [])) == 2
              and all(sorted(p["candidates"]) == ["F02#0", "F02#1"] for p in am["unresolved"]),
              json.dumps(am.get("unresolved"), ensure_ascii=False)[:400])
        check("未定样例中 P1/P2 各持一张 face2、合计 4、不变量成立、零交换风险",
              arep["zones"]["hands"]["P1"]["count"] == 1
              and arep["zones"]["hands"]["P2"]["count"] == 1
              and arep["sum_zones"] == 4 and arep["invariant"]["ok"]
              and am["attribution"]["swap_risks"] == [],
              f"P1={arep['zones']['hands']['P1']['iids']} "
              f"P2={arep['zones']['hands']['P2']['iids']}")

        EVIDENCE["ambiguous"] = {
            "unresolved": am.get("unresolved"),
            "summary": am.get("attribution", {}).get("summary"),
        }
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        check("走查脚本无异常", False, f"{type(exc).__name__}: {exc}")
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)

    return _finish(0)


def _finish(code: int) -> int:
    all_ok = all(c["ok"] for c in CHECKS)
    report = {
        "all_ok": all_ok,
        "total_checks": len(CHECKS),
        "passed": sum(1 for c in CHECKS if c["ok"]),
        "failed": sum(1 for c in CHECKS if not c["ok"]),
        "checks": CHECKS,
        "evidence": EVIDENCE,
    }
    REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n== 验收走查结果：{report['passed']}/{report['total_checks']} 通过，"
          f"报告写入 {REPORT_PATH} ==")
    return 0 if all_ok else (code or 1)


if __name__ == "__main__":
    raise SystemExit(main())
