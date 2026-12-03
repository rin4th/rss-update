"""Canonical source categories.

A category describes what a source is, which lets the curator calibrate how
strictly to treat it. It is stored per feed and shown in /list_feeds.
"""

from __future__ import annotations

CATEGORIES: dict[str, str] = {
    "news": "general security press: incidents, breaches and attacks in the news",
    "vulnerability": "advisories, CVE feeds and patch notes",
    "breach": "leak-site and ransomware victim trackers",
    "malware": "malware families, campaigns and technical analyses",
    "threat-intel": "vendor threat-intelligence reports and aggregators",
    "vendor": "product bulletins and changelogs; kept only when a CVE or incident is involved",
    "blog": "personal or independent research blogs; kept only when a post reports a concrete incident, exploit or CVE-backed vulnerability",
    "platform": "bug bounty and vendor platform updates: feature, API and policy release notes; kept only when it discloses a security incident or a CVE",
}


def normalize(raw: str) -> str:
    """Normalize user input to a category key (may be empty)."""
    return " ".join(str(raw or "").split()).lower()


def is_valid(name: str) -> bool:
    """Return whether the name is a known category; empty means uncategorised."""
    return not name or name in CATEGORIES


def describe(name: str) -> str:
    """Return the one-line description for a category, or an empty string."""
    return CATEGORIES.get(name, "")


def help_lines() -> list[str]:
    """Return ``name - description`` lines, for /help and the README."""
    return [f"{name} - {description}" for name, description in CATEGORIES.items()]
