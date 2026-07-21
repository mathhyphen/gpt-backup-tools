#!/usr/bin/env python3
"""ChatGPT 备份加密发布脚本(阶段三 - wiki + 对话原档)

读取 wiki/units/ 下的知识单元 + conversations/ 下的对话原档,加密发布:
- 知识单元文字 -> 加密 .enc -> Pages 仓库
- 对话原档文字 -> 加密 .enc -> Pages 仓库(data/conv/)
- 图片 -> 加密 .enc -> Assets 仓库(内容寻址去重,wiki/对话共享)

浏览器端用 Web Crypto API 解密。密码不存储不上传。

加密格式(与 site/index.html 查看器严格对应):
  密钥派生: PBKDF2-HMAC-SHA256, salt 随机, iterations=210000
  对称加密: AES-256-GCM, IV(12字节) + ciphertext(含 tag)
  manifest.enc: 加密的 { units:[...], convs:[...], salt }
  data/{slug}.enc: 加密的单元 HTML
  Assets 仓库 img/{sha256}.{ext}.enc: 加密的图片字节(内容寻址去重)

用法:
  python publish.py                         # 交互式密码,默认双仓推送
  python publish.py --dry-run               # 只加密不推送,本地预览
  python publish.py --site-dir ./site       # 指定 Pages 站点目录
  python publish.py --assets-dir ./assets   # 指定 Assets 工作目录
  python publish.py --repo URL --assets-repo URL  # 指定仓库地址

环境变量:
  CHATGPT_BACKUP_DIR     备份根目录(含 wiki/)
  CHATGPT_PUBLISH_SITE   Pages 站点目录
  CHATGPT_ASSETS_DIR     Assets 工作目录
  CHATGPT_PUBLISH_PW     密码(非交互)
  CHATGPT_PAGES_REPO     Pages 仓库地址
  CHATGPT_ASSETS_REPO    Assets 仓库地址

需要: pip install cryptography
"""

from __future__ import annotations

import io
import os
import re
import sys
import json
import base64
import secrets
import subprocess
import hashlib
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
except (AttributeError, io.UnsupportedOperation):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
    from cryptography.hazmat.primitives import hashes
except ImportError:
    print("缺少 cryptography 库,请运行: pip install cryptography")
    sys.exit(1)

import assets as assets_mod  # noqa: E402

# ============ 配置 ============
BACKUP_DIR = Path(os.environ.get("CHATGPT_BACKUP_DIR") or (Path.home() / "ChatGPT备份"))
SCRIPT_DIR = Path(__file__).parent.resolve()
SITE_DIR = Path(os.environ.get("CHATGPT_PUBLISH_SITE") or (SCRIPT_DIR / "site"))
ASSETS_DIR = Path(os.environ.get("CHATGPT_ASSETS_DIR") or (SCRIPT_DIR / "assets-work"))
PAGES_REPO = os.environ.get("CHATGPT_PAGES_REPO", "https://github.com/mathhyphen/chatgpt-backup.git")
ASSETS_REPO = os.environ.get("CHATGPT_ASSETS_REPO", assets_mod.ASSETS_REPO)
ASSETS_RAW_BASE = os.environ.get("CHATGPT_ASSETS_RAW", assets_mod.ASSETS_RAW_BASE)
ITERATIONS = 210000
# =============================


def log(msg: str) -> None:
    print(msg, flush=True)


def derive_key(password: str, salt: bytes) -> bytes:
    """PBKDF2-HMAC-SHA256 派生 256 位密钥,与 Web Crypto API 对应。"""
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=ITERATIONS)
    return kdf.derive(password.encode("utf-8"))


def encrypt_bytes(plaintext: bytes, key: bytes) -> bytes:
    """AES-256-GCM 加密。返回 IV(12) + ciphertext(含 tag)。与浏览器 decrypt 对应。"""
    iv = secrets.token_bytes(12)
    return iv + AESGCM(key).encrypt(iv, plaintext, None)


def esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


# ============ Wiki 单元解析 ============

ASSET_RE = re.compile(r"!\[\[asset:([^\]]+)\]\]")
LINK_RE = re.compile(r"\[\[([a-z0-9-]+)\]\](?:\s*-\s*(.+))?")
# 对话中的图片引用: ![图片](对话名_assets\file_xxx.png)
CONV_IMG_RE = re.compile(r"!\[[^\]]*\]\(([^)]+)\)")
# 对话回合标记: ## 👤 我 <sub>2026-07-08 10:55</sub> 或 ## 🤖 ChatGPT (model) <sub>...>
CONV_TURN_RE = re.compile(r"^## (👤|🤖)\s+(.+?)(?:\s*<sub>(.+?)</sub>)?\s*$", re.MULTILINE)


def parse_unit(md_path: Path) -> dict:
    """解析一个 wiki 单元 Markdown,返回 {slug,title,tags,summary,body_md,assets}。

    assets = [{placeholder, filename}] 单元里引用的图片
    body_md = 去掉 frontmatter(> 来源/标签)后的正文
    """
    md = md_path.read_text(encoding="utf-8")
    slug = md_path.stem
    lines = md.split("\n")

    title = slug
    tags: list[str] = []
    summary = ""
    body_start = 0

    # 标题:第一个 # 开头
    for i, line in enumerate(lines):
        if line.startswith("# "):
            title = line[2:].strip()
            body_start = i + 1
            break

    # frontmatter:> 来源 / > 标签(紧跟标题的引用块)
    for i in range(body_start, len(lines)):
        line = lines[i].strip()
        if line.startswith(">"):
            m = re.search(r"\*?\*?标签\*?\*?:\s*(.+)", line)
            if m:
                tags = [t.strip() for t in m.group(1).split() if t.startswith("#")]
            m = re.search(r"\*?\*?来源\*?\*?:\s*(.+)", line)
            if m:
                pass  # 来源信息,不单独存
            body_start = i + 1
        elif line == "":
            continue
        else:
            body_start = i
            break

    body = "\n".join(lines[body_start:])

    # 概要(第一个 ## 概要 下的内容)
    m = re.search(r"## 概要\s*\n(.*?)(?=\n## |\Z)", body, re.DOTALL)
    if m:
        summary = m.group(1).strip()[:200]

    # 收集图片占位符
    assets = [{"placeholder": m.group(0), "filename": m.group(1).strip()}
              for m in ASSET_RE.finditer(body)]

    return {"slug": slug, "title": title, "tags": tags, "summary": summary,
            "body_md": body, "assets": assets}


def md_to_html(body_md: str, slug: str, asset_map: dict, unit_slugs: set) -> str:
    """把单元正文 Markdown 转 HTML 片段。

    asset_map: {filename: asset_url} 占位符 -> 加密图片 URL
    unit_slugs: 所有单元 slug 集合,用于 [[slug]] 链接渲染
    """
    # 1. 替换图片占位符 -> <img data-asset>
    def repl_asset(m):
        fn = m.group(1).strip()
        url = asset_map.get(fn)
        if url:
            return f'<img data-asset="{esc(fn)}" data-src="{esc(url)}" loading="lazy" alt="{esc(fn)}">'
        return f'<p>_[图片缺失: {esc(fn)}]_</p>'
    text = ASSET_RE.sub(repl_asset, body_md)

    # 2. 替换 [[slug]] 链接 -> <a data-unit>
    def repl_link(m):
        target = m.group(1)
        label = m.group(2).strip() if m.group(2) else target
        if target in unit_slugs:
            return f'<a class="unit-link" data-unit="{esc(target)}" href="#">{esc(label)}</a>'
        return f'<span class="broken-link">{esc(label)}</span>'
    text = LINK_RE.sub(repl_link, text)

    # 3. Markdown -> HTML(标题/代码块/粗体/行内code/段落)
    lines = text.split("\n")
    html: list[str] = []
    in_code = False
    code_buf: list[str] = []

    def inline(t: str) -> str:
        t = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", t)
        t = re.sub(r"`([^`]+)`", r"<code>\1</code>", t)
        return t

    i = 0
    while i < len(lines):
        line = lines[i]
        if line.strip().startswith("```"):
            if in_code:
                html.append(f'<pre><code>{esc(chr(10).join(code_buf))}</code></pre>')
                code_buf = []
                in_code = False
            else:
                in_code = True
            i += 1
            continue
        if in_code:
            code_buf.append(line)
            i += 1
            continue
        if line.startswith("## "):
            html.append(f"<h3>{esc(line[3:].strip())}</h3>")
            i += 1
            continue
        if line.startswith("### "):
            html.append(f"<h4>{esc(line[4:].strip())}</h4>")
            i += 1
            continue
        if line.startswith("- "):
            # 简单列表(连续的 - 行)
            items = []
            while i < len(lines) and lines[i].startswith("- "):
                item_text = lines[i][2:].strip()
                # 已含 HTML 标签(img/a)的行不 esc,只 inline 处理粗体/code
                if "<img" in item_text or "<a " in item_text or "<p>" in item_text:
                    items.append(f"<li>{item_text}</li>")
                else:
                    items.append(f"<li>{inline(esc(item_text))}</li>")
                i += 1
            html.append(f"<ul>{''.join(items)}</ul>")
            continue
        if line.startswith("> "):
            bq = []
            while i < len(lines) and lines[i].startswith("> "):
                bq.append(inline(esc(lines[i][2:].strip())))
                i += 1
            html.append(f"<blockquote>{'<br>'.join(bq)}</blockquote>")
            continue
        if line.strip().startswith("|") and i + 1 < len(lines) and re.match(r"^\|[-:\s|]+\|$", lines[i+1].strip()):
            header = [c.strip() for c in lines[i].strip().strip("|").split("|")]
            i += 2
            rows = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append([c.strip() for c in lines[i].strip().strip("|").split("|")])
                i += 1
            th = "".join(f"<th>{esc(h)}</th>" for h in header)
            trs = "".join("<tr>" + "".join(f"<td>{esc(c)}</td>" for c in r) + "</tr>" for r in rows)
            html.append(f"<table><thead><tr>{th}</tr></thead><tbody>{trs}</tbody></table>")
            continue
        if not line.strip():
            i += 1
            continue
        # 普通段落(含已替换的 img/a 标签,不 esc)
        if "<img" in line or "<a " in line or "<p>" in line:
            html.append(line)
        else:
            html.append(f"<p>{inline(esc(line))}</p>")
        i += 1
    if in_code and code_buf:
        html.append(f'<pre><code>{esc(chr(10).join(code_buf))}</code></pre>')
    return "\n".join(html).strip()


def find_asset_file(filename: str, backup_dir: Path) -> Path | None:
    """在备份目录的 *_assets/ 子目录里找图片文件。"""
    for assets_root in (backup_dir / "conversations").rglob("*_assets"):
        p = assets_root / filename
        if p.exists():
            return p
    return None


# ============ 对话原档解析 ============

def parse_conversation(md_path: Path) -> dict:
    """解析备份的对话 Markdown,返回元信息 + 分段列表。

    返回: {id,title,create_time,update_time,msg_count,img_count,turns}
      turns = [{role, label, ts, body_md}]  role='user'|'assistant'
    """
    md = md_path.read_text(encoding="utf-8")
    lines = md.split("\n")

    title = md_path.stem
    conv_id = md_path.stem
    create_time = ""
    update_time = ""
    msg_count = 0
    img_count = 0

    # 解析元信息(标题后的 **字段**: 值)
    for line in lines[:20]:
        line_s = line.strip()
        if line_s.startswith("# "):
            title = line_s[2:].strip()
        m = re.match(r"\*\*对话ID\*\*:\s*`?([^`]+)`?", line_s)
        if m:
            conv_id = m.group(1).strip()
        m = re.match(r"\*\*创建\*\*:\s*(.+)", line_s)
        if m:
            create_time = m.group(1).strip()
        m = re.match(r"\*\*更新\*\*:\s*(.+)", line_s)
        if m:
            update_time = m.group(1).strip()
        m = re.match(r"\*\*消息数\*\*:\s*(\d+)", line_s)
        if m:
            msg_count = int(m.group(1))
        m = re.match(r"\*\*图片数\*\*:\s*(\d+)", line_s)
        if m:
            img_count = int(m.group(1))

    # 按对话轮次分割: ## 👤 / ## 🤖 / ## 🔧
    turns: list[dict] = []
    current = None
    body_buf: list[str] = []

    def flush():
        nonlocal current, body_buf
        if current is not None:
            current["body_md"] = "\n".join(body_buf).strip()
            turns.append(current)
        body_buf = []

    for line in lines:
        m = re.match(r"^## (👤|🤖|🔧)\s+(.+?)(?:\s*<sub>(.+?)</sub>)?\s*$", line)
        if m:
            flush()
            emoji = m.group(1)
            label = m.group(2).strip()
            ts = m.group(3).strip() if m.group(3) else ""
            role = {"👤": "user", "🤖": "assistant", "🔧": "tool"}[emoji]
            current = {"role": role, "label": label, "ts": ts}
        elif current is not None:
            body_buf.append(line)
    flush()

    return {
        "id": conv_id, "title": title,
        "create_time": create_time, "update_time": update_time,
        "msg_count": msg_count, "img_count": img_count,
        "turns": turns, "file": str(md_path.relative_to(BACKUP_DIR)).replace("\\", "/"),
    }


def conv_md_to_html(conv: dict, md_path: Path, key: bytes,
                     assets_work_dir: Path, slug_set: set) -> tuple[str, int]:
    """把对话转成 HTML 片段,图片加密外置。

    返回 (html, asset_count)。
    图片用同一套 assets 加密系统(与 wiki 共享去重)。
    """
    asset_count = 0
    html_parts: list[str] = []

    for turn in conv["turns"]:
        role = turn["role"]
        label = esc(turn["label"])
        ts = esc(turn["ts"])
        body = turn["body_md"]

        # 处理图片: ![alt](相对路径) -> <img data-asset>
        def repl_conv_img(m):
            nonlocal asset_count
            raw_path = m.group(1).strip()
            # 相对路径(对话名_assets\file_xxx.png),相对于 md 文件所在目录
            img_path = (md_path.parent / raw_path).resolve()
            if not img_path.exists():
                # 兜底:在备份目录里搜文件名
                fname = Path(raw_path).name
                img_path = find_asset_file(fname, BACKUP_DIR) or img_path
            if not img_path.exists():
                return f'<p>_[图片缺失: {esc(raw_path)}]_</p>'
            asset_id = assets_mod.process_image(Path(img_path), key, assets_work_dir)
            if asset_id:
                asset_count += 1
                fn = Path(raw_path).name
                url = assets_mod.asset_url(asset_id)
                return f'<img data-asset="{esc(fn)}" data-src="{esc(url)}" loading="lazy" alt="{esc(fn)}">'
            return f'<p>_[图片加密失败: {esc(raw_path)}]_</p>'

        body = CONV_IMG_RE.sub(repl_conv_img, body)

        # Markdown -> HTML(复用简化逻辑)
        lines = body.split("\n")
        body_html: list[str] = []
        in_code = False
        code_buf: list[str] = []

        def inline(t: str) -> str:
            t = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", t)
            t = re.sub(r"`([^`]+)`", r"<code>\1</code>", t)
            t = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r'<a href="\2" target="_blank" rel="noopener">\1</a>', t)
            return t

        i = 0
        while i < len(lines):
            line = lines[i]
            if line.strip().startswith("```"):
                if in_code:
                    body_html.append(f'<pre><code>{esc(chr(10).join(code_buf))}</code></pre>')
                    code_buf = []
                    in_code = False
                else:
                    in_code = True
                i += 1
                continue
            if in_code:
                code_buf.append(line)
                i += 1
                continue
            if line.startswith("### "):
                body_html.append(f"<h4>{esc(line[4:].strip())}</h4>")
                i += 1
                continue
            if line.startswith("- "):
                items = []
                while i < len(lines) and lines[i].startswith("- "):
                    item_text = lines[i][2:].strip()
                    if "<img" in item_text or "<a " in item_text or "<p>" in item_text:
                        items.append(f"<li>{item_text}</li>")
                    else:
                        items.append(f"<li>{inline(esc(item_text))}</li>")
                    i += 1
                body_html.append(f"<ul>{''.join(items)}</ul>")
                continue
            if line.startswith("> "):
                bq = []
                while i < len(lines) and lines[i].startswith("> "):
                    bq.append(inline(esc(lines[i][2:].strip())))
                    i += 1
                body_html.append(f"<blockquote>{'<br>'.join(bq)}</blockquote>")
                continue
            if line.strip().startswith("|") and i + 1 < len(lines) and re.match(r"^\|[-:\s|]+\|$", lines[i+1].strip()):
                header = [c.strip() for c in lines[i].strip().strip("|").split("|")]
                i += 2
                rows = []
                while i < len(lines) and lines[i].strip().startswith("|"):
                    rows.append([c.strip() for c in lines[i].strip().strip("|").split("|")])
                    i += 1
                th = "".join(f"<th>{esc(h)}</th>" for h in header)
                trs = "".join("<tr>" + "".join(f"<td>{esc(c)}</td>" for c in r) + "</tr>" for r in rows)
                body_html.append(f"<table><thead><tr>{th}</tr></thead><tbody>{trs}</tbody></table>")
                continue
            if not line.strip():
                i += 1
                continue
            if "<img" in line or "<a " in line or "<p>" in line:
                body_html.append(line)
            else:
                body_html.append(f"<p>{inline(esc(line))}</p>")
            i += 1
        if in_code and code_buf:
            body_html.append(f'<pre><code>{esc(chr(10).join(code_buf))}</code></pre>')

        role_cls = {"user": "turn-user", "assistant": "turn-ai", "tool": "turn-tool"}[role]
        emoji = {"user": "👤", "assistant": "🤖", "tool": "🔧"}[role]
        ts_html = f'<span class="turn-ts">{ts}</span>' if ts else ""
        body_str = "\n".join(body_html).strip()
        # 用户长输入折叠:超过 600 字符或 15 行时折叠,点击展开
        fold = role == "user" and (len(body_str) > 600 or len(body_html) > 15)
        if fold:
            html_parts.append(
                f'<div class="conv-turn {role_cls} collapsible-user">'
                f'<div class="turn-head"><span class="turn-emoji">{emoji}</span>'
                f'<span class="turn-label">{label}</span>{ts_html}'
                f'<button class="fold-btn" onclick="this.closest(\'.conv-turn\').classList.toggle(\'expanded\')">展开/收起</button></div>'
                f'<div class="turn-body">{body_str}</div></div>'
            )
        else:
            html_parts.append(
                f'<div class="conv-turn {role_cls}">'
                f'<div class="turn-head"><span class="turn-emoji">{emoji}</span>'
                f'<span class="turn-label">{label}</span>{ts_html}</div>'
                f'<div class="turn-body">{body_str}</div></div>'
            )

    return "\n".join(html_parts), asset_count


# ============ 加密发布 ============

def get_password() -> str:
    pw = os.environ.get("CHATGPT_PUBLISH_PW") or ""
    if "--password" in sys.argv:
        idx = sys.argv.index("--password")
        if idx + 1 < len(sys.argv):
            pw = sys.argv[idx + 1]
    if pw:
        return pw
    import getpass
    while True:
        pw = getpass.getpass("设置查看密码: ")
        if not pw:
            print("密码不能为空")
            continue
        pw2 = getpass.getpass("确认密码: ")
        if pw == pw2:
            return pw
        print("两次输入不一致,重试")


def git_push(work_dir: Path, repo_url: str, commit_msg: str) -> bool:
    """在 work_dir 初始化/更新 git 并推送到 repo_url。返回是否成功。"""
    gi = work_dir / ".gitignore"
    if not gi.exists():
        gi.write_text(".DS_Store\n*.log\n", encoding="utf-8")
    git = lambda *a: subprocess.run(["git", *a], cwd=str(work_dir), capture_output=True, text=True)
    if not (work_dir / ".git").exists():
        git("init")
        git("checkout", "-b", "main")
        git("remote", "add", "origin", repo_url)
    else:
        r = git("remote", "get-url", "origin")
        if r.returncode != 0:
            git("remote", "add", "origin", repo_url)
        else:
            git("remote", "set-url", "origin", repo_url)
    git("add", "-A")
    git("commit", "-m", commit_msg)
    r = git("push", "-u", "origin", "main")
    if r.returncode == 0:
        return True
    log(f"  ⚠️ 推送失败: {r.stderr.strip()}")
    return False


def build_and_publish(password: str, dry_run: bool) -> None:
    wiki_dir = BACKUP_DIR / "wiki"
    units_dir = wiki_dir / "units"
    convs_dir = BACKUP_DIR / "conversations"

    unit_files = sorted(units_dir.glob("*.md")) if units_dir.exists() else []
    conv_files = sorted(convs_dir.rglob("*.md")) if convs_dir.exists() else []

    if not unit_files and not conv_files:
        log(f"❌ 找不到 wiki 单元({units_dir})或对话({convs_dir})")
        sys.exit(1)
    if not unit_files:
        log(f"⚠️  无 wiki 单元(跳过知识图录部分)")
    if not conv_files:
        log(f"⚠️  无对话原档(跳过对话部分)")

    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    (ASSETS_DIR / "img").mkdir(exist_ok=True)

    # salt 持久化:复用已有 salt 保证图片不用重新加密(内容寻址去重的前提)。
    # salt 本身不保密(防彩虹表预计算),持久化的随机 salt 同样安全。
    # 存到 ASSETS_DIR/.salt 并推送到 assets 仓库,换机器 clone 后也能复用。
    # ⚠️ 改密码 = key 变 = 所有图片需重新加密:删除 .salt 和 img/ 后重新发布。
    salt_path = ASSETS_DIR / ".salt"
    if salt_path.exists():
        salt = salt_path.read_bytes()
    else:
        salt = secrets.token_bytes(16)
        salt_path.write_bytes(salt)
        # 全新 salt:清空旧加密图片(避免旧 key 的 .enc 残留)
        img_dir = ASSETS_DIR / "img"
        if img_dir.exists():
            for f in img_dir.glob("*.enc"):
                f.unlink()
    key = derive_key(password, salt)

    SITE_DIR.mkdir(parents=True, exist_ok=True)
    (SITE_DIR / "data").mkdir(exist_ok=True)
    (SITE_DIR / "data" / "conv").mkdir(exist_ok=True)
    # 始终拷贝最新查看器(每次发布都同步 index.html)
    viewer = SCRIPT_DIR / "site" / "index.html"
    if viewer.exists():
        (SITE_DIR / "index.html").write_bytes(viewer.read_bytes())

    unit_slugs = {f.stem for f in unit_files}
    manifest_units = []
    manifest_convs = []
    asset_count = 0

    # ---- 知识图录(wiki 单元) ----
    for i, uf in enumerate(unit_files, 1):
        unit = parse_unit(uf)
        # 处理图片:加密外置
        asset_map = {}
        for a in unit["assets"]:
            fn = a["filename"]
            img_path = find_asset_file(fn, BACKUP_DIR)
            if img_path is None:
                log(f"  [{i}/{len(unit_files)}] ⚠️ 图片缺失: {fn} ({unit['slug']})")
                continue
            asset_id = assets_mod.process_image(img_path, key, ASSETS_DIR)
            if asset_id:
                asset_map[fn] = assets_mod.asset_url(asset_id)
                asset_count += 1
        # 渲染 HTML
        html = md_to_html(unit["body_md"], unit["slug"], asset_map, unit_slugs)
        # 加密文字
        enc = encrypt_bytes(html.encode("utf-8"), key)
        (SITE_DIR / "data" / f"{unit['slug']}.enc").write_bytes(enc)
        manifest_units.append({
            "slug": unit["slug"], "title": unit["title"],
            "tags": unit["tags"], "summary": unit["summary"],
            "enc": f"data/{unit['slug']}.enc",
        })
        if i % 10 == 0 or i == len(unit_files):
            log(f"  已处理 {i}/{len(unit_files)} 知识单元")

    # ---- 对话原档 ----
    for i, cf in enumerate(conv_files, 1):
        conv = parse_conversation(cf)
        if not conv["turns"]:
            continue
        html, a_cnt = conv_md_to_html(conv, cf, key, ASSETS_DIR, unit_slugs)
        asset_count += a_cnt
        enc = encrypt_bytes(html.encode("utf-8"), key)
        (SITE_DIR / "data" / "conv" / f"{conv['id']}.enc").write_bytes(enc)
        # 摘要:取第一轮用户消息前80字
        first_user = next((t for t in conv["turns"] if t["role"] == "user"), None)
        summary = (first_user["body_md"][:80].replace("\n", " ").strip() + "…") if first_user else ""
        manifest_convs.append({
            "id": conv["id"], "title": conv["title"],
            "create_time": conv["create_time"], "update_time": conv["update_time"],
            "msg_count": conv["msg_count"], "img_count": conv["img_count"],
            "summary": summary,
            "enc": f"data/conv/{conv['id']}.enc",
        })
        if i % 10 == 0 or i == len(conv_files):
            log(f"  已处理 {i}/{len(conv_files)} 对话")

    # 加密 manifest(含 units + convs)
    manifest = json.dumps({
        "units": manifest_units, "convs": manifest_convs,
        "count": len(manifest_units), "conv_count": len(manifest_convs),
    }, ensure_ascii=False)
    (SITE_DIR / "manifest.enc").write_bytes(encrypt_bytes(manifest.encode("utf-8"), key))
    # cfg.js(salt + iterations + assets raw base,非敏感)
    salt_b64 = base64.b64encode(salt).decode()
    cfg = (f'window.CFG = {{ SALT_B64: "{salt_b64}", ITERATIONS: {ITERATIONS}, '
           f'ASSETS_RAW: "{ASSETS_RAW_BASE}" }};')
    (SITE_DIR / "cfg.js").write_text(cfg, encoding="utf-8")

    log(f"✅ 加密完成: {len(manifest_units)} 知识单元, {len(manifest_convs)} 对话, {asset_count} 图片")
    log(f"   Pages 站点: {SITE_DIR}")
    log(f"   Assets 工作目录: {ASSETS_DIR}")
    log(f"   salt: {salt_b64}")

    if dry_run:
        log("\n⏭️  dry-run,跳过推送。本地预览: cd SITE_DIR && python -m http.server 8000")
        return

    # 推送 Assets 仓库
    log("\n📦 推送 Assets 仓库...")
    ts = __import__("datetime").datetime.now()
    ok1 = git_push(ASSETS_DIR, ASSETS_REPO, f"chore: 加密图片资产 {ts:%Y-%m-%d %H:%M}")
    log("  ✅ Assets 已推送" if ok1 else "  ❌ Assets 推送失败")

    # 推送 Pages 仓库
    log("📦 推送 Pages 仓库...")
    ok2 = git_push(SITE_DIR, PAGES_REPO, f"chore: 加密 wiki 更新 {ts:%Y-%m-%d %H:%M}")
    log("  ✅ Pages 已推送" if ok2 else "  ❌ Pages 推送失败")

    if ok1 and ok2:
        log("\n🎉 全部推送成功! 等 raw.githubusercontent.com 传播(约1-2分钟)即可访问。")


def main():
    global SITE_DIR, ASSETS_DIR, PAGES_REPO, ASSETS_REPO
    args = sys.argv[1:]
    dry_run = "--dry-run" in args
    if "--site-dir" in args:
        SITE_DIR = Path(args[args.index("--site-dir") + 1])
    if "--assets-dir" in args:
        ASSETS_DIR = Path(args[args.index("--assets-dir") + 1])
    if "--repo" in args:
        PAGES_REPO = args[args.index("--repo") + 1]
    if "--assets-repo" in args:
        ASSETS_REPO = args[args.index("--assets-repo") + 1]

    log("=" * 50)
    log("ChatGPT 备份加密发布(wiki 模式)")
    log(f"备份源: {BACKUP_DIR}")
    log(f"Pages:  {SITE_DIR} -> {PAGES_REPO}")
    log(f"Assets: {ASSETS_DIR} -> {ASSETS_REPO}")
    log("=" * 50)

    password = get_password()
    build_and_publish(password, dry_run)


if __name__ == "__main__":
    main()
