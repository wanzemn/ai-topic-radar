from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any, Dict, List

from ..models import TopicItem
from .base import BaseFetcher, classify_tracks, make_http_client

VIDEO_TAGS = {
    "text-to-video",
    "image-to-video",
    "video-to-video",
    "text-to-image",
    "image-to-image",
    "text-to-speech",
    "audio-to-audio",
}


def _parse_iso(raw: str) -> datetime:
    if not raw:
        return datetime.now(timezone.utc)
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return datetime.now(timezone.utc)


class HuggingFaceFetcher(BaseFetcher):
    """Fetch Daily Papers, trending models, and trending Spaces from Hugging Face."""

    name = "huggingface"

    def fetch(self) -> List[TopicItem]:
        hf_cfg = self.config.get("huggingface", {})
        if not hf_cfg.get("enabled", True):
            return []

        token = os.getenv("HF_TOKEN", "").strip()
        headers: Dict[str, str] = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"

        items: Dict[str, TopicItem] = {}
        with make_http_client(timeout=20.0, headers=headers) as client:
            for item in self._fetch_daily_papers(client, int(hf_cfg.get("daily_papers_limit", 20))):
                items[item.uid] = item

            for item in self._fetch_models(client, int(hf_cfg.get("trending_models_limit", 25))):
                items[item.uid] = item

            for tag in hf_cfg.get("video_pipeline_tags", []):
                for item in self._fetch_models(client, 10, pipeline_tag=tag):
                    items[item.uid] = item

            for item in self._fetch_spaces(client, int(hf_cfg.get("trending_spaces_limit", 20))):
                items[item.uid] = item

        return list(items.values())

    def _fetch_daily_papers(self, client: Any, limit: int) -> List[TopicItem]:
        try:
            resp = client.get("https://huggingface.co/api/daily_papers")
            resp.raise_for_status()
            rows = resp.json()
        except Exception as exc:
            print(f"[huggingface] daily_papers failed: {exc}")
            return []

        results: List[TopicItem] = []
        for entry in rows[:limit]:
            paper = entry.get("paper") or {}
            pid = paper.get("id") or entry.get("id") or ""
            title = (paper.get("title") or entry.get("title") or "").strip()
            if not pid or not title:
                continue
            summary = (paper.get("summary") or entry.get("summary") or "").strip()
            upvotes = float(paper.get("upvotes") or entry.get("upvotes") or 0)
            comments_cnt = float(entry.get("numComments") or 0)
            pub = _parse_iso(entry.get("publishedAt") or paper.get("publishedAt") or "")
            author = (entry.get("submittedBy") or {}).get("fullname") or (
                entry.get("submittedBy") or {}
            ).get("name", "")
            tracks = classify_tracks(f"{title} {summary}", self.tracks_cfg, default_tracks=["ai_news"])
            results.append(
                TopicItem(
                    uid=f"hf:paper:{pid}",
                    source="huggingface",
                    title=f"[Paper] {title}",
                    url=f"https://huggingface.co/papers/{pid}",
                    published_at=pub,
                    author=author,
                    summary=summary,
                    tracks=tracks,
                    tags=["paper", "daily-papers"],
                    metrics={"upvotes": upvotes, "comments": comments_cnt},
                    canonical_key=title.lower(),
                )
            )
        return results

    def _fetch_models(
        self, client: Any, limit: int, pipeline_tag: str = ""
    ) -> List[TopicItem]:
        params: Dict[str, Any] = {
            "sort": "trendingScore",
            "direction": "-1",
            "limit": limit,
        }
        if pipeline_tag:
            params["pipeline_tag"] = pipeline_tag

        try:
            resp = client.get("https://huggingface.co/api/models", params=params)
            if resp.status_code == 400:
                params["sort"] = "likes"
                resp = client.get("https://huggingface.co/api/models", params=params)
            resp.raise_for_status()
            rows = resp.json()
        except Exception as exc:
            print(f"[huggingface] models ({pipeline_tag or 'trending'}) failed: {exc}")
            return []

        results: List[TopicItem] = []
        for m in rows:
            mid = m.get("id") or m.get("modelId") or ""
            if not mid:
                continue
            ptag = m.get("pipeline_tag") or pipeline_tag or ""
            tags = [str(t).lower() for t in (m.get("tags") or [])[:8]]
            defaults = ["ai_video"] if ptag in VIDEO_TAGS else ["ai_dev"]
            tracks = classify_tracks(
                f"{mid} {ptag} {' '.join(tags)}", self.tracks_cfg, default_tracks=defaults
            )
            pub = _parse_iso(m.get("lastModified") or m.get("createdAt") or "")
            results.append(
                TopicItem(
                    uid=f"hf:model:{mid.lower()}",
                    source="huggingface",
                    title=f"[Model] {mid}",
                    url=f"https://huggingface.co/{mid}",
                    published_at=pub,
                    author=mid.split("/")[0] if "/" in mid else "",
                    summary=f"Pipeline: {ptag or 'general'} | Tags: {', '.join(tags[:6])}",
                    tracks=tracks,
                    tags=[t for t in [ptag, "model"] if t] + tags[:4],
                    metrics={
                        "likes": float(m.get("likes") or 0),
                        "downloads": float(m.get("downloads") or 0),
                        "trending_score": float(m.get("trendingScore") or 0),
                    },
                    canonical_key=mid.split("/")[-1].lower(),
                )
            )
        return results

    def _fetch_spaces(self, client: Any, limit: int) -> List[TopicItem]:
        params: Dict[str, Any] = {"sort": "trendingScore", "direction": "-1", "limit": limit}
        try:
            resp = client.get("https://huggingface.co/api/spaces", params=params)
            if resp.status_code == 400:
                params["sort"] = "likes"
                resp = client.get("https://huggingface.co/api/spaces", params=params)
            resp.raise_for_status()
            rows = resp.json()
        except Exception as exc:
            print(f"[huggingface] spaces failed: {exc}")
            return []

        results: List[TopicItem] = []
        for sp in rows:
            sid = sp.get("id") or ""
            if not sid:
                continue
            card = sp.get("cardData") or {}
            title = card.get("title") or sid
            short_desc = card.get("short_description") or ""
            tags = [str(t).lower() for t in (sp.get("tags") or [])[:8]]
            tracks = classify_tracks(
                f"{sid} {title} {short_desc} {' '.join(tags)}",
                self.tracks_cfg,
                default_tracks=["opensource_tools"],
            )
            pub = _parse_iso(sp.get("lastModified") or sp.get("createdAt") or "")
            results.append(
                TopicItem(
                    uid=f"hf:space:{sid.lower()}",
                    source="huggingface",
                    title=f"[Space] {sid}",
                    url=f"https://huggingface.co/spaces/{sid}",
                    published_at=pub,
                    author=sid.split("/")[0] if "/" in sid else "",
                    summary=short_desc or f"Interactive Space: {title}",
                    tracks=tracks,
                    tags=["space"] + tags[:5],
                    metrics={
                        "likes": float(sp.get("likes") or 0),
                        "trending_score": float(sp.get("trendingScore") or 0),
                    },
                    canonical_key=sid.split("/")[-1].lower(),
                )
            )
        return results
