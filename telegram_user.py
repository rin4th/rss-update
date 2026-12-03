"""Read Telegram channels through a user (MTProto) session.

A user session reads real channel history, so there is no 20-post preview
window and private channels the account belongs to become readable. The trade
off is that the session string is a full account credential: keep it in the
data volume, never in git.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Any, Optional

from telethon import TelegramClient
from telethon.sessions import StringSession

from telegram_source import ChannelPost, _split_title, channel_username

logger = logging.getLogger(__name__)

MAX_FETCH = 200
FLOOD_SLEEP_SECONDS = 60


def _format_date(value: Optional[datetime]) -> str:
    """Format a message date as ``Dec 02, 2026``."""
    if value is None:
        return ""
    return time.strftime("%b %d, %Y", value.timetuple())


class UserSession:
    """Thin wrapper around a Telethon client built from a string session."""

    def __init__(self, api_id: int, api_hash: str, session: str) -> None:
        """Initialize the wrapper.

        Args:
            api_id: Telegram API id from my.telegram.org.
            api_hash: Telegram API hash.
            session: Serialized ``StringSession`` for the account.
        """
        self.api_id = api_id
        self.api_hash = api_hash
        self.session = session
        self._client: Optional[TelegramClient] = None

    @property
    def client(self) -> TelegramClient:
        """Return the Telethon client, creating it on first use."""
        if self._client is None:
            self._client = TelegramClient(
                StringSession(self.session),
                self.api_id,
                self.api_hash,
                flood_sleep_threshold=FLOOD_SLEEP_SECONDS,
            )
        return self._client

    async def connect(self) -> None:
        """Open the MTProto connection if it is not already open."""
        if not self.client.is_connected():
            await self.client.connect()  # type: ignore[misc]

    async def close(self) -> None:
        """Disconnect, ignoring an already-closed client."""
        if self._client is not None and self._client.is_connected():
            await self._client.disconnect()  # type: ignore[misc]

    async def resolve(self, channel: str) -> tuple[str, Any]:
        """Resolve a channel reference to (title, entity).

        Args:
            channel: Username, @name or t.me link.

        Returns:
            The channel title and its Telethon entity.
        """
        await self.connect()
        entity: Any = await self.client.get_entity(channel_username(channel))
        title = getattr(entity, "title", None) or channel_username(channel)
        return str(title), entity

    async def fetch_posts(
        self, channel: str, min_id: int = 0, limit: int = MAX_FETCH
    ) -> tuple[str, list[ChannelPost], int]:
        """Fetch messages newer than ``min_id`` from a channel.

        Args:
            channel: Username, @name or t.me link.
            min_id: Only messages with an id greater than this are returned.
            limit: Maximum number of messages per call.

        Returns:
            (channel title, posts, highest message id seen).
        """
        title, entity = await self.resolve(channel)
        username = getattr(entity, "username", None)
        raw_id = int(getattr(entity, "id", 0) or 0)
        if raw_id < 0:
            digits = str(abs(raw_id))
            channel_id = digits[3:] if digits.startswith("100") else digits
        else:
            channel_id = str(raw_id)
        raw: Any = await self.client.get_messages(
            entity, min_id=min_id, limit=limit, reverse=min_id > 0
        )
        messages = list(raw) if isinstance(raw, (list, tuple)) else ([raw] if raw else [])

        posts: list[ChannelPost] = []
        max_id = min_id
        for message in messages:
            message_id = int(getattr(message, "id", 0) or 0)
            if message_id > max_id:
                max_id = message_id
            text = (getattr(message, "message", "") or "").strip()
            if not text:
                continue
            post_title, summary = _split_title(text)
            if not post_title:
                continue
            link = (
                f"https://t.me/{username}/{message_id}"
                if username
                else f"https://t.me/c/{channel_id}/{message_id}"
            )
            posts.append(
                ChannelPost(
                    post_id=f"{username or channel_id}/{message_id}",
                    link=link,
                    title=post_title,
                    summary=summary,
                    published=_format_date(getattr(message, "date", None)),
                )
            )

        logger.debug(
            "Channel %s: %d message(s) after id %d (cursor now %d)",
            title,
            len(messages),
            min_id,
            max_id,
        )
        return title, posts, max_id
