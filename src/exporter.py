from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

from .models import TopicItem


def export_candidates(
    items: List[TopicItem],
    tracks_cfg: Dict[str, Any],
    output_dir: Path,
    date_str: str | None = None,
) -> Dict[str, Path]:
    """Write ranked candidate items as both structured JSON and readable Markdown."""
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = date_str or datetime.now().strftime("%Y-%m-%d")

    json_path = output_dir / f"candidates_{stamp}.json"
    md_path = output_dir / f"candidates_{stamp}.md"

    payload = {
        "generated_at": datetime.now().isoformat(),
        "total_candidates": len(items),
        "tracks": {k: v.get("label", k) for k, v in tracks_cfg.items()},
        "items": [item.to_export_dict() for item in items],
    }
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    lines: List[str] = [
        f"# AI 每日选题候选池 ({stamp})",
        "",
        f"- 生成时间: `{payload['generated_at']}`",
        f"- 候选总数: `{len(items)}`",
        "",
    ]

    for idx, item in enumerate(items, start=1):
        track_labels = [
            tracks_cfg.get(t, {}).get("label", t) for t in (item.tracks or ["uncategorized"])
        ]
        resonance_badge = (
            f" | **[全网共振: {', '.join(item.resonance_sources)}]**"
            if len(item.resonance_sources) > 1
            else ""
        )
        metrics_str = ", ".join(
            f"{k}={int(v) if v >= 1 else round(v, 2)}" for k, v in item.metrics.items() if v
        )
        lines.append(f"## {idx}. [{item.source.upper()}] {item.title}")
        lines.append(
            f"- 赛道: `{' / '.join(track_labels)}` | 评分: `{item.score:.1f}`"
            f" | 指标: `{metrics_str or 'N/A'}`{resonance_badge}"
        )
        lines.append(f"- 链接: {item.url}")
        if item.summary:
            lines.append(f"- 摘要:\n\n> {item.summary[:800].replace(chr(10), chr(10) + '> ')}")
        if item.comments:
            lines.append("- 高赞评论:")
            for c in item.comments[:3]:
                lines.append(f"  - {c.replace(chr(10), ' ')[:260]}")
        lines.append("")

    md_path.write_text("\n".join(lines), encoding="utf-8")
    return {"json": json_path, "md": md_path}
