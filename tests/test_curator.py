"""Tests for the AI curator: response decoding and validation."""

from __future__ import annotations

import asyncio
import json
import unittest

from curator import Curator, Curation, extract_content

PLAIN_BODY = json.dumps(
    {
        "choices": [
            {"message": {"role": "assistant", "content": '{"intro": "x", "items": []}'}}
        ]
    }
)

SSE_BODY = (
    '{"choices": [{"message": {"content": "{\\"intro\\": \\"sse\\", \\"items\\": []}"}}]}\n\n'
    "data: [DONE]\n\n"
)

DELTA_BODY = (
    'data: {"choices":[{"delta":{"content":"{\\"intro\\":"}}]}\n\n'
    'data: {"choices":[{"delta":{"content":" \\"hi\\", \\"items\\": []}"}}]}\n\n'
    "data: [DONE]\n\n"
)


def row(index: int, title: str = "Title", summary: str = "Body") -> dict:
    return {"id": index, "title": title, "summary": summary}


class ExtractContentTests(unittest.TestCase):
    def test_plain_json_body(self) -> None:
        self.assertEqual(extract_content(PLAIN_BODY), '{"intro": "x", "items": []}')

    def test_sse_body_with_raw_first_event(self) -> None:
        self.assertEqual(extract_content(SSE_BODY), '{"intro": "sse", "items": []}')

    def test_streamed_deltas_are_joined(self) -> None:
        self.assertEqual(extract_content(DELTA_BODY), '{"intro": "hi", "items": []}')

    def test_garbage_returns_empty(self) -> None:
        self.assertEqual(extract_content("<html>nope</html>"), "")


class FakeCurator(Curator):
    """Curator with the HTTP layer replaced by a fixed body."""

    def __init__(self, body: str, fail_times: int = 0) -> None:
        super().__init__("http://example/v1", "key", "model", timeout=1)
        self.body = body
        self.fail_times = fail_times
        self.calls = 0
        self.last_payload: dict | None = None

    async def _post(self, payload: dict) -> str:
        self.calls += 1
        self.last_payload = payload
        if self.calls <= self.fail_times:
            raise RuntimeError("boom")
        return self.body


def body_for(content: str) -> str:
    return json.dumps({"choices": [{"message": {"content": content}}]})


class CurateTests(unittest.TestCase):
    def test_keeps_selected_items_only(self) -> None:
        content = json.dumps(
            {
                "intro": "What matters today.",
                "items": [
                    {"id": 3, "summary": "Third item summary."},
                    {"id": 1, "summary": "First item summary."},
                ],
            }
        )
        curator = FakeCurator(body_for(content))
        rows = [row(1), row(2), row(3)]
        result = asyncio.run(curator.curate("Feed", "vulnerability", "", rows))

        self.assertIsInstance(result, Curation)
        assert result is not None
        self.assertEqual([item.index for item in result.items], [1, 3])
        self.assertEqual(result.intro, "What matters today.")

    def test_out_of_range_and_duplicate_ids_are_dropped(self) -> None:
        content = json.dumps(
            {
                "intro": "",
                "items": [
                    {"id": 1, "summary": "a"},
                    {"id": 1, "summary": "duplicate"},
                    {"id": 99, "summary": "out of range"},
                    {"id": "x", "summary": "bad id"},
                    {"id": 2, "summary": ""},
                ],
            }
        )
        curator = FakeCurator(body_for(content))
        result = asyncio.run(curator.curate("Feed", "", "", [row(1), row(2)]))
        assert result is not None
        self.assertEqual([item.index for item in result.items], [1])

    def test_invalid_json_retries_then_gives_up(self) -> None:
        curator = FakeCurator(body_for("not json at all"))
        result = asyncio.run(curator.curate("Feed", "", "", [row(1)]))
        self.assertIsNone(result)
        self.assertEqual(curator.calls, 2)

    def test_transport_failure_retries_then_gives_up(self) -> None:
        curator = FakeCurator(body_for('{"items": []}'), fail_times=5)
        result = asyncio.run(curator.curate("Feed", "", "", [row(1)]))
        self.assertIsNone(result)
        self.assertEqual(curator.calls, 2)

    def test_retry_succeeds_on_second_attempt(self) -> None:
        curator = FakeCurator(body_for('{"intro": "", "items": []}'), fail_times=1)
        result = asyncio.run(curator.curate("Feed", "", "", [row(1)]))
        self.assertIsNotNone(result)
        self.assertEqual(curator.calls, 2)

    def test_payload_carries_source_profile_and_ids(self) -> None:
        curator = FakeCurator(body_for('{"intro": "", "items": []}'))
        asyncio.run(
            curator.curate(
                "The Hacker News", "vulnerability", "skip sponsored posts", [row(1), row(2)]
            )
        )
        assert curator.last_payload is not None
        user = json.loads(curator.last_payload["messages"][1]["content"])
        self.assertEqual(user["source"], "The Hacker News")
        self.assertEqual(user["category"], "vulnerability")
        self.assertEqual(user["instructions"], "skip sponsored posts")
        self.assertEqual([item["id"] for item in user["items"]], [1, 2])
        self.assertEqual(
            curator.last_payload["response_format"], {"type": "json_object"}
        )

    def test_empty_rows_skip_the_call(self) -> None:
        curator = FakeCurator(body_for('{"items": []}'))
        self.assertIsNone(asyncio.run(curator.curate("Feed", "", "", [])))
        self.assertEqual(curator.calls, 0)


if __name__ == "__main__":
    unittest.main()
