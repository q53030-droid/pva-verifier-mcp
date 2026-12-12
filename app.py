import argparse
import json
import logging
import re
import strict_json
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock, Thread
from urllib.parse import parse_qs, urlsplit

from engine import Engine
from production_http import Production, production_path
from puzzle_service import PUBLIC_PLAYER, play_link, produce_game, produce_revision
import workers


ROOT = Path(__file__).resolve().parent
RUN_PATH = re.compile(r"/api/runs/([A-Za-z0-9_-]{1,100})(/resume)?$")
MAX_BODY = 131072


class InputError(Exception):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


def validate(data):
    if not isinstance(data, dict):
        raise InputError(400, "JSON 객체가 필요합니다.")
    allowed = {"sample", "mode", "goal", "inject_failure", "fields", "cases", "artifacts", "criteria"}
    if set(data) - allowed:
        raise InputError(400, "지원하지 않는 입력 항목이 있습니다.")
    sample = data.get("sample", "broken")
    mode = data.get("mode", "rules")
    goal = data.get("goal", "변경 사항의 배포 가능 여부를 검증해 주세요.")
    inject = data.get("inject_failure", False)
    if sample not in ("simple", "broken", "fixed", "custom", "workflow") or mode not in ("rules", "model"):
        raise InputError(400, "샘플 또는 실행 모드를 확인하세요.")
    if not isinstance(goal, str) or not 1 <= len(goal.strip()) <= 2000:
        raise InputError(400, "목표는 1~2,000자로 입력하세요.")
    if type(inject) is not bool:
        raise InputError(400, "장애 주입은 boolean 값이어야 합니다.")
    payload = {"sample": sample, "mode": mode, "goal": goal.strip(), "inject_failure": inject}
    graph_fields = {"artifacts", "criteria"}
    if sample != "workflow" and graph_fields & data.keys():
        raise InputError(400, "일반 워크플로에서만 자료와 계획을 지정할 수 있습니다.")
    if sample == "workflow":
        from graph import validate as validate_graph, validate_artifacts
        for field in graph_fields:
            if field in data:
                payload[field] = data[field]
        try:
            derive_criteria = mode == "model" and ("criteria" not in payload or payload["criteria"] == [])
            if derive_criteria:
                if "goal" not in data:
                    raise ValueError("자동 기준 생성에는 목표를 입력하세요.")
                validate_artifacts(payload)
            else:
                validate_graph(payload)
        except (ValueError, TypeError) as exc:
            raise InputError(400, str(exc)) from exc
    if sample == "custom":
        from workers import validate_custom
        payload.update(fields=data.get("fields"), cases=data.get("cases"))
        try:
            validate_custom(payload)
        except (ValueError, TypeError) as exc:
            raise InputError(400, str(exc)) from exc
    elif "fields" in data or "cases" in data:
        raise InputError(400, "사용자 정의 샘플에서만 fields와 cases를 지정할 수 있습니다.")
    return payload


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, engine):
        self.engine = engine
        self.production = Production(engine.db)
        self.active = set()
        self.errors = {}
        self.lock = Lock()
        super().__init__(address, Handler)

    def launch(self, run_id):
        with self.lock:
            if run_id in self.active:
                return
            self.active.add(run_id)
            self.errors.pop(run_id, None)

        def execute():
            try:
                self.engine.run(run_id)
            except Exception:
                logging.exception("Run %s stopped", run_id)
                with self.lock:
                    self.errors[run_id] = "실행이 중단됐습니다. 서버 로그를 확인하고 재개하세요."
            finally:
                with self.lock:
                    self.active.discard(run_id)

        Thread(target=execute, daemon=True).start()


class Handler(BaseHTTPRequestHandler):
    server_version = "BeMyAgent/1"

    def reply(self, status, body, mime="application/json; charset=utf-8", headers=None):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def json_body(self, allow_empty=False):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise InputError(400, "요청 크기가 잘못됐습니다.")
        if length < 0 or length > MAX_BODY:
            raise InputError(413, "요청이 너무 큽니다.")
        if allow_empty and not length:
            return {}
        if self.headers.get_content_type() != "application/json":
            raise InputError(415, "Content-Type은 application/json이어야 합니다.")
        try:
            return strict_json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, RecursionError):
            raise InputError(400, "JSON 형식을 확인하세요.")

    def dispatch(self):
        request = urlsplit(self.path)
        path = request.path
        post = self.command == "POST"
        if post and self.headers.get("Origin"):
            origin = urlsplit(self.headers["Origin"])
            if origin.netloc != self.headers.get("Host") or origin.scheme not in ("http", "https"):
                raise InputError(403, "다른 출처의 요청은 허용하지 않습니다.")
        if production_path(path):
            data = self.json_body() if post else None
            status, body, headers = self.server.production.handle(self.command, path, data, self.headers)
            if path == "/" and isinstance(body, bytes):
                tools = '<nav aria-label="기존 도구"><a href="/studio">퍼즐 제작실</a><a href="/verify">검증 콘솔</a></nav>'
                body = body.replace(b"<!--local-tools-->", tools.encode())
            mime = headers.pop("Content-Type", "application/json; charset=utf-8")
            return self.reply(status, body, mime, headers)
        if not post and path == "/verify":
            return self.reply(200, (ROOT / "index.html").read_bytes(), "text/html; charset=utf-8")
        if not post and path == "/studio":
            return self.reply(200, (ROOT / "puzzle_studio.html").read_bytes(), "text/html; charset=utf-8")
        if post and path in ("/api/games", "/api/games/revise"):
            data = self.json_body()
            revision = path == "/api/games/revise"
            required = {"game", "level", "difficulty", "seed"} if revision else {"title", "theme", "difficulty", "level_count", "seed"}
            if not isinstance(data, dict) or set(data) != required:
                raise InputError(400, "원본 게임·수정 레벨·난이도·시드가 필요합니다." if revision
                                 else "제목·테마·난이도·레벨 수·시드를 모두 입력하세요.")
            try:
                build = produce_revision(**data) if revision else produce_game(**data)
            except ValueError as exc:
                raise InputError(400, str(exc)) from exc
            except RuntimeError as exc:
                raise InputError(422, str(exc)) from exc
            return self.reply(200, {**build, "play_url": play_link(build, fallback=PUBLIC_PLAYER)})
        if post and path == "/api/game-revision-plan":
            data = self.json_body()
            if not isinstance(data, dict) or set(data) != {"brief", "tiers"}:
                raise InputError(400, "수정 요청과 현재 레벨 목록이 필요합니다.")
            try:
                plan = workers.plan_game_revision(data["brief"], data["tiers"])
            except ValueError as exc:
                raise InputError(422, str(exc)) from exc
            except (RuntimeError, OSError) as exc:
                raise InputError(503, "수정 기획 모델에 연결할 수 없습니다. 아래에서 레벨과 난이도를 선택하세요.") from exc
            return self.reply(200, plan)
        if post and path == "/api/game-plan":
            data = self.json_body()
            if not isinstance(data, dict) or set(data) != {"brief"}:
                raise InputError(400, "제작 요청을 입력하세요.")
            brief = data["brief"]
            if not isinstance(brief, str) or not 1 <= len(brief.strip()) <= 1500:
                raise InputError(400, "제작 요청은 1~1,500자로 입력하세요.")
            try:
                plan = workers.plan_game(brief)
            except (OSError, ValueError, RuntimeError) as exc:
                raise InputError(503, "AI 기획을 완료하지 못했습니다. 모델 설정을 확인하거나 직접 사양을 선택하세요.") from exc
            return self.reply(200, plan)
        if path == "/api/runs":
            if not post:
                if parse_qs(request.query).get("view") == ["summary"]:
                    return self.reply(200, self.server.engine.list_summaries())
                return self.reply(200, self.server.engine.list())
            run_id = self.server.engine.start(validate(self.json_body()))
            self.server.launch(run_id)
            return self.reply(202, {"id": run_id})
        match = RUN_PATH.fullmatch(path)
        if not match or post != bool(match[2]):
            raise InputError(404, "경로를 찾을 수 없습니다.")
        run_id = match[1]
        row = self.server.engine.get(run_id)
        if not row:
            raise InputError(404, "실행 기록이 없습니다.")
        if post:
            if self.json_body(allow_empty=True) != {}:
                raise InputError(400, "재개 요청에는 빈 객체를 사용하세요.")
            if row["status"] in {"passed", "blocked", "failed"}:
                raise InputError(409, "이미 종료된 실행입니다.")
            lease = row.get("lease_until") or 0
            if lease > time.time():
                available = datetime.fromtimestamp(lease, timezone.utc).isoformat(timespec="seconds")
                return self.reply(409, {"error": "다른 실행기가 작업 중입니다. 임대 만료 후 재개할 수 있습니다.", "resume_at": available})
            with self.server.lock:
                if run_id in self.server.active:
                    raise InputError(409, "현재 실행기에서 처리 중입니다.")
            self.server.launch(run_id)
            return self.reply(202, {"id": run_id})
        with self.server.lock:
            row = {**row, "active": run_id in self.server.active,
                   "execution_error": self.server.errors.get(run_id)}
        return self.reply(200, row)

    def handle_request(self):
        try:
            self.dispatch()
        except InputError as exc:
            self.reply(exc.status, {"error": str(exc)})
        except KeyError:
            self.reply(404, {"error": "실행 기록이 없습니다."})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            logging.exception("Request failed")
            self.reply(500, {"error": "처리 중 오류가 발생했습니다. 서버 로그를 확인하세요."})

    do_GET = do_POST = handle_request


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--db", default=str(ROOT / "runs.sqlite3"))
    args = parser.parse_args()
    with Server((args.host, args.port), Engine(args.db)) as server:
        print(f"http://{args.host}:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
