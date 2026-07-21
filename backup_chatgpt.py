#!/usr/bin/env python3
"""ChatGPT 对话增量备份脚本 (Playwright 登录态版)

原理:
  - 与 deepseek_export.py 同款: Playwright 持久化 profile, 你在弹出的浏览器里
    登录 chatgpt.com 一次, 之后脚本复用登录态, 自动从 /api/auth/session 取新鲜
    accessToken, 全程无需再手动登录 (cookie 过期才需重登, 通常几周一月一次)
  - 所有 backend-api 请求走 Playwright 的 context.request: 自动携带全套 cookie
    (含 Cloudflare cf_clearance) + Chromium 网络栈指纹, 不再是裸 urllib 的
    "爬虫相" 请求, 429 限流大幅减少
  - token 过期 (401) 自动刷新重试, 不再需要 codex login
  - 用 update_time 作为水位线做增量: 只拉/更新有变化的对话
  - 输出按日期分文件夹的可读 Markdown + 一个 index.json

用法:
  # 首次: 弹浏览器, 登录 chatgpt.com (可能需过 Cloudflare 人机验证)
  .venv/Scripts/python.exe backup_chatgpt.py

  # 之后: 静默增量备份 (窗口移出屏幕, 不打扰; 见下方说明)
  .venv/Scripts/python.exe backup_chatgpt.py --headless

  python backup_chatgpt.py --full       # 强制全量重新拉
  python backup_chatgpt.py --dry-run    # 只看会拉哪些,不实际写
  python backup_chatgpt.py --scan-all   # 补拉历史缺失 (中断恢复)

依赖: .venv 里的 playwright (与 deepseek_export.py 共用), 无需其他第三方库
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import sys
import time
import urllib.parse
from datetime import datetime, timezone, timedelta
from pathlib import Path

from playwright.sync_api import sync_playwright

# 强制 stdout 用 UTF-8,避免 Windows GBK 控制台打印 emoji 报错
try:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
except (AttributeError, io.UnsupportedOperation):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

# ============ 配置区(可用环境变量覆盖) ============
BASE_DIR = Path(__file__).resolve().parent
PROFILE_DIR = Path(os.environ.get("CHATGPT_BACKUP_PROFILE") or (BASE_DIR / ".pw_profile_chatgpt"))
BACKUP_DIR = Path(os.environ.get("CHATGPT_BACKUP_DIR") or (Path.home() / "ChatGPT备份"))
HOME_URL = "https://chatgpt.com/"
SESSION_URL = "https://chatgpt.com/api/auth/session"
BASE_URL = "https://chatgpt.com/backend-api"
PAGE_LIMIT = 28  # ChatGPT 网页默认每页数量
TIMEOUT_MS = 30_000
MAX_RETRIES = 3
# 限流:每次 API 请求之间的最小间隔(秒)。全量拉取/429 限流时必备。
REQUEST_INTERVAL = float(os.environ.get("CHATGPT_BACKUP_INTERVAL", "1.5"))
# 日常增量只处理最近 N 天,减少列表/详情请求量以避开 429；--full/--scan-all 会忽略该限制。
DEFAULT_RECENT_DAYS = int(os.environ.get("CHATGPT_BACKUP_DAYS", "7"))
# 429/503 退避基数(秒),指数退避 base*2^attempt,上限 RATE_LIMIT_BACKOFF_MAX
RATE_LIMIT_BACKOFF_BASE = float(os.environ.get("CHATGPT_BACKUP_BACKOFF", "30"))
RATE_LIMIT_BACKOFF_MAX = 180.0
_last_request_ts = 0.0  # 上次请求的单调时钟时间戳,用于节流

# 浏览器会话全局(main 里注入):页面 + 新鲜 token + 账号 ID
_page = None         # 停留在 chatgpt.com origin 的页面; 所有 API 请求经 page.evaluate(fetch) 发出
_token: str | None = None        # 从 /api/auth/session 取的新鲜 accessToken
_account_id: str | None = None   # 从 SPA 的 backend-api 请求头里捕获 (多 workspace 账号需要)
# 为什么不用 ctx.request: 实测它会绕过系统代理直连, 在被 DNS 污染的网络里直接
# ETIMEDOUT (解析到假 IPv6); page.evaluate(fetch) 与 SPA 走完全相同的网络路径
# (代理/cookie/TLS 指纹), 是最稳的通道 —— deepseek 的消息拉取也是同款做法。
# ==========================================

# 时区(改你的时区,默认东八区)
TZ = timezone(timedelta(hours=int(os.environ.get("CHATGPT_BACKUP_TZ", "8"))))


def log(msg: str) -> None:
    ts = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def auth_headers() -> dict[str, str]:
    """用浏览器会话里取到的新鲜 token 构造请求头。cookie 由 ctx.request 自动带。"""
    headers = {
        "Authorization": f"Bearer {_token}",
        "Accept": "application/json",
        "Accept-Encoding": "identity",
        "Referer": HOME_URL,
        "Origin": "https://chatgpt.com",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if _account_id:
        headers["ChatGPT-Account-ID"] = _account_id
    return headers


def _throttle() -> None:
    """节流:保证两次 API 请求之间至少间隔 REQUEST_INTERVAL 秒,缓解 429 限流。"""
    global _last_request_ts
    if REQUEST_INTERVAL <= 0:
        return
    dt = time.monotonic() - _last_request_ts
    if dt < REQUEST_INTERVAL:
        time.sleep(REQUEST_INTERVAL - dt)
    _last_request_ts = time.monotonic()


def _backoff_seconds(headers: dict, attempt: int) -> float:
    """429/503 退避:优先读 Retry-After 头,否则指数退避(base*2^attempt,上限 MAX)。"""
    ra = (headers or {}).get("retry-after")
    if ra:
        try:
            return min(float(ra), RATE_LIMIT_BACKOFF_MAX)
        except ValueError:
            pass
    return min(RATE_LIMIT_BACKOFF_BASE * (2 ** attempt), RATE_LIMIT_BACKOFF_MAX)


def refresh_session_token() -> bool:
    """token 过期时从 /api/auth/session 重新取新鲜 accessToken。成功返回 True。"""
    global _token
    token = fetch_session_token()
    if token:
        _token = token
        log("   🔄 token 已自动刷新")
        return True
    return False


def _page_fetch(url: str, method: str = "GET", headers: dict | None = None,
                body: str | None = None, timeout_s: int = 30, binary: bool = False) -> dict:
    """在页面上下文里发 fetch (credentials:'include' 自动带 cookie)。
    返回 {status, retry_after, text} 或 binary 时 {status, retry_after, b64}。
    网络错误/超时会让 evaluate 抛异常, 由调用方重试。"""
    js = """async ([url, method, headers, body, timeoutS, binary]) => {
        const ctrl = new AbortController();
        const timer = setTimeout(() => ctrl.abort(), timeoutS * 1000);
        try {
            const opts = {method, credentials: 'include', signal: ctrl.signal, headers};
            if (body !== null) opts.body = body;
            const r = await fetch(url, opts);
            const ra = r.headers.get('retry-after');
            if (binary) {
                const bytes = new Uint8Array(await r.arrayBuffer());
                let bin = '';
                const CHUNK = 0x8000;
                for (let i = 0; i < bytes.length; i += CHUNK)
                    bin += String.fromCharCode.apply(null, bytes.subarray(i, i + CHUNK));
                return {status: r.status, retry_after: ra, b64: btoa(bin)};
            }
            return {status: r.status, retry_after: ra, text: await r.text()};
        } finally { clearTimeout(timer); }
    }"""
    return _page.evaluate(js, [url, method, headers or {}, body, timeout_s, binary])


def _retry_after(res: dict) -> str | None:
    ra = res.get("retry_after")
    return str(ra) if ra else None


def api_request(method: str, path: str, body: dict | None = None) -> tuple[int, dict | list | str]:
    url = f"{BASE_URL}{path}"
    data = json.dumps(body) if body is not None else None
    _throttle()
    for attempt in range(MAX_RETRIES):
        headers = auth_headers()
        if data is not None:
            headers["Content-Type"] = "application/json"
        try:
            res = _page_fetch(url, method=method, headers=headers, body=data, timeout_s=TIMEOUT_MS // 1000)
        except Exception as e:
            if attempt < MAX_RETRIES - 1:
                log(f"   ⏳ 网络错误({type(e).__name__}),5s 后重试...")
                time.sleep(5)
                continue
            raise
        status = res["status"]
        if status == 401:
            # token 过期: 自动刷新后重试 (占用一次重试额度)
            if attempt < MAX_RETRIES - 1 and refresh_session_token():
                continue
            log("❌ 登录态已失效(401 且刷新失败)。请重新运行(不带 --headless)登录一次。")
            sys.exit(2)
        if status in (429, 503) and attempt < MAX_RETRIES - 1:
            wait = _backoff_seconds({"retry-after": _retry_after(res)}, attempt)
            log(f"   ⏳ {status} (第{attempt + 1}/{MAX_RETRIES} 次), 退避 {wait:.0f}s 后重试...")
            time.sleep(wait)
            _last_request_ts = 0.0  # 退避完直接发,不再叠加节流
            continue
        raw = res.get("text") or ""
        try:
            return status, json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            return status, raw
    return 0, "max retries exceeded"


def list_conversations(max_results: int = 2000, cutoff: datetime | None = None) -> list[dict]:
    """拉对话列表(按更新时间降序)。只取摘要字段。cutoff 存在时遇到旧对话就停止翻页。"""
    items: list[dict] = []
    offset = 0
    stop_at_cutoff = False
    while len(items) < max_results and not stop_at_cutoff:
        qs = f"offset={offset}&limit={PAGE_LIMIT}&order=updated"
        status, payload = api_request("GET", f"/conversations?{qs}")
        if status != 200 or not isinstance(payload, dict):
            log(f"❌ 拉列表失败: HTTP {status}")
            return items
        page = payload.get("items") or []
        if not page:
            break
        for c in page:
            updated_at = _parse_ts(c.get("update_time"))
            if cutoff is not None and updated_at is not None and updated_at < cutoff:
                stop_at_cutoff = True
                break
            items.append({
                "id": c.get("id"),
                "title": c.get("title") or "无标题",
                "create_time": c.get("create_time"),
                "update_time": c.get("update_time"),
                "is_archived": c.get("is_archived"),
            })
        offset += len(page)
        total = payload.get("total")
        if isinstance(total, int) and offset >= total:
            break
    return items


def get_conversation(conv_id: str) -> dict | None:
    """拉单条对话完整内容(含消息树)。"""
    status, payload = api_request("GET", f"/conversation/{conv_id}")
    if status != 200:
        log(f"   ⚠️ 拉取 {conv_id} 失败: HTTP {status}")
        return None
    return payload if isinstance(payload, dict) else None


def download_bytes(url: str, dest: Path) -> bool:
    """下载二进制到文件(带 auth 头,download_url 需要鉴权)。页面内 fetch 拿 base64。"""
    for attempt in range(MAX_RETRIES):
        headers = auth_headers()
        headers["Accept"] = "*/*"
        _throttle()
        try:
            res = _page_fetch(url, headers=headers, timeout_s=TIMEOUT_MS // 1000, binary=True)
        except Exception as e:
            if attempt < MAX_RETRIES - 1:
                time.sleep(3)
                continue
            log(f"   ⚠️ 下载失败: {type(e).__name__}")
            return False
        status = res["status"]
        if status in (429, 503) and attempt < MAX_RETRIES - 1:
            wait = _backoff_seconds({"retry-after": _retry_after(res)}, attempt)
            log(f"   ⚠️ 图片下载 {status}, 退避 {wait:.0f}s 后重试...")
            time.sleep(wait)
            _last_request_ts = 0.0
            continue
        if status == 401 and attempt < MAX_RETRIES - 1 and refresh_session_token():
            continue
        if status != 200:
            log(f"   ⚠️ 下载失败: HTTP {status}")
            return False
        dest.write_bytes(base64.b64decode(res.get("b64") or ""))
        return dest.stat().st_size > 0
    return False


def download_asset(file_id: str, assets_dir: Path) -> str | None:
    """下载单个资源文件到 assets_dir。返回本地文件名,失败返回 None。

    流程:GET /files/{id}/download -> 取 download_url(带签名) -> 带 auth 头下载字节。
    download_url 不带 auth 头会返回 403 'File stream access denied'。
    """
    status, payload = api_request("GET", f"/files/{file_id}/download")
    if status != 200 or not isinstance(payload, dict):
        log(f"   ⚠️ 获取下载链接失败 {file_id[:20]}: HTTP {status}")
        return None
    dl_url = payload.get("download_url")
    orig_name = payload.get("file_name") or f"{file_id}.bin"
    if not dl_url:
        return None
    ext = Path(orig_name).suffix or ".bin"
    fname = safe_filename(file_id[:20] + ext)
    assets_dir.mkdir(parents=True, exist_ok=True)
    dest = assets_dir / fname
    # 增量:文件已存在且非空就跳过下载
    if dest.exists() and dest.stat().st_size > 0:
        return dest.name
    if download_bytes(dl_url, dest):
        return dest.name
    return None


def flatten_messages(conv: dict) -> list[dict]:
    """把 mapping 树按 current_node 回溯成线性消息列表(用户看到的顺序)。

    保留每条消息的 parts(文本 + 图片等),按原始顺序输出。
    跳过 system 角色的占位根节点。
    """
    mapping = conv.get("mapping", {})
    current = conv.get("current_node")
    path: list[dict] = []
    visited = set()
    while current and current not in visited:
        visited.add(current)
        node = mapping.get(current, {})
        msg = node.get("message")
        if msg and msg.get("author", {}).get("role") != "system":
            role = msg.get("author", {}).get("role", "?")
            raw_parts = msg.get("content", {}).get("parts", []) or []
            rendered: list[dict] = []
            for p in raw_parts:
                if isinstance(p, str):
                    if p.strip():
                        rendered.append({"type": "text", "text": p})
                elif isinstance(p, dict):
                    ct = p.get("content_type")
                    if ct == "text":
                        rendered.append({"type": "text", "text": p.get("text", "")})
                    elif ct == "image_asset_pointer":
                        ptr = p.get("asset_pointer", "")
                        fid = ptr.replace("sediment://", "", 1) if ptr.startswith("sediment://") else ptr
                        rendered.append({
                            "type": "image",
                            "file_id": fid,
                            "width": p.get("width"),
                            "height": p.get("height"),
                            "size_bytes": p.get("size_bytes"),
                        })
                    # 其他 content_type(如代码解释器附件)可在此扩展
            if rendered:
                create_time = ts_to_str(msg.get("create_time"))
                model = (msg.get("metadata") or {}).get("model_slug", "")
                text_only = "\n".join(rp["text"] for rp in rendered if rp["type"] == "text").strip()
                path.append({
                    "role": role,
                    "parts": rendered,
                    "content": text_only,
                    "create_time": create_time,
                    "model": model,
                })
        current = node.get("parent")
    path.reverse()
    return path


def safe_filename(title: str, max_len: int = 50) -> str:
    """把标题转成安全的文件名。"""
    title = re.sub(r'[<>:"/\\|?*\n\r\t]', "", title).strip()
    title = re.sub(r"\s+", " ", title)
    if len(title) > max_len:
        title = title[:max_len]
    return title or "无标题"


def _parse_ts(ts):
    """解析时间戳,兼容 Unix 秒/ISO 8601 字符串两种格式。返回 datetime 或 None。"""
    if ts is None:
        return None
    # Unix 时间戳(数字)
    if isinstance(ts, (int, float)):
        try:
            return datetime.fromtimestamp(ts, TZ)
        except (TypeError, ValueError, OSError):
            return None
    # ISO 8601 字符串,如 "2026-07-09T03:21:14.807021Z"
    if isinstance(ts, str):
        try:
            return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(TZ)
        except ValueError:
            return None
    return None


def ts_to_str(ts) -> str:
    dt = _parse_ts(ts)
    return dt.strftime("%Y-%m-%d %H:%M") if dt else "未知"


def ts_to_sort(ts) -> float:
    """转成可比的浮点数,用于增量比较。无法解析返回 0。"""
    dt = _parse_ts(ts)
    return dt.timestamp() if dt else 0.0


def to_markdown(conv: dict, summary: dict, assets_dir: Path | None = None) -> str:
    """把一条对话转成可读 Markdown。assets_dir 给定时会下载图片并插入引用。"""
    messages = flatten_messages(conv)
    lines = [
        f"# {summary['title']}",
        "",
        f"**对话ID**: `{summary['id']}`  ",
        f"**创建**: {ts_to_str(summary['create_time'])}  ",
        f"**更新**: {ts_to_str(summary['update_time'])}  ",
        f"**消息数**: {len(messages)}",
        "",
        "---",
        "",
    ]
    img_downloaded = 0
    for msg in messages:
        time_tag = f" <sub>{msg['create_time']}</sub>" if msg.get("create_time") and msg["create_time"] != "未知" else ""
        if msg["role"] == "user":
            lines.append(f"## 👤 我{time_tag}")
        elif msg["role"] == "assistant":
            model_tag = f" ({msg['model']})" if msg["model"] else ""
            lines.append(f"## 🤖 ChatGPT{model_tag}{time_tag}")
        elif msg["role"] == "tool":
            lines.append(f"## 🔧 工具输出{time_tag}")
        else:
            lines.append(f"## {msg['role']}{time_tag}")
        lines.append("")
        for part in msg["parts"]:
            if part["type"] == "text":
                if part["text"].strip():
                    lines.append(part["text"])
                    lines.append("")
            elif part["type"] == "image":
                local_name = None
                if assets_dir is not None and part.get("file_id"):
                    local_name = download_asset(part["file_id"], assets_dir)
                if local_name:
                    img_downloaded += 1
                    lines.append(f"![图片]({Path(assets_dir.name) / local_name})")
                else:
                    size_kb = (part.get("size_bytes") or 0) // 1024
                    dims = f"{part.get('width','?')}x{part.get('height','?')}"
                    lines.append(f"_[图片 {dims} {size_kb}KB 未下载]_")
                lines.append("")
    if img_downloaded:
        lines.insert(8, f"**图片数**: {img_downloaded}  ")
    return "\n".join(lines)


def conv_filepath(summary: dict, index: dict) -> Path:
    """根据创建时间决定存哪个文件夹。

    同名标题加 conversation ID 短缀避免覆盖。
    """
    create_time = summary.get("create_time")
    dt = _parse_ts(create_time)
    if dt is not None:
        month_dir = BACKUP_DIR / "conversations" / dt.strftime("%Y-%m")
    else:
        month_dir = BACKUP_DIR / "conversations" / "未知日期"
    month_dir.mkdir(parents=True, exist_ok=True)
    cid = summary["id"]
    base = safe_filename(summary["title"])
    fname = base + ".md"
    fpath = month_dir / fname
    rel = str(fpath.relative_to(BACKUP_DIR)).replace("\\", "/")
    # 检查目标文件是否被不同 ID 的对话占用(标题相同的不同对话)
    owner = None
    for occ_id, info in index.items():
        if info.get("file") == rel:
            owner = occ_id
            break
    if owner and owner != cid:
        fname = f"{base}_{cid[:8]}.md"
        fpath = month_dir / fname
    elif owner is None and fpath.exists():
        # 文件存在但 index 无记录(旧备份残留),也加后缀避免覆盖
        fname = f"{base}_{cid[:8]}.md"
        fpath = month_dir / fname
    return fpath


def load_index() -> dict:
    idx_path = BACKUP_DIR / "index.json"
    if idx_path.exists():
        try:
            return json.loads(idx_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            log("⚠️ index.json 损坏,将重建")
    return {}


def save_index(index: dict) -> None:
    idx_path = BACKUP_DIR / "index.json"
    idx_path.parent.mkdir(parents=True, exist_ok=True)
    idx_path.write_text(json.dumps(index, indent=2, ensure_ascii=False), encoding="utf-8")


def backup(force_full: bool = False, dry_run: bool = False, scan_all: bool = False, recent_days: int | None = DEFAULT_RECENT_DAYS) -> None:
    use_recent_window = recent_days is not None and recent_days > 0 and not force_full and not scan_all
    cutoff = datetime.now(TZ) - timedelta(days=recent_days) if use_recent_window else None
    mode_extra = f" (近{recent_days}天)" if use_recent_window else ""
    log("=" * 50)
    log("开始备份 ChatGPT 对话")
    log(f"备份目录: {BACKUP_DIR}")
    log(f"模式: {'全量' if force_full else '增量'}{' (dry-run)' if dry_run else ''}{' (scan-all)' if scan_all else ''}{mode_extra}")
    log("=" * 50)

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    index = load_index()

    log("📥 拉取对话列表...")
    convs = list_conversations(cutoff=cutoff)
    list_scope = f"近{recent_days}天" if cutoff is not None else "当前扫描范围"
    log(f"   {list_scope}共有 {len(convs)} 条对话")

    # 增量判断:找出需要更新的
    to_update: list[dict] = []
    skipped = 0
    for c in convs:
        updated_at = _parse_ts(c.get("update_time"))
        if cutoff is not None and updated_at is not None and updated_at < cutoff:
            break
        cid = c["id"]
        local = index.get(cid)
        if force_full or local is None or ts_to_sort(c.get("update_time")) > ts_to_sort(local.get("update_time")):
            to_update.append(c)
        else:
            skipped += 1
            # 增量关键:按 updated 排序,遇到第一条没变的,后面都不用看了
            # scan-all 模式下不停(用于补拉历史缺失的中断恢复场景)
            if not force_full and not scan_all:
                break

    log(f"   需要更新: {len(to_update)} 条, 跳过: {skipped} 条(已是最新)")

    if dry_run:
        log("\n📋 Dry-run 预览(不会实际写入):")
        for c in to_update[:20]:
            log(f"   - [{ts_to_str(c['update_time'])}] {c['title']}")
        if len(to_update) > 20:
            log(f"   ... 还有 {len(to_update) - 20} 条")
        log("\n✅ Dry-run 完成,未写入任何文件")
        return

    if not to_update:
        log("✨ 没有需要更新的对话,所有备份已是最新")
        return

    # 逐条拉全文并存盘
    success = 0
    failed = 0
    for i, c in enumerate(to_update, 1):
        cid = c["id"]
        log(f"[{i}/{len(to_update)}] 拉取: {c['title']}")
        full = get_conversation(cid)
        if full is None:
            failed += 1
            continue
        # 图片存到与对话同名的 _assets 子文件夹
        fpath = conv_filepath(c, index)
        assets_dir = fpath.parent / (safe_filename(c["title"]) + "_assets")
        md = to_markdown(full, c, assets_dir=assets_dir)
        fpath.write_text(md, encoding="utf-8")
        index[cid] = {
            "id": cid,
            "title": c["title"],
            "create_time": c.get("create_time"),
            "update_time": c.get("update_time"),
            "file": str(fpath.relative_to(BACKUP_DIR)).replace("\\", "/"),
        }
        success += 1
        # 每拉一条存一次 index,防止中途崩了全丢进度
        save_index(index)

    save_index(index)
    log("=" * 50)
    log(f"✅ 备份完成: 成功 {success}, 失败 {failed}")
    log(f"📁 备份目录: {BACKUP_DIR}")
    log(f"📊 索引共记录 {len(index)} 条对话")
    log("=" * 50)


# ---------- 浏览器会话 ----------

def fetch_session_token() -> str | None:
    """从 /api/auth/session 取新鲜 accessToken(页面内 fetch 自动带 cookie)。
    未登录或失效时返回 None。这就是"登录一次后永久免登录"的关键:
    只要浏览器 profile 里的 cookie 有效, 每次运行都能拿到新鲜 token。"""
    try:
        res = _page_fetch(SESSION_URL, headers={"Accept": "application/json"})
        if res["status"] != 200:
            return None
        data = json.loads(res.get("text") or "{}")
        token = data.get("accessToken")
        return token if isinstance(token, str) and len(token) > 20 else None
    except Exception:
        return None


def attach_account_id_capture(page) -> dict:
    """拦截 SPA 发往 backend-api 的请求, 捕获 chatgpt-account-id 请求头。
    单账号通常不需要这个头, 但多 workspace (团队版) 账号缺了会 401/403。
    返回一个 dict, 捕获到后 captured['id'] 会被填上。"""
    captured = {"id": None}

    def on_request(req):
        if captured["id"] or "/backend-api/" not in req.url:
            return
        h = req.headers.get("chatgpt-account-id")
        if h:
            captured["id"] = h

    page.on("request", on_request)
    return captured


def probe_login() -> bool:
    """探测当前 profile 是否已登录: 能拿到 token 且 conversations 接口 200。"""
    global _token
    token = fetch_session_token()
    if not token:
        return False
    _token = token
    status, payload = api_request("GET", "/conversations?offset=0&limit=1&order=updated")
    if status == 200 and isinstance(payload, dict) and "items" in payload:
        return True
    # 403 且没捕获到 account id 时提示多 workspace 问题
    if status in (401, 403) and not _account_id:
        log(f"   ⚠️ 探测接口 HTTP {status}, 且未捕获到 ChatGPT-Account-ID (多 workspace 账号?)")
    return False


def ensure_login(page, headless: bool) -> None:
    """确保已登录。已登录直接返回; 未登录时 headed 模式引导用户手动登录,
    headless 模式直接报错退出。Cloudflare 人机验证也由用户在弹出窗口里完成。"""
    global _token
    if probe_login():
        log("✅ 登录态有效 (复用浏览器 profile)")
        return
    if headless:
        log("❌ headless 模式下登录态无效。可能 cookie 过期或 Cloudflare 重新挑战。")
        log("   请先跑一次不带 --headless 的命令, 在弹出的浏览器里重新登录/过人机验证。")
        sys.exit(1)
    log("")
    log("⏳ 请在刚弹出的浏览器窗口里登录 ChatGPT:")
    log("   1. 页面应已打开 chatgpt.com (若出现 Cloudflare 人机验证, 先点掉)")
    log("   2. 完成登录 (账号密码/Google/微软等 SSO 都行)")
    log("   3. 登录成功看到对话列表后, 脚本会自动检测并继续")
    log("   (最长等待 10 分钟)")
    deadline = time.time() + 600
    while time.time() < deadline:
        try:
            page.wait_for_timeout(5000)
        except Exception:
            break
        # 用户可能在页面上操作, 轻推一下首页触发 SPA 发请求 (顺便捕获 account id)
        try:
            if "chatgpt.com" in (page.url or ""):
                page.goto(HOME_URL, wait_until="domcontentloaded", timeout=20000)
        except Exception:
            pass
        if probe_login():
            log("   ✅ 登录成功, 登录态已保存到浏览器 profile")
            return
        remaining = int((deadline - time.time()) / 60)
        log(f"   ...仍在等待登录 (剩约 {remaining} 分钟)")
    log("❌ 10 分钟内未检测到有效登录, 退出。请确认网络后重试。")
    sys.exit(1)


def _print_help():
    print(__doc__)
    print("""
配置(环境变量,优先于默认值):
  CHATGPT_BACKUP_DIR      备份输出目录 (默认: ~/ChatGPT备份)
  CHATGPT_BACKUP_PROFILE  浏览器 profile 目录 (默认: 脚本旁 .pw_profile_chatgpt)
  CHATGPT_BACKUP_TZ       时区偏移小时数 (默认: 8 东八区)
  CHATGPT_BACKUP_DAYS     日常增量只处理最近 N 天 (默认: 7; 设 0 不限制)
  CHATGPT_BACKUP_INTERVAL 请求最小间隔秒数 (默认: 1.5)

参数:
  --headless             静默模式 (已登录后日常用): 窗口移到屏幕外, 不打扰。
                         注意不是真无头——Cloudflare 会拦截真无头浏览器
  --days N               临时覆盖最近 N 天限制；--days 0 表示不限制
  --scan-all/--full      补历史/全量模式,自动忽略最近 N 天限制
  --dir <路径>           临时覆盖备份目录
  --profile <路径>       临时覆盖浏览器 profile 目录

依赖:
  - Python 3.10+
  - .venv 里的 playwright (与 deepseek_export.py 共用同一个 .venv)
""")


if __name__ == "__main__":
    args = sys.argv[1:]
    if "--help" in args or "-h" in args:
        _print_help()
        sys.exit(0)
    # --dir <路径> 临时覆盖备份目录
    if "--dir" in args:
        i = args.index("--dir")
        if i + 1 < len(args):
            BACKUP_DIR = Path(args[i + 1])
            args = args[:i] + args[i+2:]
    if "--profile" in args:
        i = args.index("--profile")
        if i + 1 < len(args):
            PROFILE_DIR = Path(args[i + 1])
            args = args[:i] + args[i+2:]
    recent_days = DEFAULT_RECENT_DAYS
    if "--days" in args:
        i = args.index("--days")
        if i + 1 < len(args):
            recent_days = int(args[i + 1])
            args = args[:i] + args[i+2:]
    force_full = "--full" in args
    dry_run = "--dry-run" in args
    scan_all = "--scan-all" in args
    headless = "--headless" in args

    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    log(f"启动浏览器 (profile: {PROFILE_DIR}, 静默模式: {headless})")
    launch_args = ["--disable-blink-features=AutomationControlled"]
    if headless:
        # 实测 Cloudflare 能识别所有真无头模式 (headless shell 和 --headless=new
        # 都会被拦在 "Just a moment" 挑战页, /api/auth/session 返回 403)。
        # 唯一稳定的"静默"方案: 真 headed 浏览器, 但把窗口移到屏幕外。
        launch_args += ["--window-position=32000,32000", "--window-size=1280,800"]
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE_DIR),
            headless=False,  # 永远 headed; --headless 只控制窗口是否移出屏幕
            viewport={"width": 1280, "height": 800},
            args=launch_args,
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        _page = page  # 关键: 所有 API 请求经 page.evaluate(fetch), 与 SPA 同网络路径

        # 先拦截, 再导航: SPA 加载时会发 backend-api 请求, 顺便捕获 account id
        captured = attach_account_id_capture(page)
        try:
            page.goto(HOME_URL, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(5000)  # 给 SPA 时间发请求 (捕获 account id)
        except Exception as e:
            log(f"   ⚠️ 首页加载异常(继续): {e}")
        _account_id = captured["id"]
        if _account_id:
            log(f"   捕获到 ChatGPT-Account-ID: {_account_id[:8]}...")

        ensure_login(page, headless)
        backup(force_full=force_full, dry_run=dry_run, scan_all=scan_all, recent_days=recent_days)
        ctx.close()
