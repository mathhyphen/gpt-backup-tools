"""minimax_export.py - 定期自动导出 MiniMax (chat.minimaxi.com -> agent.minimaxi.com) 网页聊天记录到本地 markdown。

为什么这样写
------------
MiniMax 网页 (agent.minimaxi.com, 原 chat.minimaxi.com) 的内部 API 在
/archon/api/v1/* 下，所有请求需三个签名头: yy / x-timestamp / x-signature
+ token。签名算法在 webpack bundle 里 (module 52724 的 yy 函数, 65776 的
mC/wQ, 96467 的 md5)。逆向重算容易因细节(如 GET bodyStr=空 而非 "{}")出错,
所以本脚本用 webpack-require 技巧直接调用 SPA 自己的签名函数, 零重实现, 必然正确:

    window.webpackChunk_N_E.push([['probe'], {}, (r) => __r = r])
    yyMod  = __r(52724)   # yyMod.r({time, body, hasSearchParamsPath, method})
    common = __r(65776)   # common.mC(time), common.wQ(path, m)
    md5    = __r.n(__r(96467))()

签名复刻自 SPA 的 N(e,t) 函数 (module 97516):
    r = Date.now(); a = floor(r/1000)
    m = {...mC(r), client:'web', region:'cn', ...业务qs}
    f = wQ(path, m)              # = path + '?' + qs (完整 url 字符串, 传给 yy)
    yy = yyMod.r({time:r, body, hasSearchParamsPath:f, method})
    x-signature = md5(a + 'I*7Cf%WZ#S&%1RlZJ&C2' + bodyStr)   # GET: bodyStr=''
    token = localStorage.getItem('_token')
用 page.evaluate 在浏览器上下文调原生 fetch (带 cookie + 签名头) 拉数据。

端点
----
- 会话列表: GET /archon/api/v1/sidebar/session/tree?limit=50&cursor=...
  返回 {sessions:[{session:{...}}], next_cursor, has_more}
- 消息: GET /archon/api/v1/session/{sid}/message?limit=200&cursor=...
  返回 {messages:[{msg_id, timestamp, msg_content, msg_type, role, attachments[],
                   thinking_content, thinking_duration_ms, tool_calls, usage, finish_reason}],
        next_cursor, has_more, last_msg_id}

输出
----
D:/ChatGPT备份/conversations/minimax/YYYY-MM/{slug}.md
  - 按月份分桶 (对齐 ChatGPT/DeepSeek/Kimi 约定)
  - 每对话一个 md: 头部元信息 + ## 👤 我 / ## 🤖 MiniMax 消息体
  - 富内容用 <details> 折叠: 💭思考 (thinking_content) / 🔧工具调用 (tool_calls) / 📎附件 (attachments)
  - 导出时即脱敏 (电话/邮箱/API key/身份证/token)

增量
----
.minimax_state.json 记录已拉 session_id + max updated_at (毫秒)。
默认只拉新增/更新的; --full 全量重拉。

用法
----
  # 首次: 弹浏览器登录 (持久化 profile 复用)
  .venv/Scripts/python.exe minimax_export.py

  # 之后: headless 自动跑
  .venv/Scripts/python.exe minimax_export.py --headless

  # 测试: 只拉 5 条
  .venv/Scripts/python.exe minimax_export.py --headless --limit 5

  # 全量重拉
  .venv/Scripts/python.exe minimax_export.py --headless --full

依赖: .venv 里的 playwright
"""

from __future__ import annotations
import argparse
import json
import re
import sys
import time
import uuid as uuidlib
from datetime import datetime, timezone, timedelta
from pathlib import Path

from playwright.sync_api import sync_playwright

# ---------- 路径 ----------
BASE = Path(__file__).resolve().parent
PROFILE_DIR = BASE / '.pw_profile_minimax'
CONVERSATIONS_ROOT = Path(r'D:/ChatGPT备份/conversations/minimax')
STATE_FILE = CONVERSATIONS_ROOT / '.minimax_state.json'
INDEX_FILE = CONVERSATIONS_ROOT / 'index.json'
MINIMAX_URL = 'https://chat.minimaxi.com/'

# MiniMax 时间戳是毫秒 (ms), +08:00 时区
CN_TZ = timezone(timedelta(hours=8))

# ---------- 脱敏 ----------
REDACT_PATTERNS = [
    (re.compile(r'\b1[3-9]\d{9}\b'), '[REDACTED-PHONE]'),
    (re.compile(r'\+\d{7,15}'), '[REDACTED-PHONE]'),
    (re.compile(r'[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}'), '[REDACTED-EMAIL]'),
    (re.compile(r'\b\d{17}[\dXx]\b'), '[REDACTED-ID]'),
    (re.compile(r'sk-[a-zA-Z0-9]{20,}'), '[REDACTED-KEY]'),
    (re.compile(r'\b(?:minimax|hailuo|mvs)[-_]?api[_-]?key["\']?\s*[:=]\s*["\']?[a-zA-Z0-9]{16,}', re.IGNORECASE), '[REDACTED-KEY]'),
    (re.compile(r'(Bearer\s+)[a-zA-Z0-9._-]{16,}', re.IGNORECASE), r'\1[REDACTED-TOKEN]'),
    (re.compile(r'(api[_-]?key["\']?\s*[:=]\s*["\']?)[a-zA-Z0-9]{16,}', re.IGNORECASE), r'\1[REDACTED-KEY]'),
    # JWT (token 字段常见): eyJ... 三段
    (re.compile(r'eyJ[a-zA-Z0-9_-]{10,}\.[a-zA-Z0-9_-]{10,}\.[a-zA-Z0-9_-]{10,}'), '[REDACTED-JWT]'),
]


def sanitize(text: str) -> str:
    if not text:
        return text
    for pat, rep in REDACT_PATTERNS:
        text = pat.sub(rep, text)
    return text


def safe_slug(title: str, cid: str) -> str:
    s = re.sub(r'[\\/:*?"<>|\n\r\t]', '_', title or '').strip().strip('.')
    s = s[:60] if s else 'untitled'
    suffix = (cid or uuidlib.uuid4().hex)[:8]
    return f'{s}_{suffix}'


def fmt_ms(ms) -> str:
    """毫秒时间戳 -> 'YYYY-MM-DD HH:MM' (+08:00)。"""
    if not ms:
        return ''
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=CN_TZ).strftime('%Y-%m-%d %H:%M')
    except Exception:
        return str(ms)


def month_bucket(ms) -> str:
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=CN_TZ).strftime('%Y-%m')
    except Exception:
        return 'unknown'


# ---------- 签名 + 拉取 ----------
# init script: 安装 webpack-require 签名工具包 + __signedGet
INIT_SCRIPT = r"""
window.__signKit = null;
window.__installSignKit = function() {
    try {
        const chunks = window.webpackChunk_N_E || [];
        let __r = null;
        chunks.push([['__sig_probe__'], {}, (r) => { __r = r; }]);
        if (!__r) return {ok:false, err:'no __webpack_require__'};
        const yyMod = __r(52724);
        const common = __r(65776);
        let md5fn = null;
        try {
            const md5lib = __r(96467);
            const getter = __r.n(md5lib);
            md5fn = typeof getter === 'function' && getter.default ? getter.default : getter;
            const probe = md5fn && md5fn('abc');
            if (typeof probe !== 'string' || probe.length !== 32) {
                if (typeof getter === 'function') {
                    const g2 = getter();
                    if (typeof g2 === 'function') md5fn = g2;
                }
            }
        } catch(e) { return {ok:false, err:'md5: '+String(e)}; }
        let tokenKey = null;
        try { tokenKey = __r(16030).Xw; } catch(e) {}
        if (!tokenKey) {
            for (let i=0;i<localStorage.length;i++){
                const k = localStorage.key(i);
                if (k && /token/i.test(k)) { tokenKey = k; break; }
            }
        }
        const token = tokenKey ? (localStorage.getItem(tokenKey)||'') : '';
        window.__signKit = { yy: yyMod.r, mC: common.mC, wQ: common.wQ,
                             md5: md5fn, tokenKey: tokenKey, token: token };
        return {ok:true, tokenLen: token.length, tokenKey: tokenKey,
                selfYy: yyMod.r({hasSearchParamsPath:'/x', method:'GET', time:Date.now(), body:null})};
    } catch(e) { return {ok:false, err:String(e), stack:(e&&e.stack)||''}; }
};

// 精确复刻 SPA N(e,t) (module 97516) 的签名. method 支持 GET/POST.
window.__signedReq = async function(method, path, qs, bodyObj) {
    const sk = window.__signKit;
    if (!sk) return {error: 'signKit not installed'};
    const r = Date.now();
    const a = Math.floor(r/1000);
    const s = method.toUpperCase();
    const m = {...sk.mC(r), client:'web', region:'cn'};
    if (qs) for (const k of Object.keys(qs)) m[k] = qs[k];
    const f = sk.wQ(path, m);  // path + '?' + qs (完整 url 字符串)
    // bodyStr: GET = '', POST = JSON.stringify(body) 或 '{}'
    let bodyStr = '';
    let reqBody = undefined;
    if (s === 'POST') {
        reqBody = bodyObj ? JSON.stringify(bodyObj) : '{}';
        bodyStr = reqBody;
    }
    const yy = sk.yy({time:r, body: reqBody || null, hasSearchParamsPath:f, method:s});
    let sig = '';
    try { sig = String(sk.md5(String(a) + 'I*7Cf%WZ#S&%1RlZJ&C2' + bodyStr)); } catch(e) {}
    const qsStr = new URLSearchParams(Object.entries(m).reduce((acc,[k,v])=>{ if(v!=null) acc[k]=String(v); return acc; }, {})).toString();
    const sep = path.includes('?') ? '&' : '?';
    const fullUrl = path + sep + qsStr;
    const headers = {'content-type':'application/json', 'token': sk.token,
                     'yy': yy, 'x-timestamp': String(a)};
    if (sig && sig.length === 32) headers['x-signature'] = sig;
    const init = {method:s, credentials:'include', headers};
    if (s === 'POST') init.body = reqBody;
    const resp = await fetch(fullUrl, init);
    const text = await resp.text();
    let j = null; try { j = JSON.parse(text); } catch(e) {}
    return {status: resp.status, body_len: text.length, text: text, json: j};
};
"""


def install_sign_kit(page, timeout_s=40):
    """打开页面, 等 SPA 加载, 安装签名工具包. 返回 install 结果 (含 ok)."""
    page.add_init_script(INIT_SCRIPT)
    try:
        page.goto(MINIMAX_URL, wait_until='domcontentloaded', timeout=45000)
    except Exception as e:
        print(f'   goto 警告: {e}')
    deadline = time.time() + timeout_s
    sk = None
    while time.time() < deadline:
        page.wait_for_timeout(1500)
        cur = page.url or ''
        if any(k in cur for k in ['login', 'passport', 'account.minimaxi']):
            return {'ok': False, 'err': 'not logged in', 'url': cur}
        try:
            sk = page.evaluate('() => window.__installSignKit()')
        except Exception:
            sk = None
        if sk and sk.get('ok') and sk.get('tokenLen', 0) > 0:
            return sk
        # SPA 可能还没加载 webpackChunk, 重试
    return sk or {'ok': False, 'err': 'timeout waiting for SPA'}


def api_get(page, path, qs=None):
    """签名 GET. 返回 (status, json, text). 失败返回 (0, None, err)."""
    try:
        r = page.evaluate('async ([p,q]) => await window.__signedReq("GET", p, q)', [path, qs or {}])
        if r.get('error'):
            return 0, None, r['error']
        return r.get('status', 0), r.get('json'), r.get('text', '')
    except Exception as e:
        return 0, None, f'evaluate err: {e}'


def fetch_sessions(page, limit=None):
    """翻页拉所有会话. 返回 [{session:{...}}, ...] (原始, 含 session 包裹层)."""
    sessions = []
    cursor = ''
    page_size = 50
    max_pages = 200  # 50*200=10000 安全上限
    for _ in range(max_pages):
        qs = {'limit': page_size}
        if cursor:
            qs['cursor'] = cursor
        status, j, text = api_get(page, '/archon/api/v1/sidebar/session/tree', qs)
        if status != 200:
            raise RuntimeError(f'session/tree HTTP {status}: {text[:200]}')
        if not j:
            break
        batch = j.get('sessions', []) or []
        sessions.extend(batch)
        if limit and len(sessions) >= limit:
            return sessions[:limit]
        if not j.get('has_more'):
            break
        cursor = j.get('next_cursor', '') or ''
        if not cursor:
            break
        time.sleep(0.3)
    return sessions


def fetch_messages(page, sid):
    """翻页拉单个会话所有消息. 返回 messages[]."""
    msgs = []
    cursor = ''
    page_size = 200
    max_pages = 50  # 200*50=10000 安全上限
    for _ in range(max_pages):
        qs = {'limit': page_size, '_source': 'session-switch'}
        if cursor:
            qs['cursor'] = cursor
        status, j, text = api_get(page, f'/archon/api/v1/session/{sid}/message', qs)
        if status != 200:
            raise RuntimeError(f'session/{sid}/message HTTP {status}: {text[:200]}')
        if not j:
            break
        batch = j.get('messages', []) or []
        msgs.extend(batch)
        if not j.get('has_more'):
            break
        cursor = j.get('next_cursor', '') or ''
        if not cursor:
            break
        time.sleep(0.2)
    # 消息按 timestamp 升序 (API 返回是倒序最新优先? 实测第一条是最早 user, 已升序)
    # 保险起见排序
    msgs.sort(key=lambda m: int(m.get('timestamp') or 0))
    return msgs


# ---------- 消息渲染 ----------
def render_attachments(att_list):
    """渲染附件列表 -> markdown 行 (已脱敏). 返回 [] 无附件."""
    lines = []
    for att in att_list or []:
        atype = att.get('type', 'file')
        fname = sanitize(att.get('file_name') or att.get('file_path') or atype)
        mime = att.get('mime_type', '')
        url = att.get('data_url') or att.get('file_path') or ''
        size = att.get('file_size') or att.get('size')
        meta = f'`{fname}`' + (f' ({mime})' if mime else '') + (f' {size}B' if size else '')
        if url and url.startswith('http'):
            lines.append(f'- 📎 [{meta}]({url})')
        else:
            lines.append(f'- 📎 {meta}')
    return lines


def render_tool_calls(tool_calls):
    """渲染工具调用 -> <details> 块 (已脱敏)."""
    if not tool_calls:
        return []
    lines = ['', '<details><summary>🔧 工具调用</summary>', '']
    for tc in tool_calls:
        name = tc.get('tool_name', 'tool')
        args = sanitize(tc.get('tool_call_args', '') or '')
        status = tc.get('tool_call_status')
        result = tc.get('tool_call_result_data', '') or ''
        # result 可能是 JSON 字符串, 太长就截断
        result_s = sanitize(result) if isinstance(result, str) else sanitize(json.dumps(result, ensure_ascii=False))
        if len(result_s) > 4000:
            result_s = result_s[:4000] + f'\n... (截断, 总长 {len(result_s)})'
        lines.append(f'**{name}**' + (f' (status={status})' if status is not None else ''))
        if args:
            lines.append('```json')
            lines.append(args)
            lines.append('```')
        if result_s:
            lines.append('*结果:*')
            lines.append('```')
            lines.append(result_s)
            lines.append('```')
        lines.append('')
    lines.append('</details>')
    lines.append('')
    return lines


def render_message(m):
    """渲染单条消息 -> (role, ts_str, model, body_lines). 全部脱敏."""
    role = m.get('role', '')
    ts = m.get('timestamp')
    ts_str = fmt_ms(ts)
    content = m.get('msg_content', '') or ''
    thinking = m.get('thinking_content', '') or ''
    tool_calls = m.get('tool_calls') or []
    attachments = m.get('attachments') or []
    usage = m.get('usage') or {}
    finish = m.get('finish_reason', '')
    model_info = m.get('model') or {}

    body = []
    if content:
        body.append(sanitize(content))
        body.append('')

    # 思考内容
    if thinking:
        body.append('<details><summary>💭 思考过程' +
                    (f'（{m.get("thinking_duration_ms",0)}ms）' if m.get('thinking_duration_ms') else '') +
                    '</summary>')
        body.append('')
        body.append(sanitize(thinking))
        body.append('')
        body.append('</details>')
        body.append('')

    # 工具调用
    body.extend(render_tool_calls(tool_calls))

    # 附件
    if attachments:
        body.append('**附件:**')
        body.append('')
        body.extend(render_attachments(attachments))
        body.append('')

    # usage / finish
    meta_bits = []
    if finish:
        meta_bits.append(f'finish={finish}')
    if usage:
        it = usage.get('input_tokens'); ot = usage.get('output_tokens')
        if it is not None or ot is not None:
            meta_bits.append(f'tokens(in={it},out={ot})')
    if meta_bits:
        body.append(f'<sub>{", ".join(meta_bits)}</sub>')
        body.append('')

    return role, ts_str, model_info, body


def write_conversation_md(session, messages):
    """写一个对话到 md, 返回路径. session 是 tree 里的 session 对象."""
    sid = session.get('session_id', '')
    title = session.get('title', 'untitled') or 'untitled'
    created = session.get('created_at', 0)
    updated = session.get('updated_at', 0)
    query = session.get('query', '') or ''
    model_info = session.get('model') or {}
    model_id = model_info.get('model_id', '')
    variant = model_info.get('variant', '')
    slug = safe_slug(title, sid)

    out_dir = CONVERSATIONS_ROOT / month_bucket(created)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f'{slug}.md'

    model_label = model_id or 'MiniMax'
    if variant:
        model_label += f' ({variant})'

    lines = [
        f'# {sanitize(title)}',
        '',
        f'**对话ID**: `{sid}`  ',
        f'**来源**: MiniMax  ',
        f'**模型**: {model_label}  ',
        f'**创建**: {fmt_ms(created)}  ',
        f'**更新**: {fmt_ms(updated)}  ',
        f'**消息数**: {len(messages)}',
        '',
    ]
    if query:
        lines.append(f'> 首句: {sanitize(query[:200])}')
        lines.append('')
    lines.extend(['---', ''])

    for m in messages:
        role, ts_str, model, body = render_message(m)
        if not body:
            continue
        if role == 'user':
            lines.append(f'## 👤 我 <sub>{ts_str}</sub>')
            lines.append('')
            lines.extend(body)
        else:
            ml = (model.get('model_id') if isinstance(model, dict) else '') or model_label
            lines.append(f'## 🤖 MiniMax ({ml}) <sub>{ts_str}</sub>')
            lines.append('')
            lines.extend(body)

    out_path.write_text('\n'.join(lines), encoding='utf-8')
    return out_path


# ---------- state / index ----------
def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding='utf-8'))
    return {'pulled_session_ids': [], 'max_updated_at': 0}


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
    ap = argparse.ArgumentParser(description='MiniMax 聊天记录自动导出')
    ap.add_argument('--headless', action='store_true', help='无头模式 (已登录后用)')
    ap.add_argument('--full', action='store_true', help='全量重拉, 忽略增量状态')
    ap.add_argument('--limit', type=int, default=None, help='只拉前 N 条会话 (测试用)')
    ap.add_argument('--days', type=int, default=None,
                   help='只拉最近 N 天内更新的会话 (按 updated_at 过滤)')
    ap.add_argument('--profile', default=str(PROFILE_DIR), help='Playwright profile 目录')
    a = ap.parse_args()

    Path(a.profile).mkdir(parents=True, exist_ok=True)
    CONVERSATIONS_ROOT.mkdir(parents=True, exist_ok=True)

    print(f'[1/4] 启动浏览器 (profile: {a.profile}, headless={a.headless})')
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            user_data_dir=a.profile,
            headless=a.headless,
            viewport={'width': 1280, 'height': 800},
            args=['--disable-blink-features=AutomationControlled'],
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        print('[2/4] 检查登录态 + 安装签名工具包 (webpack-require)...')
        sk = install_sign_kit(page, timeout_s=40)
        if not sk.get('ok'):
            if a.headless:
                print(f'   ❌ 未登录或签名工具包安装失败: {sk}')
                print('   请先跑一次 (不带 --headless) 完成登录.')
                ctx.close()
                sys.exit(1)
            # 非 headless: 等用户登录
            print('   ⏳ 请在浏览器里登录 MiniMax, 脚本会自动检测 (最长 5 分钟)')
            deadline = time.time() + 300
            while time.time() < deadline and not sk.get('ok'):
                try:
                    page.goto(MINIMAX_URL, wait_until='domcontentloaded', timeout=15000)
                    page.wait_for_timeout(3000)
                except Exception:
                    pass
                sk = install_sign_kit(page, timeout_s=15)
            if not sk.get('ok'):
                print(f'   ❌ 登录超时: {sk}')
                ctx.close()
                sys.exit(1)
        print(f"   ✅ 登录成功, token len={sk.get('tokenLen')}")

        # 校验: 拉一次 session/tree limit=1
        status, j, text = api_get(page, '/archon/api/v1/sidebar/session/tree', {'limit': 1})
        if status != 200:
            print(f'   ⚠️ 校验失败 session/tree HTTP {status}: {text[:200]}')
            ctx.close()
            sys.exit(1)
        print('   ✅ 签名校验通过')

        print('[3/4] 拉取会话列表...')
        raw_sessions = fetch_sessions(page, limit=a.limit)
        # 展平 session 包裹层
        convs = []
        for item in raw_sessions:
            s = item.get('session', item) if isinstance(item, dict) else {}
            convs.append(s)
        print(f'   共 {len(convs)} 个会话')

        state = load_state() if not a.full else {'pulled_session_ids': [], 'max_updated_at': 0}
        pulled = set(state['pulled_session_ids'])
        max_ts = state['max_updated_at'] or 0

        cutoff_ms = 0
        if a.days:
            cutoff_ms = int((time.time() - a.days * 86400) * 1000)

        to_pull = []
        for s in convs:
            sid = s.get('session_id')
            upd = int(s.get('updated_at') or 0)
            if a.full or sid not in pulled or upd > max_ts:
                if cutoff_ms and upd and upd < cutoff_ms:
                    continue
                to_pull.append(s)
        to_pull.sort(key=lambda s: int(s.get('updated_at') or 0), reverse=True)
        if not a.full:
            print(f'   增量: 需拉 {len(to_pull)} 个新/更新会话 (已有 {len(pulled)} 个)')
        else:
            print(f'   全量: 拉 {len(to_pull)} 个会话')

        print('[4/4] 拉取消息 + 写 md...')
        index = load_index()
        new_max = max_ts
        ok, fail = 0, 0
        for i, s in enumerate(to_pull, 1):
            sid = s.get('session_id')
            title = s.get('title', '') or ''
            try:
                msgs = fetch_messages(page, sid)
                out = write_conversation_md(s, msgs)
                pulled.add(sid)
                upd = int(s.get('updated_at') or 0)
                if upd > new_max:
                    new_max = upd
                index[sid] = {
                    'title': sanitize(title),
                    'source': 'minimax',
                    'updated_at': upd,
                    'updated_at_fmt': fmt_ms(upd),
                    'msg_count': len(msgs),
                    'file': str(out.relative_to(CONVERSATIONS_ROOT)).replace('\\', '/'),
                }
                ok += 1
                if i % 5 == 0 or i == len(to_pull):
                    print(f'   [{i}/{len(to_pull)}] {sanitize(title)[:40]}  ({len(msgs)} 条消息)')
                    save_state({'pulled_session_ids': sorted(pulled), 'max_updated_at': new_max})
                    save_index(index)
                time.sleep(0.3)
            except Exception as e:
                fail += 1
                print(f'   ❌ [{i}/{len(to_pull)}] {sid} {sanitize(title)[:30]} 失败: {e}')

        save_state({'pulled_session_ids': sorted(pulled), 'max_updated_at': new_max})
        save_index(index)
        ctx.close()

    print()
    print(f'✅ 完成: 成功 {ok} / 失败 {fail} / 总会话 {len(convs)}')
    print(f'   输出目录: {CONVERSATIONS_ROOT}')
    print(f'   增量状态: {STATE_FILE}')
    print(f'   索引: {INDEX_FILE}')


if __name__ == '__main__':
    main()
