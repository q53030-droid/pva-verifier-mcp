import io
import json
import os
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import workers
from dynamic_workflow import PLAN_PROMPT
from production_service import plan_request


class BuilderWorkerTests(unittest.TestCase):
    def setUp(self):
        self.url = "https://worker-example.agent.be-myagent.ai/agent/v1/run"
        self.key = "sample-test-key"
        settings = {"BMA_PROVIDER": "bemyagent", "BMA_WORKER_URL": self.url, "BMA_WORKER_KEY": self.key}
        self.enterContext(patch.dict(os.environ, settings, clear=True))
        self.opener = self.enterContext(patch("workers.urllib.request.build_opener")).return_value

    def reply(self, value):
        envelope = {"outputs": [{"outputs": [{"results": {"message": {"text": value}}}]}]}
        self.opener.open.return_value = io.BytesIO(json.dumps(envelope).encode())

    def test_full_planner_call_contains_schema_and_separate_data(self):
        self.reply(json.dumps({"mode": "direct", "answer": "내일 점검합니다."}))
        brief = "점검 공지를 한 문장으로 요약해 줘."
        self.assertEqual(plan_request(brief)["answer"], "내일 점검합니다.")
        request, = self.opener.open.call_args.args
        self.assertEqual(request.full_url, self.url)
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("X-api-key"), self.key)
        self.assertNotIn("X-api-key", request.headers)
        body = json.loads(request.data)
        self.assertEqual(set(body), {"input_value", "input_type", "output_type"})
        self.assertEqual((body["input_type"], body["output_type"]), ("chat", "chat"))
        work = json.loads(body["input_value"].split("\n", 1)[1])
        self.assertEqual(work["data"], {"brief": brief})
        self.assertEqual(work["instruction"], PLAN_PROMPT)
        self.assertIn("nodes", work["response_schema"]["properties"])

    def test_unconfigured_worker_ignores_other_provider_keys(self):
        del os.environ["BMA_WORKER_KEY"]
        os.environ.update(BMA_MODEL="other", BMA_API_KEY="other-key")
        self.assertEqual(plan_request("새 도구를 만들어 줘")["mode"], "clarify")
        self.opener.open.assert_not_called()

    def test_untrusted_addresses_fail_before_sending(self):
        for url in (self.url.replace("https:", "http:"), self.url + "?a=b",
                    self.url.replace("worker-example.", "user@worker-example."),
                    self.url.replace(".ai/", ".ai.example.org/"), self.url.replace("/agent/v1", ":443/agent/v1")):
            with self.subTest(url=url), patch.dict(os.environ, BMA_WORKER_URL=url):
                with self.assertRaises(workers.ModelProviderError):
                    plan_request("새 도구를 만들어 줘")
        self.opener.open.assert_not_called()
        self.assertIsNone(workers._NoWorkerRedirect().redirect_request(None, None, 307, "", {}, self.url))

    def test_busy_timeout_and_bad_replies_release_slot_without_replay(self):
        for status in (401, 403, 429, 503, 302):
            self.opener.open.side_effect = HTTPError(self.url, status, self.key, {}, io.BytesIO())
            with self.subTest(status=status), self.assertRaises(workers.ModelProviderError) as err:
                plan_request("요청을 정리해 줘")
            self.assertNotIn(self.key, str(err.exception))
        self.opener.open.side_effect = TimeoutError()
        with self.assertRaisesRegex(workers.ModelProviderError, "시간"):
            plan_request("요청을 정리해 줘")
        self.opener.open.side_effect = None
        self.reply("지금 처리 중인 작업이 많아 새 작업 공간을 만들 수 없습니다. 잠시 후 다시 요청해 주세요.")
        with self.assertRaisesRegex(workers.ModelProviderError, "세션 한도"):
            plan_request("요청을 정리해 줘")
        self.reply(self.key)
        with self.assertRaisesRegex(workers.ModelProviderError, "JSON") as err:
            plan_request("요청을 정리해 줘")
        self.assertNotIn(self.key, str(err.exception))
        self.assertEqual(self.opener.open.call_count, 8)

    def test_limits_inflight_jobs_and_honors_existing_deadline(self):
        for _ in range(2):
            self.assertTrue(workers._BUILDER_SLOTS.acquire(blocking=False))
            self.addCleanup(workers._BUILDER_SLOTS.release)
        token = workers.MODEL_DEADLINE.set(time.monotonic() + 0.04)
        self.addCleanup(workers.MODEL_DEADLINE.reset, token)
        with self.assertRaisesRegex(workers.ModelProviderError, "대기 시간"):
            workers._model({}, PLAN_PROMPT, {"brief": "실험"})
        self.opener.open.assert_not_called()
