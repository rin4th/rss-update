"""Public Telegram channel fetching through the t.me/s web preview."""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone

import httpx
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

PREVIEW_URL = "https://t.me/s/{username}"
MAX_TITLE_CHARS = 200
MAX_SUMMARY_CHARS = 1000

_LEADING_JUNK = re.compile(r"^[^0-9A-Za-z]+")
_TRAILING_JUNK = re.compile(r"[^0-9A-Za-z]+$")
_JSON_TITLE = re.compile(r'"Title"\s*:\s*"((?:[^"\\]|\\.)*)"', re.S)
_JSON_CONTENT = re.compile(r'"Content"\s*:\s*"((?:[^"\\]|\\.)*)"', re.S)


def _json_field(pattern: re.Pattern, text: str) -> str:
    """Return a decoded string field from a JSON-ish post body."""
    match = pattern.search(text)
    if not match:
        return ""
    raw = match.group(1)
    try:
        return json.loads(f'"{raw}"')
    except ValueError:
        return raw


@dataclass
class ChannelPost:
    """One post from a public channel preview."""

    post_id: str
    link: str
    title: str
    summary: str
    published: str


def channel_username(raw: str) -> str:
    """Normalise a channel reference to a bare username.

    Accepts ``@name``, ``name``, ``https://t.me/name`` and ``t.me/s/name``.
    """
    value = raw.strip()
    value = re.sub(r"^https?://", "", value, flags=re.I)
    value = re.sub(r"^(t\.me|telegram\.me)/", "", value, flags=re.I)
    value = re.sub(r"^s/", "", value, flags=re.I)
    value = value.split("?")[0].strip("/")
    return value.lstrip("@")


def _format_date(value: str) -> str:
    """Format an ISO timestamp as ``Dec 02, 2026``."""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return ""
    return time.strftime("%b %d, %Y", parsed.timetuple())


def _clean_headline(text: str) -> str:
    """Turn a raw line into a headline: strip leading emoji and trailing junk."""
    line = str(text or "").strip().splitlines()[0] if str(text or "").strip() else ""
    line = _LEADING_JUNK.sub("", line)
    line = _TRAILING_JUNK.sub("", line).strip()
    if len(line) > MAX_TITLE_CHARS:
        line = line[:MAX_TITLE_CHARS].rsplit(" ", 1)[0] + "\u2026"
    return line


def _split_title(text: str) -> tuple[str, str]:
    """Derive a headline from a post and keep the body as the summary.

    Telegram feeds often post JSON envelopes: CVE feeds carry ``Title`` and
    ``Content``, leak-site monitors carry only ``Content``. Both are used before
    falling back to the first line, which would otherwise be just a brace.
    """
    stripped = text.strip()
    if stripped.startswith("{") and '"' in stripped:
        json_title = _json_field(_JSON_TITLE, stripped)
        json_content = _json_field(_JSON_CONTENT, stripped)
        candidate = json_title or json_content
        if candidate:
            title = _clean_headline(candidate)
            if title:
                body = json_content or stripped
                return title, " ".join(body.split())[:MAX_SUMMARY_CHARS]

    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return "", ""
    title = ""
    for line in lines:
        if '":' in line:  # JSON key/value noise, not a headline
            continue
        title = _clean_headline(line)
        if title:
            break
    if not title:
        return "", ""
    summary = " ".join(text.split())[:MAX_SUMMARY_CHARS]
    return title, summary


def parse_channel_html(html: str, username: str) -> tuple[str, list[ChannelPost]]:
    """Parse a t.me/s page into (channel title, posts).

    Args:
        html: Raw HTML of ``https://t.me/s/<username>``.
        username: Channel username, used to build post links.

    Returns:
        Channel title (may be empty) and the posts found in the preview.
    """
    soup = BeautifulSoup(html, "html.parser")

    title_el = soup.select_one(
        ".tgme_channel_info_header_title, .tgme_page_title"
    )
    channel_title = title_el.get_text(" ", strip=True) if title_el else ""

    posts: list[ChannelPost] = []
    for block in soup.select("div.tgme_widget_message"):
        post_ref = block.get("data-post")
        if not post_ref:
            continue
        text_el = block.select_one("div.tgme_widget_message_text")
        if text_el is None:
            continue
        # <br> is the only line break Telegram uses inside a post; keep it so
        # the first line can become the headline, but do not split inline tags.
        for br in text_el.find_all("br"):
            br.replace_with("\n")
        text = "\n".join(
            line.strip() for line in text_el.get_text().splitlines() if line.strip()
        )
        if not text:
            continue
        time_el = block.select_one("time[datetime]")
        published = _format_date(time_el["datetime"]) if time_el else ""
        title, summary = _split_title(text)
        if not title:
            continue
        posts.append(
            ChannelPost(
                post_id=str(post_ref),
                link=f"https://t.me/{post_ref}",
                title=title,
                summary=summary,
                published=published,
            )
        )

    return channel_title, posts


def fetch_channel(
    username: str, timeout: float = 30.0
) -> tuple[str, list[ChannelPost]]:
    """Fetch a public channel's web preview.

    Args:
        username: Channel username without ``@``.
        timeout: HTTP timeout in seconds.

    Returns:
        Channel title and posts. An empty list means the preview is disabled,
        the channel is private, or nothing was posted recently.
    """
    url = PREVIEW_URL.format(username=username)
    try:
        response = httpx.get(
            url,
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0 (compatible; rss-update/1.0)"},
        )
    except Exception:
        logger.exception("Failed to fetch channel %s", username)
        return "", []

    if response.status_code != 200:
        logger.warning(
            "Channel %s returned HTTP %d", username, response.status_code
        )
        return "", []

    title, posts = parse_channel_html(response.text, username)
    if not posts:
        logger.warning(
            "Channel %s exposed no posts; preview may be disabled or private",
            username,
        )
    return title, posts


def now_utc() -> datetime:
    """Return the current UTC time (used by due checks)."""
    return datetime.now(timezone.utc)
