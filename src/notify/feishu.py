from __future__ import annotations

import base64
import hashlib
import hmac
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import httpx

from ..models import TopicItem
from ..watch.enricher import EVENT_TYPE_META, classify_event_type
from ..watch.models import SourceHealth, WatchEvent

BJT = timezone(timedelta(hours=8))

TRACK_LABELS = {
    "ai_news": "AI 资讯",
    "ai_dev": "AI 开发",
    "ai_video": "AI 视频",
    "opensource_tools": "开源工具",
}

SOURCE_TYPE_BADGES = {
    "official_rss": "官方博客",
    "official_page": "官方更新",
    "github_repo": "GitHub 新仓",
    "github_release": "GitHub 发布",
    "github_breakout": "GitHub 飙升",
    "hf_model": "HF 官模首发",
    "modelscope_model": "魔搭官模首发",
    "hn_breakout": "HN 热议",
    "x_sniper": "X 一手动态",
}


def sign_feishu(timestamp: int, secret: str) -> str:
    """Compute official Feishu custom bot HMAC-SHA256 signature."""
    string_to_sign = f"{timestamp}\n{secret}"
    hmac_code = hmac.new(
        string_to_sign.encode("utf-8"),
        digestmod=hashlib.sha256,
    ).digest()
    return base64.b64encode(hmac_code).decode("utf-8")


def format_bjt_with_age(dt: datetime, now: Optional[datetime] = None) -> str:
    """Format timestamp in Beijing time plus human-readable relative age."""
    ref = now or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt_bjt = dt.astimezone(BJT)
    diff_min = max(0, int((ref - dt).total_seconds() // 60))
    if diff_min < 2:
        age_str = "刚刚"
    elif diff_min < 60:
        age_str = f"{diff_min} 分钟前"
    elif diff_min < 24 * 60:
        hours = diff_min // 60
        mins = diff_min % 60
        age_str = f"{hours} 小时 {mins} 分前" if mins else f"{hours} 小时前"
    else:
        days = diff_min // (24 * 60)
        age_str = f"{days} 天前"
    return f"{dt_bjt.strftime('%m-%d %H:%M')} BJT（{age_str}）"


def _escape_md(text: str) -> str:
    return (text or "").replace("\r", " ").strip()


class FeishuNotifier:
    """Send rich Interactive Cards to a Feishu custom group bot webhook."""

    def __init__(
        self,
        webhook_url: Optional[str] = None,
        secret: Optional[str] = None,
        timeout: float = 15.0,
    ) -> None:
        self.webhook_url = (
            webhook_url if webhook_url is not None else os.getenv("FEISHU_WEBHOOK_URL", "")
        ).strip()
        self.secret = (
            secret if secret is not None else os.getenv("FEISHU_WEBHOOK_SECRET", "")
        ).strip()
        self.timeout = timeout

    @property
    def configured(self) -> bool:
        return bool(self.webhook_url)

    def _post_payload(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if not self.webhook_url:
            raise ValueError("FEISHU_WEBHOOK_URL is not configured")

        body = dict(payload)
        if self.secret:
            ts = int(time.time())
            body["timestamp"] = str(ts)
            body["sign"] = sign_feishu(ts, self.secret)

        last_err: Optional[Exception] = None
        # Always bypass local HTTP proxy for domestic Feishu webhook endpoint
        with httpx.Client(timeout=self.timeout, trust_env=False) as client:
            for attempt in range(3):
                try:
                    resp = client.post(self.webhook_url, json=body)
                    resp.raise_for_status()
                    data = resp.json()
                    code = data.get("code", data.get("StatusCode", 0))
                    if code != 0:
                        msg = data.get("msg") or data.get("StatusMessage") or str(data)
                        raise RuntimeError(f"Feishu API error (code={code}): {msg}")
                    return data
                except Exception as exc:
                    last_err = exc
                    if attempt < 2:
                        time.sleep(0.8 * (attempt + 1))
        raise RuntimeError(f"Feishu webhook delivery failed: {last_err}")

    def send_card(
        self,
        header_title: str,
        template: str,
        markdown_sections: List[str],
        buttons: Optional[List[Dict[str, str]]] = None,
        note: str = "",
    ) -> Dict[str, Any]:
        """Build and deliver a Feishu Interactive Card."""
        elements: List[Dict[str, Any]] = []
        for idx, section in enumerate(markdown_sections):
            if idx > 0:
                elements.append({"tag": "hr"})
            elements.append({"tag": "markdown", "content": section})

        if buttons:
            actions = []
            for idx, btn in enumerate(buttons[:3]):
                actions.append(
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": btn["text"]},
                        "type": "primary" if idx == 0 else "default",
                        "url": btn["url"],
                    }
                )
            elements.append({"tag": "action", "actions": actions})

        if note:
            elements.append(
                {
                    "tag": "note",
                    "elements": [{"tag": "plain_text", "content": note}],
                }
            )

        payload = {
            "msg_type": "interactive",
            "card": {
                "config": {"wide_screen_mode": True, "enable_forward": True},
                "header": {
                    "template": template,
                    "title": {"tag": "plain_text", "content": header_title[:100]},
                },
                "elements": elements,
            },
        }
        return self._post_payload(payload)

    def send_test_card(self) -> Dict[str, Any]:
        """Send a connectivity verification card."""
        now_bjt = datetime.now(BJT).strftime("%Y-%m-%d %H:%M:%S BJT")
        return self.send_card(
            header_title="✅ AI 一手雷达 · 飞书推送联通成功",
            template="green",
            markdown_sections=[
                f"**测试时间**：{now_bjt}\n"
                "**当前通道**：GitHub Actions 云端 P0 突发雷达 → 飞书群机器人\n"
                "**说明**：收到这条卡片即表示 Webhook 与签名配置正常，后续大厂首发/开源黑马将在第一时间秒推到此群。"
            ],
            note="AI Topic Radar · 云端免本机 VPN 实时推送",
        )

    def send_bootstrap_card(
        self,
        health_list: List[SourceHealth],
        total_indexed: int,
        preview_events: List[WatchEvent],
    ) -> Dict[str, Any]:
        """Send initial silent-baseline summary card instead of flooding historical items."""
        ok_count = sum(1 for h in health_list if h.ok)
        fail_names = [h.name for h in health_list if not h.ok]
        now_bjt = datetime.now(BJT).strftime("%Y-%m-%d %H:%M BJT")

        lines = [
            f"**上线时间**：{now_bjt}",
            f"**信源状态**：{ok_count}/{len(health_list)} 正常（已静默归档基线 **{total_indexed}** 条历史动态，避免首次刷屏）",
        ]
        if fail_names:
            lines.append(f"**本次跳过/异常源**：{', '.join(fail_names[:6])}")

        sections = ["\n".join(lines)]
        if preview_events:
            preview_lines = ["**最新 3 条一手动态预览（供确认解析效果）**："]
            for ev in preview_events[:3]:
                ev_type = ev.event_type_label or classify_event_type(ev)[1]
                ts = format_bjt_with_age(ev.published_at)
                preview_lines.append(
                    f"- **[{ev_type} · {ev.source_name}]** [{_escape_md(ev.title)}]({ev.url})  `{ts}`"
                )
            sections.append("\n".join(preview_lines))

        return self.send_card(
            header_title="🛰️ AI P0 突袭雷达已上线（静默基线初始化完成）",
            template="blue",
            markdown_sections=sections,
            note="从下一次巡逻起，仅推送全新出现的 P0 突发动态",
        )

    def send_watch_event(self, event: WatchEvent) -> Dict[str, Any]:
        """Send a rich, multi-section P0/P1 breaking event card with clear type & workflow value."""
        badge = SOURCE_TYPE_BADGES.get(event.source_type, event.source_type)
        track_label = TRACK_LABELS.get(event.track, event.track)
        is_resonance = bool(event.resonance_with)

        etype = event.event_type
        elabel = event.event_type_label
        if not etype or not elabel:
            etype, elabel = classify_event_type(event)
        default_template = EVENT_TYPE_META.get(etype, ("📰 行业重磅动态", "blue"))[1]

        if etype == "new_model" and is_resonance:
            header = f"🚨⚡ [最高优 · 多源共振新模型] {event.source_name}"
            template = "red"
        elif etype == "new_model":
            header = f"🚨 [最高优 · 新模型发布] {event.source_name}"
            template = "red"
        elif is_resonance:
            header = f"⚡ [多源共振 · {elabel}] {event.source_name}"
            template = "red"
        else:
            pri_tag = "P0" if event.priority == "P0" else "P1"
            header = f"[{elabel} · {pri_tag}] {event.source_name}"
            template = default_template

        # Section 1: Title + Scannable Metadata
        meta_line1 = [
            f"**事件定性**：{elabel}",
            f"**渠道**：{badge}",
            f"**赛道**：{track_label}",
        ]
        meta_line2 = [f"**时间**：{format_bjt_with_age(event.published_at)}"]
        if event.metrics:
            metric_bits = []
            if "stars" in event.metrics and event.metrics["stars"] > 0:
                metric_bits.append(f"⭐ {int(event.metrics['stars'])}")
            if "points" in event.metrics and event.metrics["points"] > 0:
                metric_bits.append(f"▲ {int(event.metrics['points'])} pts")
            if "comments" in event.metrics and event.metrics["comments"] > 0:
                metric_bits.append(f"💬 {int(event.metrics['comments'])}")
            if metric_bits:
                meta_line2.append(f"**热度**：{' · '.join(metric_bits)}")

        sec1_lines = [
            f"**{_escape_md(event.title)}**",
            " | ".join(meta_line1),
            " | ".join(meta_line2),
        ]
        if is_resonance:
            sec1_lines.append(
                f"⚡ **跨源共振**：近 6 小时已在 `{', '.join(event.resonance_with)}` 同步出现，高度疑似重磅发布！"
            )

        sections = ["\n".join(sec1_lines)]

        # Section 2: Chinese Intro + Core Purpose + Highlights / Specs / Install
        sec2_lines: List[str] = []
        zh_text = _escape_md(event.zh_intro)
        raw_text = _escape_md(event.what_it_does or event.summary)
        if zh_text:
            if len(zh_text) > 420:
                zh_text = zh_text[:417].rstrip() + "..."
            sec2_lines.append(f"**🇨🇳 中文简介（它是干嘛的）**\n{zh_text}")
            if raw_text and raw_text != zh_text and raw_text[:40].lower() != zh_text[:40].lower():
                short_raw = raw_text[:200].rstrip() + ("..." if len(raw_text) > 200 else "")
                sec2_lines.append(f"**📄 原文摘录**\n{short_raw}")
        elif raw_text:
            if len(raw_text) > 460:
                raw_text = raw_text[:457].rstrip() + "..."
            sec2_lines.append(f"**📋 它是干嘛的 / 核心内容**\n{raw_text}")

        if event.highlights:
            hl_lines = ["**✨ 亮眼表现 & 关键规格**"]
            for h in event.highlights[:4]:
                hl_lines.append(f"• {_escape_md(h)}")
            sec2_lines.append("\n".join(hl_lines))

        if sec2_lines:
            sections.append("\n\n".join(sec2_lines))

        # Section 3: AI Workflow Fit + Shoot Angle + Related Links
        sec3_lines: List[str] = []
        if event.workflow_fit:
            sec3_lines.append(f"**⚡ AI 工作流价值**：{_escape_md(event.workflow_fit)}")
        if event.shoot_angle:
            sec3_lines.append(f"**🎬 实测 / 首发切入**：{_escape_md(event.shoot_angle)}")
        if event.related_links:
            rel_lines = ["**🔗 同批次关联链接 / 变体**："]
            for link in event.related_links[:5]:
                rel_lines.append(f"- [{_escape_md(link['title'])}]({link['url']})")
            sec3_lines.append("\n".join(rel_lines))

        if sec3_lines:
            sections.append("\n".join(sec3_lines))

        buttons = [{"text": "直达一手原文 / 仓库", "url": event.url}]
        if event.related_links:
            first_rel = event.related_links[0]
            if first_rel.get("url") and first_rel["url"] != event.url:
                buttons.append(
                    {
                        "text": first_rel.get("title", "查看关联链接")[:16],
                        "url": first_rel["url"],
                    }
                )

        return self.send_card(
            header_title=header,
            template=template,
            markdown_sections=sections,
            buttons=buttons,
            note="Ai蛋蛋 · 一手雷达（已自动抓取 README/原文核心用途并定性分类）",
        )

    def send_watch_bundle(self, events: List[WatchEvent]) -> Dict[str, Any]:
        """Bundle >=4 simultaneous alerts into one structured card with clear event types & purpose."""
        p0_cnt = sum(1 for e in events if e.priority == "P0")
        now_bjt = datetime.now(BJT).strftime("%m-%d %H:%M BJT")
        lines = [f"**捕获时间**：{now_bjt}（共 **{len(events)}** 条新动态，其中 P0 **{p0_cnt}** 条）\n"]
        for idx, ev in enumerate(events[:8], start=1):
            elabel = ev.event_type_label or classify_event_type(ev)[1]
            tag = f"⚡共振 · {elabel}" if ev.resonance_with else elabel
            brief = _escape_md(ev.zh_intro or ev.what_it_does or ev.summary)[:160]
            fit = f"\n  ↳ 工作流价值：{_escape_md(ev.workflow_fit)}" if ev.workflow_fit else ""
            brief_part = f"\n  🇨🇳 简介：{brief}" if brief else ""
            lines.append(
                f"**{idx}. [{tag} · {ev.source_name}]** [{_escape_md(ev.title)}]({ev.url}){brief_part}{fit}"
            )
        if len(events) > 8:
            lines.append(f"\n…另有 {len(events) - 8} 条已写入本次日志。")

        return self.send_card(
            header_title=f"🚨 [批量突袭] 同时捕获 {len(events)} 条 AI 一手新动态",
            template="red" if p0_cnt > 0 else "purple",
            markdown_sections=["\n".join(lines)],
            buttons=[{"text": "打开首条重点原文", "url": events[0].url}],
            note="已自动合并同批次多条更新，并标注事件性质与核心用途",
        )

    def deliver_watch_events(self, events: List[WatchEvent]) -> int:
        """Deliver alerts: New Model Releases ALWAYS go first as VIP solo red cards; never buried in a bundle."""
        if not events:
            return 0

        vip_models: List[WatchEvent] = []
        others: List[WatchEvent] = []
        for ev in events:
            etype = ev.event_type or classify_event_type(ev)[0]
            if etype == "new_model":
                vip_models.append(ev)
            else:
                others.append(ev)

        sent = 0
        # 1. Always deliver New Model Releases first as dedicated full-detail VIP red cards (cap 5)
        for ev in vip_models[:5]:
            if sent > 0:
                time.sleep(0.45)
            self.send_watch_event(ev)
            sent += 1
        if len(vip_models) > 5:
            time.sleep(0.45)
            self.send_watch_bundle(vip_models[5:])
            sent += 1

        # 2. Deliver remaining Skill / Workflow / News events (bundle if >=4)
        if len(others) >= 4:
            if sent > 0:
                time.sleep(0.45)
            self.send_watch_bundle(others)
            sent += 1
        else:
            for ev in others:
                if sent > 0:
                    time.sleep(0.45)
                self.send_watch_event(ev)
                sent += 1
        return sent

    def send_daily_digest(
        self,
        items: List[TopicItem],
        tracks_cfg: Dict[str, Any],
        date_str: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Send the daily 08:30 BJT 4-track curated topic digest card."""
        day = date_str or datetime.now(BJT).strftime("%Y-%m-%d")
        sections: List[str] = [
            f"精选过去 72 小时全网高热度 / 跨平台共振 AI 选题，共 **{len(items)}** 条进入候选池（按四大赛道展示 Top 4）。"
        ]

        for track_id, cfg in tracks_cfg.items():
            label = cfg.get("label", track_id)
            matched = [it for it in items if track_id in it.tracks][:4]
            if not matched:
                continue
            block = [f"**【{label}】**"]
            for idx, it in enumerate(matched, start=1):
                res = " ⚡共振" if len(it.resonance_sources) > 1 else ""
                block.append(
                    f"{idx}. [{_escape_md(it.title)}]({it.url}) `{it.source}`{res}"
                )
            sections.append("\n".join(block))

        return self.send_card(
            header_title=f"☀️ AI 每日四赛道选题早报（{day}）",
            template="blue",
            markdown_sections=sections,
            note="适合做深度拆解 / 二波精装旗舰片 · 由 GitHub Actions 每日定时送达",
        )
