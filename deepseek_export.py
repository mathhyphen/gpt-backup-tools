"""
deepseek_export.py - 定期自动导出 DeepSeek 网页版聊天记录到本地 markdown。

为什么这样写
------------
DeepSeek 没有官方批量导出。网页版的内部 API (chat.deepseek.com/api/v0/...)
被逆向过 (Map9876/DeepSeek-backup-web)，但需要 Bearer token，而 token 会过期。
本脚本用 Playwright 持久化 profile：你登录一次，之后脚本复用登录态自动抓
token + 拉对话。cookie 过期了才需要你重登（通常几周~几月一次）。

输出
----
D:/ChatGPT备份/conversations/deepseek/<account>/YYYY-MM/{slug}.md
  - 按账号分目录（--account 隔离），账号内再按月份分桶
  - 每对话一个 md，头部元信息 + ## 👤 我 / ## 🤖 DeepSeek 消息体
  - 导出时即脱敏（电话/邮箱/API key/身份证），不依赖下游

增量
----
.deepseek_state.json 记录已拉过的 session id + max updated_at。
默认只拉新增/更新的对话；--full 全量重拉。

用法
----
  # 首次：会弹出浏览器，你在里面登录 DeepSeek，登录后回车继续
  .venv/Scripts/python.exe deepseek_export.py

  # 之后：headless 自动跑（已登录态）
  .venv/Scripts/python.exe deepseek_export.py --headless

  # 测试：只拉 5 条
  .venv/Scripts/python.exe deepseek_export.py --limit 5

  # 全量重拉（忽略增量状态）
  .venv/Scripts/python.exe deepseek_export.py --full

多账号
------
  --account <别名> 隔离不同 DeepSeek 账号的 profile / state / index / 输出目录。
  不传时默认 default；首次用 default 会自动迁移旧版扁平结构（不丢数据）。

    # 账号 A（首次登录）
  .venv/Scripts/python.exe deepseek_export.py --account main
  # 账号 B（首次登录）
  .venv/Scripts/python.exe deepseek_export.py --account alt
  # 之后各自 headless 跑
  .venv/Scripts/python.exe deepseek_export.py --account main --headless
  .venv/Scripts/python.exe deepseek_export.py --account alt --headless

依赖：.venv 里的 playwright + httpx；浏览器用已装的 ms-playwright/chromium-1228
"""

from __future__ import annotations
import argparse
import json
import re
import shutil
import sys
import time
import uuid as uuidlib
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import quote

import httpx
from playwright.sync_api import sync_playwright

# ---------- 路径 ----------
BASE = Path(__file__).resolve().parent
# 持久化 chromium user data dir - 按账号隔离 (见 profile_dir_for)
CONVERSATIONS_ROOT = Path(r'D:/ChatGPT备份/conversations/deepseek')
DEEPSEEK_URL = 'https://chat.deepseek.com/'
API_BASE = 'https://chat.deepseek.com'


def profile_dir_for(account: str) -> Path:
    """按账号隔离的 Playwright profile 目录。
    兼容：account=default 且旧 .pw_profile 存在、.pw_profile_default 不存在时，
    复用旧目录，保留已有登录态。"""
    old = BASE / '.pw_profile'
    new = BASE / f'.pw_profile_{account}'
    if account == 'default' and old.exists() and not new.exists():
        return old
    return new


def state_file_for(account: str) -> Path:
    return CONVERSATIONS_ROOT / f'.deepseek_state_{account}.json'


def index_file_for(account: str) -> Path:
    return CONVERSATIONS_ROOT / f'index_{account}.json'


def conv_dir_for(account: str) -> Path:
    """该账号的对话输出根目录：CONVERSATIONS_ROOT/<account>/YYYY-MM/*.md"""
    return CONVERSATIONS_ROOT / account


# 北京时区 (DeepSeek 返回秒级 timestamp，转成东八区显示)
CST = timezone(timedelta(hours=8))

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


def safe_slug(title: str, session_id: str) -> str:
    """文件名安全 + 可读 + 唯一（加 id 短后缀防重名）。"""
    s = re.sub(r'[\\/:*?"<>|\n\r\t]', '_', title or '').strip().strip('.')
    s = s[:60] if s else 'untitled'
    suffix = (session_id or uuidlib.uuid4().hex)[:8]
    return f'{s}_{suffix}'


def ts_to_cst(ts) -> datetime:
    """DeepSeek timestamp (秒级 float/int) -> 北京时间 datetime。"""
    return datetime.fromtimestamp(float(ts), tz=CST)


def fmt_cst(ts) -> str:
    try:
        return ts_to_cst(ts).strftime('%Y-%m-%d %H:%M')
    except Exception:
        return ''


# ---------- token 捕获 ----------
def capture_token(context, page, timeout_s=40):
    """通过请求拦截抓 DeepSeek 内部 API 的 Authorization header。
    只在页面已离开登录页时才认 token，避免抓到 sign_in 页残留的无效 token。"""
    captured = {'token': None}

    def on_request(req):
        # 必须是业务 API 且页面不在登录页
        if '/api/v0/' not in req.url:
            return
        url = page.url or ''
        if '/sign_in' in url or '/login' in url or '/sign_up' in url:
            return
        h = req.headers.get('authorization') or req.headers.get('Authorization')
        if h and h.startswith('Bearer ') and len(h) > 40:
            captured['token'] = h

    page.on('request', on_request)
    page.goto(DEEPSEEK_URL, wait_until='domcontentloaded', timeout=30000)
    deadline = time.time() + timeout_s
    while time.time() < deadline and not captured['token']:
        try:
            page.wait_for_timeout(500)
        except Exception:
            break
    page.remove_listener('request', on_request)

    if not captured['token']:
        # fallback: 扫 localStorage (仅当不在登录页)
        url = page.url or ''
        if '/sign_in' not in url and '/login' not in url:
            try:
                for key in page.evaluate('() => Object.keys(localStorage)'):
                    val = page.evaluate(f'() => localStorage.getItem({json.dumps(key)})')
                    if isinstance(val, str) and len(val) > 40 and re.fullmatch(r'[a-zA-Z0-9._-]+', val):
                        captured['token'] = f'Bearer {val}'
                        break
            except Exception:
                pass
    return captured['token']


# ---------- API 拉取 ----------
# 关键：必须用浏览器的 request context (ctx.request) 调 API，不能脱离浏览器用 httpx。
# DeepSeek 的 Bearer token 绑定 cookie/session，纯 httpx 不带 cookie 会返回
# code:40003 invalid token。ctx.request 自动带 profile 的全部 cookie + origin。

def fetch_sessions(api, token: str, limit: int | None = None) -> list[dict]:
    """拉会话列表，自动翻页。
    DeepSeek 用 before_seq_id 游标分页：每次返回 has_more 标记，
    下一页传上一页最后一条的 seq_id 作为 before_seq_id。
    count=500 会被服务端拒 (biz_data=null)，实测 count<=50 稳定。"""
    headers = base_headers(token)
    sessions = []
    cursor = None  # before_seq_id
    page_count = 50
    max_pages = 200  # 安全上限 (50*200=10000 对话)
    for _ in range(max_pages):
        params = {'count': page_count}
        if cursor is not None:
            params['before_seq_id'] = cursor
        r = api.get(f'{API_BASE}/api/v0/chat_session/fetch_page',
                    params=params, headers=headers, timeout=30000)
        if r.status != 200:
            raise RuntimeError(f'fetch_page HTTP {r.status}: {r.text()[:200]}')
        data = r.json()
        if data.get('code') != 0:
            raise RuntimeError(f"fetch_page API err: {data.get('code')} {data.get('msg')}")
        biz = (data.get('data') or {}).get('biz_data') or {}
        batch = biz.get('chat_sessions', []) or []
        has_more = biz.get('has_more', False)
        if not batch:
            break
        sessions.extend(batch)
        if limit and len(sessions) >= limit:
            sessions = sessions[:limit]
            break
        if not has_more:
            break
        cursor = batch[-1].get('seq_id')
        if cursor is None:
            break
        time.sleep(0.3)  # 礼貌限速
    return sessions


def fetch_messages(api, token: str, session_id: str, page=None) -> list[dict]:
    """拉单个会话的消息列表。
    关键：history_messages 端点需要 cache_version + cache_reset_at 参数，
    这两个值是 SPA 运行时从页面 state 里读的。最稳的方式是让浏览器自己的 JS
    调 fetch (page.evaluate)，SPA 会自动带上正确参数 + cookie + origin。
    page 为 None 时 fallback 到 ctx.request (可能拿不到消息)。"""
    headers = base_headers(token)
    if page is not None:
        # 在浏览器上下文里用原生 fetch 调 API。
        # 必须显式带 Authorization header (SPA 是主动塞的，原生 fetch 不会自动加)，
        # 但 cookie/origin 由浏览器自动处理。credentials:'include' 保证带 cookie。
        js = '''async ([sid, tok]) => {
            const r = await fetch('/api/v0/chat/history_messages?chat_session_id=' + sid, {
                credentials: 'include',
                headers: {'authorization': tok}
            });
            if (!r.ok) return {error: 'HTTP ' + r.status};
            const j = await r.json();
            return j;
        }'''
        try:
            data = page.evaluate(js, [session_id, token])
        except Exception as e:
            raise RuntimeError(f'history_messages evaluate err: {e}')
        if isinstance(data, dict) and data.get('error'):
            raise RuntimeError(f'history_messages: {data["error"]}')
        if not isinstance(data, dict) or data.get('code') != 0:
            raise RuntimeError(f"history_messages API err: {data}")
        biz = (data.get('data') or {}).get('biz_data') or {}
        return biz.get('chat_messages', []) or []
    # fallback: ctx.request (可能因缺 cache_version 拿不到消息，仅作占位)
    r = api.get(f'{API_BASE}/api/v0/chat_history_messages',
                params={'chat_session_id': session_id}, headers=headers, timeout=30000)
    if r.status != 200:
        raise RuntimeError(f'history_messages HTTP {r.status}: {r.text()[:200]}')
    data = r.json()
    if data.get('code') != 0:
        raise RuntimeError(f"history_messages API err: {data.get('code')} {data.get('msg')}")
    biz = (data.get('data') or {}).get('biz_data') or {}
    return biz.get('chat_messages', []) or []


def base_headers(token: str) -> dict:
    return {
        'authorization': token,
        'accept': '*/*',
        'accept-language': 'zh-CN,zh;q=0.9',
        'referer': DEEPSEEK_URL,
        'user-agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                      '(KHTML, like Gecko) Chrome/132.0.0.0 Safari/537.36',
        'x-app-version': '20241129.1',
        'x-client-version': '2.2.0',  # 从抓包看是 2.2.0, 不是旧文档的 1.0.0-always
    }


# ---------- 写 md ----------
def write_conversation_md(session: dict, messages: list[dict],
                          account: str, conv_root: Path) -> Path:
    sid = session.get('id', '')
    title = session.get('title', 'untitled') or 'untitled'
    created_ts = session.get('created_at') or session.get('updated_at') or 0
    updated_ts = session.get('updated_at') or 0
    slug = safe_slug(title, sid)

    # 按创建时间分月份桶
    try:
        month_bucket = ts_to_cst(created_ts).strftime('%Y-%m')
    except Exception:
        month_bucket = 'unknown'
    out_dir = conv_root / month_bucket
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f'{slug}.md'

    lines = [
        f'# {sanitize(title)}',
        '',
        f'**对话ID**: `{sid}`  ',
        f'**来源**: DeepSeek  ',
        f'**账号**: {account}  ',
        f'**创建**: {fmt_cst(created_ts)}  ',
        f'**更新**: {fmt_cst(updated_ts)}  ',
        f'**消息数**: {len(messages)}',
        '',
        '---',
        '',
    ]
    for m in messages:
        role = m.get('role', '')
        content = m.get('content', '') or ''
        reasoning = m.get('reasoning_content', '') or ''
        ts = m.get('created_at') or m.get('updated_at') or created_ts
        ts_str = fmt_cst(ts)
        if role == 'user':
            lines.append(f'## 👤 我 <sub>{ts_str}</sub>')
            lines.append('')
            lines.append(sanitize(content))
            lines.append('')
        else:
            model = m.get('model') or 'DeepSeek'
            lines.append(f'## 🤖 DeepSeek ({model}) <sub>{ts_str}</sub>')
            lines.append('')
            if reasoning:
                lines.append('<details><summary>💭 推理过程</summary>')
                lines.append('')
                lines.append(sanitize(reasoning))
                lines.append('')
                lines.append('</details>')
                lines.append('')
            lines.append(sanitize(content))
            lines.append('')
    out_path.write_text('\n'.join(lines), encoding='utf-8')
    return out_path


# ---------- state / index ----------
def load_state(state_file: Path) -> dict:
    if state_file.exists():
        return json.loads(state_file.read_text(encoding='utf-8'))
    return {'pulled_session_ids': [], 'max_updated_at': 0}


def save_state(state_file: Path, state: dict):
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding='utf-8')


def load_index(index_file: Path) -> dict:
    if index_file.exists():
        return json.loads(index_file.read_text(encoding='utf-8'))
    return {}


def save_index(index_file: Path, idx: dict):
    index_file.parent.mkdir(parents=True, exist_ok=True)
    index_file.write_text(json.dumps(idx, ensure_ascii=False, indent=2), encoding='utf-8')


def migrate_default_account(account: str):
    """account=default 时，把旧版扁平结构（无 account 子目录）迁移到 default/ 下。
    只在 default/ 不存在/为空且检测到旧 YYYY-MM 目录或旧 state 时执行一次。
    旧 state/index 用 copy 保留作备份，对话目录用 move。"""
    if account != 'default':
        return
    default_dir = conv_dir_for('default')
    if default_dir.exists() and any(default_dir.iterdir()):
        return  # 已迁移过
    # 检测旧 YYYY-MM 目录（直接在 CONVERSATIONS_ROOT 下）
    old_month_dirs = []
    if CONVERSATIONS_ROOT.exists():
        for p in CONVERSATIONS_ROOT.iterdir():
            if p.is_dir() and re.match(r'^\d{4}-\d{2}$', p.name):
                old_month_dirs.append(p)
    old_state = CONVERSATIONS_ROOT / '.deepseek_state.json'
    if not old_month_dirs and not old_state.exists():
        return  # 没有旧数据，无需迁移
    print('   📦 检测到旧版扁平结构，迁移到 default/ 命名空间...')
    default_dir.mkdir(parents=True, exist_ok=True)
    moved = 0
    for d in old_month_dirs:
        target = default_dir / d.name
        if not target.exists():
            shutil.move(str(d), str(target))
            moved += 1
    # state 迁移 (copy，保留旧文件作备份)
    new_state = state_file_for('default')
    if old_state.exists() and not new_state.exists():
        shutil.copy2(str(old_state), str(new_state))
    # index 迁移 + 更新 file 路径前缀 (旧路径 2025-01/x.md -> default/2025-01/x.md)
    old_index = CONVERSATIONS_ROOT / 'index.json'
    new_index = index_file_for('default')
    if old_index.exists() and not new_index.exists():
        try:
            idx = json.loads(old_index.read_text(encoding='utf-8'))
            for sid, meta in idx.items():
                f = meta.get('file', '')
                if f and not f.startswith('default/'):
                    meta['file'] = f'default/{f}'
            new_index.write_text(json.dumps(idx, ensure_ascii=False, indent=2),
                                 encoding='utf-8')
        except Exception as e:
            print(f'   ⚠️ index 迁移失败: {e}，旧 index 保留')
    print(f'   ✅ 迁移完成：移动 {moved} 个月份目录到 default/')


# ---------- 主流程 ----------
def main():
    ap = argparse.ArgumentParser(description='DeepSeek 聊天记录自动导出')
    ap.add_argument('--headless', action='store_true', help='无头模式（已登录后用）')
    ap.add_argument('--full', action='store_true', help='全量重拉，忽略增量状态')
    ap.add_argument('--limit', type=int, default=None, help='只拉前 N 条会话（测试用）')
    ap.add_argument('--days', type=int, default=None,
                   help='只拉最近 N 天内更新的会话（按 updated_at 过滤，避免拉全量历史）')
    ap.add_argument('--account', default='default',
                   help='账号别名，隔离多账号的 profile/state/index/输出目录（默认 default）')
    ap.add_argument('--profile', default=None, help='Playwright profile 目录（默认按 account 自动）')
    a = ap.parse_args()

    account = a.account
    if not re.match(r'^[a-zA-Z0-9_-]+$', account):
        print(f'❌ --account 只允许字母/数字/下划线/连字符，收到: {account!r}')
        sys.exit(1)
    profile_dir = Path(a.profile) if a.profile else profile_dir_for(account)
    state_file = state_file_for(account)
    index_file = index_file_for(account)
    conv_root = conv_dir_for(account)

    CONVERSATIONS_ROOT.mkdir(parents=True, exist_ok=True)
    profile_dir.mkdir(parents=True, exist_ok=True)
    conv_root.mkdir(parents=True, exist_ok=True)

    # 迁移旧版扁平结构（仅 default 账号、首次运行）
    migrate_default_account(account)

    print(f'[1/4] 启动浏览器 (account: {account}, profile: {profile_dir})')
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            headless=a.headless,
            viewport={'width': 1280, 'height': 800},
            args=['--disable-blink-features=AutomationControlled'],
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        print('[2/4] 检查登录态 + 抓取 Bearer token...')
        token = capture_token(ctx, page, timeout_s=40)

        # 关键：用浏览器自己的 request context 调 API（共享 cookie + origin），
        # 不要脱离浏览器用 httpx -- DeepSeek 的 Bearer token 绑定 cookie/session，
        # 纯 httpx 不带 cookie 会返回 code:40003 invalid token。
        api = ctx.request

        # 如果抓到了 token，先校验是否真有效（防抓到登录页残留的假 token）
        if token:
            print(f'   候选 token: {token[:20]}...{token[-6:]}，校验中...')
            try:
                probe = api.get(f'{API_BASE}/api/v0/chat_session/fetch_page',
                                params={'count': 1}, headers=base_headers(token), timeout=30000)
                if probe.json().get('code') != 0:
                    print(f'   ⚠️ token 无效，转为登录流程')
                    token = None
                else:
                    print('   ✅ token 有效')
            except Exception as e:
                print(f'   ⚠️ token 校验失败: {e}，转为登录流程')
                token = None

        if not token:
            if a.headless:
                print('\n❌ 无有效 token 且为 headless 模式。请先跑一次（不带 --headless）完成登录。')
                ctx.close()
                sys.exit(1)
            print('\n⏳ 请在刚弹出的浏览器窗口里登录 DeepSeek:')
            print('   1. 页面应该已打开 chat.deepseek.com')
            print('   2. 完成登录（扫码/账号密码/手机验证都行）')
            print('   3. 登录后看到对话列表，脚本会自动检测并继续')
            print('   (最长等待 5 分钟)')
            deadline = time.time() + 300
            while time.time() < deadline and not token:
                try:
                    page.goto(DEEPSEEK_URL, wait_until='domcontentloaded', timeout=15000)
                    page.wait_for_timeout(3000)  # 等 SPA 加载
                except Exception:
                    pass
                token = capture_token(ctx, page, timeout_s=15)
                if not token:
                    continue
                # 二次校验：抓到的 token 调一次 fetch_page，有效才认
                try:
                    probe = api.get(f'{API_BASE}/api/v0/chat_session/fetch_page',
                                    params={'count': 1}, headers=base_headers(token), timeout=30000)
                    if probe.json().get('code') != 0:
                        token = None
                except Exception:
                    token = None
                if token:
                    break
                remaining = int((deadline - time.time()) / 60)
                print(f'   ...仍在等待登录 (剩 {remaining} 分钟)')
            if not token:
                print('❌ 5 分钟内未检测到有效登录，退出。请确认网络/登录后重试。')
                ctx.close()
                sys.exit(1)
            print(f'   ✅ 登录成功，token 有效: {token[:20]}...{token[-6:]}')

        print('[3/4] 拉取会话列表...')
        sessions = fetch_sessions(api, token, limit=a.limit)
        print(f'   共 {len(sessions)} 个会话')

        state = load_state(state_file) if not a.full else {'pulled_session_ids': [], 'max_updated_at': 0}
        pulled = set(state['pulled_session_ids'])
        max_ts = state['max_updated_at']

        # 增量：只处理新会话或 updated_at 变大的
        # 可选 --days: 只拉最近 N 天更新的 (在增量过滤后再按日期筛, 避免拉旧历史)
        cutoff_ts = None
        if a.days:
            cutoff_ts = time.time() - a.days * 86400
        to_pull = []
        for s in sessions:
            sid = s.get('id')
            upd = float(s.get('updated_at') or 0)
            if a.full or sid not in pulled or upd > max_ts:
                if cutoff_ts is not None and upd and upd < cutoff_ts:
                    continue  # 超出 --days 窗口, 跳过
                to_pull.append(s)
        to_pull.sort(key=lambda s: float(s.get('updated_at') or 0), reverse=True)
        if not a.full:
            print(f'   增量：需拉 {len(to_pull)} 个新/更新会话（已有 {len(pulled)} 个）')
        else:
            print(f'   全量：拉 {len(to_pull)} 个会话')

        print('[4/4] 拉取消息 + 写 md...')
        index = load_index(index_file)
        new_max = max_ts
        ok, fail = 0, 0
        for i, s in enumerate(to_pull, 1):
            sid = s.get('id')
            try:
                msgs = fetch_messages(api, token, sid, page=page)
                out = write_conversation_md(s, msgs, account, conv_root)
                pulled.add(sid)
                upd = float(s.get('updated_at') or 0)
                new_max = max(new_max, upd)
                index[sid] = {
                    'title': sanitize(s.get('title', '')),
                    'source': 'deepseek',
                    'updated_at': upd,
                    'updated_at_cst': fmt_cst(upd),
                    'msg_count': len(msgs),
                    'file': str(out.relative_to(CONVERSATIONS_ROOT)).replace('\\', '/'),
                }
                ok += 1
                if i % 5 == 0 or i == len(to_pull):
                    print(f'   [{i}/{len(to_pull)}] {sanitize(s.get("title",""))[:40]}  ({len(msgs)} 条消息)')
                    save_state(state_file, {'pulled_session_ids': sorted(pulled), 'max_updated_at': new_max})
                    save_index(index_file, index)
                time.sleep(0.3)
            except Exception as e:
                fail += 1
                print(f'   ❌ [{i}/{len(to_pull)}] {sid} 失败: {e}')

        save_state(state_file, {'pulled_session_ids': sorted(pulled), 'max_updated_at': new_max})
        save_index(index_file, index)
        ctx.close()

    print()
    print(f'✅ 完成：成功 {ok} / 失败 {fail} / 总会话 {len(sessions)}')
    print(f'   账号: {account}')
    print(f'   输出目录: {conv_root}')
    print(f'   增量状态: {state_file}')
    print(f'   索引: {index_file}')


if __name__ == '__main__':
    main()
