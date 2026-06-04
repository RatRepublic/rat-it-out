import asyncio
import os
import secrets
import time
from aiohttp import web
from db import get_conn

_SESSIONS: dict[str, float] = {}
_SESSION_TTL = 86400  # 24 hours

DASH_PASS = os.environ.get('DASHBOARD_PASSWORD', '')

_bot_ref  = None
_bot_loop = None

def set_bot_ref(bot, loop):
    global _bot_ref, _bot_loop
    _bot_ref  = bot
    _bot_loop = loop


def _check_auth(request: web.Request) -> bool:
    token = request.cookies.get('ds', '')
    exp   = _SESSIONS.get(token, 0)
    return bool(token) and time.time() < exp


def _new_session() -> str:
    token = secrets.token_hex(32)
    _SESSIONS[token] = time.time() + _SESSION_TTL
    now  = time.time()
    dead = [t for t, e in _SESSIONS.items() if e < now]
    for t in dead:
        del _SESSIONS[t]
    return token


# ── Pages ──────────────────────────────────────────────────────────────────────

async def handle_login(request: web.Request) -> web.Response:
    if _check_auth(request):
        raise web.HTTPFound('/dashboard')
    error = ''
    if request.method == 'POST':
        data = await request.post()
        if data.get('password') == DASH_PASS:
            token = _new_session()
            resp  = web.HTTPFound('/dashboard')
            resp.set_cookie('ds', token, max_age=_SESSION_TTL, httponly=True, samesite='Lax')
            return resp
        error = 'Wrong password'
    return web.Response(content_type='text/html', text=_login_html(error))


async def handle_logout(request: web.Request) -> web.Response:
    token = request.cookies.get('ds', '')
    _SESSIONS.pop(token, None)
    resp = web.HTTPFound('/')
    resp.del_cookie('ds')
    return resp


async def handle_dashboard(request: web.Request) -> web.Response:
    if not _check_auth(request):
        raise web.HTTPFound('/')
    return web.Response(content_type='text/html', text=_DASHBOARD_HTML)


async def handle_group(request: web.Request) -> web.Response:
    if not _check_auth(request):
        raise web.HTTPFound('/')
    gid = request.match_info['gid']
    return web.Response(content_type='text/html', text=_group_html(gid))


# ── JSON API ───────────────────────────────────────────────────────────────────

async def api_groups(request: web.Request) -> web.Response:
    if not _check_auth(request):
        return web.json_response({'error': 'Unauthorized'}, status=401)
    with get_conn() as c:
        rows = c.execute('''
            SELECT bg.group_id, bg.title, bg.username,
                   (SELECT COUNT(*) FROM group_messages gm WHERE gm.group_id = bg.group_id) AS msg_count,
                   (SELECT COUNT(*) FROM call_log cl WHERE cl.group_id = bg.group_id) AS call_count,
                   (SELECT ROUND(100.0 *
                        SUM(CASE WHEN cw.ath_mcap >= sc.call_mcap * 2 AND sc.call_mcap > 0 THEN 1 ELSE 0 END)
                        / NULLIF(COUNT(*), 0), 0)
                    FROM shadow_calls sc
                    LEFT JOIN call_watch cw ON cw.ca = sc.ca
                    WHERE sc.group_id = bg.group_id) AS hit_rate
            FROM bot_groups bg
            ORDER BY msg_count DESC
        ''').fetchall()
    return web.json_response([dict(r) for r in rows])


async def api_messages(request: web.Request) -> web.Response:
    if not _check_auth(request):
        return web.json_response({'error': 'Unauthorized'}, status=401)
    gid    = int(request.match_info['gid'])
    since  = int(request.rel_url.query.get('since', 0))
    offset = int(request.rel_url.query.get('offset', 0))
    with get_conn() as c:
        if since:
            rows = c.execute('''
                SELECT username, full_name, message, msg_date
                FROM group_messages WHERE group_id=? AND msg_date > ?
                ORDER BY msg_date ASC
            ''', (gid, since)).fetchall()
        else:
            rows = c.execute('''
                SELECT username, full_name, message, msg_date
                FROM group_messages WHERE group_id=?
                ORDER BY msg_date DESC LIMIT 50 OFFSET ?
            ''', (gid, offset)).fetchall()
    return web.json_response([dict(r) for r in rows])


async def api_calls(request: web.Request) -> web.Response:
    if not _check_auth(request):
        return web.json_response({'error': 'Unauthorized'}, status=401)
    gid    = int(request.match_info['gid'])
    since  = int(request.rel_url.query.get('since', 0))
    offset = int(request.rel_url.query.get('offset', 0))
    with get_conn() as c:
        if since:
            rows = c.execute('''
                SELECT ca, symbol, caller, called_at
                FROM call_log WHERE group_id=? AND called_at > ?
                ORDER BY called_at ASC
            ''', (gid, since)).fetchall()
        else:
            rows = c.execute('''
                SELECT ca, symbol, caller, called_at
                FROM call_log WHERE group_id=?
                ORDER BY called_at DESC LIMIT 50 OFFSET ?
            ''', (gid, offset)).fetchall()
    return web.json_response([dict(r) for r in rows])


async def api_shadow_calls(request: web.Request) -> web.Response:
    if not _check_auth(request):
        return web.json_response({'error': 'Unauthorized'}, status=401)
    gid    = int(request.match_info['gid'])
    since  = int(request.rel_url.query.get('since', 0))
    offset = int(request.rel_url.query.get('offset', 0))
    with get_conn() as c:
        if since:
            rows = c.execute('''
                SELECT sc.ca, sc.symbol, sc.caller, sc.call_mcap, sc.called_at, sc.scan_was_on,
                       CASE WHEN sc.call_mcap > 0 AND cw.ath_mcap > 0
                            THEN ROUND(cw.ath_mcap / sc.call_mcap, 2) ELSE 0 END AS multiplier
                FROM shadow_calls sc
                LEFT JOIN call_watch cw ON cw.ca = sc.ca
                WHERE sc.group_id=? AND sc.called_at > ?
                ORDER BY sc.called_at ASC
            ''', (gid, since)).fetchall()
        else:
            rows = c.execute('''
                SELECT sc.ca, sc.symbol, sc.caller, sc.call_mcap, sc.called_at, sc.scan_was_on,
                       CASE WHEN sc.call_mcap > 0 AND cw.ath_mcap > 0
                            THEN ROUND(cw.ath_mcap / sc.call_mcap, 2) ELSE 0 END AS multiplier
                FROM shadow_calls sc
                LEFT JOIN call_watch cw ON cw.ca = sc.ca
                WHERE sc.group_id=?
                ORDER BY sc.called_at DESC LIMIT 50 OFFSET ?
            ''', (gid, offset)).fetchall()
    return web.json_response([dict(r) for r in rows])


async def api_leaderboard(request: web.Request) -> web.Response:
    if not _check_auth(request):
        return web.json_response({'error': 'Unauthorized'}, status=401)
    gid = request.rel_url.query.get('group_id')
    gid = int(gid) if gid else None
    with get_conn() as c:
        rows = c.execute('''
            SELECT sc.caller,
                   COUNT(*) AS total_calls,
                   SUM(CASE WHEN cw.ath_mcap >= sc.call_mcap * 2 AND sc.call_mcap > 0 THEN 1 ELSE 0 END) AS hits,
                   ROUND(AVG(CASE WHEN sc.call_mcap > 0 AND cw.ath_mcap > 0
                                  THEN cw.ath_mcap / sc.call_mcap ELSE 0 END), 2) AS avg_mult
            FROM shadow_calls sc
            LEFT JOIN call_watch cw ON cw.ca = sc.ca
            WHERE (? IS NULL OR sc.group_id = ?)
            GROUP BY sc.caller
            ORDER BY hits DESC, total_calls DESC
        ''', (gid, gid)).fetchall()
    return web.json_response([dict(r) for r in rows])


async def handle_announce(request: web.Request) -> web.Response:
    if not _check_auth(request):
        raise web.HTTPFound('/')
    return web.Response(content_type='text/html', text=_ANNOUNCE_HTML)


async def api_announce(request: web.Request) -> web.Response:
    if not _check_auth(request):
        return web.json_response({'error': 'Unauthorized'}, status=401)
    data  = await request.json()
    text  = (data.get('text') or '').strip()
    image = (data.get('image') or '').strip() or None
    if not text:
        return web.json_response({'error': 'No text provided'}, status=400)
    if not _bot_ref or not _bot_loop:
        return web.json_response({'error': 'Bot not ready'}, status=503)

    with get_conn() as c:
        groups = [dict(r) for r in c.execute('SELECT group_id, title FROM bot_groups').fetchall()]

    async def _do():
        from telegram import LinkPreviewOptions
        lp   = LinkPreviewOptions(url=image, show_above_text=True) if image else LinkPreviewOptions(is_disabled=True)
        sent = failed = 0
        for g in groups:
            try:
                await _bot_ref.send_message(chat_id=g['group_id'], text=text,
                                            parse_mode='HTML', link_preview_options=lp)
                sent += 1
            except Exception:
                failed += 1
        return sent, failed

    fut             = asyncio.run_coroutine_threadsafe(_do(), _bot_loop)
    aio_loop        = asyncio.get_event_loop()
    sent, failed    = await aio_loop.run_in_executor(None, lambda: fut.result(timeout=120))
    return web.json_response({'sent': sent, 'failed': failed, 'total': len(groups)})


def setup_dashboard(app: web.Application):
    app.router.add_route('*', '/',                       handle_login)
    app.router.add_get('/logout',                        handle_logout)
    app.router.add_get('/dashboard',                     handle_dashboard)
    app.router.add_get('/group/{gid}',                   handle_group)
    app.router.add_get('/api/groups',                    api_groups)
    app.router.add_get('/api/group/{gid}/messages',       api_messages)
    app.router.add_get('/api/group/{gid}/calls',          api_calls)
    app.router.add_get('/api/group/{gid}/shadow-calls',   api_shadow_calls)
    app.router.add_get('/api/leaderboard',                api_leaderboard)
    app.router.add_get('/announce',                       handle_announce)
    app.router.add_post('/api/announce',                  api_announce)


# ── HTML ───────────────────────────────────────────────────────────────────────

def _login_html(error=''):
    err_block = f'<div class="error">{error}</div>' if error else ''
    return f'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ratitout — Login</title>
<style>
*,*::before,*::after{{box-sizing:border-box;margin:0;padding:0}}
:root{{--bg:#080808;--s:#111;--b:rgba(255,255,255,.07);--t:#fff;--d:rgba(255,255,255,.35);--a:#C8E030}}
body{{background:var(--bg);color:var(--t);font-family:system-ui,sans-serif;display:flex;align-items:center;justify-content:center;min-height:100vh}}
.card{{background:var(--s);border:1px solid var(--b);border-radius:16px;padding:40px 36px;width:100%;max-width:340px}}
h1{{font-size:1.2rem;letter-spacing:.08em;margin-bottom:4px}}
.sub{{font-size:.68rem;color:var(--d);letter-spacing:.1em;margin-bottom:28px}}
input{{width:100%;background:#161616;border:1px solid var(--b);border-radius:8px;color:var(--t);font-size:.9rem;padding:11px 14px;outline:none;font-family:inherit;transition:border-color .15s}}
input:focus{{border-color:rgba(200,224,48,.4)}}
button{{width:100%;margin-top:12px;background:var(--a);color:#0a0a0a;border:none;border-radius:10px;padding:13px;font-size:.88rem;font-weight:700;cursor:pointer;transition:opacity .15s}}
button:hover{{opacity:.9}}
.error{{color:#ff8080;font-size:.75rem;margin-top:10px;text-align:center}}
</style>
</head>
<body>
<div class="card">
  <h1>🐀 ratitout</h1>
  <div class="sub">ADMIN DASHBOARD</div>
  <form method="POST" action="/">
    <input type="password" name="password" placeholder="Password" autofocus>
    <button type="submit">Login</button>
  </form>
  {err_block}
</div>
</body>
</html>'''


_DASHBOARD_HTML = '''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ratitout — Dashboard</title>
<style>
*,*::before,*::after{box-sizing:border-box;margin:0;padding:0}
:root{--bg:#080808;--s:#111;--s2:#161616;--b:rgba(255,255,255,.07);--bh:rgba(255,255,255,.15);--t:#fff;--d:rgba(255,255,255,.35);--a:#C8E030}
body{background:var(--bg);color:var(--t);font-family:system-ui,sans-serif}
.topbar{display:flex;align-items:center;justify-content:space-between;padding:16px 24px;border-bottom:1px solid var(--b)}
.topbar h1{font-size:.95rem;letter-spacing:.08em}
.logout{color:var(--d);font-size:.75rem;text-decoration:none}
.logout:hover{color:var(--a)}
.content{padding:24px;max-width:1000px;margin:0 auto}
.section-title{font-size:.65rem;color:var(--d);letter-spacing:.1em;text-transform:uppercase;margin-bottom:16px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:12px}
.card{background:var(--s);border:1px solid var(--b);border-radius:12px;padding:18px 20px;cursor:pointer;text-decoration:none;color:var(--t);transition:border-color .15s,background .15s;display:block}
.card:hover{border-color:var(--bh);background:var(--s2)}
.card-title{font-size:.9rem;font-weight:600;margin-bottom:12px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.stats{display:flex;gap:18px}
.stat{font-size:.68rem;color:var(--d)}
.stat b{color:var(--a);font-size:.95rem;display:block;margin-bottom:2px}
.empty{color:var(--d);font-size:.85rem;padding:60px 0;text-align:center}
.section-title{font-size:.65rem;color:var(--d);letter-spacing:.1em;text-transform:uppercase;margin-bottom:16px;margin-top:32px}
.section-title:first-child{margin-top:0}
.card-top{display:flex;justify-content:space-between;align-items:flex-start;margin-bottom:12px}
.card-title{font-size:.9rem;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;flex:1;min-width:0}
.hit-badge{font-size:.68rem;font-weight:700;color:#7EE83A;background:rgba(126,232,58,.12);border-radius:6px;padding:3px 8px;white-space:nowrap;flex-shrink:0;margin-left:8px}
.hit-badge.dim{color:var(--d);background:transparent}
</style>
</head>
<body>
<div class="topbar">
  <h1>🐀 ratitout — Groups</h1>
  <div style="display:flex;align-items:center;gap:16px">
    <a href="/announce" class="logout">📢 Announce</a>
    <a href="/logout" class="logout">Logout</a>
  </div>
</div>
<div class="content">
  <div id="grid"></div>
</div>
<script>
function esc(s){return String(s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')}
function cardHtml(g){
  const hr=g.hit_rate!=null?g.hit_rate+'%':null;
  const badge=hr?`<span class="hit-badge">${hr}</span>`:`<span class="hit-badge dim">—</span>`;
  return`<a class="card" href="/group/${g.group_id}">
    <div class="card-top"><div class="card-title">${esc(g.title)}</div>${badge}</div>
    <div class="stats">
      <div class="stat"><b>${g.msg_count}</b>messages</div>
      <div class="stat"><b>${g.call_count}</b>calls</div>
    </div>
  </a>`;
}
fetch('/api/groups').then(r=>r.json()).then(groups=>{
  const el=document.getElementById('grid');
  if(!groups.length){el.innerHTML='<div class="empty">No groups yet.</div>';return}
  const pub=groups.filter(g=>g.username);
  const priv=groups.filter(g=>!g.username);
  let html='';
  if(pub.length) html+=`<div class="section-title">🌐 Public Groups</div><div class="grid">${pub.map(cardHtml).join('')}</div>`;
  if(priv.length)html+=`<div class="section-title">🔒 Private Groups</div><div class="grid">${priv.map(cardHtml).join('')}</div>`;
  el.innerHTML=html;
});
</script>
</body>
</html>'''


_ANNOUNCE_HTML = '''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ratitout — Announce</title>
<style>
*,*::before,*::after{box-sizing:border-box;margin:0;padding:0}
:root{--bg:#080808;--s:#111;--s2:#161616;--b:rgba(255,255,255,.07);--t:#fff;--d:rgba(255,255,255,.35);--a:#C8E030}
body{background:var(--bg);color:var(--t);font-family:system-ui,sans-serif}
.topbar{display:flex;align-items:center;gap:14px;padding:16px 24px;border-bottom:1px solid var(--b)}
.back{color:var(--d);text-decoration:none;font-size:.85rem;flex-shrink:0}
.back:hover{color:var(--a)}
.topbar h1{font-size:.95rem;letter-spacing:.06em}
.content{padding:32px 24px;max-width:640px}
label{display:block;font-size:.68rem;color:var(--d);letter-spacing:.1em;text-transform:uppercase;margin-bottom:8px}
textarea,input[type=text]{width:100%;background:#161616;border:1px solid var(--b);border-radius:8px;color:var(--t);font-size:.88rem;padding:11px 14px;outline:none;font-family:monospace;transition:border-color .15s;resize:vertical}
textarea{min-height:180px}
textarea:focus,input[type=text]:focus{border-color:rgba(200,224,48,.4)}
.field{margin-bottom:20px}
.hint{font-size:.7rem;color:var(--d);margin-top:6px}
.btn{margin-top:8px;background:var(--a);color:#0a0a0a;border:none;border-radius:10px;padding:13px 28px;font-size:.88rem;font-weight:700;cursor:pointer;transition:opacity .15s}
.btn:hover{opacity:.9}
.btn:disabled{opacity:.4;cursor:not-allowed}
.result{margin-top:20px;font-size:.85rem;padding:14px 18px;border-radius:8px;display:none}
.result.ok{background:rgba(126,232,58,.1);border:1px solid rgba(126,232,58,.2);color:#7EE83A}
.result.err{background:rgba(224,64,64,.1);border:1px solid rgba(224,64,64,.2);color:#e04040}
.group-count{font-size:.75rem;color:var(--d);margin-bottom:24px}
</style>
</head>
<body>
<div class="topbar">
  <a href="/dashboard" class="back">← Back</a>
  <h1>📢 Send Announcement</h1>
</div>
<div class="content">
  <div id="gcount" class="group-count">Loading group count…</div>
  <div class="field">
    <label>Message (HTML supported)</label>
    <textarea id="msg" placeholder="e.g. 🚨 <b>Announcement</b> — something important…"></textarea>
    <div class="hint">Supports HTML tags: &lt;b&gt;, &lt;i&gt;, &lt;code&gt;, &lt;a href="…"&gt;</div>
  </div>
  <div class="field">
    <label>Image URL <span style="font-weight:400;text-transform:none">(optional — shown as preview above message)</span></label>
    <input type="text" id="img" placeholder="https://…">
  </div>
  <button class="btn" id="send-btn" onclick="send()">Send to All Groups</button>
  <div class="result" id="result"></div>
</div>
<script>
fetch('/api/groups').then(r=>r.json()).then(gs=>{
  document.getElementById('gcount').textContent='Will send to '+gs.length+' group'+(gs.length===1?'':'s');
});

async function send(){
  const msg=document.getElementById('msg').value.trim();
  const img=document.getElementById('img').value.trim();
  const btn=document.getElementById('send-btn');
  const res=document.getElementById('result');
  if(!msg){res.className='result err';res.style.display='block';res.textContent='Message cannot be empty.';return}
  btn.disabled=true;btn.textContent='Sending…';
  res.style.display='none';
  try{
    const r=await fetch('/api/announce',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text:msg,image:img||null})});
    const d=await r.json();
    if(!r.ok)throw new Error(d.error||'Error');
    res.className='result ok';
    res.textContent='✅ Sent to '+d.sent+' group'+(d.sent===1?'':'s')+(d.failed?' ('+d.failed+' failed)':'')+'.'
  }catch(e){
    res.className='result err';res.textContent='❌ '+e.message;
  }finally{
    res.style.display='block';
    btn.disabled=false;btn.textContent='Send to All Groups';
  }
}
</script>
</body>
</html>'''


def _group_html(gid):
    return f'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ratitout — Group</title>
<style>
*,*::before,*::after{{box-sizing:border-box;margin:0;padding:0}}
:root{{--bg:#080808;--s:#111;--s2:#161616;--b:rgba(255,255,255,.07);--bh:rgba(255,255,255,.15);--t:#fff;--d:rgba(255,255,255,.35);--a:#C8E030}}
body{{background:var(--bg);color:var(--t);font-family:system-ui,sans-serif}}
.topbar{{display:flex;align-items:center;gap:14px;padding:16px 24px;border-bottom:1px solid var(--b)}}
.back{{color:var(--d);text-decoration:none;font-size:.85rem;flex-shrink:0}}
.back:hover{{color:var(--a)}}
.topbar h1{{font-size:.95rem;letter-spacing:.06em;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
.tabs{{display:flex;border-bottom:1px solid var(--b);padding:0 24px}}
.tab{{padding:12px 18px;font-size:.82rem;cursor:pointer;color:var(--d);border-bottom:2px solid transparent;margin-bottom:-1px;transition:all .15s;user-select:none}}
.tab.active{{color:var(--a);border-bottom-color:var(--a)}}
.tab:hover{{color:var(--t)}}
.content{{padding:0 24px 40px;max-width:820px}}

.msg{{padding:10px 0;border-bottom:1px solid var(--b)}}
.msg-header{{display:flex;align-items:baseline;gap:8px;margin-bottom:4px}}
.msg-name{{font-size:.78rem;font-weight:600;color:var(--a)}}
.msg-time{{font-size:.65rem;color:var(--d)}}
.msg-text{{font-size:.84rem;color:rgba(255,255,255,.8);line-height:1.55;word-break:break-word;white-space:pre-wrap}}

.call{{display:grid;grid-template-columns:60px 1fr auto auto;align-items:center;gap:12px;padding:10px 0;border-bottom:1px solid var(--b)}}
.call-sym{{font-size:.72rem;color:var(--d);font-weight:600}}
.call-ca{{font-family:monospace;font-size:.78rem;color:var(--a);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;cursor:pointer}}
.call-ca:hover{{text-decoration:underline}}
.call-caller{{font-size:.73rem;color:var(--d);white-space:nowrap}}
.call-time{{font-size:.68rem;color:rgba(255,255,255,.2);white-space:nowrap}}

.load-more{{margin-top:18px;background:transparent;border:1px solid var(--b);color:var(--d);padding:9px 22px;border-radius:8px;cursor:pointer;font-size:.75rem;transition:all .15s}}
.load-more:hover{{border-color:var(--a);color:var(--a)}}
.empty{{color:var(--d);font-size:.83rem;padding:48px 0;text-align:center}}
.an-title{{font-size:.72rem;color:var(--d);letter-spacing:.1em;text-transform:uppercase;padding:22px 0 10px}}
.lb{{background:var(--s);border:1px solid var(--b);border-radius:10px;overflow:hidden}}
.lb-row{{display:grid;grid-template-columns:32px 1fr 60px 80px 80px 80px;gap:8px;padding:10px 14px;border-bottom:1px solid var(--b);font-size:.78rem;align-items:center}}
.lb-head{{font-size:.65rem;color:var(--d);letter-spacing:.06em}}
.lb-row:last-child{{border-bottom:none}}
.rank{{color:var(--d);font-weight:600}}
.lb-caller{{color:var(--a);font-weight:600}}
.hit-good{{color:#7EE83A}}
.hit-ok{{color:#C8E030}}
.hit-bad{{color:rgba(255,255,255,.35)}}
.mult-great{{color:#7EE83A;font-weight:700}}
.mult-good{{color:#C8E030}}
.sc-table{{background:var(--s);border:1px solid var(--b);border-radius:10px;overflow:hidden}}
.sc-row{{display:grid;grid-template-columns:55px 110px 1fr 80px 70px 50px 130px;gap:8px;padding:10px 14px;border-bottom:1px solid var(--b);font-size:.75rem;align-items:center}}
.sc-head{{font-size:.63rem;color:var(--d);letter-spacing:.06em}}
.sc-row:last-child{{border-bottom:none}}
.sc-sym{{color:var(--d);font-weight:600}}
.sc-caller{{color:rgba(255,255,255,.6)}}
.sc-mc{{color:rgba(255,255,255,.5)}}
.badge{{font-size:.6rem;font-weight:700;padding:2px 6px;border-radius:4px}}
.badge-on{{background:rgba(126,232,58,.15);color:#7EE83A}}
.badge-off{{background:rgba(255,255,255,.06);color:rgba(255,255,255,.3)}}
</style>
</head>
<body>
<div class="topbar">
  <a href="/dashboard" class="back">← Back</a>
  <h1 id="gtitle">Loading...</h1>
</div>
<div class="tabs">
  <div class="tab active" id="tab-chats"     onclick="switchTab('chats')">💬 Chats</div>
  <div class="tab"        id="tab-calls"     onclick="switchTab('calls')">📡 Calls</div>
  <div class="tab"        id="tab-analytics" onclick="switchTab('analytics')">📊 Analytics</div>
</div>
<div class="content" id="content"></div>

<script>
const GID={gid};
let tab='chats',offsets={{chats:0,calls:0}},busy=false;
let newestTs={{chats:0,calls:0,shadow:0}};
let shadowRows=[];

fetch('/api/groups').then(r=>r.json()).then(gs=>{{
  const g=gs.find(x=>x.group_id==GID);
  if(g)document.getElementById('gtitle').textContent=g.title;
}});

function switchTab(t){{
  tab=t;
  ['chats','calls','analytics'].forEach(id=>{{
    document.getElementById('tab-'+id).classList.toggle('active',t===id);
  }});
  document.getElementById('content').innerHTML='';
  if(t==='analytics'){{
    loadAnalytics();
  }}else{{
    offsets[t]=offsets[t]||0;
    load();
  }}
}}

function load(){{
  if(busy)return;
  busy=true;
  const url=tab==='chats'
    ?`/api/group/${{GID}}/messages?offset=${{offsets.chats}}`
    :`/api/group/${{GID}}/calls?offset=${{offsets.calls}}`;
  fetch(url).then(r=>r.json()).then(rows=>{{
    busy=false;
    const el=document.getElementById('content');
    const btn=el.querySelector('.load-more');
    if(btn)btn.remove();
    if(!rows.length&&offsets[tab]===0){{el.innerHTML='<div class="empty">Nothing here yet.</div>';return}}
    if(tab==='chats'){{
      offsets.chats+=rows.length;
      if(rows.length)newestTs.chats=Math.max(newestTs.chats,...rows.map(r=>r.msg_date));
      el.insertAdjacentHTML('beforeend',rows.map(m=>msgHtml(m)).join(''));
    }}else{{
      offsets.calls+=rows.length;
      if(rows.length)newestTs.calls=Math.max(newestTs.calls,...rows.map(r=>r.called_at));
      el.insertAdjacentHTML('beforeend',rows.map(r=>callHtml(r)).join(''));
    }}
    if(rows.length===50)el.insertAdjacentHTML('beforeend','<button class="load-more" onclick="load()">Load more</button>');
  }});
}}

function loadAnalytics(){{
  const el=document.getElementById('content');
  el.innerHTML='<div id="lb-wrap"></div><div id="sc-wrap"></div>';
  fetch(`/api/leaderboard?group_id=${{GID}}`).then(r=>r.json()).then(rows=>{{
    document.getElementById('lb-wrap').innerHTML=lbHtml(rows);
  }});
  fetch(`/api/group/${{GID}}/shadow-calls?offset=0`).then(r=>r.json()).then(rows=>{{
    shadowRows=rows;
    if(rows.length)newestTs.shadow=Math.max(...rows.map(r=>r.called_at));
    document.getElementById('sc-wrap').innerHTML=shadowTableHtml(rows,rows.length===50);
  }});
}}

function loadMoreShadow(){{
  fetch(`/api/group/${{GID}}/shadow-calls?offset=${{shadowRows.length}}`).then(r=>r.json()).then(rows=>{{
    if(!rows.length)return;
    shadowRows=shadowRows.concat(rows);
    document.getElementById('sc-wrap').innerHTML=shadowTableHtml(shadowRows,rows.length===50);
  }});
}}

function poll(){{
  if(tab==='analytics'){{
    if(!newestTs.shadow)return;
    fetch(`/api/group/${{GID}}/shadow-calls?since=${{newestTs.shadow}}`).then(r=>r.json()).then(rows=>{{
      if(!rows.length)return;
      newestTs.shadow=Math.max(...rows.map(r=>r.called_at));
      shadowRows=rows.concat(shadowRows);
      document.getElementById('sc-wrap').innerHTML=shadowTableHtml(shadowRows,shadowRows.length%50===0&&shadowRows.length>0);
      fetch(`/api/leaderboard?group_id=${{GID}}`).then(r=>r.json()).then(lb=>{{
        document.getElementById('lb-wrap').innerHTML=lbHtml(lb);
      }});
    }});
    return;
  }}
  const tsKey=tab==='chats'?'chats':'calls';
  if(!newestTs[tsKey])return;
  const url=tab==='chats'
    ?`/api/group/${{GID}}/messages?since=${{newestTs.chats}}`
    :`/api/group/${{GID}}/calls?since=${{newestTs.calls}}`;
  fetch(url).then(r=>r.json()).then(rows=>{{
    if(!rows.length)return;
    const el=document.getElementById('content');
    const empty=el.querySelector('.empty');
    if(empty)empty.remove();
    if(tab==='chats'){{
      newestTs.chats=Math.max(...rows.map(r=>r.msg_date));
      offsets.chats+=rows.length;
      el.insertAdjacentHTML('afterbegin',rows.map(m=>msgHtml(m)).join(''));
    }}else{{
      newestTs.calls=Math.max(...rows.map(r=>r.called_at));
      offsets.calls+=rows.length;
      el.insertAdjacentHTML('afterbegin',rows.map(r=>callHtml(r)).join(''));
    }}
  }});
}}

function lbHtml(rows){{
  if(!rows.length)return'<div class="empty">No data yet.</div>';
  const head='<div class="an-title">🏆 Caller Leaderboard</div><div class="lb"><div class="lb-row lb-head"><span>#</span><span>Caller</span><span>Calls</span><span>Hits (2x+)</span><span>Hit Rate</span><span>Avg Mult</span></div>';
  const body=rows.map((r,i)=>`<div class="lb-row"><span class="rank">${{i+1}}</span><span class="lb-caller">${{esc(r.caller)}}</span><span>${{r.total_calls}}</span><span>${{r.hits}}</span><span class="${{hitClass(r.hits,r.total_calls)}}">${{pct(r.hits,r.total_calls)}}</span><span>${{r.avg_mult||0}}x</span></div>`).join('');
  return head+body+'</div>';
}}

function shadowTableHtml(rows,hasMore){{
  if(!rows.length)return'<div class="empty">No shadow calls yet.</div>';
  const head='<div class="an-title" style="margin-top:28px">📡 Shadow Calls</div><div class="sc-table"><div class="sc-row sc-head"><span>Symbol</span><span>CA</span><span>Caller</span><span>Call MC</span><span>ATH Mult</span><span>Scan</span><span>Time</span></div>';
  const body=rows.map(r=>`<div class="sc-row"><span class="sc-sym">${{esc(r.symbol||'?')}}</span><span class="call-ca" onclick="copy(this,'${{r.ca}}')">${{r.ca.slice(0,8)}}…</span><span class="sc-caller">${{esc(r.caller)}}</span><span class="sc-mc">${{fmtMc(r.call_mcap)}}</span><span class="${{multClass(r.multiplier)}}">${{r.multiplier||0}}x</span><span class="badge ${{r.scan_was_on?'badge-on':'badge-off'}}">${{r.scan_was_on?'ON':'OFF'}}</span><span class="call-time">${{fmt(r.called_at)}}</span></div>`).join('');
  const footer=hasMore?'<button class="load-more" onclick="loadMoreShadow()">Load more</button>':'';
  return head+body+'</div>'+footer;
}}

function hitClass(h,t){{return h/t>=.3?'hit-good':h/t>=.1?'hit-ok':'hit-bad'}}
function multClass(m){{return m>=5?'mult-great':m>=2?'mult-good':''}}
function pct(h,t){{return t?Math.round(h/t*100)+'%':'0%'}}
function fmtMc(v){{
  if(!v)return'—';
  if(v>=1e9)return'$'+(v/1e9).toFixed(1)+'B';
  if(v>=1e6)return'$'+(v/1e6).toFixed(1)+'M';
  if(v>=1e3)return'$'+(v/1e3).toFixed(1)+'K';
  return'$'+Math.round(v);
}}

function msgHtml(m){{
  return`<div class="msg"><div class="msg-header"><span class="msg-name">${{esc(m.username||m.full_name||'Unknown')}}</span><span class="msg-time">${{fmt(m.msg_date)}}</span></div><div class="msg-text">${{esc(m.message)}}</div></div>`;
}}
function callHtml(r){{
  return`<div class="call"><span class="call-sym">${{esc(r.symbol)}}</span><span class="call-ca" onclick="copy(this,'${{r.ca}}')">${{r.ca}}</span><span class="call-caller">@${{esc(r.caller)}}</span><span class="call-time">${{fmt(r.called_at)}}</span></div>`;
}}

function copy(el,ca){{
  navigator.clipboard.writeText(ca);
  const orig=el.textContent;el.textContent='Copied!';
  setTimeout(()=>el.textContent=orig,1200);
}}
function fmt(ts){{return new Date(ts*1000).toLocaleString()}}
function esc(s){{return String(s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')}}

load();
setInterval(poll,1000);
</script>
</body>
</html>'''
