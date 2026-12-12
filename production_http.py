"""Shared request and voting endpoints for the local server and the MCP host."""
from http.cookies import CookieError, SimpleCookie
import logging
from pathlib import Path
import re
import secrets
from threading import Lock, Thread
import time

from poll_store import PollError, PollStore
from production_service import ProductionBusy, execute_plan, plan_request, reserve_request
from dynamic_workflow import DynamicBuildError
from dynamic_verify import VerificationUnavailable
from portable_store import load_build
from workers import ModelProviderError


HOME = Path(__file__).with_name("production_home.html")
POLL = re.compile(r"/api/polls/([a-f0-9]{32})(?:/(vote|close))?")
PAGE = re.compile(r"/poll/([a-f0-9]{32})")
REQUEST = re.compile(r"/api/requests/([a-f0-9]{32})")
ARTIFACT = re.compile(r"/artifacts/([a-f0-9]{32})(/download)?")


def production_path(path):
    return path in ("/", "/api/requests") or path.startswith(("/api/requests/", "/api/polls/", "/poll/", "/artifacts/"))


def _fields(data, fields):
    if not isinstance(data, dict) or set(data) != set(fields):
        raise PollError(400, "입력 항목을 확인해 주세요.")


class Production:
    def __init__(self, db):
        self.store = PollStore(db)
        self.jobs = {}
        self.lock = Lock()

    def _start(self, plan, release):
        now = time.monotonic()
        job_id, key = secrets.token_hex(16), secrets.token_urlsafe(24)
        with self.lock:
            self.jobs = {k: v for k, v in self.jobs.items() if v["expires"] > now}
            if len(self.jobs) >= 256:
                done = next((k for k, v in self.jobs.items() if v["data"]["status"] != "running"), None)
                if done:
                    del self.jobs[done]
            job = {"key": key, "expires": now + 3600, "data": {
                "mode": "orchestrated", "status": "running", "title": plan["title"],
                "reason": plan["reason"], "plan": plan["nodes"], "tasks": []}}
            self.jobs[job_id] = job

        def update(task):
            with self.lock:
                tasks = {t["id"]: t for t in job["data"]["tasks"]}
                tasks[task["id"]] = task.copy()
                job["data"]["tasks"] = list(tasks.values())

        def run():
            try:
                result = execute_plan(self.store, plan, update)
                with self.lock:
                    job["data"] = {**result, "status": "ready"}
            except Exception as exc:
                logging.exception("Artifact production failed for request %s", job_id)
                message = str(exc) if isinstance(exc, (VerificationUnavailable, DynamicBuildError, ModelProviderError)) else "제작이 중단됐습니다. 작업 기록을 확인해 주세요."
                with self.lock:
                    job["data"].update(status="failed", answer=message)
            finally:
                release()

        Thread(target=run, daemon=True).start()
        return 202, {"id": job_id, "key": key, "mode": "orchestrated", "reason": plan["reason"], "plan": plan["nodes"]}, {}

    def handle(self, method, path, data, headers):
        headers = {k.lower(): v for k, v in headers.items()}
        try:
            return self._dispatch(method, path, data, headers)
        except PollError as exc:
            return exc.status, {"error": str(exc)}, {}
        except ValueError as exc:
            return 400, {"error": str(exc)}, {}
        except DynamicBuildError as exc:
            return 422, {"error": str(exc)}, {}
        except ProductionBusy as exc:
            return 429, {"error": str(exc)}, {}
        except ModelProviderError as exc:
            return 503, {"error": str(exc)}, {}
        except (TimeoutError, OSError) as exc:
            logging.warning("Planning unavailable: %s", type(exc).__name__)
            return 503, {"error": "계획 모델에 연결하지 못했습니다. 모델 상태를 확인해 주세요."}, {}

    def _dispatch(self, method, path, data, headers):
        if path == "/" and method == "GET":
            return 200, HOME.read_bytes(), {"Content-Type": "text/html; charset=utf-8"}
        if path == "/api/requests" and method == "POST":
            _fields(data, ["brief"])
            release = reserve_request()
            try:
                plan = plan_request(data["brief"])
                if plan["mode"] == "build":
                    result = self._start(plan, release)
                    release = None  # The running job now owns the reservation.
                    return result
                return 200, {**plan, "status": "ready"}, {}
            finally:
                if release is not None:
                    release()
        artifact = ARTIFACT.fullmatch(path)
        if artifact and method == "GET":
            entry = load_build(self.store.db, artifact[1])
            if not entry:
                raise PollError(404, "결과물을 찾을 수 없습니다.")
            extra = {"Content-Type": "text/html; charset=utf-8", "Referrer-Policy": "no-referrer"}
            if artifact[2]:
                extra["Content-Disposition"] = f'attachment; filename="pva-{artifact[1][:12]}.html"'
            return 200, entry[1].encode(), extra
        match = REQUEST.fullmatch(path)
        if match and method == "GET":
            with self.lock:
                job = self.jobs.get(match[1])
                auth = headers.get("authorization", "")
                if not job or job["expires"] <= time.monotonic() or not secrets.compare_digest(
                    auth.encode(), ("Bearer " + job["key"]).encode()
                ):
                    raise PollError(404, "제작 기록을 찾을 수 없습니다.")
                return 200, dict(job["data"]), {}
        page, poll = PAGE.fullmatch(path), POLL.fullmatch(path)
        if not (page or poll):
            raise PollError(404, "경로를 찾을 수 없습니다.")
        cookie = SimpleCookie()
        try:
            cookie.load(headers.get("cookie", ""))
        except CookieError:
            cookie.clear()
        voter = cookie["pva_voter"].value if "pva_voter" in cookie else ""
        extra = {}
        has_cookie = bool(re.fullmatch(r"[A-Za-z0-9_-]{32}", voter))
        if not has_cookie:
            voter = secrets.token_urlsafe(24)
            extra["Set-Cookie"] = f"pva_voter={voter}; Path=/; HttpOnly; SameSite=Lax; Max-Age=31536000"
        if page and method == "GET":
            extra["Content-Type"] = "text/html; charset=utf-8"
            extra["Referrer-Policy"] = "no-referrer"
            return 200, self.store.page(page[1]).encode(), extra
        if poll:
            poll_id, action = poll.groups()
            if not action and method == "GET":
                return 200, self.store.state(poll_id, voter), extra
            if action == "vote" and method == "POST":
                _fields(data, ["option"])
                if not has_cookie:
                    return 400, {"error": "투표 페이지를 열고 브라우저 쿠키를 허용해 주세요."}, extra
                return 200, self.store.vote(poll_id, data["option"], voter), extra
            if action == "close" and method == "POST":
                _fields(data, ["token"])
                return 200, self.store.close(poll_id, data["token"]), {}
        raise PollError(405, "지원하지 않는 요청 방식입니다.")
