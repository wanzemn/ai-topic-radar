from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List

import yaml
from dotenv import load_dotenv

from .exporter import export_candidates
from .models import TopicItem
from .notify import FeishuNotifier
from .providers import (
    GitHubFetcher,
    HuggingFaceFetcher,
    RedditFetcher,
    XStubFetcher,
    YouTubeFetcher,
)
from .providers.base import make_http_client
from .providers.youtube import resolve_channel_id
from .scoring import score_and_rank
from .storage import RadarStorage
from .watch import run_watch

ROOT_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT_DIR / "config" / "sources.yaml"
WATCH_CONFIG_PATH = ROOT_DIR / "config" / "watch_sources.yaml"
DB_PATH = ROOT_DIR / "data" / "radar.db"
WATCH_STATE_PATH = ROOT_DIR / "data" / "watch_state.json"
OUTPUT_DIR = ROOT_DIR / "output"


def load_config(path: Path = CONFIG_PATH) -> Dict[str, Any]:
    with path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def run_fetch(config: Dict[str, Any], sources: List[str] | None = None) -> List[TopicItem]:
    providers = {
        "github": GitHubFetcher(config),
        "huggingface": HuggingFaceFetcher(config),
        "youtube": YouTubeFetcher(config),
        "reddit": RedditFetcher(config),
        "x": XStubFetcher(config),
    }
    selected = [s.lower() for s in sources] if sources else list(providers.keys())
    all_items: List[TopicItem] = []

    with ThreadPoolExecutor(max_workers=len(selected)) as pool:
        futures = {
            pool.submit(providers[name].fetch): name
            for name in selected
            if name in providers
        }
        for future in as_completed(futures):
            name = futures[future]
            try:
                rows = future.result()
                print(f"[fetch] {name}: {len(rows)} items")
                all_items.extend(rows)
            except Exception as exc:
                print(f"[fetch] {name} crashed: {exc}")

    return all_items


def cmd_resolve_yt(config: Dict[str, Any]) -> None:
    channels = (config.get("youtube") or {}).get("channels") or []
    updated = 0
    with make_http_client(timeout=20.0) as client:
        for ch in channels:
            if ch.get("channel_id"):
                continue
            handle = (ch.get("handle") or "").strip()
            if not handle:
                continue
            cid = resolve_channel_id(client, handle)
            if cid:
                ch["channel_id"] = cid
                updated += 1
                print(f"[resolve-yt] {ch.get('name') or handle} -> {cid}")
            else:
                print(f"[resolve-yt] failed to resolve {handle}")

    if updated > 0:
        CONFIG_PATH.write_text(
            yaml.safe_dump(config, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )
        print(f"[resolve-yt] saved {updated} channel_id(s) to {CONFIG_PATH}")
    else:
        print("[resolve-yt] no new channel_id resolved")


def cmd_export(
    config: Dict[str, Any],
    top_n: int,
    lookback_hours: int,
    include_exported: bool,
    mark_exported: bool,
    push_feishu: bool = False,
) -> Dict[str, Path]:
    storage = RadarStorage(DB_PATH)
    try:
        candidates = storage.load_recent_items(
            lookback_hours=lookback_hours, include_exported=include_exported
        )
        ranked = score_and_rank(candidates, config.get("tracks", {}), top_n=top_n)
        paths = export_candidates(ranked, config.get("tracks", {}), OUTPUT_DIR)
        if mark_exported:
            storage.mark_exported([item.uid for item in ranked])
        print(
            f"[export] {len(ranked)}/{len(candidates)} items -> {paths['md']} & {paths['json']}"
        )
        if push_feishu:
            notifier = FeishuNotifier()
            if notifier.configured:
                if ranked:
                    notifier.send_daily_digest(ranked, config.get("tracks", {}))
                    print(f"[export] pushed daily digest ({len(ranked)} items) to Feishu")
                else:
                    print("[export] no ranked items to push to Feishu")
            else:
                print("[export] FEISHU_WEBHOOK_URL not set; skipped Feishu daily digest push")
        return paths
    finally:
        storage.close()


def main() -> None:
    load_dotenv(ROOT_DIR / ".env")
    parser = argparse.ArgumentParser(description="AI Topic Radar CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_fetch = sub.add_parser("fetch", help="Fetch topics from enabled sources")
    p_fetch.add_argument("--sources", nargs="*", help="Subset: github huggingface youtube reddit x")

    p_export = sub.add_parser("export", help="Rank and export candidates")
    p_export.add_argument("--top", type=int, default=35)
    p_export.add_argument("--hours", type=int, default=72)
    p_export.add_argument("--include-exported", action="store_true")
    p_export.add_argument("--no-mark", action="store_true")
    p_export.add_argument("--push-feishu", action="store_true", help="Push daily 4-track digest to Feishu")

    p_run = sub.add_parser("run", help="Fetch and export in one command")
    p_run.add_argument("--sources", nargs="*")
    p_run.add_argument("--top", type=int, default=35)
    p_run.add_argument("--hours", type=int, default=72)
    p_run.add_argument("--include-exported", action="store_true")
    p_run.add_argument("--no-mark", action="store_true")
    p_run.add_argument("--push-feishu", action="store_true", help="Push daily 4-track digest to Feishu")

    p_watch = sub.add_parser("watch", help="Run P0 first-hand breaking news watch cycle")
    p_watch.add_argument("--config", type=Path, default=WATCH_CONFIG_PATH)
    p_watch.add_argument("--state", type=Path, default=WATCH_STATE_PATH)
    p_watch.add_argument("--push-feishu", action="store_true", help="Send P0/P1 alerts to Feishu")
    p_watch.add_argument("--seed", action="store_true", help="Silent baseline init without alert flood")
    p_watch.add_argument("--dry-run", action="store_true", help="Fetch and preview without writing state or pushing")

    sub.add_parser("test-feishu", help="Send a test Interactive Card to Feishu webhook")
    sub.add_parser("resolve-yt", help="Resolve YouTube @handles to channel_ids in sources.yaml")

    args = parser.parse_args()

    if args.command == "test-feishu":
        notifier = FeishuNotifier()
        if not notifier.configured:
            raise SystemExit("FEISHU_WEBHOOK_URL is not set in .env or environment variables.")
        notifier.send_test_card()
        print("[test-feishu] OK: test card delivered to Feishu!")
        return

    if args.command == "watch":
        watch_cfg = load_config(args.config)
        run_watch(
            watch_cfg=watch_cfg,
            state_path=args.state,
            output_dir=OUTPUT_DIR,
            push_feishu=args.push_feishu,
            seed=args.seed,
            dry_run=args.dry_run,
        )
        return

    config = load_config()

    if args.command == "resolve-yt":
        cmd_resolve_yt(config)
        return

    if args.command in ("fetch", "run"):
        items = run_fetch(config, getattr(args, "sources", None))
        storage = RadarStorage(DB_PATH)
        try:
            stats = storage.upsert_items(items)
            print(f"[storage] inserted={stats['inserted']}, updated={stats['updated']}")
        finally:
            storage.close()

    if args.command in ("export", "run"):
        cmd_export(
            config,
            top_n=args.top,
            lookback_hours=args.hours,
            include_exported=args.include_exported,
            mark_exported=not args.no_mark,
            push_feishu=args.push_feishu,
        )


if __name__ == "__main__":
    main()
