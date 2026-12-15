from __future__ import annotations

import math
import re
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Set

from .models import TopicItem

GH_REPO_RE = re.compile(r"github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)", re.I)
HF_REPO_RE = re.compile(r"huggingface\.co/(?:papers/|spaces/)?([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?)", re.I)
NON_ALNUM_RE = re.compile(r"[^a-z0-9\s]+")


def _extract_entities(item: TopicItem) -> Set[str]:
    """Extract normalized cross-platform keys (GitHub repo, HF id, normalized title)."""
    entities: Set[str] = set()
    blob = " ".join(
        [
            item.url,
            item.title,
            item.summary[:800],
            str(item.extra.get("external_url", "")),
        ]
    )
    for m in GH_REPO_RE.findall(blob):
        repo = m.rstrip("/").removesuffix(".git").lower()
        entities.add(f"gh:{repo}")
        entities.add(f"name:{repo.split('/')[-1]}")

    for m in HF_REPO_RE.findall(blob):
        entities.add(f"hf:{m.rstrip('/').lower()}")

    if item.canonical_key:
        cleaned = NON_ALNUM_RE.sub(" ", item.canonical_key.lower()).strip()
        tokens = [t for t in cleaned.split() if len(t) >= 4]
        if len(tokens) >= 2:
            entities.add("title:" + " ".join(tokens[:5]))
        elif len(tokens) == 1 and len(tokens[0]) >= 6:
            entities.add("name:" + tokens[0])

    return entities


def _raw_engagement(item: TopicItem) -> float:
    m = item.metrics
    if item.source == "github":
        return (
            m.get("stars_today", 0.0) * 6.0
            + math.sqrt(max(0.0, m.get("stars", 0.0))) * 4.0
        )
    if item.source == "huggingface":
        return (
            m.get("upvotes", 0.0) * 4.0
            + m.get("trending_score", 0.0) * 2.5
            + math.sqrt(max(0.0, m.get("likes", 0.0))) * 3.0
        )
    if item.source == "reddit":
        return m.get("upvotes", 0.0) * 0.4 + m.get("comments", 0.0) * 1.2
    if item.source == "youtube":
        views = m.get("views", 0.0)
        return math.sqrt(max(0.0, views)) * 0.6 + 25.0
    if item.source == "x":
        return m.get("likes", 0.0) * 0.5 + m.get("retweets", 0.0) * 1.5
    return 10.0


def score_and_rank(
    items: List[TopicItem],
    tracks_cfg: Dict[str, Any],
    top_n: int = 35,
    now: datetime | None = None,
) -> List[TopicItem]:
    """Score items by velocity + cross-platform resonance and balance across tracks."""
    ref_now = now or datetime.now(timezone.utc)
    entity_sources: Dict[str, Set[str]] = defaultdict(set)
    item_entities: Dict[str, Set[str]] = {}

    for item in items:
        ents = _extract_entities(item)
        item_entities[item.uid] = ents
        for ent in ents:
            entity_sources[ent].add(item.source)

    raw_velocities: Dict[str, float] = {}
    source_max: Dict[str, float] = defaultdict(lambda: 1.0)
    for item in items:
        base = _raw_engagement(item)
        age = item.age_hours(ref_now)
        velocity = base / math.pow(age + 2.0, 0.45)
        raw_velocities[item.uid] = velocity
        if velocity > source_max[item.source]:
            source_max[item.source] = velocity

    for item in items:
        norm_velocity = (raw_velocities[item.uid] / source_max[item.source]) * 100.0

        matched_sources: Set[str] = {item.source}
        for ent in item_entities.get(item.uid, set()):
            if len(entity_sources[ent]) > 1:
                matched_sources.update(entity_sources[ent])

        item.resonance_sources = sorted(matched_sources)
        resonance_bonus = 1.0 + 0.55 * max(0, len(matched_sources) - 1)
        track_bonus = 1.1 if item.tracks else 0.8
        item.score = norm_velocity * resonance_bonus * track_bonus

    # Ensure balanced representation across all configured tracks
    all_ranked = sorted(items, key=lambda x: x.score, reverse=True)
    selected: List[TopicItem] = []
    seen_uids: Set[str] = set()

    track_ids = list(tracks_cfg.keys())
    per_track_quota = max(4, top_n // max(1, len(track_ids)))

    for tid in track_ids:
        count = 0
        for item in all_ranked:
            if item.uid in seen_uids:
                continue
            if tid in item.tracks:
                selected.append(item)
                seen_uids.add(item.uid)
                count += 1
                if count >= per_track_quota:
                    break

    for item in all_ranked:
        if len(selected) >= top_n:
            break
        if item.uid not in seen_uids:
            selected.append(item)
            seen_uids.add(item.uid)

    selected.sort(key=lambda x: x.score, reverse=True)
    return selected[:top_n]
