"""
kimi_export.py - 定期自动导出 Kimi (www.kimi.com) 网页版聊天记录到本地 markdown。

为什么这样写
------------
Kimi 没有官方批量导出。网页版的内部 API (www.kimi.com/api/...) 被逆向过
(old-dream321/revKimi)，端点为 /api/chat/list 和 /api/chat/{id}/segment/scroll。
Kimi 的 Bearer JWT token 主要靠 token 本身认证（不像 DeepSeek 绑 cookie），
但本脚本仍用 Playwright 持久化 profile：你登录一次，之后脚本复用登录态自动
抓 token + 拉对话。token 过期了才需要你重登（JWT exp 约 30 天）。

输出
----
D:/ChatGPT备份/conversations/kimi/YYYY-MM/{slug}.md
  - 按月份分桶（对齐现有 ChatGPT/DeepSeek 导出约定）
  - 每对话一个 md，头部元信息 + ## 👤 我 / ## 🤖 Kimi 消息体
  - 富内容用 <details> 折叠：💭思考与搜索 (k1) / 🔍搜索结果 (search_plus) / 📦产物 (artifact)
  - 导出时即脱敏（电话/邮箱/API key/身份证），不依赖下游

增量
----
.kimi_state.json 记录已拉过的 conversation id + max updated_at。
默认只拉新增/更新的对话；--full 全量重拉。

用法
----
  # 首次：会弹出浏览器，你在里面登录 Kimi，登录后脚本自动检测继续
  .venv/Scripts/python.exe kimi_export.py

  # 之后：headless 自动跑（已登录态）
  .venv/Scripts/python.exe kimi_export.py --headless

  # 测试：只拉 5 条
  .venv/Scripts/python.exe kimi_export.py --limit 5

  # 全量重拉（忽略增量状态）
  .venv/Scripts/python.exe kimi_export.py --full

依赖：.venv 里的 playwright；浏览器用已装的 ms-playwright/chromium-1228
"""

from __future__ import annotations
import argparse
import json
import re
import sys
import time
import uuid as uuidlib
from datetime import datetime
from pathlib import Path

from playwright.sync_api import sync_playwright

# ---------- 路径 ----------
BASE = Path(__file__).resolve().parent
PROFILE_DIR = BASE / '.pw_profile_kimi'        # 持久化 chromium user data dir (与 intercept 脚本共用)
CONVERSATIONS_ROOT = Path(r'D:/ChatGPT备份/conversations/kimi')
STATE_FILE = CONVERSATIONS_ROOT / '.kimi_state.json'
INDEX_FILE = CONVERSATIONS_ROOT / 'index.json'
KIMI_URL = 'https://www.kimi.com/'

# Kimi 时间戳已是 ISO8601 +08:00，无需时区转换。只做格式美化。

# ---------- 脱敏 ----------
REDACT_PATTERNS = [
    # 中国手机号 1[3-9]xxxxxxxxx
    (re.compile(r'\b1[3-9]\d{9}\b'), '[REDACTED-PHONE]'),
    # 国际号码 +country... (至少 7 位)
    (re.compile(r'\+\d{7,15}'), '[REDACTED-PHONE]'),
    # 邮箱
    (re.compile(r'[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}'), '[REDACTED-EMAIL]'),
    # 身份证 18 位
    (re.compile(r'\b\d{17}[\dXx]\b'), '[REDACTED-ID]'),
    # OpenAI/常见 API key
    (re.compile(r'sk-[a-zA-Z0-9]{20,}'), '[REDACTED-KEY]'),
    # Moonshot API key (cp_xxx 或类似)
    (re.compile(r'\b(?:moonshot|kimi)[-_]?api[_-]?key["\']?\s*[:=]\s*["\']?[a-zA-Z0-9]{16,}', re.IGNORECASE), '[REDACTED-KEY]'),
    # Bearer token (防止对话里贴了自己的 token)
    (re.compile(r'(Bearer\s+)[a-zA-Z0-9._-]{16,}', re.IGNORECASE), r'\1[REDACTED-TOKEN]'),
    # 通用 api_key=xxx / apikey: xxx (至少 16 位)
    (re.compile(r'(api[_-]?key["\']?\s*[:=]\s*["\']?)[a-zA-Z0-9]{16,}', re.IGNORECASE), r'\1[REDACTED-KEY]'),
]


def sanitize(text: str) -> str:
    if not text:
        return text
    for pat, rep in REDACT_PATTERNS:
        text = pat.sub(rep, text)
    return text


def safe_slug(title: str, cid: str) -> str:
    """文件名安全 + 可读 + 唯一（加 id 短后缀防重名）。"""
    s = re.sub(r'[\\/:*?"<>|\n\r\t]', '_', title or '').strip().strip('.')
    s = s[:60] if s else 'untitled'
    suffix = (cid or uuidlib.uuid4().hex)[:8]
    return f'{s}_{suffix}'


def fmt_iso(iso_str) -> str:
    """Kimi ISO8601+08:00 -> 'YYYY-MM-DD HH:MM'。失败返回原值。"""
    if not iso_str:
        return ''
    try:
        # '2025-11-09T00:59:27.449722+08:00'
        return datetime.fromisoformat(iso_str).strftime('%Y-%m-%d %H:%M')
    except Exception:
        return str(iso_str)[:16]


def month_bucket(iso_str) -> str:
    try:
        return datetime.fromisoformat(iso_str).strftime('%Y-%m')
    except Exception:
        return 'unknown'


# ---------- token 捕获 ----------
def capture_auth(context, page, timeout_s=40):
    """通过请求拦截抓 Kimi 内部 API 的 Authorization + x-msh-device-id + x-traffic-id。
    只在页面已离开登录页时才认 token，避免抓到登录页残留的无效 token。
    Kimi 的所有业务 API 都带这三个 header，从任一 /api/ 请求拦截即可。"""
    captured = {'token': None, 'device_id': '', 'traffic_id': ''}

    def on_request(req):
        if captured['token']:
            return
        if '/api/' not in req.url:
            return
        url = page.url or ''
        # 登录页特征 (kimi 用 passport.kimi.com 或 kimi.com/login)
        if '/login' in url or 'passport' in url:
            return
        h = req.headers
        auth = h.get('authorization') or ''
        if auth.startswith('Bearer ') and len(auth) > 60:
            captured['token'] = auth
            captured['device_id'] = h.get('x-msh-device-id', '') or ''
            captured['traffic_id'] = h.get('x-traffic-id', '') or ''

    page.on('request', on_request)
    page.goto(KIMI_URL, wait_until='domcontentloaded', timeout=30000)
    deadline = time.time() + timeout_s
    while time.time() < deadline and not captured['token']:
        # 被踢到登录页就提前退出 (profile 未登录)
        if 'login' in (page.url or '') or 'passport' in (page.url or ''):
            break
        try:
            page.wait_for_timeout(500)
        except Exception:
            break
    try:
        page.remove_listener('request', on_request)
    except Exception:
        pass
    return captured if captured['token'] else None


# ---------- API 拉取 ----------
# 关键：用 page.evaluate 在浏览器上下文里调 fetch (和 deepseek history_messages 同策略)。
# 浏览器原生 fetch 自动带 cookie + origin，再显式塞 Authorization + x-msh-* header。
# Kimi auth 主要靠 Bearer token，但用浏览器 fetch 双保险，绝不会因 cookie 缺失而 401。

def api_fetch(page, auth, path, body):
    """在浏览器上下文调 Kimi API。auth = {token, device_id, traffic_id}。
    返回 (status, json_or_None, text_preview)。"""
    js = '''async ([path, bodyJson, tok, dev, traf]) => {
        const r = await fetch(path, {
            method: 'POST',
            credentials: 'include',
            headers: {
                'content-type': 'application/json',
                'authorization': tok,
                'x-msh-platform': 'web',
                'x-msh-device-id': dev,
                'x-traffic-id': traf,
            },
            body: JSON.stringify(bodyJson),
        });
        const text = await r.text();
        let j = null; try { j = JSON.parse(text); } catch(e) {}
        return {status: r.status, text: text.slice(0, 300), json: j};
    }'''
    try:
        return page.evaluate(js, [path, body, auth['token'], auth['device_id'], auth['traffic_id']])
    except Exception as e:
        return {'status': 0, 'text': f'evaluate err: {e}', 'json': None}


def fetch_conversations(page, auth, limit=None):
    """拉会话列表，offset 翻页。
    Kimi /api/chat/list 用 {kimiplus_id, offset, size}，无 has_more，
    返回 {items:[...]}。size 上限未知，实测 size=1000 一次返回 404 条全部。
    保险起见分页 size=200 翻页。"""
    convs = []
    page_size = 200
    offset = 0
    max_pages = 50  # 安全上限 (200*50=10000)
    for _ in range(max_pages):
        r = api_fetch(page, auth, '/api/chat/list',
                      {'kimiplus_id': '', 'offset': offset, 'size': page_size})
        if r.get('status') != 200:
            raise RuntimeError(f'chat/list HTTP {r.get("status")}: {r.get("text","")[:200]}')
        j = r.get('json') or {}
        items = j.get('items') or []
        if not items:
            break
        convs.extend(items)
        if limit and len(convs) >= limit:
            convs = convs[:limit]
            break
        if len(items) < page_size:
            break  # 最后一页
        offset += page_size
        time.sleep(0.3)
    return convs


def fetch_segments(page, auth, conv_id, last=1000):
    """拉单个会话的 segment 列表 (= 消息列表)。
    Kimi /api/chat/{id}/segment/scroll 用 {last:N}，last 是数量上限非游标，
    返回 {items:[...segments], total:N}。last=1000 一次拉全 (实测对话段数远小于此)。
    若 total > last，则需分页，但 Kimi 无 cursor 参数 -- 此时只能加大 last 重试。"""
    r = api_fetch(page, auth, f'/api/chat/{conv_id}/segment/scroll', {'last': last})
    if r.get('status') != 200:
        raise RuntimeError(f'segment/scroll HTTP {r.get("status")}: {r.get("text","")[:200]}')
    j = r.get('json') or {}
    items = j.get('items') or []
    total = j.get('total') or len(items)
    # 极端情况：对话超长 (>1000 段)，按需重试更大 last
    if total > len(items) and last < 5000:
        return fetch_segments(page, auth, conv_id, last=max(last * 2, total + 50))
    return items


# ---------- segment 渲染 ----------
def extract_search_plus_links(search_plus):
    """从 search_plus 事件流里提取 get_res / ent 类型的搜索结果链接。
    search_plus = [{type, msg:{...}}]。get_res 是实际抓取的网页, ent 是搜索结果条目。"""
    links = []
    seen = set()
    for e in search_plus or []:
        msg = e.get('msg') or {}
        etype = e.get('type') or msg.get('type')
        if etype in ('get_res', 'ent'):
            url = msg.get('url') or msg.get('link') or ''
            title = msg.get('title') or msg.get('site_name') or ''
            snippet = msg.get('snippet') or msg.get('desc') or ''
            if url and url not in seen:
                seen.add(url)
                links.append({'title': title, 'url': url, 'snippet': snippet,
                              'site_name': msg.get('site_name', ''),
                              'date': msg.get('date', '')})
    return links


ARTIFACT_TAG_RE = re.compile(r'<ARTIFACT[^>]*>.*?</ARTIFACT>', re.DOTALL | re.IGNORECASE)


def strip_artifact_tags(content: str) -> str:
    """Kimi 把 artifact 内联成 <ARTIFACT type=...>...</ARTIFACT> 塞进 content。
    若同时有结构化 artifact section，则从 content 里删掉内联标签避免重复。"""
    return ARTIFACT_TAG_RE.sub('[ARTIFACT 见下方产物块]', content)


def render_segment(seg, has_artifacts=False):
    """把一个 segment 渲染成已脱敏的 markdown 行列表。
    返回 (role, ts_str, model, body_lines)。所有输出行均已完成脱敏。"""
    role = seg.get('role', '')
    content = seg.get('content', '') or ''
    created = seg.get('created_at', '')
    model = seg.get('model') or (seg.get('info') or {}).get('model') or ''
    ts_str = fmt_iso(created)

    # content 是纯文本完整渲染。若有结构化 artifact, 去掉内联 <ARTIFACT> 标签避免重复。
    body = []
    if content:
        c = strip_artifact_tags(content) if has_artifacts else content
        body.append(sanitize(c))

    # 从 contents.zones 提取富内容 (搜索/思考/产物)
    contents = seg.get('contents') or {}
    zones = contents.get('zones') or []
    # k1 可能出现多次: 一次带 search_results (研究), 一次带 text (思考过程)
    k1_blocks = []
    search_plus_links = []
    artifacts = []
    for z in zones:
        for sec in z.get('sections') or []:
            view = sec.get('view')
            if view == 'k1':
                k1 = sec.get('k1') or {}
                if k1:
                    k1_blocks.append(k1)
            elif view == 'search_plus':
                search_plus_links.extend(
                    extract_search_plus_links(sec.get('search_plus')))
            elif view == 'artifact':
                art = sec.get('artifact') or {}
                if art.get('type') and art.get('content'):
                    artifacts.append(art)

    # k1: 思考 + 研究结果 (k1.5-thinking 模型)
    # 合并多个 k1 block: research (search_targets/search_results) + thinking (text)
    if k1_blocks:
        summary = sanitize(k1_blocks[0].get('summary', '') or '')
        targets = []
        results = []
        thinking_text = ''
        for k1 in k1_blocks:
            t = k1.get('search_targets') or []
            if t:
                targets.extend(t)
            r = k1.get('search_results') or []
            if r:
                results.extend(r)
            if k1.get('text'):
                thinking_text = k1['text']
        body.append('')
        body.append('<details><summary>💭 思考与研究' +
                    (f'（{summary}）' if summary else '') + '</summary>')
        body.append('')
        if thinking_text:
            body.append('**思考过程:**')
            body.append('')
            body.append(sanitize(thinking_text))
            body.append('')
        if targets:
            body.append('**搜索词:**')
            body.append('')
            for t in targets:
                body.append(f'- {sanitize(t)}')
            body.append('')
        if results:
            body.append('**参考网页:**')
            body.append('')
            for r in results:
                title = sanitize(r.get('title', '') or r.get('site_name', '') or '')
                url = r.get('url', '')  # URL 不脱敏 (含路径, 脱敏会破坏链接)
                snip = sanitize(r.get('snippet', '') or '')[:200]
                site = sanitize(r.get('site_name', '') or '')
                if url:
                    body.append(f'- [{title}]({url})' +
                                (f' - {site}' if site and site != title else ''))
                    if snip:
                        body.append(f'  > {snip}')
                else:
                    body.append(f'- {title}')
            body.append('')
        body.append('</details>')
        body.append('')

    # search_plus 链接 (旧版搜索, 非 k1)
    if search_plus_links and not k1_blocks:
        body.append('')
        body.append('<details><summary>🔍 搜索结果</summary>')
        body.append('')
        for lk in search_plus_links:
            title = sanitize(lk['title'] or lk.get('site_name', '') or lk['url'])
            url = lk['url']
            site = sanitize(lk.get('site_name', '') or '')
            snip = sanitize(lk.get('snippet', '') or '')[:200]
            body.append(f'- [{title}]({url})' +
                        (f' - {site}' if site and site != title else ''))
            if snip:
                body.append(f'  > {snip}')
        body.append('')
        body.append('</details>')
        body.append('')

    # artifacts (PPT/代码块等) - content 可能含敏感数据, 必须脱敏
    for art in artifacts:
        atype = art.get('type', 'artifact')
        acontent = sanitize(art.get('content', '') or '')
        body.append('')
        body.append(f'<details><summary>📦 产物 ({atype})</summary>')
        body.append('')
        body.append('```' + ('json' if 'json' in atype else ''))
        body.append(acontent)
        body.append('```')
        body.append('')
        body.append('</details>')
        body.append('')

    return role, ts_str, model, body


def write_conversation_md(conv, segments):
    """写一个对话到 markdown 文件，返回路径。"""
    cid = conv.get('id', '')
    title = conv.get('name', 'untitled') or 'untitled'
    created = conv.get('created_at', '') or conv.get('updated_at', '')
    updated = conv.get('updated_at', '') or created
    slug = safe_slug(title, cid)

    out_dir = CONVERSATIONS_ROOT / month_bucket(created)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f'{slug}.md'

    lines = [
        f'# {sanitize(title)}',
        '',
        f'**对话ID**: `{cid}`  ',
        f'**来源**: Kimi  ',
        f'**创建**: {fmt_iso(created)}  ',
        f'**更新**: {fmt_iso(updated)}  ',
        f'**消息数**: {len(segments)}' +
        (f'  ·  **置顶**' if conv.get('is_pinned_chat') else ''),
        '',
        '---',
        '',
    ]

    # 先扫一遍 segments, 预判哪些有结构化 artifact (用于剥离 content 内联标签)
    seg_has_art = []
    for seg in segments:
        contents = seg.get('contents') or {}
        has_art = any(sec.get('view') == 'artifact' and (sec.get('artifact') or {}).get('content')
                      for z in (contents.get('zones') or [])
                      for sec in (z.get('sections') or []))
        seg_has_art.append(has_art)

    for seg, has_art in zip(segments, seg_has_art):
        role, ts_str, model, body = render_segment(seg, has_art)
        if role == 'user':
            lines.append(f'## 👤 我 <sub>{ts_str}</sub>')
            lines.append('')
            lines.extend(body)  # body 内每行已在 render_segment 脱敏
            lines.append('')
        else:
            model_label = model or 'Kimi'
            lines.append(f'## 🤖 Kimi ({model_label}) <sub>{ts_str}</sub>')
            lines.append('')
            lines.extend(body)
            lines.append('')

    out_path.write_text('\n'.join(lines), encoding='utf-8')
    return out_path


# ---------- state / index ----------
def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding='utf-8'))
    return {'pulled_conv_ids': [], 'max_updated_at': ''}


def save_state(state):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding='utf-8')


def load_index():
    if INDEX_FILE.exists():
        return json.loads(INDEX_FILE.read_text(encoding='utf-8'))
    return {}


def save_index(idx):
    INDEX_FILE.parent.mkdir(parents=True, exist_ok=True)
    INDEX_FILE.write_text(json.dumps(idx, ensure_ascii=False, indent=2), encoding='utf-8')


# ---------- 主流程 ----------
def main():
    ap = argparse.ArgumentParser(description='Kimi 聊天记录自动导出')
    ap.add_argument('--headless', action='store_true', help='无头模式（已登录后用）')
    ap.add_argument('--full', action='store_true', help='全量重拉，忽略增量状态')
    ap.add_argument('--limit', type=int, default=None, help='只拉前 N 条会话（测试用）')
    ap.add_argument('--days', type=int, default=None,
                   help='只拉最近 N 天内更新的会话（按 updated_at 过滤，避免拉全量历史）')
    ap.add_argument('--profile', default=str(PROFILE_DIR), help='Playwright profile 目录')
    a = ap.parse_args()

    Path(a.profile).mkdir(parents=True, exist_ok=True)
    CONVERSATIONS_ROOT.mkdir(parents=True, exist_ok=True)

    print(f'[1/4] 启动浏览器 (profile: {a.profile})')
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            user_data_dir=a.profile,
            headless=a.headless,
            viewport={'width': 1280, 'height': 800},
            args=['--disable-blink-features=AutomationControlled'],
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        print('[2/4] 检查登录态 + 抓取 Bearer token...')
        auth = capture_auth(ctx, page, timeout_s=40)

        # 校验 token: 调一次 chat/list size=1
        if auth:
            print(f'   候选 token: {auth["token"][:20]}...{auth["token"][-6:]}，校验中...')
            try:
                probe = api_fetch(page, auth, '/api/chat/list',
                                  {'kimiplus_id': '', 'offset': 0, 'size': 1})
                j = probe.get('json') or {}
                if probe.get('status') != 200 or not isinstance(j.get('items'), list):
                    print(f'   ⚠️ token 无效 (status={probe.get("status")})，转为登录流程')
                    auth = None
                else:
                    print('   ✅ token 有效')
            except Exception as e:
                print(f'   ⚠️ token 校验失败: {e}，转为登录流程')
                auth = None

        if not auth:
            if a.headless:
                print('\n❌ 无有效 token 且为 headless 模式。请先跑一次（不带 --headless）完成登录。')
                ctx.close()
                sys.exit(1)
            print('\n⏳ 请在刚弹出的浏览器窗口里登录 Kimi:')
            print('   1. 页面应该已打开 kimi.com')
            print('   2. 完成登录（扫码/账号密码/手机验证都行）')
            print('   3. 登录后看到对话列表，脚本会自动检测并继续')
            print('   (最长等待 5 分钟)')
            deadline = time.time() + 300
            while time.time() < deadline and not auth:
                try:
                    page.goto(KIMI_URL, wait_until='domcontentloaded', timeout=15000)
                    page.wait_for_timeout(3000)  # 等 SPA 加载发 /api/user
                except Exception:
                    pass
                auth = capture_auth(ctx, page, timeout_s=15)
                if not auth:
                    continue
                # 二次校验
                try:
                    probe = api_fetch(page, auth, '/api/chat/list',
                                      {'kimiplus_id': '', 'offset': 0, 'size': 1})
                    j = probe.get('json') or {}
                    if probe.get('status') != 200 or not isinstance(j.get('items'), list):
                        auth = None
                except Exception:
                    auth = None
                if auth:
                    break
                remaining = int((deadline - time.time()) / 60)
                print(f'   ...仍在等待登录 (剩 {remaining} 分钟)')
            if not auth:
                print('❌ 5 分钟内未检测到有效登录，退出。请确认网络/登录后重试。')
                ctx.close()
                sys.exit(1)
            print(f'   ✅ 登录成功，token 有效: {auth["token"][:20]}...{auth["token"][-6:]}')

        print('[3/4] 拉取会话列表...')
        convs = fetch_conversations(page, auth, limit=a.limit)
        print(f'   共 {len(convs)} 个会话')

        state = load_state() if not a.full else {'pulled_conv_ids': [], 'max_updated_at': ''}
        pulled = set(state['pulled_conv_ids'])
        max_ts = state['max_updated_at']  # ISO8601 字符串可直接比较

        # 增量：只处理新会话或 updated_at 变大的
        # 可选 --days: 只拉最近 N 天更新的 (ISO8601 字符串可直接比较)
        from datetime import datetime, timedelta
        cutoff_str = None
        if a.days:
            cutoff_str = (datetime.now() - timedelta(days=a.days)).isoformat()
        to_pull = []
        for c in convs:
            cid = c.get('id')
            upd = c.get('updated_at') or ''
            if a.full or cid not in pulled or (upd and upd > max_ts):
                if cutoff_str is not None and upd and upd < cutoff_str:
                    continue  # 超出 --days 窗口, 跳过
                to_pull.append(c)
        # 按更新时间倒序 (最近优先)
        to_pull.sort(key=lambda c: c.get('updated_at') or '', reverse=True)
        if not a.full:
            print(f'   增量：需拉 {len(to_pull)} 个新/更新会话（已有 {len(pulled)} 个）')
        else:
            print(f'   全量：拉 {len(to_pull)} 个会话')

        print('[4/4] 拉取消息 + 写 md...')
        index = load_index()
        new_max = max_ts
        ok, fail = 0, 0
        for i, c in enumerate(to_pull, 1):
            cid = c.get('id')
            try:
                segs = fetch_segments(page, auth, cid)
                out = write_conversation_md(c, segs)
                pulled.add(cid)
                upd = c.get('updated_at') or ''
                if upd and upd > new_max:
                    new_max = upd
                index[cid] = {
                    'title': sanitize(c.get('name', '')),
                    'source': 'kimi',
                    'updated_at': upd,
                    'updated_at_fmt': fmt_iso(upd),
                    'msg_count': len(segs),
                    'file': str(out.relative_to(CONVERSATIONS_ROOT)).replace('\\', '/'),
                }
                ok += 1
                if i % 5 == 0 or i == len(to_pull):
                    print(f'   [{i}/{len(to_pull)}] {sanitize(c.get("name",""))[:40]}  ({len(segs)} 条消息)')
                    save_state({'pulled_conv_ids': sorted(pulled), 'max_updated_at': new_max})
                    save_index(index)
                time.sleep(0.3)
            except Exception as e:
                fail += 1
                print(f'   ❌ [{i}/{len(to_pull)}] {cid} 失败: {e}')

        save_state({'pulled_conv_ids': sorted(pulled), 'max_updated_at': new_max})
        save_index(index)
        ctx.close()

    print()
    print(f'✅ 完成：成功 {ok} / 失败 {fail} / 总会话 {len(convs)}')
    print(f'   输出目录: {CONVERSATIONS_ROOT}')
    print(f'   增量状态: {STATE_FILE}')
    print(f'   索引: {INDEX_FILE}')


if __name__ == '__main__':
    main()
