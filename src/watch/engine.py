from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .enricher import classify_event_type, enrich_events
from .fetchers import (
    fetch_github_watch,
    fetch_hf_org_models,
    fetch_hn_breakout,
    fetch_modelscope_org_models,
    fetch_page_monitor,
    fetch_rss_feed,
    fetch_x_sniper,
)
from .models import SourceHealth, WatchEvent
from .state import WatchState, canonicalize_url

BJT = timezone(timedelta(hours=8))

EVENT_TYPE_PRIORITY_RANK = {
    "new_model": 0,      # 绝对最高优：新模型发布
    "skill_tool": 1,     # 第二优：提效 Skill / 插件
    "workflow_mcp": 2,   # 第三优：AI 工作流 / Agent 工具
    "video_media": 3,    # 第四优：AI 视频 / 图像 / 音频
    "api_release": 4,    # 第五优：版本 / API 升级
    "industry_news": 5,  # 行业动态
}


def _event_sort_key(ev: WatchEvent) -> Tuple[int, int, int, float]:
    """Strict creator priority order: New Model > Resonance > Skill/Workflow > P0/P1 > Newest."""
    is_model = 0 if ev.event_type == "new_model" else 1
    has_res = 0 if ev.resonance_with else 1
    type_rank = EVENT_TYPE_PRIORITY_RANK.get(ev.event_type, 5)
    pri_rank = 0 if ev.priority == "P0" else 1
    return (is_model, has_res, type_rank, pri_rank - ev.published_at.timestamp() / 1e12)


def _dedupe_events(events: List[WatchEvent]) -> List[WatchEvent]:
    """Deduplicate events fetched within the same run by uid and canonical URL."""
    by_uid: Dict[str, WatchEvent] = {}
    seen_urls: Dict[str, str] = {}
    for ev in events:
        if ev.uid in by_uid:
            continue
        norm_url = canonicalize_url(ev.url)
        if norm_url and norm_url in seen_urls:
            continue
        by_uid[ev.uid] = ev
        if norm_url:
            seen_urls[norm_url] = ev.uid
    return list(by_uid.values())


def _write_watch_snapshot(
    output_dir: Path,
    all_events: List[WatchEvent],
    new_events: List[WatchEvent],
    health_list: List[SourceHealth],
    bootstrapped: bool,
) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / "watch_latest.md"
    now_bjt = datetime.now(BJT).strftime("%Y-%m-%d %H:%M:%S BJT")

    ok_cnt = sum(1 for h in health_list if h.ok)
    lines: List[str] = [
        "# AI P0 突袭雷达 · 最新巡逻快照",
        "",
        f"- **巡逻时间**：{now_bjt}",
        f"- **模式**：{'首次静默基线初始化 (Bootstrap)' if bootstrapped else '增量监测'}",
        f"- **信源健康**：{ok_cnt}/{len(health_list)} 正常 | 本次抓取 {len(all_events)} 条 | 新增待推 {len(new_events)} 条",
        "",
    ]

    if new_events:
        lines.append("## 本次新捕获突发动态")
        lines.append("")
        for idx, ev in enumerate(new_events, start=1):
            pub_bjt = ev.published_at.astimezone(BJT).strftime("%m-%d %H:%M")
            etype = ev.event_type_label or ev.priority
            res = f" | ⚡共振: {', '.join(ev.resonance_with)}" if ev.resonance_with else ""
            lines.append(
                f"{idx}. **[{etype} · {ev.source_name}]** [{ev.title}]({ev.url}) (`{pub_bjt} BJT`{res})"
            )
            detail = ev.zh_intro or ev.what_it_does or ev.summary
            if detail:
                lines.append(f"   - 中文简介：{detail[:280]}")
            if ev.workflow_fit:
                lines.append(f"   - 工作流价值：{ev.workflow_fit}")
        lines.append("")

    lines.append("## 最近 12 条一手动态总览")
    lines.append("")
    sorted_all = sorted(all_events, key=lambda e: e.published_at, reverse=True)
    for ev in sorted_all[:12]:
        pub_bjt = ev.published_at.astimezone(BJT).strftime("%Y-%m-%d %H:%M")
        lines.append(f"- `[{pub_bjt}]` **{ev.source_name}**: [{ev.title}]({ev.url})")
    lines.append("")

    lines.append("## 信源健康检查")
    lines.append("")
    lines.append("| 状态 | 信源 | 条数 | 耗时(ms) | 备注 |")
    lines.append("| :--- | :--- | ---: | ---: | :--- |")
    for h in sorted(health_list, key=lambda x: (x.ok, x.category, x.name)):
        icon = "✅" if h.ok else "❌"
        err = " ".join(h.error.replace("|", "/").split())[:120]
        lines.append(f"| {icon} | {h.name} | {h.count} | {h.elapsed_ms} | {err} |")
    lines.append("")

    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def collect_watch_events(
    watch_cfg: Dict[str, Any],
) -> Tuple[List[WatchEvent], List[SourceHealth]]:
    """Run all enabled P0/P1 watch fetchers concurrently."""
    tasks = []
    all_events: List[WatchEvent] = []
    all_health: List[SourceHealth] = []

    with ThreadPoolExecutor(max_workers=12) as pool:
        for feed in watch_cfg.get("rss_feeds") or []:
            if feed.get("enabled", True):
                tasks.append(pool.submit(fetch_rss_feed, feed))

        for page in watch_cfg.get("page_monitors") or []:
            if page.get("enabled", True):
                tasks.append(pool.submit(fetch_page_monitor, page))

        if (watch_cfg.get("github_watch") or {}).get("enabled", True):
            tasks.append(pool.submit(fetch_github_watch, watch_cfg.get("github_watch") or {}))

        if (watch_cfg.get("huggingface_watch") or {}).get("enabled", True):
            tasks.append(pool.submit(fetch_hf_org_models, watch_cfg.get("huggingface_watch") or {}))

        if (watch_cfg.get("modelscope_watch") or {}).get("enabled", True):
            tasks.append(pool.submit(fetch_modelscope_org_models, watch_cfg.get("modelscope_watch") or {}))

        if (watch_cfg.get("hn_watch") or {}).get("enabled", True):
            tasks.append(pool.submit(fetch_hn_breakout, watch_cfg.get("hn_watch") or {}))

        if (watch_cfg.get("x_watch") or {}).get("enabled", False):
            tasks.append(pool.submit(fetch_x_sniper, watch_cfg.get("x_watch") or {}))

        for future in as_completed(tasks):
            try:
                res_events, res_health = future.result()
                all_events.extend(res_events)
                if isinstance(res_health, list):
                    all_health.extend(res_health)
                elif res_health is not None:
                    all_health.append(res_health)
            except Exception as exc:
                all_health.append(
                    SourceHealth(name="unknown_worker", category="internal", ok=False, error=str(exc)[:180])
                )

    return _dedupe_events(all_events), all_health


def run_watch(
    watch_cfg: Dict[str, Any],
    state_path: Path,
    output_dir: Path,
    push_feishu: bool = False,
    seed: bool = False,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Execute one P0 breaking news polling cycle with dedup, resonance, and Feishu alerts."""
    settings = watch_cfg.get("settings") or {}
    max_age_hours = float(settings.get("max_age_hours", 72))
    max_alerts_per_run = int(settings.get("max_alerts_per_run", 10))
    resonance_window_hours = float(settings.get("resonance_window_hours", 6.0))
    retention_days = int(settings.get("state_retention_days", 60))

    state = WatchState(state_path, retention_days=retention_days)
    now = datetime.now(timezone.utc)

    all_events, health_list = collect_watch_events(watch_cfg)
    ok_sources = sum(1 for h in health_list if h.ok)
    print(
        f"[watch] polled {len(health_list)} sources ({ok_sources} ok), "
        f"collected {len(all_events)} unique items"
    )
    for h in health_list:
        if not h.ok:
            print(f"[watch] WARN {h.name}: {h.error}")

    is_bootstrap = seed or (not state.initialized)
    if is_bootstrap:
        added = 0
        if not dry_run:
            # Never overwrite initialized state if 0 sources succeeded (network outage protection)
            if ok_sources > 0:
                added = state.mark_seen(all_events, now=now)
                state.save()
            else:
                print("[watch] ERROR: 0 sources reachable during bootstrap; state not saved.")
        preview = sorted(all_events, key=lambda e: e.published_at, reverse=True)[:3]
        snap = _write_watch_snapshot(output_dir, all_events, [], health_list, bootstrapped=True)
        print(
            f"[watch] bootstrap baseline indexed {added or len(all_events)} items -> {snap}"
        )

        sent_cards = 0
        if push_feishu and not dry_run and ok_sources > 0:
            from ..notify import FeishuNotifier

            notifier = FeishuNotifier()
            if notifier.configured:
                notifier.send_bootstrap_card(health_list, len(all_events), preview)
                sent_cards = 1
                print("[watch] sent Feishu bootstrap confirmation card")
            else:
                print("[watch] FEISHU_WEBHOOK_URL not set; skipped Feishu push")

        return {
            "bootstrapped": True,
            "sources_total": len(health_list),
            "sources_ok": ok_sources,
            "collected": len(all_events),
            "new_alerts": 0,
            "sent_cards": sent_cards,
            "snapshot": str(snap),
        }

    # Incremental mode: filter unseen & fresh items
    fresh_new: List[WatchEvent] = []
    stale_unseen: List[WatchEvent] = []
    for ev in all_events:
        if state.is_seen(ev):
            continue
        if ev.age_hours(now) <= max_age_hours:
            fresh_new.append(ev)
        else:
            stale_unseen.append(ev)

    # Pre-classify event type & cross-source resonance BEFORE sorting/truncation
    # so New Model Releases are guaranteed #1 priority and never dropped!
    for ev in fresh_new:
        etype, elabel = classify_event_type(ev)
        ev.event_type = etype
        ev.event_type_label = elabel
        ev.resonance_with = state.detect_resonance(
            ev, fresh_new, window_hours=resonance_window_hours, now=now
        )
        if ev.event_type == "new_model" or ev.resonance_with:
            ev.priority = "P0"

    fresh_new.sort(key=_event_sort_key)
    alerts_to_send = fresh_new[:max_alerts_per_run]
    if alerts_to_send:
        enrich_events(alerts_to_send, fetch_remote=not dry_run)
        # Re-sort after deep enrichment (e.g. README/LLM may refine event_type to new_model)
        for ev in alerts_to_send:
            if ev.event_type == "new_model" or ev.resonance_with:
                ev.priority = "P0"
        alerts_to_send.sort(key=_event_sort_key)

    snap = _write_watch_snapshot(output_dir, all_events, alerts_to_send, health_list, bootstrapped=False)
    print(
        f"[watch] new fresh={len(fresh_new)} (sending {len(alerts_to_send)}), "
        f"stale_archived={len(stale_unseen)} -> {snap}"
    )
    for ev in alerts_to_send:
        print(f"  -> [{ev.priority}] {ev.source_name}: {ev.title} ({ev.url})")

    sent_cards = 0
    if push_feishu and alerts_to_send and not dry_run:
        from ..notify import FeishuNotifier

        notifier = FeishuNotifier()
        if notifier.configured:
            sent_cards = notifier.deliver_watch_events(alerts_to_send)
            print(f"[watch] delivered {sent_cards} Feishu card(s) for {len(alerts_to_send)} alert(s)")
        else:
            print("[watch] FEISHU_WEBHOOK_URL not set; skipped Feishu push")

    if not dry_run and (fresh_new or stale_unseen):
        # Record all newly discovered items (including stale ones so they never trigger later)
        state.mark_seen(fresh_new + stale_unseen, now=now)
        state.save()
        print(f"[watch] state saved ({len(state.data['seen'])} total seen ids)")

    return {
        "bootstrapped": False,
        "sources_total": len(health_list),
        "sources_ok": ok_sources,
        "collected": len(all_events),
        "new_alerts": len(alerts_to_send),
        "sent_cards": sent_cards,
        "snapshot": str(snap),
    }
