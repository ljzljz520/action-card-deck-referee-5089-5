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
  POST /api/load              读取牌面序号存档 / 完整核验存档 / v0 旧版工程
  GET  /api/legacy-samples    内置 v0 旧档样例清单
  GET  /api/legacy-samples/<name>  读取单个旧档样例原始 JSON
  POST /api/verify            逐原子步骤复核各区域合计恒等（含途中耗尽）
  GET  /api/sessions/<sid>/save     下载完整核验存档（含迁移溯源）
"""
from __future__ import annotations

import json
import mimetypes
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote, urlparse

from .compare import compare_runs
from .engine import DeckExhaustedError, IllegalMoveError, PhasedEngine
from .ledger import Ledger
from .model import GameState
from .rng import SeededRng
from .savecodec import SaveFormatError, export_full_save, load_any_save
from .scenarios import DEFAULT_SCENARIO, SCENARIOS, build_state, get_scenario
from .verification import verify_scenario

WEBSTATIC = Path(__file__).resolve().parent.parent / "webstatic"
FIXTURE_DIR = Path(__file__).resolve().parent.parent / "fixtures" / "legacy"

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
        migration: Optional[dict[str, Any]] = None,
    ):
        self.sid = sid
        self.scenario_key = scenario_key
        self.state = state
        self.ledger = ledger
        self.rng = rng
        self.seed = seed
        self.notices = notices or []
        self.migration = migration


def create_scenario_session(scenario_key: str, seed: Optional[int] = None) -> Session:
    spec = get_scenario(scenario_key)
    effective_seed = spec.seed if seed is None else int(seed)
    state = build_state(spec)
    ledger = Ledger()
    rng = SeededRng(effective_seed)
    engine = PhasedEngine(state, rng, ledger)
    engine.record_setup()
    sess = Session(
        sid=uuid.uuid4().hex[:12],
        scenario_key=spec.key,
        state=state,
        ledger=ledger,
        rng=rng,
        seed=effective_seed,
    )
    with SESSIONS_LOCK:
        SESSIONS[sess.sid] = sess
    return sess


def create_loaded_session(data: Any) -> Session:
    result = load_any_save(data)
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
        migration=result.migration or getattr(result.state, "migration", None),
    )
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
        "migration": sess.migration,
    }


def ledger_delta(sess: Session, before_seq: int) -> dict[str, Any]:
    """返回一次操作新增的台账条目与逐牌流转，供前端展示“清单前后差别”。"""
    added = [e.to_dict() for e in sess.ledger.entries if e.seq > before_seq]
    card_flows = [
        {
            "seq": e["seq"],
            "kind": e["kind"],
            "phase": e["phase"],
            "player": e["player"],
            "iid": e["iid"],
            "badge": e["badge"],
            "name": e["name"],
            "from_key": e["from_key"],
            "to_key": e["to_key"],
            "reason": e["reason"],
            "detail": e.get("detail") or {},
        }
        for e in added
        if e.get("iid")
    ]
    return {
        "before_seq": before_seq,
        "after_seq": sess.ledger.last_seq,
        "added_count": len(added),
        "added": added,
        "card_flows": card_flows,
    }


def list_legacy_samples() -> list[dict[str, Any]]:
    if not FIXTURE_DIR.is_dir():
        return []
    samples = []
    for path in sorted(FIXTURE_DIR.glob("*.json")):
        title = path.stem
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                title = str(
                    data.get("project_title") or data.get("title")
                    or data.get("name") or path.stem
                )
        except (json.JSONDecodeError, OSError):
            pass
        samples.append({"name": path.name, "title": title})
    return samples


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
        "version": "1.0.0",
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
            if path == "/api/legacy-samples":
                self._json({"samples": list_legacy_samples()})
                return
            if path.startswith("/api/legacy-samples/"):
                self._get_legacy_sample(path.rsplit("/", 1)[-1])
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

    def _get_session(self, sid: str) -> None:
        sess = SESSIONS.get(sid)
        if sess is None:
            self._error(404, f"会话不存在或已过期：{sid}")
            return
        self._json(serialize_report(sess))

    def _get_legacy_sample(self, name: str) -> None:
        if "/" in name or "\\" in name or name in (".", "..") or not name.endswith(".json"):
            self._error(400, "非法旧档文件名")
            return
        path = (FIXTURE_DIR / name).resolve()
        try:
            path.relative_to(FIXTURE_DIR.resolve())
        except ValueError:
            self._error(403, "禁止访问旧档目录之外的文件")
            return
        if not path.is_file():
            self._error(404, f"旧档样例不存在：{name}")
            return
        self._send_bytes(
            path.read_bytes(), 200, "application/json; charset=utf-8",
            extra_headers={"X-Legacy-Sample": name},
        )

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
            migration=sess.migration,
        )
        body = json.dumps(save, ensure_ascii=False, indent=2).encode("utf-8")
        # scenario_key 可能来自旧档标题（含中文）；HTTP 头只能用 latin-1，
        # 故给纯 ASCII 回退名，并用 RFC 5987 filename* 保留中文原名。
        ascii_filename = f"actiondeck-save-{sess.sid}.json"
        utf8_filename = f"actiondeck-save-{sess.scenario_key}-{sess.sid}.json"
        content_disposition = (
            f'attachment; filename="{ascii_filename}"; '
            f"filename*=UTF-8''{quote(utf8_filename, safe='')}"
        )
        self._send_bytes(
            body,
            200,
            "application/json; charset=utf-8",
            extra_headers={"Content-Disposition": content_disposition},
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
            if path == "/api/verify":
                self._post_verify()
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
        sess = create_loaded_session(data)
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
        before_seq = sess.ledger.last_seq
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
            report = serialize_report(sess)
            report["ledger_delta"] = ledger_delta(sess, before_seq)
            self._error(409, str(exc), report=report)
            return
        report = serialize_report(sess)
        report["ledger_delta"] = ledger_delta(sess, before_seq)
        self._json(report)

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
        before_seq = sess.ledger.last_seq
        try:
            engine.run_steps(steps)
        except (DeckExhaustedError, IllegalMoveError, KeyError, ValueError) as exc:
            report = serialize_report(sess)
            report["failed_step"] = getattr(engine, "_last_index", None)
            report["ledger_delta"] = ledger_delta(sess, before_seq)
            self._error(409, f"脚本在执行中停止：{exc}", report=report)
            return
        report = serialize_report(sess)
        report["ledger_delta"] = ledger_delta(sess, before_seq)
        self._json(report)

    def _post_verify(self) -> None:
        body = self._read_json()
        key = body.get("scenario", DEFAULT_SCENARIO)
        try:
            get_scenario(key)
        except KeyError:
            self._error(400, f"未知场景：{key!r}")
            return
        rng_values = body.get("rng_values", [0])
        if rng_values is not None:
            if not isinstance(rng_values, list) or not all(isinstance(v, int) and not isinstance(v, bool) for v in rng_values):
                self._error(400, "rng_values 必须是整数数组（或 null 使用场景种子）")
                return
        steps = body.get("steps")
        if steps is not None and not isinstance(steps, list):
            self._error(400, "steps 必须是数组")
            return
        self._json(verify_scenario(key, rng_values=rng_values, steps=steps))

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
