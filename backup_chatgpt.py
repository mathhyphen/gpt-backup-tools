#!/usr/bin/env python3
"""ChatGPT 对话增量备份脚本

原理:
  - 复用 Codex CLI 登录的 ~/.codex/auth.json 凭证(已审查安全)
  - 调 ChatGPT 内部 backend-api 拉对话
  - 用 update_time 作为水位线做增量:只拉/更新有变化的对话
  - 输出按日期分文件夹的可读 Markdown + 一个 index.json

用法:
  python backup_chatgpt.py              # 增量备份(日常)
  python backup_chatgpt.py --full       # 强制全量重新拉
  python backup_chatgpt.py --dry-run    # 只看会拉哪些,不实际写
"""

from __future__ import annotations

import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path

# 强制 stdout 用 UTF-8,避免 Windows GBK 控制台打印 emoji 报错
try:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
except (AttributeError, io.UnsupportedOperation):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

# ============ 配置区(可用环境变量覆盖) ============
AUTH_PATH = Path(os.environ.get("CODEX_AUTH_PATH") or (Path.home() / ".codex" / "auth.json"))
BACKUP_DIR = Path(os.environ.get("CHATGPT_BACKUP_DIR") or (Path.home() / "ChatGPT备份"))
BASE_URL = "https://chatgpt.com/backend-api"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
PAGE_LIMIT = 28  # ChatGPT 网页默认每页数量
TIMEOUT = 30
MAX_RETRIES = 3
# ==========================================

# 时区(改你的时区,默认东八区)
TZ = timezone(timedelta(hours=int(os.environ.get("CHATGPT_BACKUP_TZ", "8"))))


def log(msg: str) -> None:
    ts = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def auth_headers() -> dict[str, str]:
    """读 Codex 的 auth.json 拿 token。逻辑与已审查的 codex-chats-mcp 一致。"""
    if not AUTH_PATH.exists():
        log(f"❌ 找不到 {AUTH_PATH}")
        log("   请先运行: npx @openai/codex login  或在 Codex 桌面端登录")
        sys.exit(1)
    data = json.loads(AUTH_PATH.read_text(encoding="utf-8"))
    tokens = data["tokens"]
    return {
        "Authorization": f"Bearer {tokens['access_token']}",
        "ChatGPT-Account-ID": tokens["account_id"],
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
        "Accept-Encoding": "identity",
        "Referer": "https://chatgpt.com/",
        "Origin": "https://chatgpt.com",
        "Accept-Language": "en-US,en;q=0.9",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "same-origin",
        "sec-fetch-dest": "empty",
    }


def api_request(method: str, path: str, body: dict | None = None) -> tuple[int, dict | list | str]:
    url = f"{BASE_URL}{path}"
    data = json.dumps(body).encode() if body is not None else None
    headers = auth_headers()
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    for attempt in range(MAX_RETRIES):
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                raw = resp.read().decode(errors="replace")
                try:
                    return resp.status, json.loads(raw) if raw else {}
                except json.JSONDecodeError:
                    return resp.status, raw
        except urllib.error.HTTPError as e:
            if e.code == 401:
                log("❌ Token 已过期(401)。请重新运行: npx @openai/codex login")
                sys.exit(2)
            if e.code in (429, 503) and attempt < MAX_RETRIES - 1:
                wait = 5 * (attempt + 1)
                log(f"   ⏳ {e.code}, {wait}s 后重试...")
                time.sleep(wait)
                continue
            raw = e.read().decode(errors="replace")
            try:
                return e.code, json.loads(raw) if raw else {"detail": str(e)}
            except json.JSONDecodeError:
                return e.code, raw
        except urllib.error.URLError as e:
            if attempt < MAX_RETRIES - 1:
                log(f"   ⏳ 网络错误({e}),5s 后重试...")
                time.sleep(5)
                continue
            raise
    return 0, "max retries exceeded"


def list_conversations(max_results: int = 2000) -> list[dict]:
    """拉对话列表(按更新时间降序)。只取摘要字段。"""
    items: list[dict] = []
    offset = 0
    while len(items) < max_results:
        qs = f"offset={offset}&limit={PAGE_LIMIT}&order=updated"
        status, payload = api_request("GET", f"/conversations?{qs}")
        if status != 200 or not isinstance(payload, dict):
            log(f"❌ 拉列表失败: HTTP {status}")
            return items
        page = payload.get("items") or []
        if not page:
            break
        for c in page:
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
    """下载二进制到文件(带 auth 头,download_url 需要鉴权)。"""
    headers = auth_headers()
    headers["Accept"] = "*/*"
    req = urllib.request.Request(url, headers=headers)
    for attempt in range(MAX_RETRIES):
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                dest.write_bytes(resp.read())
                return dest.stat().st_size > 0
        except urllib.error.URLError as e:
            if attempt < MAX_RETRIES - 1:
                time.sleep(3)
                continue
            log(f"   ⚠️ 下载失败: {e}")
            return False
        except Exception as e:
            log(f"   ⚠️ 下载失败: {e}")
            return False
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


def conv_filepath(summary: dict) -> Path:
    """根据创建时间决定存哪个文件夹。"""
    create_time = summary.get("create_time")
    dt = _parse_ts(create_time)
    if dt is not None:
        month_dir = BACKUP_DIR / "conversations" / dt.strftime("%Y-%m")
    else:
        month_dir = BACKUP_DIR / "conversations" / "未知日期"
    month_dir.mkdir(parents=True, exist_ok=True)
    fname = safe_filename(summary["title"]) + ".md"
    return month_dir / fname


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


def backup(force_full: bool = False, dry_run: bool = False) -> None:
    log("=" * 50)
    log("开始备份 ChatGPT 对话")
    log(f"备份目录: {BACKUP_DIR}")
    log(f"模式: {'全量' if force_full else '增量'}{' (dry-run)' if dry_run else ''}")
    log("=" * 50)

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    index = load_index()

    log("📥 拉取对话列表...")
    convs = list_conversations()
    log(f"   服务器共有 {len(convs)} 条对话")

    # 增量判断:找出需要更新的
    to_update: list[dict] = []
    skipped = 0
    for c in convs:
        cid = c["id"]
        local = index.get(cid)
        if force_full or local is None or ts_to_sort(c.get("update_time")) > ts_to_sort(local.get("update_time")):
            to_update.append(c)
        else:
            skipped += 1
            # 增量关键:按 updated 排序,遇到第一条没变的,后面都不用看了
            if not force_full:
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
        fpath = conv_filepath(c)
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


def _print_help():
    print(__doc__)
    print("""
配置(环境变量,优先于默认值):
  CHATGPT_BACKUP_DIR   备份输出目录 (默认: ~/ChatGPT备份)
  CODEX_AUTH_PATH      auth.json 路径 (默认: ~/.codex/auth.json)
  CHATGPT_BACKUP_TZ    时区偏移小时数 (默认: 8 东八区)

依赖:
  - Python 3.10+
  - Codex CLI 已登录 (npx @openai/codex login)
  - 无需任何第三方库,纯标准库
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
    force_full = "--full" in args
    dry_run = "--dry-run" in args
    backup(force_full=force_full, dry_run=dry_run)
