import json
import unittest
from unittest import mock

from fastapi.testclient import TestClient

import api

RESULTS = [{"chunk_text": "rate limiter PR", "frame_id": 1, "timestamp": 1.0, "app_name": "Chrome",
            "window_title": "", "_distance": 0.1}]


def lines(response):
    return [json.loads(line) for line in response.text.splitlines() if line]


class TestSearchStream(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(api.app)

    def search(self):
        return lines(self.client.post("/search", json={"query": "rate limiter"}))

    def test_results_come_first_then_answer_tokens(self):
        with mock.patch.object(api, "retrieve", return_value=(RESULTS, None)), \
             mock.patch.object(api, "chat_stream", lambda messages, stop: iter(["You ", "reviewed it."])):
            msgs = self.search()
        assert msgs == [{"results": RESULTS}, {"token": "You "}, {"token": "reviewed it."}]

    def test_no_results_skips_the_llm(self):
        with mock.patch.object(api, "retrieve", return_value=([], None)), \
             mock.patch.object(api, "chat_stream", side_effect=AssertionError("LLM called")):
            msgs = self.search()
        assert msgs == [{"results": []}, {"token": "No relevant results found."}]

    def test_llm_failure_ends_with_an_error_line(self):
        def failing(messages, stop):
            yield "partial "
            raise RuntimeError("model crashed")

        with mock.patch.object(api, "retrieve", return_value=(RESULTS, None)), \
             mock.patch.object(api, "chat_stream", failing):
            msgs = self.search()
        assert msgs[:2] == [{"results": RESULTS}, {"token": "partial "}]
        assert msgs[2] == {"error": "answer failed: model crashed"}
