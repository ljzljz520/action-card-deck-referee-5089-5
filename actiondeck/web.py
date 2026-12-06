"""零依赖 HTTP 服务：把小牌堆实验台作为图形应用在本地虚拟桌面/浏览器打开。

路由：
  GET  /                      图形界面
  GET  /app.js /styles.css    前端资源
  GET  /api/meta              场景与牌面目录
  POST /api/sessions          打开一个小牌堆会话
  GET  /api/sessions/<sid>   获取当前局面与流转清单
  POST /api/sessions/<sid>/action   窗口原子操作（弃置/移出/抽牌/新回合）
  POST /api/sessions/<sid>/script    顺序执行脚本（一键演练）
  POST /api/compare           只改一处输入，并排核对两份流转清单
  POST /api/load              读取牌面序号存档 / 完整核验存档
  GET  /api/sessions/<sid>/save     下载完整核验存档
"""
from __future__ import annotations

import json
import mimetypes
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

from .compare import compare_runs
from .engine import DeckExhaustedError, IllegalMoveError, PhasedEngine
from .legacy import compare_strategies, legacy_face_sequence, migrate_legacy_state
from .ledger import Ledger
from .model import GameState
from .rng import SeededRng
from .savecodec import SaveFormatError, export_full_save, load_any_save
from .scenarios import DEFAULT_SCENARIO, SCENARIOS, build_state, get_scenario

WEBSTATIC = Path(__file__).resolve().parent.parent / "webstatic"

SESSIONS: dict[str, "Session"] = {}
SESSIONS_LOCK = threading.Lock()


class Session:
    def __init__(
        self,
        sid: str,
        scenario_key: str,
        state: GameState,
        ledger: Ledger,
        rng: SeededRng,
        seed: Optional[int],
        notices: Optional[list[str]] = None,
    ):
        self.sid = sid
        self.scenario_key = scenario_key
        self.state = state
        self.ledger = ledger
        self.rng = rng
        self.seed = seed
        self.notices = notices or []
        # 旧版序号迁移证据（区域策略 vs 历史策略对照）；可直接序列化给前端。
        self.legacy_evidence: Optional[dict[str, Any]] = None


def create_scenario_session(scenario_key: str, seed: Optional[int] = None) -> Session:
    spec = get_scenario(scenario_key)
    effective_seed = spec.seed if seed is None else int(seed)
    state = build_state(spec)
    ledger = Ledger()
    rng = SeededRng(effective_seed)
    engine = PhasedEngine(state, rng, ledger)
    evidence = None
    notices: list[str] = []
    if spec.legacy:
        # 旧版牌堆：通过正常入口读取时先迁移到双标识，并附两种实例归属策略对照。
        migrated = migrate_legacy_state(state, "region-first")
        evidence = compare_strategies(state)
        notices = list(migrated.correlated()["notices"]) + [
            "旧版小牌堆已按『先按手牌区域识别实例』迁移；抽牌历史不足处显式未定。"
        ]
    engine.record_setup()
    sess = Session(
        sid=uuid.uuid4().hex[:12],
        scenario_key=spec.key,
        state=state,
        ledger=ledger,
        rng=rng,
        seed=effective_seed,
        notices=notices,
    )
    sess.legacy_evidence = evidence
    with SESSIONS_LOCK:
        SESSIONS[sess.sid] = sess
    return sess


def create_loaded_session(data: Any, *, legacy: bool = False,
                          history: Optional[dict[str, Any]] = None) -> Session:
    result = load_any_save(data, migrate_legacy=legacy, legacy_history=history)
    seed = result.seed if isinstance(result.seed, int) else 1
    ledger = result.ledger or Ledger()
    if result.ledger is None:
        # 纯牌面存档没有历史台账，补一条读取说明 + 初始布置。
        engine = PhasedEngine(result.state, SeededRng(seed), ledger)
        engine.record_setup()
        rng = engine.rng
    else:
        rng = SeededRng(seed)
    sess = Session(
        sid=uuid.uuid4().hex[:12],
        scenario_key=result.state.scenario_key,
        state=result.state,
        ledger=ledger,
        rng=rng,
        seed=seed,
        notices=result.notices,
    )
    if result.migration is not None:
        sess.legacy_evidence = {
            "compare": result.migration["compare"],
            "migration": result.migration["result"],
            "history_used": result.history_used,
        }
    if result.state.migratable:
        # 重载的旧版存档：从 state.migration 复原对照证据，保证仍能核对。
        if sess.legacy_evidence is None:
            sess.legacy_evidence = {"compare": compare_strategies(result.state)}
        sess.notices = list(sess.notices) + [
            "已恢复旧版迁移记录：行动牌堆新增的洗回处理仍指向原来的输入字段。"
        ]
    with SESSIONS_LOCK:
        SESSIONS[sess.sid] = sess
    return sess


def card_view(card) -> dict[str, Any]:
    return {
        "iid": card.iid,
        "face": card.face,
        "name": card.name,
        "print_index": card.print_index,
        "badge": card.badge,
        "species": card.species,
        "instance": card.instance,
    }


def zone_view(ids: list[str], state: GameState, top_first: bool = False) -> dict[str, Any]:
    seq = list(reversed(ids)) if top_first else list(ids)
    return {
        "iids": seq,
        "cards": [card_view(state.cards[iid]) for iid in seq if iid in state.cards],
        "count": len(ids),
    }


def serialize_report(
    sess: Session,
    *,
    extra_notices: Optional[list[str]] = None,
) -> dict[str, Any]:
    state = sess.state
    counts = state.zone_counts()
    issues = state.validate()
    notices = list(sess.notices) + list(extra_notices or [])
    return {
        "session_id": sess.sid,
        "scenario": sess.scenario_key,
        "seed": sess.seed,
        "round_no": state.round_no,
        "phase": state.phase,
        "original_faces": list(state.original_faces),
        "zones": {
            "draw": zone_view(state.draw, state, top_first=True),
            "discard": zone_view(state.discard, state, top_first=True),
            "table": zone_view(state.table, state),
            "exile": zone_view(state.exile, state),
            "hands": {p: zone_view(ids, state) for p, ids in state.hands.items()},
        },
        "counts": counts,
        "sum_zones": sum(counts.values()),
        "total_instances": state.total_instances(),
        "invariant": {"ok": not issues, "issues": issues},
        "container_map": state.container_map(),
        "ledger": [e.to_dict() for e in sess.ledger.entries],
        "notices": notices,
        "migratable": state.migratable,
        "migration": state.migration,
        "legacy_evidence": sess.legacy_evidence,
    }


def serialize_run(result) -> dict[str, Any]:
    sess_like = Session(
        sid="compare",
        scenario_key=result.key,
        state=result.state,
        ledger=result.ledger,
        rng=result.rng,
        seed=result.seed if isinstance(result.seed, int) else None,
        notices=result.notes,
    )
    report = serialize_report(sess_like)
    report["run_error"] = result.error
    report["strategy"] = result.strategy
    return report


def meta_payload() -> dict[str, Any]:
    faces = sorted({face for spec in SCENARIOS.values() for face in spec.faces})
    from .model import DEFAULT_FACE_NAMES

    return {
        "app": "行动牌堆 · 弃牌触发洗牌小牌堆实验台",
        "version": "1.1.0",
        "default_scenario": DEFAULT_SCENARIO,
        "faces": [{"face": f, "name": DEFAULT_FACE_NAMES.get(f, f"行动牌·{f:02d}")} for f in faces],
        "scenarios": [spec.meta() for spec in SCENARIOS.values()],
    }


class ActionDeckHandler(BaseHTTPRequestHandler):
    server_version = "ActionDeck/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:  # 保持控制台安静
        return

    # ---------- 响应工具 ----------

    def _send_bytes(self, body: bytes, status: int, content_type: str, extra_headers=None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj: Any, status: int = 200, extra_headers=None) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send_bytes(body, status, "application/json; charset=utf-8", extra_headers)

    def _error(self, status: int, message: str, report: Optional[dict] = None) -> None:
        payload: dict[str, Any] = {"error": message}
        if report is not None:
            payload["report"] = report
        self._json(payload, status)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length > 0 else b""
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise SaveFormatError(f"请求体不是合法 JSON：{exc}")
        if not isinstance(data, dict):
            raise SaveFormatError("请求体必须是 JSON 对象")
        return data

    def _static(self, rel: str) -> bool:
        if rel in ("", "/"):
            rel = "index.html"
        rel = rel.lstrip("/")
        path = (WEBSTATIC / rel).resolve()
        try:
            path.relative_to(WEBSTATIC.resolve())
        except ValueError:
            self._error(403, "禁止访问静态目录之外的文件")
            return True
        if not path.is_file():
            return False
        ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        if path.suffix == ".js":
            ctype = "text/javascript; charset=utf-8"
        elif path.suffix == ".css":
            ctype = "text/css; charset=utf-8"
        self._send_bytes(path.read_bytes(), 200, ctype)
        return True

    # ---------- GET ----------

    def do_GET(self) -> None:  # noqa: N802
        try:
            parsed = urlparse(self.path)
            path = parsed.path
            if path in ("/", "/index.html", "/app.js", "/styles.css", "/favicon.ico"):
                if path == "/favicon.ico":
                    self._send_bytes(b"", 204, "image/x-icon")
                    return
                if not self._static(path):
                    self._error(404, "前端资源缺失")
                return
            if path == "/api/health":
                self._json({"ok": True, "app": "actiondeck"})
                return
            if path == "/api/meta":
                self._json(meta_payload())
                return
            if path.startswith("/api/legacy/faces/"):
                key = path.strip("/").split("/", 3)[3]
                self._get_legacy_faces(key)
                return
            if path.startswith("/api/sessions/"):
                parts = path.strip("/").split("/")
                # /api/sessions/<sid> 或 /api/sessions/<sid>/save
                if len(parts) == 3:
                    self._get_session(parts[2])
                    return
                if len(parts) == 4 and parts[3] == "save":
                    self._download_save(parts[2])
                    return
            self._error(404, f"未知路由：{path}")
        except Exception as exc:  # noqa: BLE001
            self._error(500, f"服务器内部错误：{exc}")

    def _get_legacy_faces(self, scenario_key: str) -> None:
        """旧版闸口：读取按旧牌面序号布置的小牌堆（迁移前的只读视图）。"""
        try:
            spec = get_scenario(scenario_key)
        except KeyError as exc:
            self._error(404, str(exc))
            return
        # 用旧的序号布局构造状态（未迁移），再交出只读字段视图。
        state = build_state(spec)
        view = legacy_face_sequence(state)
        view["scenario"] = spec.key
        view["title"] = spec.title
        self._json(view)

    def _get_session(self, sid: str) -> None:
        sess = SESSIONS.get(sid)
        if sess is None:
            self._error(404, f"会话不存在或已过期：{sid}")
            return
        self._json(serialize_report(sess))

    def _download_save(self, sid: str) -> None:
        sess = SESSIONS.get(sid)
        if sess is None:
            self._error(404, f"会话不存在或已过期：{sid}")
            return
        save = export_full_save(
            sess.state,
            scenario=sess.scenario_key,
            seed=sess.seed,
            ledger=sess.ledger,
        )
        body = json.dumps(save, ensure_ascii=False, indent=2).encode("utf-8")
        filename = f"actiondeck-save-{sess.scenario_key}-{sid}.json"
        self._send_bytes(
            body,
            200,
            "application/json; charset=utf-8",
            extra_headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    # ---------- POST ----------

    def do_POST(self) -> None:  # noqa: N802
        try:
            parsed = urlparse(self.path)
            path = parsed.path
            if path == "/api/sessions":
                self._post_create_session()
                return
            if path == "/api/load":
                self._post_load()
                return
            if path == "/api/compare":
                self._post_compare()
                return
            if path == "/api/legacy/compare":
                self._post_legacy_compare()
                return
            if path.startswith("/api/sessions/"):
                parts = path.strip("/").split("/")
                if len(parts) == 4 and parts[3] == "action":
                    self._post_action(parts[2])
                    return
                if len(parts) == 4 and parts[3] == "script":
                    self._post_script(parts[2])
                    return
            self._error(404, f"未知路由：{path}")
        except SaveFormatError as exc:
            self._error(400, str(exc))
        except Exception as exc:  # noqa: BLE001
            self._error(500, f"服务器内部错误：{type(exc).__name__}: {exc}")

    def _post_create_session(self) -> None:
        body = self._read_json()
        key = body.get("scenario", DEFAULT_SCENARIO)
        seed = body.get("seed")
        sess = create_scenario_session(key, seed=int(seed) if seed is not None else None)
        self._json(serialize_report(sess), 201)

    def _post_load(self) -> None:
        body = self._read_json()
        data = body.get("save", body.get("data", body))
        legacy = bool(body.get("legacy", False))
        history = body.get("history")
        sess = create_loaded_session(
            data,
            legacy=legacy,
            history=history if isinstance(history, dict) else None,
        )
        self._json(serialize_report(sess), 201)

    def _get_session_or_404(self, sid: str) -> Optional[Session]:
        sess = SESSIONS.get(sid)
        if sess is None:
            self._error(404, f"会话不存在或已过期：{sid}")
            return None
        return sess

    def _post_action(self, sid: str) -> None:
        sess = self._get_session_or_404(sid)
        if sess is None:
            return
        body = self._read_json()
        engine = PhasedEngine(sess.state, sess.rng, sess.ledger)
        action = body.get("action")
        try:
            if action == "discard":
                engine.discard_card(
                    str(body["iid"]),
                    player=body.get("player"),
                    reason=body.get("reason", "窗口直接将卡放入弃堆"),
                )
            elif action == "exile":
                engine.exile_card(
                    str(body["iid"]),
                    player=body.get("player"),
                    reason=body.get("reason", "窗口将卡移入游戏区"),
                )
            elif action == "draw":
                engine.draw(
                    player=body.get("player", "P1"),
                    n=int(body.get("n", 1)),
                    reason=body.get("reason", "窗口抽牌"),
                )
            elif action == "new_round":
                sess.state.round_no = int(body.get("round", sess.state.round_no + 1))
                sess.ledger.begin_round(sess.state.round_no)
            else:
                self._error(400, f"未知 action：{action!r}")
                return
        except (DeckExhaustedError, IllegalMoveError, KeyError, ValueError) as exc:
            self._error(409, str(exc), report=serialize_report(sess))
            return
        self._json(serialize_report(sess))

    def _post_script(self, sid: str) -> None:
        sess = self._get_session_or_404(sid)
        if sess is None:
            return
        body = self._read_json()
        steps = body.get("steps")
        if not isinstance(steps, list):
            self._error(400, "steps 必须是数组")
            return
        engine = PhasedEngine(sess.state, sess.rng, sess.ledger)
        try:
            engine.run_steps(steps)
        except (DeckExhaustedError, IllegalMoveError, KeyError, ValueError) as exc:
            report = serialize_report(sess)
            report["failed_step"] = getattr(engine, "_last_index", None)
            self._error(409, f"脚本在执行中停止：{exc}", report=report)
            return
        self._json(serialize_report(sess))

    def _post_legacy_compare(self) -> None:
        """并排比较“先按手牌区域识别实例”与“借历史抽牌事件恢复归属”。"""
        body = self._read_json()
        key = body.get("scenario", DEFAULT_SCENARIO)
        try:
            spec = get_scenario(key)
        except KeyError as exc:
            self._error(404, str(exc))
            return
        state = build_state(spec)
        history = body.get("history")
        data = compare_strategies(state, history=history if isinstance(history, dict) else None)
        data["scenario"] = spec.key
        data["title"] = spec.title
        self._json(data)

    def _post_compare(self) -> None:
        body = self._read_json()
        key = body.get("scenario", DEFAULT_SCENARIO)
        axis = body.get("axis", "seed")
        result = compare_runs(
            key,
            axis=axis,
            value_a=body.get("a_value"),
            value_b=body.get("b_value"),
            seed=body.get("seed"),
        )
        self._json({
            "axis": result["axis"],
            "axis_label": result["axis_label"],
            "a": serialize_run(result["a"]),
            "b": serialize_run(result["b"]),
            "alignment": result["alignment"],
            "location_diff": result["location_diff"],
        })


def make_server(host: str = "127.0.0.1", port: int = 8000) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), ActionDeckHandler)


def serve(host: str = "127.0.0.1", port: int = 8000) -> ThreadingHTTPServer:
    httpd = make_server(host, port)
    return httpd


def main(argv: Optional[list[str]] = None) -> None:
    import argparse
    import webbrowser

    parser = argparse.ArgumentParser(description="行动牌堆小牌堆图形实验台")
    parser.add_argument("--host", default="0.0.0.0", help="监听地址（虚拟桌面/端口转发可用 0.0.0.0）")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    args = parser.parse_args(argv)

    httpd = serve(args.host, args.port)
    url = f"http://127.0.0.1:{args.port}/"
    print(f"行动牌堆实验台已启动：{url}（监听 {args.host}:{args.port}）")
    print("按 Ctrl+C 停止。")
    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
