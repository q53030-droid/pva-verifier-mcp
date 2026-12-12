"""Coordinate the roles that produce and verify a working poll."""

from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
import re
from threading import Lock
from time import perf_counter

from poll_store import build_ballot, render_poll_page, repair_ballot, verify_ballot


VIEWPORT_TAG = '<meta name="viewport" content="width=device-width, initial-scale=1">'


class PollBuildError(RuntimeError):
    """The poll could not be verified or released."""


class ScreenContractError(PollBuildError):
    """A generated screen disagrees with the verified ballot."""


class PollPageContract(HTMLParser):
    def __init__(self):
        super().__init__()
        self.features = set()
        self.options = []
        self.title = ""
        self.in_title = False
        self.label = None
        self.option_labels = []
        self.in_vote_form = False
        self.in_disabled_fieldset = False
        self.mobile_features = set()
        self.label_radios = 0
        self.protected_labels = 0

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "h1" and attributes.get("id") == "poll-title":
            self.in_title = True
        if tag == "form" and attributes.get("id") == "vote-form":
            self.features.add("vote")
            self.in_vote_form = True
        if tag == "meta" and attributes.get("name") == "viewport":
            settings = (attributes.get("content") or "").replace(" ", "").split(",")
            if "width=device-width" in settings and "initial-scale=1" in settings:
                self.mobile_features.add("viewport")
        if tag == "fieldset" and self.in_vote_form and "disabled" in attributes:
            self.in_disabled_fieldset = True
        if tag == "label":
            self.label = []
            self.label_radios = 0
        if tag == "input" and attributes.get("type") == "radio" and attributes.get("name") == "option":
            self.options.append(attributes.get("value"))
            if self.in_disabled_fieldset and self.label is not None and "required" in attributes:
                self.label_radios += 1
        if tag == "button" and attributes.get("type") == "submit" and self.in_disabled_fieldset:
            self.mobile_features.add("submit")
        if tag == "button" and attributes.get("id") == "close-btn":
            self.features.add("close")
            if "hidden" in attributes and "disabled" in attributes:
                self.mobile_features.add("close")
        if tag == "section" and attributes.get("id") == "results" and "hidden" in attributes:
            self.features.add("results")

    def handle_data(self, data):
        if self.in_title:
            self.title += data
        if self.label is not None:
            self.label.append(data)

    def handle_endtag(self, tag):
        if tag == "h1":
            self.in_title = False
        if tag == "label" and self.label is not None:
            label = "".join(self.label).strip()
            self.option_labels.append(label)
            if label and self.label_radios == 1:
                self.protected_labels += 1
            self.label = None
        if tag == "form":
            self.in_vote_form = False
        if tag in {"form", "fieldset"}:
            self.in_disabled_fieldset = False


def _inspect_page(page):
    contract = PollPageContract()
    contract.feed(page)
    contract.close()
    return contract


def verify_mobile_screen(page, choice_count):
    """Check the markup needed for the mobile voting flow."""
    contract = _inspect_page(page)
    requirements = {
        "viewport": "기기 폭에 맞추는 화면 설정이 없습니다.",
        "submit": "상태 확인 전 잠긴 투표 폼에 제출 버튼이 없습니다.",
        "close": "처음 화면에서 마감 버튼이 숨겨지고 잠겨 있어야 합니다.",
    }
    findings = {key: message for key, message in requirements.items() if key not in contract.mobile_features}
    if (contract.protected_labels != choice_count or len(contract.options) != choice_count
            or len(contract.option_labels) != choice_count):
        findings["options"] = "모든 선택지에 라디오 버튼과 누를 수 있는 레이블이 있어야 합니다."
    return {
        "passed": not findings,
        "violations": tuple(findings),
        "summary": " ".join(findings.values()) or "기기 폭, 선택지 레이블, 투표 제출과 초기 상태 잠금을 확인했습니다.",
    }


def _repair_mobile_screen(page, report, title, options):
    if report["violations"] == ("viewport",):
        revised, replacements = re.subn(r'<meta name="viewport"[^>]*>', VIEWPORT_TAG, page, count=1)
        if replacements:
            return revised
        revised, replacements = re.subn(r'<head>', f"<head>\n  {VIEWPORT_TAG}", page, count=1)
        if replacements:
            return revised
    return render_poll_page(title, options)


def build_poll(store, title, options, on_event=None, *, mobile=False):
    """Release a poll only after both deliverables and the verification are ready."""
    started = perf_counter()
    tasks = []
    event_lock = Lock()

    def emit(task):
        if on_event is not None:
            on_event({**task, "depends_on": task["depends_on"].copy()})

    def perform(task_id, role, depends_on, work, describe):
        task = {
            "id": task_id, "role": role, "depends_on": depends_on,
            "status": "running", "summary": "",
            "started_ms": round((perf_counter() - started) * 1000, 3), "ended_ms": None,
        }
        with event_lock:
            tasks.append(task)
            emit(task)
        try:
            output = work()
            status, summary = describe(output)
        except Exception as exc:
            with event_lock:
                summary = str(exc) if isinstance(exc, PollBuildError) else "작업을 완료하지 못했습니다."
                task.update(status="failed", summary=summary,
                            ended_ms=round((perf_counter() - started) * 1000, 3))
                emit(task)
            raise
        with event_lock:
            task.update(status=status, summary=summary,
                        ended_ms=round((perf_counter() - started) * 1000, 3))
            emit(task)
        return output

    def verification_summary(report):
        return ("passed" if report["passed"] else "failed", report["summary"])

    def create_screen():
        page = perform(
            "screen", "화면 제작", [], lambda: render_poll_page(title, options),
            lambda _: ("passed", "휴대폰용 선택 화면과 마감 뒤 결과 화면을 만들었습니다."),
        )
        if not mobile:
            return page, "screen", False
        report = perform(
            "mobile-qa", "모바일 화면 검증", ["screen"],
            lambda: verify_mobile_screen(page, len(options)), verification_summary,
        )
        if report["passed"]:
            return page, "mobile-qa", False
        page = perform(
            "mobile-repair", "화면 수정", ["screen", "mobile-qa"],
            lambda: _repair_mobile_screen(page, report, title, options),
            lambda _: ("passed", report["summary"] + " 문제가 있는 화면 구성을 수정했습니다."),
        )
        check_mobile_again(page, len(options), "mobile-repair")
        return page, "mobile-recheck", True

    def check_mobile_again(page, choice_count, repair_task):
        report = perform(
            "mobile-recheck", "모바일 화면 재검증", [repair_task],
            lambda: verify_mobile_screen(page, choice_count), verification_summary,
        )
        if not report["passed"]:
            raise PollBuildError("모바일 화면 재검증에 실패해 투표 페이지를 발행하지 못했습니다.")

    def create_ballot():
        ballot = perform(
            "ballot", "집계 설계", [], lambda: build_ballot(title, options),
            lambda _: ("passed", "선택지와 투표 저장·공개 조건을 정했습니다."),
        )
        report = perform(
            "ballot-qa", "집계 검증", ["ballot"], lambda: verify_ballot(ballot), verification_summary,
        )
        verified_task = "ballot-qa"
        if not report["passed"]:
            ballot = perform(
                "ballot-repair", "집계 수정", ["ballot", "ballot-qa"],
                lambda: repair_ballot(ballot, report),
                lambda _: ("passed", "검증에서 확인한 집계 문제를 수정했습니다."),
            )
            report = perform(
                "ballot-recheck", "집계 재검증", ["ballot-repair"],
                lambda: verify_ballot(ballot), verification_summary,
            )
            verified_task = "ballot-recheck"
        if not report["passed"]:
            raise PollBuildError("집계 재검증에 실패해 투표 페이지를 발행하지 못했습니다.")
        return ballot, verified_task

    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="pva-poll") as executor:
        screen_job = executor.submit(create_screen)
        ballot_job = executor.submit(create_ballot)
        page, screen_task, screen_repaired = screen_job.result()
        ballot, verified_task = ballot_job.result()

    def release():
        contract = _inspect_page(page)
        if contract.features != {"vote", "close", "results"}:
            raise ScreenContractError("투표, 마감, 결과 표시를 페이지에서 확인하지 못했습니다.")
        if (contract.title != ballot["title"]
                or contract.option_labels != ballot["options"]
                or contract.options != [str(index) for index in range(len(ballot["options"]))]):
            raise ScreenContractError("화면과 집계의 투표 제목 또는 선택지가 일치하지 않습니다.")
        return store.publish(ballot, page)

    def published(_):
        return "passed", "투표 화면을 검증된 집계 기능에 연결했습니다."

    try:
        delivery = perform("release", "통합·발행", [screen_task, verified_task], release, published)
    except ScreenContractError:
        if screen_repaired:
            raise
        page = perform("screen-repair", "화면 수정", ["release"],
                       lambda: render_poll_page(ballot["title"], ballot["options"]),
                       lambda _: ("passed", "검증된 제목과 선택지로 투표 화면을 다시 만들었습니다."))
        repaired_task = "screen-repair"
        if mobile:
            check_mobile_again(page, len(ballot["options"]), repaired_task)
            repaired_task = "mobile-recheck"
        delivery = perform("release-recheck", "통합 재검증·발행", [repaired_task, verified_task], release, published)
    return {**delivery, "tasks": tasks}
