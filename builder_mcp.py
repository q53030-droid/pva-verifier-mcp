"""Builder-facing MCP tools. Each invocation owns an isolated run database."""
import json
import os
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from typing import Annotated, Literal, NotRequired, TypedDict
from urllib.parse import urlsplit

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import DEFAULT_MAX_REQUEST_BODY_SIZE
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app import MAX_BODY, InputError, validate
from engine import Engine
from production_http import Production, production_path
from production_service import execute_request
import strict_json
from puzzle_build import DIFFICULTIES, THEMES
from puzzle_service import builder_delivery, game_from_link, produce_game, produce_revision


def _request_id(body):
    try:
        envelope = json.loads(body)
        if (not isinstance(envelope, dict) or envelope.get("jsonrpc") != "2.0"
                or "method" not in envelope or "result" in envelope or "error" in envelope):
            return None
        identifier = envelope.get("id")
        if type(identifier) is str:
            identifier.encode("utf-8")
            return identifier
        if type(identifier) is int:
            return identifier
    except (ValueError, RecursionError):
        # Malformed JSON and strings that cannot be serialized as UTF-8 have no usable ID.
        return None
    return None


_MAX_ERROR_BYTES = 64 * 1024
_ERROR_MESSAGES = {-32700: "parse_error", -32600: "invalid_request", -32602: "invalid_params"}


def _redacted_error(error_body, request_body):
    try:
        code = json.loads(error_body)["error"]["code"]
        message = _ERROR_MESSAGES[code]
    except (ValueError, KeyError, TypeError, RecursionError):
        code, message = -32600, "invalid_request"
    return JSONResponse({
        "jsonrpc": "2.0",
        "id": _request_id(request_body) if request_body is not None and code != -32700 else None,
        "error": {"code": code, "message": message},
    }, status_code=400)


def _private_protocol_error(app: ASGIApp) -> ASGIApp:
    async def middleware(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"].rstrip("/") != "/mcp":
            await app(scope, receive, send)
            return

        body: bytes | bytearray | None = b"" if scope["method"] == "POST" else None
        body_complete = False
        redact_response = False
        error_body: bytearray | None = bytearray()

        async def receive_with_id_capture() -> Message:
            nonlocal body, body_complete
            message = await receive()
            if body is not None and message["type"] == "http.request":
                chunk = message.get("body", b"")
                body_complete = not message.get("more_body", False)
                if len(body) + len(chunk) > DEFAULT_MAX_REQUEST_BODY_SIZE:
                    body = None
                elif not body and body_complete:
                    body = chunk
                else:
                    if isinstance(body, bytes):
                        body = bytearray(body)
                    body.extend(chunk)
            return message

        async def send_redacted_error(message: Message) -> None:
            nonlocal body, redact_response, error_body
            if message["type"] == "http.response.start":
                content_type = Headers(raw=message["headers"]).get("content-type", "").partition(";")[0].strip().lower()
                redact_response = message["status"] == 400 and content_type == "application/json"
                if not redact_response:
                    body = None
            if not redact_response:
                await send(message)
                return
            if message["type"] == "http.response.body":
                # The SDK's outer error may contain original input. Forward only the code.
                chunk = message.get("body", b"")
                if error_body is not None:
                    if len(error_body) + len(chunk) > _MAX_ERROR_BYTES:
                        error_body = None
                    else:
                        error_body.extend(chunk)
                if not message.get("more_body", False):
                    response = _redacted_error(error_body, body if body_complete else None)
                    await response(scope, receive, send)

        # Observe only bytes the SDK chooses to read. Requests above the limit still reach it.
        await app(scope, receive_with_id_capture, send_redacted_error)

    return middleware


@lru_cache(maxsize=4)
def _production(db):
    return Production(db)


_PRODUCTION_LOCK = Lock()


def _configured_production():
    db = os.environ.get("PVA_STATE_DB") or str(Path(__file__).with_name("runs.sqlite3"))
    with _PRODUCTION_LOCK:
        return _production(db)


def _public_base():
    base = os.environ.get("PVA_PUBLIC_BASE_URL", "")
    if not base or any(ch.isspace() or ord(ch) < 32 or ch == "\\" for ch in base):
        return None
    try:
        parsed = urlsplit(base)
        port = parsed.port
    except ValueError:
        return None
    loopback = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    if (not parsed.hostname or parsed.username is not None or parsed.password is not None
            or parsed.path not in ("", "/") or "?" in base or "#" in base or port == 0
            or (parsed.scheme != "https" and not (parsed.scheme == "http" and loopback))):
        return None
    return parsed.scheme + "://" + parsed.netloc


async def _production_data(request):
    origin = request.headers.get("Origin")
    if origin is not None:
        try:
            parsed = urlsplit(origin)
        except ValueError:
            raise InputError(403, "다른 출처의 요청은 허용하지 않습니다.") from None
        if parsed.netloc != request.headers.get("Host") or parsed.scheme not in ("http", "https"):
            raise InputError(403, "다른 출처의 요청은 허용하지 않습니다.")
    try:
        length = int(request.headers.get("Content-Length", "0"))
    except ValueError:
        raise InputError(400, "요청 크기가 잘못됐습니다.") from None
    if not 0 <= length <= MAX_BODY:
        raise InputError(413, "요청이 너무 큽니다.")
    if request.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise InputError(415, "Content-Type은 application/json이어야 합니다.")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_BODY:
            raise InputError(413, "요청이 너무 큽니다.")
        raw.extend(chunk)
    try:
        return strict_json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        raise InputError(400, "JSON 형식을 확인하세요.") from None


def _production_web(app: ASGIApp) -> ASGIApp:
    async def middleware(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not production_path(scope["path"]):
            await app(scope, receive, send)
            return
        request = Request(scope, receive)
        try:
            if request.method not in ("GET", "POST"):
                raise InputError(405, "지원하지 않는 요청 방식입니다.")
            data = await _production_data(request) if request.method == "POST" else None

            def handle():
                production = _configured_production()
                return production.handle(request.method, scope["path"], data, request.headers)

            status, body, headers = await run_in_threadpool(handle)
        except InputError as exc:
            status, body, headers = exc.status, {"error": str(exc)}, {}
        headers = {key.lower(): value for key, value in headers.items()}
        headers.setdefault("cache-control", "no-store")
        headers.setdefault("x-content-type-options", "nosniff")
        if "set-cookie" in headers and scope["scheme"] == "https":
            headers["set-cookie"] += "; Secure"
        if isinstance(body, bytes):
            response = Response(body, status, headers, media_type="text/html")
        else:
            response = JSONResponse(body, status, headers)
        await response(scope, receive, send)

    return middleware


class BuilderMCP(FastMCP):
    async def list_tools(self):
        tools = await super().list_tools()
        for tool in tools:
            tool.inputSchema = {**tool.inputSchema, "additionalProperties": False}
        return tools

    async def call_tool(self, name, arguments):
        # FastMCP's argument model otherwise ignores unknown keys before calling the tool.
        tool = next((tool for tool in await self.list_tools() if tool.name == name), None)
        if tool is not None and arguments.keys() - tool.inputSchema["properties"].keys():
            raise ToolError("tool_call_failed")
        try:
            return await super().call_tool(name, arguments)
        except ToolError:
            raise ToolError("tool_call_failed") from None

    def streamable_http_app(self):
        app = super().streamable_http_app()
        app.add_middleware(_private_protocol_error)
        app.add_middleware(_production_web)
        return app


mcp = BuilderMCP("PVA 검증", host="0.0.0.0", port=8000, stateless_http=True, json_response=True)
READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
CREATE_ARTIFACT = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)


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


class LevelRevision(TypedDict):
    level: int
    previous_moves: int
    moves: int
    previous_difficulty: str
    difficulty: str
    preserved_levels: list[int]


class GameResult(TypedDict):
    status: Literal["ready", "player_unavailable", "invalid_input", "generation_failed"]
    play_url: str | None
    difficulty: str | None
    theme: str | None
    seed: int | None
    levels: list[LevelStatistics]
    tasks: list[TaskTiming]
    revision: NotRequired[LevelRevision]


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


@mcp.tool(annotations=READ_ONLY, structured_output=False)
def verify_artifacts(
    goal: Annotated[str, Field(description="자료에서 확인할 목표.")],
    artifacts_json: Annotated[str, Field(
        description="자료 키와 본문을 담은 JSON 객체 문자열.",
        examples=['{"notice":"준비물은 멀티탭입니다."}'],
    )],
    criteria_json: Annotated[str, Field(
        description=(
            "검증 기준의 JSON 배열 문자열. id, description, artifact, check, expected가 필수다. "
            "check는 contains, exact, json_field 중 하나다. json_field의 path는 문자열 배열이다. "
            "선택 필드인 deps는 선행 기준 ID 배열이다."
        ),
        examples=['[{"id":"equipment","description":"멀티탭 확인","artifact":"notice",'
                  '"check":"contains","expected":"멀티탭"}]'],
    )],
) -> VerificationResult:
    """자료와 검증 기준을 비교하고 판정과 근거의 위치를 반환한다.

    기준·자료 번호는 1부터 센다. contains 문자 범위는 0부터 세며 끝 위치는 포함하지 않는다.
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


@mcp.tool(annotations=READ_ONLY, structured_output=False)
def verify_record_reader(
    fields_json: Annotated[str, Field(
        description="읽기 우선순위에 따라 나열한 필드 이름의 JSON 배열 문자열.",
        examples=['["display_name","name"]'],
    )],
    cases_json: Annotated[str, Field(
        description="각 항목에 record 객체와 expected 문자열이 있는 JSON 배열 문자열.",
        examples=['[{"record":{"name":"민서"},"expected":"민서"}]'],
    )],
) -> VerificationResult:
    """레코드 읽기 우선순위를 검사하고 사례별 판정과 선택한 필드 번호를 반환한다.

    사례·필드 번호는 입력 순서대로 1부터 센다.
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


@mcp.tool(annotations=READ_ONLY, structured_output=False)
def create_puzzle_game(
    title: Annotated[str, Field(
        description="플레이 화면에 표시할 게임 제목. 링크를 가진 사람에게도 표시된다.",
        json_schema_extra={"minLength": 1, "maxLength": 60},
    )],
    difficulty: Annotated[str, Field(
        description="레벨 난이도. progressive는 입문부터 도전까지 난이도를 높인다.",
        json_schema_extra={"enum": ["progressive", *DIFFICULTIES]},
    )] = "progressive",
    level_count: Annotated[int, Field(
        strict=True, description="제작할 레벨 수.",
        json_schema_extra={"minimum": 1, "maximum": 5},
    )] = 3,
    seed: Annotated[int, Field(
        strict=True, description="같은 퍼즐 구성을 재현하는 시드.",
        json_schema_extra={"minimum": 0, "maximum": 2_147_483_647},
    )] = 42,
    theme: Annotated[str, Field(
        description="플레이 화면의 테마.",
        json_schema_extra={"enum": sorted(THEMES)},
    )] = "warehouse",
) -> GameResult:
    """상자 밀기 퍼즐을 생성하고 검증 결과와 플레이 링크를 반환한다."""
    # The game validator reports invalid_input for domain violations.
    try:
        return builder_delivery(produce_game(title, difficulty, level_count, seed, theme))
    except ValueError:
        return _game_error("invalid_input")
    except RuntimeError:
        return _game_error("generation_failed")


@mcp.tool(annotations=READ_ONLY, structured_output=False)
def revise_puzzle_game(
    play_url: Annotated[str, Field(description="이전 제작 또는 수정 결과의 전체 플레이 링크.")],
    level: Annotated[int, Field(strict=True, description="수정할 레벨 번호. 첫 판은 1이다.",
                                json_schema_extra={"minimum": 1, "maximum": 5})],
    difficulty: Annotated[str, Field(description="선택한 레벨의 새 난이도.",
                                     json_schema_extra={"enum": list(DIFFICULTIES)})],
    seed: Annotated[int, Field(strict=True, description="수정에 사용할 시드.",
                               json_schema_extra={"minimum": 0, "maximum": 2_147_483_647})] = 42,
) -> GameResult:
    """기존 게임의 한 판을 다시 만들고 변경 전후 최단 이동 수, 보존한 레벨 번호와 새 링크를 반환한다."""
    try:
        return builder_delivery(produce_revision(game_from_link(play_url), level, difficulty, seed))
    except ValueError:
        return _game_error("invalid_input")
    except RuntimeError:
        return _game_error("generation_failed")


@mcp.tool(annotations=CREATE_ARTIFACT, structured_output=False)
async def fulfill_request(
    brief: Annotated[str, Field(strict=True, min_length=1, max_length=2000, description=(
        "자연어 요청. 짧은 요청에 답하거나, 필요한 역할과 순서를 계획하여 브라우저에서 쓸 도구를 제작한다."
    ))],
) -> dict:
    """목표에 맞게 팀을 구성하고 검증된 HTML 도구와 작업 기록을 반환한다."""
    base = _public_base()

    def fulfill():
        production = _configured_production()
        return execute_request(production.store, brief, allow_publish=base is not None)

    result = await run_in_threadpool(fulfill)
    if result.get("artifact_url"):
        result = {**result, "artifact_url": base + result["artifact_url"], "download_url": base + result["download_url"]}
    return result


def _game_error(status):
    return {"status": status, "play_url": None, "difficulty": None, "theme": None,
            "seed": None, "levels": [], "tasks": []}


def _invalid_verification():
    return {"decision": "incomplete", "status": "invalid_input", "tasks": []}


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
