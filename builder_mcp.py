"""Builder-facing MCP tools. Each invocation owns an isolated run database."""
from pathlib import Path
from tempfile import TemporaryDirectory

from mcp.server.fastmcp import FastMCP

from app import validate
from engine import Engine

mcp = FastMCP("PVA 검증", host="0.0.0.0", port=8000, stateless_http=True, json_response=True)


def evaluate(payload):
    clean = validate(payload)
    with TemporaryDirectory() as workspace:
        engine = Engine(Path(workspace) / "run.sqlite")
        result = engine.run(engine.start(clean))
    return {"decision": result["decision"], "status": result["status"],
            "tasks": [{"role": t["role"], "result": t["result"]} for t in result["tasks"]]}


@mcp.tool()
def verify_artifacts(goal: str, artifacts: dict[str, str], criteria: list[dict]) -> dict:
    """빌더 리드가 설계한 기준과 선행 관계로 자료를 병렬 검증한다. criteria는 id,description,artifact,check,expected와 선택 deps를 갖는다. check는 contains/exact/json_field이며 json_field에는 path 문자열 배열이 필요하다. 결과에는 기준별 실행 증거가 포함된다."""
    return evaluate({"sample":"workflow","mode":"rules","goal":goal,"artifacts":artifacts,"criteria":criteria})


@mcp.tool()
def verify_record_reader(fields: list[str], cases: list[dict]) -> dict:
    """레코드 읽기 필드를 순서대로 적용해 사용자 사례를 검사한다. cases는 record 객체와 expected 문자열의 배열이다. 실제값과 기대값, 최종 판정을 반환한다."""
    return evaluate({"sample":"custom","mode":"rules","goal":"입력 사례 호환성 검증","fields":fields,"cases":cases})


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
