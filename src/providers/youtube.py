from __future__ import annotations

import os
import re
from calendar import timegm
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import feedparser

from ..models import TopicItem
from .base import BaseFetcher, classify_tracks, make_http_client

CHANNEL_ID_RE = re.compile(r"UC[A-Za-z0-9_-]{22}")


def resolve_channel_id(client: Any, handle_or_url: str) -> Optional[str]:
    """Resolve a YouTube @handle or channel URL to its UC... channel ID."""
    target = handle_or_url.strip()
    if not target:
        return None
    if CHANNEL_ID_RE.fullmatch(target):
        return target
    if not target.startswith("http"):
        target = f"https://www.youtube.com/{target.lstrip('/')}"
    try:
        resp = client.get(target)
        resp.raise_for_status()
        # Look for canonical link or JSON channelId in HTML
        for pattern in (
            r'<link[^>]+rel="canonical"[^>]+href="https://www\.youtube\.com/channel/(UC[A-Za-z0-9_-]{22})"',
            r'<meta[^>]+itemprop="identifier"[^>]+content="(UC[A-Za-z0-9_-]{22})"',
            r'"channelId"\s*:\s*"(UC[A-Za-z0-9_-]{22})"',
            r'"externalId"\s*:\s*"(UC[A-Za-z0-9_-]{22})"',
        ):
            m = re.search(pattern, resp.text)
            if m:
                return m.group(1)
    except Exception as exc:
        print(f"[youtube] resolve_channel_id ({handle_or_url}) failed: {exc}")
    return None


def fetch_transcript_excerpt(video_id: str, max_chars: int = 1500) -> str:
    """Fetch public YouTube subtitles if available, supporting v0.6 and v1.x APIs."""
    if not video_id:
        return ""
    try:
        from youtube_transcript_api import YouTubeTranscriptApi
    except ImportError:
        return ""

    langs = ["zh-Hans", "zh-CN", "zh", "en", "en-US"]
    try:
        if hasattr(YouTubeTranscriptApi, "get_transcript"):
            snippets = YouTubeTranscriptApi.get_transcript(video_id, languages=langs)
            text = " ".join(s.get("text", "") for s in snippets)
        else:
            api = YouTubeTranscriptApi()
            fetched = api.fetch(video_id, languages=langs)
            text = " ".join(getattr(s, "text", "") for s in fetched)
        text = re.sub(r"\s+", " ", text).strip()
        return text[:max_chars]
    except Exception:
        return ""


class YouTubeFetcher(BaseFetcher):
    """Fetch latest videos via free channel RSS feeds and optional Data API v3 search."""

    name = "youtube"

    def fetch(self) -> List[TopicItem]:
        yt_cfg = self.config.get("youtube", {})
        if not yt_cfg.get("enabled", True):
            return []

        lookback_hours = int(yt_cfg.get("lookback_hours", 72))
        cutoff = datetime.now(timezone.utc) - timedelta(hours=lookback_hours)
        max_per_channel = int(yt_cfg.get("max_per_channel", 5))
        items: Dict[str, TopicItem] = {}

        with make_http_client(timeout=20.0) as client:
            for ch in yt_cfg.get("channels", []):
                cid = (ch.get("channel_id") or "").strip()
                handle = (ch.get("handle") or "").strip()
                if not cid and handle:
                    cid = resolve_channel_id(client, handle) or ""
                if not cid:
                    print(f"[youtube] skipped channel {ch.get('name') or handle}: missing channel_id")
                    continue
                for item in self._fetch_channel_rss(
                    client,
                    cid,
                    ch.get("name") or handle,
                    ch.get("track", ""),
                    cutoff,
                    max_per_channel,
                ):
                    items[item.uid] = item

            api_key = os.getenv("YOUTUBE_API_KEY", "").strip()
            if api_key:
                for q_cfg in yt_cfg.get("api_search_queries", []):
                    query = q_cfg.get("query", "")
                    if not query:
                        continue
                    for item in self._fetch_api_search(
                        client, api_key, query, q_cfg.get("track", ""), cutoff
                    ):
                        items[item.uid] = item

        # Enrich top N videos with transcript excerpts
        top_n = int(yt_cfg.get("fetch_transcript_top_n", 6))
        ranked = sorted(
            items.values(),
            key=lambda x: (x.metrics.get("views", 0), x.published_at.timestamp()),
            reverse=True,
        )
        for item in ranked[:top_n]:
            vid = item.extra.get("video_id", "")
            transcript = fetch_transcript_excerpt(vid)
            if transcript:
                item.summary = (
                    f"{item.summary}\n\n[字幕摘要]\n{transcript}"
                    if item.summary
                    else f"[字幕摘要]\n{transcript}"
                )

        return list(items.values())

    def _fetch_channel_rss(
        self,
        client: Any,
        channel_id: str,
        channel_name: str,
        default_track: str,
        cutoff: datetime,
        max_items: int,
    ) -> List[TopicItem]:
        rss_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
        try:
            resp = client.get(rss_url)
            resp.raise_for_status()
            feed = feedparser.parse(resp.text)
        except Exception as exc:
            print(f"[youtube] RSS ({channel_name}) failed: {exc}")
            return []

        results: List[TopicItem] = []
        for entry in feed.entries[:max_items]:
            pub_struct = entry.get("published_parsed") or entry.get("updated_parsed")
            pub = (
                datetime.fromtimestamp(timegm(pub_struct), tz=timezone.utc)
                if pub_struct
                else datetime.now(timezone.utc)
            )
            if pub < cutoff:
                continue
            vid = entry.get("yt_videoid") or ""
            link = entry.get("link") or f"https://www.youtube.com/watch?v={vid}"
            title = (entry.get("title") or "").strip()
            desc = (entry.get("summary") or "").strip()
            views = 0.0
            media_stats = entry.get("media_statistics") or {}
            if isinstance(media_stats, dict) and media_stats.get("views"):
                try:
                    views = float(media_stats["views"])
                except ValueError:
                    views = 0.0

            defaults = [default_track] if default_track else []
            tracks = classify_tracks(f"{title} {desc}", self.tracks_cfg, default_tracks=defaults)
            results.append(
                TopicItem(
                    uid=f"youtube:{vid or link}",
                    source="youtube",
                    title=title,
                    url=link,
                    published_at=pub,
                    author=entry.get("author") or channel_name,
                    summary=desc[:1000],
                    tracks=tracks,
                    tags=["youtube", "video"],
                    metrics={"views": views},
                    extra={"video_id": vid, "channel_id": channel_id},
                    canonical_key=title.lower(),
                )
            )
        return results

    def _fetch_api_search(
        self,
        client: Any,
        api_key: str,
        query: str,
        default_track: str,
        cutoff: datetime,
    ) -> List[TopicItem]:
        try:
            resp = client.get(
                "https://www.googleapis.com/youtube/v3/search",
                params={
                    "part": "snippet",
                    "q": query,
                    "type": "video",
                    "order": "viewCount",
                    "publishedAfter": cutoff.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "maxResults": 8,
                    "key": api_key,
                },
            )
            resp.raise_for_status()
            search_rows = resp.json().get("items", [])
        except Exception as exc:
            print(f"[youtube] API search ({query}) failed: {exc}")
            return []

        video_ids = [
            (row.get("id") or {}).get("videoId")
            for row in search_rows
            if (row.get("id") or {}).get("videoId")
        ]
        stats_map: Dict[str, Dict[str, float]] = {}
        if video_ids:
            try:
                v_resp = client.get(
                    "https://www.googleapis.com/youtube/v3/videos",
                    params={"part": "statistics", "id": ",".join(video_ids), "key": api_key},
                )
                v_resp.raise_for_status()
                for v in v_resp.json().get("items", []):
                    st = v.get("statistics") or {}
                    stats_map[v["id"]] = {
                        "views": float(st.get("viewCount") or 0),
                        "likes": float(st.get("likeCount") or 0),
                        "comments": float(st.get("commentCount") or 0),
                    }
            except Exception:
                pass

        results: List[TopicItem] = []
        for row in search_rows:
            vid = (row.get("id") or {}).get("videoId") or ""
            snippet = row.get("snippet") or {}
            if not vid:
                continue
            title = snippet.get("title") or ""
            desc = snippet.get("description") or ""
            pub_raw = snippet.get("publishedAt") or ""
            pub = (
                datetime.fromisoformat(pub_raw.replace("Z", "+00:00"))
                if pub_raw
                else datetime.now(timezone.utc)
            )
            defaults = [default_track] if default_track else []
            tracks = classify_tracks(f"{title} {desc}", self.tracks_cfg, default_tracks=defaults)
            results.append(
                TopicItem(
                    uid=f"youtube:{vid}",
                    source="youtube",
                    title=title,
                    url=f"https://www.youtube.com/watch?v={vid}",
                    published_at=pub,
                    author=snippet.get("channelTitle") or "",
                    summary=desc[:1000],
                    tracks=tracks,
                    tags=["youtube", "search"],
                    metrics=stats_map.get(vid, {"views": 0.0}),
                    extra={"video_id": vid},
                    canonical_key=title.lower(),
                )
            )
        return results
