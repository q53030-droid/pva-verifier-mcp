"""Build and publish event polls with shared, server-side vote counts."""

from contextlib import contextmanager
from hashlib import sha256
from hmac import compare_digest
from html import escape
import json
from pathlib import Path
import re
from secrets import token_urlsafe
import sqlite3
from tempfile import TemporaryDirectory
from uuid import uuid4


POLL_PAGE = Path(__file__).with_name("poll_page.html")
PAGE_FIELD = re.compile(r"%%(TITLE|OPTIONS)%%")
INVALID_LABEL = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")


class PollError(Exception):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


def _valid_label(value):
    return isinstance(value, str) and 1 <= len(value.strip()) <= 80 and not INVALID_LABEL.search(value)


def build_ballot(title, options, *, reveal_results="after_close"):
    """Turn the planner's proposal into a ballot the voting service can use."""
    if not _valid_label(title):
        raise PollError(400, "투표 제목을 1~80자로 입력해 주세요.")
    if not isinstance(options, (list, tuple)) or not 2 <= len(options) <= 8:
        raise PollError(400, "투표 항목은 2~8개가 필요합니다.")
    if any(not _valid_label(option) for option in options):
        raise PollError(400, "각 항목은 1~80자로 입력해 주세요.")
    if len({option.strip().casefold() for option in options}) != len(options):
        raise PollError(400, "투표 항목의 이름은 서로 달라야 합니다.")
    if reveal_results not in ("after_close", "live"):
        raise PollError(400, "득표 공개 조건을 확인해 주세요.")
    return {
        "title": title.strip(),
        "options": [option.strip() for option in options],
        "reveal_results": reveal_results,
    }


def render_poll_page(title, options):
    ballot = build_ballot(title, options)
    choices = "\n".join(
        '<label class="choice">'
        f'<input type="radio" name="option" value="{index}" required>'
        f'<span>{escape(option)}</span></label>'
        for index, option in enumerate(ballot["options"])
    )
    fields = {"TITLE": escape(ballot["title"]), "OPTIONS": choices}
    return PAGE_FIELD.sub(lambda match: fields[match[1]], POLL_PAGE.read_text(encoding="utf-8"))


class PollStore:
    def __init__(self, db):
        self.db = str(db)
        with self._connect() as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS polls (
                    id TEXT PRIMARY KEY,
                    ballot TEXT NOT NULL,
                    html TEXT NOT NULL,
                    manager_hash TEXT NOT NULL,
                    closed INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS poll_votes (
                    poll_id TEXT NOT NULL REFERENCES polls(id),
                    voter_id TEXT NOT NULL,
                    option_index INTEGER NOT NULL,
                    PRIMARY KEY (poll_id, voter_id)
                );
            """)

    @contextmanager
    def _connect(self):
        connection = sqlite3.connect(self.db, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def publish(self, ballot, html):
        if ballot.get("reveal_results", "after_close") != "after_close":
            raise PollError(422, "득표 공개 조건을 검증해야 투표를 열 수 있습니다.")
        return self._save_ballot(ballot, html)

    def _save_ballot(self, ballot, html):
        ballot = build_ballot(
            ballot["title"], ballot["options"],
            reveal_results=ballot.get("reveal_results", "after_close"),
        )
        poll_id = uuid4().hex
        token = token_urlsafe(32)
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO polls (id, ballot, html, manager_hash) VALUES (?, ?, ?, ?)",
                (poll_id, json.dumps(ballot, ensure_ascii=False), html, self._token_hash(token)),
            )
        poll_url = f"/poll/{poll_id}"
        return {"poll_url": poll_url, "manage_url": f"{poll_url}#manage={token}"}

    @staticmethod
    def _token_hash(token):
        return sha256(token.encode("utf-8")).hexdigest()

    @staticmethod
    def _poll(connection, poll_id):
        row = connection.execute(
            "SELECT ballot, closed, manager_hash FROM polls WHERE id = ?", (poll_id,)
        ).fetchone()
        if row is None:
            raise PollError(404, "투표 페이지를 찾을 수 없습니다.")
        return row

    def page(self, poll_id):
        with self._connect() as connection:
            row = connection.execute("SELECT html FROM polls WHERE id = ?", (poll_id,)).fetchone()
            if row is None:
                raise PollError(404, "투표 페이지를 찾을 수 없습니다.")
            return row["html"]

    @staticmethod
    def _state(connection, poll_id, row, voter=None):
        ballot = json.loads(row["ballot"])
        state = {"title": ballot["title"], "options": ballot["options"], "closed": bool(row["closed"])}
        state["already_voted"] = voter is not None and connection.execute(
            "SELECT 1 FROM poll_votes WHERE poll_id = ? AND voter_id = ?", (poll_id, voter)
        ).fetchone() is not None
        if state["closed"] or ballot.get("reveal_results") == "live":
            counts = [0] * len(state["options"])
            for option, count in connection.execute(
                "SELECT option_index, COUNT(*) FROM poll_votes WHERE poll_id = ? GROUP BY option_index",
                (poll_id,),
            ):
                counts[option] = count
            state["counts"] = counts
        return state

    def state(self, poll_id, voter=None):
        with self._connect() as connection:
            return self._state(connection, poll_id, self._poll(connection, poll_id), voter)

    def vote(self, poll_id, index, voter):
        if not isinstance(voter, str) or not voter:
            raise PollError(400, "투표에 필요한 브라우저 정보를 확인할 수 없습니다.")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._poll(connection, poll_id)
            if row["closed"]:
                raise PollError(409, "이미 마감한 투표입니다.")
            if type(index) is not int or not 0 <= index < len(json.loads(row["ballot"])["options"]):
                raise PollError(400, "유효한 투표 항목을 고르세요.")
            inserted = connection.execute(
                "INSERT INTO poll_votes (poll_id, voter_id, option_index) VALUES (?, ?, ?) "
                "ON CONFLICT (poll_id, voter_id) DO NOTHING",
                (poll_id, voter, index),
            )
            if not inserted.rowcount:
                raise PollError(409, "이 브라우저에서 이미 투표했습니다.")
            return self._state(connection, poll_id, row, voter)

    def close(self, poll_id, token):
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._poll(connection, poll_id)
            if (not isinstance(token, str) or not token.isascii()
                    or not compare_digest(row["manager_hash"], self._token_hash(token))):
                raise PollError(403, "투표를 마감할 권한이 없습니다.")
            connection.execute("UPDATE polls SET closed = 1 WHERE id = ?", (poll_id,))
            return self._state(connection, poll_id, self._poll(connection, poll_id))


def verify_ballot(ballot):
    """Exercise the real vote and close operations against a disposable poll."""
    with TemporaryDirectory() as directory:
        store = PollStore(Path(directory) / "verification.sqlite3")
        links = store._save_ballot(ballot, "")
        poll_id = links["poll_url"].rsplit("/", 1)[-1]
        token = links["manage_url"].split("#manage=", 1)[1]
        after_vote = store.vote(poll_id, 0, "verification")
        if "counts" in after_vote or "counts" in store.state(poll_id):
            return {"passed": False, "code": "early_results", "summary": "마감 전에 득표수가 노출됩니다."}
        after_close = store.close(poll_id, token)
        expected = [1, *([0] * (len(ballot["options"]) - 1))]
        if not after_close["closed"] or after_close.get("counts") != expected:
            return {"passed": False, "code": "wrong_count", "summary": "마감 후 집계가 기록한 투표와 다릅니다."}
        try:
            store.vote(poll_id, 1, "late-verification")
        except PollError as error:
            if error.status == 409:
                return {"passed": True, "summary": "마감 전 득표 비공개, 마감 후 정확한 집계와 추가 투표 차단 확인"}
            raise
        return {"passed": False, "code": "accepts_late_vote", "summary": "마감한 투표에 새 표가 기록됩니다."}


def repair_ballot(ballot, report):
    if report.get("code") == "early_results" and ballot.get("reveal_results") == "live":
        return build_ballot(ballot["title"], ballot["options"])
    raise PollError(422, "검증에 실패한 집계 설정을 자동으로 수정할 수 없습니다.")
