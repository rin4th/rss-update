"""Tests for the global AI curator: selection, ranking and validation."""

from __future__ import annotations

import asyncio
import json
import unittest

from curator import (
    Curator,
    Curation,
    CuratedItem,
    cvss_score,
    ensure_cve_coverage,
    extract_content,
)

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


def row(
    index: int,
    source: str = "The Hacker News",
    title: str = "Title",
    summary: str = "Body",
    category: str = "",
    prompt: str = "",
) -> dict:
    return {
        "id": index + 1,
        "feed_id": 1,
        "feed_title": source,
        "feed_category": category,
        "feed_prompt": prompt,
        "title": title,
        "summary": summary,
        "link": f"https://example.com/{index}",
        "published": "Feb 21, 2026",
    }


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

    def __init__(self, body: str, fail_times: int = 0, **kwargs) -> None:
        super().__init__("http://example/v1", "key", "model", timeout=1, **kwargs)
        self.body = body
        self.fail_times = fail_times
        self.calls = 0
        self.last_payload: dict = {}

    async def _post(self, payload: dict) -> str:
        self.calls += 1
        self.last_payload = payload
        if self.calls <= self.fail_times:
            raise RuntimeError("boom")
        return self.body


def body_for(content: str) -> str:
    return json.dumps({"choices": [{"message": {"content": content}}]})


class CurateTests(unittest.TestCase):
    def test_keeps_model_order_and_importance(self) -> None:
        content = json.dumps(
            {
                "intro": "What matters today.",
                "items": [
                    {"id": 2, "importance": "critical", "summary": "Second."},
                    {"id": 1, "importance": "high", "summary": "First."},
                ],
            }
        )
        result = asyncio.run(FakeCurator(body_for(content)).curate([row(1), row(2)]))

        assert result is not None
        self.assertEqual([item.index for item in result.items], [2, 1])
        self.assertEqual(
            [item.importance for item in result.items], ["critical", "high"]
        )
        self.assertEqual(result.intro, "What matters today.")

    def test_unknown_importance_falls_back_to_normal(self) -> None:
        content = json.dumps(
            {"intro": "", "items": [{"id": 1, "importance": "urgent!!", "summary": "s"}]}
        )
        result = asyncio.run(FakeCurator(body_for(content)).curate([row(1)]))
        assert result is not None
        self.assertEqual(result.items[0].importance, "normal")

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
        result = asyncio.run(FakeCurator(body_for(content)).curate([row(1), row(2)]))
        assert result is not None
        self.assertEqual([item.index for item in result.items], [1])

    def test_digest_size_is_capped(self) -> None:
        content = json.dumps(
            {
                "intro": "",
                "items": [{"id": i, "summary": f"s{i}"} for i in range(1, 11)],
            }
        )
        curator = FakeCurator(body_for(content), max_digest_items=4)
        result = asyncio.run(curator.curate([row(i) for i in range(1, 11)]))
        assert result is not None
        self.assertEqual(len(result.items), 4)
        self.assertEqual([item.index for item in result.items], [1, 2, 3, 4])

    def test_invalid_json_retries_then_gives_up(self) -> None:
        curator = FakeCurator(body_for("not json at all"))
        result = asyncio.run(curator.curate([row(1)]))
        self.assertIsNone(result)
        self.assertEqual(curator.calls, 2)

    def test_transport_failure_retries_then_gives_up(self) -> None:
        curator = FakeCurator(body_for('{"items": []}'), fail_times=5)
        result = asyncio.run(curator.curate([row(1)]))
        self.assertIsNone(result)
        self.assertEqual(curator.calls, 2)

    def test_retry_succeeds_on_second_attempt(self) -> None:
        curator = FakeCurator(body_for('{"intro": "", "items": []}'), fail_times=1)
        self.assertIsNotNone(asyncio.run(curator.curate([row(1)])))
        self.assertEqual(curator.calls, 2)

    def test_payload_has_sources_and_item_attribution(self) -> None:
        curator = FakeCurator(body_for('{"intro": "", "items": []}'))
        rows = [
            row(1, source="The Hacker News", category="vulnerability",
                prompt="skip vendor posts"),
            row(2, source="The Hacker News", category="vulnerability"),
            row(3, source="BleepingComputer", category="news"),
        ]
        asyncio.run(curator.curate(rows))

        user = json.loads(curator.last_payload["messages"][1]["content"])
        self.assertEqual(user["max_items"], 12)
        self.assertEqual(len(user["sources"]), 2)
        hacker_news = next(
            source
            for source in user["sources"]
            if source["source"] == "The Hacker News"
        )
        self.assertEqual(hacker_news["category"], "vulnerability")
        self.assertIn("CVE feeds", hacker_news["category_note"])
        self.assertEqual(hacker_news["instructions"], "skip vendor posts")
        self.assertEqual(
            [item["source"] for item in user["items"]],
            ["The Hacker News", "The Hacker News", "BleepingComputer"],
        )

    def test_cve_items_require_a_cve_id_in_the_source_text(self) -> None:
        content = json.dumps(
            {
                "intro": "",
                "items": [
                    {"id": 1, "kind": "cve", "summary": "has an id"},
                    {"id": 2, "kind": "cve", "summary": "no id here"},
                ],
            }
        )
        rows = [
            row(1, title="CVE-2026-12345 - RCE in Widget", summary="critical"),
            row(2, title="Widget has a flaw", summary="no identifier"),
        ]
        result = asyncio.run(FakeCurator(body_for(content)).curate(rows))

        assert result is not None
        self.assertEqual([item.index for item in result.items], [1])
        self.assertEqual(result.items[0].kind, "cve")

    def test_kind_defaults_to_news(self) -> None:
        content = json.dumps(
            {"intro": "", "items": [{"id": 1, "summary": "no kind field"}]}
        )
        result = asyncio.run(FakeCurator(body_for(content)).curate([row(1)]))
        assert result is not None
        self.assertEqual(result.items[0].kind, "news")

    def test_unknown_kind_falls_back_to_news(self) -> None:
        content = json.dumps(
            {"intro": "", "items": [{"id": 1, "kind": "tooling", "summary": "x"}]}
        )
        result = asyncio.run(FakeCurator(body_for(content)).curate([row(1)]))
        assert result is not None
        self.assertEqual(result.items[0].kind, "news")

    def test_payload_requests_kind(self) -> None:
        curator = FakeCurator(body_for('{"intro": "", "items": []}'))
        asyncio.run(curator.curate([row(1)]))
        user = json.loads(curator.last_payload["messages"][1]["content"])
        fields = user["output_format"]["items"][0]
        self.assertIn("kind", fields)
        self.assertIn("importance", fields)

    def test_title_is_requested_only_for_placeholder_sources(self) -> None:
        content = json.dumps(
            {
                "intro": "",
                "items": [
                    {"id": 1, "title": "AI headline one", "summary": "s1"},
                    {"id": 2, "title": "AI headline two", "summary": "s2"},
                ],
            }
        )
        rows = [row(1, title="{"), row(2, title="Real title")]
        result = asyncio.run(FakeCurator(body_for(content)).curate(rows))

        assert result is not None
        self.assertEqual(result.items[0].title, "AI headline one")
        self.assertIsNone(result.items[1].title)

    def test_payload_marks_missing_titles(self) -> None:
        curator = FakeCurator(body_for('{"intro": "", "items": []}'))
        asyncio.run(
            curator.curate([row(1, title="{"), row(2, title="Real title")])
        )
        user = json.loads(curator.last_payload["messages"][1]["content"])
        self.assertTrue(user["items"][0]["title_missing"])
        self.assertFalse(user["items"][1]["title_missing"])

    def test_empty_rows_skip_the_call(self) -> None:
        curator = FakeCurator(body_for('{"items": []}'))
        self.assertIsNone(asyncio.run(curator.curate([])))
        self.assertEqual(curator.calls, 0)

    def test_result_type(self) -> None:
        result = asyncio.run(
            FakeCurator(body_for('{"intro": "", "items": []}')).curate([row(1)])
        )
        self.assertIsInstance(result, Curation)


class CveCoverageTests(unittest.TestCase):
    def test_cvss_score_extraction(self) -> None:
        self.assertEqual(cvss_score(row(1, summary="CVSS score: 9.9")), 9.9)
        self.assertEqual(cvss_score(row(1, summary="Severity: 7.1 | HIGH")), 7.1)
        self.assertEqual(cvss_score(row(1, summary="Severity: 0.0 | NA")), 0.0)
        self.assertEqual(cvss_score(row(1, summary="CVSS 10.0")), 10.0)
        self.assertIsNone(cvss_score(row(1, summary="no score here")))

    def test_promotes_highest_scoring_cves_first(self) -> None:
        rows = [
            row(1, title="CVE-2026-1111", summary="CVSS 8.1 high"),
            row(2, title="CVE-2026-2222", summary="CVSS 9.8 critical"),
            row(3, title="CVE-2026-3333", summary="CVSS 7.5 high"),
        ]
        curation = Curation(intro="", items=[])
        result = ensure_cve_coverage(curation, rows, min_items=2, min_score=7.0)

        self.assertEqual([item.index for item in result.items], [2, 1])
        self.assertEqual(
            [(item.kind, item.importance) for item in result.items],
            [("cve", "critical"), ("cve", "high")],
        )
        self.assertTrue(result.items[0].summary.startswith("CVSS 9.8"))

    def test_no_promotion_when_enough_cves_already(self) -> None:
        rows = [row(1, title="CVE-2026-1111", summary="CVSS 9.8")]
        curation = Curation(
            intro="", items=[CuratedItem(1, "already there", "critical", "cve")]
        )
        result = ensure_cve_coverage(curation, rows, min_items=1, min_score=7.0)
        self.assertEqual(len(result.items), 1)

    def test_skips_already_selected_and_low_scores(self) -> None:
        rows = [
            row(1, title="CVE-2026-1111", summary="CVSS 6.5 medium"),
            row(2, title="CVE-2026-2222", summary="CVSS 9.1 critical"),
        ]
        curation = Curation(
            intro="", items=[CuratedItem(2, "kept", "critical", "cve")]
        )
        result = ensure_cve_coverage(curation, rows, min_items=3, min_score=7.0)
        self.assertEqual(len(result.items), 1)

    def test_requires_cve_id_in_text(self) -> None:
        rows = [row(1, title="Some flaw", summary="CVSS 9.9 but no identifier")]
        result = ensure_cve_coverage(
            Curation(intro="", items=[]), rows, min_items=1, min_score=7.0
        )
        self.assertEqual(result.items, [])

    def test_curate_promotes_cves_the_model_dropped(self) -> None:
        content = json.dumps(
            {
                "intro": "",
                "items": [{"id": 1, "kind": "news", "summary": "A breach."}],
            }
        )
        rows = [
            row(1, title="Big breach", summary="Attackers stole data."),
            row(2, title="CVE-2026-1111 - RCE", summary="CVSS 9.8 critical"),
            row(3, title="CVE-2026-2222 - LFI", summary="CVSS 8.2 high"),
        ]
        result = asyncio.run(
            FakeCurator(body_for(content), min_cve_items=2, cve_min_score=7.0).curate(
                rows
            )
        )
        assert result is not None
        self.assertEqual([item.index for item in result.items], [1, 2, 3])
        self.assertEqual(
            [item.kind for item in result.items], ["news", "cve", "cve"]
        )


if __name__ == "__main__":
    unittest.main()
