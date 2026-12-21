#!/usr/bin/env python3
"""Helpers for extracting clean http(s) URLs from pasted share text."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

# Zero-width / bidi control characters often come along with copied share text.
_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]")

# Match only ASCII URL characters so Chinese titles, emoji and full-width
# punctuation stop the match automatically. Share links are normally ASCII
# (Chinese characters are percent-encoded).
_URL_RE = re.compile(r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&()*+,;=%]+", re.I)

_TRAILING_PUNCT = ".,;:!?"


def _trim_candidate(candidate: str) -> str:
    value = _ZERO_WIDTH_RE.sub("", str(candidate or "")).strip()
    changed = True
    while changed and value:
        changed = False
        # Strip sentence punctuation that commonly touches a URL in share text.
        while value and value[-1] in _TRAILING_PUNCT:
            value = value[:-1]
            changed = True
        # Strip an unmatched closing bracket/parenthesis at the end.
        for opener, closer in (("(", ")"), ("[", "]"), ("{", "}")):
            while value.endswith(closer) and value.count(closer) > value.count(opener):
                value = value[:-1]
                changed = True
        # Removing a bracket may expose another punctuation character.
        while value and value[-1] in _TRAILING_PUNCT:
            value = value[:-1]
            changed = True
    return value


def _valid_http_url(candidate: str) -> bool:
    try:
        parts = urlsplit(candidate)
        if parts.scheme.lower() not in ("http", "https"):
            return False
        host = (parts.hostname or "").strip()
        if not host:
            return False
        # Reject control characters or whitespace that may sneak in via unusual input.
        if any(ch.isspace() or ord(ch) < 32 for ch in candidate):
            return False
        return True
    except Exception:
        return False


def extract_urls(text: str) -> list[str]:
    """Return unique clean http(s) URLs found in text, preserving order."""
    if not text:
        return []
    value = _ZERO_WIDTH_RE.sub("", str(text))
    out: list[str] = []
    for match in _URL_RE.finditer(value):
        candidate = _trim_candidate(match.group(0))
        if candidate and _valid_http_url(candidate) and candidate not in out:
            out.append(candidate)
    return out


def extract_first_url(text: str) -> str:
    urls = extract_urls(text)
    return urls[0] if urls else ""


def extract_url_info(text: str) -> dict[str, object]:
    urls = extract_urls(text)
    return {"url": urls[0] if urls else "", "urls": urls[:8], "count": len(urls)}
