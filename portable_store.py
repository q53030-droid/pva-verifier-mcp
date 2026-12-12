"""Persist only complete, behavior-checked browser artifacts."""
from contextlib import closing
import hashlib
import json
import sqlite3
from uuid import uuid4


def save_build(db, plan, result):
    verification = result["verification"]
    if not verification.get("passed") or not verification.get("cases"):
        raise ValueError("동작 검증을 통과한 제작 기록이 필요합니다.")
    html = result["html"]
    digest = hashlib.sha256(html.encode()).hexdigest()
    artifact_id = uuid4().hex
    receipt = {"title": result["spec"]["title"], "plan": plan["nodes"], "reason": plan["reason"],
               "tasks": result["tasks"], "verification": verification, "sha256": digest}
    with closing(sqlite3.connect(db, timeout=10)) as connection, connection:
        connection.execute("CREATE TABLE IF NOT EXISTS portable_artifacts "
                           "(id TEXT PRIMARY KEY, title TEXT NOT NULL, html TEXT NOT NULL, receipt TEXT NOT NULL)")
        connection.execute("INSERT INTO portable_artifacts VALUES (?, ?, ?, ?)",
                           (artifact_id, receipt["title"], html, json.dumps(receipt, ensure_ascii=False)))
    return {**receipt, "artifact_url": "/artifacts/" + artifact_id,
            "download_url": "/artifacts/" + artifact_id + "/download"}


def load_build(db, artifact_id):
    with closing(sqlite3.connect(db, timeout=10)) as connection:
        if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='portable_artifacts'").fetchone():
            return None
        return connection.execute("SELECT title, html FROM portable_artifacts WHERE id=?", (artifact_id,)).fetchone()
