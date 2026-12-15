from __future__ import annotations

import re
from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional

import httpx

from ..models import TopicItem

DEFAULT_USER_AGENT = "ai-topic-radar/0.1 (+https://github.com/local/ai-topic-radar)"


def make_http_client(
    timeout: float = 20.0, headers: Optional[Dict[str, str]] = None
) -> httpx.Client:
    """Create an httpx Client with sensible timeouts, redirects, and env proxy support."""
    merged = {"User-Agent": DEFAULT_USER_AGENT}
    if headers:
        merged.update(headers)
    return httpx.Client(
        timeout=timeout,
        follow_redirects=True,
        headers=merged,
        trust_env=True,
    )


def classify_tracks(
    text: str,
    tracks_cfg: Dict[str, Any],
    default_tracks: Optional[List[str]] = None,
) -> List[str]:
    """Match text against configured track keywords using word boundaries where applicable."""
    haystack = text.lower()
    matched: List[str] = list(default_tracks or [])
    for track_id, cfg in tracks_cfg.items():
        keywords = cfg.get("keywords", [])
        for kw in keywords:
            kw_low = kw.lower().strip()
            if not kw_low:
                continue
            pattern = r"\b" + re.escape(kw_low) + r"\b" if kw_low.isalnum() else re.escape(kw_low)
            if re.search(pattern, haystack):
                if track_id not in matched:
                    matched.append(track_id)
                break
    return matched


def parse_int_abbrev(raw: str) -> int:
    """Parse counts like '1,234' or '12.4k' into an integer."""
    cleaned = raw.strip().lower().replace(",", "")
    if not cleaned:
        return 0
    m = re.match(r"^(\d+(?:\.\d+)?)\s*([km]?)", cleaned)
    if not m:
        return 0
    val = float(m.group(1))
    suffix = m.group(2)
    if suffix == "k":
        val *= 1_000
    elif suffix == "m":
        val *= 1_000_000
    return int(val)


class BaseFetcher(ABC):
    """Abstract base class for all topic source providers."""

    name: str = "base"

    def __init__(self, config: Dict[str, Any]) -> None:
        self.config = config
        self.tracks_cfg = config.get("tracks", {})

    @abstractmethod
    def fetch(self) -> List[TopicItem]:
        """Fetch normalized TopicItem records from this provider."""
        raise NotImplementedError
