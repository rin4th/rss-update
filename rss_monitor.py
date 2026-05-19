"""RSS feed polling and article processing."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional

import feedparser

from database import Database

logger = logging.getLogger(__name__)


@dataclass
class Article:
    """A single article extracted from an RSS feed."""

    feed_id: int
    feed_title: str
    article_id: str
    title: str
    link: str
    published: str


NotifyCallback = Callable[[Article], Awaitable[None]]


def parse_feed(url: str) -> Optional[feedparser.FeedParserDict]:
    """Fetch and parse an RSS feed, returning None on failure.

    Args:
        url: RSS feed URL.

    Returns:
        Parsed feed object, or None if parsing failed or no entries exist.
    """
    try:
        parsed = feedparser.parse(url)
    except Exception:
        logger.exception("Unexpected error parsing feed %s", url)
        return None

    if parsed.bozo and not parsed.entries:
        logger.warning(
            "Failed to parse feed %s: %s",
            url,
            getattr(parsed, "bozo_exception", "unknown error"),
        )
        return None

    return parsed


def get_feed_title(parsed: feedparser.FeedParserDict, fallback: str) -> str:
    """Extract a usable title from a parsed feed."""
    title = getattr(parsed.feed, "title", None)
    return title or fallback


def _entry_id(entry: feedparser.FeedParserDict) -> Optional[str]:
    """Return a stable identifier for an entry, preferring guid then link."""
    return entry.get("id") or entry.get("guid") or entry.get("link")


def _entry_published(entry: feedparser.FeedParserDict) -> str:
    """Return a human-readable published date, or empty string if missing."""
    return entry.get("published") or entry.get("updated") or ""


class RSSMonitor:
    """Polls all active feeds and dispatches new articles via a callback."""

    def __init__(
        self,
        db: Database,
        notify: NotifyCallback,
        interval_minutes: int,
    ) -> None:
        """Initialize the monitor.

        Args:
            db: Database wrapper used to track feeds and articles.
            notify: Async callback invoked once per new article.
            interval_minutes: How often to poll all feeds, in minutes.
        """
        self.db = db
        self.notify = notify
        self.interval_seconds = max(60, interval_minutes * 60)

    async def run_forever(self) -> None:
        """Continuously poll feeds at the configured interval."""
        logger.info(
            "RSS monitor starting (interval=%ds)", self.interval_seconds
        )
        while True:
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Unexpected error in poll cycle")
            await asyncio.sleep(self.interval_seconds)

    async def poll_once(self) -> None:
        """Poll every active feed exactly once."""
        feeds = self.db.list_feeds(active_only=True)
        logger.info("Polling %d feed(s)", len(feeds))
        for feed in feeds:
            await self._poll_feed(feed["id"], feed["url"], feed["title"])

    async def _poll_feed(
        self, feed_id: int, url: str, stored_title: Optional[str]
    ) -> None:
        """Poll a single feed and dispatch new articles."""
        parsed = await asyncio.to_thread(parse_feed, url)
        if parsed is None:
            return

        feed_title = get_feed_title(parsed, stored_title or url)

        for entry in parsed.entries:
            article_id = _entry_id(entry)
            if not article_id:
                logger.debug("Skipping entry without id in feed %s", url)
                continue

            if self.db.is_article_processed(feed_id, article_id):
                continue

            article = Article(
                feed_id=feed_id,
                feed_title=feed_title,
                article_id=article_id,
                title=entry.get("title", "(no title)"),
                link=entry.get("link", ""),
                published=_entry_published(entry),
            )

            try:
                await self.notify(article)
            except Exception:
                logger.exception(
                    "Failed to notify for article %s in feed %d",
                    article_id,
                    feed_id,
                )
                continue

            self.db.mark_article_processed(feed_id, article_id)
