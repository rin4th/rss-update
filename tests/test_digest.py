"""Tests for digest rendering, scheduling and database migration."""

from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import unittest
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from database import Database
from digest import (
    MESSAGE_LIMIT,
    DigestScheduler,
    build_curated_messages,
    build_curated_pages,
    build_digest_pages,
    group_by_feed,
)
from curator import Curation, CuratedItem
from telegram_source import ChannelPost
from telegram_bot import send_digest_message

TZ = ZoneInfo("Asia/Jakarta")


def make_row(index: int = 0, summary: str = "Short summary.", **overrides) -> dict:
    row = {
        "id": index + 1,
        "feed_id": 1,
        "article_id": f"article-{index}",
        "title": f"Article {index}",
        "link": f"https://example.com/{index}",
        "summary": summary,
        "published": "Feb 21, 2026",
        "feed_title": "Example Feed",
    }
    row.update(overrides)
    return row


class TempDatabaseTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = str(Path(self._tmp.name) / "test.db")
        self.db = Database(self.db_path)

    def add_feed(self, title: str = "Example Feed") -> int:
        feed_id = self.db.add_feed("https://example.com/feed", title)
        assert feed_id is not None
        return feed_id

    def queue_article(self, feed_id: int, index: int, summary: str = "Body.") -> None:
        self.db.save_article(
            feed_id=feed_id,
            article_id=f"article-{index}",
            title=f"Article {index}",
            link=f"https://example.com/{index}",
            summary=summary,
            published="Feb 21, 2026",
        )


class FormattingTests(unittest.TestCase):
    def test_long_summary_is_truncated_at_word_boundary(self) -> None:
        summary = "word " * 400
        pages = build_digest_pages("Feed", [make_row(summary=summary)], 220)
        text = pages[0]
        self.assertIn("\u2026", text)
        self.assertLess(len(text), 700)

    def test_header_and_item_numbering(self) -> None:
        rows = [make_row(0), make_row(1)]
        pages = build_digest_pages("The Hacker News", rows, 220)
        self.assertEqual(len(pages), 1)
        self.assertTrue(pages[0].startswith("🔔 <b>RSS Update: The Hacker News</b>"))
        self.assertIn("New items: 2", pages[0])
        self.assertIn("1. <b><a href=\"https://example.com/0\">", pages[0])
        self.assertIn("2. <b><a href=\"https://example.com/1\">", pages[0])

    def test_html_is_escaped(self) -> None:
        row = make_row(title="A & B <script>", summary="x < y & z")
        pages = build_digest_pages("Feed & Co", [row], 220)
        text = pages[0]
        self.assertIn("Feed &amp; Co", text)
        self.assertIn("A &amp; B &lt;script&gt;", text)
        self.assertIn("x &lt; y &amp; z", text)
        self.assertNotIn("<script>", text)

    def test_missing_link_renders_plain_title(self) -> None:
        pages = build_digest_pages("Feed", [make_row(link="")], 220)
        self.assertIn("1. <b>Article 0</b>", pages[0])
        self.assertNotIn("<a href", pages[0])

    def test_long_digest_is_paginated_within_limit(self) -> None:
        rows = [make_row(i, summary="s" * 400) for i in range(40)]
        pages = build_digest_pages("Feed", rows, 220)
        self.assertGreater(len(pages), 1)
        for page in pages:
            self.assertLessEqual(len(page), MESSAGE_LIMIT)
            self.assertLess(len(page), 4096)
        self.assertIn("(cont. 2/", pages[1])

    def test_group_by_feed(self) -> None:
        rows = [make_row(0), make_row(1, feed_id=2), make_row(2)]
        grouped = group_by_feed(rows)
        self.assertEqual(sorted(grouped), [1, 2])
        self.assertEqual(len(grouped[1]), 2)

    def test_curated_pages_show_intro_and_only_selected_items(self) -> None:
        rows = [make_row(0), make_row(1), make_row(2)]
        curation = Curation(
            intro="Top picks.",
            items=[
                CuratedItem(1, "AI one.", "critical"),
                CuratedItem(3, "AI three.", "normal"),
            ],
        )
        pages = build_curated_pages(curation, rows, 320)
        text = pages[0]

        self.assertIn("Daily security digest", text)
        self.assertIn("2 selected from 3", text)
        self.assertIn("<i>Top picks.</i>", text)
        self.assertIn("AI one.", text)
        self.assertIn("AI three.", text)
        self.assertIn("Feb 21, 2026 \u00b7 Example Feed", text)
        self.assertIn("Article 0", text)
        self.assertNotIn("Article 1", text)
        self.assertIn("Article 2", text)

    def test_critical_items_are_marked(self) -> None:
        curation = Curation(
            intro="", items=[CuratedItem(1, "AI one.", "critical")]
        )
        text = build_curated_pages(curation, [make_row(0)], 320)[0]
        self.assertIn("1. \U0001f534 <b>", text)

    def test_cve_items_are_labelled(self) -> None:
        curation = Curation(
            intro="", items=[CuratedItem(1, "AI one.", "high", "cve")]
        )
        text = build_curated_pages(curation, [make_row(0)], 320)[0]
        self.assertIn("Example Feed \u00b7 CVE", text)
        self.assertNotIn("\u00b7 News", text)

    def test_ai_title_replaces_placeholder(self) -> None:
        curation = Curation(
            intro="",
            items=[CuratedItem(1, "AI one.", "normal", "news", "AI headline")],
        )
        text = build_curated_pages(curation, [make_row(0, title="{")], 320)[0]
        self.assertIn("AI headline", text)
        self.assertNotIn("1. <b>{", text)

    def test_split_messages_overview_then_one_per_item(self) -> None:
        curation = Curation(
            intro="A longer overview paragraph.",
            items=[
                CuratedItem(1, "First summary.", "critical"),
                CuratedItem(3, "Third summary.", "normal"),
            ],
        )
        rows = [make_row(0), make_row(1), make_row(2)]
        messages = build_curated_messages(curation, rows, 320)

        self.assertEqual(len(messages), 3)
        self.assertTrue(messages[0].startswith("🛡️ <b>Daily security digest</b>"))
        self.assertIn("2 selected from 3", messages[0])
        self.assertIn("<i>A longer overview paragraph.</i>", messages[0])
        self.assertIn("1. ", messages[1])
        self.assertIn("Article 0", messages[1])
        self.assertIn("2. ", messages[2])
        self.assertIn("Article 2", messages[2])
        self.assertNotIn("Daily security digest", messages[1])


class DatabaseTests(TempDatabaseTestCase):
    def test_pending_queue_and_mark_notified(self) -> None:
        feed_id = self.add_feed()
        self.queue_article(feed_id, 0)
        self.queue_article(feed_id, 1)
        self.assertEqual(self.db.count_pending(), 2)

        rows = self.db.get_pending_articles()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["feed_title"], "Example Feed")

        self.db.mark_notified([int(r["id"]) for r in rows])
        self.assertEqual(self.db.count_pending(), 0)

    def test_duplicate_article_is_rejected(self) -> None:
        feed_id = self.add_feed()
        self.queue_article(feed_id, 0)
        self.assertFalse(
            self.db.save_article(
                feed_id, "article-0", "t", "https://example.com/0", "s", "d"
            )
        )

    def test_meta_roundtrip(self) -> None:
        self.assertIsNone(self.db.get_meta("missing"))
        self.db.set_meta("last_digest_date", "2026-02-21")
        self.db.set_meta("last_digest_date", "2026-02-22")
        self.assertEqual(self.db.get_meta("last_digest_date"), "2026-02-22")

    def test_digest_chat_resolution(self) -> None:
        from main import _resolve_digest_chat

        self.assertEqual(_resolve_digest_chat(self.db, 42), 42)
        self.db.set_meta("digest_chat_id", "-1001234567890")
        self.assertEqual(_resolve_digest_chat(self.db, 42), -1001234567890)
        self.db.set_meta("digest_chat_id", "")
        self.assertEqual(_resolve_digest_chat(self.db, 42), 42)
        self.db.set_meta("digest_chat_id", "not-a-number")
        self.assertEqual(_resolve_digest_chat(self.db, 42), 42)

    def test_feed_profile_roundtrip(self) -> None:
        feed_id = self.add_feed()
        self.assertTrue(
            self.db.set_feed_profile(feed_id, category="news", prompt="skip ads")
        )
        feed = self.db.get_feed(feed_id)
        assert feed is not None
        self.assertEqual(feed["category"], "news")
        self.assertEqual(feed["prompt"], "skip ads")

        self.db.set_feed_profile(feed_id, prompt="only CVEs")
        feed = self.db.get_feed(feed_id)
        assert feed is not None
        self.assertEqual(feed["category"], "news")
        self.assertEqual(feed["prompt"], "only CVEs")

    def test_legacy_schema_is_migrated_and_backfilled(self) -> None:
        legacy = str(Path(self._tmp.name) / "legacy.db")
        conn = sqlite3.connect(legacy)
        conn.executescript(
            """
            CREATE TABLE feeds (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                url TEXT UNIQUE NOT NULL,
                title TEXT,
                added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                active BOOLEAN DEFAULT 1
            );
            CREATE TABLE articles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                feed_id INTEGER NOT NULL,
                article_id TEXT NOT NULL,
                processed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(feed_id, article_id)
            );
            INSERT INTO feeds (url, title) VALUES ('https://example.com/feed', 'Old');
            INSERT INTO articles (feed_id, article_id) VALUES (1, 'old-1');
            """
        )
        conn.commit()
        conn.close()

        db = Database(legacy)
        self.assertEqual(db.count_pending(), 0)
        rows = db.list_feeds()
        self.assertEqual(len(rows), 1)
        # New rows still work after the ALTER TABLE migration.
        db.save_article(1, "new-1", "t", "https://example.com/1", "s", "d")
        self.assertEqual(db.count_pending(), 1)


class SchedulerTests(TempDatabaseTestCase):
    def make_scheduler(self, sent: list[str], fail: bool = False) -> DigestScheduler:
        async def send(text: str) -> None:
            if fail:
                raise RuntimeError("telegram down")
            sent.append(text)

        return DigestScheduler(
            db=self.db,
            send=send,
            timezone=TZ,
            digest_time=dtime(8, 0),
            summary_chars=220,
        )

    def test_send_digest_groups_by_feed_and_marks_notified(self) -> None:
        first = self.add_feed("Feed One")
        second = self.db.add_feed("https://example.com/two", "Feed Two")
        assert second is not None
        self.queue_article(first, 0)
        self.queue_article(first, 1)
        self.queue_article(second, 2)

        sent: list[str] = []
        scheduler = self.make_scheduler(sent)
        feeds_sent, articles_sent = asyncio.run(scheduler.send_digest())

        self.assertEqual((feeds_sent, articles_sent), (2, 3))
        self.assertEqual(len(sent), 2)
        self.assertEqual(self.db.count_pending(), 0)
        self.assertEqual(
            self.db.get_meta("last_digest_date"),
            datetime.now(TZ).date().isoformat(),
        )

    def test_failed_send_keeps_articles_pending(self) -> None:
        feed_id = self.add_feed()
        self.queue_article(feed_id, 0)

        scheduler = self.make_scheduler([], fail=True)
        feeds_sent, articles_sent = asyncio.run(scheduler.send_digest())

        self.assertEqual((feeds_sent, articles_sent), (0, 0))
        self.assertEqual(self.db.count_pending(), 1)

    def test_catch_up_does_nothing_on_first_run(self) -> None:
        feed_id = self.add_feed()
        self.queue_article(feed_id, 0)

        sent: list[str] = []
        scheduler = self.make_scheduler(sent)
        asyncio.run(scheduler.catch_up_if_due())

        self.assertEqual(sent, [])
        self.assertEqual(self.db.count_pending(), 1)

    def test_catch_up_sends_missed_digest(self) -> None:
        feed_id = self.add_feed()
        self.queue_article(feed_id, 0)
        yesterday = (datetime.now(TZ).date() - timedelta(days=1)).isoformat()
        self.db.set_meta("last_digest_date", yesterday)

        sent: list[str] = []
        scheduler = DigestScheduler(
            db=self.db,
            send=lambda text: _collect(sent, text),
            timezone=TZ,
            digest_time=dtime(0, 0),
            summary_chars=220,
        )
        asyncio.run(scheduler.catch_up_if_due())

        self.assertEqual(len(sent), 1)
        self.assertEqual(self.db.count_pending(), 0)

    def test_next_run_is_in_the_future(self) -> None:
        scheduler = self.make_scheduler([])
        now = datetime.now(TZ)
        target = scheduler._next_occurrence(now)
        self.assertGreater(target, now)
        self.assertLessEqual(target - now, timedelta(days=1))

    def test_run_digest_fetches_before_sending(self) -> None:
        feed_id = self.add_feed()
        sent: list[str] = []

        async def collect() -> int:
            self.queue_article(feed_id, 0)
            return 1

        scheduler = DigestScheduler(
            db=self.db,
            send=lambda text: _collect(sent, text),
            timezone=TZ,
            digest_time=dtime(7, 0),
            summary_chars=220,
            collect=collect,
        )
        fetched, feeds_sent, articles_sent = asyncio.run(scheduler.run_digest())

        self.assertEqual((fetched, feeds_sent, articles_sent), (1, 1, 1))
        self.assertIn("Article 0", sent[0])
        self.assertEqual(self.db.count_pending(), 0)

    def test_run_digest_still_sends_when_fetch_fails(self) -> None:
        feed_id = self.add_feed()
        self.queue_article(feed_id, 0)
        sent: list[str] = []

        async def collect() -> int:
            raise RuntimeError("network down")

        scheduler = DigestScheduler(
            db=self.db,
            send=lambda text: _collect(sent, text),
            timezone=TZ,
            digest_time=dtime(7, 0),
            summary_chars=220,
            collect=collect,
        )
        fetched, _, articles_sent = asyncio.run(scheduler.run_digest())

        self.assertEqual((fetched, articles_sent), (0, 1))
        self.assertEqual(len(sent), 1)

    def test_curation_drops_items_but_marks_them_seen(self) -> None:
        feed_id = self.add_feed()
        self.queue_article(feed_id, 0)
        self.queue_article(feed_id, 1)
        self.db.set_feed_profile(feed_id, category="vulnerability")
        sent: list[str] = []

        async def curate(rows):
            self.assertEqual(rows[0]["feed_category"], "vulnerability")
            return Curation(
                intro="One pick.", items=[CuratedItem(2, "AI summary two.")]
            )

        scheduler = DigestScheduler(
            db=self.db,
            send=lambda text: _collect(sent, text),
            timezone=TZ,
            digest_time=dtime(7, 0),
            summary_chars=320,
            curate=curate,
        )
        sources, articles_sent = asyncio.run(scheduler.send_digest())

        self.assertEqual((sources, articles_sent), (1, 1))
        self.assertEqual(len(sent), 2)  # overview + one item
        self.assertIn("1 selected from 2", sent[0])
        self.assertIn("AI summary two.", sent[1])
        self.assertIn("Article 1", sent[1])
        self.assertNotIn("Article 0", sent[1])
        self.assertEqual(self.db.count_pending(), 0)

    def test_curation_failure_falls_back_to_plain_digest(self) -> None:
        feed_id = self.add_feed()
        self.queue_article(feed_id, 0)
        sent: list[str] = []

        async def curate(rows):
            raise RuntimeError("api down")

        scheduler = DigestScheduler(
            db=self.db,
            send=lambda text: _collect(sent, text),
            timezone=TZ,
            digest_time=dtime(7, 0),
            summary_chars=320,
            curate=curate,
        )
        sources, articles_sent = asyncio.run(scheduler.send_digest())

        self.assertEqual((sources, articles_sent), (1, 1))
        self.assertIn("Article 0", sent[0])

    def test_curation_keeping_nothing_sends_nothing(self) -> None:
        feed_id = self.add_feed()
        self.queue_article(feed_id, 0)
        sent: list[str] = []

        async def curate(rows):
            return Curation(intro="", items=[])

        scheduler = DigestScheduler(
            db=self.db,
            send=lambda text: _collect(sent, text),
            timezone=TZ,
            digest_time=dtime(7, 0),
            summary_chars=320,
            curate=curate,
        )
        sources, articles_sent = asyncio.run(scheduler.send_digest())

        self.assertEqual((sources, articles_sent), (0, 0))
        self.assertEqual(sent, [])
        self.assertEqual(self.db.count_pending(), 0)


async def _collect(sent: list[str], text: str) -> None:
    sent.append(text)


class MonitorTests(TempDatabaseTestCase):
    def _fake_feed(self, count: int):
        import feedparser

        entries = [
            feedparser.FeedParserDict(
                id=f"entry-{i}",
                title=f"Entry {i}",
                link=f"https://example.com/{i}",
                summary="Body text.",
                published="Feb 21, 2026",
            )
            for i in range(count)
        ]
        return feedparser.FeedParserDict(
            feed=feedparser.FeedParserDict(title="Fake Feed"),
            entries=entries,
        )

    def _poll_with(self, fake, first_run_max_items: int) -> int:
        import rss_monitor as rss_module

        original = rss_module.parse_feed
        rss_module.parse_feed = lambda url: fake
        try:
            collector = rss_module.FeedCollector(
                self.db, first_run_max_items=first_run_max_items
            )
            return asyncio.run(collector.collect())
        finally:
            rss_module.parse_feed = original

    def test_first_poll_caps_backlog(self) -> None:
        feed_id = self.add_feed("Fake Feed")
        queued = self._poll_with(self._fake_feed(25), first_run_max_items=10)

        self.assertEqual(queued, 10)
        self.assertEqual(self.db.count_pending(), 10)
        self.assertEqual(self.db.count_articles(feed_id), 25)

        # A second poll must not re-queue anything.
        self.assertEqual(self._poll_with(self._fake_feed(25), 10), 0)
        self.assertEqual(self.db.count_pending(), 10)

    def test_first_poll_without_cap_queues_everything(self) -> None:
        self.add_feed("Fake Feed")
        queued = self._poll_with(self._fake_feed(25), first_run_max_items=0)
        self.assertEqual(queued, 25)


class ChannelCollectTests(TempDatabaseTestCase):
    def _posts(self, count: int, channel: str = "testchan") -> list[ChannelPost]:
        return [
            ChannelPost(
                post_id=f"{channel}/{i}",
                link=f"https://t.me/{channel}/{i}",
                title=f"Post {i}",
                summary=f"Body of post {i}.",
                published="Dec 02, 2026",
            )
            for i in range(1, count + 1)
        ]

    def _collect_with(self, posts, **kwargs) -> int:
        import rss_monitor as rss_module

        original = rss_module.fetch_channel
        rss_module.fetch_channel = lambda username, timeout=30: ("Test", posts)
        try:
            collector = rss_module.FeedCollector(self.db, **kwargs)
            return asyncio.run(collector.collect())
        finally:
            rss_module.fetch_channel = original

    def add_channel(self, interval: int = 120) -> int:
        feed_id = self.db.add_feed(
            "https://t.me/testchan",
            "Test",
            kind="telegram",
            interval_minutes=interval,
        )
        assert feed_id is not None
        return feed_id

    def test_posts_are_queued_and_first_run_capped(self) -> None:
        feed_id = self.add_channel()
        queued = self._collect_with(self._posts(25), first_run_max_items=10)

        self.assertEqual(queued, 10)
        self.assertEqual(self.db.count_pending(), 10)
        self.assertEqual(self.db.count_articles(feed_id), 25)

        self.assertEqual(self._collect_with(self._posts(25), first_run_max_items=10), 0)

    def test_due_only_skips_recently_fetched_channel(self) -> None:
        self.add_channel()
        import rss_monitor as rss_module

        original = rss_module.fetch_channel
        called = {"n": 0}

        def fake(username, timeout=30):
            called["n"] += 1
            return "Test", self._posts(3)

        rss_module.fetch_channel = fake
        try:
            collector = rss_module.FeedCollector(self.db)
            first = asyncio.run(collector.collect(due_only=True))
            second = asyncio.run(collector.collect(due_only=True))
        finally:
            rss_module.fetch_channel = original

        self.assertEqual(first, 3)
        self.assertEqual(second, 0)
        self.assertEqual(called["n"], 1)

    def test_due_only_ignores_rss_sources(self) -> None:
        self.add_feed("https://example.com/feed")
        import rss_monitor as rss_module

        original = rss_module.parse_feed
        rss_module.parse_feed = lambda url: (_ for _ in ()).throw(
            AssertionError("RSS feed must not be fetched by due_only")
        )
        try:
            collector = rss_module.FeedCollector(self.db)
            self.assertEqual(asyncio.run(collector.collect(due_only=True)), 0)
        finally:
            rss_module.parse_feed = original

    def test_channel_with_no_visible_posts_marks_fetch_time(self) -> None:
        feed_id = self.add_channel()
        self.assertEqual(self._collect_with([]), 0)
        feed = self.db.get_feed(feed_id)
        assert feed is not None
        self.assertIsNotNone(feed["last_fetch_at"])

    def test_user_session_channel_uses_cursor(self) -> None:
        import rss_monitor as rss_module

        feed_id = self.db.add_feed(
            "https://t.me/privatechan", "Private", kind="telegram_user"
        )
        assert feed_id is not None
        seen: dict = {}

        class FakeSession:
            async def fetch_posts(self, url, min_id=0):
                seen["min_id"] = min_id
                posts = [
                    ChannelPost(
                        f"privatechan/{i}",
                        f"https://t.me/privatechan/{i}",
                        f"Post {i}",
                        f"Body {i}",
                        "Dec 02, 2026",
                    )
                    for i in (101, 102)
                ]
                return "Private", posts, 102

        collector = rss_module.FeedCollector(
            self.db,
            first_run_max_items=10,
            user_session=FakeSession(),  # type: ignore[arg-type]
        )
        queued = asyncio.run(collector.collect())

        self.assertEqual(queued, 2)
        self.assertEqual(seen["min_id"], 0)
        feed = self.db.get_feed(feed_id)
        assert feed is not None
        self.assertEqual(feed["last_message_id"], 102)

        # The next run resumes from the stored cursor.
        self.assertEqual(asyncio.run(collector.collect()), 0)
        self.assertEqual(seen["min_id"], 102)

    def test_user_channel_without_session_is_skipped(self) -> None:
        import rss_monitor as rss_module

        self.db.add_feed("https://t.me/x", "X", kind="telegram_user")
        collector = rss_module.FeedCollector(self.db)
        self.assertEqual(asyncio.run(collector.collect()), 0)


class LinkPreviewTests(unittest.TestCase):
    def test_send_disables_link_previews(self) -> None:
        captured: dict = {}

        class FakeBot:
            async def send_message(self, **kwargs):
                captured.update(kwargs)

        class FakeApplication:
            bot = FakeBot()

        asyncio.run(
            send_digest_message(FakeApplication(), 42, "<b>hi</b>")  # type: ignore[arg-type]
        )

        self.assertEqual(captured["chat_id"], 42)
        self.assertTrue(captured["link_preview_options"].is_disabled)
        self.assertNotIn("disable_web_page_preview", captured)


if __name__ == "__main__":
    unittest.main()
