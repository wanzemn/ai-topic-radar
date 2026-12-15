# AI Topic Radar（云端 P0 一手突袭雷达 + 每日四赛道选题早报）

面向 **AI 资讯 / AI 开发 / AI 视频生成 / 硬核开源工具** 的双层自动化雷达：
1. **P0 一手突袭层（每 10 分钟 · GitHub Actions 云端直连 · 免本机 VPN）**：盯大厂官方博客与 API Changelog、顶级实验室 GitHub 新仓与旗舰 Release、Hugging Face & 魔搭官方新权重（自动去量化噪点 + 合并同家族变体）、Hacker News AI 爆发帖，命中即通过 **飞书群机器人互动卡片** 秒推手机与电脑，并自动标记 **⚡ 多源共振**。
2. **每日深度早报层（北京时间每日 08:30）**：汇总过去 72 小时 GitHub / Hugging Face / Reddit / YouTube 四大赛道高热度选题，推送 1 张早报卡片到飞书，并导出 `candidates_YYYY-MM-DD.md` 供深度精装片选题。

---

## 一、云端免 VPN 部署（GitHub Actions + 飞书机器人，0 费用）

### 1. 在飞书里创建免费群机器人（30 秒）
1. 在飞书里建一个专属群（如 `AI一手突袭雷达`，可先拉一个小号再移出，变成你的个人推送群）。
2. 点群右上角 **设置（`...`）→ 群机器人 → 添加机器人 → 自定义机器人**。
3. 起名（如 `AI一手雷达`），建议勾选安全设置里的 **「签名校验」**（更安全）。
4. 复制 **Webhook 地址** 与 **签名密钥（Secret）** 备用。

### 2. 推送到 GitHub 公开仓库并填 Secrets（2 分钟）
> **为什么要设为公开（Public）仓库？** GitHub Actions 对公开仓库 **免费分钟数完全不限量**（每 10 分钟跑一次完全 0 费用）；飞书 Webhook 和密钥存在 **Repository Secrets** 里加密保存，外人完全看不到；`.gitignore` 已屏蔽 `.env` 与本地缓存。

```powershell
cd D:\02_开发与AI项目\ai-topic-radar
gh auth login
git init
git add .
git commit -m "feat: add P0 first-hand AI radar with Feishu cloud alerts"
gh repo create ai-topic-radar --public --source=. --remote=origin --push
```

接着到 GitHub 仓库页面：**Settings → Secrets and variables → Actions → New repository secret**，添加：
- `FEISHU_WEBHOOK_URL`：刚才复制的飞书 Webhook 地址（必填）
- `FEISHU_WEBHOOK_SECRET`：如果勾选了签名校验就填这里（未勾选可不填）
- *(可选)* `HF_TOKEN` / `X_API_KEY`：后续如需更高限额或开启 X 狙击池再填

### 3. 手动触发首次静默初始化（验证联通）
1. 进入 GitHub 仓库的 **Actions → `P0 First-Hand AI Radar` → Run workflow**。
2. 首次运行会自动走 **静默基线初始化**（只把历史条目记入独立的 `radar-state` 分支，不会刷屏轰炸！），并向你飞书群推 **1 张蓝色「雷达已上线 + 最新 3 条预览」卡片**。
3. 此后每 10 分钟自动巡逻，只要任意大厂发新博客、改 API 更新日志、公开 GitHub 新仓或上传官方新权重，飞书立刻弹红卡！
4. 随时可打开仓库的 `radar-state` 分支查看 `watch_latest.md` 实时信源健康面板。

---

## 二、常用本地命令行

```powershell
cd D:\02_开发与AI项目\ai-topic-radar

# 测试飞书 Webhook 联通（自动绕过本地代理直连飞书）
.\.venv\Scripts\python.exe -m src.main test-feishu

# 演练一次 P0 突发监测（不写状态、不推飞书，结果写入 output/watch_latest.md）
.\.venv\Scripts\python.exe -m src.main watch --dry-run

# 运行单元测试
.\.venv\Scripts\python.exe -m unittest discover -s tests -v

# 原有每日四赛道选题抓取与导出（可加 --push-feishu 推早报）
.\.venv\Scripts\python.exe -m src.main run --top 35
```

---

## 三、核心目录说明

- `config/watch_sources.yaml`：P0 突袭雷达的全部官方一手信源清单（随时可增删大厂/关键词）
- `src/watch/`：P0 采集引擎（RSS / 官方更新页结构化解析 / GitHub 组织新仓与大版本 / HF & 魔搭官模分组 / HN 飙升 / 多源共振去重状态机）
- `src/notify/feishu.py`：飞书互动卡片与 HMAC-SHA256 签名推送器（含 `>=4` 条自动合卡防刷屏）
- `.github/workflows/p0_watch.yml`：每 10 分钟云端巡逻（状态独立存于 `radar-state` 孤儿分支，不污染 `main`）
- `.github/workflows/daily_digest.yml`：北京时间每日 08:30 四赛道早报推送
- `config/sources.yaml` & `src/providers/`：原有四赛道深度发现雷达
