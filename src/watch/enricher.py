from __future__ import annotations

import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple

import httpx
from bs4 import BeautifulSoup

from .fetchers import make_watch_client
from .models import WatchEvent

EVENT_TYPE_META: Dict[str, Tuple[str, str]] = {
    "new_model": ("🚀 新模型发布", "red"),
    "skill_tool": ("🧩 提效 Skill / 插件", "purple"),
    "workflow_mcp": ("🔌 AI 工作流 / Agent 工具", "indigo"),
    "video_media": ("🎬 AI 视频 / 图像 / 音频", "turquoise"),
    "api_release": ("⚙️ 版本 / API 升级", "orange"),
    "industry_news": ("📰 行业重磅动态", "blue"),
}

SKILL_KW = (
    "skill", "skills", "claude-code", "claude code", "slash command", "cursor rule",
    "antigravity", "prompt template", "plugin", "extension", "copilot", "coding agent",
    "code review", "devtools", "cli tool", "terminal agent", "productivity",
)
WORKFLOW_KW = (
    "mcp", "model context protocol", "workflow", "automation", "n8n", "dify", "langgraph",
    "agentic", "multi-agent", "browser-use", "computer-use", "computer use", "desktop",
    "orchestrat", "pipeline", "rag", "memory", "sandbox", "subagent", "tool use", "agent",
)
VIDEO_KW = (
    "comfyui", "text-to-video", "image-to-video", "video generation", "video-to-video",
    "wan2", "wan-", "hunyuan", "kling", "seedance", "flux", "sora", "veo", "ltx",
    "tts", "speech", "voice", "audio", "talking head", "lip-sync", "diffusion", "image generation",
)
MODEL_KW = (
    "weights", "checkpoint", "parameters", "billion param", "moe", "pretrain", "open-weight",
    "open weight", "base model", "instruct", "reasoning model", "benchmark", "flash",
    "deepseek-", "qwen", "llama", "gemma", "gemini", "claude 4", "claude 5", "gpt-5", "gpt-6",
    "glm-", "kimi", "minimax", "mistral", "grok",
)
INDUSTRY_KW = (
    "ipo", "sec", "s-1", "roadshow", "funding", "valuation", "partnership", "gsa",
    "government", "policy", "cryptography", "insurance", "norad", "santa", "lawsuit",
    "acquisition", "acquires", "board", "foundation",
)

INSTALL_CMD_RE = re.compile(
    r"(?:^|\n|\s)((?:npx|npm install|pnpm add|uvx|uv tool install|pip install|brew install|cargo install|claude mcp add|docker run|git clone)\s+[^\n`\"']{3,90})",
    re.I,
)
METRIC_FACT_RE = re.compile(
    r"(?:\$\d+(?:\.\d+)?(?:/\w+)?|\d+(?:\.\d+)?\s*(?:%|x\b|倍|B\b|M\b|K\s*context|tokens|fps|ms|GB|hours|分钟|美元))",
    re.I,
)
CJK_RE = re.compile(r"[\u4e00-\u9fff]")
ASCII_LETTER_RE = re.compile(r"[A-Za-z]")


def needs_zh_translation(text: str) -> bool:
    """Return True when text is predominantly non-Chinese (e.g. English) and worth translating."""
    if not text or len(text.strip()) < 12:
        return False
    cjk_cnt = len(CJK_RE.findall(text))
    en_cnt = len(ASCII_LETTER_RE.findall(text))
    if en_cnt < 12:
        return False
    return (cjk_cnt / max(1, cjk_cnt + en_cnt)) < 0.14


def translate_to_zh(text: str, max_len: int = 480) -> str:
    """Zero-key English->Chinese translation using Google GTX with MyMemory fallback."""
    src = re.sub(r"\s+", " ", (text or "").strip())[:max_len]
    if not src:
        return ""
    if not needs_zh_translation(src):
        return src

    # Tier 1: Google Translate public GTX endpoint (fast, zero-key, stable on overseas runners)
    try:
        with make_watch_client(timeout=8.0) as client:
            resp = client.get(
                "https://translate.googleapis.com/translate_a/single",
                params={"client": "gtx", "sl": "auto", "tl": "zh-CN", "dt": "t", "q": src},
            )
            if resp.status_code == 200:
                payload = resp.json()
                if isinstance(payload, list) and payload and isinstance(payload[0], list):
                    joined = "".join(str(seg[0]) for seg in payload[0] if seg and seg[0])
                    if joined.strip():
                        return joined.strip()
    except Exception:
        pass

    # Tier 2: MyMemory public fallback (free, no key)
    try:
        with make_watch_client(timeout=8.0) as client:
            resp = client.get(
                "https://api.mymemory.translated.net/get",
                params={"q": src[:450], "langpair": "en|zh-CN"},
            )
            if resp.status_code == 200:
                translated = ((resp.json().get("responseData") or {}).get("translatedText") or "").strip()
                if translated and "MYMEMORY WARNING" not in translated.upper():
                    return translated
    except Exception:
        pass

    return ""


def classify_event_type(event: WatchEvent, extra_text: str = "") -> Tuple[str, str]:
    """Deterministically classify event into high-clarity creator categories."""
    blob = f"{event.title} {event.summary} {event.url} {extra_text[:1200]}".lower()

    if event.source_type in ("hf_model", "modelscope_model"):
        if any(k in blob for k in VIDEO_KW):
            return "video_media", EVENT_TYPE_META["video_media"][0]
        return "new_model", EVENT_TYPE_META["new_model"][0]

    # Check Skill / Workflow first for GitHub repos & tool releases so dev tools aren't mislabeled as models
    if event.source_type in ("github_repo", "github_release", "github_breakout"):
        if any(k in blob for k in VIDEO_KW):
            return "video_media", EVENT_TYPE_META["video_media"][0]
        if any(k in blob for k in SKILL_KW):
            return "skill_tool", EVENT_TYPE_META["skill_tool"][0]
        if any(k in blob for k in WORKFLOW_KW):
            return "workflow_mcp", EVENT_TYPE_META["workflow_mcp"][0]
        if event.source_type == "github_release":
            return "api_release", EVENT_TYPE_META["api_release"][0]
        if any(k in blob for k in MODEL_KW):
            return "new_model", EVENT_TYPE_META["new_model"][0]
        return "workflow_mcp", EVENT_TYPE_META["workflow_mcp"][0]

    # Official newsrooms / RSS / Changelogs / HN
    if any(k in blob for k in INDUSTRY_KW) and not any(
        w in event.title.lower() for w in ("release", "launch", "introducing", "v4", "v5", "model")
    ):
        return "industry_news", EVENT_TYPE_META["industry_news"][0]
    if any(k in blob for k in VIDEO_KW):
        return "video_media", EVENT_TYPE_META["video_media"][0]
    if any(k in blob for k in SKILL_KW):
        return "skill_tool", EVENT_TYPE_META["skill_tool"][0]
    if "changelog" in event.source_name.lower() or "release notes" in event.source_name.lower():
        if any(w in event.title.lower() for w in ("flash", "pro", "v4", "v5", "transcribe", "opus", "sonnet", "haiku", "model")):
            return "new_model", EVENT_TYPE_META["new_model"][0]
        return "api_release", EVENT_TYPE_META["api_release"][0]
    if any(k in blob for k in WORKFLOW_KW):
        return "workflow_mcp", EVENT_TYPE_META["workflow_mcp"][0]
    if any(k in blob for k in MODEL_KW):
        return "new_model", EVENT_TYPE_META["new_model"][0]
    return "industry_news", EVENT_TYPE_META["industry_news"][0]


def _infer_workflow_fit_and_angle(event: WatchEvent, text_blob: str) -> Tuple[str, str]:
    """Generate creator-focused workflow fit tags and fast-shoot angle."""
    low = text_blob.lower()
    fits: List[str] = []
    if any(k in low for k in ("skill", "claude-code", "cursor", "codex", "antigravity", "slash command")):
        fits.append("可直接装进 AI 编程/Agent 提效链路")
    if any(k in low for k in ("mcp", "model context protocol", "tool", "connector")):
        fits.append("MCP 插件能力，适合串联跨软件工作流")
    if any(k in low for k in ("browser", "desktop", "computer-use", "gui", "playwright", "automation")):
        fits.append("支持电脑/浏览器自动操控，极易出实测演示画面")
    if any(k in low for k in ("comfyui", "video", "image", "speech", "tts", "audio", "subtitle", "editing")):
        fits.append("直击视频/音频/图文创作生产提效")
    if any(k in low for k in ("price", "pricing", "free", "open source", "mit", "apache", "local", "self-hosted", "cache", "价格", "免费")):
        fits.append("低成本 / 开源可本地复现，观众实操转化率高")
    if any(k in low for k in ("multi-agent", "workflow", "orchestrat", "n8n", "dify", "langgraph", "pipeline")):
        fits.append("多智能体/自动化编排，适合做效率翻倍对比")

    if not fits:
        if event.event_type == "new_model":
            fits.append("新模型一线发布，适合抢 90 分钟实测首发")
        elif event.event_type == "api_release":
            fits.append("官方 API/能力更新，适合拆解对开发与工作流的直接影响")
        else:
            fits.append("高关注度行业动态，按需决定是否跟进点评")

    angle_map = {
        "new_model": "建议先跑 1 个 15 分钟真实任务录屏（对比老版本/竞品的价格与输出质量），直接用快反模式出片。",
        "skill_tool": "最适合录「装前 vs 装后」实操对比：直接展示装上这个 Skill/工具后省掉多少手工步骤。",
        "workflow_mcp": "重点录一段「一句话自动跑通多步工作流」的一镜到底录屏，讲清它替代了哪段重复劳动。",
        "video_media": "直接放原生实测生成样片 + 参数/本地显存门槛对比，前 3 秒先亮效果再讲原理。",
        "api_release": "聚焦「老用户能省多少钱 / 新功能解决哪个老卡点」，给出一句可直接复用的配置改动。",
        "industry_news": "如与创作者/开发者无直接实操关联，可跳过抢首发，仅作为选题素材留档。",
    }
    return " · ".join(fits[:2]), angle_map.get(event.event_type, angle_map["industry_news"])


def _clean_markdown_text(raw: str) -> str:
    text = re.sub(r"```[\s\S]*?```", " ", raw)
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"^#{1,6}\s*", "", text, flags=re.M)
    text = re.sub(r"[*_~`>|]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _extract_readme_summary_and_bullets(readme: str) -> Tuple[str, List[str], str]:
    """Pull lead description, top feature bullets, and install command from README markdown."""
    install_hint = ""
    m_inst = INSTALL_CMD_RE.search(readme)
    if m_inst:
        install_hint = m_inst.group(1).strip()

    # Extract bullet points (features/capabilities) before stripping markdown
    bullets: List[str] = []
    for ln in readme.splitlines():
        s = ln.strip()
        if re.match(r"^[-*•]\s+", s):
            cleaned = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s[2:])
            cleaned = re.sub(r"[*_`]+", "", cleaned).strip()
            # Filter badge/link-only bullets or overly short noise
            if (
                18 <= len(cleaned) <= 220
                and not cleaned.lower().startswith(("http", "![", "license", "english", "中文", "star history"))
            ):
                bullets.append(cleaned)
        if len(bullets) >= 5:
            break

    # Extract first meaningful paragraphs
    cleaned_doc = _clean_markdown_text(readme)
    paras = [p.strip() for p in re.split(r"\n\s*\n", cleaned_doc) if len(p.strip()) >= 30]
    lead = " ".join(paras[:2])[:420] if paras else cleaned_doc[:420]
    return lead, bullets[:3], install_hint


def _fetch_github_enrichment(event: WatchEvent) -> Tuple[str, List[str], str]:
    """Fetch repo metadata (topics/license) and README excerpt for a GitHub repo event."""
    m = re.search(r"github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)", event.url)
    if not m:
        return "", [], ""
    full_name = m.group(1).removesuffix(".git")
    token = os.getenv("GITHUB_TOKEN", "").strip()
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    meta_facts: List[str] = []
    readme_text = ""
    try:
        with make_watch_client(timeout=10.0, headers=headers) as client:
            r_meta = client.get(f"https://api.github.com/repos/{full_name}")
            if r_meta.status_code == 200:
                d = r_meta.json()
                stars = d.get("stargazers_count") or 0
                lang = d.get("language") or ""
                lic = (d.get("license") or {}).get("spdx_id") or ""
                topics = [str(t) for t in (d.get("topics") or [])[:6]]
                if stars:
                    event.metrics["stars"] = float(stars)
                parts = []
                if lang:
                    parts.append(f"语言：{lang}")
                if lic and lic != "NOASSERTION":
                    parts.append(f"协议：{lic}")
                if topics:
                    parts.append(f"标签：{', '.join(topics)}")
                if parts:
                    meta_facts.append(" | ".join(parts))

            r_rd = client.get(
                f"https://api.github.com/repos/{full_name}/readme",
                headers={**headers, "Accept": "application/vnd.github.raw+json"},
            )
            if r_rd.status_code == 200:
                readme_text = r_rd.text[:6000]
    except Exception:
        return "", meta_facts, ""

    if not readme_text:
        return "", meta_facts, ""
    lead, bullets, install_hint = _extract_readme_summary_and_bullets(readme_text)
    return lead, meta_facts + bullets, install_hint


def _fetch_hf_model_card(event: WatchEvent) -> Tuple[str, List[str]]:
    """Fetch Hugging Face model README card excerpt."""
    m = re.search(r"huggingface\.co/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)", event.url)
    if not m:
        return "", []
    mid = m.group(1)
    token = os.getenv("HF_TOKEN", "").strip()
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        with make_watch_client(timeout=10.0, headers=headers) as client:
            resp = client.get(f"https://huggingface.co/{mid}/raw/main/README.md")
            if resp.status_code != 200:
                return "", []
            text = resp.text
            # Strip YAML frontmatter
            text = re.sub(r"^---\s*\n[\s\S]*?\n---\s*\n", "", text)
            lead, bullets, _ = _extract_readme_summary_and_bullets(text[:5000])
            return lead, bullets
    except Exception:
        return "", []


def _fetch_article_excerpt(event: WatchEvent) -> Tuple[str, List[str]]:
    """Fetch meta description and opening paragraphs when RSS/link summary is sparse."""
    if len(event.summary or "") >= 220:
        return event.summary, []
    direct = any(d in event.url for d in ("deepseek.com", "minimaxi.com", "modelscope.cn"))
    try:
        with make_watch_client(timeout=10.0, direct=direct) as client:
            resp = client.get(event.url)
            if resp.status_code != 200 or "text/html" not in resp.headers.get("content-type", ""):
                return "", []
            soup = BeautifulSoup(resp.text[:150000], "html.parser")
            meta_desc = ""
            m_tag = soup.find("meta", attrs={"name": "description"}) or soup.find(
                "meta", attrs={"property": "og:description"}
            )
            if m_tag and m_tag.get("content"):
                meta_desc = re.sub(r"\s+", " ", str(m_tag["content"])).strip()

            container = soup.find("article") or soup.find("main") or soup.body
            paras: List[str] = []
            if container:
                for p in container.find_all("p", limit=10):
                    txt = re.sub(r"\s+", " ", p.get_text(" ", strip=True)).strip()
                    if len(txt) >= 40 and txt not in paras:
                        paras.append(txt)
                    if len(paras) >= 3:
                        break
            lead = " ".join(paras[:2])[:450] if paras else meta_desc[:400]
            fact_bullets = [p[:200] for p in paras if METRIC_FACT_RE.search(p)][:2]
            return lead, fact_bullets
    except Exception:
        return "", []


def _llm_analyze_event(event: WatchEvent, context_text: str) -> Optional[Dict[str, Any]]:
    """Optional LLM enrichment (DeepSeek / OpenAI-compatible) for crisp Chinese briefings."""
    api_key = (
        os.getenv("LLM_API_KEY")
        or os.getenv("DEEPSEEK_API_KEY")
        or os.getenv("OPENAI_API_KEY")
        or ""
    ).strip()
    if not api_key:
        return None

    if os.getenv("LLM_BASE_URL"):
        base_url = os.getenv("LLM_BASE_URL", "").strip().rstrip("/")
    elif os.getenv("DEEPSEEK_API_KEY") and not os.getenv("OPENAI_API_KEY"):
        base_url = "https://api.deepseek.com/v1"
    else:
        base_url = "https://api.openai.com/v1"

    if os.getenv("LLM_MODEL"):
        model = os.getenv("LLM_MODEL", "").strip()
    elif "deepseek" in base_url:
        model = "deepseek-chat"
    else:
        model = "gpt-4o-mini"

    prompt = (
        "你是面向硬核 AI 效率与科技口播创作者的情报分析员。请严格基于下面提供的一手原文/README，"
        "用极简、犀利、大白话中文输出 JSON（严禁编造原文没有的数字、功能或评测结论）：\n"
        "{\n"
        '  "event_type": "必须是 new_model | skill_tool | workflow_mcp | video_media | api_release | industry_news 之一",\n'
        '  "what_it_does": "2~3句大白话讲清这是什么、具体能干嘛、解决什么效率/工作流痛点（60~140字）",\n'
        '  "highlights": ["亮眼点1（含具体参数/功能/接入方式，<=55字）", "亮眼点2", "亮眼点3"],\n'
        '  "workflow_fit": "一句话说明它在 AI 提效/Skill/自动化工作流里的定位（<=40字）",\n'
        '  "shoot_angle": "一句话给出值不值得抢首发 + 最炸裂的15分钟实测演示切入点（<=55字）"\n'
        "}\n\n"
        f"来源：{event.source_name} ({event.source_type})\n"
        f"标题：{event.title}\n"
        f"链接：{event.url}\n"
        f"一手内容：\n{context_text[:2800]}"
    )

    direct = "deepseek.com" in base_url or "siliconflow" in base_url or "aliyuncs.com" in base_url
    try:
        with make_watch_client(timeout=20.0, direct=direct) as client:
            resp = client.post(
                f"{base_url}/chat/completions",
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json={
                    "model": model,
                    "temperature": 0.2,
                    "response_format": {"type": "json_object"},
                    "messages": [
                        {"role": "system", "content": "只输出合法 JSON，不输出任何多余文字。"},
                        {"role": "user", "content": prompt},
                    ],
                },
            )
            resp.raise_for_status()
            content = resp.json()["choices"][0]["message"]["content"]
            parsed = json.loads(content)
            if isinstance(parsed, dict) and parsed.get("what_it_does"):
                return parsed
    except Exception as exc:
        print(f"[enrich] LLM skipped ({type(exc).__name__}): {str(exc)[:100]}")
    return None


def enrich_event(event: WatchEvent, fetch_remote: bool = True) -> WatchEvent:
    """Enrich a single WatchEvent with README/article context, clear event type, and workflow value."""
    fetched_lead = ""
    fetched_bullets: List[str] = []
    install_hint = ""

    if fetch_remote:
        if event.source_type in ("github_repo", "github_breakout"):
            fetched_lead, fetched_bullets, install_hint = _fetch_github_enrichment(event)
        elif event.source_type == "hf_model":
            fetched_lead, fetched_bullets = _fetch_hf_model_card(event)
        elif event.source_type in ("official_rss", "official_page", "hn_breakout"):
            fetched_lead, fetched_bullets = _fetch_article_excerpt(event)

    combined_context = "\n".join(
        part for part in [event.summary, fetched_lead, "\n".join(fetched_bullets)] if part
    ).strip()
    event.raw_excerpt = combined_context[:1200]
    if install_hint:
        event.install_hint = install_hint

    # Step 1: Deterministic classification & structured fallback (always works at zero cost)
    etype, elabel = classify_event_type(event, combined_context)
    event.event_type = etype
    event.event_type_label = elabel

    # Build rich deterministic "what_it_does" & "highlights"
    base_summary = (event.summary or "").strip()
    if fetched_lead and fetched_lead.lower() not in base_summary.lower():
        if len(base_summary) < 120:
            event.what_it_does = f"{base_summary}\n{fetched_lead}".strip()[:460]
        else:
            event.what_it_does = base_summary[:460]
    else:
        event.what_it_does = (base_summary or fetched_lead or event.title)[:460]

    highlights: List[str] = []
    for b in fetched_bullets:
        if b and b not in highlights:
            highlights.append(b[:180])
    # For GitHub releases, split concise release notes lines into bullets if we don't have bullets yet
    if not highlights and event.source_type == "github_release" and event.summary:
        parts = [p.strip(" -•*") for p in re.split(r"[。\n]|(?:\s+[*-]\s+)", event.summary) if len(p.strip()) >= 16]
        highlights.extend(parts[:3])
    if event.install_hint:
        highlights.append(f"快速安装/调用：`{event.install_hint}`")
    event.highlights = highlights[:4]

    wf_fit, angle = _infer_workflow_fit_and_angle(event, f"{event.title} {combined_context}")
    event.workflow_fit = wf_fit
    event.shoot_angle = angle

    # Step 2: Optional LLM Chinese deep briefing (if DEEPSEEK_API_KEY / LLM_API_KEY is configured)
    llm_applied = False
    if fetch_remote and combined_context:
        llm_res = _llm_analyze_event(event, combined_context)
        if llm_res:
            llm_applied = True
            llm_type = str(llm_res.get("event_type") or "").strip()
            if llm_type in EVENT_TYPE_META:
                event.event_type = llm_type
                event.event_type_label = EVENT_TYPE_META[llm_type][0]
            if llm_res.get("what_it_does"):
                zh_text = str(llm_res["what_it_does"]).strip()[:420]
                event.what_it_does = zh_text
                event.zh_intro = zh_text
            llm_hl = llm_res.get("highlights")
            if isinstance(llm_hl, list) and llm_hl:
                cleaned_hl = [str(x).strip()[:160] for x in llm_hl if str(x).strip()][:4]
                if event.install_hint and not any(event.install_hint in h for h in cleaned_hl):
                    cleaned_hl.append(f"快速安装/调用：`{event.install_hint}`")
                event.highlights = cleaned_hl[:4]
            if llm_res.get("workflow_fit"):
                event.workflow_fit = str(llm_res["workflow_fit"]).strip()[:140]
            if llm_res.get("shoot_angle"):
                event.shoot_angle = str(llm_res["shoot_angle"]).strip()[:160]

    # Step 3: Always guarantee a crisp Chinese intro (even with zero LLM API key!)
    if not llm_applied:
        source_intro = event.what_it_does or event.summary or event.title
        if not needs_zh_translation(source_intro):
            event.zh_intro = source_intro[:420]
        elif fetch_remote:
            zh_summary = translate_to_zh(source_intro, max_len=450)
            if zh_summary:
                event.zh_intro = zh_summary[:420]
            # Also translate English feature bullets (skip meta/install lines)
            translated_hl: List[str] = []
            for h in event.highlights:
                if h.startswith(("语言：", "快速安装/调用：")) or not needs_zh_translation(h):
                    translated_hl.append(h)
                else:
                    zh_h = translate_to_zh(h, max_len=200)
                    translated_hl.append(zh_h or h)
            event.highlights = translated_hl[:4]

    return event


def enrich_events(events: List[WatchEvent], fetch_remote: bool = True) -> List[WatchEvent]:
    """Concurrently enrich only the small list of newly discovered alerts."""
    if not events:
        return events
    with ThreadPoolExecutor(max_workers=min(6, len(events))) as pool:
        return list(pool.map(lambda ev: enrich_event(ev, fetch_remote=fetch_remote), events))
