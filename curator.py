"""AI curation of digest items via an OpenAI-compatible chat endpoint."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Optional, Sequence

import httpx

logger = logging.getLogger(__name__)

MAX_ITEMS_PER_CALL = 40
MAX_INPUT_SUMMARY = 400
MAX_OUTPUT_SUMMARY = 600

SYSTEM_PROMPT = (
    "You are a security news editor building a daily digest for an experienced "
    "security engineer. Be strict: keep only actionable or materially important "
    "items - new vulnerabilities with severity, actively exploited flaws, "
    "breaches, malware campaigns, notable tool or defense releases. Drop opinion "
    "pieces, listicles, sponsored content, personal blog posts, event "
    "announcements and marketing. Never invent items or ids, and only use ids "
    "that appear in the input. Return JSON only."
)


@dataclass
class CuratedItem:
    """One selected item: 1-based position in the input list plus its summary."""

    index: int
    summary: str


@dataclass
class Curation:
    """Result of one curation call."""

    intro: str = ""
    items: list[CuratedItem] = field(default_factory=list)


def extract_content(text: str) -> str:
    """Pull the assistant message out of a JSON or SSE-style response body.

    Some OpenAI-compatible routers answer with ``text/event-stream`` even when
    streaming was not requested, and may prefix later chunks with ``data:``.
    """
    stripped = text.lstrip()
    if stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
            return str(obj["choices"][0]["message"]["content"] or "")
        except (ValueError, KeyError, IndexError, TypeError):
            pass

    decoder = json.JSONDecoder()
    index = 0
    full: Optional[str] = None
    deltas: list[str] = []
    while index < len(text):
        while index < len(text) and text[index] in " \r\n\t":
            index += 1
        if index >= len(text):
            break
        if text.startswith("data:", index):
            index += 5
            continue
        if text.startswith("[DONE]", index):
            break
        try:
            obj, index = decoder.raw_decode(text, index)
        except ValueError:
            break
        try:
            choice = (obj.get("choices") or [{}])[0]
        except AttributeError:
            break
        message = choice.get("message") or {}
        if isinstance(message.get("content"), str) and message["content"]:
            full = message["content"]
        delta = choice.get("delta") or {}
        if isinstance(delta.get("content"), str) and delta["content"]:
            deltas.append(delta["content"])

    return full if full is not None else "".join(deltas)


def _strip_fences(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines)
    return text.strip()


class Curator:
    """Selects and summarizes items for one feed using a chat completion."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        language: str = "English",
        timeout: float = 60.0,
        max_items: int = MAX_ITEMS_PER_CALL,
    ) -> None:
        """Initialize the curator.

        Args:
            base_url: OpenAI-compatible base URL, e.g. ``http://host:20128/v1``.
            api_key: Bearer token for that endpoint.
            model: Model id understood by the endpoint.
            language: Language for the generated summaries.
            timeout: Per-request timeout in seconds.
            max_items: Maximum items sent in one call.
        """
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.language = language
        self.timeout = timeout
        self.max_items = max(1, max_items)

    async def curate(
        self,
        feed_title: str,
        category: str,
        instructions: str,
        rows: Sequence,
    ) -> Optional[Curation]:
        """Ask the model which items to keep and how to summarize them.

        Args:
            feed_title: Human-readable source name.
            category: Short label for the source, may be empty.
            instructions: Per-source instruction from the database, may be empty.
            rows: Pending article rows for this feed.

        Returns:
            A Curation, or None when the endpoint failed or returned junk
            (callers fall back to the non-AI digest).
        """
        selected = list(rows)[: self.max_items]
        if not selected:
            return None

        payload = self._build_payload(feed_title, category, instructions, selected)
        for attempt in (1, 2):
            try:
                body = await self._post(payload)
                curation = self._parse(body, len(selected))
                if curation is not None:
                    return curation
            except Exception as exc:  # network, HTTP status, decoding
                logger.warning(
                    "Curation attempt %d failed for %s: %s",
                    attempt,
                    feed_title,
                    exc,
                )
        logger.error("Curation unavailable for %s; falling back", feed_title)
        return None

    def _build_payload(
        self, feed_title: str, category: str, instructions: str, rows: Sequence
    ) -> dict:
        items = [
            {
                "id": position,
                "title": str(row["title"] or ""),
                "summary": str(row["summary"] or "")[:MAX_INPUT_SUMMARY],
            }
            for position, row in enumerate(rows, 1)
        ]
        user = {
            "source": feed_title,
            "category": category or "",
            "instructions": instructions or "",
            "language": self.language,
            "items": items,
            "output_format": {
                "intro": "one or two sentences on what matters today",
                "items": [{"id": 1, "summary": "1-2 sentence factual summary"}],
            },
        }
        return {
            "model": self.model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": json.dumps(user, ensure_ascii=False)},
            ],
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
        }

    async def _post(self, payload: dict) -> str:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.post(
                f"{self.base_url}/chat/completions",
                headers=headers,
                json=payload,
            )
        if response.status_code >= 400:
            raise RuntimeError(
                f"HTTP {response.status_code}: {response.text[:200]}"
            )
        return response.text

    def _parse(self, body: str, item_count: int) -> Optional[Curation]:
        content = _strip_fences(extract_content(body))
        if not content:
            return None
        try:
            data = json.loads(content)
        except ValueError:
            logger.warning("Curation returned invalid JSON: %r", content[:200])
            return None
        if not isinstance(data, dict):
            return None

        intro = data.get("intro")
        if not isinstance(intro, str):
            intro = ""

        raw_items = data.get("items")
        if not isinstance(raw_items, list):
            return None

        seen: set[int] = set()
        curated: list[CuratedItem] = []
        for entry in raw_items:
            if not isinstance(entry, dict):
                continue
            raw_id = entry.get("id")
            if not isinstance(raw_id, (int, str)):
                continue
            try:
                index = int(raw_id)
            except (TypeError, ValueError):
                continue
            summary = entry.get("summary")
            if not 1 <= index <= item_count or index in seen:
                continue
            if not isinstance(summary, str) or not summary.strip():
                continue
            seen.add(index)
            curated.append(
                CuratedItem(
                    index=index,
                    summary=" ".join(summary.split())[:MAX_OUTPUT_SUMMARY],
                )
            )

        curated.sort(key=lambda item: item.index)
        return Curation(intro=" ".join(intro.split())[:400], items=curated)
