from __future__ import annotations

import os
import re
import time
from calendar import timegm
from datetime import datetime, timezone
from typing import Any, Dict, List

import feedparser

from ..models import TopicItem
from .base import BaseFetcher, classify_tracks, make_http_client


class RedditFetcher(BaseFetcher):
    """Fetch trending posts and top comments from configured subreddits."""

    name = "reddit"

    def fetch(self) -> List[TopicItem]:
        rd_cfg = self.config.get("reddit", {})
        if not rd_cfg.get("enabled", True):
            return []

        client_id = os.getenv("REDDIT_CLIENT_ID", "").strip()
        client_secret = os.getenv("REDDIT_CLIENT_SECRET", "").strip()
        user_agent = os.getenv(
            "REDDIT_USER_AGENT", "ai-topic-radar/0.1 (personal topic research)"
        ).strip()

        if client_id and client_secret:
            items = self._fetch_via_praw(rd_cfg, client_id, client_secret, user_agent)
            if items is not None:
                return items

        return self._fetch_via_public(rd_cfg, user_agent)

    def _fetch_via_praw(
        self, rd_cfg: Dict[str, Any], client_id: str, client_secret: str, user_agent: str
    ) -> List[TopicItem] | None:
        try:
            import praw
        except ImportError:
            return None

        try:
            reddit = praw.Reddit(
                client_id=client_id,
                client_secret=client_secret,
                user_agent=user_agent,
            )
            limit = int(rd_cfg.get("limit_per_sub", 12))
            time_filter = rd_cfg.get("time_filter", "day")
            comments_top_n = int(rd_cfg.get("fetch_comments_top_n", 12))

            items: Dict[str, TopicItem] = {}
            for sub_cfg in rd_cfg.get("subreddits", []):
                sub_name = sub_cfg.get("name", "")
                default_track = sub_cfg.get("track", "")
                if not sub_name:
                    continue
                subreddit = reddit.subreddit(sub_name)
                for post in subreddit.top(time_filter=time_filter, limit=limit):
                    uid = f"reddit:{post.id}"
                    pub = datetime.fromtimestamp(post.created_utc, tz=timezone.utc)
                    defaults = [default_track] if default_track else []
                    body = (post.selftext or "")[:1200]
                    tracks = classify_tracks(
                        f"{post.title} {body} {sub_name}",
                        self.tracks_cfg,
                        default_tracks=defaults,
                    )
                    comments: List[str] = []
                    if len(items) < comments_top_n:
                        try:
                            post.comment_sort = "top"
                            post.comments.replace_more(limit=0)
                            for c in post.comments[:4]:
                                c_body = getattr(c, "body", "").strip()
                                if c_body and c_body != "[deleted]":
                                    comments.append(c_body[:400])
                        except Exception:
                            pass
                    items[uid] = TopicItem(
                        uid=uid,
                        source="reddit",
                        title=f"[r/{sub_name}] {post.title}",
                        url=f"https://www.reddit.com{post.permalink}",
                        published_at=pub,
                        author=str(post.author or ""),
                        summary=body or f"External link: {post.url}",
                        tracks=tracks,
                        tags=[sub_name.lower()],
                        metrics={
                            "upvotes": float(post.score or 0),
                            "comments": float(post.num_comments or 0),
                            "upvote_ratio": float(post.upvote_ratio or 0),
                        },
                        comments=comments,
                        extra={"subreddit": sub_name, "external_url": post.url},
                        canonical_key=post.title.lower(),
                    )
            return list(items.values())
        except Exception as exc:
            print(f"[reddit] PRAW failed, falling back to public endpoints: {exc}")
            return None

    def _fetch_via_public(self, rd_cfg: Dict[str, Any], user_agent: str) -> List[TopicItem]:
        limit = int(rd_cfg.get("limit_per_sub", 12))
        time_filter = rd_cfg.get("time_filter", "day")
        comments_top_n = int(rd_cfg.get("fetch_comments_top_n", 12))
        items: Dict[str, TopicItem] = {}

        with make_http_client(timeout=20.0, headers={"User-Agent": user_agent}) as client:
            for sub_cfg in rd_cfg.get("subreddits", []):
                sub_name = sub_cfg.get("name", "")
                default_track = sub_cfg.get("track", "")
                if not sub_name:
                    continue

                fetched, blocked = self._fetch_sub_json(
                    client, sub_name, default_track, time_filter, limit
                )
                if blocked:
                    print(
                        "[reddit] Reddit blocked unauthenticated requests (403/429). "
                        "Configure free REDDIT_CLIENT_ID & REDDIT_CLIENT_SECRET in .env to enable Reddit."
                    )
                    return []
                if not fetched:
                    fetched, blocked_rss = self._fetch_sub_rss(
                        client, sub_name, default_track, time_filter, limit
                    )
                    if blocked_rss:
                        print(
                            "[reddit] Reddit RSS rate-limited (403/429). "
                            "Configure free REDDIT_CLIENT_ID & REDDIT_CLIENT_SECRET in .env to enable Reddit."
                        )
                        return []
                for item in fetched:
                    items[item.uid] = item
                time.sleep(0.5)

            # Enrich top items with top comments via public JSON
            ranked = sorted(
                items.values(),
                key=lambda x: x.metrics.get("upvotes", 0) + x.metrics.get("comments", 0) * 2,
                reverse=True,
            )
            for item in ranked[:comments_top_n]:
                post_id = item.extra.get("post_id", "")
                sub_name = item.extra.get("subreddit", "")
                if post_id and sub_name:
                    item.comments = self._fetch_public_comments(client, sub_name, post_id)
                    time.sleep(0.4)

        return list(items.values())

    def _fetch_sub_json(
        self, client: Any, sub_name: str, default_track: str, time_filter: str, limit: int
    ) -> tuple[List[TopicItem], bool]:
        url = f"https://www.reddit.com/r/{sub_name}/top.json"
        try:
            resp = client.get(url, params={"t": time_filter, "limit": limit})
            if resp.status_code in (403, 429):
                return [], True
            resp.raise_for_status()
            children = (resp.json().get("data") or {}).get("children") or []
        except Exception as exc:
            print(f"[reddit] r/{sub_name} JSON failed: {exc}")
            return [], False

        results: List[TopicItem] = []
        for child in children:
            data = child.get("data") or {}
            pid = data.get("id") or ""
            title = (data.get("title") or "").strip()
            if not pid or not title:
                continue
            pub = datetime.fromtimestamp(float(data.get("created_utc") or 0), tz=timezone.utc)
            selftext = (data.get("selftext") or "").strip()[:1200]
            ext_url = data.get("url") or ""
            defaults = [default_track] if default_track else []
            tracks = classify_tracks(
                f"{title} {selftext} {sub_name}",
                self.tracks_cfg,
                default_tracks=defaults,
            )
            results.append(
                TopicItem(
                    uid=f"reddit:{pid}",
                    source="reddit",
                    title=f"[r/{sub_name}] {title}",
                    url=f"https://www.reddit.com{data.get('permalink', '')}",
                    published_at=pub,
                    author=data.get("author") or "",
                    summary=selftext or (f"External link: {ext_url}" if ext_url else ""),
                    tracks=tracks,
                    tags=[sub_name.lower()],
                    metrics={
                        "upvotes": float(data.get("score") or 0),
                        "comments": float(data.get("num_comments") or 0),
                        "upvote_ratio": float(data.get("upvote_ratio") or 0),
                    },
                    extra={"subreddit": sub_name, "post_id": pid, "external_url": ext_url},
                    canonical_key=title.lower(),
                )
            )
        return results, False

    def _fetch_sub_rss(
        self, client: Any, sub_name: str, default_track: str, time_filter: str, limit: int
    ) -> tuple[List[TopicItem], bool]:
        url = f"https://www.reddit.com/r/{sub_name}/top/.rss"
        try:
            resp = client.get(url, params={"t": time_filter})
            if resp.status_code in (403, 429):
                return [], True
            resp.raise_for_status()
            feed = feedparser.parse(resp.text)
        except Exception as exc:
            print(f"[reddit] r/{sub_name} RSS failed: {exc}")
            return [], False

        results: List[TopicItem] = []
        for entry in feed.entries[:limit]:
            link = entry.get("link") or ""
            title = (entry.get("title") or "").strip()
            if not link or not title:
                continue
            m = re.search(r"/comments/([a-z0-9]+)/", link)
            pid = m.group(1) if m else link
            pub_struct = entry.get("updated_parsed") or entry.get("published_parsed")
            pub = (
                datetime.fromtimestamp(timegm(pub_struct), tz=timezone.utc)
                if pub_struct
                else datetime.now(timezone.utc)
            )
            raw_summary = re.sub(r"<[^>]+>", " ", entry.get("summary") or "")
            raw_summary = re.sub(r"\s+", " ", raw_summary).strip()[:1000]
            defaults = [default_track] if default_track else []
            tracks = classify_tracks(
                f"{title} {raw_summary} {sub_name}",
                self.tracks_cfg,
                default_tracks=defaults,
            )
            results.append(
                TopicItem(
                    uid=f"reddit:{pid}",
                    source="reddit",
                    title=f"[r/{sub_name}] {title}",
                    url=link,
                    published_at=pub,
                    author=entry.get("author") or "",
                    summary=raw_summary,
                    tracks=tracks,
                    tags=[sub_name.lower(), "rss"],
                    metrics={"upvotes": 10.0},
                    extra={"subreddit": sub_name, "post_id": pid},
                    canonical_key=title.lower(),
                )
            )
        return results, False

    def _fetch_public_comments(
        self, client: Any, sub_name: str, post_id: str
    ) -> List[str]:
        try:
            resp = client.get(
                f"https://www.reddit.com/r/{sub_name}/comments/{post_id}.json",
                params={"limit": 5, "sort": "top"},
            )
            if resp.status_code != 200:
                return []
            data = resp.json()
            if not isinstance(data, list) or len(data) < 2:
                return []
            comments_raw = (data[1].get("data") or {}).get("children") or []
            out: List[str] = []
            for c in comments_raw:
                body = ((c.get("data") or {}).get("body") or "").strip()
                if body and body not in ("[deleted]", "[removed]"):
                    out.append(body[:400])
                if len(out) >= 4:
                    break
            return out
        except Exception:
            return []
