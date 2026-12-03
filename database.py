"""SQLite database operations for the RSS Feed Monitor bot."""

import logging
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional, Sequence

logger = logging.getLogger(__name__)


SCHEMA_FEEDS = """
CREATE TABLE IF NOT EXISTS feeds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    url TEXT UNIQUE NOT NULL,
    title TEXT,
    category TEXT,
    prompt TEXT,
    kind TEXT DEFAULT 'rss',
    interval_minutes INTEGER,
    last_fetch_at TIMESTAMP,
    last_message_id INTEGER DEFAULT 0,
    added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    active BOOLEAN DEFAULT 1
);
"""

SCHEMA_ARTICLES = """
CREATE TABLE IF NOT EXISTS articles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    feed_id INTEGER NOT NULL,
    article_id TEXT NOT NULL,
    title TEXT,
    link TEXT,
    summary TEXT,
    published TEXT,
    notified INTEGER DEFAULT 0,
    notified_at TIMESTAMP,
    processed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (feed_id) REFERENCES feeds(id) ON DELETE CASCADE,
    UNIQUE(feed_id, article_id)
);
"""

SCHEMA_META = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""

INDEX_ARTICLES = """
CREATE INDEX IF NOT EXISTS idx_articles_feed_article
ON articles(feed_id, article_id);
"""

INDEX_PENDING = """
CREATE INDEX IF NOT EXISTS idx_articles_pending
ON articles(notified);
"""

# Columns added after the first release. Existing databases are migrated in
# place by _ensure_columns().
_ARTICLE_COLUMNS = (
    ("title", "TEXT"),
    ("link", "TEXT"),
    ("summary", "TEXT"),
    ("published", "TEXT"),
    ("notified", "INTEGER DEFAULT 0"),
    ("notified_at", "TIMESTAMP"),
)


class Database:
    """SQLite wrapper for managing feeds, articles and scheduler state."""

    def __init__(self, db_path: str) -> None:
        """Initialize the database and ensure the schema exists.

        Args:
            db_path: Filesystem path to the SQLite database file.
        """
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """Yield a SQLite connection with foreign keys enabled."""
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        """Create tables and indexes if they do not yet exist."""
        with self._connect() as conn:
            conn.execute(SCHEMA_FEEDS)
            conn.execute(SCHEMA_ARTICLES)
            conn.execute(SCHEMA_META)
            conn.execute(INDEX_ARTICLES)
            self._ensure_columns(conn)
            self._ensure_feed_columns(conn)
            conn.execute(INDEX_PENDING)
        logger.info("Database schema initialized at %s", self.db_path)

    @staticmethod
    def _ensure_columns(conn: sqlite3.Connection) -> None:
        """Add columns introduced after the first release.

        Rows that predate the digest feature were already delivered as
        individual messages, so they are marked as notified instead of being
        replayed in the first digest.
        """
        existing = {
            row["name"] for row in conn.execute("PRAGMA table_info(articles)")
        }
        added_notified = False
        for name, ddl in _ARTICLE_COLUMNS:
            if name in existing:
                continue
            conn.execute(f"ALTER TABLE articles ADD COLUMN {name} {ddl}")
            if name == "notified":
                added_notified = True
        if added_notified:
            conn.execute("UPDATE articles SET notified = 1")
            logger.info("Migrated articles table: legacy rows marked as notified")

    @staticmethod
    def _ensure_feed_columns(conn: sqlite3.Connection) -> None:
        """Add per-source curation columns introduced after the first release."""
        existing = {row["name"] for row in conn.execute("PRAGMA table_info(feeds)")}
        for name, ddl in (
            ("category", "TEXT"),
            ("prompt", "TEXT"),
            ("kind", "TEXT DEFAULT 'rss'"),
            ("interval_minutes", "INTEGER"),
            ("last_fetch_at", "TIMESTAMP"),
            ("last_message_id", "INTEGER DEFAULT 0"),
        ):
            if name not in existing:
                conn.execute(f"ALTER TABLE feeds ADD COLUMN {name} {ddl}")

    def add_feed(
        self,
        url: str,
        title: Optional[str],
        kind: str = "rss",
        interval_minutes: Optional[int] = None,
    ) -> Optional[int]:
        """Insert a new feed and return its id, or None if it already exists.

        Args:
            url: RSS feed URL, or channel URL for Telegram sources.
            title: Feed title parsed from the source.
            kind: ``rss`` or ``telegram``.
            interval_minutes: Background fetch cadence; None means the source is
                only fetched as part of a digest run.

        Returns:
            The new feed id, or None if the URL is already registered.
        """
        try:
            with self._connect() as conn:
                cursor = conn.execute(
                    """
                    INSERT INTO feeds (url, title, kind, interval_minutes)
                    VALUES (?, ?, ?, ?)
                    """,
                    (url, title, kind, interval_minutes),
                )
                return cursor.lastrowid
        except sqlite3.IntegrityError:
            logger.warning("Feed already exists: %s", url)
            return None

    def remove_feed(self, feed_id: int) -> bool:
        """Delete a feed and its articles by id.

        Args:
            feed_id: Database id of the feed to remove.

        Returns:
            True if a row was deleted, False otherwise.
        """
        with self._connect() as conn:
            cursor = conn.execute("DELETE FROM feeds WHERE id = ?", (feed_id,))
            return cursor.rowcount > 0

    def list_feeds(self, active_only: bool = True) -> list[sqlite3.Row]:
        """Return all feeds, optionally filtered to active ones.

        Args:
            active_only: Whether to exclude feeds where active=0.

        Returns:
            List of feed rows ordered by id.
        """
        query = (
            "SELECT id, url, title, category, prompt, kind, interval_minutes, "
            "last_fetch_at, last_message_id, added_at, active FROM feeds"
        )
        if active_only:
            query += " WHERE active = 1"
        query += " ORDER BY id"
        with self._connect() as conn:
            return conn.execute(query).fetchall()

    def get_feed(self, feed_id: int) -> Optional[sqlite3.Row]:
        """Fetch a single feed row by id."""
        with self._connect() as conn:
            return conn.execute(
                "SELECT id, url, title, category, prompt, kind, "
                "interval_minutes, last_fetch_at, last_message_id, added_at, "
                "active FROM feeds WHERE id = ?",
                (feed_id,),
            ).fetchone()

    def set_feed_cursor(self, feed_id: int, message_id: int) -> None:
        """Record the highest channel message id already collected."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE feeds SET last_message_id = ? WHERE id = ?",
                (int(message_id), feed_id),
            )

    def mark_feed_fetched(self, feed_id: int) -> None:
        """Record that a source was fetched, for interval-based scheduling."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE feeds SET last_fetch_at = CURRENT_TIMESTAMP WHERE id = ?",
                (feed_id,),
            )

    def set_feed_profile(
        self,
        feed_id: int,
        category: Optional[str] = None,
        prompt: Optional[str] = None,
    ) -> bool:
        """Update a feed's category and/or curation instruction.

        Args:
            feed_id: Feed to update.
            category: New category label, or None to leave unchanged.
            prompt: New per-source instruction, or None to leave unchanged.

        Returns:
            True if the feed exists and was updated.
        """
        fields: list[str] = []
        values: list[object] = []
        if category is not None:
            fields.append("category = ?")
            values.append(category)
        if prompt is not None:
            fields.append("prompt = ?")
            values.append(prompt)
        if not fields:
            return False
        values.append(feed_id)
        with self._connect() as conn:
            cursor = conn.execute(
                f"UPDATE feeds SET {', '.join(fields)} WHERE id = ?", values
            )
            return cursor.rowcount > 0

    def is_article_processed(self, feed_id: int, article_id: str) -> bool:
        """Return whether an article has already been recorded.

        Args:
            feed_id: Owning feed id.
            article_id: Article guid or link.
        """
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM articles WHERE feed_id = ? AND article_id = ?",
                (feed_id, article_id),
            ).fetchone()
            return row is not None

    def save_article(
        self,
        feed_id: int,
        article_id: str,
        title: str,
        link: str,
        summary: str,
        published: str,
    ) -> Optional[int]:
        """Store a newly collected article, pending inclusion in a digest.

        Args:
            feed_id: Owning feed id.
            article_id: Article guid or link.
            title: Article title.
            link: Article URL.
            summary: Plain-text summary, already stripped of markup.
            published: Human-readable publication date.

        Returns:
            The new row id, or None if the article was already present.
        """
        try:
            with self._connect() as conn:
                cursor = conn.execute(
                    """
                    INSERT INTO articles
                        (feed_id, article_id, title, link, summary, published)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (feed_id, article_id, title, link, summary, published),
                )
                row_id = cursor.lastrowid
                return int(row_id) if row_id is not None else None
        except sqlite3.IntegrityError:
            return None

    def get_pending_articles(self) -> list[sqlite3.Row]:
        """Return every article that has not been sent in a digest yet.

        Returns:
            Rows joined with their feed, ordered by feed then collection order.
        """
        with self._connect() as conn:
            return conn.execute(
                """
                SELECT a.id, a.feed_id, a.article_id, a.title, a.link,
                       a.summary, a.published, a.processed_at,
                       f.title AS feed_title, f.url AS feed_url,
                       f.category AS feed_category, f.prompt AS feed_prompt
                FROM articles AS a
                JOIN feeds AS f ON f.id = a.feed_id
                WHERE a.notified = 0
                ORDER BY a.feed_id, a.id
                """
            ).fetchall()

    def count_pending(self) -> int:
        """Return the number of articles waiting to be sent."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM articles WHERE notified = 0"
            ).fetchone()
            return int(row["n"])

    def count_articles(self, feed_id: int) -> int:
        """Return how many articles have ever been recorded for a feed."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM articles WHERE feed_id = ?",
                (feed_id,),
            ).fetchone()
            return int(row["n"])

    def mark_notified(self, article_ids: Sequence[int]) -> None:
        """Flag articles as delivered so they are not sent again.

        Args:
            article_ids: Primary keys from the articles table.
        """
        if not article_ids:
            return
        with self._connect() as conn:
            for start in range(0, len(article_ids), 500):
                chunk = list(article_ids[start : start + 500])
                placeholders = ",".join("?" for _ in chunk)
                conn.execute(
                    f"""
                    UPDATE articles
                    SET notified = 1, notified_at = CURRENT_TIMESTAMP
                    WHERE id IN ({placeholders})
                    """,
                    chunk,
                )

    def get_meta(self, key: str, default: Optional[str] = None) -> Optional[str]:
        """Read a value from the key/value state table."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM meta WHERE key = ?", (key,)
            ).fetchone()
            return row["value"] if row is not None else default

    def set_meta(self, key: str, value: str) -> None:
        """Write a value to the key/value state table."""
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO meta (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )
