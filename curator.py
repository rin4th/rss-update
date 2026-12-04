"""AI curation: one global selection across every source, ranked by importance."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Optional, Sequence

import httpx

from taxonomy import describe

logger = logging.getLogger(__name__)

MAX_ITEMS_PER_CALL = 120
MAX_ITEMS_IN_DIGEST = 12
MAX_INPUT_SUMMARY = 400
MAX_OUTPUT_SUMMARY = 600
MIN_CVE_ITEMS = 3
CVE_MIN_SCORE = 7.0
IMPORTANCE_LEVELS = {"critical", "high", "normal"}
ITEM_KINDS = {"news", "cve"}

CVE_ID = re.compile(r"\bCVE-\d{4}-\d{4,}\b", re.IGNORECASE)
MAX_TITLE_CHARS = 200
_PLACEHOLDER_TITLES = {"", "{", "}", "{}", "[]", "json"}
_CVSS_PATTERNS = (
    re.compile(r"cvss[^0-9]{0,20}(\d{1,2}(?:\.\d)?)", re.IGNORECASE),
    re.compile(r"severity[^0-9]{0,15}(\d{1,2}(?:\.\d)?)", re.IGNORECASE),
)

SYSTEM_PROMPT = (
    "You are the editor of a daily security briefing for an experienced "
    "security engineer. You receive items from many sources at once.\n\n"
    "The briefing contains exactly two kinds of items:\n"
    "1. news - incidents and threat activity: breaches, ransomware victims, "
    "data leaks, malware campaigns, active exploitation, attacks in progress, "
    "regulatory or legal actions with a security impact.\n"
    "2. cve - newly published CVE entries: a CVE id with severity and affected "
    "software, ideally with exploitation status or a public exploit.\n\n"
    "Everything else must be dropped, including: personal blog posts and "
    "opinion or analysis without a concrete incident, tool and defense product "
    "releases, research that describes no real-world case, vendor marketing, "
    "product announcements, API or changelog updates, platform release notes "
    "(including bug bounty platform feature and policy changes), funding and "
    "business news, events, webinars, podcasts, listicles, and low-severity "
    "CVEs without exploitation.\n\n"
    "A news item must report something that happened. A cve item must contain a "
    "CVE identifier; if you cannot see one, do not label it cve. Personal blogs "
    "and platform changelogs are expected to be quiet: from a blog or platform "
    "source keep only a post that reports an actual incident or a published CVE, "
    "and drop everything else. Always keep the "
    "highest-scoring published CVEs (CVSS 7.0 or above), up to min_cve_items of "
    "them, even when other news feels more important. Write each "
    "summary as a self-contained description: never mention item numbers, ids, "
    "or other sources inside a summary. When an item has title_missing true, "
    "write a short factual headline for it in the title field (max 12 words, no "
    "emoji, no trailing ellipsis); otherwise leave title empty.\n\n"
    "If several items cover the same story, keep only the most complete one and "
    "drop the rest. Order the kept items from most to least important, and never "
    "exceed the max_items value. Never invent items or ids; only use ids that "
    "appear in the input. Return JSON only."
)


def cvss_score(row) -> Optional[float]:
    """Extract the highest CVSS score mentioned in an item's text, if any."""
    text = f'{row["title"]} {row["summary"]}'
    best: Optional[float] = None
    for pattern in _CVSS_PATTERNS:
        for match in pattern.finditer(text):
            try:
                value = float(match.group(1))
            except (TypeError, ValueError):
                continue
            if 0.0 <= value <= 10.0:
                best = value if best is None else max(best, value)
    return best


def _promotion_summary(row, limit: int = 280) -> str:
    """Build a readable summary for a CVE promoted without a model summary."""
    text = " ".join(str(row["summary"] or "").split())
    if not text:
        text = " ".join(str(row["title"] or "").split())
    if len(text) <= limit:
        return text
    cut = text[:limit]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:.-") + "\u2026"


def ensure_cve_coverage(
    curation: Curation,
    rows: Sequence,
    min_items: int,
    min_score: float,
) -> Curation:
    """Top the digest up with high-scoring CVEs the model left out.

    Args:
        curation: Result from the model, modified in place.
        rows: The same pending rows that were sent to the model.
        min_items: Minimum number of CVE items the digest should carry.
        min_score: Minimum CVSS score for a promoted CVE.

    Returns:
        The same curation, with promoted items appended at the end.
    """
    if min_items <= 0:
        return curation

    have = sum(1 for item in curation.items if item.kind == "cve")
    need = min_items - have
    if need <= 0:
        return curation

    already = {item.index for item in curation.items}
    candidates: list[tuple[float, int, object]] = []
    for position, row in enumerate(rows, 1):
        if position in already:
            continue
        text = f'{row["title"]} {row["summary"]}'
        if not CVE_ID.search(text):
            continue
        score = cvss_score(row)
        if score is None or score < min_score:
            continue
        candidates.append((score, position, row))

    candidates.sort(key=lambda candidate: (-candidate[0], candidate[1]))
    promoted = 0
    for score, position, row in candidates[:need]:
        curation.items.append(
            CuratedItem(
                index=position,
                summary=_promotion_summary(row),
                importance="critical" if score >= 9.0 else "high",
                kind="cve",
            )
        )
        promoted += 1

    if promoted:
        logger.info(
            "Promoted %d high-scoring CVE(s) the model left out", promoted
        )
    return curation


def _is_placeholder(title) -> bool:
    """Return True when a source title is unusable (empty or just a brace)."""
    text = str(title or "").strip()
    return text.lower() in _PLACEHOLDER_TITLES or text.startswith('{"')


@dataclass
class CuratedItem:
    """One selected item: 1-based position in the input list plus its summary."""

    index: int
    summary: str
    importance: str = "normal"
    kind: str = "news"
    title: Optional[str] = None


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
    """Selects and ranks items across all sources in a single chat completion."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        language: str = "English",
        timeout: float = 90.0,
        max_items: int = MAX_ITEMS_PER_CALL,
        max_digest_items: int = MAX_ITEMS_IN_DIGEST,
        min_cve_items: int = MIN_CVE_ITEMS,
        cve_min_score: float = CVE_MIN_SCORE,
    ) -> None:
        """Initialize the curator.

        Args:
            base_url: OpenAI-compatible base URL, e.g. ``http://host:20128/v1``.
            api_key: Bearer token for that endpoint.
            model: Model id understood by the endpoint.
            language: Language for the generated summaries.
            timeout: Per-request timeout in seconds.
            max_items: Maximum items sent in one call.
            max_digest_items: Maximum items kept in the final digest.
            min_cve_items: Minimum CVE items the digest must contain.
            cve_min_score: Minimum CVSS score for a promoted CVE.
        """
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.language = language
        self.timeout = timeout
        self.max_items = max(1, max_items)
        self.max_digest_items = max(1, max_digest_items)
        self.min_cve_items = max(0, min_cve_items)
        self.cve_min_score = cve_min_score

    async def curate(self, rows: Sequence) -> Optional[Curation]:
        """Ask the model what to keep across every source, ranked.

        Args:
            rows: Pending article rows, each carrying feed_title,
                feed_category, feed_prompt, title and summary.

        Returns:
            A Curation ordered by importance, or None when the endpoint failed
            or returned junk (callers fall back to the plain digest).
        """
        selected = list(rows)[: self.max_items]
        if not selected:
            return None

        payload = self._build_payload(selected)
        for attempt in (1, 2):
            try:
                body = await self._post(payload)
                curation = self._parse(body, selected)
                if curation is not None:
                    return ensure_cve_coverage(
                        curation,
                        selected,
                        self.min_cve_items,
                        self.cve_min_score,
                    )
            except Exception as exc:  # network, HTTP status, decoding
                logger.warning("Curation attempt %d failed: %s", attempt, exc)
        logger.error("Curation unavailable; falling back to plain digest")
        return None

    def _build_payload(self, rows: Sequence) -> dict:
        sources: dict[str, dict] = {}
        items = []
        for position, row in enumerate(rows, 1):
            source = str(row["feed_title"] or "unknown")
            if source not in sources:
                category = str(row["feed_category"] or "")
                sources[source] = {
                    "source": source,
                    "category": category,
                    "category_note": describe(category),
                    "instructions": str(row["feed_prompt"] or ""),
                }
            items.append(
                {
                    "id": position,
                    "source": source,
                    "title": str(row["title"] or ""),
                    "title_missing": _is_placeholder(row["title"]),
                    "summary": str(row["summary"] or "")[:MAX_INPUT_SUMMARY],
                }
            )

        user = {
            "language": self.language,
            "max_items": self.max_digest_items,
            "min_cve_items": self.min_cve_items,
            "cve_min_score": self.cve_min_score,
            "sources": list(sources.values()),
            "items": items,
            "output_format": {
                "intro": "two to four sentences on what matters most today",
                "items": [
                    {
                        "id": 1,
                        "title": "headline when title_missing is true, else empty",
                        "kind": "news | cve",
                        "importance": "critical | high | normal",
                        "summary": "1-2 sentence factual summary",
                    }
                ],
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

    def _parse(self, body: str, rows: Sequence) -> Optional[Curation]:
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

        item_count = len(rows)
        intro = data.get("intro")
        if not isinstance(intro, str):
            intro = ""

        raw_items = data.get("items")
        if not isinstance(raw_items, list):
            return None

        seen: set[int] = set()
        curated: list[CuratedItem] = []
        for entry in raw_items:
            if len(curated) >= self.max_digest_items:
                break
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

            kind = str(entry.get("kind") or "news").lower()
            if kind not in ITEM_KINDS:
                kind = "news"
            if kind == "cve":
                row = rows[index - 1]
                haystack = f'{row["title"]} {row["summary"]}'
                if not CVE_ID.search(haystack):
                    logger.debug(
                        "Dropping cve item without a CVE id: %s",
                        row["title"],
                    )
                    continue

            importance = str(entry.get("importance") or "normal").lower()
            if importance not in IMPORTANCE_LEVELS:
                importance = "normal"

            curated_title = None
            raw_title = entry.get("title")
            if (
                isinstance(raw_title, str)
                and raw_title.strip()
                and _is_placeholder(rows[index - 1]["title"])
            ):
                curated_title = " ".join(raw_title.split())[:MAX_TITLE_CHARS]

            seen.add(index)
            curated.append(
                CuratedItem(
                    index=index,
                    summary=" ".join(summary.split())[:MAX_OUTPUT_SUMMARY],
                    importance=importance,
                    kind=kind,
                    title=curated_title,
                )
            )

        # Keep the model's ordering: it is the importance ranking.
        return Curation(intro=" ".join(intro.split())[:800], items=curated)
