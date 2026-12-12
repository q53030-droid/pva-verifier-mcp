"""Select and execute a request-specific plan. Saved ballots remain served separately."""
from decimal import Decimal, DecimalException
import os
import re
from threading import BoundedSemaphore

from dynamic_workflow import DynamicBuildError, plan_dynamic, run_dynamic
from portable_store import save_build

_capacity = BoundedSemaphore(8)


class ProductionBusy(RuntimeError):
    pass


def reserve_request():
    if not _capacity.acquire(blocking=False):
        raise ProductionBusy("다른 요청을 처리 중입니다. 잠시 뒤 다시 시도해 주세요.")
    return _capacity.release


def _reply(answer, mode="direct"):
    return {"mode": mode, "answer": answer, "tasks": []}


def _quick_answer(brief):
    compact = re.sub(r"\s+", "", brief.lower()).rstrip("?.!~")
    if compact in {"안녕", "안녕하세요", "hello", "hi"}:
        return "안녕하세요. 어떤 일을 도와드릴까요?"
    # Offline conveniences only answer complete text requests; they never select a build.
    copy = re.fullmatch(r"(투표|저장|신청)버튼에쓸문구(?:하나만|하나|를)?써(?:줘|주세요)", compact)
    if copy:
        return {"투표": "이 작품에 투표하기", "저장": "저장하기", "신청": "참가 신청하기"}[copy[1]]
    calc = re.fullmatch(r"(-?\d{1,12}(?:\.\d{1,8})?)([+*/×÷-])(-?\d{1,12}(?:\.\d{1,8})?)(?:은|는|=)?(?:얼마(?:야|예요)?|계산해(?:줘)?)?", compact)
    if calc:
        left, op, right = calc.groups()
        ops = {"+": Decimal.__add__, "-": Decimal.__sub__, "*": Decimal.__mul__, "×": Decimal.__mul__,
               "/": Decimal.__truediv__, "÷": Decimal.__truediv__}
        try:
            return format(ops[op](Decimal(left), Decimal(right)).normalize(), "f")
        except DecimalException:
            return "0으로는 나눌 수 없어요."
    return None


def plan_request(brief):
    if not isinstance(brief, str) or not 1 <= len(brief.strip()) <= 2000:
        raise ValueError("요청을 1~2,000자로 입력해 주세요.")
    brief = brief.strip()
    answer = _quick_answer(brief)
    if answer is not None:
        return _reply(answer)
    if os.environ.get("BMA_PROVIDER") != "codex" and not (os.environ.get("BMA_MODEL") and os.environ.get("BMA_API_KEY")):
        return _reply("이 요청을 분석할 모델 연결이 필요합니다. 모델을 연결한 뒤 다시 실행해 주세요.", "clarify")
    return plan_dynamic(brief)


def execute_plan(store, plan, on_event=None, *, inline_html=False):
    if plan["mode"] != "build":
        return plan
    result = run_dynamic(plan, on_event)
    receipt = save_build(store.db, plan, result)
    if inline_html:
        receipt.pop("artifact_url")
        receipt.pop("download_url")
        receipt["html"] = result["html"]
    return {**receipt, "mode": "orchestrated", "answer": f"‘{receipt['title']}’ 제작과 동작 검증을 마쳤습니다."}


def execute_request(store, brief, on_event=None, *, allow_publish=True):
    release = reserve_request()
    try:
        return execute_plan(store, plan_request(brief), on_event, inline_html=not allow_publish)
    finally:
        release()
