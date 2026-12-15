from __future__ import annotations

import os
import re
import time
from calendar import timegm
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin

import feedparser
import httpx
from bs4 import BeautifulSoup

from .models import SourceHealth, WatchEvent
from .state import canonicalize_url, extract_event_entities

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

QUANT_SKIP_RE = re.compile(
    r"(?:[-_](?:gguf|awq|gptq|exl2|mlx|bnb[-_]?4bit|bnb[-_]?8bit|int4|int8)|\.gguf)$",
    re.I,
)
FAMILY_SUFFIX_RE = re.compile(
    r"[-_](?:fp8|bf16|fp16|base|instruct|chat|it|pt|thinking|distill|preview|sft|rl|v\d+)$",
    re.I,
)
SEMVER_RE = re.compile(r"(?:^|[^0-9])v?(\d+)\.(\d+)(?:\.(\d+))?(?=$|[^0-9])")
DATE_ISO_RE = re.compile(r"(20\d{2})[-/年.](\d{1,2})[-/月.](\d{1,2})")
DATE_EN_RE = re.compile(
    r"\b(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
    r"Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
    r"\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(20\d{2})\b",
    re.I,
)
MONTH_MAP = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}


def make_watch_client(
    timeout: float = 12.0,
    headers: Optional[Dict[str, str]] = None,
    direct: bool = False,
) -> httpx.Client:
    merged = {"User-Agent": BROWSER_UA}
    if headers:
        merged.update(headers)
    t = httpx.Timeout(connect=min(6.0, timeout), read=timeout, write=8.0, pool=8.0)
    return httpx.Client(
        timeout=t,
        follow_redirects=True,
        headers=merged,
        trust_env=not direct,
    )


def _clean_html(raw: str, max_len: int = 420) -> str:
    if not raw:
        return ""
    if "<" in raw and ">" in raw:
        text = BeautifulSoup(raw, "html.parser").get_text(" ", strip=True)
    else:
        text = raw
    text = re.sub(r"[\u200b\u200c\u200d\ufeff]", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_len]


def _parse_iso(raw: str) -> Optional[datetime]:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _parse_date_from_text(text: str) -> Optional[datetime]:
    if not text:
        return None
    m_iso = DATE_ISO_RE.search(text)
    if m_iso:
        try:
            y, mo, d = int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3))
            if 1 <= mo <= 12 and 1 <= d <= 31:
                return datetime(y, mo, d, 12, 0, tzinfo=timezone.utc)
        except ValueError:
            pass
    m_en = DATE_EN_RE.search(text)
    if m_en:
        try:
            mo = MONTH_MAP[m_en.group(1)[:3].lower()]
            d = int(m_en.group(2))
            y = int(m_en.group(3))
            return datetime(y, mo, d, 12, 0, tzinfo=timezone.utc)
        except (KeyError, ValueError):
            pass
    return None


def _matches_keywords(text: str, keywords: List[str]) -> bool:
    if not keywords:
        return True
    hay = text.lower()
    for kw in keywords:
        k = kw.lower().strip()
        if not k:
            continue
        pat = r"\b" + re.escape(k) + r"\b" if k.isalnum() else re.escape(k)
        if re.search(pat, hay):
            return True
    return False


def _is_minor_or_major_release(tag: str, body: str = "") -> bool:
    """Filter out noisy daily patch bumps (x.y.z where z > 0) for rapid-release tools."""
    t = (tag or "").strip()
    if not t:
        return True
    m = SEMVER_RE.search(t)
    if m:
        patch = m.group(3)
        return patch is None or int(patch) == 0
    # Rolling tags like 'v2' often embed actual semver in first line of release body (e.g. '## [2.50.12]')
    first_line = (body or "").splitlines()[0] if body else ""
    m_body = SEMVER_RE.search(first_line)
    if m_body and m_body.group(3) is not None:
        return int(m_body.group(3)) == 0
    return True


def _model_family_key(org: str, model_name: str) -> str:
    base = model_name.lower().strip()
    for _ in range(3):
        stripped = FAMILY_SUFFIX_RE.sub("", base)
        if stripped == base:
            break
        base = stripped
    return f"{org.lower()}:{base}"


def _group_model_events(events: List[WatchEvent]) -> List[WatchEvent]:
    """Merge sibling model variants from the same org/family into one alert card."""
    groups: Dict[str, List[WatchEvent]] = {}
    order: List[str] = []
    for ev in events:
        org = ev.metrics.get("org", ev.source_name)
        raw_name = ev.metrics.get("model_name", ev.title)
        key = _model_family_key(str(org), str(raw_name))
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(ev)

    merged: List[WatchEvent] = []
    for key in order:
        bucket = groups[key]
        if len(bucket) == 1:
            merged.append(bucket[0])
            continue
        # Prefer shortest canonical model name (e.g. Qwen4-35B over Qwen4-35B-FP8)
        bucket.sort(key=lambda e: (len(str(e.metrics.get("model_name", e.title))), -e.published_at.timestamp()))
        primary = bucket[0]
        siblings = bucket[1:]
        primary.related_links = [
            {"title": str(s.metrics.get("model_name", s.title)), "url": s.url}
            for s in siblings
        ]
        sibling_names = ", ".join(str(s.metrics.get("model_name", s.title)) for s in siblings[:4])
        extra_note = f"同批上线共 {len(bucket)} 个版本（含 {sibling_names}）。"
        primary.summary = f"{extra_note} {primary.summary}".strip()
        merged.append(primary)
    return merged


# ---------------------------------------------------------------------------
# 1. Official RSS / Atom Blogs & Newsrooms
# ---------------------------------------------------------------------------
def fetch_rss_feed(feed_cfg: Dict[str, Any]) -> Tuple[List[WatchEvent], SourceHealth]:
    name = feed_cfg.get("name", "RSS")
    url = feed_cfg.get("url", "")
    track = feed_cfg.get("track", "ai_news")
    priority = feed_cfg.get("priority", "P0")
    direct = bool(feed_cfg.get("direct", False))
    max_items = int(feed_cfg.get("max_items", 8))
    keywords_any = feed_cfg.get("keywords_any") or []
    t0 = time.monotonic()

    try:
        with make_watch_client(timeout=15.0, direct=direct) as client:
            resp = client.get(url)
            resp.raise_for_status()
            parsed = feedparser.parse(resp.text)
    except Exception as exc:
        ms = int((time.monotonic() - t0) * 1000)
        return [], SourceHealth(name=name, category="official_rss", ok=False, error=str(exc)[:180], elapsed_ms=ms)

    events: List[WatchEvent] = []
    now = datetime.now(timezone.utc)
    for entry in (parsed.entries or [])[:max_items]:
        title = _clean_html(entry.get("title", ""), max_len=200)
        link = (entry.get("link") or "").strip()
        if not title or not link:
            continue
        summary = _clean_html(
            entry.get("summary") or entry.get("description") or "", max_len=380
        )
        if keywords_any and not _matches_keywords(f"{title} {summary}", keywords_any):
            continue

        pub = now
        if entry.get("published_parsed"):
            pub = datetime.fromtimestamp(timegm(entry.published_parsed), tz=timezone.utc)
        elif entry.get("updated_parsed"):
            pub = datetime.fromtimestamp(timegm(entry.updated_parsed), tz=timezone.utc)

        norm_id = canonicalize_url(link) or f"{name}:{title}"
        events.append(
            WatchEvent(
                uid=f"rss:{norm_id}",
                source_type="official_rss",
                source_name=name,
                priority=priority,
                title=title,
                url=link,
                published_at=pub,
                summary=summary,
                track=track,
                entities=extract_event_entities(title, link, [name]),
            )
        )

    ms = int((time.monotonic() - t0) * 1000)
    return events, SourceHealth(name=name, category="official_rss", ok=True, count=len(events), elapsed_ms=ms)


# ---------------------------------------------------------------------------
# 2. Official Newsrooms & API Changelog Pages (Structured Heading / Link Extract)
# ---------------------------------------------------------------------------
def fetch_page_monitor(cfg: Dict[str, Any]) -> Tuple[List[WatchEvent], SourceHealth]:
    name = cfg.get("name", "Page")
    url = cfg.get("url", "")
    mode = cfg.get("mode", "links")
    track = cfg.get("track", "ai_news")
    priority = cfg.get("priority", "P0")
    direct = bool(cfg.get("direct", False))
    max_items = int(cfg.get("max_items", 8))
    keywords_any = cfg.get("keywords_any") or []
    t0 = time.monotonic()

    try:
        with make_watch_client(timeout=15.0, direct=direct) as client:
            resp = client.get(url)
            resp.raise_for_status()
            html = resp.text
    except Exception as exc:
        ms = int((time.monotonic() - t0) * 1000)
        return [], SourceHealth(name=name, category="official_page", ok=False, error=str(exc)[:180], elapsed_ms=ms)

    now = datetime.now(timezone.utc)
    events: List[WatchEvent] = []

    if mode == "markdown_headings":
        display_url = (cfg.get("display_url") or url).split("#")[0]
        lines = html.splitlines()
        current_date: Optional[datetime] = None
        seen_keys = set()
        idx = 0
        while idx < len(lines) and len(events) < max_items:
            line = lines[idx].strip()
            m_hdr = re.match(r"^(#{2,3})\s+(.+)$", line)
            if not m_hdr:
                idx += 1
                continue
            hdr_body = m_hdr.group(2)
            anchor_match = re.search(r"\{#([^}]+)\}\s*$", hdr_body)
            explicit_anchor = anchor_match.group(1).strip() if anchor_match else ""
            hdr_body = re.sub(r"\s*\{#[^}]+\}\s*$", "", hdr_body)
            raw_title = _clean_html(re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", hdr_body), max_len=180)
            idx += 1
            if not raw_title or len(raw_title) < 4:
                continue
            if raw_title.lower() in {"ai agent context", "release notes", "changelog", "table of contents"}:
                continue

            # Collect bullet/paragraph blocks until next heading
            body_blocks: List[str] = []
            cur_block: List[str] = []
            while idx < len(lines):
                raw_ln = lines[idx]
                nxt = raw_ln.strip()
                if re.match(r"^#{1,3}\s+", nxt):
                    break
                if not nxt or nxt.startswith(">") or nxt.startswith("---") or nxt.startswith("<"):
                    if cur_block:
                        body_blocks.append(" ".join(cur_block))
                        cur_block = []
                elif re.match(r"^[-*•]\s+", nxt):
                    if cur_block:
                        body_blocks.append(" ".join(cur_block))
                        cur_block = []
                    clean_ln = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", nxt)
                    clean_ln = re.sub(r"[*_`]+", "", re.sub(r"^[-*•]\s+", "", clean_ln)).strip()
                    if clean_ln:
                        cur_block.append(clean_ln)
                else:
                    clean_ln = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", nxt)
                    clean_ln = re.sub(r"[*_`]+", "", clean_ln).strip()
                    if clean_ln:
                        cur_block.append(clean_ln)
                idx += 1
            if cur_block:
                body_blocks.append(" ".join(cur_block))

            parsed_dt = _parse_date_from_text(raw_title)
            cleaned_wo_date = DATE_ISO_RE.sub("", DATE_EN_RE.sub("", raw_title))
            cleaned_wo_date = re.sub(r"[\s:：\-–—date时间发布更新on]+", "", cleaned_wo_date, flags=re.I)

            # If heading is just a date (like "## December 11, 2026") and has bullet items, make it the event!
            if parsed_dt and len(cleaned_wo_date) <= 4:
                current_date = parsed_dt
                if not body_blocks:
                    continue
                first_bullet = body_blocks[0][:140]
                title = f"{raw_title}：{first_bullet}"
                summary = " | ".join(body_blocks[:2])[:380]
            else:
                title = raw_title
                summary = " ".join(body_blocks[:2])[:380]

            if keywords_any and not _matches_keywords(f"{title} {summary}", keywords_any):
                continue

            slug = explicit_anchor or re.sub(r"[^a-z0-9]+", "-", raw_title.lower()).strip("-")[:70]
            if not slug or slug in seen_keys:
                continue
            seen_keys.add(slug)

            pub = parsed_dt or current_date or now
            item_url = f"{display_url}#{slug}"
            events.append(
                WatchEvent(
                    uid=f"page:{canonicalize_url(display_url)}#{slug}",
                    source_type="official_page",
                    source_name=name,
                    priority=priority,
                    title=title,
                    url=item_url,
                    published_at=pub,
                    summary=summary,
                    track=track,
                    entities=extract_event_entities(f"{title} {summary}", item_url, [name]),
                )
            )
        ms = int((time.monotonic() - t0) * 1000)
        ok = len(events) > 0 or bool(cfg.get("allow_empty", False))
        err = "" if ok else "0 markdown headings extracted"
        return events, SourceHealth(name=name, category="official_page", ok=ok, count=len(events), error=err, elapsed_ms=ms)

    soup = BeautifulSoup(html, "html.parser")
    if mode == "headings":
        selector = cfg.get("heading_selector", "article h2, article h3, main h2, main h3")
        headings = soup.select(selector)
        if not headings:
            headings = soup.select("h2, h3")

        current_date: Optional[datetime] = None
        seen_anchors = set()
        for h in headings:
            raw_text = _clean_html(h.get_text(" ", strip=True), max_len=180).lstrip("#").strip()
            if not raw_text or len(raw_text) < 4:
                continue
            parsed_dt = _parse_date_from_text(raw_text)
            # Treat pure date headers (like "时间: 2026-12-14" or "December 14, 2026") as date markers
            cleaned_without_date = DATE_ISO_RE.sub("", DATE_EN_RE.sub("", raw_text))
            cleaned_without_date = re.sub(r"[\s:：\-–—date时间发布更新on]+", "", cleaned_without_date, flags=re.I)
            if parsed_dt and len(cleaned_without_date) <= 4:
                current_date = parsed_dt
                continue

            if raw_text.lower() in {"change log", "changelog", "release notes", "updates", "on this page", "table of contents"}:
                continue

            anchor = h.get("id") or ""
            item_url = f"{url.split('#')[0]}#{anchor}" if anchor else url
            key = anchor or raw_text.lower()
            if key in seen_anchors:
                continue
            seen_anchors.add(key)

            # Collect following sibling paragraphs/lists before next heading
            summary_bits: List[str] = []
            sib = h.find_next_sibling()
            steps = 0
            while sib is not None and steps < 4:
                if getattr(sib, "name", None) in ("h1", "h2", "h3"):
                    break
                if getattr(sib, "name", None) in ("p", "ul", "ol", "div", "blockquote"):
                    txt = _clean_html(sib.get_text(" ", strip=True), max_len=240)
                    if txt:
                        summary_bits.append(txt)
                sib = sib.find_next_sibling()
                steps += 1
            summary = " ".join(summary_bits)[:380]

            if keywords_any and not _matches_keywords(f"{raw_text} {summary}", keywords_any):
                continue

            pub = parsed_dt or current_date or now
            events.append(
                WatchEvent(
                    uid=f"page:{canonicalize_url(url)}#{key[:80]}",
                    source_type="official_page",
                    source_name=name,
                    priority=priority,
                    title=raw_text,
                    url=item_url,
                    published_at=pub,
                    summary=summary,
                    track=track,
                    entities=extract_event_entities(raw_text, item_url, [name]),
                )
            )
            if len(events) >= max_items:
                break
    else:
        # mode == "links"
        link_pattern = cfg.get("link_pattern", "")
        link_re = re.compile(link_pattern, re.I) if link_pattern else None
        exclude_paths = {p.lower().strip("/") for p in (cfg.get("exclude_paths") or [])}
        min_title_len = int(cfg.get("min_title_len", 8))
        seen_urls = set()

        for a in soup.select("a[href]"):
            href = (a.get("href") or "").strip()
            if not href or href.startswith("#") or href.startswith("mailto:") or href.startswith("javascript:"):
                continue
            full_url = urljoin(url, href)
            if link_re and not link_re.search(full_url):
                continue
            norm = canonicalize_url(full_url)
            if norm in seen_urls or norm == canonicalize_url(url):
                continue
            last_seg = norm.rstrip("/").rsplit("/", 1)[-1].lower()
            if last_seg in exclude_paths:
                continue

            # Prefer heading inside card link for clean title
            inner_h = a.find(["h1", "h2", "h3", "h4"])
            card_text = _clean_html(a.get_text(" ", strip=True), max_len=360)
            title = _clean_html(inner_h.get_text(" ", strip=True), max_len=180) if inner_h else card_text[:140]
            if len(title) < min_title_len:
                continue
            if keywords_any and not _matches_keywords(f"{title} {card_text}", keywords_any):
                continue

            seen_urls.add(norm)
            pub = _parse_date_from_text(card_text) or now
            summary = card_text if card_text != title else ""
            events.append(
                WatchEvent(
                    uid=f"page:{norm}",
                    source_type="official_page",
                    source_name=name,
                    priority=priority,
                    title=title,
                    url=full_url,
                    published_at=pub,
                    summary=summary[:340],
                    track=track,
                    entities=extract_event_entities(title, full_url, [name]),
                )
            )
            if len(events) >= max_items:
                break

    ms = int((time.monotonic() - t0) * 1000)
    ok = len(events) > 0 or bool(cfg.get("allow_empty", False))
    err = "" if ok else "0 items extracted (page may be JS-rendered or selector changed)"
    return events, SourceHealth(name=name, category="official_page", ok=ok, count=len(events), error=err, elapsed_ms=ms)


# ---------------------------------------------------------------------------
# 3. GitHub Official Orgs New Repos, Flagship Releases & 48h Breakout Radar
# ---------------------------------------------------------------------------
def fetch_github_watch(gh_cfg: Dict[str, Any]) -> Tuple[List[WatchEvent], List[SourceHealth]]:
    if not gh_cfg.get("enabled", True):
        return [], []

    token = os.getenv("GITHUB_TOKEN", "").strip()
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    events: List[WatchEvent] = []
    health: List[SourceHealth] = []

    with make_watch_client(timeout=12.0, headers=headers) as client:
        gh_unreachable = False
        # 3A. Tier-0 Org New Repositories
        orgs = gh_cfg.get("orgs") or []
        if orgs:
            t0 = time.monotonic()
            org_ok = 0
            org_err = ""
            consecutive_net_err = 0
            repo_events: List[WatchEvent] = []
            for org_cfg in orgs:
                if isinstance(org_cfg, str):
                    org_name, track = org_cfg, "ai_news"
                else:
                    org_name = org_cfg.get("name", "")
                    track = org_cfg.get("track", "ai_news")
                if not org_name:
                    continue
                try:
                    resp = client.get(
                        f"https://api.github.com/orgs/{org_name}/repos",
                        params={"sort": "created", "direction": "desc", "per_page": 4, "type": "public"},
                    )
                    if resp.status_code == 404:
                        # Fallback to user repos endpoint if org is actually a user account
                        resp = client.get(
                            f"https://api.github.com/users/{org_name}/repos",
                            params={"sort": "created", "direction": "desc", "per_page": 4},
                        )
                    if resp.status_code in (403, 429):
                        org_err = f"GitHub API rate-limited ({resp.status_code})"
                        break
                    resp.raise_for_status()
                    consecutive_net_err = 0
                    org_ok += 1
                    for repo in resp.json():
                        if repo.get("fork") or repo.get("archived"):
                            continue
                        full_name = repo.get("full_name", "")
                        if not full_name:
                            continue
                        pub = _parse_iso(repo.get("created_at") or "") or datetime.now(timezone.utc)
                        desc = _clean_html(repo.get("description") or "", max_len=320)
                        lang = repo.get("language") or ""
                        summary = f"{desc} (语言: {lang})" if lang and desc else (desc or f"官方组织 {org_name} 刚刚公开的新仓库")
                        repo_events.append(
                            WatchEvent(
                                uid=f"gh:repo:{full_name.lower()}",
                                source_type="github_repo",
                                source_name=f"GitHub · {org_name}",
                                priority="P0",
                                title=f"新公开仓库：{full_name}",
                                url=repo.get("html_url", f"https://github.com/{full_name}"),
                                published_at=pub,
                                summary=summary,
                                track=track,
                                entities=extract_event_entities(full_name, repo.get("html_url", ""), [org_name]),
                                metrics={"stars": float(repo.get("stargazers_count") or 0)},
                            )
                        )
                except (httpx.ConnectTimeout, httpx.ConnectError) as exc:
                    consecutive_net_err += 1
                    org_err = f"{org_name}: {type(exc).__name__}"
                    if consecutive_net_err >= 2:
                        gh_unreachable = True
                        org_err = "GitHub host unreachable (circuit breaker)"
                        break
                except Exception as exc:
                    org_err = f"{org_name}: {str(exc)[:100]}"
            ms = int((time.monotonic() - t0) * 1000)
            events.extend(repo_events)
            health.append(
                SourceHealth(
                    name=f"GitHub 官方组织新仓 ({org_ok}/{len(orgs)})",
                    category="github_repo",
                    ok=org_ok > 0,
                    count=len(repo_events),
                    error="" if org_ok == len(orgs) else org_err,
                    elapsed_ms=ms,
                )
            )

        # 3B. Flagship Repo Releases (API + Atom fallback)
        repos = gh_cfg.get("release_repos") or []
        if repos:
            t0 = time.monotonic()
            rel_ok = 0
            rel_err = "GitHub host unreachable (circuit breaker)" if gh_unreachable else ""
            consecutive_net_err = 0
            rel_events: List[WatchEvent] = []
            for r_cfg in ([] if gh_unreachable else repos):
                repo_full = r_cfg.get("repo", "") if isinstance(r_cfg, dict) else str(r_cfg)
                track = r_cfg.get("track", "ai_dev") if isinstance(r_cfg, dict) else "ai_dev"
                rfilter = r_cfg.get("filter", "minor_major") if isinstance(r_cfg, dict) else "minor_major"
                priority = r_cfg.get("priority", "P0") if isinstance(r_cfg, dict) else "P0"
                if not repo_full:
                    continue
                fetched_this = False
                try:
                    if token:
                        resp = client.get(
                            f"https://api.github.com/repos/{repo_full}/releases",
                            params={"per_page": 4},
                        )
                        if resp.status_code == 200:
                            consecutive_net_err = 0
                            rel_ok += 1
                            fetched_this = True
                            for rel in resp.json():
                                if rel.get("draft") or rel.get("prerelease"):
                                    continue
                                tag = (rel.get("tag_name") or "").strip()
                                raw_body = rel.get("body") or ""
                                if rfilter == "minor_major" and not _is_minor_or_major_release(tag, raw_body):
                                    continue
                                title = _clean_html(rel.get("name") or tag, max_len=160)
                                url = rel.get("html_url") or f"https://github.com/{repo_full}/releases/tag/{tag}"
                                pub = _parse_iso(rel.get("published_at") or rel.get("created_at") or "") or datetime.now(timezone.utc)
                                body = _clean_html(raw_body, max_len=360)
                                rel_events.append(
                                    WatchEvent(
                                        uid=f"gh:rel:{repo_full.lower()}@{tag.lower()}",
                                        source_type="github_release",
                                        source_name=f"Release · {repo_full}",
                                        priority=priority,
                                        title=f"{repo_full} 发布 {title}",
                                        url=url,
                                        published_at=pub,
                                        summary=body,
                                        track=track,
                                        entities=extract_event_entities(f"{repo_full} {title}", url),
                                    )
                                )
                    if not fetched_this:
                        # Public Atom fallback (no API rate limit!)
                        atom_resp = client.get(f"https://github.com/{repo_full}/releases.atom")
                        atom_resp.raise_for_status()
                        parsed = feedparser.parse(atom_resp.text)
                        consecutive_net_err = 0
                        rel_ok += 1
                        for entry in (parsed.entries or [])[:4]:
                            link = (entry.get("link") or "").strip()
                            tag = link.rstrip("/").split("/")[-1] if "/" in link else (entry.get("title") or "")
                            if any(x in tag.lower() for x in ("alpha", "beta", "rc", "nightly", "dev")):
                                continue
                            if rfilter == "minor_major" and not _is_minor_or_major_release(tag):
                                continue
                            title = _clean_html(entry.get("title") or tag, max_len=160)
                            pub = datetime.now(timezone.utc)
                            if entry.get("updated_parsed"):
                                pub = datetime.fromtimestamp(timegm(entry.updated_parsed), tz=timezone.utc)
                            body = _clean_html(entry.get("summary") or "", max_len=360)
                            rel_events.append(
                                WatchEvent(
                                    uid=f"gh:rel:{repo_full.lower()}@{tag.lower()}",
                                    source_type="github_release",
                                    source_name=f"Release · {repo_full}",
                                    priority=priority,
                                    title=f"{repo_full} 发布 {title}",
                                    url=link,
                                    published_at=pub,
                                    summary=body,
                                    track=track,
                                    entities=extract_event_entities(f"{repo_full} {title}", link),
                                )
                            )
                except (httpx.ConnectTimeout, httpx.ConnectError) as exc:
                    consecutive_net_err += 1
                    rel_err = f"{repo_full}: {type(exc).__name__}"
                    if consecutive_net_err >= 2:
                        gh_unreachable = True
                        rel_err = "GitHub host unreachable (circuit breaker)"
                        break
                except Exception as exc:
                    rel_err = f"{repo_full}: {str(exc)[:100]}"
            ms = int((time.monotonic() - t0) * 1000)
            events.extend(rel_events)
            health.append(
                SourceHealth(
                    name=f"GitHub 旗舰 Release ({rel_ok}/{len(repos)})",
                    category="github_release",
                    ok=rel_ok > 0,
                    count=len(rel_events),
                    error="" if rel_ok == len(repos) else rel_err,
                    elapsed_ms=ms,
                )
            )

        # 3C. Fast-Rising AI / Skill / Workflow Open-Source Repos
        bo_cfg = gh_cfg.get("breakout") or {}
        if bo_cfg.get("enabled", True):
            t0 = time.monotonic()
            default_lookback = int(bo_cfg.get("lookback_hours", 48))
            default_min_stars = int(bo_cfg.get("min_stars", 250))
            bo_events: List[WatchEvent] = []
            bo_ok = not gh_unreachable
            bo_err = "GitHub host unreachable (circuit breaker)" if gh_unreachable else ""
            queries = [] if gh_unreachable else (
                bo_cfg.get("queries")
                or ["llm OR ai-agent OR mcp OR claude"]
            )
            for q_entry in queries:
                if isinstance(q_entry, dict):
                    q_raw = q_entry.get("query", "")
                    q_lookback = int(q_entry.get("lookback_hours", default_lookback))
                    q_min_stars = int(q_entry.get("min_stars", default_min_stars))
                    q_track = q_entry.get("track", "opensource_tools")
                    q_priority = q_entry.get("priority", "P1")
                    q_label = q_entry.get("label", "GitHub 开源黑马")
                else:
                    q_raw = str(q_entry)
                    q_lookback = default_lookback
                    q_min_stars = default_min_stars
                    q_track = "opensource_tools"
                    q_priority = "P1"
                    q_label = "GitHub 48h 黑马"
                if not q_raw:
                    continue
                since_iso = (datetime.now(timezone.utc) - timedelta(hours=q_lookback)).strftime("%Y-%m-%d")
                try:
                    resp = client.get(
                        "https://api.github.com/search/repositories",
                        params={
                            "q": f"({q_raw}) created:>={since_iso} stars:>={q_min_stars}",
                            "sort": "stars",
                            "order": "desc",
                            "per_page": 8,
                        },
                    )
                    if resp.status_code in (403, 429):
                        bo_ok = False
                        bo_err = f"rate-limited ({resp.status_code})"
                        break
                    resp.raise_for_status()
                    for repo in resp.json().get("items", []):
                        if repo.get("fork"):
                            continue
                        full_name = repo.get("full_name", "")
                        if not full_name:
                            continue
                        pub = _parse_iso(repo.get("created_at") or "") or datetime.now(timezone.utc)
                        desc = _clean_html(repo.get("description") or "", max_len=320)
                        stars = float(repo.get("stargazers_count") or 0)
                        topics = [str(t) for t in (repo.get("topics") or [])[:5]]
                        lang = repo.get("language") or ""
                        meta_suffix = f"（{lang}" + (f" · {', '.join(topics)}" if topics else "") + "）" if lang else ""
                        bo_events.append(
                            WatchEvent(
                                uid=f"gh:breakout:{full_name.lower()}",
                                source_type="github_breakout",
                                source_name=q_label,
                                priority=q_priority,
                                title=f"{full_name}（{q_lookback}h 破 {int(stars)} Star）",
                                url=repo.get("html_url", f"https://github.com/{full_name}"),
                                published_at=pub,
                                summary=f"{desc}{meta_suffix}".strip(),
                                track=q_track,
                                entities=extract_event_entities(full_name, repo.get("html_url", "")),
                                metrics={"stars": stars},
                            )
                        )
                except Exception as exc:
                    bo_ok = False
                    bo_err = str(exc)[:140]
            ms = int((time.monotonic() - t0) * 1000)
            events.extend(bo_events)
            health.append(
                SourceHealth(
                    name="GitHub Skill & 开源黑马",
                    category="github_breakout",
                    ok=bo_ok,
                    count=len(bo_events),
                    error=bo_err,
                    elapsed_ms=ms,
                )
            )

    return events, health


# ---------------------------------------------------------------------------
# 4. Hugging Face Official Org New Models (with Sibling Family Grouping)
# ---------------------------------------------------------------------------
def fetch_hf_org_models(hf_cfg: Dict[str, Any]) -> Tuple[List[WatchEvent], SourceHealth]:
    if not hf_cfg.get("enabled", True):
        return [], SourceHealth(name="HuggingFace 官方权重", category="hf_model", ok=True, count=0)

    orgs = hf_cfg.get("orgs") or []
    token = os.getenv("HF_TOKEN", "").strip()
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    t0 = time.monotonic()
    ok_orgs = 0
    last_err = ""
    consecutive_net_err = 0
    raw_events: List[WatchEvent] = []

    with make_watch_client(timeout=12.0, headers=headers) as client:
        for org_cfg in orgs:
            if isinstance(org_cfg, str):
                org_name, track = org_cfg, "ai_news"
            else:
                org_name = org_cfg.get("name", "")
                track = org_cfg.get("track", "ai_news")
            if not org_name:
                continue
            try:
                resp = client.get(
                    "https://huggingface.co/api/models",
                    params={"author": org_name, "sort": "createdAt", "direction": "-1", "limit": 6},
                )
                resp.raise_for_status()
                consecutive_net_err = 0
                ok_orgs += 1
                for m in resp.json():
                    mid = m.get("id") or m.get("modelId") or ""
                    if not mid or "/" not in mid:
                        continue
                    model_name = mid.split("/", 1)[1]
                    if QUANT_SKIP_RE.search(model_name):
                        continue
                    pub = _parse_iso(m.get("createdAt") or m.get("lastModified") or "") or datetime.now(timezone.utc)
                    ptag = m.get("pipeline_tag") or ""
                    tags = [str(t) for t in (m.get("tags") or [])[:6] if not str(t).startswith("region:")]
                    summary = f"任务类型: {ptag or 'LLM / 多模态'} | 标签: {', '.join(tags[:5])}" if tags else f"官方组织 {org_name} 上传的新模型权重"
                    ev_track = "ai_video" if ptag in {"text-to-video", "image-to-video", "text-to-image", "video-to-video"} else track
                    raw_events.append(
                        WatchEvent(
                            uid=f"hf:orgmodel:{mid.lower()}",
                            source_type="hf_model",
                            source_name=f"HuggingFace · {org_name}",
                            priority="P0",
                            title=f"官模首发：{mid}",
                            url=f"https://huggingface.co/{mid}",
                            published_at=pub,
                            summary=summary,
                            track=ev_track,
                            entities=extract_event_entities(mid, f"https://huggingface.co/{mid}", [org_name]),
                            metrics={"org": org_name, "model_name": model_name, "likes": float(m.get("likes") or 0)},
                        )
                    )
            except (httpx.ConnectTimeout, httpx.ConnectError) as exc:
                consecutive_net_err += 1
                last_err = f"{org_name}: {type(exc).__name__}"
                if consecutive_net_err >= 2:
                    last_err = "HuggingFace host unreachable (circuit breaker)"
                    break
            except Exception as exc:
                last_err = f"{org_name}: {str(exc)[:100]}"

    grouped = _group_model_events(raw_events)
    ms = int((time.monotonic() - t0) * 1000)
    return grouped, SourceHealth(
        name=f"HuggingFace 官方权重 ({ok_orgs}/{len(orgs)})",
        category="hf_model",
        ok=ok_orgs > 0,
        count=len(grouped),
        error="" if ok_orgs == len(orgs) else last_err,
        elapsed_ms=ms,
    )


# ---------------------------------------------------------------------------
# 5. ModelScope (魔搭) Domestic Official Org New Models
# ---------------------------------------------------------------------------
def fetch_modelscope_org_models(ms_cfg: Dict[str, Any]) -> Tuple[List[WatchEvent], SourceHealth]:
    if not ms_cfg.get("enabled", True):
        return [], SourceHealth(name="魔搭 ModelScope 官方权重", category="modelscope_model", ok=True, count=0)

    orgs = ms_cfg.get("orgs") or []
    t0 = time.monotonic()
    ok_orgs = 0
    last_err = ""
    raw_events: List[WatchEvent] = []

    with make_watch_client(timeout=12.0, direct=True) as client:
        for org_cfg in orgs:
            if isinstance(org_cfg, str):
                org_name, track = org_cfg, "ai_news"
            else:
                org_name = org_cfg.get("name", "")
                track = org_cfg.get("track", "ai_news")
            if not org_name:
                continue
            try:
                resp = client.put(
                    "https://modelscope.cn/api/v1/dolphin/models",
                    json={
                        "PageSize": 6,
                        "PageNumber": 1,
                        "SortBy": "GmtModified",
                        "Criterion": [
                            {"category": "organizations", "predicate": "contains", "values": [org_name]}
                        ],
                    },
                )
                resp.raise_for_status()
                payload = resp.json()
                models = ((payload.get("Data") or {}).get("Model") or {}).get("Models") or []
                ok_orgs += 1
                for m in models:
                    path = m.get("Path") or org_name
                    name = m.get("Name") or ""
                    if not name or QUANT_SKIP_RE.search(name):
                        continue
                    mid = f"{path}/{name}"
                    created_ts = m.get("CreatedTime") or m.get("LastUpdatedTime")
                    pub = (
                        datetime.fromtimestamp(int(created_ts), tz=timezone.utc)
                        if created_ts
                        else datetime.now(timezone.utc)
                    )
                    cn_name = _clean_html(m.get("ChineseName") or m.get("Description") or "", max_len=240)
                    raw_events.append(
                        WatchEvent(
                            uid=f"ms:orgmodel:{mid.lower()}",
                            source_type="modelscope_model",
                            source_name=f"魔搭 · {path}",
                            priority="P0",
                            title=f"国内官模上线：{mid}",
                            url=f"https://modelscope.cn/models/{mid}",
                            published_at=pub,
                            summary=cn_name or f"魔搭社区官方组织 {path} 新上线模型",
                            track=track,
                            entities=extract_event_entities(mid, f"https://modelscope.cn/models/{mid}", [path]),
                            metrics={"org": path, "model_name": name},
                        )
                    )
            except Exception as exc:
                last_err = f"{org_name}: {str(exc)[:100]}"

    grouped = _group_model_events(raw_events)
    ms = int((time.monotonic() - t0) * 1000)
    return grouped, SourceHealth(
        name=f"魔搭 ModelScope 官方权重 ({ok_orgs}/{len(orgs)})",
        category="modelscope_model",
        ok=ok_orgs > 0,
        count=len(grouped),
        error="" if ok_orgs == len(orgs) else last_err,
        elapsed_ms=ms,
    )


# ---------------------------------------------------------------------------
# 6. Hacker News Fast-Rising AI Stories (Algolia Free API)
# ---------------------------------------------------------------------------
def fetch_hn_breakout(hn_cfg: Dict[str, Any]) -> Tuple[List[WatchEvent], SourceHealth]:
    if not hn_cfg.get("enabled", True):
        return [], SourceHealth(name="Hacker News AI 爆发", category="hn_breakout", ok=True, count=0)

    lookback_hours = int(hn_cfg.get("lookback_hours", 8))
    min_points = int(hn_cfg.get("min_points", 80))
    p0_points = int(hn_cfg.get("p0_points", 220))
    keywords = hn_cfg.get("keywords") or []
    cutoff_ts = int((datetime.now(timezone.utc) - timedelta(hours=lookback_hours)).timestamp())
    t0 = time.monotonic()

    try:
        with make_watch_client(timeout=12.0) as client:
            resp = client.get(
                "https://hn.algolia.com/api/v1/search_by_date",
                params={
                    "tags": "story",
                    "numericFilters": f"created_at_i>{cutoff_ts},points>={min_points}",
                    "hitsPerPage": 40,
                },
            )
            resp.raise_for_status()
            hits = resp.json().get("hits") or []
    except Exception as exc:
        ms = int((time.monotonic() - t0) * 1000)
        return [], SourceHealth(name="Hacker News AI 爆发", category="hn_breakout", ok=False, error=str(exc)[:180], elapsed_ms=ms)

    events: List[WatchEvent] = []
    for h in hits:
        oid = str(h.get("objectID") or "")
        title = _clean_html(h.get("title") or "", max_len=200)
        story_url = (h.get("url") or f"https://news.ycombinator.com/item?id={oid}").strip()
        if not oid or not title:
            continue
        if not _matches_keywords(f"{title} {story_url}", keywords):
            continue
        pts = float(h.get("points") or 0)
        comments = float(h.get("num_comments") or 0)
        created_i = h.get("created_at_i")
        pub = (
            datetime.fromtimestamp(int(created_i), tz=timezone.utc)
            if created_i
            else datetime.now(timezone.utc)
        )
        hn_link = f"https://news.ycombinator.com/item?id={oid}"
        events.append(
            WatchEvent(
                uid=f"hn:{oid}",
                source_type="hn_breakout",
                source_name="Hacker News",
                priority="P0" if pts >= p0_points else "P1",
                title=title,
                url=story_url,
                published_at=pub,
                summary=f"HN 讨论热帖（{int(pts)} 赞 / {int(comments)} 评论）。讨论区：{hn_link}",
                track="ai_dev" if "github.com" in story_url.lower() else "ai_news",
                entities=extract_event_entities(title, story_url),
                related_links=[{"title": "Hacker News 讨论串", "url": hn_link}] if story_url != hn_link else [],
                metrics={"points": pts, "comments": comments},
            )
        )

    ms = int((time.monotonic() - t0) * 1000)
    return events, SourceHealth(name="Hacker News AI 爆发", category="hn_breakout", ok=True, count=len(events), elapsed_ms=ms)


# ---------------------------------------------------------------------------
# 7. Pluggable X (Twitter) Sniper Adapter (Ready when X_API_KEY is added)
# ---------------------------------------------------------------------------
def fetch_x_sniper(x_cfg: Dict[str, Any]) -> Tuple[List[WatchEvent], Optional[SourceHealth]]:
    if not x_cfg.get("enabled", False):
        return [], None

    api_key = os.getenv("X_API_KEY", "").strip()
    provider = (x_cfg.get("provider") or "twitterapi_io").strip().lower()
    handles = x_cfg.get("kol_handles") or []
    if not api_key:
        return [], SourceHealth(
            name="X 核心账号狙击",
            category="x_sniper",
            ok=False,
            error="x_watch enabled but X_API_KEY is empty",
        )
    if provider != "twitterapi_io":
        return [], SourceHealth(
            name="X 核心账号狙击",
            category="x_sniper",
            ok=False,
            error=f"unsupported provider: {provider}",
        )

    t0 = time.monotonic()
    ok_cnt = 0
    last_err = ""
    events: List[WatchEvent] = []
    min_likes = int(x_cfg.get("min_likes", 50))
    headers = {"X-API-Key": api_key}

    with make_watch_client(timeout=15.0, headers=headers) as client:
        for handle_raw in handles:
            handle = str(handle_raw).lstrip("@").strip()
            if not handle:
                continue
            try:
                resp = client.get(
                    "https://api.twitterapi.io/twitter/user/last_tweets",
                    params={"userName": handle},
                )
                resp.raise_for_status()
                ok_cnt += 1
                tweets = (resp.json().get("data") or {}).get("tweets") or []
                for tw in tweets[:3]:
                    if tw.get("isReply") or tw.get("retweeted_tweet"):
                        continue
                    likes = float(tw.get("likeCount") or 0)
                    if likes < min_likes:
                        continue
                    tid = str(tw.get("id") or "")
                    text = _clean_html(tw.get("text") or "", max_len=360)
                    if not tid or not text:
                        continue
                    url = tw.get("url") or f"https://x.com/{handle}/status/{tid}"
                    pub = _parse_iso(tw.get("createdAt") or "") or datetime.now(timezone.utc)
                    events.append(
                        WatchEvent(
                            uid=f"x:{tid}",
                            source_type="x_sniper",
                            source_name=f"X · @{handle}",
                            priority="P0",
                            title=f"@{handle}: {text[:90]}",
                            url=url,
                            published_at=pub,
                            summary=text,
                            track="ai_news",
                            entities=extract_event_entities(text, url, [handle]),
                            metrics={"points": likes},
                        )
                    )
            except Exception as exc:
                last_err = f"@{handle}: {str(exc)[:90]}"

    ms = int((time.monotonic() - t0) * 1000)
    return events, SourceHealth(
        name=f"X 核心账号狙击 ({ok_cnt}/{len(handles)})",
        category="x_sniper",
        ok=ok_cnt > 0,
        count=len(events),
        error="" if ok_cnt == len(handles) else last_err,
        elapsed_ms=ms,
    )
