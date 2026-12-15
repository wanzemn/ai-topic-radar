from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional


@dataclass
class TopicItem:
    """Normalized topic candidate fetched from any source platform."""

    uid: str
    source: str  # github | huggingface | reddit | youtube | x
    title: str
    url: str
    published_at: datetime
    author: str = ""
    summary: str = ""
    tracks: List[str] = field(default_factory=list)
    tags: List[str] = field(default_factory=list)
    metrics: Dict[str, float] = field(default_factory=dict)
    comments: List[str] = field(default_factory=list)
    extra: Dict[str, Any] = field(default_factory=dict)
    score: float = 0.0
    resonance_sources: List[str] = field(default_factory=list)
    canonical_key: str = ""

    def age_hours(self, now: Optional[datetime] = None) -> float:
        """Return hours elapsed since publication, clamped to at least 1.0."""
        ref = now or datetime.now(timezone.utc)
        pub = self.published_at
        if pub.tzinfo is None:
            pub = pub.replace(tzinfo=timezone.utc)
        delta = (ref - pub).total_seconds() / 3600.0
        return max(1.0, delta)

    def to_export_dict(self) -> Dict[str, Any]:
        """Serialize compact fields for AI topic briefing."""
        return {
            "uid": self.uid,
            "source": self.source,
            "title": self.title,
            "url": self.url,
            "author": self.author,
            "published_at": self.published_at.isoformat(),
            "tracks": self.tracks,
            "tags": self.tags[:8],
            "metrics": self.metrics,
            "score": round(self.score, 2),
            "resonance_sources": self.resonance_sources,
            "summary": self.summary[:1600],
            "top_comments": [c[:400] for c in self.comments[:4]],
        }
