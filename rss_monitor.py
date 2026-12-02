"""RSS feed polling: collects new articles into the pending digest queue."""

from __future__ import annotations

import asyncio
import html
import logging
import re
import time
from typing import Optional

import feedparser

from database import Database

logger = logging.getLogger(__name__)

# Summaries are truncated again at render time; this is just a storage cap so a
# feed that embeds whole articles cannot bloat the database.
SUMMARY_STORE_LIMIT = 1000
MAX_LINK_LENGTH = 2000

_TAG_RE = re.compile(r"<[^>]+>")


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
    """Return a short human-readable date such as ``Dec 02, 2026``.

    Falls back to the raw published string, then to an empty string.
    """
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if isinstance(parsed, time.struct_time):
        return time.strftime("%b %d, %Y", parsed)
    return str(entry.get("published") or entry.get("updated") or "")


def clean_text(raw: str, limit: int = SUMMARY_STORE_LIMIT) -> str:
    """Strip HTML markup and collapse whitespace, capped at ``limit`` chars.

    Args:
        raw: Raw summary/description/content string from the feed.
        limit: Maximum number of characters to keep.

    Returns:
        Plain text safe to escape and send to Telegram.
    """
    if not raw:
        return ""
    text = _TAG_RE.sub(" ", raw)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0]
    return text


def _entry_summary(entry: feedparser.FeedParserDict) -> str:
    """Return the entry summary as plain text, preferring `summary`."""
    raw = str(entry.get("summary") or "")
    if not raw:
        content = entry.get("content") or []
        if content:
            raw = str(content[0].get("value") or "")
    if not raw:
        raw = str(entry.get("description") or "")
    return clean_text(raw)


def _entry_link(entry: feedparser.FeedParserDict) -> str:
    """Return a usable http(s) article URL, or an empty string."""
    link = str(entry.get("link") or "").strip()
    if not link.startswith(("http://", "https://")):
        return ""
    if len(link) > MAX_LINK_LENGTH:
        logger.warning("Dropping oversized article link (%d chars)", len(link))
        return ""
    return link


class RSSMonitor:
    """Polls all active feeds and queues new articles for the daily digest."""

    def __init__(
        self,
        db: Database,
        interval_minutes: int,
        first_run_max_items: int = 10,
    ) -> None:
        """Initialize the monitor.

        Args:
            db: Database wrapper used to track feeds and articles.
            interval_minutes: How often to poll all feeds, in minutes.
            first_run_max_items: On a feed's first poll, queue at most this many
                of its newest items so a new subscription does not flood the
                next digest with the whole backlog. 0 queues everything.
        """
        self.db = db
        self.interval_seconds = max(60, interval_minutes * 60)
        self.first_run_max_items = max(0, first_run_max_items)

    async def run_forever(self, first_poll: bool = True) -> None:
        """Continuously poll feeds at the configured interval.

        Args:
            first_poll: Whether to poll immediately before the first sleep.
        """
        logger.info("RSS monitor starting (interval=%ds)", self.interval_seconds)
        while True:
            if first_poll:
                try:
                    await self.poll_once()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("Unexpected error in poll cycle")
                first_poll = False
            await asyncio.sleep(self.interval_seconds)

    async def poll_once(self) -> int:
        """Poll every active feed exactly once.

        Returns:
            Number of newly collected articles across all feeds.
        """
        feeds = self.db.list_feeds(active_only=True)
        logger.info("Polling %d feed(s)", len(feeds))
        collected = 0
        for feed in feeds:
            try:
                collected += await self._poll_feed(
                    feed["id"], feed["url"], feed["title"]
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "Unexpected error polling feed %d (%s)",
                    feed["id"],
                    feed["url"],
                )
        if collected:
            logger.info("Collected %d new article(s)", collected)
        return collected

    async def _poll_feed(
        self, feed_id: int, url: str, stored_title: Optional[str]
    ) -> int:
        """Poll a single feed and queue new articles.

        Returns:
            Number of new articles stored for this feed.
        """
        parsed = await asyncio.to_thread(parse_feed, url)
        if parsed is None:
            return 0

        feed_title = get_feed_title(parsed, stored_title or url)
        first_run = self.db.count_articles(feed_id) == 0
        cap = self.first_run_max_items
        collected = 0
        skipped = 0

        for entry in parsed.entries:
            article_id = _entry_id(entry)
            if not article_id:
                logger.debug("Skipping entry without id in feed %s", url)
                continue

            if self.db.is_article_processed(feed_id, article_id):
                continue

            title = clean_text(str(entry.get("title") or "(no title)"), 300)
            row_id = self.db.save_article(
                feed_id=feed_id,
                article_id=article_id,
                title=title,
                link=_entry_link(entry),
                summary=_entry_summary(entry),
                published=_entry_published(entry),
            )
            if row_id is None:
                continue

            if first_run and cap and collected >= cap:
                # Baseline the rest of the backlog: recorded so it is never
                # re-collected, but not sent in the first digest.
                self.db.mark_notified([row_id])
                skipped += 1
                continue

            collected += 1

        if skipped:
            logger.info(
                "Feed %s: first poll, queued newest %d of %d item(s)",
                feed_title,
                collected,
                collected + skipped,
            )
        elif collected:
            logger.info(
                "Feed %s: %d new article(s) queued", feed_title, collected
            )
        return collected
