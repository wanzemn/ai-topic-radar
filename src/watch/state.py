from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Set
from urllib.parse import urlparse, urlunparse

from .models import WatchEvent

GENERIC_ENTITIES = {
    "openai",
    "anthropic",
    "google",
    "deepmind",
    "meta",
    "nvidia",
    "microsoft",
    "huggingface",
    "github",
    "release",
    "update",
    "model",
    "models",
    "agent",
    "agents",
    "paper",
    "blog",
    "news",
    "api",
    "docs",
    "flash",
    "pro",
    "mini",
    "chat",
    "instruct",
    "base",
    "open",
    "source",
    "code",
    "video",
    "audio",
    "image",
}


def canonicalize_url(url: str) -> str:
    """Normalize URL to avoid duplicate alerts from query strings or trailing slashes."""
    if not url:
        return ""
    parsed = urlparse(url.strip())
    path = parsed.path.rstrip("/")
    # Keep fragment only for changelog anchor links (e.g. #deepseek-v41-...)
    frag = parsed.fragment if ("changelog" in path.lower() or "updates" in path.lower()) else ""
    return urlunparse((parsed.scheme.lower(), parsed.netloc.lower(), path, "", "", frag))


def extract_event_entities(title: str, url: str = "", extra_tokens: List[str] | None = None) -> List[str]:
    """Extract distinctive product/model/project tokens for cross-source resonance."""
    tokens: Set[str] = set()
    blob = f"{title} {url}".lower()

    # Match versioned model/product names like deepseek-v4, qwen4, wan2.2, claude-4, gpt-5, glm-5, seedance-2
    for m in re.findall(
        r"\b(?:deepseek|qwen|claude|gpt|gemini|llama|wan|hunyuan|kling|seedance|flux|sora|veo|glm|kimi|minimax|step|grok|mistral|codex|cursor|comfyui|vllm|ollama)[-_\s]?[a-z0-9.]*\b",
        blob,
    ):
        clean = re.sub(r"[\s_]+", "-", m.strip(".-_ "))
        if len(clean) >= 4 and clean not in GENERIC_ENTITIES:
            tokens.add(clean)

    # Also capture GitHub repo names
    for m in re.findall(r"github\.com/[a-z0-9_.-]+/([a-z0-9_.-]+)", blob):
        repo = m.removesuffix(".git")
        if len(repo) >= 4 and repo not in GENERIC_ENTITIES:
            tokens.add(repo)

    for raw in extra_tokens or []:
        t = raw.lower().strip()
        if len(t) >= 4 and t not in GENERIC_ENTITIES:
            tokens.add(t)

    return sorted(tokens)[:10]


class WatchState:
    """Lightweight JSON persistence for P0 deduplication and cross-source resonance."""

    def __init__(self, path: Path, retention_days: int = 60) -> None:
        self.path = path
        self.retention_days = retention_days
        self.data: Dict[str, Any] = {
            "version": 1,
            "initialized": False,
            "last_run_at": "",
            "seen": {},
            "seen_urls": {},
        }
        self._load()

    @property
    def initialized(self) -> bool:
        return bool(self.data.get("initialized", False))

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                self.data.update(loaded)
                self.data.setdefault("seen", {})
                self.data.setdefault("seen_urls", {})
        except Exception as exc:
            print(f"[watch-state] failed to read {self.path}, starting fresh: {exc}")

    def is_seen(self, event: WatchEvent) -> bool:
        if event.uid in self.data["seen"]:
            return True
        norm_url = canonicalize_url(event.url)
        if norm_url and norm_url in self.data["seen_urls"]:
            return True
        return False

    def detect_resonance(
        self,
        event: WatchEvent,
        batch_events: List[WatchEvent],
        window_hours: float = 6.0,
        now: datetime | None = None,
    ) -> List[str]:
        """Check whether an event's distinctive entities appeared in another source type recently."""
        if not event.entities:
            return []
        ref = now or datetime.now(timezone.utc)
        cutoff = ref - timedelta(hours=window_hours)
        ent_set = set(event.entities)
        matched_sources: Set[str] = set()

        # Check persisted recent history
        for entry in self.data["seen"].values():
            other_src = entry.get("source_type", "")
            if not other_src or other_src == event.source_type:
                continue
            ts_raw = entry.get("ts", "")
            try:
                ts = datetime.fromisoformat(ts_raw)
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
            except Exception:
                continue
            if ts < cutoff:
                continue
            other_ents = set(entry.get("entities") or [])
            if ent_set & other_ents:
                matched_sources.add(entry.get("source_name") or other_src)

        # Check concurrent events in the current run
        for other in batch_events:
            if other.uid == event.uid or other.source_type == event.source_type:
                continue
            if ent_set & set(other.entities):
                matched_sources.add(other.source_name or other.source_type)

        return sorted(matched_sources)

    def mark_seen(self, events: List[WatchEvent], now: datetime | None = None) -> int:
        """Record events into state, prune stale records, and return count added."""
        ref = now or datetime.now(timezone.utc)
        now_iso = ref.isoformat()
        added = 0

        for ev in events:
            if ev.uid not in self.data["seen"]:
                added += 1
            self.data["seen"][ev.uid] = {
                "ts": now_iso,
                "title": ev.title[:160],
                "source_type": ev.source_type,
                "source_name": ev.source_name,
                "entities": ev.entities[:8],
            }
            norm_url = canonicalize_url(ev.url)
            if norm_url:
                self.data["seen_urls"][norm_url] = now_iso
            for rel in ev.related_links:
                rel_url = canonicalize_url(rel.get("url", ""))
                if rel_url:
                    self.data["seen_urls"][rel_url] = now_iso

        self.data["initialized"] = True
        self.data["last_run_at"] = now_iso
        self._prune(ref)
        return added

    def _prune(self, ref: datetime) -> None:
        cutoff = ref - timedelta(days=self.retention_days)
        kept_seen: Dict[str, Any] = {}
        for uid, entry in self.data["seen"].items():
            try:
                ts = datetime.fromisoformat(entry.get("ts", ""))
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                if ts >= cutoff:
                    kept_seen[uid] = entry
            except Exception:
                kept_seen[uid] = entry
        self.data["seen"] = kept_seen

        kept_urls: Dict[str, str] = {}
        for url, ts_raw in self.data["seen_urls"].items():
            try:
                ts = datetime.fromisoformat(ts_raw)
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                if ts >= cutoff:
                    kept_urls[url] = ts_raw
            except Exception:
                kept_urls[url] = ts_raw
        self.data["seen_urls"] = kept_urls

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Sort keys for deterministic git diffs on radar-state branch
        serialized = json.dumps(self.data, ensure_ascii=False, indent=2, sort_keys=True)
        self.path.write_text(serialized + "\n", encoding="utf-8")
