"""Persistent orchestration and evidence collection for review runs."""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
import json
from subprocess import TimeoutExpired
import sqlite3
from threading import Event, Thread
import time
from uuid import uuid4

import workers


class Engine:
    MAX_PARALLEL = 4
    MAX_TASKS = 64
    MAX_ATTEMPTS = 2
    MAX_SECONDS = 120
    LEASE_SECONDS = 15
    TERMINAL = {"passed", "blocked", "failed"}

    def __init__(self, db):
        self.db = str(db)
        with self._connect() as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    status TEXT NOT NULL,
                    phase TEXT NOT NULL,
                    owner TEXT,
                    lease_until REAL,
                    deadline_at REAL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL REFERENCES runs(id),
                    role TEXT NOT NULL,
                    phase TEXT NOT NULL,
                    status TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    result TEXT
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL REFERENCES runs(id),
                    type TEXT NOT NULL,
                    data TEXT NOT NULL,
                    timestamp REAL NOT NULL
                );
            """)
        with self._transaction() as connection:
            columns = connection.execute("PRAGMA table_info(runs)").fetchall()
            if not any(column["name"] == "deadline_at" for column in columns):
                connection.execute("ALTER TABLE runs ADD COLUMN deadline_at REAL")

    @contextmanager
    def _connect(self):
        connection = sqlite3.connect(self.db, timeout=10, isolation_level=None)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            yield connection
        finally:
            connection.close()

    @contextmanager
    def _transaction(self):
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

    @staticmethod
    def _event(connection, run_id, kind, **data):
        connection.execute(
            "INSERT INTO events (run_id, type, data, timestamp) VALUES (?, ?, ?, ?)",
            (run_id, kind, json.dumps(data, ensure_ascii=False), time.time()),
        )

    def start(self, payload):
        if not isinstance(payload, dict):
            raise ValueError("payload must be an object")
        run_id = uuid4().hex
        with self._transaction() as connection:
            connection.execute(
                "INSERT INTO runs (id, payload, status, phase, created_at) VALUES (?, ?, ?, ?, ?)",
                (run_id, json.dumps(payload, ensure_ascii=False), "queued", "plan", time.time()),
            )
            self._event(connection, run_id, "run_created")
        return run_id

    def _acquire(self, run_id, owner):
        with self._transaction() as connection:
            run = connection.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            if run is None:
                raise KeyError(run_id)
            now = time.time()
            if run["status"] in self.TERMINAL or (run["owner"] and run["lease_until"] > now):
                return None
            resumed = run["status"] == "running"
            deadline_at = run["deadline_at"] or now + self.MAX_SECONDS
            connection.execute(
                """UPDATE runs SET status = 'running', owner = ?, lease_until = ?,
                   deadline_at = ? WHERE id = ?""",
                (owner, now + self.LEASE_SECONDS, deadline_at, run_id),
            )
            interrupted = connection.execute(
                "SELECT id, attempts FROM tasks WHERE run_id = ? AND status = 'running'", (run_id,)
            ).fetchall()
            for task in interrupted:
                retry = task["attempts"] < self.MAX_ATTEMPTS
                connection.execute(
                    "UPDATE tasks SET status = ?, result = ? WHERE id = ?",
                    ("pending" if retry else "error", json.dumps({"detail": "Execution interrupted"}), task["id"]),
                )
                self._event(connection, run_id, "task_interrupted", task_id=task["id"], retry=retry)
            self._event(connection, run_id, "run_resumed" if resumed else "run_started")
            return time.monotonic() + max(0, deadline_at - now)

    @contextmanager
    def _heartbeat(self, run_id, owner):
        stopped = Event()

        def renew():
            while not stopped.wait(self.LEASE_SECONDS / 3):
                try:
                    with self._transaction() as connection:
                        self._assert_owner(connection, run_id, owner)
                except RuntimeError:
                    return
                except sqlite3.OperationalError:
                    continue

        thread = Thread(target=renew, daemon=True)
        thread.start()
        try:
            yield
        finally:
            stopped.set()
            thread.join()

    def _assert_owner(self, connection, run_id, owner):
        cursor = connection.execute(
            "UPDATE runs SET lease_until = ? WHERE id = ? AND owner = ?",
            (time.time() + self.LEASE_SECONDS, run_id, owner),
        )
        if cursor.rowcount != 1:
            raise RuntimeError("Run lease was transferred to another executor")

    def _schedule(self, run_id, owner, phase, roles):
        nodes = {}
        if isinstance(roles, list) and roles and isinstance(roles[0], dict):
            nodes = {node["id"]: node for node in roles}
            roles = [node["id"] for node in roles]
        if (
            not isinstance(roles, list)
            or any(not isinstance(role, str) or not role.strip() for role in roles)
            or len(roles) != len(set(roles))
        ):
            raise ValueError("Planner must return a list of unique nonempty roles")
        if phase == "review" and not roles:
            raise ValueError("Planner did not schedule any reviews")
        with self._transaction() as connection:
            self._assert_owner(connection, run_id, owner)
            count = connection.execute("SELECT COUNT(*) FROM tasks WHERE run_id = ?", (run_id,)).fetchone()[0]
            if count + len(roles) > self.MAX_TASKS:
                raise RuntimeError("Task budget exceeded")
            for role in roles:
                task_id = uuid4().hex
                connection.execute(
                    "INSERT INTO tasks (id, run_id, role, phase, status) VALUES (?, ?, ?, ?, 'pending')",
                    (task_id, run_id, role, phase),
                )
                self._event(connection, run_id, "task_scheduled", task_id=task_id, role=role, phase=phase)
            connection.execute("UPDATE runs SET phase = ? WHERE id = ?", (phase, run_id))
            self._event(
                connection, run_id, "plan_created" if phase == "review" else "plan_updated", roles=roles, nodes=nodes
            )

    @contextmanager
    def _model_account(self, run_id, owner, deadline):
        def record(kind, data):
            with self._transaction() as connection:
                self._assert_owner(connection, run_id, owner)
                if kind == "model_call":
                    used = connection.execute("SELECT COUNT(*) FROM events WHERE run_id=? AND type='model_call'", (run_id,)).fetchone()[0]
                    if used >= 24:
                        raise RuntimeError("모델 호출 예산 24회 소진")
                self._event(connection, run_id, kind, **data)
        clock = workers.MODEL_DEADLINE.set(deadline)
        token = workers.MODEL_EVENT.set(record)
        try:
            yield
        finally:
            workers.MODEL_EVENT.reset(token)
            workers.MODEL_DEADLINE.reset(clock)

    def _plan(self, run_id, owner, stage, invoke, deadline):
        while True:
            self._check_deadline(deadline)
            with self._transaction() as connection:
                self._assert_owner(connection, run_id, owner)
                attempt = connection.execute(
                    "SELECT COUNT(*) FROM events WHERE run_id = ? AND type = ?",
                    (run_id, stage + "_started"),
                ).fetchone()[0] + 1
                if attempt > self.MAX_ATTEMPTS:
                    raise RuntimeError(f"{stage} attempt budget exceeded")
                self._event(connection, run_id, stage + "_started", attempt=attempt)
            try:
                with self._model_account(run_id, owner, deadline):
                    roles = invoke()
            except (OSError, RuntimeError, ValueError, KeyError, TimeoutExpired) as error:
                with self._transaction() as connection:
                    self._assert_owner(connection, run_id, owner)
                    self._event(connection, run_id, stage + "_failed", attempt=attempt, reason=str(error))
                if attempt == self.MAX_ATTEMPTS:
                    raise
                continue
            self._check_deadline(deadline)
            return roles

    @staticmethod
    def _check_deadline(deadline):
        if time.monotonic() >= deadline:
            raise RuntimeError("Run time budget exceeded")

    def _task(self, run_id, owner, task, payload, prior, deadline, inject):
        while time.monotonic() < deadline:
            with self._transaction() as connection:
                self._assert_owner(connection, run_id, owner)
                attempt = connection.execute(
                    """UPDATE tasks SET status = 'running', attempts = attempts + 1
                       WHERE id = ? AND status = 'pending' AND attempts < ?
                       RETURNING attempts""",
                    (task["id"], self.MAX_ATTEMPTS),
                ).fetchone()
                if attempt is None:
                    return
                self._event(connection, run_id, "task_started", task_id=task["id"], attempt=attempt[0])
            try:
                if inject and attempt[0] == 1:
                    raise RuntimeError("요청한 복구 시연: 첫 검토 시도 중단")
                with self._model_account(run_id, owner, deadline):
                    if payload.get("sample") == "workflow":
                        from graph import execute
                        result = execute(task["node"], payload, prior)
                    else:
                        result = workers.work(task["role"], payload, prior)
                status = {"pass": "passed", "concern": "concern", "fail": "failed"}[result["status"]]
                encoded = json.dumps(result, ensure_ascii=False, allow_nan=False)
            except Exception as error:
                retry = attempt[0] < self.MAX_ATTEMPTS and time.monotonic() < deadline
                status = "pending" if retry else "error"
                encoded = json.dumps({"detail": str(error)}, ensure_ascii=False)
            with self._transaction() as connection:
                self._assert_owner(connection, run_id, owner)
                connection.execute("UPDATE tasks SET status = ?, result = ? WHERE id = ?", (status, encoded, task["id"]))
                self._event(
                    connection, run_id, "task_retry" if status == "pending" else "task_finished",
                    task_id=task["id"], attempt=attempt[0], status=status,
                )
            if status != "pending":
                return

    def _execute_phase(self, snapshot, owner, prior, deadline):
        phase = snapshot["phase"]
        first_review = next(
            (task["id"] for task in snapshot["tasks"] if task["phase"] == "review"), None
        )
        tasks = [
            task for task in snapshot["tasks"]
            if task["phase"] == phase and task["status"] == "pending"
        ]
        with ThreadPoolExecutor(max_workers=self.MAX_PARALLEL) as pool:
            futures = [
                pool.submit(
                    self._task, snapshot["id"], owner, task, snapshot["payload"], prior, deadline,
                    bool(snapshot["payload"].get("inject_failure") and task["id"] == first_review),
                )
                for task in tasks
            ]
            for future in futures:
                future.result()
        self._check_deadline(deadline)

    def _graph_phase(self, snapshot, owner, deadline):
        phase = snapshot["phase"]
        first = snapshot["tasks"][0]["id"]
        run_id = snapshot["id"]
        active = {}
        with ThreadPoolExecutor(max_workers=self.MAX_PARALLEL) as pool:
            while True:
                self._check_deadline(deadline)
                if any(t["status"] == "error" for t in snapshot["tasks"]):
                    raise RuntimeError("워크플로 작업 시도 한도 소진")
                done = {t["role"]: t["result"] for t in snapshot["tasks"]
                        if t["status"] in ("passed", "concern", "failed")}
                pending = [t for t in snapshot["tasks"] if t["phase"] == phase
                           and t["status"] == "pending" and t["id"] not in active.values()]
                for task in pending:
                    if len(active) >= self.MAX_PARALLEL:
                        break
                    deps = task["node"]["deps"]
                    if all(dep in done for dep in deps):
                        future = pool.submit(self._task, run_id, owner, task, snapshot["payload"],
                                             {dep: done[dep] for dep in deps}, deadline,
                                             bool(snapshot["payload"].get("inject_failure") and task["id"] == first))
                        active[future] = task["id"]
                if not active:
                    if pending:
                        raise RuntimeError("의존 작업을 완료할 수 없습니다.")
                    return
                finished, _ = wait(active, timeout=max(0, deadline - time.monotonic()),
                                   return_when=FIRST_COMPLETED)
                for future in finished:
                    del active[future]
                    future.result()
                snapshot = self.get(run_id)

    def _run_graph(self, snapshot, owner, deadline):
        import graph
        run_id, payload = snapshot["id"], snapshot["payload"]
        if snapshot["phase"] == "plan":
            if not payload.get("criteria") and payload.get("mode") == "model":
                criteria = self._plan(run_id, owner, "design", lambda: graph.derive(payload), deadline)
                payload = {**payload, "criteria":criteria}
                with self._transaction() as connection:
                    self._assert_owner(connection, run_id, owner)
                    connection.execute("UPDATE runs SET payload=? WHERE id=?",
                                       (json.dumps(payload, ensure_ascii=False), run_id))
                    self._event(connection, run_id, "criteria_derived", criteria=criteria)
            nodes = self._plan(run_id, owner, "planner", lambda: graph.initial(payload), deadline)
            self._schedule(run_id, owner, "review", nodes)
            snapshot = self.get(run_id)
        if snapshot["phase"] == "review":
            self._graph_phase(snapshot, owner, deadline)
            reviews = self._results(self.get(run_id), "review")
            nodes = self._plan(run_id, owner, "replanner", lambda: graph.replan(payload,reviews), deadline)
            self._schedule(run_id, owner, "verification", nodes)
        self._graph_phase(self.get(run_id), owner, deadline)
        results = {t["role"]: t["result"] for t in self.get(run_id)["tasks"]}
        outcome, concerns = graph.verdict(payload, results)
        self._finish(run_id, owner, outcome, open_concerns=concerns)

    def _finish(self, run_id, owner, status, **data):
        with self._transaction() as connection:
            self._assert_owner(connection, run_id, owner)
            connection.execute(
                "UPDATE runs SET status = ?, owner = NULL, lease_until = NULL WHERE id = ?", (status, run_id)
            )
            self._event(connection, run_id, "run_finished", status=status, **data)

    @staticmethod
    def _results(snapshot, phase):
        return {
            task["role"]: task["result"]
            for task in snapshot["tasks"]
            if task["phase"] == phase and task["result"] is not None
        }

    def run(self, run_id):
        owner = uuid4().hex
        deadline = self._acquire(run_id, owner)
        if deadline is None:
            return self.get(run_id)
        with self._heartbeat(run_id, owner):
            self._run_owned(run_id, owner, deadline)
        return self.get(run_id)

    def _run_owned(self, run_id, owner, deadline):
        try:
            self._check_deadline(deadline)
            snapshot = self.get(run_id)
            if snapshot["payload"].get("sample") == "workflow":
                self._run_graph(snapshot, owner, deadline)
                return
            if snapshot["phase"] == "plan":
                roles = self._plan(run_id, owner, "planner", lambda: workers.plan(snapshot["payload"]), deadline)
                self._schedule(run_id, owner, "review", roles)
                snapshot = self.get(run_id)
            if snapshot["phase"] == "review":
                self._execute_phase(snapshot, owner, {}, deadline)
                snapshot = self.get(run_id)
                if any(task["status"] == "error" for task in snapshot["tasks"]):
                    self._finish(run_id, owner, "failed", reason="A required review could not finish")
                    return
                roles = self._plan(
                    run_id, owner, "replanner",
                    lambda: workers.followup(snapshot["payload"], self._results(snapshot, "review")),
                    deadline,
                )
                self._schedule(run_id, owner, "verification", roles)
                snapshot = self.get(run_id)
            self._execute_phase(snapshot, owner, self._results(snapshot, "review"), deadline)
            tasks = self.get(run_id)["tasks"]
            statuses = {task["status"] for task in tasks}
            legacy_passed = any(
                task["phase"] == "verification" and task["role"] == "legacy_qa"
                and task["status"] == "passed" for task in tasks
            )
            open_concerns = [
                task["id"] for task in tasks if task["status"] == "concern"
                and not (
                    legacy_passed and task["phase"] == "review" and task["role"] == "compatibility"
                    and task["result"].get("scope") == "record_read"
                )
            ]
            if "error" in statuses:
                outcome = "failed"
            elif "failed" in statuses or open_concerns:
                outcome = "blocked"
            else:
                outcome = "passed"
            self._finish(run_id, owner, outcome, open_concerns=open_concerns)
        except Exception as error:
            self._finish(run_id, owner, "failed", reason=str(error))

    def get(self, run_id):
        with self._connect() as connection:
            connection.execute("BEGIN")
            run = connection.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            if run is None:
                raise KeyError(run_id)
            tasks = connection.execute("SELECT * FROM tasks WHERE run_id = ? ORDER BY rowid", (run_id,)).fetchall()
            events = connection.execute("SELECT * FROM events WHERE run_id = ? ORDER BY id", (run_id,)).fetchall()
        nodes = {}
        for event in events:
            if event["type"] in ("plan_created","plan_updated"):
                nodes.update(json.loads(event["data"]).get("nodes",{}))
        return {
            "id": run_id,
            "status": run["status"],
            "decision": {"passed": "pass", "blocked": "hold", "failed": "incomplete"}.get(run["status"]),
            "phase": run["phase"],
            "payload": json.loads(run["payload"]),
            "created_at": run["created_at"],
            "lease_until": run["lease_until"],
            "deadline_at": run["deadline_at"],
            "tasks": [
                {**dict(task), "node": nodes.get(task["role"]), "result": json.loads(task["result"]) if task["result"] is not None else None}
                for task in tasks
            ],
            "events": [{**dict(event), "data": json.loads(event["data"])} for event in events],
        }

    def list(self):
        with self._connect() as connection:
            runs = connection.execute("SELECT id FROM runs ORDER BY created_at DESC").fetchall()
        return [self.get(run["id"]) for run in runs]

    def list_summaries(self):
        with self._connect() as connection:
            runs = connection.execute(
                """SELECT id, status, json_extract(payload, '$.goal') AS goal
                   FROM runs ORDER BY created_at DESC"""
            ).fetchall()
        return [dict(run) for run in runs]
