from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional


@dataclass
class WatchEvent:
    """A high-signal first-hand event captured by the P0 breaking news radar."""

    uid: str
    source_type: str  # official_rss | official_page | github_repo | github_release | github_breakout | hf_model | modelscope_model | hn_breakout | x_sniper
    source_name: str
    priority: str  # P0 | P1
    title: str
    url: str
    published_at: datetime
    summary: str = ""
    track: str = "ai_news"
    entities: List[str] = field(default_factory=list)
    related_links: List[Dict[str, str]] = field(default_factory=list)
    resonance_with: List[str] = field(default_factory=list)
    metrics: Dict[str, Any] = field(default_factory=dict)
    # Enriched fields populated right before alerting
    event_type: str = ""  # new_model | skill_tool | workflow_mcp | video_media | api_release | industry_news
    event_type_label: str = ""
    zh_intro: str = ""
    what_it_does: str = ""
    highlights: List[str] = field(default_factory=list)
    workflow_fit: str = ""
    shoot_angle: str = ""
    install_hint: str = ""
    raw_excerpt: str = ""

    def age_hours(self, now: Optional[datetime] = None) -> float:
        ref = now or datetime.now(timezone.utc)
        pub = self.published_at
        if pub.tzinfo is None:
            pub = pub.replace(tzinfo=timezone.utc)
        return max(0.0, (ref - pub).total_seconds() / 3600.0)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "uid": self.uid,
            "source_type": self.source_type,
            "source_name": self.source_name,
            "priority": self.priority,
            "title": self.title,
            "url": self.url,
            "published_at": self.published_at.isoformat(),
            "summary": self.summary,
            "track": self.track,
            "entities": self.entities,
            "related_links": self.related_links,
            "resonance_with": self.resonance_with,
            "metrics": self.metrics,
        }


@dataclass
class SourceHealth:
    """Telemetry for a single watch source during one polling cycle."""

    name: str
    category: str
    ok: bool
    count: int = 0
    error: str = ""
    elapsed_ms: int = 0
