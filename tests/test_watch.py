from __future__ import annotations

import base64
import hashlib
import hmac
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from src.notify.feishu import FeishuNotifier, sign_feishu
from src.watch.enricher import classify_event_type, enrich_event
from src.watch.engine import run_watch
from src.watch.fetchers import (
    _group_model_events,
    _is_minor_or_major_release,
    fetch_page_monitor,
)
from src.watch.models import SourceHealth, WatchEvent
from src.watch.state import WatchState, extract_event_entities


class _DummyResponse:
    def __init__(self, text: str, status_code: int = 200) -> None:
        self.text = text
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _DummyClient:
    def __init__(self, html: str) -> None:
        self._html = html

    def __enter__(self) -> "_DummyClient":
        return self

    def __exit__(self, *args) -> None:
        return None

    def get(self, url: str, **kwargs) -> _DummyResponse:
        return _DummyResponse(self._html)


class WatchRadarTests(unittest.TestCase):
    def test_feishu_hmac_signature(self) -> None:
        ts = 1734250000
        secret = "test_secret_123"
        expected = base64.b64encode(
            hmac.new(f"{ts}\n{secret}".encode("utf-8"), digestmod=hashlib.sha256).digest()
        ).decode("utf-8")
        self.assertEqual(sign_feishu(ts, secret), expected)

    def test_semver_minor_major_filter(self) -> None:
        self.assertTrue(_is_minor_or_major_release("v2.0.0"))
        self.assertTrue(_is_minor_or_major_release("2.3.0"))
        self.assertTrue(_is_minor_or_major_release("v0.14"))
        self.assertTrue(_is_minor_or_major_release("deepseek-v4.1-1214"))
        self.assertFalse(_is_minor_or_major_release("v2.1.43"))
        self.assertFalse(_is_minor_or_major_release("1.0.7"))
        self.assertFalse(_is_minor_or_major_release("n8n@1.123.109"))
        self.assertFalse(_is_minor_or_major_release("v2", "## [2.50.12] (2026-12-15)"))
        self.assertTrue(_is_minor_or_major_release("v2", "## [2.51.0] (2026-12-15)"))

    def test_model_family_grouping_and_sibling_dedup(self) -> None:
        now = datetime.now(timezone.utc)
        ev1 = WatchEvent(
            uid="hf:orgmodel:qwen/qwen4-35b-a3b",
            source_type="hf_model",
            source_name="HuggingFace · Qwen",
            priority="P0",
            title="官模首发：Qwen/Qwen4-35B-A3B",
            url="https://huggingface.co/Qwen/Qwen4-35B-A3B",
            published_at=now,
            metrics={"org": "Qwen", "model_name": "Qwen4-35B-A3B"},
            entities=["qwen4-35b-a3b"],
        )
        ev2 = WatchEvent(
            uid="hf:orgmodel:qwen/qwen4-35b-a3b-fp8",
            source_type="hf_model",
            source_name="HuggingFace · Qwen",
            priority="P0",
            title="官模首发：Qwen/Qwen4-35B-A3B-FP8",
            url="https://huggingface.co/Qwen/Qwen4-35B-A3B-FP8",
            published_at=now,
            metrics={"org": "Qwen", "model_name": "Qwen4-35B-A3B-FP8"},
            entities=["qwen4-35b-a3b"],
        )
        grouped = _group_model_events([ev2, ev1])
        self.assertEqual(len(grouped), 1)
        self.assertEqual(grouped[0].uid, ev1.uid)
        self.assertEqual(len(grouped[0].related_links), 1)
        self.assertEqual(grouped[0].related_links[0]["url"], ev2.url)

        with tempfile.TemporaryDirectory() as tmp:
            state = WatchState(Path(tmp) / "state.json")
            state.mark_seen(grouped, now=now)
            # Both primary and sibling URL must be considered seen
            self.assertTrue(state.is_seen(ev1))
            self.assertTrue(state.is_seen(ev2))

    def test_deepseek_headings_page_parser(self) -> None:
        sample_html = """
        <html><body><article>
          <h2 id="时间-2026-12-14">时间: 2026-12-14</h2>
          <h3 id="deepseek-v41-flash-1214-更新">DeepSeek-V4.1-Flash-1214 更新</h3>
          <p>桌面操控与代码工程大幅升级，价格不变。</p>
          <h2 id="时间-2026-11-13">时间: 2026-11-13</h2>
          <h3 id="发布全家桶应用-api">发布全家桶应用 API</h3>
          <p>全面开放新能力。</p>
        </article></body></html>
        """
        cfg = {
            "name": "DeepSeek 官方更新日志",
            "url": "https://api-docs.deepseek.com/zh-cn/updates",
            "mode": "headings",
            "heading_selector": "article h2, article h3",
            "track": "ai_news",
            "priority": "P0",
            "max_items": 5,
        }
        with patch("src.watch.fetchers.make_watch_client", return_value=_DummyClient(sample_html)):
            events, health = fetch_page_monitor(cfg)
        self.assertTrue(health.ok)
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0].title, "DeepSeek-V4.1-Flash-1214 更新")
        self.assertEqual(events[0].published_at.strftime("%Y-%m-%d"), "2026-12-14")
        self.assertIn("价格不变", events[0].summary)
        self.assertIn("#deepseek-v41-flash-1214-更新", events[0].url)

    def test_bootstrap_incremental_and_cross_source_resonance(self) -> None:
        now = datetime.now(timezone.utc)
        initial_ev = WatchEvent(
            uid="page:deepseek-old",
            source_type="official_page",
            source_name="DeepSeek 官方更新日志",
            priority="P0",
            title="DeepSeek-V4.1-Flash-1017 Update",
            url="https://api-docs.deepseek.com/zh-cn/updates#old",
            published_at=now - timedelta(days=5),
            entities=extract_event_entities("DeepSeek-V4.1-Flash-1017"),
        )
        gh_new = WatchEvent(
            uid="gh:repo:deepseek-ai/deepseek-v4.5",
            source_type="github_repo",
            source_name="GitHub · deepseek-ai",
            priority="P0",
            title="新公开仓库：deepseek-ai/DeepSeek-V4.5",
            url="https://github.com/deepseek-ai/DeepSeek-V4.5",
            published_at=now - timedelta(minutes=3),
            entities=extract_event_entities("deepseek-ai/DeepSeek-V4.5"),
        )
        hf_new = WatchEvent(
            uid="hf:orgmodel:deepseek-ai/deepseek-v4.5",
            source_type="hf_model",
            source_name="HuggingFace · deepseek-ai",
            priority="P0",
            title="官模首发：deepseek-ai/DeepSeek-V4.5",
            url="https://huggingface.co/deepseek-ai/DeepSeek-V4.5",
            published_at=now - timedelta(minutes=1),
            entities=extract_event_entities("deepseek-ai/DeepSeek-V4.5"),
        )
        ok_health = [SourceHealth(name="MockSource", category="official_page", ok=True, count=1)]

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "watch_state.json"
            out_dir = Path(tmp) / "output"
            sent_payloads = []

            def fake_post(self_notifier, payload):
                sent_payloads.append(payload)
                return {"code": 0}

            with patch.object(FeishuNotifier, "_post_payload", fake_post), patch.dict(
                "os.environ", {"FEISHU_WEBHOOK_URL": "https://open.feishu.cn/open-apis/bot/v2/hook/mock"}
            ):
                # Run 1: Bootstrap silently indexes historical event + sends 1 bootstrap card
                with patch("src.watch.engine.collect_watch_events", return_value=([initial_ev], ok_health)):
                    r1 = run_watch({}, state_path, out_dir, push_feishu=True)
                self.assertTrue(r1["bootstrapped"])
                self.assertEqual(r1["new_alerts"], 0)
                self.assertEqual(len(sent_payloads), 1)
                self.assertIn("静默基线初始化完成", sent_payloads[0]["card"]["header"]["title"]["content"])

                # Run 2: New GitHub + HF drop for same model -> triggers cross-source resonance!
                sent_payloads.clear()
                with patch("src.watch.engine.collect_watch_events", return_value=([initial_ev, gh_new, hf_new], ok_health)):
                    r2 = run_watch({}, state_path, out_dir, push_feishu=True)
                self.assertFalse(r2["bootstrapped"])
                self.assertEqual(r2["new_alerts"], 2)
                self.assertEqual(len(sent_payloads), 2)
                self.assertIn("多源共振", sent_payloads[0]["card"]["header"]["title"]["content"])

                # Run 3: Same items again -> 0 duplicate alerts!
                sent_payloads.clear()
                with patch("src.watch.engine.collect_watch_events", return_value=([initial_ev, gh_new, hf_new], ok_health)):
                    r3 = run_watch({}, state_path, out_dir, push_feishu=True)
                self.assertEqual(r3["new_alerts"], 0)
                self.assertEqual(len(sent_payloads), 0)

    def test_bundle_card_for_four_or_more_events(self) -> None:
        now = datetime.now(timezone.utc)
        events = [
            WatchEvent(
                uid=f"rss:item-{i}",
                source_type="official_rss",
                source_name="OpenAI News",
                priority="P0",
                title=f"Launch #{i}",
                url=f"https://openai.com/news/launch-{i}",
                published_at=now,
            )
            for i in range(5)
        ]
        sent = []
        with patch.object(FeishuNotifier, "_post_payload", lambda self, p: sent.append(p) or {"code": 0}):
            notifier = FeishuNotifier(webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/mock")
            cards = notifier.deliver_watch_events(events)
        self.assertEqual(cards, 1)
        self.assertEqual(len(sent), 1)
        self.assertIn("批量突袭", sent[0]["card"]["header"]["title"]["content"])

    def test_markdown_headings_parser_for_gemini_and_claude(self) -> None:
        sample_md = """
> ## AI Agent Context
> - ignore quote block

# Release notes

## December 11, 2026 {#12-11-2026}

*   **Gemini 4 prompt caching updates**: Cache writes on all Gemini 4 models
    now support 5-minute TTL.

## December 10, 2026 {#12-10-2026}

*   **Gemini Transcribe 1**: Paid-tier pricing is 37% lower.
"""
        cfg = {
            "name": "Gemini API Changelog",
            "url": "https://ai.google.dev/gemini-api/docs/changelog.md.txt",
            "display_url": "https://ai.google.dev/gemini-api/docs/changelog",
            "mode": "markdown_headings",
            "track": "ai_dev",
            "priority": "P0",
            "max_items": 5,
        }
        with patch("src.watch.fetchers.make_watch_client", return_value=_DummyClient(sample_md)):
            events, health = fetch_page_monitor(cfg)
        self.assertTrue(health.ok)
        self.assertEqual(len(events), 2)
        self.assertIn("Gemini 4 prompt caching updates", events[0].title)
        self.assertEqual(events[0].published_at.strftime("%Y-%m-%d"), "2026-12-11")
        self.assertEqual(events[0].url, "https://ai.google.dev/gemini-api/docs/changelog#12-11-2026")
        self.assertIn("5-minute TTL", events[0].summary)

    def test_event_type_classification_and_readme_enrichment(self) -> None:
        now = datetime.now(timezone.utc)
        skill_ev = WatchEvent(
            uid="gh:breakout:demo/super-claude-skill",
            source_type="github_breakout",
            source_name="Skill / Agent 提效神器",
            priority="P0",
            title="demo/super-claude-skill（72h 破 320 Star）",
            url="https://github.com/demo/super-claude-skill",
            published_at=now,
            summary="A Claude Code skill pack that automates PR reviews and browser QA.",
            track="ai_dev",
            metrics={"stars": 320},
        )
        model_ev = WatchEvent(
            uid="page:deepseek-1214",
            source_type="official_page",
            source_name="DeepSeek 官方更新日志",
            priority="P0",
            title="DeepSeek-V4.1-Flash-1214 更新",
            url="https://api-docs.deepseek.com/zh-cn/updates#deepseek-v41-flash-1214",
            published_at=now,
            summary="桌面操控与代码工程大幅升级，价格不变。",
            track="ai_news",
        )
        self.assertEqual(classify_event_type(skill_ev)[0], "skill_tool")
        self.assertEqual(classify_event_type(model_ev)[0], "new_model")

        fake_readme_lead = "Automate multi-step coding workflows, visual regression checks, and one-click PR fixes inside Claude Code."
        fake_bullets = ["语言：TypeScript | 协议：MIT", "Zero-config browser QA runner", "Works with MCP tools"]
        with patch(
            "src.watch.enricher._fetch_github_enrichment",
            return_value=(fake_readme_lead, fake_bullets, "npx super-claude-skill init"),
        ), patch("src.watch.enricher._llm_analyze_event", return_value=None), patch(
            "src.watch.enricher.translate_to_zh",
            side_effect=lambda txt, max_len=480: "自动在 Claude Code 内完成多步编码工作流与 PR 自动修复的提效 Skill。"
            if "Automate" in txt or "Claude Code skill pack" in txt
            else "支持零配置浏览器质检与 MCP 工具集成",
        ):
            enrich_event(skill_ev, fetch_remote=True)

        self.assertEqual(skill_ev.event_type, "skill_tool")
        self.assertIn("提效 Skill", skill_ev.event_type_label)
        self.assertIn("自动在 Claude Code", skill_ev.zh_intro)
        self.assertIn("npx super-claude-skill init", "\n".join(skill_ev.highlights))
        self.assertTrue(skill_ev.workflow_fit)
        self.assertTrue(skill_ev.shoot_angle)

        sent = []
        with patch.object(FeishuNotifier, "_post_payload", lambda self, p: sent.append(p) or {"code": 0}):
            n = FeishuNotifier(webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/mock")
            n.send_watch_event(skill_ev)
        card = sent[0]["card"]
        self.assertEqual(card["header"]["template"], "purple")
        self.assertIn("提效 Skill", card["header"]["title"]["content"])
        card_text = "\n".join(el.get("content", "") for el in card["elements"])
        self.assertIn("事件定性", card_text)
        self.assertIn("中文简介", card_text)
        self.assertIn("亮眼表现", card_text)
        self.assertIn("AI 工作流价值", card_text)
        self.assertIn("实测 / 首发切入", card_text)

    def test_new_model_is_always_vip_solo_first_even_with_bundle(self) -> None:
        now = datetime.now(timezone.utc)
        skill_events = [
            WatchEvent(
                uid=f"gh:breakout:demo/skill-{i}",
                source_type="github_breakout",
                source_name="Skill / Agent 提效神器",
                priority="P0",
                title=f"demo/claude-skill-{i}",
                url=f"https://github.com/demo/claude-skill-{i}",
                published_at=now,
                event_type="skill_tool",
                event_type_label="🧩 提效 Skill / 插件",
            )
            for i in range(4)
        ]
        model_ev = WatchEvent(
            uid="hf:orgmodel:deepseek-ai/deepseek-v5",
            source_type="hf_model",
            source_name="HuggingFace · deepseek-ai",
            priority="P0",
            title="官模首发：deepseek-ai/DeepSeek-V5",
            url="https://huggingface.co/deepseek-ai/DeepSeek-V5",
            published_at=now - timedelta(minutes=10),
            event_type="new_model",
            event_type_label="🚀 新模型发布",
        )
        sent = []
        with patch.object(FeishuNotifier, "_post_payload", lambda self, p: sent.append(p) or {"code": 0}):
            notifier = FeishuNotifier(webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/mock")
            # Pass model AFTER 4 skills -> model must still go first as VIP red solo card!
            cards = notifier.deliver_watch_events(skill_events + [model_ev])
        self.assertEqual(cards, 2)
        self.assertEqual(len(sent), 2)
        self.assertIn("最高优 · 新模型发布", sent[0]["card"]["header"]["title"]["content"])
        self.assertEqual(sent[0]["card"]["header"]["template"], "red")
        self.assertIn("批量突袭", sent[1]["card"]["header"]["title"]["content"])


if __name__ == "__main__":
    unittest.main()
