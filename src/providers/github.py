from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

from bs4 import BeautifulSoup

from ..models import TopicItem
from .base import BaseFetcher, classify_tracks, make_http_client, parse_int_abbrev


class GitHubFetcher(BaseFetcher):
    """Fetch trending and fast-rising repositories from GitHub."""

    name = "github"

    def fetch(self) -> List[TopicItem]:
        gh_cfg = self.config.get("github", {})
        if not gh_cfg.get("enabled", True):
            return []

        token = os.getenv("GITHUB_TOKEN", "").strip()
        headers = {"Accept": "application/vnd.github+json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"

        items_by_uid: Dict[str, TopicItem] = {}
        with make_http_client(timeout=20.0, headers=headers) as client:
            for lang in gh_cfg.get("trending_languages", [""]):
                for item in self._fetch_trending(client, lang):
                    items_by_uid[item.uid] = item

            lookback = int(gh_cfg.get("search_lookback_days", 7))
            min_stars = int(gh_cfg.get("min_stars", 50))
            for q_cfg in gh_cfg.get("search_queries", []):
                query = q_cfg.get("query", "")
                track = q_cfg.get("track", "")
                if not query:
                    continue
                for item in self._fetch_search(client, query, track, lookback, min_stars):
                    if item.uid in items_by_uid:
                        existing = items_by_uid[item.uid]
                        for t in item.tracks:
                            if t not in existing.tracks:
                                existing.tracks.append(t)
                        if not existing.summary and item.summary:
                            existing.summary = item.summary
                        existing.metrics.update({k: v for k, v in item.metrics.items() if v})
                    else:
                        items_by_uid[item.uid] = item

            readme_top_n = int(gh_cfg.get("fetch_readme_top_n", 15))
            ranked = sorted(
                items_by_uid.values(),
                key=lambda x: (
                    x.metrics.get("stars_today", 0) * 5 + x.metrics.get("stars", 0)
                ),
                reverse=True,
            )
            for item in ranked[:readme_top_n]:
                readme = self._fetch_readme_excerpt(client, item.extra.get("full_name", ""))
                if readme:
                    desc = item.summary.strip()
                    item.summary = f"{desc}\n\n[README 摘要]\n{readme}" if desc else readme

        return list(items_by_uid.values())

    def _fetch_trending(self, client: Any, language: str) -> List[TopicItem]:
        url = "https://github.com/trending"
        if language:
            url = f"{url}/{language}"
        try:
            resp = client.get(url, params={"since": "daily"})
            resp.raise_for_status()
        except Exception as exc:
            print(f"[github] trending ({language or 'all'}) failed: {exc}")
            return []

        soup = BeautifulSoup(resp.text, "html.parser")
        now = datetime.now(timezone.utc)
        results: List[TopicItem] = []

        for article in soup.select("article.Box-row"):
            h2_a = article.select_one("h2 a")
            if not h2_a or not h2_a.get("href"):
                continue
            full_name = h2_a["href"].strip("/")
            repo_url = f"https://github.com/{full_name}"
            desc_el = article.select_one("p")
            desc = desc_el.get_text(" ", strip=True) if desc_el else ""

            lang_el = article.select_one('[itemprop="programmingLanguage"]')
            prog_lang = lang_el.get_text(strip=True) if lang_el else ""

            stars_total = 0
            star_link = article.select_one(f'a[href="/{full_name}/stargazers"]')
            if star_link:
                stars_total = parse_int_abbrev(star_link.get_text(strip=True))

            stars_today = 0
            today_span = article.select_one("span.d-inline-block.float-sm-right")
            if today_span:
                m = re.search(r"([\d,]+)\s+stars?\s+today", today_span.get_text(" ", strip=True), re.I)
                if m:
                    stars_today = parse_int_abbrev(m.group(1))

            tracks = classify_tracks(
                f"{full_name} {desc} {prog_lang}",
                self.tracks_cfg,
                default_tracks=["opensource_tools"],
            )
            tags = [t for t in [prog_lang.lower(), "trending"] if t]
            results.append(
                TopicItem(
                    uid=f"github:{full_name.lower()}",
                    source="github",
                    title=full_name,
                    url=repo_url,
                    published_at=now,
                    author=full_name.split("/")[0],
                    summary=desc,
                    tracks=tracks,
                    tags=tags,
                    metrics={"stars": float(stars_total), "stars_today": float(stars_today)},
                    extra={"full_name": full_name, "language": prog_lang},
                    canonical_key=full_name.lower(),
                )
            )
        return results

    def _fetch_search(
        self, client: Any, query: str, default_track: str, lookback_days: int, min_stars: int
    ) -> List[TopicItem]:
        since_date = (datetime.now(timezone.utc) - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
        q = f"({query}) created:>={since_date} stars:>={min_stars}"
        try:
            resp = client.get(
                "https://api.github.com/search/repositories",
                params={"q": q, "sort": "stars", "order": "desc", "per_page": 15},
            )
            if resp.status_code in (403, 429):
                print(f"[github] search rate-limited ({resp.status_code}); consider setting GITHUB_TOKEN")
                return []
            resp.raise_for_status()
            payload = resp.json()
        except Exception as exc:
            print(f"[github] search ({query}) failed: {exc}")
            return []

        results: List[TopicItem] = []
        for repo in payload.get("items", []):
            full_name = repo.get("full_name", "")
            if not full_name:
                continue
            desc = repo.get("description") or ""
            topics = repo.get("topics") or []
            lang = repo.get("language") or ""
            created_raw = repo.get("created_at") or datetime.now(timezone.utc).isoformat()
            pub = datetime.fromisoformat(created_raw.replace("Z", "+00:00"))
            defaults = [default_track] if default_track else []
            tracks = classify_tracks(
                f"{full_name} {desc} {' '.join(topics)}",
                self.tracks_cfg,
                default_tracks=defaults,
            )
            results.append(
                TopicItem(
                    uid=f"github:{full_name.lower()}",
                    source="github",
                    title=full_name,
                    url=repo.get("html_url", f"https://github.com/{full_name}"),
                    published_at=pub,
                    author=(repo.get("owner") or {}).get("login", ""),
                    summary=desc,
                    tracks=tracks,
                    tags=[str(t).lower() for t in topics[:6]] + ([lang.lower()] if lang else []),
                    metrics={
                        "stars": float(repo.get("stargazers_count", 0)),
                        "forks": float(repo.get("forks_count", 0)),
                    },
                    extra={"full_name": full_name, "language": lang},
                    canonical_key=full_name.lower(),
                )
            )
        return results

    def _fetch_readme_excerpt(self, client: Any, full_name: str) -> str:
        if not full_name:
            return ""
        try:
            resp = client.get(
                f"https://api.github.com/repos/{full_name}/readme",
                headers={"Accept": "application/vnd.github.raw+json"},
            )
            if resp.status_code != 200:
                return ""
            text = resp.text
            # Strip HTML tags and markdown image badges to keep signal dense
            text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
            text = re.sub(r"<[^>]+>", " ", text)
            text = re.sub(r"\n{3,}", "\n\n", text)
            return text.strip()[:1400]
        except Exception:
            return ""
