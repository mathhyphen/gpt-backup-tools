# gpt-backup-tools

防止 ChatGPT 网页版账号被封后聊天记录丢失。

用 **Codex CLI 登录的凭证**调 ChatGPT 内部 API，把所有对话（**含图片**）拉到本地，存成可读 Markdown。再**加密**上传到 GitHub Pages，用密码在浏览器在线浏览。**公开仓库 + 加密内容 = 免费且保密的异地备份。**

> 纯 Python，零浏览器扩展，不把 token 交给任何第三方。

## 四阶段

| 阶段 | 脚本 | 作用 | 依赖 |
|---|---|---|---|
| ① 本地备份 | `backup_chatgpt.py` | 拉取全部对话到本地 Markdown（增量） | Python 标准库，零依赖 |
| ② 加密发布 | `publish.py` + `assets.py` | 加密后推送到 GitHub Pages，浏览器在线浏览 | `cryptography` |
| ③ Wiki 整理 | agent + `WIKI_AGENT_SPEC.md` | 把对话提炼成知识单元（可选） | 任意 AI agent |
| ④ 3D 知识图谱 | `build_wiki_graph.py` | 从 wiki 单元生成 `graph.html` / `graph.json` / `graph.js` | Python 标准库，CDN 加载 Three.js |

```
        backup_chatgpt.py                    publish.py
ChatGPT ──────────────→ 本地 Markdown ──────────────→ 加密 .enc ──→ GitHub Pages
  ↑                        │                        │                ↓
 (Codex token)             │                        │          浏览器输入密码
                           └── wiki/units/ ─────────┘                ↓
                            (agent 提炼,可选)                   在线浏览
```

---

## 阶段一：本地备份

### 工作原理

```
Codex CLI 登录 → ~/.codex/auth.json (OAuth token)
      ↓
脚本带 token 调 ChatGPT 内部 backend-api
      ↓
GET /conversations?order=updated   ← 拉对话列表(按更新时间排序)
      ↓
对比本地 index.json 水位线          ← 增量:只拉 update_time 变了的
      ↓
GET /conversation/{id}              ← 拉单条全文(消息树)
      ↓
GET /files/{file_id}/download       ← 拉图片(对话里有的话)
      ↓
存成 conversations/YYYY-MM/标题.md  + 标题_assets/图片
```

**增量原理**（关键）：ChatGPT 的列表接口支持 `order=updated`（按更新时间降序）。本地维护一个 `index.json` 记录每条对话的 `update_time`。每次备份时：
- 本地没有 → 新对话，拉全文
- 服务器 `update_time` > 本地 → 有新内容，重新拉全文覆盖
- 相等 → 跳过；**遇到第一条「没变」的，后面全没变，立即停止翻页**

所以即使有几千条对话，平时每天只拉当天聊过的几条，秒级完成。第一次跑是全量，之后都是增量。

### 前置条件

1. **Python 3.10+**（纯标准库，无需 pip install 任何东西）
2. **Codex CLI 已登录**（这是唯一需要做的"认证"步骤）：
   ```bash
   npx @openai/codex login
   ```
   登录后会在 `~/.codex/auth.json` 生成 token（Windows: `C:\Users\你的用户名\.codex\auth.json`）。

   > 为什么用 Codex 的 token？因为它是官方 OAuth token，能直连 `chatgpt.com/backend-api` 绕过 Cloudflare 拦截，安全可审查（你随时能看到这个 token 干了什么）。不依赖任何浏览器扩展，不把 token 交给第三方。

### 用法

```bash
python backup_chatgpt.py              # 增量备份(日常用这个)
python backup_chatgpt.py --full       # 强制全量重新拉(换目录/修复时用)
python backup_chatgpt.py --dry-run    # 只预览会拉哪些,不实际写
python backup_chatgpt.py --dir /path  # 临时指定备份目录
python backup_chatgpt.py --help       # 帮助
```

### 配置

脚本开箱即用，默认值适合大多数人。如需自定义，用**环境变量**覆盖（不用改代码）：

| 环境变量 | 作用 | 默认值 |
|---|---|---|
| `CHATGPT_BACKUP_DIR` | 备份输出目录 | `~/chatgpt-backup-data` |
| `CODEX_AUTH_PATH` | auth.json 路径 | `~/.codex/auth.json` |
| `CHATGPT_BACKUP_TZ` | 时区偏移小时数 | `8`（东八区） |

```bash
# Linux/macOS
export CHATGPT_BACKUP_DIR=/data/chatgpt-backup
python backup_chatgpt.py

# Windows PowerShell
$env:CHATGPT_BACKUP_DIR = "E:\chatgpt-backup"
python backup_chatgpt.py
```

### 输出结构

```
你的备份目录/
├── index.json                          ← 水位线索引(增量依据)
└── conversations/
    └── 2026-07/
        ├── 比赛日总结要求.md
        ├── 医学影像反事实生成.md
        ├── 医学影像反事实生成_assets/     ← 对话里的图片
        │   ├── file_xxx.png
        │   └── ...
        └── ...
```

每个 `.md` 文件是可直接阅读的对话记录，含标题、时间、模型名、消息全文，图片以 `![](标题_assets/xxx.png)` 内联引用（在 VS Code / Typora 等编辑器里能直接看到图）。

### 设置定时自动备份

脚本本身不带定时。用你系统的定时机制调用它即可。

**Windows（任务计划程序）**：
```cmd
schtasks /create /tn "ChatGPTBackup" /tr "cmd /c python C:\path\to\backup_chatgpt.py >> C:\path\to\backup.log 2>&1" /sc daily /st 03:00
```

**macOS / Linux（cron）**：
```bash
crontab -e
# 每天凌晨 3 点运行,日志写到 backup.log
0 3 * * * /usr/bin/python3 /path/to/backup_chatgpt.py >> /path/to/backup.log 2>&1
```

### 排查问题

| 现象 | 原因 | 解决 |
|---|---|---|
| `HTTP 401` / token 过期 | auth.json 的 access_token 过期了 | 重新 `npx @openai/codex login`，再跑 |
| `HTTP 403` + Cf-Mitigated | Cloudflare 拦截（请求头不对） | 脚本已内置正确请求头；若仍出现说明 Cloudflare 更新了规则 |
| `HTTP 429` / 503 | 限流/服务暂不可用 | 脚本已自动重试 3 次；持续则等几分钟再跑 |
| 中文乱码 | Windows 控制台编码 | 脚本已强制 UTF-8 输出；若仍乱码，用 `chcp 65001` |
| 图片下载失败 | 网络问题或 token 过期 | 重跑脚本，已下载的图片会跳过，只补失败的 |
| `找不到 auth.json` | 没登录 Codex CLI | `npx @openai/codex login` |

### 踩坑记录（开发时遇到的，已全部解决，记录在此供排查）

1. **Cloudflare 403 challenge**：默认 User-Agent 会被 Cloudflare 拦。必须用浏览器 UA + `Accept-Encoding: identity`（这个最关键）+ `Referer/Origin: https://chatgpt.com` + `sec-fetch-*` 头。脚本 `auth_headers()` 已全部配好。

2. **时间戳格式**：接口返回的是 ISO 8601 字符串（`2026-07-09T03:21:14.807021Z`），不是 Unix 时间戳。脚本用 `_parse_ts()` 兼容两种格式。

3. **Windows 控制台编码**：Windows 默认 GBK，打印 emoji 会 `UnicodeEncodeError`。脚本开头强制 `sys.stdout.reconfigure(encoding="utf-8")`。

4. **图片下载要两次请求 + 两次鉴权**：对话 JSON 里图片是 `sediment://file_xxx` 引用，不是直链。要：
   - 第一步：`GET /files/{file_id}/download`（带 auth 头）→ 返回带签名的 `download_url`
   - 第二步：`GET download_url`（**也要带 auth 头**，否则 `403 File stream access denied`）→ 真实图片字节

5. **图片在对话数据里是引用，会重复**：同一条消息可能多次引用同一张图。脚本按 file_id 去重，已下载的图片跳过。

### 安全说明

- 脚本只连 `chatgpt.com/backend-api`，**不向任何第三方发送 token 或数据**
- token 来自本地 `~/.codex/auth.json`，处理完即用，不持久化、不上传
- 纯标准库，无第三方依赖，可逐行审查
- auth.json 里的 `access_token` 会过期，过期后脚本明确报错提示重新登录，**不会静默失败**

### 限制

- 依赖 Codex CLI 的 token，token 过期需重新登录（OAuth token 通常有效期较长，但不是永久）
- 拉取速度受 ChatGPT 接口限流影响，全量备份大量对话时较慢（增量则很快）
- 只备份对话里的图片（`image_asset_pointer`）；其他附件类型（代码解释器文件等）如需备份可在 `flatten_messages` 的 content_type 分支扩展

---

## 阶段二：加密发布到 GitHub Pages（异地备份 + 在线浏览）

本地备份防账号被封，但本地硬盘坏了 / 电脑丢了还是会丢。阶段二把备份**加密后**上传到 GitHub 仓库，用 GitHub Pages 提供「输入密码才能看的在线浏览」。

### 为什么加密

GitHub 免费版：public 仓库能开免费 Pages，private 仓库开 Pages 要 GitHub Pro（$4/月）。直接把明文对话传 public 仓库 = 全世界可看你的私密聊天，绝对不行。所以用 AES-256-GCM 加密内容，public 仓库里全是密文，只有知道密码的人能在浏览器解密看。

### 工作原理

```
本地 Markdown 备份
      ↓
publish.py
  ├─ wiki 单元 + 对话原档 转 HTML 片段
  ├─ 图片加密外置到 assets 仓库(内容寻址去重,sha256 做文件名)
  ├─ 随机生成 salt，用密码 PBKDF2 派生密钥
  ├─ AES-256-GCM 加密每条内容 -> data/{id}.enc
  ├─ 加密清单 -> manifest.enc（标题/时间列表）
  └─ salt + iterations 写入 cfg.js（非敏感，密码不在内）
      ↓
推送到 GitHub public 仓库(Pages) + assets 仓库(图片)
      ↓
浏览器打开 Pages 链接
  ├─ 读 cfg.js 拿 salt/iterations
  ├─ 输入密码 -> Web Crypto API PBKDF2 派生密钥（浏览器本地，不上传）
  ├─ fetch + 解密 manifest.enc -> 显示列表(知识图录/对话原档双 tab)
  └─ 点击条目 -> fetch + 解密 data/{id}.enc -> 渲染
```

**密码只在你浏览器本地使用，从不上传、从不存储。** GitHub 上只有密文 + salt（salt 公开没关系，没有密码无法派生密钥）。

### 加密参数

- 密钥派生：PBKDF2-HMAC-SHA256，salt 16 字节随机，iterations 210000（OWASP 2023 推荐）
- 对称加密：AES-256-GCM（认证加密，篡改即失败）
- 格式：`IV(12字节) + ciphertext + GCM tag(末尾16字节)`，与浏览器 Web Crypto API 严格对应
- 错误密码：GCM 认证失败，浏览器提示「密码错误或数据损坏」（不会暴露任何信息）

### 前置条件

1. 阶段一的本地备份已跑过（有 `conversations/` + Markdown）
2. `pip install cryptography`
3. GitHub 账号 + git（gh CLI 可选）
4. **两个 public 仓库**（在 GitHub 网页新建即可）：
   - Pages 仓库：存放加密文字 + 查看器，开启 GitHub Pages
   - Assets 仓库：存放加密图片，不开 Pages（只通过 raw.githubusercontent.com 访问）

### 配置仓库地址

publish.py 和 assets.py 默认用占位符地址，**你需要改成自己的**。两种方式：

**方式 A（推荐）：环境变量**
```bash
export CHATGPT_PAGES_REPO="https://github.com/你的用户名/你的pages仓库.git"
export CHATGPT_ASSETS_REPO="https://github.com/你的用户名/你的assets仓库.git"
export CHATGPT_ASSETS_RAW="https://raw.githubusercontent.com/你的用户名/你的assets仓库/main"
```

**方式 B：命令行参数**
```bash
python publish.py --repo https://github.com/你的用户名/你的pages仓库.git \
                  --assets-repo https://github.com/你的用户名/你的assets仓库.git
```

> 图片为什么要分仓？因为 GitHub Pages 仓库有 1GB / 单文件 100MB 限制。大量对话的图片可能超限。分仓后 assets 仓库只存加密图片（内容寻址去重），Pages 仓库只存加密文字，互不影响。raw.githubusercontent.com 已验证 `Access-Control-Allow-Origin: *`，浏览器跨仓 fetch + 解密可行。

### 用法

```bash
# 1. 加密并本地预览（不推送）
CHATGPT_BACKUP_DIR=/path/to/备份 python publish.py --dry-run

# 2. 本地预览验证
cd site && python -m http.server 8000
# 浏览器打开 http://localhost:8000 输入密码

# 3. 确认无误后，正式加密 + 推送
CHATGPT_BACKUP_DIR=/path/to/备份 python publish.py
# 按提示输入密码 + 仓库地址

# 4. 在 Pages 仓库 Settings -> Pages，Source 选 main 分支根目录，保存
# 5. 等几分钟，访问 https://你的用户名.github.io/仓库名/
```

环境变量：

| 环境变量 | 作用 | 默认值 |
|---|---|---|
| `CHATGPT_BACKUP_DIR` | 备份源目录 | `~/chatgpt-backup-data` |
| `CHATGPT_PUBLISH_SITE` | 站点输出目录 | `./site` |
| `CHATGPT_ASSETS_DIR` | assets 工作目录 | `./assets-work` |
| `CHATGPT_PUBLISH_PW` | 密码（非交互，脚本用） | 无，交互输入 |
| `CHATGPT_PAGES_REPO` | Pages 仓库地址 | 占位符（需配置） |
| `CHATGPT_ASSETS_REPO` | assets 仓库地址 | 占位符（需配置） |
| `CHATGPT_ASSETS_RAW` | assets raw base URL | 占位符（需配置） |

### 查看器

`site/index.html` 是纯静态加密查看器，浏览器端用 Web Crypto API 解密。功能：
- 双 tab：**知识图录**（wiki 提炼单元）+ **对话原档**（原始对话）
- 对话按轮次渲染：👤 用户 / 🤖 AI / 🔧 工具输出，三种视觉区分
- 图片跨仓 fetch + 解密，内容寻址去重
- 代码块语法高亮 + 一键复制
- 图片点击放大（lightbox）
- 标签筛选、标题搜索
- 学术纸本风格（暖米白底 + 朱红强调 + 衬线字体）

### salt 持久化（重要）

assets 仓库的 `.salt` 文件持久化保存 salt。这样：
- 每次发布复用同一 salt → 图片不用重新加密（内容寻址去重的前提）
- 换机器 clone assets 仓库后也能复用

**换密码 = key 变 = 所有图片需重新加密**：删除 `.salt` 和 `img/` 目录后重新发布。

### 密码管理

- **密码丢了 = 备份看不了**。密码不上传不存储，丢了无法找回。请用密码管理器保存。
- 换密码：删除 `.salt` 和 `img/`，重新跑 `publish.py` 输入新密码。

### 阶段二踩坑记录

1. **Python AES-GCM 与浏览器 Web Crypto 的格式对齐**：Python `cryptography` 的 `AESGCM.encrypt(iv, data, None)` 返回 `ciphertext + tag`（tag 在末尾）。浏览器 `crypto.subtle.decrypt` 期望的也是 `ciphertext + tag`。三方格式必须对齐，否则「unable to authenticate data」。

2. **salt 持久化**：随机 salt 导致每次 key 变化，但内容寻址去重会跳过重新加密，旧 key 的 .enc 用新 key 解不开（InvalidTag）。解法：salt 持久化到 `ASSETS_DIR/.salt`，跨机器复用。

3. **图片跨仓 CORS**：raw.githubusercontent.com 返回 `Access-Control-Allow-Origin: *`，浏览器可跨仓 fetch。但 GitHub API 有速率限制（未认证 60 次/小时），图片用 raw 不用 API。

### 容量规划

- GitHub 仓库建议 < 5GB
- 图片是主要体积：10 条对话约 28MB 图片 → 100 条约 280MB → 1000 条约 2.8GB
- 超过 5GB 时可按年份分仓：`assets-2024` / `assets-2025`，publish.py 改 `CHATGPT_ASSETS_RAW` 指向对应年份

### 阶段二限制

- 加密后无法在 Pages 上做全文搜索（密文搜不了），只能按标题搜。需要全文搜索请用本地 Markdown 备份。
- GitHub Pages 有仓库 1GB / 单文件 100MB 限制，超大量对话+图片需分仓。

---

## 阶段三（可选）：Wiki 知识整理

如果你不想只看原始对话，还想把零散的聊天**提炼成结构化知识库**，可以让 AI agent 按 [`WIKI_AGENT_SPEC.md`](WIKI_AGENT_SPEC.md) 操作：

- agent 读取 `conversations/` 下的原始对话
- **深度提炼 + 去重合并**（不是轻量摘要），输出到 `wiki/units/{slug}.md`
- 一个主题一个单元，单元间用 `[[slug]]` 交叉链接
- 图片用 `![[asset:文件名]]` 占位符引用（publish.py 自动加密外置）
- publish.py 会把 wiki 单元和对话原档都加密发布，查看器里分两个 tab

详见 [`WIKI_AGENT_SPEC.md`](WIKI_AGENT_SPEC.md)。这一步是可选的——不整理 wiki 也能直接发布对话原档。

---

## 阶段四（可选）：3D 知识图谱

如果已经有 `wiki/units/*.md`，可以生成一个独立的 3D 知识图谱页面，展示「知识单元、标签、单元间链接」之间的关系。

```bash
# 默认读取 CHATGPT_BACKUP_DIR 或 ~/chatgpt-backup-data，写入 ./site
python build_wiki_graph.py

# 显式指定备份目录和站点目录
python build_wiki_graph.py --backup-dir /path/to/备份 --site-dir ./site
```

输出文件：

```text
site/
├── graph.html   3D 图谱页面
├── graph.js     3D-force-graph 交互逻辑
└── graph.json   从 wiki 单元抽取的节点和关系
```

页面特性：
- 右侧列出所有知识单元，点击可聚焦节点
- 底部搜索框可搜索节点并高亮/定位
- 单元标签、`[[slug]]` wikilink、共享标签会形成关系边
- 只读取整理后的 wiki 单元，不暴露原始对话明文

生成后再运行 `publish.py` 推送站点即可，或者直接把 `site/graph.*` 提交到 Pages 仓库。

---

## 文件说明

```
gpt-backup-tools/
├── backup_chatgpt.py    阶段一:拉取备份(纯标准库)
├── publish.py           阶段二:加密发布(需 cryptography)
├── assets.py            阶段二:图片加密外置模块
├── WIKI_AGENT_SPEC.md   阶段三:wiki 整理规范(给 agent 看)
├── build_wiki_graph.py  阶段四:3D 知识图谱生成(纯标准库)
├── site/
│   └── index.html       加密查看器(纯静态,浏览器端 Web Crypto 解密)
├── .gitignore
└── README.md            本文档
```

发布后生成的文件（已被 .gitignore 忽略，勿提交）：
```
site/
├── cfg.js           加密参数(salt+iterations,发布时生成)
├── manifest.enc     加密的内容清单
├── data/{id}.enc    加密的内容
├── graph.html       3D 知识图谱页面(build_wiki_graph.py 生成)
├── graph.js         3D 图谱交互逻辑(build_wiki_graph.py 生成)
└── graph.json       3D 图谱数据(build_wiki_graph.py 生成)
assets-work/
├── .salt            持久化的 salt(跨机器复用)
└── img/{hash}.enc   加密的图片(内容寻址去重)
```

## License

MIT
