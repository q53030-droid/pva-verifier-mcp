"""Builder-facing MCP tools. Each invocation owns an isolated run database."""
from pathlib import Path
from tempfile import TemporaryDirectory

from mcp.server.fastmcp import FastMCP

from app import validate
from engine import Engine
import strict_json

mcp = FastMCP("PVA 검증", host="0.0.0.0", port=8000, stateless_http=True, json_response=True)


def evaluate(payload):
    clean = validate(payload)
    with TemporaryDirectory() as workspace:
        engine = Engine(Path(workspace) / "run.sqlite")
        result = engine.run(engine.start(clean))
    return {"decision": result["decision"], "status": result["status"],
            "tasks": [{"role": t["role"], "result": t["result"]} for t in result["tasks"]]}


@mcp.tool()
def verify_artifacts(goal: str, artifacts_json: str, criteria_json: str) -> dict:
    """자료를 병렬 검증하고 기준별 실행 증거를 반환한다.

    artifacts_json은 자료 키와 본문을 담은 JSON 객체 문자열이다.
    criteria_json은 id, description, artifact, check, expected를 가진 기준의 JSON 배열 문자열이다.
    check는 contains, exact, json_field 중 하나다. json_field에는 path 문자열 배열을 넣는다.
    선행 기준이 필요하면 deps 배열에 기준 ID를 넣는다.
    """
    return evaluate({
        "sample": "workflow",
        "mode": "rules",
        "goal": goal,
        "artifacts": parse_json(artifacts_json, "artifacts_json"),
        "criteria": parse_json(criteria_json, "criteria_json"),
    })


@mcp.tool()
def verify_record_reader(fields_json: str, cases_json: str) -> dict:
    """레코드 읽기 필드를 순서대로 적용하고 실제값과 기대값, 판정을 반환한다.

    fields_json은 읽을 필드 이름의 JSON 배열 문자열이다.
    cases_json은 record 객체와 expected 문자열을 가진 사례의 JSON 배열 문자열이다.
    """
    return evaluate({
        "sample": "custom",
        "mode": "rules",
        "goal": "입력 사례 호환성 검증",
        "fields": parse_json(fields_json, "fields_json"),
        "cases": parse_json(cases_json, "cases_json"),
    })


def parse_json(text: str, argument: str):
    try:
        return strict_json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"{argument}에 올바른 JSON 문자열을 입력해 주세요.") from exc


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
