# 多平台 AI 对话备份与加密发布工具 / Multi-Platform AI Chat Backup & Encrypted Publish Toolkit

> 中文文档在前，英文版见文末 [English version](#english-version)。
> Chinese first; scroll down for the [English version](#english-version).

---

## 这是什么

一套纯 Python 工具，把 **ChatGPT / DeepSeek / Kimi / MiniMax** 四个平台的 AI 对话拉到本地（防账号被封 / 硬盘损坏），再**加密**上传到 GitHub Pages，用密码在浏览器在线浏览。**公开仓库 + 加密内容 = 免费且保密的异地备份。**

核心理念：**备份保真，发布加密。**

- 本地备份 → 原始对话完整留存（保真）
- 加密发布 → 只把密文 + 脱敏知识图谱放公开仓库
- 可选蒸馏 → 把对话提炼成结构化 wiki 知识单元

> 纯 Python（阶段一/三/四用标准库，阶段二需 `cryptography`），零浏览器扩展，不把 token 交给任何第三方。

## 隐私保护（重要）

本工具链已做隐私过滤，**三层防护**：

### 1. 导出脱敏（文本层）
DeepSeek / Kimi / MiniMax 导出器内置 `REDACT_PATTERNS` + `sanitize()`，导出时即抹除：
- 中国手机号 `1[3-9]xxxxxxxxx`、国际电话 `+xxxxxxxxxxxx`
- 邮箱、身份证号（18 位）
- API key（`sk-...`、`xxx_api_key=...`）
- Bearer token、JWT（`eyJ...`）

ChatGPT 走「本地保真 + 发布整体加密」路径：明文 Markdown 只存本地，从不离开本机，发布时整体加密为 `.enc`。

### 2. AES-256-GCM 加密（发布层）
所有对话原文与知识单元都以 `.enc` 密文存于公开仓库：
- 密钥由密码经 **PBKDF2-HMAC-SHA256**（盐 16 字节随机，210000 次迭代）派生
- 盐与迭代次数公开存于 `cfg.js`（PBKDF2 设计上盐可公开），**密码 / 密钥从不入库**
- 解密完全在浏览器本地用 Web Crypto API 完成，密码从不上传

### 3. .gitignore 拦截
登录态（`.pw_profile/`，含 cookie）、Python venv、本地运行状态（`.xxx_clusters.json`、`.xxx_intercept*.json` 等含对话元数据）、个人定制脚本（含硬编码本地路径）均不进仓库。

### 源码审计
所有 `.py` 源码经敏感信息扫描：硬编码 token / cookie / 密码 / JWT / Bearer **均为 0 命中**。可逐行审查。

## 四阶段总览

| 阶段 | 脚本 | 作用 | 依赖 |
|---|---|---|---|
| ① 本地备份 | `backup_chatgpt.py` / `deepseek_export.py` / `kimi_export.py` / `minimax_export.py` | 拉取四平台对话到本地 Markdown（增量） | Python 标准库 + Playwright 登录态 |
| ② 加密发布 | `publish.py` + `assets.py` | 加密后推送到 GitHub Pages，浏览器在线浏览 | `cryptography` |
| ③ Wiki 整理 | agent + `WIKI_AGENT_SPEC.md` | 把对话提炼成知识单元（可选） | 任意 AI agent |
| ④ 3D 知识图谱 | `build_wiki_graph.py` | 从 wiki 单元生成 `graph.html` / `graph.json` / `graph.js` | Python 标准库，CDN 加载 Three.js |

```
四平台 API ──backup_chatgpt / *_export──> 本地 Markdown ──publish.py──> 加密 .enc ──> GitHub Pages
  (Codex token / 网页登录态)                  │                  │                       │
                                             └── wiki/units/ ───┘                       ↓
                                              (agent 提炼,可选)                    浏览器输入密码
                                                                                          ↓
                                                                                     在线浏览 + 3D 图谱
```

---

## 阶段一：本地备份

### ChatGPT（`backup_chatgpt.py`）

用 **Codex CLI 登录的凭证**调 ChatGPT 内部 `backend-api`，按 `update_time` 增量拉取对话（含图片）到本地 Markdown。

```bash
python backup_chatgpt.py              # 增量备份(日常)
python backup_chatgpt.py --full       # 强制全量
python backup_chatgpt.py --dry-run    # 预览不写
```

前置：`npx @openai/codex login`（生成 `~/.codex/auth.json`）。Codex 的 OAuth token 能直连 `chatgpt.com/backend-api` 绕过 Cloudflare，安全可审查。

| 环境变量 | 作用 | 默认值 |
|---|---|---|
| `CHATGPT_BACKUP_DIR` | 备份输出目录 | `~/ChatGPT备份` |
| `CODEX_AUTH_PATH` | auth.json 路径 | `~/.codex/auth.json` |
| `CHATGPT_BACKUP_TZ` | 时区偏移小时数 | `8` |

### DeepSeek / Kimi / MiniMax（`deepseek_export.py` / `kimi_export.py` / `minimax_export.py`）

逆向各平台网页版内部 API，用 **Playwright 持久化登录态**（profile）调接口拉对话。**导出时即脱敏**（见隐私保护）。

```bash
python deepseek_export.py             # DeepSeek 导出
python kimi_export.py                 # Kimi 导出
python minimax_export.py              # MiniMax 导出
```

前置：用 Playwright 登录一次生成 profile（`.pw_profile_xxx/`，**含 cookie 绝不进 git**）。各导出器内置脱敏 `REDACT_PATTERNS`，导出的 Markdown 已抹除电话/邮箱/身份证/API key/token。

> 三个平台的网页 API 逆向细节见各脚本头部注释。Kimi 用 `chat/list` + `segment` 接口；DeepSeek/MiniMax 用各自的会话列表 + 详情接口。

### 增量原理

ChatGPT 列表接口支持 `order=updated`。本地维护 `index.json` 记录每条对话的 `update_time`：
- 本地没有 → 新对话，拉全文
- 服务器 `update_time` > 本地 → 有新内容，重新拉全文覆盖
- 相等 → 跳过；**遇到第一条「没变」的，后面全没变，立即停止翻页**

平时每天只拉当天聊过的几条，秒级完成；首次跑是全量。

### 输出结构

```
备份目录/
├── index.json                          ← 水位线索引(增量依据)
└── conversations/
    └── {平台}/2026-07/
        ├── 对话标题.md
        ├── 对话标题_assets/             ← 对话里的图片
        └── ...
```

每个 `.md` 含标题、时间、模型名、消息全文，图片以 `![](标题_assets/xxx.png)` 内联引用。

### 设置定时备份

```cmd
:: Windows 任务计划程序,每天 3 点
schtasks /create /tn "ChatGPTBackup" /tr "cmd /c python C:\path\backup_chatgpt.py >> C:\path\backup.log 2>&1" /sc daily /st 03:00
```
```bash
# macOS/Linux cron
0 3 * * * /usr/bin/python3 /path/backup_chatgpt.py >> /path/backup.log 2>&1
```

### 排查

| 现象 | 原因 | 解决 |
|---|---|---|
| `HTTP 401` / token 过期 | access_token 过期 | 重新登录（Codex / Playwright profile） |
| `HTTP 403` + Cf-Mitigated | Cloudflare 拦截 | 脚本已内置正确请求头 |
| `HTTP 429` / 503 | 限流 | 自动重试 3 次；持续则等几分钟 |
| 中文乱码 | Windows 控制台编码 | 脚本强制 UTF-8；或 `chcp 65001` |
| 图片下载失败 | 网络 / token 过期 | 重跑，已下载的跳过 |

---

## 阶段二：加密发布到 GitHub Pages

本地备份防账号被封，但硬盘坏了 / 电脑丢了还是会丢。阶段二把备份**加密后**上传到 GitHub public 仓库，用 Pages 提供「输入密码才能看」的在线浏览。

GitHub 免费版：public 仓库能开免费 Pages。直接传明文 = 全世界可看你的私密聊天，绝对不行。所以用 AES-256-GCM 加密，公开仓库里全是密文。

### 工作原理

```
本地 Markdown 备份
      ↓
publish.py
  ├─ wiki 单元 + 对话原档 转 HTML 片段
  ├─ 图片加密外置到 assets 仓库(内容寻址去重,sha256 做文件名)
  ├─ 随机生成 salt,用密码 PBKDF2 派生密钥
  ├─ AES-256-GCM 加密每条内容 -> data/{id}.enc
  ├─ 加密清单 -> manifest.enc
  └─ salt + iterations 写入 cfg.js(非敏感,密码不在内)
      ↓
推送到 Pages 仓库(文字) + assets 仓库(图片)
      ↓
浏览器打开 Pages 链接
  ├─ 读 cfg.js 拿 salt/iterations
  ├─ 输入密码 -> Web Crypto API PBKDF2 派生密钥(浏览器本地,不上传)
  ├─ fetch + 解密 manifest.enc -> 显示列表(知识图录/对话原档双 tab)
  └─ 点击条目 -> fetch + 解密 data/{id}.enc -> 渲染
```

**密码只在你浏览器本地使用，从不上传、从不存储。**

### 加密参数

- 密钥派生：PBKDF2-HMAC-SHA256，salt 16 字节随机，iterations 210000（OWASP 2023 推荐）
- 对称加密：AES-256-GCM（认证加密，篡改即失败）
- 格式：`IV(12字节) + ciphertext + GCM tag(末尾16字节)`，与浏览器 Web Crypto API 严格对应
- 错误密码：GCM 认证失败，提示「密码错误或数据损坏」，不泄露任何信息

### 前置条件

1. 阶段一本地备份已跑过
2. `pip install cryptography`
3. GitHub 账号 + git
4. **两个 public 仓库**：
   - Pages 仓库：存加密文字 + 查看器，开启 GitHub Pages
   - Assets 仓库：存加密图片，不开 Pages（只通过 `raw.githubusercontent.com` 访问）

### 配置仓库地址

```bash
export CHATGPT_PAGES_REPO="https://github.com/你/pages仓库.git"
export CHATGPT_ASSETS_REPO="https://github.com/你/assets仓库.git"
export CHATGPT_ASSETS_RAW="https://raw.githubusercontent.com/你/assets仓库/main"
```

> 图片分仓：GitHub Pages 仓库有 1GB / 单文件 100MB 限制，大量图片可能超限。分仓后 assets 只存加密图片（内容寻址去重），Pages 只存加密文字。raw.githubusercontent.com 已验证 `Access-Control-Allow-Origin: *`，浏览器跨仓 fetch + 解密可行。

### 用法

```bash
# 1. 加密并本地预览(不推送)
CHATGPT_BACKUP_DIR=/path/备份 python publish.py --dry-run
cd site && python -m http.server 8000    # 浏览器打开 http://localhost:8000 验证

# 2. 正式加密 + 推送
CHATGPT_BACKUP_DIR=/path/备份 python publish.py

# 3. Pages 仓库 Settings -> Pages,Source 选 main 分支根目录
# 4. 访问 https://你.github.io/仓库名/
```

| 环境变量 | 作用 | 默认值 |
|---|---|---|
| `CHATGPT_BACKUP_DIR` | 备份源目录 | `~/ChatGPT备份` |
| `CHATGPT_PUBLISH_SITE` | 站点输出目录 | `./site` |
| `CHATGPT_ASSETS_DIR` | assets 工作目录 | `./assets-work` |
| `CHATGPT_PUBLISH_PW` | 密码(非交互) | 无,交互输入 |
| `CHATGPT_PAGES_REPO` | Pages 仓库地址 | 占位符(需配置) |
| `CHATGPT_ASSETS_REPO` | assets 仓库地址 | 占位符(需配置) |
| `CHATGPT_ASSETS_RAW` | assets raw base URL | 占位符(需配置) |

### 查看器

`site/index.html` 是纯静态加密查看器，浏览器端用 Web Crypto API 解密：
- 双 tab：**知识图录**（wiki 提炼单元）+ **对话原档**（原始对话）
- 对话按轮次渲染：👤 用户 / 🤖 AI / 🔧 工具输出
- 图片跨仓 fetch + 解密，内容寻址去重
- 代码块语法高亮 + 一键复制、图片 lightbox、标签筛选、标题搜索

### salt 持久化

assets 仓库的 `.salt` 持久化保存 salt，每次发布复用同一 salt → 图片不用重新加密（内容寻址去重的前提）。**换密码 = key 变 = 所有图片需重新加密**：删除 `.salt` 和 `img/` 后重新发布。

### 密码管理

- **密码丢了 = 备份看不了**。密码不上传不存储，丢了无法找回，请用密码管理器保存。
- 换密码：删除 `.salt` 和 `img/`，重新跑 `publish.py` 输入新密码。

---

## 阶段三（可选）：Wiki 知识整理

把零散聊天**提炼成结构化知识库**：让 AI agent 按 [`WIKI_AGENT_SPEC.md`](WIKI_AGENT_SPEC.md) 操作：
- agent 读取 `conversations/` 下的原始对话
- **深度提炼 + 去重合并**（不是轻量摘要），输出到 `wiki/units/{slug}.md`
- 一个主题一个单元，单元间用 `[[slug]]` 交叉链接
- 图片用 `![[asset:文件名]]` 占位符引用（publish.py 自动加密外置）

publish.py 会把 wiki 单元和对话原档都加密发布，查看器里分两个 tab。这一步可选——不整理 wiki 也能直接发布对话原档。详见 [`WIKI_AGENT_SPEC.md`](WIKI_AGENT_SPEC.md)。

---

## 阶段四（可选）：3D 知识图谱

已有 `wiki/units/*.md` 时，生成独立 3D 知识图谱页面，展示「知识单元、标签、单元间链接」的关系。

```bash
python build_wiki_graph.py
python build_wiki_graph.py --backup-dir /path/备份 --site-dir ./site
```

输出 `site/graph.html` / `graph.js` / `graph.json`。页面特性：右侧列出所有知识单元点击聚焦、底部搜索高亮定位、标签与 `[[slug]]` wikilink 形成关系边。只读取整理后的 wiki 单元，不暴露原始对话明文。生成后运行 `publish.py` 推送，或直接把 `site/graph.*` 提交到 Pages 仓库。

---

## 文件说明

```
gpt-backup-tools/
├── backup_chatgpt.py     ChatGPT 拉取备份(纯标准库)
├── deepseek_export.py    DeepSeek 导出(网页API逆向,内置脱敏)
├── kimi_export.py        Kimi 导出(网页API逆向,内置脱敏)
├── minimax_export.py     MiniMax 导出(网页API逆向,内置脱敏)
├── publish.py            加密发布(需 cryptography)
├── assets.py             图片加密外置模块
├── build_wiki_graph.py   3D 知识图谱生成(纯标准库)
├── WIKI_AGENT_SPEC.md    wiki 整理规范(给 agent 看)
├── site/index.html       加密查看器(纯静态,浏览器端 Web Crypto 解密)
├── .gitignore
├── LICENSE               MIT
└── README.md             本文档
```

发布后生成的文件（已被 .gitignore 忽略，勿提交）：`site/cfg.js`、`site/manifest.enc`、`site/data/{id}.enc`、`site/graph.*`、`assets-work/.salt`、`assets-work/img/{hash}.enc`。

## 限制

- 加密后无法在 Pages 上做全文搜索（密文搜不了），只能按标题搜；需全文搜索请用本地 Markdown
- GitHub Pages 有仓库 1GB / 单文件 100MB 限制，超大量对话 + 图片需分仓
- 依赖各平台 token / 登录态，过期需重新登录（OAuth token 有效期较长但非永久）
- DeepSeek/Kimi/MiniMax 导出器依赖网页内部 API，平台改接口时需同步更新脚本

## License

MIT

---

# English version

## What is this

A pure-Python toolkit that pulls AI conversations from **ChatGPT / DeepSeek / Kimi / MiniMax** to local storage (guards against account bans / disk failure), then **encrypts** and uploads them to GitHub Pages for password-protected in-browser viewing. **Public repo + encrypted content = free, confidential off-site backup.**

Core principle: **backup lossless, publish encrypted.**

- Local backup → original conversations kept losslessly
- Encrypted publish → only ciphertext + sanitized knowledge graph go to the public repo
- Optional distillation → distill conversations into structured wiki units

> Pure Python (stages 1/3/4 use the stdlib; stage 2 needs `cryptography`), no browser extensions, no token shared with any third party.

## Privacy (important)

The toolchain is privacy-filtered with **three layers**:

### 1. Export sanitization (text layer)
The DeepSeek / Kimi / MiniMax exporters ship `REDACT_PATTERNS` + `sanitize()` that scrub at export time:
- Chinese mobile `1[3-9]xxxxxxxxx`, international `+xxxxxxxxxxxx`
- Email, national ID (18-digit)
- API keys (`sk-...`, `xxx_api_key=...`)
- Bearer tokens, JWTs (`eyJ...`)

ChatGPT takes the "local-lossless + whole-file encryption" path: plaintext Markdown stays local and never leaves the machine; on publish it is encrypted wholesale into `.enc`.

### 2. AES-256-GCM encryption (publish layer)
All conversation text and knowledge units are stored as `.enc` ciphertext in the public repo:
- Key derived from a password via **PBKDF2-HMAC-SHA256** (random 16-byte salt, 210000 iterations)
- Salt + iterations are public in `cfg.js` (PBKDF2 salts are safe to publish); the **password / key never enters the repo**
- Decryption happens entirely in-browser via Web Crypto API; the password is never uploaded

### 3. .gitignore guards
Login state (`.pw_profile/`, contains cookies), Python venv, local runtime state (`.xxx_clusters.json`, `.xxx_intercept*.json` - conversation metadata), and personal custom scripts (hardcoded local paths) are all excluded.

### Source audit
All `.py` sources scanned for sensitive info: hardcoded token / cookie / password / JWT / Bearer **0 matches**. Fully auditable line by line.

## Four stages

| Stage | Script | Purpose | Deps |
|---|---|---|---|
| ① Local backup | `backup_chatgpt.py` / `deepseek_export.py` / `kimi_export.py` / `minimax_export.py` | pull four platforms' chats to local Markdown (incremental) | Python stdlib + Playwright login |
| ② Encrypted publish | `publish.py` + `assets.py` | encrypt + push to GitHub Pages, browse online | `cryptography` |
| ③ Wiki distill | agent + `WIKI_AGENT_SPEC.md` | distill chats into knowledge units (optional) | any AI agent |
| ④ 3D graph | `build_wiki_graph.py` | build `graph.html` / `graph.json` / `graph.js` from wiki units | Python stdlib, CDN Three.js |

## Stage 1: Local backup

### ChatGPT (`backup_chatgpt.py`)
Uses the **Codex CLI** OAuth token to call ChatGPT's internal `backend-api`, incrementally pulling conversations (with images) by `update_time`.

```bash
python backup_chatgpt.py              # incremental (daily)
python backup_chatgpt.py --full       # force full
python backup_chatgpt.py --dry-run    # preview only
```

Prereq: `npx @openai/codex login` (creates `~/.codex/auth.json`). The Codex OAuth token reaches `chatgpt.com/backend-api` past Cloudflare, auditable.

| Env var | Purpose | Default |
|---|---|---|
| `CHATGPT_BACKUP_DIR` | backup output dir | `~/ChatGPT备份` |
| `CODEX_AUTH_PATH` | auth.json path | `~/.codex/auth.json` |
| `CHATGPT_BACKUP_TZ` | timezone offset hours | `8` |

### DeepSeek / Kimi / MiniMax (`deepseek_export.py` / `kimi_export.py` / `minimax_export.py`)
Reverse-engineered web APIs, using **Playwright persistent login profiles** to call endpoints. **Sanitized at export** (see Privacy).

```bash
python deepseek_export.py
python kimi_export.py
python minimax_export.py
```

Prereq: log in once with Playwright to create a profile (`.pw_profile_xxx/` - **contains cookies, never committed**). Each exporter has built-in `REDACT_PATTERNS` that scrub phone/email/ID/API key/token from the output Markdown.

> API reverse-engineering details are in each script's header comments. Kimi uses `chat/list` + `segment`; DeepSeek/MiniMax use their own session-list + detail endpoints.

### Incremental logic
ChatGPT's list endpoint supports `order=updated`. A local `index.json` records each conversation's `update_time`:
- not local → new, pull full
- server `update_time` > local → changed, re-pull full
- equal → skip; **first unchanged means the rest are unchanged too, stop paging immediately**

Daily runs only pull the few chats you touched that day - seconds; first run is full.

### Output layout
```
backup-dir/
├── index.json                          ← watermark index (incremental basis)
└── conversations/
    └── {platform}/2026-07/
        ├── chat-title.md
        ├── chat-title_assets/          ← images
        └── ...
```

### Schedule
```cmd
:: Windows Task Scheduler, daily 3am
schtasks /create /tn "ChatGPTBackup" /tr "cmd /c python C:\path\backup_chatgpt.py >> C:\path\backup.log 2>&1" /sc daily /st 03:00
```
```bash
# macOS/Linux cron
0 3 * * * /usr/bin/python3 /path/backup_chatgpt.py >> /path/backup.log 2>&1
```

### Troubleshooting
| Symptom | Cause | Fix |
|---|---|---|
| `HTTP 401` / token expired | access_token expired | re-login (Codex / Playwright profile) |
| `HTTP 403` + Cf-Mitigated | Cloudflare block | correct headers are built in |
| `HTTP 429` / 503 | rate limit | auto-retry 3x; wait a few min if persistent |
| garbled Chinese | Windows console encoding | UTF-8 forced; or `chcp 65001` |
| image download fail | network / token | rerun; downloaded ones are skipped |

## Stage 2: Encrypted publish to GitHub Pages

Local backup guards against bans; encryption guards against disk loss. Stage 2 encrypts and uploads to a public GitHub repo served via Pages with password-protected viewing.

GitHub free tier: public repos get free Pages. Uploading plaintext = everyone reads your private chats - unacceptable. So AES-256-GCM encrypts everything; the public repo holds only ciphertext.

### How it works
```
local Markdown backup
      ↓
publish.py
  ├─ wiki units + conversation archive -> HTML fragments
  ├─ images encrypted into assets repo (content-addressed dedup, sha256 names)
  ├─ random salt, password -> PBKDF2 key
  ├─ AES-256-GCM per item -> data/{id}.enc
  ├─ manifest -> manifest.enc
  └─ salt + iterations -> cfg.js (non-sensitive, no password)
      ↓
push to Pages repo (text) + assets repo (images)
      ↓
browser opens Pages URL
  ├─ read cfg.js for salt/iterations
  ├─ password -> Web Crypto PBKDF2 key (in-browser, never uploaded)
  ├─ fetch + decrypt manifest.enc -> list (catalog + archive tabs)
  └─ click item -> fetch + decrypt data/{id}.enc -> render
```

**The password is used only in-browser, never uploaded, never stored.**

### Crypto params
- KDF: PBKDF2-HMAC-SHA256, random 16B salt, 210000 iterations (OWASP 2023)
- Cipher: AES-256-GCM (authenticated, tamper -> fail)
- Format: `IV(12B) + ciphertext + GCM tag(16B)`, aligned with browser Web Crypto API
- Wrong password: GCM auth fails, shows "password incorrect or data corrupted", leaks nothing

### Prerequisites
1. Stage 1 backup has run
2. `pip install cryptography`
3. GitHub account + git
4. **Two public repos**: Pages repo (encrypted text + viewer, enable Pages) and Assets repo (encrypted images, no Pages, accessed via `raw.githubusercontent.com`)

### Configure repo URLs
```bash
export CHATGPT_PAGES_REPO="https://github.com/you/pages-repo.git"
export CHATGPT_ASSETS_REPO="https://github.com/you/assets-repo.git"
export CHATGPT_ASSETS_RAW="https://raw.githubusercontent.com/you/assets-repo/main"
```

> Why split images: GitHub Pages repos are limited to 1GB / 100MB per file. Splitting puts encrypted images (content-addressed dedup) in the assets repo and encrypted text in the Pages repo. `raw.githubusercontent.com` returns `Access-Control-Allow-Origin: *`, so cross-repo fetch + decrypt works.

### Usage
```bash
# 1. encrypt + local preview (no push)
CHATGPT_BACKUP_DIR=/path/backup python publish.py --dry-run
cd site && python -m http.server 8000    # open http://localhost:8000

# 2. encrypt + push for real
CHATGPT_BACKUP_DIR=/path/backup python publish.py

# 3. Pages repo Settings -> Pages, Source = main branch root
# 4. visit https://you.github.io/repo/
```

| Env var | Purpose | Default |
|---|---|---|
| `CHATGPT_BACKUP_DIR` | backup source dir | `~/ChatGPT备份` |
| `CHATGPT_PUBLISH_SITE` | site output dir | `./site` |
| `CHATGPT_ASSETS_DIR` | assets work dir | `./assets-work` |
| `CHATGPT_PUBLISH_PW` | password (non-interactive) | none, interactive |
| `CHATGPT_PAGES_REPO` | Pages repo URL | placeholder (must set) |
| `CHATGPT_ASSETS_REPO` | assets repo URL | placeholder (must set) |
| `CHATGPT_ASSETS_RAW` | assets raw base URL | placeholder (must set) |

### Viewer
`site/index.html` is a static encrypted viewer using Web Crypto in-browser:
- Two tabs: **Knowledge catalog** (wiki units) + **Conversation archive** (originals)
- Per-turn rendering: 👤 user / 🤖 AI / 🔧 tool output
- Cross-repo image fetch + decrypt, content-addressed dedup
- Code highlighting + copy, image lightbox, tag filter, title search

### Salt persistence
The assets repo's `.salt` persists the salt so each publish reuses it -> images aren't re-encrypted (required for content-addressed dedup). **Re-keying = all images must be re-encrypted**: delete `.salt` and `img/`, republish.

### Password management
- **Losing the password = backups are unreadable.** It's never uploaded/stored; keep it in a password manager.
- Re-key: delete `.salt` and `img/`, rerun `publish.py` with a new password.

## Stage 3 (optional): Wiki distillation
Distill scattered chats into a structured knowledge base: an AI agent follows [`WIKI_AGENT_SPEC.md`](WIKI_AGENT_SPEC.md):
- reads `conversations/`
- **deep distillation + dedup/merge** (not lightweight summary), outputs `wiki/units/{slug}.md`
- one unit per topic, cross-linked via `[[slug]]`
- images referenced as `![[asset:filename]]` (publish.py encrypts + externalizes)

publish.py encrypts both wiki units and originals; the viewer shows two tabs. Optional - you can publish originals without a wiki. See [`WIKI_AGENT_SPEC.md`](WIKI_AGENT_SPEC.md).

## Stage 4 (optional): 3D knowledge graph
With `wiki/units/*.md`, generate a standalone 3D graph page showing relationships among units, tags, and links.

```bash
python build_wiki_graph.py
python build_wiki_graph.py --backup-dir /path/backup --site-dir ./site
```

Outputs `site/graph.html` / `graph.js` / `graph.json`. Features: right-side unit list with click-to-focus, bottom search with highlight, tag and `[[slug]]` wikilink edges. Reads only distilled wiki units - no plaintext originals exposed. Then run `publish.py`, or commit `site/graph.*` to the Pages repo directly.

## Files
```
gpt-backup-tools/
├── backup_chatgpt.py     ChatGPT pull (pure stdlib)
├── deepseek_export.py    DeepSeek export (reverse web API, built-in sanitize)
├── kimi_export.py        Kimi export (reverse web API, built-in sanitize)
├── minimax_export.py     MiniMax export (reverse web API, built-in sanitize)
├── publish.py            encrypted publish (needs cryptography)
├── assets.py             image encryption module
├── build_wiki_graph.py   3D graph builder (pure stdlib)
├── WIKI_AGENT_SPEC.md    wiki distillation spec (for agents)
├── site/index.html       encrypted viewer (static, in-browser Web Crypto)
├── .gitignore
├── LICENSE               MIT
└── README.md             this doc
```

Generated (gitignored): `site/cfg.js`, `site/manifest.enc`, `site/data/{id}.enc`, `site/graph.*`, `assets-work/.salt`, `assets-work/img/{hash}.enc`.

## Limitations
- No full-text search on Pages (ciphertext isn't searchable); title search only - use local Markdown for full-text
- GitHub Pages limits: 1GB per repo / 100MB per file; very large sets may need repo splitting
- Depends on per-platform tokens / login state; expired tokens need re-login (OAuth lasts a while but not forever)
- DeepSeek/Kimi/MiniMax exporters depend on reverse-engineered web APIs; update scripts when platforms change endpoints

## License

MIT
