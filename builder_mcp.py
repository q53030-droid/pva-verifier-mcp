"""Builder-facing MCP tools. Each invocation owns an isolated run database."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal, TypedDict

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from app import InputError, validate
from engine import Engine
import strict_json
from puzzle_service import builder_delivery, produce_game


async def _private_protocol_error(request, call_next):
    response = await call_next(request)
    if response.status_code == 400 and "application/json" in response.headers.get("content-type", ""):
        # The SDK's outer request validation error can include its original input.
        body = b"".join([chunk async for chunk in response.body_iterator])
        messages = {-32700: "parse_error", -32600: "invalid_request", -32602: "invalid_params"}
        try:
            code = json.loads(body)["error"]["code"]
            message = messages[code]
        except (ValueError, KeyError, TypeError):
            code, message = -32600, "invalid_request"
        return JSONResponse({
            "jsonrpc": "2.0",
            "id": "server-error",
            "error": {"code": code, "message": message},
        }, status_code=400)
    return response


class BuilderMCP(FastMCP):
    async def call_tool(self, name, arguments):
        try:
            return await super().call_tool(name, arguments)
        except ToolError:
            raise ToolError("tool_call_failed") from None

    def streamable_http_app(self):
        app = super().streamable_http_app()
        app.add_middleware(BaseHTTPMiddleware, dispatch=_private_protocol_error)
        return app


mcp = BuilderMCP("PVA 검증", host="0.0.0.0", port=8000, stateless_http=True, json_response=True)


class Finding(TypedDict):
    status: Literal["pass", "concern", "fail", "error", "pending", "running", "unavailable"]
    scope: Literal["criterion", "record_read", "other"] | None
    evidence: dict | list[dict] | None


class VerificationTask(TypedDict):
    role: Literal["review", "verify", "requirements", "compatibility", "legacy_qa"]
    result: Finding


class VerificationResult(TypedDict):
    decision: Literal["pass", "hold", "incomplete"]
    status: Literal["passed", "blocked", "failed", "invalid_input"]
    tasks: list[VerificationTask]


class LevelStatistics(TypedDict):
    level: int
    difficulty: str
    moves: int
    pushes: int
    states: int
    attempts: int


class TaskTiming(TypedDict):
    role: str
    level: int
    started_ms: float
    ended_ms: float


class GameResult(TypedDict):
    status: Literal["ready", "player_unavailable", "invalid_input", "generation_failed"]
    play_url: str | None
    difficulty: str | None
    theme: str | None
    seed: int | None
    levels: list[LevelStatistics]
    tasks: list[TaskTiming]


def _datum(value, *, available=True):
    if not available:
        return {"type": "unavailable"}
    if type(value) is str:
        return {"type": "string", "length": len(value)}
    if value is None:
        return {"type": "null", "value": None}
    kind = type(value)
    if kind in (bool, int, float):
        return {"type": {bool: "boolean", int: "integer", float: "number"}[kind], "value": value}
    return {"type": "object" if isinstance(value, dict) else "array", "length": len(value)}


def _artifact_proof(criterion_id, evidence, payload):
    index, criterion = next(
        (index, criterion) for index, criterion in enumerate(payload["criteria"], 1)
        if criterion["id"] == criterion_id
    )
    names = list(payload["artifacts"])
    check = criterion["check"]
    proof = {
        "criterion_index": index,
        "artifact_index": names.index(criterion["artifact"]) + 1,
        "check": check,
        "path_depth": len(criterion["path"]) if check == "json_field" else 0,
    }
    if not isinstance(evidence, dict) or "passed" not in evidence:
        return proof
    passed = evidence["passed"]
    if evidence["error"]:
        outcome = "json_field_unavailable"
    elif passed:
        outcome = "matched"
    elif check == "contains":
        outcome = "substring_not_found"
    else:
        outcome = "mismatch"
    proof.update({
        "expected": _datum(evidence["expected"]),
        "actual": _datum(evidence["actual"], available=outcome not in ("json_field_unavailable", "substring_not_found")),
        "passed": passed,
        "outcome": outcome,
    })
    if check == "contains" and passed:
        start = payload["artifacts"][criterion["artifact"]].find(evidence["expected"])
        proof["matched_character_range"] = {"start": start, "end": start + len(evidence["expected"])}
    return proof


def _record_proof(evidence, fields):
    cases = []
    for index, row in enumerate(evidence, 1):
        selected = next((position for position, field in enumerate(fields, 1) if field in row["input"]), None)
        cases.append({
            "case_index": index,
            "selected_field_index": selected,
            "expected": _datum(row["expected"]),
            "actual": _datum(row["actual"], available=selected is not None),
            "passed": row["passed"],
            "outcome": "field_unavailable" if selected is None else ("matched" if row["passed"] else "mismatch"),
        })
    return cases


def _task(task, payload):
    role, _, criterion_id = task["role"].partition(":")
    result = task["result"] or {}
    status = result.get("status", task["status"])
    if status not in ("pass", "concern", "fail", "error", "pending", "running"):
        status = "unavailable"
    evidence = result.get("evidence")
    scope = result.get("scope")
    if role in ("review", "verify"):
        proof = _artifact_proof(criterion_id, evidence, payload)
        scope = "other" if scope == "other" else "criterion"
    else:
        fields = payload["fields"]
        if role == "legacy_qa" and isinstance(evidence, list):
            proof = _record_proof(evidence, fields)
        else:
            proof = {"field_order": list(range(1, len(fields) + 1))}
        scope = scope if scope in ("record_read", "other") else None
    return {"role": role, "result": {"status": status, "scope": scope, "evidence": proof}}


def evaluate(payload):
    clean = validate(payload)
    with TemporaryDirectory() as workspace:
        engine = Engine(Path(workspace) / "run.sqlite")
        result = engine.run(engine.start(clean))
    return {"decision": result["decision"], "status": result["status"],
            "tasks": [_task(task, clean) for task in result["tasks"]]}


@mcp.tool(structured_output=False)
def verify_artifacts(goal: str, artifacts_json: str, criteria_json: str) -> VerificationResult:
    """자료와 검증 기준을 비교하는 도구. 결과는 decision, status, tasks 객체다.

    artifacts_json은 자료 키와 본문을 담은 JSON 객체 문자열이다.
    criteria_json은 id, description, artifact, check, expected를 가진 기준의 JSON 배열 문자열이다.
    check는 contains, exact, json_field 중 하나다. json_field에는 path 문자열 배열을 넣는다.
    deps는 선택 항목인 선행 기준 ID 배열이다. 증거의 기준과 자료 번호는 입력 순서의 1부터 시작한다.
    문자열 일치 범위는 0부터 시작하고 끝 위치는 포함하지 않는다. JSON 경로는 깊이로 표시된다.
    """
    try:
        return evaluate({
            "sample": "workflow",
            "mode": "rules",
            "goal": goal,
            "artifacts": strict_json.loads(artifacts_json),
            "criteria": strict_json.loads(criteria_json),
        })
    except (InputError, ValueError, RecursionError):
        return _invalid_verification()


@mcp.tool(structured_output=False)
def verify_record_reader(fields_json: str, cases_json: str) -> VerificationResult:
    """레코드 읽기 순서를 사례별로 검사하는 도구. 결과는 decision, status, tasks 객체다.

    fields_json은 읽을 필드 이름의 JSON 배열 문자열이다.
    cases_json은 record 객체와 expected 문자열을 가진 사례의 JSON 배열 문자열이다.
    증거의 사례 번호와 선택한 필드 번호는 입력 배열 순서의 1부터 시작한다.
    """
    try:
        return evaluate({
            "sample": "custom",
            "mode": "rules",
            "goal": "입력 사례 호환성 검증",
            "fields": strict_json.loads(fields_json),
            "cases": strict_json.loads(cases_json),
        })
    except (InputError, ValueError, RecursionError):
        return _invalid_verification()


@mcp.tool(structured_output=False)
def create_puzzle_game(title: str, difficulty: str = "progressive", level_count: int = 3,
                       seed: int = 42, theme: str = "warehouse") -> GameResult:
    """풀이를 검증한 상자 밀기 퍼즐 게임을 생성한다.

    title은 1~60자, level_count는 1~5, seed는 0~2147483647 정수다.
    difficulty는 progressive/easy/standard/hard, theme은 warehouse/orbit/garden이다.
    결과는 상태, 레벨별 이동·탐색 통계, 작업 실측 구간, play_url을 담은 객체다.
    """
    try:
        return builder_delivery(produce_game(title, difficulty, level_count, seed, theme))
    except ValueError:
        status = "invalid_input"
    except RuntimeError:
        status = "generation_failed"
    return {"status": status, "play_url": None, "difficulty": None, "theme": None,
            "seed": None, "levels": [], "tasks": []}


def _invalid_verification():
    return {"decision": "incomplete", "status": "invalid_input", "tasks": []}


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
