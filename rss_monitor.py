"""RSS feed fetching: collects new articles for the daily digest."""

from __future__ import annotations

import asyncio
import html
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

import feedparser

from database import Database
from telegram_source import channel_username, fetch_channel
from telegram_user import UserSession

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


class FeedCollector:
    """Fetches every active feed once and queues new articles for the digest."""

    def __init__(
        self,
        db: Database,
        first_run_max_items: int = 10,
        user_session: Optional[UserSession] = None,
    ) -> None:
        """Initialize the collector.

        Args:
            db: Database wrapper used to track feeds and articles.
            first_run_max_items: On a source's first fetch, queue at most this
                many of its newest items so a new subscription does not flood
                the next digest with the whole backlog. 0 queues everything.
            user_session: Optional MTProto session used for channel sources that
                need full history instead of the public 20-post preview.
        """
        self.db = db
        self.first_run_max_items = max(0, first_run_max_items)
        self.user_session = user_session

    async def collect(self, due_only: bool = False) -> int:
        """Fetch sources and queue new articles.

        Args:
            due_only: When True, only sources whose own interval has elapsed are
                fetched (used by the background channel poller). RSS feeds have
                no interval, so they are skipped in that mode.

        Returns:
            Number of newly queued articles across all fetched sources.
        """
        feeds = self.db.list_feeds(active_only=True)
        selected = [feed for feed in feeds if not due_only or self._is_due(feed)]
        if not selected:
            return 0
        logger.info(
            "Fetching %d of %d source(s)%s",
            len(selected),
            len(feeds),
            " (due only)" if due_only else "",
        )

        collected = 0
        for feed in selected:
            kind = feed["kind"] or "rss"
            try:
                if kind == "telegram_user":
                    collected += await self._collect_user_channel(feed)
                elif kind == "telegram":
                    collected += await self._collect_channel(feed)
                else:
                    collected += await self._collect_feed(
                        feed["id"], feed["url"], feed["title"]
                    )
            except Exception:
                logger.exception(
                    "Unexpected error fetching source %d (%s)",
                    feed["id"],
                    feed["url"],
                )
        logger.info("Fetched %d new article(s)", collected)
        return collected

    @staticmethod
    def _is_due(feed) -> bool:
        """Return whether an interval-based source is due for a fetch."""
        interval = feed["interval_minutes"]
        if not interval:
            return False
        last = feed["last_fetch_at"]
        if not last:
            return True
        try:
            last_dt = datetime.fromisoformat(str(last))
        except ValueError:
            return True
        if last_dt.tzinfo is None:
            last_dt = last_dt.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) - last_dt >= timedelta(
            minutes=int(interval)
        )

    def _queue_posts(self, feed_id: int, posts) -> tuple[int, int]:
        """Save channel posts into the digest queue.

        Args:
            feed_id: Owning source id.
            posts: ChannelPost objects in chronological order.

        Returns:
            Tuple of (queued, skipped because of the first-run cap).
        """
        first_run = self.db.count_articles(feed_id) == 0
        cap = self.first_run_max_items
        cutoff = len(posts) - cap if first_run and cap else 0
        collected = 0
        skipped = 0

        for index, post in enumerate(posts):
            if self.db.is_article_processed(feed_id, post.post_id):
                continue
            row_id = self.db.save_article(
                feed_id=feed_id,
                article_id=post.post_id,
                title=post.title,
                link=post.link,
                summary=post.summary,
                published=post.published,
            )
            if row_id is None:
                continue
            if index < cutoff:
                self.db.mark_notified([row_id])
                skipped += 1
                continue
            collected += 1
        return collected, skipped

    @staticmethod
    def _log_channel_result(label: str, collected: int, skipped: int) -> None:
        if skipped:
            logger.info(
                "Channel %s: first fetch, queued newest %d of %d post(s)",
                label,
                collected,
                collected + skipped,
            )
        elif collected:
            logger.info("Channel %s: %d new post(s) queued", label, collected)

    async def _collect_channel(self, feed) -> int:
        """Fetch a public channel preview and queue its new posts."""
        feed_id = int(feed["id"])
        username = channel_username(feed["url"])
        title, posts = await asyncio.to_thread(fetch_channel, username)
        self.db.mark_feed_fetched(feed_id)

        if not posts:
            return 0

        collected, skipped = self._queue_posts(feed_id, posts)
        self._log_channel_result(title or f"@{username}", collected, skipped)
        return collected

    async def _collect_user_channel(self, feed) -> int:
        """Fetch a channel through the user session using a message cursor."""
        if self.user_session is None:
            logger.error(
                "Source %s needs a Telegram user session; none is configured",
                feed["url"],
            )
            return 0

        feed_id = int(feed["id"])
        cursor = int(feed["last_message_id"] or 0)
        title, posts, max_id = await self.user_session.fetch_posts(
            feed["url"], min_id=cursor
        )
        self.db.mark_feed_fetched(feed_id)
        if max_id > cursor:
            self.db.set_feed_cursor(feed_id, max_id)

        if not posts:
            return 0

        collected, skipped = self._queue_posts(feed_id, posts)
        self._log_channel_result(title, collected, skipped)
        return collected

    async def _collect_feed(
        self, feed_id: int, url: str, stored_title: Optional[str]
    ) -> int:
        """Fetch a single feed and queue its new articles.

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
                "Feed %s: first fetch, queued newest %d of %d item(s)",
                feed_title,
                collected,
                collected + skipped,
            )
        elif collected:
            logger.info(
                "Feed %s: %d new article(s) queued", feed_title, collected
            )
        return collected
