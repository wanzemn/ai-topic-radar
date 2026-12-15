from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

from .models import TopicItem


class RadarStorage:
    """SQLite persistence for deduplication, history tracking, and cooldowns."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS items (
                uid TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                title TEXT NOT NULL,
                url TEXT NOT NULL,
                author TEXT,
                summary TEXT,
                published_at TEXT NOT NULL,
                tracks_json TEXT,
                tags_json TEXT,
                metrics_json TEXT,
                comments_json TEXT,
                extra_json TEXT,
                canonical_key TEXT,
                score REAL DEFAULT 0.0,
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                exported_at TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_items_published ON items(published_at);
            CREATE INDEX IF NOT EXISTS idx_items_canonical ON items(canonical_key);
            CREATE INDEX IF NOT EXISTS idx_items_exported ON items(exported_at);
            """
        )
        self.conn.commit()

    def upsert_items(self, items: List[TopicItem]) -> Dict[str, int]:
        """Insert or update fetched items, returning inserted/updated counts."""
        now_iso = datetime.now(timezone.utc).isoformat()
        inserted = 0
        updated = 0

        for item in items:
            pub = item.published_at
            if pub.tzinfo is None:
                pub = pub.replace(tzinfo=timezone.utc)
            existing = self.conn.execute(
                "SELECT uid, summary, comments_json FROM items WHERE uid = ?",
                (item.uid,),
            ).fetchone()

            if existing is None:
                self.conn.execute(
                    """
                    INSERT INTO items (
                        uid, source, title, url, author, summary, published_at,
                        tracks_json, tags_json, metrics_json, comments_json, extra_json,
                        canonical_key, score, first_seen_at, last_seen_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item.uid,
                        item.source,
                        item.title,
                        item.url,
                        item.author,
                        item.summary,
                        pub.isoformat(),
                        json.dumps(item.tracks, ensure_ascii=False),
                        json.dumps(item.tags, ensure_ascii=False),
                        json.dumps(item.metrics, ensure_ascii=False),
                        json.dumps(item.comments, ensure_ascii=False),
                        json.dumps(item.extra, ensure_ascii=False),
                        item.canonical_key,
                        item.score,
                        now_iso,
                        now_iso,
                    ),
                )
                inserted += 1
            else:
                summary = item.summary or existing["summary"] or ""
                comments_json = (
                    json.dumps(item.comments, ensure_ascii=False)
                    if item.comments
                    else existing["comments_json"]
                )
                self.conn.execute(
                    """
                    UPDATE items SET
                        title = ?, url = ?, author = ?, summary = ?,
                        tracks_json = ?, tags_json = ?, metrics_json = ?,
                        comments_json = ?, extra_json = ?, canonical_key = ?,
                        score = ?, last_seen_at = ?
                    WHERE uid = ?
                    """,
                    (
                        item.title,
                        item.url,
                        item.author,
                        summary,
                        json.dumps(item.tracks, ensure_ascii=False),
                        json.dumps(item.tags, ensure_ascii=False),
                        json.dumps(item.metrics, ensure_ascii=False),
                        comments_json,
                        json.dumps(item.extra, ensure_ascii=False),
                        item.canonical_key,
                        item.score,
                        now_iso,
                        item.uid,
                    ),
                )
                updated += 1

        self.conn.commit()
        return {"inserted": inserted, "updated": updated}

    def load_recent_items(
        self, lookback_hours: int = 72, include_exported: bool = False, cooldown_days: int = 7
    ) -> List[TopicItem]:
        """Load recent candidate items, filtering out recently exported ones unless requested."""
        now = datetime.now(timezone.utc)
        cutoff = (now - timedelta(hours=lookback_hours)).isoformat()
        cooldown_cutoff = (now - timedelta(days=cooldown_days)).isoformat()

        if include_exported:
            rows = self.conn.execute(
                "SELECT * FROM items WHERE published_at >= ? OR last_seen_at >= ?",
                (cutoff, cutoff),
            ).fetchall()
        else:
            rows = self.conn.execute(
                """
                SELECT * FROM items
                WHERE (published_at >= ? OR last_seen_at >= ?)
                  AND (exported_at IS NULL OR exported_at < ?)
                """,
                (cutoff, cutoff, cooldown_cutoff),
            ).fetchall()

        items: List[TopicItem] = []
        for row in rows:
            pub = datetime.fromisoformat(row["published_at"])
            if pub.tzinfo is None:
                pub = pub.replace(tzinfo=timezone.utc)
            items.append(
                TopicItem(
                    uid=row["uid"],
                    source=row["source"],
                    title=row["title"],
                    url=row["url"],
                    published_at=pub,
                    author=row["author"] or "",
                    summary=row["summary"] or "",
                    tracks=json.loads(row["tracks_json"] or "[]"),
                    tags=json.loads(row["tags_json"] or "[]"),
                    metrics=json.loads(row["metrics_json"] or "{}"),
                    comments=json.loads(row["comments_json"] or "[]"),
                    extra=json.loads(row["extra_json"] or "{}"),
                    canonical_key=row["canonical_key"] or "",
                    score=float(row["score"] or 0.0),
                )
            )
        return items

    def mark_exported(self, uids: List[str]) -> None:
        """Record export timestamp so items enter cooldown."""
        if not uids:
            return
        now_iso = datetime.now(timezone.utc).isoformat()
        self.conn.executemany(
            "UPDATE items SET exported_at = ? WHERE uid = ?",
            [(now_iso, uid) for uid in uids],
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()
