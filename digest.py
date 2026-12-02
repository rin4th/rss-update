"""Daily digest rendering and scheduling."""

from __future__ import annotations

import asyncio
import html
import logging
from datetime import date, datetime, time as dtime, timedelta
from typing import Awaitable, Callable, Optional, Sequence
from zoneinfo import ZoneInfo

from database import Database
from curator import Curation

logger = logging.getLogger(__name__)

# Telegram rejects messages longer than 4096 characters after entity parsing.
# Stay well below that so HTML entities and the "cont." header never overflow.
MESSAGE_LIMIT = 3800
DEFAULT_SUMMARY_CHARS = 320
MAX_TITLE_CHARS = 200

LAST_DIGEST_KEY = "last_digest_date"

SendCallback = Callable[[str], Awaitable[None]]
CollectCallback = Callable[[], Awaitable[int]]
CurateCallback = Callable[
    [str, str, str, Sequence], Awaitable[Optional[Curation]]
]


def _shorten(text: str, limit: int) -> str:
    """Collapse whitespace and cut ``text`` to ``limit`` chars at a word break."""
    text = " ".join(str(text or "").split())
    if len(text) <= limit:
        return text
    cut = text[:limit]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:.-") + "\u2026"


def _format_item(
    index: int,
    row,
    summary_chars: int = DEFAULT_SUMMARY_CHARS,
    summary_override: Optional[str] = None,
) -> str:
    """Render one digest entry: numbered title link, date, short summary."""
    title = _shorten(row["title"] or "(no title)", MAX_TITLE_CHARS)
    link = (row["link"] or "").strip()
    published = _shorten(row["published"] or "", 40)
    summary = _shorten(
        row["summary"] if summary_override is None else summary_override,
        summary_chars,
    )

    title_html = html.escape(title, quote=False)
    if link.startswith(("http://", "https://")):
        heading = (
            f'{index}. <b><a href="{html.escape(link, quote=True)}">'
            f"{title_html}</a></b>"
        )
    else:
        heading = f"{index}. <b>{title_html}</b>"

    lines = [heading]
    if published:
        lines.append(html.escape(published, quote=False))
    if summary:
        lines.append(html.escape(summary, quote=False))
    return "\n".join(lines)


def _paginate(header: str, blocks: Sequence[str], limit: int) -> list[str]:
    """Pack rendered entry blocks into Telegram-sized pages.

    The first page carries the digest header; later pages get a "(cont. i/n)"
    marker instead, so a long digest reads as a sequence.
    """
    pages: list[str] = []
    current = header

    for block in blocks:
        candidate = f"{current}\n\n{block}"
        if len(candidate) <= limit:
            current = candidate
            continue

        if current != header:
            pages.append(current)
            current = block
            continue

        # A single block larger than the limit: hard-split it.
        for start in range(0, len(block), limit):
            pages.append(block[start : start + limit])
        current = header

    if current != header or not pages:
        pages.append(current)

    total = len(pages)
    if total > 1:
        pages = [
            page if i == 0 else f"<b>(cont. {i + 1}/{total})</b>\n\n{page}"
            for i, page in enumerate(pages)
        ]
    return pages


def build_digest_pages(
    feed_title: str,
    rows: Sequence,
    summary_chars: int = DEFAULT_SUMMARY_CHARS,
    message_limit: int = MESSAGE_LIMIT,
) -> list[str]:
    """Render a feed's pending articles as one or more Telegram messages.

    Args:
        feed_title: Title of the feed, shown in the header.
        rows: Pending article rows from the database.
        summary_chars: Maximum characters of summary text per entry.
        message_limit: Maximum characters per Telegram message.

    Returns:
        List of HTML-formatted messages ready to send, in order.
    """
    header = (
        f"\U0001f514 <b>RSS Update: {html.escape(feed_title, quote=False)}</b>\n"
        f"New items: {len(rows)}"
    )
    blocks = [_format_item(i, row, summary_chars) for i, row in enumerate(rows, 1)]
    return _paginate(header, blocks, message_limit)


def build_curated_pages(
    feed_title: str,
    category: str,
    curation: Curation,
    rows: Sequence,
    summary_chars: int = DEFAULT_SUMMARY_CHARS,
    message_limit: int = MESSAGE_LIMIT,
) -> list[str]:
    """Render a curated feed digest: intro line plus the model-selected items.

    Args:
        feed_title: Title of the feed.
        category: Category label for the header, may be empty.
        curation: Items selected by the model, indexed from the input order.
        rows: Pending article rows, in the order sent to the model.
        summary_chars: Maximum characters of the AI summary per entry.
        message_limit: Maximum characters per Telegram message.

    Returns:
        List of HTML-formatted messages ready to send, in order.
    """
    selected = {item.index: item for item in curation.items}
    blocks: list[str] = []
    for position, row in enumerate(rows, 1):
        item = selected.get(position)
        if item is None:
            continue
        blocks.append(
            _format_item(
                len(blocks) + 1,
                row,
                summary_chars,
                summary_override=item.summary,
            )
        )

    header_lines = [
        f"\U0001f514 <b>RSS Update: {html.escape(feed_title, quote=False)}</b>"
    ]
    meta = [html.escape(category, quote=False)] if category else []
    meta.append(f"{len(blocks)} item(s)")
    header_lines.append(" \u00b7 ".join(meta))
    if curation.intro:
        header_lines.append(f"<i>{html.escape(curation.intro, quote=False)}</i>")

    return _paginate("\n".join(header_lines), blocks, message_limit)


def group_by_feed(rows: Sequence) -> dict[int, list]:
    """Group pending article rows by feed id, preserving query order."""
    grouped: dict[int, list] = {}
    for row in rows:
        grouped.setdefault(int(row["feed_id"]), []).append(row)
    return grouped


class DigestScheduler:
    """Sends one digest per feed at a fixed local time every day."""

    def __init__(
        self,
        db: Database,
        send: SendCallback,
        timezone: ZoneInfo,
        digest_time: dtime,
        summary_chars: int = DEFAULT_SUMMARY_CHARS,
        send_empty: bool = False,
        collect: Optional[CollectCallback] = None,
        curate: Optional[CurateCallback] = None,
    ) -> None:
        """Initialize the scheduler.

        Args:
            db: Database used to read pending articles and store state.
            send: Async callback that delivers one formatted message.
            timezone: Timezone used to interpret ``digest_time``.
            digest_time: Local wall-clock time to fetch sources and send.
            summary_chars: Maximum summary length per entry.
            send_empty: Whether to send a digest for feeds with no new items.
            collect: Async callback that fetches all sources into the queue.
            curate: Async callback that selects and summarizes items per feed.
        """
        self.db = db
        self.send = send
        self.tz = timezone
        self.digest_time = digest_time
        self.summary_chars = summary_chars
        self.send_empty = send_empty
        self.collect = collect
        self.curate = curate
        self.next_run: Optional[datetime] = None
        self._lock = asyncio.Lock()

    def _today(self) -> date:
        return datetime.now(self.tz).date()

    def _next_occurrence(self, now: datetime) -> datetime:
        target = now.replace(
            hour=self.digest_time.hour,
            minute=self.digest_time.minute,
            second=0,
            microsecond=0,
        )
        if target <= now:
            target += timedelta(days=1)
        return target

    async def run_forever(self) -> None:
        """Sleep until the daily digest time, send, and repeat."""
        while True:
            now = datetime.now(self.tz)
            target = self._next_occurrence(now)
            self.next_run = target
            logger.info(
                "Next digest scheduled for %s (%s)",
                target.strftime("%Y-%m-%d %H:%M"),
                self.tz.key,
            )
            await self._sleep_until(target)
            try:
                await self.run_digest()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Digest run failed; will retry tomorrow")

    async def _sleep_until(self, target: datetime) -> None:
        """Sleep in short slices so clock changes and suspends are handled."""
        while True:
            remaining = (target - datetime.now(self.tz)).total_seconds()
            if remaining <= 0:
                return
            await asyncio.sleep(min(remaining, 30.0))

    async def catch_up_if_due(self) -> None:
        """Send today's digest now if it is due and was missed.

        A missed run happens when the container was down at the scheduled time.
        On a fresh install (no recorded digest date) this does nothing, so the
        first digest still waits for its scheduled time.
        """
        last = self.db.get_meta(LAST_DIGEST_KEY)
        if not last:
            logger.info("No previous digest recorded; waiting for the schedule")
            return

        now = datetime.now(self.tz)
        today = now.date()
        if last >= today.isoformat():
            return

        scheduled = now.replace(
            hour=self.digest_time.hour,
            minute=self.digest_time.minute,
            second=0,
            microsecond=0,
        )
        if now >= scheduled:
            logger.warning(
                "Missed digest for %s (last sent %s); running now", today, last
            )
            await self.run_digest()

    async def run_digest(self, force: bool = False) -> tuple[int, int, int]:
        """Fetch every source, then send the digest from the queue.

        Args:
            force: Send even when nothing new arrived (used by /digest_now).

        Returns:
            Tuple of (articles fetched, feeds sent, articles sent).
        """
        fetched = 0
        if self.collect is not None:
            try:
                fetched = await self.collect()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Source fetch failed; sending queued items")

        feeds_sent, articles_sent = await self.send_digest(force=force)
        return (fetched, feeds_sent, articles_sent)

    async def send_digest(self, force: bool = False) -> tuple[int, int]:
        """Send every pending article grouped by feed.

        Args:
            force: Send even when there is nothing new (used by /digest_now).

        Returns:
            Tuple of (feeds sent, articles sent).
        """
        async with self._lock:
            rows = self.db.get_pending_articles()
            grouped = group_by_feed(rows)

            if not grouped:
                if force and self.send_empty:
                    await self.send("\U0001f514 <b>RSS Update</b>\n\nNo new items.")
                logger.info("Digest run: no pending articles")
                self.db.set_meta(LAST_DIGEST_KEY, self._today().isoformat())
                return (0, 0)

            feeds_sent = 0
            articles_sent = 0

            for feed_id, feed_rows in grouped.items():
                feed_title = feed_rows[0]["feed_title"] or f"Feed #{feed_id}"
                category = feed_rows[0]["feed_category"] or ""
                prompt = feed_rows[0]["feed_prompt"] or ""

                curation: Optional[Curation] = None
                if self.curate is not None:
                    try:
                        curation = await self.curate(
                            feed_title, category, prompt, feed_rows
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.exception(
                            "Curation failed for %s; using plain digest",
                            feed_title,
                        )

                if curation is not None and not curation.items:
                    logger.info("Curation kept nothing for %s", feed_title)
                    if self.send_empty:
                        note = (
                            f"\U0001f514 <b>RSS Update: "
                            f"{html.escape(feed_title, quote=False)}</b>\n\n"
                            "Nothing worth your time today."
                        )
                        try:
                            await self.send(note)
                        except Exception:
                            logger.exception("Failed to send empty note")
                    self.db.mark_notified(
                        [int(row["id"]) for row in feed_rows]
                    )
                    continue

                if curation is not None:
                    pages = build_curated_pages(
                        feed_title,
                        category,
                        curation,
                        feed_rows,
                        self.summary_chars,
                    )
                    rendered = len(curation.items)
                else:
                    pages = build_digest_pages(
                        feed_title, feed_rows, self.summary_chars
                    )
                    rendered = len(feed_rows)

                try:
                    for page in pages:
                        await self.send(page)
                except Exception:
                    logger.exception(
                        "Failed to send digest for feed %s; items stay queued",
                        feed_title,
                    )
                    continue

                self.db.mark_notified([int(row["id"]) for row in feed_rows])
                feeds_sent += 1
                articles_sent += rendered
                logger.info(
                    "Digest sent for %s: %d of %d item(s) in %d message(s)",
                    feed_title,
                    rendered,
                    len(feed_rows),
                    len(pages),
                )

            self.db.set_meta(LAST_DIGEST_KEY, self._today().isoformat())
            return (feeds_sent, articles_sent)
