"""SQLite database operations for the RSS Feed Monitor bot."""

import logging
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

logger = logging.getLogger(__name__)


SCHEMA_FEEDS = """
CREATE TABLE IF NOT EXISTS feeds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    url TEXT UNIQUE NOT NULL,
    title TEXT,
    added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    active BOOLEAN DEFAULT 1
);
"""

SCHEMA_ARTICLES = """
CREATE TABLE IF NOT EXISTS articles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    feed_id INTEGER NOT NULL,
    article_id TEXT NOT NULL,
    processed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (feed_id) REFERENCES feeds(id) ON DELETE CASCADE,
    UNIQUE(feed_id, article_id)
);
"""

INDEX_ARTICLES = """
CREATE INDEX IF NOT EXISTS idx_articles_feed_article
ON articles(feed_id, article_id);
"""


class Database:
    """SQLite wrapper for managing feeds and processed articles."""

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
            conn.execute(INDEX_ARTICLES)
        logger.info("Database schema initialized at %s", self.db_path)

    def add_feed(self, url: str, title: Optional[str]) -> Optional[int]:
        """Insert a new feed and return its id, or None if it already exists.

        Args:
            url: RSS feed URL.
            title: Feed title parsed from the RSS document.

        Returns:
            The new feed id, or None if the URL is already registered.
        """
        try:
            with self._connect() as conn:
                cursor = conn.execute(
                    "INSERT INTO feeds (url, title) VALUES (?, ?)",
                    (url, title),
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
        query = "SELECT id, url, title, added_at, active FROM feeds"
        if active_only:
            query += " WHERE active = 1"
        query += " ORDER BY id"
        with self._connect() as conn:
            return conn.execute(query).fetchall()

    def get_feed(self, feed_id: int) -> Optional[sqlite3.Row]:
        """Fetch a single feed row by id."""
        with self._connect() as conn:
            return conn.execute(
                "SELECT id, url, title, added_at, active FROM feeds WHERE id = ?",
                (feed_id,),
            ).fetchone()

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

    def mark_article_processed(self, feed_id: int, article_id: str) -> bool:
        """Insert an article record, ignoring duplicates.

        Args:
            feed_id: Owning feed id.
            article_id: Article guid or link.

        Returns:
            True if the row was inserted, False if it was already present.
        """
        try:
            with self._connect() as conn:
                conn.execute(
                    "INSERT INTO articles (feed_id, article_id) VALUES (?, ?)",
                    (feed_id, article_id),
                )
                return True
        except sqlite3.IntegrityError:
            return False
