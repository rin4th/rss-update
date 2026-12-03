"""Tests for the MTProto user-session channel reader."""

from __future__ import annotations

import asyncio
import types
import unittest
from datetime import datetime, timezone

from telegram_user import UserSession

DATE = datetime(2026, 12, 2, 18, 23, tzinfo=timezone.utc)


class FakeMessage:
    def __init__(self, message_id: int, text: str) -> None:
        self.id = message_id
        self.message = text
        self.date = DATE


class FakeClient:
    def __init__(self, messages, username="chan", title="Test Chan", entity_id=123):
        self.messages = messages
        self.entity = types.SimpleNamespace(
            title=title, username=username, id=entity_id
        )
        self.last_get_messages: dict = {}
        self.connected = True

    def is_connected(self) -> bool:
        return self.connected

    async def get_entity(self, name):
        return self.entity

    async def get_messages(self, entity, min_id=0, limit=200, reverse=True):
        self.last_get_messages = {"min_id": min_id, "limit": limit, "reverse": reverse}
        newer = [m for m in self.messages if m.id > min_id]
        return newer[:limit] if reverse else newer[-limit:]

    async def connect(self) -> None:
        self.connected = True

    async def disconnect(self) -> None:
        self.connected = False


def make_session(messages, **kwargs) -> tuple[UserSession, FakeClient]:
    session = UserSession(12345, "hash", "session-string")
    client = FakeClient(messages, **kwargs)
    session._client = client  # type: ignore[assignment]
    return session, client


class FetchTests(unittest.TestCase):
    def test_maps_messages_to_posts(self) -> None:
        messages = [
            FakeMessage(10, "First post headline\nBody of the first post."),
            FakeMessage(11, "Second post"),
        ]
        session, client = make_session(messages)
        title, posts, max_id = asyncio.run(session.fetch_posts("chan"))

        self.assertEqual(title, "Test Chan")
        self.assertEqual(max_id, 11)
        self.assertEqual(len(posts), 2)
        self.assertEqual(posts[0].post_id, "chan/10")
        self.assertEqual(posts[0].link, "https://t.me/chan/10")
        self.assertEqual(posts[0].title, "First post headline")
        self.assertEqual(posts[0].published, "Dec 02, 2026")
        self.assertEqual(client.last_get_messages["min_id"], 0)
        self.assertFalse(client.last_get_messages["reverse"])

    def test_cursor_is_passed_as_min_id(self) -> None:
        session, client = make_session([FakeMessage(20, "Newer post")])
        _, posts, max_id = asyncio.run(session.fetch_posts("chan", min_id=15))

        self.assertEqual(client.last_get_messages["min_id"], 15)
        self.assertTrue(client.last_get_messages["reverse"])
        self.assertEqual([p.post_id for p in posts], ["chan/20"])
        self.assertEqual(max_id, 20)

    def test_empty_messages_are_skipped_but_cursor_advances(self) -> None:
        messages = [FakeMessage(30, ""), FakeMessage(31, "   "), FakeMessage(32, "Real post")]
        session, _ = make_session(messages)
        _, posts, max_id = asyncio.run(session.fetch_posts("chan"))

        self.assertEqual([p.post_id for p in posts], ["chan/32"])
        self.assertEqual(max_id, 32)

    def test_private_channel_link_uses_internal_id(self) -> None:
        session, _ = make_session([FakeMessage(5, "Private post")], username=None)
        _, posts, _ = asyncio.run(session.fetch_posts("privatechan"))

        self.assertEqual(posts[0].link, "https://t.me/c/123/5")
        self.assertEqual(posts[0].post_id, "123/5")

    def test_no_messages_keeps_cursor(self) -> None:
        session, _ = make_session([])
        _, posts, max_id = asyncio.run(session.fetch_posts("chan", min_id=42))

        self.assertEqual(posts, [])
        self.assertEqual(max_id, 42)


if __name__ == "__main__":
    unittest.main()
