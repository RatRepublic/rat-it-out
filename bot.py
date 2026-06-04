import asyncio
import html
import httpx
import json
import logging
import os
import re
import time
from datetime import datetime, timezone, timedelta
from aiohttp import web
from dotenv import load_dotenv
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, BotCommand, ChatMember, LinkPreviewOptions
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    MessageHandler, filters, ContextTypes, ChatMemberHandler,
)
from telegram.error import TelegramError

from db import Database
from caller import find_ca, find_symbol, search_by_symbol, fetch_pair, fetch_pumpfun_mcap, fetch_rug, fetch_holders, fetch_ath, fetch_orders, fetch_ad, fetch_pairs_batch, fetch_top_holders_detail, fetch_holder_count, build_call, build_trade_links, _usd, _em, _rank_em, _wallet_emoji
from pnl import generate_pnl_image, generate_group_pnl_image
from kols import KOL_WALLETS

load_dotenv()
BOT_TOKEN   = os.environ['BOT_TOKEN']
BOT_API_KEY = os.environ.get('BOT_API_KEY', '')
MAX_LEVELS  = 10

logging.basicConfig(
    format='%(asctime)s %(levelname)s %(message)s',
    level=logging.INFO
)
logger = logging.getLogger(__name__)

db = Database()
app_ref = None


# ── Helpers ─────────────────────────────────────────────────────────────────

def lvl_label(names: dict, level: int) -> str:
    return names.get(level, f'Level {level}')


# ── Keyboards ──────────────────────────────────────────────────────────────

def main_menu_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton('📤  Send Message',       callback_data='send:start')],
        [InlineKeyboardButton('➕  Add Group to Level', callback_data='add:start')],
        [InlineKeyboardButton('📋  My Groups',          callback_data='mygroups')],
        [InlineKeyboardButton('✏️  Manage Levels',      callback_data='levels')],
        [InlineKeyboardButton('♻️  Reclaim your SOL',   url='https://ratrepublic.fun/cleanup')],
        [
            InlineKeyboardButton('🐀  Rat Republic', url='https://ratrepublic.fun'),
            InlineKeyboardButton('❓  How to use',   url='https://ratrepublic.fun/docs#rat-it-out'),
        ],
    ])

def level_kb(prefix, names=None, show=5):
    names = names or {}
    rows = [[InlineKeyboardButton('📡  Send to All', callback_data=f'{prefix}:0')]]
    row = []
    for i in range(1, show + 1):
        row.append(InlineKeyboardButton(lvl_label(names, i), callback_data=f'{prefix}:{i}'))
        if len(row) == 3:
            rows.append(row); row = []
    if row:
        rows.append(row)
    if show < MAX_LEVELS:
        rows.append([InlineKeyboardButton(
            '➕  Show all levels',
            callback_data=f'{prefix}_more:{MAX_LEVELS}'
        )])
    rows.append([InlineKeyboardButton('🔙  Back', callback_data='main')])
    return InlineKeyboardMarkup(rows)


def lvl_more_kb(names: dict, sender_id: int, hide: bool = False) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton('📡  Send to All', callback_data=f'lvl_more:{sender_id}:0')]]
    row = []
    for i in range(1, MAX_LEVELS + 1):
        label = f'Level {i}' if hide else lvl_label(names, i)
        row.append(InlineKeyboardButton(label, callback_data=f'lvl_more:{sender_id}:{i}'))
        if len(row) == 3:
            rows.append(row); row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton('✅  Done', callback_data=f'lvl_done:{sender_id}')])
    return InlineKeyboardMarkup(rows)


def _dedup_groups(groups: list) -> list:
    seen, result = set(), []
    for g in groups:
        if g['group_id'] not in seen:
            seen.add(g['group_id'])
            result.append(g)
    return result

def back_kb(dest):
    return InlineKeyboardMarkup([[InlineKeyboardButton('🔙  Back', callback_data=dest)]])

async def _require_private(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> bool:
    if update.message.chat.type == 'private':
        return True
    await update.message.reply_text(
        '👋 Please DM me to use this bot.',
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton('Open DM', url=f'https://t.me/{ctx.bot.username}?start=start')
        ]])
    )
    return False

def trade_kb(links: dict) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(name, url=url)
        for name, url in links.items()
    ]])

async def _noop():
    return None


def _save_call(user_id: int, level: int, user_data: dict, groups: list | None = None):
    ca = user_data.get('pending_ca')
    if not ca:
        return
    now    = int(time.time())
    symbol = user_data.get('pending_symbol', '?')
    caller = user_data.get('pending_mention', '')
    mcap   = user_data.get('pending_call_mcap', 0.0)
    pair_addr = user_data.get('pending_pair_addr', '')
    db.save_call(
        user_id, ca, level,
        symbol,
        user_data.get('pending_name', 'Unknown'),
        mcap,
        user_data.get('pending_call_price', 0.0),
        pair_addr,
        caller,
        now,
    )
    if groups:
        group_ids = [g['group_id'] for g in groups]
        db.log_call_to_groups(user_id, ca, group_ids, symbol, caller, mcap, pair_addr, now)
    dex_paid    = bool(user_data.get('pending_dex_paid', False))
    boost_count = int(user_data.get('pending_boost_count', 0))
    migrated    = int(user_data.get('pending_migrated', 0))
    db.upsert_call_watch(ca, dex_paid, boost_count, call_mcap=mcap, migrated=migrated)


def _record_group_call(user_id: int, ca: str, call_pair: str, pair: dict, mention: str, group_id: int, mcap_override: float | None = None):
    token_r = pair.get('baseToken') or {}
    info_r  = pair.get('info') or {}
    bsts_r  = pair.get('boosts') or {}
    bcnt_r  = int(bsts_r.get('active', 0))
    mcap_r  = mcap_override if mcap_override else float(pair.get('marketCap') or pair.get('fdv') or 0)
    symbol_r = token_r.get('symbol', '?')
    now_r   = int(time.time())
    db.log_call_to_groups(user_id, ca, [group_id], symbol_r, mention, mcap_r, call_pair, now_r)
    db.log_shadow_call(ca, group_id, user_id, mention, symbol_r, mcap_r, call_pair, now_r, scan_was_on=1)
    migrated_r = int(ca.lower().endswith('pump') and (pair.get('dexId') or '').lower() not in ('pumpfun', 'pump_fun', 'pump-fun', ''))
    db.upsert_call_watch(ca, bool(info_r.get('header') or info_r.get('description')) or bcnt_r > 0, bcnt_r, call_mcap=mcap_r, migrated=migrated_r)


async def _shadow_log(ca: str, group_id: int, user_id: int, mention: str, called_at: float):
    try:
        pair = await fetch_pair(ca)
        if not pair:
            return
        token_r = pair.get('baseToken') or {}
        db.log_shadow_call(
            ca, group_id, user_id, mention,
            token_r.get('symbol', '?'),
            float(pair.get('marketCap') or pair.get('fdv') or 0),
            pair.get('pairAddress', ''),
            int(called_at), scan_was_on=0
        )
    except Exception:
        pass


def levels_kb(names: dict, hide: bool = False):
    rows, row = [], []
    for i in range(1, MAX_LEVELS + 1):
        row.append(InlineKeyboardButton(f'✏️  {lvl_label(names, i)}', callback_data=f'rename_lvl:{i}'))
        if len(row) == 2:
            rows.append(row); row = []
    if row:
        rows.append(row)
    toggle = f'Hide level names in group: {"🟢 ON" if hide else "🔴 OFF"}'
    rows.append([InlineKeyboardButton(toggle, callback_data='toggle_hide_levels')])
    rows.append([InlineKeyboardButton('🔙  Back', callback_data='main')])
    return InlineKeyboardMarkup(rows)


# ── Commands ────────────────────────────────────────────────────────────────

HEADER_IMAGE = 'header.png'

_START_TEXT = (
    '<tg-emoji emoji-id="6323200468356964397">🐀</tg-emoji> <b>Rat it Out</b>\n\n'
    'Add your groups to levels, then blast messages to all groups in a level at once.'
)

async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await _require_private(update, ctx): return
    ctx.user_data.clear()

    # Deep-link: /start cast_<CA>
    if ctx.args and ctx.args[0].startswith('cast_'):
        ca      = ctx.args[0][5:]
        user    = update.message.from_user
        mention = f'@{user.username}' if user.username else user.full_name
        ctx.user_data['flow']              = 'cast'
        ctx.user_data['pending_ts']        = int(time.time())
        ctx.user_data['pending_ca']        = ca
        ctx.user_data['pending_narrative'] = ''
        ctx.user_data['pending_mention']   = mention
        names = db.get_level_names(update.message.from_user.id)
        await update.message.reply_text(
            f'{_em("broadcast","📡")} Choose a level to broadcast to:',
            reply_markup=level_kb('cast_lvl', names),
            parse_mode='HTML',
        )
        return

    if HEADER_IMAGE:
        if os.path.isfile(HEADER_IMAGE):
            with open(HEADER_IMAGE, 'rb') as f:
                await update.message.reply_photo(photo=f)
        else:
            await update.message.reply_photo(photo=HEADER_IMAGE)
    await update.message.reply_text(
        _START_TEXT, reply_markup=main_menu_kb(), parse_mode='HTML'
    )

_ROW  = '<tg-emoji emoji-id="6059753926108914247">🔹</tg-emoji>'
_END  = '<tg-emoji emoji-id="6062087188567301883">⚙️</tg-emoji>'
_CAST = '<tg-emoji emoji-id="6060113264547734991">📡</tg-emoji>'

_HELP_TEXT = (
    '<b>Token Commands</b>\n'
    f'{_ROW} /p — Token market stats\n'
    f'{_ROW} /th — Top 10 holders &amp; portfolio\n'
    f'{_ROW} /dp — DEX orders for a token\n'
    f'{_ROW} /soc — Token socials &amp; banner\n'
    f'{_ROW} /pnl — Post a PNL card\n'
    f'{_ROW} /og — Search OG tokens by name or ticker\n'
    f'{_END} /cto — Solana CTO tokens in the past 24h\n'
    '\n'
    '<b>Broadcast Commands</b>\n'
    f'{_ROW} /send — Send to a level (with picker)\n'
    f'{_ROW} /lvl0 — Broadcast CA or text to all levels\n'
    f'{_END} /lvl1 … /lvl10 — Broadcast CA or text to a specific level\n'
    '\n'
    '<b>Group Commands</b>\n'
    f'{_ROW} /lb — Group call leaderboard\n'
    f'{_ROW} /gpnl — Group PnL leaderboard\n'
    f'{_ROW} /commands on — Enable all bot commands in this group\n'
    f'{_END} /commands off — Pure broadcast mode (broadcasts still work)\n'
    '\n'
    '<b>Setup Commands</b>\n'
    f'{_ROW} /start — Main menu\n'
    f'{_ROW} /add — Add a group to a level\n'
    f'{_ROW} /groups — View &amp; manage your groups\n'
    f'{_ROW} /levels — Rename your levels &amp; manage name visibility\n'
    f'{_END} /help — Show this help\n'
    '\n'
    '<i>Add the bot as admin in your groups, then use /add to assign them to levels.</i>'
)

async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(_HELP_TEXT, parse_mode='HTML')

async def cmd_send(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await _require_private(update, ctx): return
    ctx.user_data.clear()
    ctx.user_data['flow'] = 'send'
    names = db.get_level_names(update.message.from_user.id)
    await update.message.reply_text(
        '📤 *Send Message*\n\nChoose the level to broadcast to:',
        reply_markup=level_kb('send_lvl', names),
        parse_mode='Markdown'
    )

async def cmd_add(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await _require_private(update, ctx): return
    ctx.user_data.clear()
    ctx.user_data['flow'] = 'add'
    names = db.get_level_names(update.message.from_user.id)
    await update.message.reply_text(
        '➕ *Add Group to Level*\n\nChoose a level:',
        reply_markup=level_kb('add_lvl', names),
        parse_mode='Markdown'
    )

async def cmd_groups(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await _require_private(update, ctx): return
    user_id = update.message.from_user.id
    groups  = db.get_all_groups(user_id)
    names   = db.get_level_names(user_id)

    if not groups:
        await update.message.reply_text(
            '📋 *My Groups*\n\nYou haven\'t added any groups yet.',
            reply_markup=back_kb('main'),
            parse_mode='Markdown'
        )
        return

    by_level = {}
    for g in groups:
        by_level.setdefault(g['level'], []).append(g)

    text = '📋 *My Groups*\n\n'
    for lvl in sorted(by_level):
        text += f'*{lvl_label(names, lvl)}:*\n'
        for g in by_level[lvl]:
            text += f'  • {g["title"]}\n'
        text += '\n'

    buttons = [
        [InlineKeyboardButton(
            f'{g["title"]}  ({lvl_label(names, g["level"])})',
            callback_data=f'group_action:{g["id"]}'
        )]
        for g in groups
    ]
    buttons.append([InlineKeyboardButton('🔙  Back', callback_data='main')])
    await update.message.reply_text(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode='Markdown')

async def cmd_levels(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await _require_private(update, ctx): return
    ctx.user_data.clear()
    user_id = update.message.from_user.id
    names = db.get_level_names(user_id)
    hide  = db.get_hide_level_names(user_id)
    await update.message.reply_text(
        '✏️ *Manage Levels*\n\nTap a level to rename it:',
        reply_markup=levels_kb(names, hide),
        parse_mode='Markdown'
    )



def _ts_ago(ts_ms: int) -> str:
    secs = int(time.time()) - int(ts_ms / 1000)
    if secs < 3600:
        return f'{secs // 60}m ago'
    if secs < 86400:
        return f'{secs // 3600}h ago'
    return f'{secs // 86400}d ago'


def _price_fmt(p: float) -> str:
    if p <= 0:
        return '$0'
    if p >= 1_000_000:
        return f'${p/1_000_000:.2f}M'
    if p >= 1_000:
        return f'${p/1_000:.2f}K'
    if p >= 1:
        return f'${p:.4g}'
    s        = f'{p:.20f}'
    dec_part = s.split('.')[1]
    zeros    = len(dec_part) - len(dec_part.lstrip('0'))
    if zeros >= 4:
        sig = dec_part.lstrip('0')[:4]
        return f'$0.0({zeros - 1}){sig}'
    return f'${p:.4g}'


def _is_caller_in_group(update: Update) -> bool:
    """In a group, only the registered caller for that group may use scan commands."""
    if update.message.chat.type not in ('group', 'supergroup'):
        return True
    return db.is_group_caller(update.message.from_user.id, update.message.chat.id)


def _commands_ok(group_id: int) -> bool:
    return db.get_commands_enabled(group_id)


async def cmd_dp(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_caller_in_group(update): return
    if not _commands_ok(update.message.chat.id): return
    args = ctx.args
    if not args:
        await update.message.reply_text('Usage: /dp <token_address or $SYMBOL>')
        return

    raw = args[0].strip()
    is_group = update.message.chat.type in ('group', 'supergroup')

    if raw.startswith('$'):
        sym = raw[1:].upper()
        sym_call = db.get_group_call_by_symbol(update.message.chat.id, sym) if is_group else db.get_latest_call_by_symbol(update.message.from_user.id, sym)
        if sym_call:
            ca = sym_call['ca']
        else:
            pair = await search_by_symbol(sym)
            ca   = (pair.get('baseToken') or {}).get('address', '') if pair else ''
            if not ca:
                await update.message.reply_text(f'⚠️ No token found for ${sym}.')
                return
    else:
        ca = raw

    pair, orders, ad = await asyncio.gather(fetch_pair(ca), fetch_orders(ca), fetch_ad(ca))
    if not pair:
        await update.message.reply_text('⚠️ Token not found on DexScreener.')
        return

    token     = pair.get('baseToken') or {}
    symbol    = token.get('symbol', '?')
    pair_addr = pair.get('pairAddress', '')

    # Build order lines
    items = []
    if orders['dex_paid'] and orders['token_profile_ts']:
        items.append(f'DEX Socials • PAID • {_ts_ago(orders["token_profile_ts"])}')
    elif not orders['dex_paid']:
        items.append('DEX Socials • NOT PAID')
    if ad:
        items.append('DEX Ad • ACTIVE')
    if orders['cto'] and orders['cto_ts']:
        items.append(f'Community Takeover • {_ts_ago(orders["cto_ts"])}')
    if orders['boost_total']:
        items.append(f'Active Boosts • {orders["boost_total"]} ⚡')

    lines = [f'{_em("dex_yes","✅")} <b>${symbol} DEX Orders</b>']
    for i, item in enumerate(items):
        em = _em("dev","🔸") if i == len(items) - 1 else _em("row","🔹")
        lines.append(f'{em} {item}')
    if not items:
        lines.append(f'{_em("dev","🔸")} No orders found.')

    info      = pair.get('info') or {}
    image_url = info.get('header') or info.get('imageUrl')
    text      = '\n'.join(lines)

    links     = build_trade_links(ca, pair_addr) if pair_addr else {}
    trade_row = [InlineKeyboardButton(name, url=url) for name, url in links.items()]
    del_row   = [InlineKeyboardButton('🗑', callback_data='del_ca_msg')]
    kb_rows   = []
    if trade_row:
        kb_rows.append(trade_row)
    kb_rows.append(del_row)
    kb = InlineKeyboardMarkup(kb_rows)

    if image_url:
        await update.message.reply_photo(photo=image_url, caption=text, parse_mode='HTML', reply_markup=kb)
    else:
        await update.message.reply_text(text, parse_mode='HTML', reply_markup=kb)


async def cmd_soc(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_caller_in_group(update): return
    if not _commands_ok(update.message.chat.id): return
    args = ctx.args
    if not args:
        await update.message.reply_text('Usage: /soc <token_address or $SYMBOL>')
        return

    raw      = args[0].strip()
    is_group = update.message.chat.type in ('group', 'supergroup')

    if raw.startswith('$'):
        sym      = raw[1:].upper()
        sym_call = (db.get_group_call_by_symbol(update.message.chat.id, sym) if is_group
                    else db.get_latest_call_by_symbol(update.message.from_user.id, sym))
        if sym_call:
            ca = sym_call['ca']
        else:
            pair = await search_by_symbol(sym)
            ca   = (pair.get('baseToken') or {}).get('address', '') if pair else ''
            if not ca:
                await update.message.reply_text(f'⚠️ No token found for ${sym}.')
                return
    else:
        ca = raw

    pair = await fetch_pair(ca)
    if not pair:
        await update.message.reply_text('⚠️ Token not found on DexScreener.')
        return

    token  = pair.get('baseToken') or {}
    symbol = token.get('symbol', '?')
    info   = pair.get('info') or {}

    webs  = info.get('websites') or []
    socs  = info.get('socials') or []
    image = info.get('header') or info.get('imageUrl')

    SOCIAL_LABELS = {
        'twitter':  'X',
        'telegram': 'TG',
        'discord':  'Discord',
        'youtube':  'YouTube',
        'website':  'Web',
        'github':   'GitHub',
    }
    links = []
    if webs:
        links.append(f'<a href="{webs[0]["url"]}">Web</a>')
    for s in socs:
        label = SOCIAL_LABELS.get(s.get('type', ''), s.get('type', 'Link').capitalize())
        links.append(f'<a href="{s["url"]}">{label}</a>')

    lines = [f'{_em("socials","🔗")} <b>${symbol} Socials</b>']
    if links:
        lines.append(f'{_em("dev","🔸")} ' + ' • '.join(links))
    else:
        lines.append(f'{_em("dev","🔸")} No socials found.')

    text = '\n'.join(lines)
    del_kb = InlineKeyboardMarkup([[InlineKeyboardButton('🗑', callback_data='del_ca_msg')]])

    if image:
        await update.message.reply_photo(photo=image, caption=text, parse_mode='HTML', reply_markup=del_kb)
    else:
        await update.message.reply_text(text, parse_mode='HTML', reply_markup=del_kb)


async def cmd_p(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_caller_in_group(update): return
    if not _commands_ok(update.message.chat.id): return
    args = ctx.args
    if not args:
        await update.message.reply_text('Usage: /p <token_address or $SYMBOL>')
        return

    raw      = args[0].strip()
    is_group = update.message.chat.type in ('group', 'supergroup')

    if raw.startswith('$'):
        sym      = raw[1:].upper()
        sym_call = (db.get_group_call_by_symbol(update.message.chat.id, sym) if is_group
                    else db.get_latest_call_by_symbol(update.message.from_user.id, sym))
        if sym_call:
            ca = sym_call['ca']
        else:
            found = await search_by_symbol(sym)
            ca    = (found.get('baseToken') or {}).get('address', '') if found else ''
            if not ca:
                await update.message.reply_text(f'⚠️ No token found for ${sym}.')
                return
    else:
        ca = raw

    pair = await fetch_pair(ca)
    if not pair:
        await update.message.reply_text('⚠️ Token not found on DexScreener.')
        return

    ath_data = await fetch_ath(ca, pair.get('pairAddress', ''))

    token  = pair.get('baseToken') or {}
    symbol = token.get('symbol', '?')
    price  = float(pair.get('priceUsd') or 0)
    mc     = float(pair.get('marketCap') or pair.get('fdv') or 0)
    liq    = float((pair.get('liquidity') or {}).get('usd') or 0)
    vol24  = float((pair.get('volume') or {}).get('h24') or 0)
    pc24h  = (pair.get('priceChange') or {}).get('h24')
    txns   = pair.get('txns') or {}
    t1h    = txns.get('h1') or {}
    b1h    = t1h.get('buys', 0)
    s1h    = t1h.get('sells', 0)
    tot1h  = b1h + s1h
    pct1h  = f'{b1h / tot1h * 100:.1f}%' if tot1h else '0%'

    now  = int(time.time())
    rows = [f'{_em("stats","📊")} <b>${symbol} Stats</b>']

    pc_str = f' ({pc24h:+.2f}%)' if pc24h is not None else ''
    rows.append(f'{_em("row","🔹")} USD: {_price_fmt(price)}{pc_str}')
    rows.append(f'{_em("row","🔹")} MC: {_usd(mc)}')

    if ath_data and price:
        ath_price = ath_data['price']
        ath_mcap  = mc * (ath_price / price) if price else 0
        ath_ts    = ath_data['timestamp']
        ath_days  = (now - ath_ts) // 86400
        pct_ath   = (mc - ath_mcap) / ath_mcap * 100 if ath_mcap else 0
        rows.append(f'{_em("row","🔹")} ATH: {_usd(ath_mcap)} ({pct_ath:.1f}% / {ath_days}d ago)')

        if ath_data.get('atl_price') and ath_data['atl_price'] > 0:
            atl_price = ath_data['atl_price']
            atl_mcap  = mc * (atl_price / price)
            atl_ts    = ath_data['atl_timestamp']
            atl_days  = (now - atl_ts) // 86400
            pct_atl   = (mc - atl_mcap) / atl_mcap * 100 if atl_mcap else 0
            rows.append(f'{_em("row","🔹")} ATL: {_usd(atl_mcap)} ({pct_atl:.2f}% / {atl_days}d ago)')

    rows.append(f'{_em("row","🔹")} LIQ: {_usd(liq)}')
    rows.append(f'{_em("row","🔹")} VOL: {_usd(vol24)} (24h)')
    rows.append(f'{_em("dev","🔸")} 1H: B {b1h} / S {s1h} ({pct1h})')

    kb = InlineKeyboardMarkup([[InlineKeyboardButton('🗑', callback_data='del_ca_msg')]])
    await update.message.reply_text('\n'.join(rows), parse_mode='HTML', reply_markup=kb)


def _find_connected_wallets(holders: list, threshold: int = 10) -> list[list[int]]:
    """Union-find over two signals:
    Pass 1 — same funder address, funded within the same day (strong: batch-created wallets).
    Pass 2 — synchronized recent activity, ≥2 matches within threshold seconds (coordinated bots).
    """
    n = len(holders)
    parent = list(range(n))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(x, y):
        parent[find(x)] = find(y)

    # Pass 1: same funder + funded within the same calendar day
    non_lp = [(i, h) for i, h in enumerate(holders) if not h.get('is_lp')]
    for a, (i, hi) in enumerate(non_lp):
        fi = hi.get('funded_by')
        ti = hi.get('funded_at') or 0
        if not fi or not ti:
            continue
        for b in range(a + 1, len(non_lp)):
            j, hj = non_lp[b]
            fj = hj.get('funded_by')
            tj = hj.get('funded_at') or 0
            if fj and fi == fj and abs(ti - tj) <= 86400:
                union(i, j)

    # Pass 2: synchronized recent non-token activity (≥2 timestamp matches within threshold)
    for i in range(n):
        if holders[i].get('is_lp'):
            continue
        acts_i = holders[i].get('activity', [])
        for j in range(i + 1, n):
            if holders[j].get('is_lp'):
                continue
            acts_j = holders[j].get('activity', [])
            matches = sum(1 for ti in acts_i for tj in acts_j if abs(ti - tj) <= threshold)
            if matches >= 2:
                union(i, j)

    groups: dict[int, list[int]] = {}
    for i in range(n):
        if holders[i].get('is_lp'):
            continue
        if not holders[i].get('activity') and not holders[i].get('funded_by'):
            continue
        root = find(i)
        groups.setdefault(root, []).append(i)

    return [idxs for idxs in groups.values() if len(idxs) >= 2]


async def cmd_th(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_caller_in_group(update): return
    if not _commands_ok(update.message.chat.id): return
    args = ctx.args
    if not args:
        await update.message.reply_text('Usage: /th <token_address or $SYMBOL>')
        return

    raw      = args[0].strip()
    is_group = update.message.chat.type in ('group', 'supergroup')

    if raw.startswith('$'):
        sym      = raw[1:].upper()
        sym_call = (db.get_group_call_by_symbol(update.message.chat.id, sym) if is_group
                    else db.get_latest_call_by_symbol(update.message.from_user.id, sym))
        if sym_call:
            ca = sym_call['ca']
        else:
            found = await search_by_symbol(sym)
            ca    = (found.get('baseToken') or {}).get('address', '') if found else ''
            if not ca:
                await update.message.reply_text(f'⚠️ No token found for ${sym}.')
                return
    else:
        ca = raw

    pair, rug, helius_count = await asyncio.gather(
        fetch_pair(ca), fetch_rug(ca), fetch_holder_count(ca)
    )
    ca_price = float((pair or {}).get('priceUsd') or 0)
    holders = await fetch_top_holders_detail(ca, ca_price_usd=ca_price)

    if not pair:
        await update.message.reply_text('⚠️ Token not found on DexScreener.')
        return
    if not holders:
        await update.message.reply_text('⚠️ Could not fetch holder data.')
        return

    token  = pair.get('baseToken') or {}
    symbol = token.get('symbol', '?')

    pair_created = pair.get('pairCreatedAt')
    if pair_created:
        age_secs = int(time.time()) - int(pair_created / 1000)
        if age_secs < 3600:
            age_str = f'{age_secs // 60}m ago'
        elif age_secs < 86400:
            age_str = f'{age_secs // 3600}h ago'
        else:
            age_str = f'{age_secs // 86400}d ago'
    else:
        age_str = 'N/A'

    holder_count = (rug or {}).get('holderCount') or helius_count
    top5         = holders[:5]
    t5_pcts      = '•'.join(f'{h["pct"]:.1f}' for h in top5)
    t5_total     = sum(h['pct'] for h in top5)

    lines = [f'{_em("holders","🏆")} <b>Top Holders for ${symbol}</b>']
    lines.append(f'{_em("dev","🔸")} • {age_str}')
    lines.append('')
    if holder_count:
        lines.append(f'{_em("ca","👥")} Holders: {int(holder_count):,}')
    lines.append(f'{_em("dev","🔸")} T5: {t5_pcts} ({t5_total:.1f}%)')
    lines.append('')

    for h in holders:
        has_pf  = not h['is_lp'] and bool(h['portfolio'])
        rank_em = _rank_em(h['rank'], has_pf)
        em      = '💧' if h['is_lp'] else _wallet_emoji(h['total_usd'])
        kol_name    = KOL_WALLETS.get(h['owner'])
        label       = f'🌟 {kol_name}' if kol_name else h['short']
        wallet_link = f'<a href="https://solscan.io/account/{h["owner"]}">{label}</a>'
        lines.append(f'{rank_em} {wallet_link} • ({h["pct"]:.2f}%) {em}')
        portfolio = h['portfolio']
        for i, pos in enumerate(portfolio):
            bracket  = _em("dev","🔸") if i == len(portfolio) - 1 else _em("row","🔹")
            usd_str  = _usd(pos['usd'])
            sym      = pos['symbol'] if pos['symbol'] else symbol
            pct_str  = f' ({pos["pct_supply"]:.2f}%)' if pos.get('pct_supply') else ''
            lines.append(f'{bracket} {sym} {usd_str}{pct_str}')
        lines.append('')

    connected = _find_connected_wallets(holders)
    if connected:
        lines.append(f'{_em("socials","🔗")} <b>Likely connected:</b>')
        for idx, group in enumerate(connected):
            ranks  = ', '.join(f'#{holders[i]["rank"]}' for i in group)
            em     = _em("dev","🔸") if idx == len(connected) - 1 else _em("row","🔹")
            lines.append(f'{em} Wallets {ranks}')

    kb = InlineKeyboardMarkup([[InlineKeyboardButton('🗑', callback_data='del_ca_msg')]])
    await update.message.reply_text(
        '\n'.join(lines), parse_mode='HTML', reply_markup=kb,
        link_preview_options=LinkPreviewOptions(is_disabled=True)
    )


async def cmd_pnl(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_caller_in_group(update): return
    if not _commands_ok(update.message.chat.id): return
    args    = ctx.args
    is_group = update.message.chat.type in ('group', 'supergroup')

    if not args:
        await update.message.reply_text('Usage: /pnl <token_address>')
        return

    raw_arg = args[0].strip()

    # Resolve $SYMBOL → CA
    if raw_arg.startswith('$'):
        sym = raw_arg[1:].upper()
        if is_group:
            sym_call = db.get_group_call_by_symbol(update.message.chat.id, sym)
        else:
            sym_call = db.get_latest_call_by_symbol(update.message.from_user.id, sym)
        if sym_call:
            ca = sym_call['ca']
        else:
            pair = await search_by_symbol(sym)
            ca   = (pair.get('baseToken') or {}).get('address', '') if pair else ''
            if not ca:
                await update.message.reply_text(f'⚠️ No token found for ${sym}.')
                return
    else:
        ca = raw_arg

    # ── Group: send PNL card directly to this group ──────────────────────────
    if is_group:
        group_id = update.message.chat.id
        call     = db.get_group_call(group_id, ca)
        if not call:
            await update.message.reply_text('⚠️ This token has no registered call in this group.')
            return
        user     = update.message.from_user
        mention  = f'@{user.username}' if user.username else user.full_name

        pair = await fetch_pair(ca)
        if not pair:
            await update.message.reply_text('⚠️ Token not found on DexScreener.')
            return
        ath_data = await fetch_ath(ca, pair.get('pairAddress', ''))

        token             = pair.get('baseToken') or {}
        symbol            = token.get('symbol', '?')
        current_mcap      = float(pair.get('marketCap') or pair.get('fdv') or 0)
        current_price_usd = float(pair.get('priceUsd') or 0)

        call_mcap  = float(call['call_mcap'])
        called_at  = int(call['called_at'])
        caller     = call['caller']

        # Primary ATH: tracked by our poll loop — only valid if recorded after call
        watch          = db.get_watch(ca)
        tracked_ath    = float(watch['ath_mcap'])    if watch and watch.get('ath_mcap')    else 0
        tracked_ath_ts = int(watch['ath_mcap_ts'])   if watch and watch.get('ath_mcap_ts') else 0
        if tracked_ath_ts < called_at:
            tracked_ath = 0
        # Fallback ATH: GeckoTerminal (only use if > current and timestamp after call)
        gecko_ath = 0
        if ath_data and current_price_usd and current_mcap:
            g = current_mcap * (ath_data['price'] / current_price_usd)
            if g > current_mcap and ath_data['timestamp'] // 3600 >= called_at // 3600:
                gecko_ath = g

        best_ath = max(tracked_ath, gecko_ath)
        ath_mcap = best_ath if best_ath > current_mcap else None
        ref_mcap = best_ath if best_ath else current_mcap
        mult     = (ref_mcap / call_mcap) if (ref_mcap and call_mcap) else 1.0

        img_buf = generate_pnl_image(symbol, call_mcap, ath_mcap,
                                     current_mcap, mult, caller, called_at)
        await update.message.reply_photo(photo=img_buf)
        return

    # ── DM: existing broadcast flow ───────────────────────────────────────────
    if not await _require_private(update, ctx): return
    ctx.user_data.clear()

    user_id = update.message.from_user.id
    calls   = db.get_calls(user_id, ca)

    if not calls:
        await update.message.reply_text(
            '⚠️ No calls found for this token.\n'
            'Send the CA first to record a call, then use /pnl.'
        )
        return

    await update.message.reply_text(f'{_em("og_search","🔍")} Fetching PNL data…', parse_mode='HTML')

    pair = await fetch_pair(ca)
    if not pair:
        await update.message.reply_text('⚠️ Token not found on DexScreener.')
        return
    ath_native = await fetch_ath(ca, pair.get('pairAddress', ''))

    token              = pair.get('baseToken') or {}
    symbol             = token.get('symbol', '?')
    current_mcap       = float(pair.get('marketCap') or pair.get('fdv') or 0)
    current_price_usd  = float(pair.get('priceUsd') or 0)

    ath_timestamp = ath_native['timestamp'] if ath_native else None

    # Primary ATH: tracked by poll loop; fallback: GeckoTerminal (only if > current)
    watch          = db.get_watch(ca)
    tracked_ath    = float(watch['ath_mcap'])    if watch and watch.get('ath_mcap')    else 0
    tracked_ath_ts = int(watch['ath_mcap_ts'])   if watch and watch.get('ath_mcap_ts') else 0
    gecko_ath      = 0
    if ath_native and current_price_usd and current_mcap:
        g = current_mcap * (ath_native['price'] / current_price_usd)
        if g > current_mcap:
            gecko_ath = g
    best_ath = max(tracked_ath, gecko_ath)
    ath_mcap = best_ath if best_ath > current_mcap else None

    # Preview per level — mirrors the actual broadcast logic (get_call_for_level per group)
    lines = [f'📊 <b>${symbol} PNL</b>\n']
    if ath_mcap:
        lines.append(f'ATH:     {_usd(ath_mcap)}')
    lines.append(f'Current: {_usd(current_mcap)}\n')

    names_dict = db.get_level_names(user_id)
    for lvl in range(1, MAX_LEVELS + 1):
        if not db.get_level_groups(user_id, lvl):
            continue
        call = db.get_call_for_level(user_id, ca, lvl)
        if not call:
            continue
        call_mcap = float(call.get('mcap') or 0)
        called_at = int(call.get('called_at') or 0)
        if not call_mcap:
            continue
        lvl_str        = lvl_label(names_dict, lvl)
        gecko_ok_lvl   = ath_timestamp and ath_timestamp // 3600 >= called_at // 3600
        tracked_ok     = tracked_ath_ts >= called_at if tracked_ath_ts else False
        ath_after_call = bool(ath_mcap) and (gecko_ok_lvl or (ath_timestamp is None and tracked_ok))
        ref_mcap = ath_mcap if ath_after_call else current_mcap
        mult     = (ref_mcap / call_mcap) if ref_mcap else 0
        em       = '🚀' if mult >= 2 else ('📈' if mult >= 1 else '📉')
        src      = 'ATH' if ath_after_call else 'now'
        lines.append(f'{lvl_str} — called @ {_usd(call_mcap)} → {mult:.1f}x {em} ({src})')

    ctx.user_data['pnl_data'] = {
        'ca':           ca,
        'pair':         pair,
        'ath_mcap':     ath_mcap,
        'ath_timestamp': ath_timestamp,
        'current_mcap': current_mcap,
        'symbol':       symbol,
    }

    await update.message.reply_text(
        '\n'.join(lines) + '\n\nChoose a level to broadcast PNL:',
        reply_markup=level_kb('pnl_lvl', names_dict),
        parse_mode='HTML'
    )


# ── Main menu callback ──────────────────────────────────────────────────────

async def btn_main(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    ctx.user_data.clear()
    await q.edit_message_text(
        _START_TEXT,
        reply_markup=main_menu_kb(),
        parse_mode='HTML'
    )

async def btn_show_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    await ctx.bot.send_message(
        chat_id=q.message.chat_id,
        text=_HELP_TEXT,
        parse_mode='HTML'
    )


# ── Send message flow ───────────────────────────────────────────────────────

async def btn_send_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    ctx.user_data.clear()
    ctx.user_data['flow'] = 'send'
    names = db.get_level_names(q.from_user.id)
    await q.edit_message_text(
        '📤 *Send Message*\n\nChoose the level to broadcast to:',
        reply_markup=level_kb('send_lvl', names),
        parse_mode='Markdown'
    )

async def btn_send_more(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    show  = int(q.data.split(':')[1])
    names = db.get_level_names(q.from_user.id)
    await q.edit_message_text(
        '📤 *Send Message*\n\nChoose the level to broadcast to:',
        reply_markup=level_kb('send_lvl', names, show),
        parse_mode='Markdown'
    )

async def btn_send_level(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    raw     = q.data.split(':')[1]
    user_id = q.from_user.id
    names   = db.get_level_names(user_id)

    if raw == '0':
        groups = _dedup_groups(db.get_all_groups(user_id))
        label  = 'All Levels'
    else:
        level  = int(raw)
        groups = db.get_level_groups(user_id, level)
        label  = lvl_label(names, level)

    if not groups:
        await q.edit_message_text(
            f'⚠️ No groups in *{label}*. Add some first.',
            reply_markup=back_kb('send:start'),
            parse_mode='Markdown'
        )
        return

    ctx.user_data['flow']  = 'send'
    ctx.user_data['level'] = 0 if raw == '0' else int(raw)

    group_list = '\n'.join(f'• {g["title"]}' for g in groups)
    await q.edit_message_text(
        f'📤 *{label}* — {len(groups)} group(s):\n{group_list}\n\n'
        f'Type your message and I\'ll send it to all of them:',
        parse_mode='Markdown'
    )


# ── Add group flow ──────────────────────────────────────────────────────────

async def btn_add_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    ctx.user_data.clear()
    ctx.user_data['flow'] = 'add'
    names = db.get_level_names(q.from_user.id)
    await q.edit_message_text(
        '➕ *Add Group to Level*\n\nChoose a level:',
        reply_markup=level_kb('add_lvl', names),
        parse_mode='Markdown'
    )

async def btn_add_more(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    show  = int(q.data.split(':')[1])
    names = db.get_level_names(q.from_user.id)
    await q.edit_message_text(
        '➕ *Add Group to Level*\n\nChoose a level:',
        reply_markup=level_kb('add_lvl', names, show),
        parse_mode='Markdown'
    )

async def btn_add_level(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    level   = int(q.data.split(':')[1])
    user_id = q.from_user.id
    ctx.user_data['add_level'] = level
    names   = db.get_level_names(user_id)
    label   = lvl_label(names, level)

    bot_groups  = db.get_bot_groups()
    level_map   = db.get_group_level_map(user_id)
    available   = [g for g in bot_groups if not db.already_added(user_id, g['group_id'], level)]

    if not available:
        await q.edit_message_text(
            f'⚠️ No available groups for *{label}*.\n\n'
            'Make sure I\'ve been added to your group and it\'s not already in ' + label,
            reply_markup=back_kb('add:start'),
            parse_mode='Markdown'
        )
        return

    # Sort: groups with no level first (-1), then by ascending level number
    available.sort(key=lambda g: level_map.get(g['group_id'], -1))

    def _btn_label(g):
        lvl = level_map.get(g['group_id'])
        return g['title'] if lvl is None else f"{g['title']}  [Lvl {lvl + 1}]"

    buttons = [
        [InlineKeyboardButton(_btn_label(g), callback_data=f'add_confirm:{g["group_id"]}')]
        for g in available
    ]
    buttons.append([InlineKeyboardButton('🔙  Back', callback_data='add:start')])

    await q.edit_message_text(
        f'➕ *Add to {label}*\n\nSelect a group:',
        reply_markup=InlineKeyboardMarkup(buttons),
        parse_mode='Markdown'
    )

async def btn_add_confirm(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q        = update.callback_query
    await q.answer()
    group_id = int(q.data.split(':')[1])
    level    = ctx.user_data.get('add_level')
    user_id  = q.from_user.id

    if not level:
        await btn_main(update, ctx)
        return

    names = db.get_level_names(user_id)
    label = lvl_label(names, level)
    group = db.get_bot_group(group_id)
    title = group['title'] if group else 'Unknown Group'
    db.add_user_group(user_id, group_id, title, level)
    ctx.user_data.clear()

    await q.edit_message_text(
        f'✅ *{title}* added to *{label}*!',
        reply_markup=main_menu_kb(),
        parse_mode='Markdown'
    )


# ── My groups ───────────────────────────────────────────────────────────────

async def btn_my_groups(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q       = update.callback_query
    await q.answer()
    user_id = q.from_user.id
    groups  = db.get_all_groups(user_id)
    names   = db.get_level_names(user_id)

    if not groups:
        await q.edit_message_text(
            '📋 *My Groups*\n\nYou haven\'t added any groups yet.',
            reply_markup=back_kb('main'),
            parse_mode='Markdown'
        )
        return

    by_level = {}
    for g in groups:
        by_level.setdefault(g['level'], []).append(g)

    text = '📋 *My Groups*\n\n'
    for lvl in sorted(by_level):
        text += f'*{lvl_label(names, lvl)}:*\n'
        for g in by_level[lvl]:
            text += f'  • {g["title"]}\n'
        text += '\n'

    buttons = [
        [InlineKeyboardButton(
            f'{g["title"]}  ({lvl_label(names, g["level"])})',
            callback_data=f'group_action:{g["id"]}'
        )]
        for g in groups
    ]
    buttons.append([InlineKeyboardButton('🔙  Back', callback_data='main')])

    await q.edit_message_text(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode='Markdown')

async def btn_group_action(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q        = update.callback_query
    await q.answer()
    entry_id = int(q.data.split(':')[1])
    user_id  = q.from_user.id
    entry    = db.get_user_group(user_id, entry_id)
    if not entry:
        await btn_main(update, ctx)
        return
    names = db.get_level_names(user_id)
    label = lvl_label(names, entry['level'])
    await q.edit_message_text(
        f'📋 *{entry["title"]}*\nCurrently in: *{label}*\n\nWhat would you like to do?',
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton('🗑  Delete',         callback_data=f'remove:{entry_id}'),
             InlineKeyboardButton('➡️  Move to Level', callback_data=f'move:{entry_id}')],
            [InlineKeyboardButton('🔙  Back',           callback_data='mygroups')],
        ]),
        parse_mode='Markdown'
    )

async def btn_move_group(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q        = update.callback_query
    await q.answer()
    entry_id = int(q.data.split(':')[1])
    user_id  = q.from_user.id
    entry    = db.get_user_group(user_id, entry_id)
    if not entry:
        await btn_main(update, ctx)
        return
    names         = db.get_level_names(user_id)
    current_level = entry['level']
    rows, row = [], []
    for i in range(1, MAX_LEVELS + 1):
        if i == current_level:
            continue
        row.append(InlineKeyboardButton(lvl_label(names, i), callback_data=f'move_confirm:{entry_id}:{i}'))
        if len(row) == 3:
            rows.append(row); row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton('🔙  Back', callback_data=f'group_action:{entry_id}')])
    await q.edit_message_text(
        f'➡️ Move *{entry["title"]}* to:',
        reply_markup=InlineKeyboardMarkup(rows),
        parse_mode='Markdown'
    )

async def btn_move_confirm(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q        = update.callback_query
    await q.answer()
    _, entry_id, new_level = q.data.split(':')
    entry_id  = int(entry_id)
    new_level = int(new_level)
    user_id   = q.from_user.id
    entry     = db.get_user_group(user_id, entry_id)
    if not entry:
        await btn_main(update, ctx)
        return
    names     = db.get_level_names(user_id)
    new_label = lvl_label(names, new_level)
    if db.already_added(user_id, entry['group_id'], new_level):
        await q.edit_message_text(
            f'⚠️ *{entry["title"]}* is already in *{new_label}*.',
            reply_markup=back_kb(f'group_action:{entry_id}'),
            parse_mode='Markdown'
        )
        return
    db.move_user_group(user_id, entry_id, new_level)
    await q.edit_message_text(
        f'✅ *{entry["title"]}* moved to *{new_label}*!',
        reply_markup=main_menu_kb(),
        parse_mode='Markdown'
    )

async def btn_remove(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q        = update.callback_query
    await q.answer()
    entry_id = int(q.data.split(':')[1])
    user_id  = q.from_user.id
    db.remove_user_group(user_id, entry_id)
    await btn_my_groups(update, ctx)


# ── Manage levels ────────────────────────────────────────────────────────────

async def btn_levels(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    ctx.user_data.clear()
    user_id = q.from_user.id
    names = db.get_level_names(user_id)
    hide  = db.get_hide_level_names(user_id)
    await q.edit_message_text(
        '✏️ *Manage Levels*\n\nTap a level to rename it:',
        reply_markup=levels_kb(names, hide),
        parse_mode='Markdown'
    )

async def btn_toggle_hide_levels(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    user_id = q.from_user.id
    new_val = not db.get_hide_level_names(user_id)
    db.set_hide_level_names(user_id, new_val)
    await q.answer('Level names will be hidden in groups.' if new_val else 'Level names visible in groups.')
    names = db.get_level_names(user_id)
    await q.edit_message_reply_markup(reply_markup=levels_kb(names, new_val))


async def btn_rename_level(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    level   = int(q.data.split(':')[1])
    user_id = q.from_user.id
    names   = db.get_level_names(user_id)
    current = lvl_label(names, level)

    ctx.user_data['flow']         = 'rename'
    ctx.user_data['rename_level'] = level

    await q.edit_message_text(
        f'✏️ Renaming *{current}*\n\nType the new name:',
        reply_markup=back_kb('levels'),
        parse_mode='Markdown'
    )


# ── Shared broadcast helper ──────────────────────────────────────────────────

async def _broadcast(bot, groups: list, text: str, image: str | None = None, links: dict | None = None) -> tuple[int, int, str | None]:
    sent = failed = 0
    first_error = None
    lp = LinkPreviewOptions(url=image, show_above_text=True) if image else LinkPreviewOptions(is_disabled=True)
    kb = trade_kb(links) if links else None
    for g in groups:
        try:
            await bot.send_message(
                chat_id=g['group_id'], text=text,
                parse_mode='HTML',
                link_preview_options=lp,
                reply_markup=kb
            )
            sent += 1
        except TelegramError as e:
            logger.warning('Failed to send to %s: %s', g['title'], e)
            if first_error is None:
                first_error = str(e)
            failed += 1
            err_low = str(e).lower()
            if any(k in err_low for k in ('kicked', 'forbidden', 'chat not found', 'bot was blocked')):
                db.delete_bot_group(g['group_id'])
                db.delete_group_everywhere(g['group_id'])
                logger.info('Auto-removed stale group %s (%s)', g['title'], g['group_id'])
    return sent, failed, first_error


# ── /lvlN quick broadcast ────────────────────────────────────────────────────

async def cmd_lvl(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user    = update.message.from_user
    user_id = user.id
    mention = f'@{user.username}' if user.username else user.full_name

    cmd_text = update.message.text.split()[0].lstrip('/').split('@')[0]  # 'lvl0'..'lvl10'
    level    = int(cmd_text[3:])

    full_text = ' '.join(ctx.args) if ctx.args else ''
    if not full_text:
        await update.message.reply_text(f'Usage: /{cmd_text} <text or CA> [optional text]')
        return

    ca        = find_ca(full_text)
    narrative = full_text.replace(ca, '').strip() if ca else ''

    names = db.get_level_names(user_id)
    hide  = db.get_hide_level_names(user_id)
    if level == 0:
        groups = _dedup_groups(db.get_all_groups(user_id))
        label  = 'All Levels'
    else:
        groups = db.get_level_groups(user_id, level)
        label  = f'Level {level}' if hide else lvl_label(names, level)

    source_chat = update.message.chat_id
    groups = [g for g in groups if g['group_id'] != source_chat]

    if not groups:
        await update.message.reply_text(f'⚠️ No groups to broadcast to in {label}.')
        return

    wait = await update.message.reply_text(f'{_em("og_search","🔍")} Broadcasting to {label}…', parse_mode='HTML')

    if ca:
        pair, rug, top10 = await asyncio.gather(fetch_pair(ca), fetch_rug(ca), fetch_holders(ca))
        if not pair:
            await wait.edit_text('⚠️ Token not found on DexScreener.')
            return
        existing_call = db.get_call_for_level(user_id, ca, level)
        orig_mcap = float(existing_call['mcap']) if existing_call else None
        call_text, call_image, call_ca, call_pair = build_call(pair, rug, mention, top10, call_mcap=orig_mcap, narrative=narrative)
        broadcast_text = call_text
        links = build_trade_links(call_ca, call_pair) if call_pair else {}
    else:
        pair = rug = top10 = None
        call_ca = call_pair = call_image = None
        broadcast_text = f'{full_text}\n\n— {mention}'
        links = {}

    sent, failed, first_error = await _broadcast(ctx.bot, groups, broadcast_text, call_image, links or None)

    if ca and pair:
        token  = pair.get('baseToken') or {}
        _info  = pair.get('info') or {}
        _bsts  = pair.get('boosts') or {}
        _bcnt  = int(_bsts.get('active', 0))
        mcap   = float(pair.get('marketCap') or pair.get('fdv') or 0)
        new_groups = [g for g in groups if not db.get_group_call(g['group_id'], call_ca)]
        _save_call(user_id, level, {
            'pending_ca':          call_ca,
            'pending_symbol':      token.get('symbol', '?'),
            'pending_mention':     mention,
            'pending_call_mcap':   mcap,
            'pending_pair_addr':   call_pair,
            'pending_name':        token.get('name', 'Unknown'),
            'pending_call_price':  float(pair.get('priceUsd') or 0),
            'pending_dex_paid':    bool(_info.get('header') or _info.get('description')) or _bcnt > 0,
            'pending_boost_count': _bcnt,
            'pending_migrated':    int(call_ca.lower().endswith('pump') and
                                       (pair.get('dexId') or '').lower() not in ('pumpfun', 'pump_fun', 'pump-fun', '')),
        }, new_groups)

    ctx.user_data['lvl_pending_ca']        = ca
    ctx.user_data['lvl_pending_narrative'] = narrative
    ctx.user_data['lvl_pending_mention']   = mention
    ctx.user_data['lvl_pending_text']      = broadcast_text

    status = f'✅ Sent to {sent} group(s) in {label}'
    if failed:
        status += f', ⚠️ failed for {failed}'
        if first_error:
            status += f'\n<code>{html.escape(first_error)}</code>'
    await wait.edit_text(
        f'{status}\n\n{_em("broadcast","📡")} Send to another level?',
        reply_markup=lvl_more_kb(names, user_id, hide),
        parse_mode='HTML'
    )


# ── CA level picker callback ─────────────────────────────────────────────────

async def btn_cast_level(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    raw     = q.data.split(':')[1]
    user_id = q.from_user.id
    names   = db.get_level_names(user_id)

    ca = ctx.user_data.get('pending_ca')
    if not ca:
        await btn_main(update, ctx)
        return

    if raw == '0':
        groups = _dedup_groups(db.get_all_groups(user_id))
        label  = 'All Levels'
    else:
        level  = int(raw)
        groups = db.get_level_groups(user_id, level)
        label  = lvl_label(names, level)

    if not groups:
        await q.edit_message_text(
            f'⚠️ No groups in *{label}*. Choose another level:',
            reply_markup=level_kb('cast_lvl', names),
            parse_mode='Markdown'
        )
        return

    await q.edit_message_text(f'{_em("og_search","🔍")} Fetching fresh data for <b>{label}</b>…', parse_mode='HTML')

    mention   = ctx.user_data.get('pending_mention', '')
    narrative = ctx.user_data.get('pending_narrative', '')

    pair, rug, top10 = await asyncio.gather(fetch_pair(ca), fetch_rug(ca), fetch_holders(ca))
    if not pair:
        await q.edit_message_text('⚠️ Token not found. Send the CA again.')
        return

    token  = pair.get('baseToken') or {}
    _info  = pair.get('info') or {}
    _bsts  = pair.get('boosts') or {}
    _bcnt  = int(_bsts.get('active', 0))
    level  = 0 if raw == '0' else int(raw)
    existing_call = db.get_call_for_level(user_id, ca, level)
    orig_mcap = float(existing_call['mcap']) if existing_call else None
    call_text, call_image, call_ca, call_pair = build_call(pair, rug, mention, top10, call_mcap=orig_mcap, narrative=narrative)
    broadcast = call_text
    links  = build_trade_links(call_ca, call_pair) if call_pair else None

    ctx.user_data['pending_text']         = broadcast
    ctx.user_data['pending_image']        = call_image
    ctx.user_data['pending_links']        = links
    ctx.user_data['pending_ca']           = call_ca
    ctx.user_data['pending_pair_addr']    = call_pair
    ctx.user_data['pending_call_mcap']    = float(pair.get('marketCap') or pair.get('fdv') or 0)
    ctx.user_data['pending_call_price']   = float(pair.get('priceUsd') or 0)
    ctx.user_data['pending_symbol']       = token.get('symbol', '?')
    ctx.user_data['pending_name']         = token.get('name', 'Unknown')
    ctx.user_data['pending_dex_paid']     = bool(_info.get('header') or _info.get('description')) or _bcnt > 0
    ctx.user_data['pending_boost_count']  = _bcnt
    ctx.user_data['pending_migrated']     = int(call_ca.lower().endswith('pump') and (pair.get('dexId') or '').lower() not in ('pumpfun', 'pump_fun', 'pump-fun', ''))

    await q.edit_message_text(f'{_em("broadcast","📡")} Broadcasting to <b>{html.escape(label)}</b>…', parse_mode='HTML')
    sent, failed, first_error = await _broadcast(ctx.bot, groups, broadcast, call_image, links)
    _save_call(user_id, 0 if raw == '0' else int(raw), ctx.user_data, groups)

    status = f'✅ Sent to *{sent}* group(s) in *{label}*'
    if failed:
        status += f', ⚠️ failed for *{failed}*'
        if first_error:
            status += f'\n`{first_error}`'

    if raw == '0':
        ctx.user_data.clear()
        await ctx.bot.send_message(
            chat_id=q.message.chat_id, text=status,
            reply_markup=main_menu_kb(), parse_mode='Markdown'
        )
        return

    symbol = ctx.user_data.get('pending_symbol', '?')
    names  = db.get_level_names(user_id)
    await ctx.bot.send_message(
        chat_id=q.message.chat_id,
        text=f'{status}\n\n{_em("broadcast","📡")} <b>${symbol}</b> — send to another level?',
        reply_markup=level_kb('cast_lvl', names),
        parse_mode='HTML'
    )


# ── /lvlN "send to another level" callbacks ──────────────────────────────────

async def btn_lvl_more(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    parts     = q.data.split(':')
    sender_id = int(parts[1])
    level     = int(parts[2])

    if q.from_user.id != sender_id:
        await q.answer('You are not the sender.', show_alert=True)
        return
    await q.answer()

    user_id   = q.from_user.id
    ca        = ctx.user_data.get('lvl_pending_ca')
    mention   = ctx.user_data.get('lvl_pending_mention', '')
    narrative = ctx.user_data.get('lvl_pending_narrative', '')
    plain_text = ctx.user_data.get('lvl_pending_text', '')
    names     = db.get_level_names(user_id)
    hide      = db.get_hide_level_names(user_id)

    if level == 0:
        groups = _dedup_groups(db.get_all_groups(user_id))
        label  = 'All Levels'
    else:
        groups = db.get_level_groups(user_id, level)
        label  = f'Level {level}' if hide else lvl_label(names, level)

    if not groups:
        await q.answer(f'No groups in {label}.', show_alert=True)
        return

    await q.edit_message_text(f'{_em("og_search","🔍")} Broadcasting to {label}…', parse_mode='HTML')

    if ca:
        pair, rug, top10 = await asyncio.gather(fetch_pair(ca), fetch_rug(ca), fetch_holders(ca))
        if not pair:
            await q.edit_message_text('⚠️ Token not found. Try again.')
            return
        existing_call = db.get_call_for_level(user_id, ca, level)
        orig_mcap = float(existing_call['mcap']) if existing_call else None
        call_text, call_image, call_ca, call_pair = build_call(pair, rug, mention, top10, call_mcap=orig_mcap, narrative=narrative)
        broadcast_text = call_text
        links = build_trade_links(call_ca, call_pair) if call_pair else {}
    else:
        pair = call_ca = call_image = None
        broadcast_text = plain_text
        links = {}

    sent, failed, first_error = await _broadcast(ctx.bot, groups, broadcast_text, call_image, links or None)

    if ca and pair:
        token  = pair.get('baseToken') or {}
        _info  = pair.get('info') or {}
        _bsts  = pair.get('boosts') or {}
        _bcnt  = int(_bsts.get('active', 0))
        mcap   = float(pair.get('marketCap') or pair.get('fdv') or 0)
        new_groups = [g for g in groups if not db.get_group_call(g['group_id'], call_ca)]
        _save_call(user_id, level, {
            'pending_ca':          call_ca,
            'pending_symbol':      token.get('symbol', '?'),
            'pending_mention':     mention,
            'pending_call_mcap':   mcap,
            'pending_pair_addr':   (call_pair or ''),
            'pending_name':        token.get('name', 'Unknown'),
            'pending_call_price':  float(pair.get('priceUsd') or 0),
            'pending_dex_paid':    bool(_info.get('header') or _info.get('description')) or _bcnt > 0,
            'pending_boost_count': _bcnt,
            'pending_migrated':    int(call_ca.lower().endswith('pump') and
                                       (pair.get('dexId') or '').lower() not in ('pumpfun', 'pump_fun', 'pump-fun', '')),
        }, new_groups)

    status = f'✅ Sent to {sent} group(s) in {label}'
    if failed:
        status += f', ⚠️ failed for {failed}'
        if first_error:
            status += f'\n<code>{html.escape(first_error)}</code>'

    await q.edit_message_text(
        f'{status}\n\n{_em("broadcast","📡")} Send to another level?',
        reply_markup=lvl_more_kb(names, user_id, hide),
        parse_mode='HTML'
    )


async def btn_lvl_done(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    sender_id = int(q.data.split(':')[1])
    if q.from_user.id != sender_id:
        await q.answer('You are not the sender.', show_alert=True)
        return
    await q.answer()
    ctx.user_data.pop('lvl_pending_ca', None)
    ctx.user_data.pop('lvl_pending_narrative', None)
    ctx.user_data.pop('lvl_pending_mention', None)
    ctx.user_data.pop('lvl_pending_text', None)
    status = (q.message.text or '').split('\n\n')[0]
    await q.edit_message_text(status or '✅ Done')


# ── PNL level picker callbacks ──────────────────────────────────────────────

async def btn_pnl_more(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    show  = int(q.data.split(':')[1])
    names = db.get_level_names(q.from_user.id)
    await q.edit_message_text(
        '📊 Choose a level to broadcast PNL:',
        reply_markup=level_kb('pnl_lvl', names, show),
        parse_mode='Markdown'
    )

async def btn_pnl_level(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    raw     = q.data.split(':')[1]
    user_id = q.from_user.id
    names   = db.get_level_names(user_id)

    pnl = ctx.user_data.get('pnl_data')
    if not pnl:
        await btn_main(update, ctx)
        return

    ca            = pnl['ca']
    symbol        = pnl['symbol']
    ath_mcap      = pnl['ath_mcap']
    ath_timestamp = pnl.get('ath_timestamp')
    current_mcap  = pnl['current_mcap']

    await q.edit_message_text(f'{_em("broadcast","📡")} Broadcasting PNL…', parse_mode='HTML')

    total_sent = total_fail = 0

    async def _send_pnl_to_groups(groups, call):
        nonlocal total_sent, total_fail
        call_mcap  = float(call.get('mcap') or 0)
        called_at  = int(call.get('called_at') or 0)
        # ath_mcap is already the best tracked+gecko value; treat it as valid if present
        # (tracked ATH accumulates from call time; gecko filtered to > current at cmd_pnl time)
        gecko_ok   = ath_timestamp and ath_timestamp >= called_at
        ath_after  = bool(ath_mcap) and (ath_timestamp is None or gecko_ok)
        ref_mcap   = ath_mcap if ath_after else current_mcap
        mult       = (ref_mcap / call_mcap) if (ref_mcap and call_mcap) else 0
        card_ath   = ath_mcap if ath_after else None
        caller   = call.get('caller', '')
        img_buf  = generate_pnl_image(symbol, call_mcap, card_ath, current_mcap, mult, caller, called_at)
        for g in groups:
            try:
                img_buf.seek(0)
                await ctx.bot.send_photo(chat_id=g['group_id'], photo=img_buf)
                total_sent += 1
            except TelegramError as e:
                logger.warning('PNL send failed for %s: %s', g['title'], e)
                total_fail += 1

    if raw == '0':
        for lvl in range(1, MAX_LEVELS + 1):
            groups = db.get_level_groups(user_id, lvl)
            if not groups:
                continue
            call = db.get_call_for_level(user_id, ca, lvl)
            if not call:
                continue
            await _send_pnl_to_groups(groups, call)
    else:
        lvl    = int(raw)
        groups = db.get_level_groups(user_id, lvl)
        if not groups:
            await ctx.bot.send_message(
                chat_id=q.message.chat_id,
                text=f'⚠️ No groups in *{lvl_label(names, lvl)}*.',
                reply_markup=main_menu_kb(), parse_mode='Markdown'
            )
            ctx.user_data.clear()
            return
        call = db.get_call_for_level(user_id, ca, lvl)
        if not call:
            await ctx.bot.send_message(
                chat_id=q.message.chat_id,
                text=f'⚠️ No call record for this token in *{lvl_label(names, lvl)}*.',
                reply_markup=main_menu_kb(), parse_mode='Markdown'
            )
            ctx.user_data.clear()
            return
        await _send_pnl_to_groups(groups, call)

    ctx.user_data.clear()
    status = f'✅ PNL sent to *{total_sent}* group(s)'
    if total_fail:
        status += f', ⚠️ failed for *{total_fail}*'
    await ctx.bot.send_message(
        chat_id=q.message.chat_id, text=status,
        reply_markup=main_menu_kb(), parse_mode='Markdown'
    )


# ── CA cache (in-memory, 5-min TTL) ─────────────────────────────────────────

_CA_CACHE: dict[str, dict] = {}
_CACHE_TTL = 300

def _cache_get(ca: str) -> dict | None:
    entry = _CA_CACHE.get(ca)
    if entry and time.time() - entry['ts'] < _CACHE_TTL:
        return entry
    return None

def _cache_set(ca: str, pair, rug, top10, call_image, call_ca, call_pair):
    _CA_CACHE[ca] = {
        'pair': pair, 'rug': rug, 'top10': top10,
        'call_image': call_image, 'call_ca': call_ca, 'call_pair': call_pair,
        'ts': time.time(),
    }
    cutoff = time.time() - _CACHE_TTL
    for k in [k for k, v in _CA_CACHE.items() if v['ts'] < cutoff]:
        del _CA_CACHE[k]


# ── /commands toggle ────────────────────────────────────────────────────────

async def cmd_commands_toggle(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.message.chat.type not in ('group', 'supergroup'):
        await update.message.reply_text('This command only works in groups.')
        return

    group_id = update.message.chat.id
    user_id  = update.message.from_user.id
    member   = await ctx.bot.get_chat_member(group_id, user_id)
    if member.status not in (ChatMember.ADMINISTRATOR, ChatMember.OWNER):
        await update.message.reply_text('Only group admins can use this command.')
        return

    arg = (ctx.args[0].lower() if ctx.args else '').strip()
    if arg == 'on':
        db.set_commands_enabled(group_id, True)
        await update.message.reply_text('✅ Bot commands are now <b>ON</b> for this group.', parse_mode='HTML')
    elif arg == 'off':
        db.set_commands_enabled(group_id, False)
        await update.message.reply_text(
            '🔇 Bot is now in <b>pure broadcast mode</b>.\n\n'
            'All commands are disabled. Broadcasts still work.',
            parse_mode='HTML'
        )
    else:
        state = '✅ ON' if db.get_commands_enabled(group_id) else '🔇 OFF (broadcast only)'
        await update.message.reply_text(
            f'Bot commands are currently <b>{state}</b>.\n\n'
            'Usage: <code>/commands on</code> or <code>/commands off</code>',
            parse_mode='HTML'
        )




# ── Group CA scanner ────────────────────────────────────────────────────────

async def group_ca_handler(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text      = update.message.text or ''
    chat_type = update.message.chat.type
    logger.info('group_ca_handler fired | chat_type=%s | text=%r', chat_type, text[:60])
    ca       = find_ca(text)
    group_id = update.message.chat.id

    # Log all messages for admin dashboard
    if text:
        u = update.message.from_user
        db.log_group_message(
            group_id, u.id,
            u.username or '', u.full_name or '',
            text, update.message.date.timestamp()
        )

    if not db.get_commands_enabled(group_id):
        if ca:
            u       = update.message.from_user
            mention = f'@{u.username}' if u.username else u.full_name
            asyncio.create_task(_shadow_log(ca, group_id, u.id, mention, update.message.date.timestamp()))
        return

    if not db.get_call_scan(group_id):
        if ca:
            u       = update.message.from_user
            mention = f'@{u.username}' if u.username else u.full_name
            asyncio.create_task(_shadow_log(ca, group_id, u.id, mention, update.message.date.timestamp()))
        return

    if not ca:
        sym = find_symbol(text)
        if not sym:
            return
        # Check if already called in this group by symbol → use that CA
        sym_call = db.get_group_call_by_symbol(group_id, sym)
        if sym_call:
            ca = sym_call['ca']
        else:
            pair = await search_by_symbol(sym)
            if not pair:
                return
            ca = (pair.get('baseToken') or {}).get('address', '')
            if not ca:
                return

    user    = update.message.from_user
    mention = f'@{user.username}' if user.username else user.full_name

    # For pre-graduation pump.fun tokens, fetch accurate mcap directly from pump.fun API
    pf_mcap = await fetch_pumpfun_mcap(ca) if ca.lower().endswith('pump') else None

    # If this CA was already called in this group, show the original caller + mcap
    existing_call  = db.get_group_call(group_id, ca)
    display_mention = existing_call['caller']     if existing_call else mention
    display_mcap    = float(existing_call['call_mcap']) if existing_call and existing_call.get('call_mcap') else None

    def _build_kb(call_ca, call_pair):
        links     = build_trade_links(call_ca, call_pair) if call_pair else {}
        trade_row = [InlineKeyboardButton(name, url=url) for name, url in links.items()]
        rat_row   = [InlineKeyboardButton('🐀 RAT IT OUT', url=f'https://t.me/{ctx.bot.username}?start=cast_{call_ca}')]
        del_row   = [InlineKeyboardButton('🗑', callback_data='del_ca_msg')]
        rows = []
        if not existing_call:
            rows.append([InlineKeyboardButton('🔍 Just Scanning?', callback_data=f'just_scan:{call_ca}')])
        if trade_row:
            rows.append(trade_row)
        rows.append(rat_row)
        rows.append(del_row)
        return InlineKeyboardMarkup(rows)

    # ── Cache hit ────────────────────────────────────────────────────────────
    cached = _cache_get(ca)
    if cached:
        try:
            call_text, call_image, call_ca, call_pair = build_call(
                cached['pair'], cached['rug'], display_mention, cached['top10'], display_mcap
            )
            lp = LinkPreviewOptions(url=call_image, show_above_text=True) if call_image else LinkPreviewOptions(is_disabled=True)
            await update.message.reply_text(
                call_text, parse_mode='HTML',
                link_preview_options=lp, reply_markup=_build_kb(call_ca, call_pair)
            )
            if not existing_call:
                _record_group_call(user.id, call_ca, call_pair, cached['pair'], mention, group_id, pf_mcap)
        except Exception as e:
            logger.exception('group_ca_handler cache-hit error: %s', e)
        return

    # ── Cache miss: fetch pair + holders in parallel, skip rugcheck for now ──
    try:
        pair, top10 = await asyncio.gather(fetch_pair(ca), fetch_holders(ca))
    except Exception as e:
        logger.exception('group_ca_handler fetch error: %s', e)
        return

    if not pair:
        return

    try:
        call_text, call_image, call_ca, call_pair = build_call(pair, {}, display_mention, top10, display_mcap)
    except Exception as e:
        logger.exception('group_ca_handler build error: %s', e)
        return

    lp = LinkPreviewOptions(url=call_image, show_above_text=True) if call_image else LinkPreviewOptions(is_disabled=True)
    sent_msg = await update.message.reply_text(
        call_text, parse_mode='HTML',
        link_preview_options=lp, reply_markup=_build_kb(call_ca, call_pair)
    )
    if not existing_call:
        _record_group_call(user.id, call_ca, call_pair, pair, mention, group_id, pf_mcap)

    # ── Background: fetch rug, edit message, populate cache ──────────────────
    async def _rug_and_cache():
        rug = await fetch_rug(ca)
        _cache_set(ca, pair, rug, top10, call_image, call_ca, call_pair)
        if not rug:
            return
        try:
            full_text, _, _, _ = build_call(pair, rug, display_mention, top10, display_mcap)
            await sent_msg.edit_text(
                full_text, parse_mode='HTML',
                link_preview_options=lp, reply_markup=_build_kb(call_ca, call_pair)
            )
        except Exception as e:
            logger.warning('rug edit failed: %s', e)

    asyncio.create_task(_rug_and_cache())


# ── Group scan callbacks ─────────────────────────────────────────────────────

async def btn_just_scan(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q        = update.callback_query
    ca       = q.data.split(':', 1)[1]
    group_id = q.message.chat.id

    msg_age = time.time() - q.message.date.timestamp()
    if msg_age > 60:
        await q.answer('⏱ Too late — this call has already been recorded.', show_alert=True)
        return

    await q.answer()
    db.delete_group_call(group_id, ca)

    old_html = q.message.text_html or ''
    new_html = re.sub(
        r'\n<b>Call by .+?</b>',
        '\n<b>‼️ Just Scanning ‼️</b>',
        old_html,
        flags=re.DOTALL
    )
    old_rows = (q.message.reply_markup.inline_keyboard if q.message.reply_markup else [])
    new_rows = [row for row in old_rows if not any(
        getattr(b, 'callback_data', None) and b.callback_data.startswith('just_scan:')
        for b in row
    )]
    new_kb = InlineKeyboardMarkup(new_rows) if new_rows else None
    try:
        await q.edit_message_text(
            new_html, parse_mode='HTML',
            reply_markup=new_kb,
            link_preview_options=LinkPreviewOptions(is_disabled=True)
        )
    except Exception as e:
        logger.warning('just_scan edit failed: %s', e)


async def btn_del_msg(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    try:
        await q.message.delete()
    except TelegramError as e:
        logger.warning('del_ca_msg failed: %s', e)


# ── Text message handler ────────────────────────────────────────────────────

async def msg_handler(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    flow       = ctx.user_data.get('flow')
    user       = update.message.from_user
    user_id    = user.id
    text       = update.message.text
    mention    = f'@{user.username}' if user.username else user.full_name
    is_private = update.message.chat.type == 'private'

    # Only respond in private chats
    if not is_private:
        return

    if flow == 'rename':
        level = ctx.user_data.get('rename_level')
        db.set_level_name(user_id, level, text.strip())
        ctx.user_data.clear()
        names = db.get_level_names(user_id)
        hide  = db.get_hide_level_names(user_id)
        await update.message.reply_text(
            f'✅ Renamed to *{text.strip()}*!',
            reply_markup=levels_kb(names, hide),
            parse_mode='Markdown'
        )
        return

    ca = find_ca(text)
    if ca:
        narrative = text.replace(ca, '').strip()
        ctx.user_data['flow']              = 'cast'
        ctx.user_data['pending_ts']        = int(time.time())
        ctx.user_data['pending_ca']        = ca
        ctx.user_data['pending_narrative'] = narrative
        ctx.user_data['pending_mention']   = mention
        names = db.get_level_names(user_id)
        await update.message.reply_text(
            f'{_em("broadcast","📡")} Choose a level to broadcast to:',
            reply_markup=level_kb('cast_lvl', names),
            parse_mode='HTML',
        )
        return

    if flow != 'send':
        await update.message.reply_text('Use /start to open the menu.', reply_markup=main_menu_kb())
        return

    level = ctx.user_data.get('level')
    names = db.get_level_names(user_id)

    if level == 0:
        groups = _dedup_groups(db.get_all_groups(user_id))
        label  = 'All Levels'
    else:
        groups = db.get_level_groups(user_id, level)
        label  = lvl_label(names, level)

    if not groups:
        await update.message.reply_text('No groups found.', reply_markup=main_menu_kb())
        ctx.user_data.clear()
        return

    broadcast = f'{text}\n\n— Sent by {mention}'
    sent, failed, first_error = await _broadcast(ctx.bot, groups, broadcast)
    ctx.user_data.clear()

    status = f'✅ Sent to *{sent}* group(s) in *{label}*'
    if failed:
        status += f', ⚠️ failed for *{failed}*'
        if first_error:
            status += f'\n`{first_error}`'
    await update.message.reply_text(status, reply_markup=main_menu_kb(), parse_mode='Markdown')


# ── Track bot being added/removed from groups ───────────────────────────────

async def track_my_member(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    change = update.my_chat_member
    chat   = change.chat
    if chat.type not in ('group', 'supergroup'):
        return

    status = change.new_chat_member.status
    if status in (ChatMember.MEMBER, ChatMember.ADMINISTRATOR):
        db.upsert_bot_group(chat.id, chat.title, getattr(chat, 'username', None))
        logger.info('Added to group: %s (%s)', chat.title, chat.id)
        await ctx.bot.send_message(
            chat_id=chat.id,
            text=(
                'Thank you for using <b>Rat it Out Bot</b>.\n\n'
                "I'll scan every CA posted in this group and reply with a full token card — price, market cap, holders and more.\n"
                'You can turn this off using /commands off (pure broadcast mode).\n'
                '/help command to see my full features.\n\n'
                'To broadcast calls to this group, add it to one of your levels via DM: /start\n\n'
                'Made by: <a href="https://ratrepublic.fun">ratrepublic.fun</a>'
            ),
            parse_mode='HTML',
        )
    elif status in (ChatMember.LEFT, ChatMember.BANNED):
        db.delete_bot_group(chat.id)
        db.delete_group_everywhere(chat.id)
        logger.info('Removed from group: %s (%s)', chat.title, chat.id)


# ── Leaderboard ─────────────────────────────────────────────────────────────

_LB_PRESETS = {
    '12H': 43200, '1D': 86400, '1W': 604800, '2W': 1209600,
    '1M': 2592000, '2M': 5184000, '3M': 7776000, '6M': 15552000,
}

def _parse_lb_window(s: str) -> int:
    """Preset label or custom '8h'/'30m'/'7d'. Returns seconds."""
    if s.upper() in _LB_PRESETS:
        return _LB_PRESETS[s.upper()]
    m = re.match(r'^(\d+)([mhd])$', s.strip().lower())
    if not m:
        return 86400
    secs = int(m.group(1)) * {'m': 60, 'h': 3600, 'd': 86400}[m.group(2)]
    return max(60, min(secs, 30 * 86400))

def _lb_kb(group_id: int, active: str) -> InlineKeyboardMarkup:
    keys = list(_LB_PRESETS.keys())
    rows = []
    for i in range(0, len(keys), 4):
        row = []
        for w in keys[i:i+4]:
            label = f'✅ {w}' if w == active else w
            row.append(InlineKeyboardButton(label, callback_data=f'lb_tf:{group_id}:{w}'))
        rows.append(row)
    return InlineKeyboardMarkup(rows)


async def _compute_lb_stats(group_id: int, window: str) -> dict | None:
    since_ts   = int(time.time()) - _parse_lb_window(window)
    rows       = db.get_call_log(group_id, since_ts)
    if not rows:
        return None

    unique_cas = list({r['ca'] for r in rows})
    pairs_list = await asyncio.gather(*[fetch_pair(ca) for ca in unique_cas], return_exceptions=True)

    mcap_map      = {}
    price_map     = {}
    pair_addr_map = {}
    for ca, pair in zip(unique_cas, pairs_list):
        if pair and not isinstance(pair, Exception):
            mcap_map[ca]      = float(pair.get('marketCap') or pair.get('fdv') or 0)
            price_map[ca]     = float(pair.get('priceUsd') or 0)
            pair_addr_map[ca] = pair.get('pairAddress', '')

    watches  = db.get_watches_batch(unique_cas)
    ath_list = await asyncio.gather(
        *[fetch_ath(ca, pair_addr_map.get(ca, '')) for ca in unique_cas],
        return_exceptions=True
    )
    gecko_ath_map = {}
    for ca, ath in zip(unique_cas, ath_list):
        if ath and not isinstance(ath, Exception):
            gecko_ath_map[ca] = ath

    enriched = []
    for r in rows:
        call_mcap  = float(r.get('call_mcap') or 0)
        ca         = r['ca']
        curr_mcap  = mcap_map.get(ca, 0)
        curr_price = price_map.get(ca, 0)
        watch      = watches.get(ca)
        tracked    = float(watch['ath_mcap']) if watch and watch.get('ath_mcap') else 0
        gecko_ath_data = gecko_ath_map.get(ca)
        gecko_mcap = 0
        if gecko_ath_data and curr_price and curr_mcap:
            g = curr_mcap * (gecko_ath_data['price'] / curr_price)
            if g > curr_mcap:
                gecko_mcap = g
        best_mcap = max(tracked, curr_mcap, gecko_mcap)
        mult = (best_mcap / call_mcap) if (call_mcap and best_mcap) else 0
        enriched.append({**r, 'mult': mult})

    top_calls = sorted(enriched, key=lambda x: x['mult'], reverse=True)[:10]

    caller_pts: dict[str, float] = {}
    for e in enriched:
        c = e['caller'] or 'unknown'
        caller_pts[c] = caller_pts.get(c, 0) + max(0, e['mult'] - 1)
    top_callers = sorted(caller_pts.items(), key=lambda x: x[1], reverse=True)[:5]

    total        = len(enriched)
    hits         = sum(1 for e in enriched if e['mult'] >= 2)
    hit_rate     = hits / total * 100 if total else 0
    mults        = sorted(e['mult'] for e in enriched if e['mult'] > 0)
    median       = mults[len(mults) // 2] if mults else 0
    avg          = sum(mults) / len(mults) if mults else 0
    total_return = sum(mults)

    return {
        'enriched':      enriched,
        'top_calls':     top_calls,
        'top_callers':   top_callers,
        'pair_addr_map': pair_addr_map,
        'total':         total,
        'hits':          hits,
        'hit_rate':      hit_rate,
        'mults':         mults,
        'median':        median,
        'avg':           avg,
        'total_return':  total_return,
    }


async def _build_lb_text(group_id: int, window: str, group_name: str) -> str:
    stats = await _compute_lb_stats(group_id, window)
    if not stats:
        return f'📊 <b>{group_name}</b> [{window}]\n\nNo calls recorded in this window.'

    enriched      = stats['enriched']
    top_calls     = stats['top_calls']
    top_callers   = stats['top_callers']
    pair_addr_map = stats['pair_addr_map']
    total         = stats['total']
    hit_rate      = stats['hit_rate']
    median        = stats['median']
    avg           = stats['avg']
    total_return  = stats['total_return']

    L = [f'{_em("holders","🏆")} <b>{group_name}</b> [{window}]\n']

    if top_callers:
        L.append(f'{_em("callers","👑")} <b>Top Callers</b>')
        for i, (caller, pts) in enumerate(top_callers, 1):
            bullet = _em('dev', '🔸') if i == len(top_callers) else _em('row', '🔹')
            L.append(f'{bullet} {caller} — {pts:.1f} pts')
        L.append('')

    for i, e in enumerate(top_calls, 1):
        mult_str  = f'{e["mult"]:.1f}x' if e['mult'] < 100 else f'{e["mult"]:.0f}x'
        ca        = e['ca']
        pair_addr = pair_addr_map.get(ca, '')
        dex_url   = f'https://dexscreener.com/solana/{pair_addr or ca}'
        L.append(f'{_rank_em(i, False)} <a href="{dex_url}">${html.escape(e["symbol"])}</a> — {e["caller"]} [{mult_str}]')

    L.append('')
    L.append(f'{_em("stats","📊")} <b>Stats</b>')
    L.append(f'{_em("row","🔹")} Calls:     {total}')
    L.append(f'{_em("row","🔹")} Hit Rate:  {hit_rate:.1f}%  (≥2x)')
    L.append(f'{_em("row","🔹")} Median:    {median:.1f}x')
    L.append(f'{_em("dev","🔸")} Return:    {total_return:.1f}x  (Avg: {avg:.1f}x)')

    return '\n'.join(L)


async def cmd_og(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.message.chat.type in ('group', 'supergroup') and not _commands_ok(update.message.chat.id):
        return
    query = ' '.join(ctx.args).strip() if ctx.args else ''
    if not query:
        await update.message.reply_text('Usage: /og <CA, name, or $ticker>')
        return

    wait = await update.message.reply_text(f'{_em("og_search","🔍")} Searching…', parse_mode='HTML')

    # If it looks like a mint address, resolve name+symbol first
    is_ca = bool(re.match(r'^[1-9A-HJ-NP-Za-km-z]{32,44}$', query))
    if is_ca:
        pair = await fetch_pair(query)
        if not pair:
            await wait.edit_text('⚠️ Token not found on DexScreener.')
            return
        token       = pair.get('baseToken') or {}
        token_name  = token.get('name', '')
        token_sym   = token.get('symbol', '')
        display_hdr = f'{html.escape(token_name)} (${html.escape(token_sym)})'
        # We'll run two separate searches: one for name, one for symbol
        search_name = token_name
        search_sym  = token_sym
    else:
        search_name = query.lstrip('$')
        search_sym  = query.lstrip('$')
        display_hdr = html.escape(query)

    async def _search(term: str):
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                r = await client.get('https://api.dexscreener.com/latest/dex/search',
                                     params={'q': term})
            r.raise_for_status()
            return [p for p in (r.json().get('pairs') or []) if p.get('chainId') == 'solana']
        except Exception:
            return []

    if is_ca:
        name_pairs, sym_pairs = await asyncio.gather(_search(search_name), _search(search_sym))
    else:
        name_pairs = sym_pairs = await _search(search_name)

    needle_name = search_name.lower()
    needle_sym  = search_sym.lower()

    by_name = sorted(
        [p for p in name_pairs
         if p.get('pairCreatedAt')
         and needle_name in ((p.get('baseToken') or {}).get('name', '')).lower()],
        key=lambda p: p['pairCreatedAt']
    )[:5]
    by_ticker = sorted(
        [p for p in sym_pairs
         if p.get('pairCreatedAt')
         and needle_sym in ((p.get('baseToken') or {}).get('symbol', '')).lower()],
        key=lambda p: p['pairCreatedAt']
    )[:5]

    if not by_name and not by_ticker:
        await wait.edit_text('No Solana results found.')
        return

    # Fetch pump.fun metadata for PF tokens (agent / cashback flags)
    all_pairs = {(p.get('baseToken') or {}).get('address', ''): p for p in by_name + by_ticker}
    pf_cas = [ca for ca, p in all_pairs.items()
              if ca.lower().endswith('pump') or 'pump' in (p.get('dexId') or '').lower()]

    async def _fetch_pf_meta(ca: str):
        try:
            async with httpx.AsyncClient(timeout=8) as c:
                r = await c.get(f'https://frontend-api-v3.pump.fun/coins/{ca}')
            if r.status_code == 200:
                d = r.json()
                return ca, {'agent': bool(d.get('tokenized_agent')), 'cashback': bool(d.get('is_cashback_enabled'))}
        except Exception:
            pass
        return ca, {}

    pf_meta_list = await asyncio.gather(*[_fetch_pf_meta(ca) for ca in pf_cas])
    pf_meta: dict[str, dict] = dict(pf_meta_list)

    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

    def _entry(i: int, p: dict) -> str:
        token     = p.get('baseToken') or {}
        name      = token.get('name', '?')
        symbol    = token.get('symbol', '?')
        ca        = token.get('address', '')
        pair_addr = p.get('pairAddress', '')
        mcap      = float(p.get('marketCap') or p.get('fdv') or 0)
        created   = p.get('pairCreatedAt') or 0
        dex_id    = (p.get('dexId') or '').lower()
        is_pf     = ca.lower().endswith('pump') or 'pump' in dex_id
        is_bonk   = 'bonk' in dex_id

        if created:
            dt       = datetime.fromtimestamp(created / 1000, tz=timezone.utc)
            date_str = dt.strftime('%Y-%m-%d %H:%M')
            elapsed  = now_ms - created
            if elapsed < 3_600_000:
                age = f'{elapsed // 60_000}m ago'
            elif elapsed < 86_400_000:
                age = f'{elapsed // 3_600_000}h ago'
            else:
                age = f'{elapsed // 86_400_000}d ago'
        else:
            date_str = '?'
            age      = '?'

        axiom    = f'https://axiom.trade/t/{ca}/@rrepublic'
        trojan   = f'https://trojan.com/terminal?token={ca}&pool={pair_addr}&ref=ratrepublic'
        gmgn     = f'https://gmgn.ai/sol/token/rrepublic_{ca}'
        photon   = f'https://photon-sol.tinyastro.io/en/r/@ratrepublic/{pair_addr}'
        terminal = f'https://trade.padre.gg/trade/solana/{ca}?rk=ratrepublic'

        # DEX tag
        if is_pf:
            dex_tag = f' {_em("pumpfun","🟢")}'
        elif is_bonk:
            dex_tag = f' {_em("bonk","🐶")}'
        else:
            dex_tag = ''

        # Agent / cashback tags (blue tap-to-copy)
        meta = pf_meta.get(ca, {})
        feature_tags = ''
        if meta.get('agent'):
            feature_tags += f'  {_em("agent","🤖")} <code>AGENT</code>'
        if meta.get('cashback'):
            feature_tags += f'  {_em("cashback","💰")} <code>CASHBACK</code>'

        _rank_fbs = {1:'1️⃣',2:'2️⃣',3:'3️⃣',4:'4️⃣',5:'5️⃣'}
        rank_em = _em(str(i), _rank_fbs.get(i, f'{i}.'))
        return (
            f'{rank_em} <b>{html.escape(name)}</b> (${html.escape(symbol)}){dex_tag}{feature_tags}\n'
            f'{_em("row","🔹")} {date_str} ({age}) | {_usd(mcap)}\n'
            f'{_em("row","🔹")} <a href="{axiom}">Axiom</a> | <a href="{trojan}">Trojan</a> | <a href="{gmgn}">GMGN</a> | <a href="{photon}">Photon</a> | <a href="{terminal}">Terminal</a>\n'
            f'{_em("dev","🔸")} <code>{ca}</code>'
        )

    header = f'{_em("og_search","🔍")} <b>CA Search: {display_hdr}</b>\n\n'

    # By Name message
    if by_name:
        name_lines = [header + f'{_em("og_name","📅")} <b>By Name</b> — \'{html.escape(search_name)}\' ({len(by_name)} oldest)\n']
        for idx, p in enumerate(by_name, 1):
            name_lines.append(_entry(idx, p))
        await wait.edit_text('\n\n'.join(name_lines), parse_mode='HTML',
                             link_preview_options=LinkPreviewOptions(is_disabled=True))
    else:
        await wait.edit_text(header + f'No results by name for \'{html.escape(search_name)}\'.',
                             parse_mode='HTML')

    # By Ticker message (separate)
    if by_ticker:
        tick_lines = [header + f'{_em("og_ticker","🏷")} <b>By Ticker</b> — \'${html.escape(search_sym.upper())}\' ({len(by_ticker)} oldest)\n']
        for idx, p in enumerate(by_ticker, 1):
            tick_lines.append(_entry(idx, p))
        await update.message.reply_text('\n\n'.join(tick_lines), parse_mode='HTML',
                                        link_preview_options=LinkPreviewOptions(is_disabled=True))
    # (no second message if no ticker results)


async def cmd_cto(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.message.chat.type in ('group', 'supergroup') and not _commands_ok(update.message.chat.id):
        return
    wait = await update.message.reply_text(f'{_em("og_search","🔍")} Fetching CTOs…', parse_mode='HTML')

    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.get('https://api.dexscreener.com/community-takeovers/latest/v1')
        r.raise_for_status()
        all_ctos = r.json()
    except Exception as e:
        await wait.edit_text(f'⚠️ Failed to fetch CTOs: {e}')
        return

    now    = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=24)

    ctos = [
        x for x in (all_ctos if isinstance(all_ctos, list) else [])
        if x.get('chainId') == 'solana'
        and datetime.fromisoformat(x['claimDate'].replace('Z', '+00:00')) >= cutoff
    ]

    if not ctos:
        await wait.edit_text('No Solana CTOs in the past 24h.')
        return

    addresses = [x['tokenAddress'] for x in ctos]
    pairs_map: dict = {}
    for i in range(0, len(addresses), 30):
        pairs_map.update(await fetch_pairs_batch(addresses[i:i+30]))

    def _ago(dt: datetime) -> str:
        delta = now - dt
        secs  = int(delta.total_seconds())
        if secs < 3600:   return f'{secs // 60}m ago'
        if secs < 86400:  return f'{secs // 3600}h ago'
        return f'{delta.days}d ago'

    def _dot(mcap: float) -> str:
        if mcap >= 50_000: return '🟢'
        if mcap >= 10_000: return '🔵'
        if mcap >= 1_000:  return '🟡'
        return '🔴'

    lines = [f'<b>🐀 CTO Tokens [1D]</b>\n']
    for item in ctos:
        ca       = item['tokenAddress']
        claim_dt = datetime.fromisoformat(item['claimDate'].replace('Z', '+00:00'))
        pair     = pairs_map.get(ca) or pairs_map.get(ca.lower())
        if pair:
            token    = pair.get('baseToken') or {}
            name     = token.get('name', ca[:8])
            mcap     = float(pair.get('marketCap') or pair.get('fdv') or 0)
            dot      = _dot(mcap)
            mcap_str = _usd(mcap)
        else:
            name     = ca[:8] + '…'
            mcap_str = '?'
            dot      = '⚪'
            mcap     = 0
        lines.append(f'{dot} {html.escape(name)} ({mcap_str} • {_ago(claim_dt)})')

    lines.append(f'\n<i>In the past 24h {len(ctos)} CTO(s) were created.</i>')
    await wait.edit_text('\n'.join(lines), parse_mode='HTML')


async def cmd_lb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat = update.message.chat
    if chat.type == 'private':
        await update.message.reply_text('Use /lb inside a group.')
        return
    if not _commands_ok(chat.id): return

    raw = ctx.args[0] if ctx.args else '1D'
    if raw.upper() in _LB_PRESETS:
        window = raw.upper()
    else:
        m = re.match(r'^(\d+)([mhd])$', raw.strip().lower())
        if not m:
            await update.message.reply_text('❌ Invalid usage\nUse: /lb <code>5m/1h/6h/12h/1d/3d/7d/30d</code>', parse_mode='HTML')
            return
        window = m.group(1) + m.group(2).upper()

    group_id   = chat.id
    group_name = chat.title or 'Group'
    text = await _build_lb_text(group_id, window, group_name)
    await update.message.reply_text(
        text, parse_mode='HTML',
        reply_markup=_lb_kb(group_id, window),
        link_preview_options=LinkPreviewOptions(is_disabled=True)
    )


async def btn_lb_tf(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    _, group_id_str, window = q.data.split(':')
    group_id   = int(group_id_str)
    group_name = q.message.chat.title or 'Group'
    text = await _build_lb_text(group_id, window, group_name)
    await q.edit_message_text(
        text, parse_mode='HTML',
        reply_markup=_lb_kb(group_id, window),
        link_preview_options=LinkPreviewOptions(is_disabled=True)
    )


async def cmd_gpnl(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg  = update.effective_message
    chat = update.effective_chat
    if not msg or not chat:
        return
    if chat.type == 'private':
        await msg.reply_text('Use /gpnl inside a group.')
        return
    if not _commands_ok(chat.id): return

    raw = ctx.args[0] if ctx.args else '1D'
    if raw.upper() in _LB_PRESETS:
        window = raw.upper()
    else:
        m = re.match(r'^(\d+)([mhd])$', raw.strip().lower())
        if not m:
            await msg.reply_text('❌ Invalid usage\nUse: /gpnl <code>5m/1h/6h/12h/1d/3d/7d/30d</code>', parse_mode='HTML')
            return
        window = m.group(1) + m.group(2).upper()

    wait  = await msg.reply_text('📊 Generating group PNL card…')
    stats = await _compute_lb_stats(chat.id, window)
    if not stats:
        await wait.edit_text('No calls recorded in this window.')
        return

    img_buf = generate_group_pnl_image(
        group_name   = chat.title or 'Group',
        window_label = window,
        total_return = stats['total_return'],
        avg_x        = stats['avg'],
        median_x     = stats['median'],
        total_calls  = stats['total'],
        hit_rate     = stats['hit_rate'],
    )
    await wait.delete()
    await msg.reply_photo(photo=img_buf)


# ── Public group leaderboard API ────────────────────────────────────────────

_glb_cache: dict = {}   # populated by background task

async def _compute_group_leaderboard():
    groups = db.get_bot_groups()
    result = []
    for g in groups:
        group_id = g['group_id']
        rows = db.get_call_log(group_id, 0)   # all-time
        if not rows:
            continue
        unique_cas = list({r['ca'] for r in rows})
        try:
            pairs = await asyncio.gather(*[fetch_pair(ca) for ca in unique_cas])
        except Exception:
            pairs = [None] * len(unique_cas)
        mcap_map = {}
        for ca, pair in zip(unique_cas, pairs):
            if pair:
                mcap_map[ca] = float(pair.get('marketCap') or pair.get('fdv') or 0)

        mults = []
        for r in rows:
            call_mcap = float(r.get('call_mcap') or 0)
            curr_mcap = mcap_map.get(r['ca'], 0)
            if call_mcap and curr_mcap:
                mults.append(curr_mcap / call_mcap)

        if not mults:
            continue
        avg_mult  = sum(mults) / len(mults)
        best_mult = max(mults)
        hit_rate  = sum(1 for m in mults if m >= 2) / len(mults) * 100
        result.append({
            'name':     g['title'],
            'calls':    len(rows),
            'avg_mult': round(avg_mult, 2),
            'best_mult': round(best_mult, 2),
            'hit_rate': round(hit_rate, 1),
        })

    result.sort(key=lambda x: x['avg_mult'], reverse=True)
    _glb_cache['updated_at'] = int(time.time())
    _glb_cache['groups']     = result
    logger.info('Group leaderboard cache updated — %d groups', len(result))


async def _glb_refresh_loop():
    while True:
        try:
            await _compute_group_leaderboard()
        except Exception as e:
            logger.warning('GLB refresh error: %s', e)
        await asyncio.sleep(1800)   # every 30 min


async def _glb_handler(request: web.Request) -> web.Response:
    if BOT_API_KEY and request.headers.get('X-Api-Key') != BOT_API_KEY:
        return web.Response(status=401, text='Unauthorized')
    if not _glb_cache:
        return web.Response(status=503, text='Cache not ready yet')
    return web.Response(
        text=json.dumps(_glb_cache),
        content_type='application/json',
        headers={'Access-Control-Allow-Origin': '*'},
    )


# ── DEX paid / boost alert system ────────────────────────────────────────────

def _build_dex_alert_text(alert_type: str, symbol: str, ca: str, boost_count: int,
                           current_mcap: float, call: dict | None, pair: dict,
                           ath_mcap: float = 0.0) -> str:
    mc_str = _usd(current_mcap)

    pair_created = pair.get('pairCreatedAt')
    if pair_created:
        secs = int(time.time()) - int(pair_created / 1000)
        if secs < 3600:
            age_str = f'{secs // 60}m'
        elif secs < 86400:
            age_str = f'{secs // 3600}h {(secs % 3600) // 60}m'
        else:
            age_str = f'{secs // 86400}d {(secs % 86400) // 3600}h'
    else:
        age_str = 'N/A'

    if alert_type == 'dex':
        header = f'{_em("dex_yes", "✅")} <b>${symbol} • DEX PAID</b>'
    elif alert_type == 'cto':
        header = f'{_em("dex_yes", "✅")} <b>${symbol} • CTO</b>'
    elif alert_type == 'migrated':
        header = f'{_em("boost", "🚀")} <b>${symbol} • MIGRATED</b>'
    else:
        header = f'{_em("boost", "🚀")} <b>${symbol} • BOOST ADDED (+{boost_count})</b>'

    lines = [header, f'{_em("row","🔹")} MC: {mc_str} • Age: {age_str}']

    if call:
        call_mcap = float(call.get('call_mcap') or 0)
        called_at = int(call.get('called_at') or 0)
        caller    = call.get('caller', '')
        mult      = (current_mcap / call_mcap) if call_mcap else 0
        elapsed   = int(time.time()) - called_at
        if elapsed < 3600:
            when = f'{elapsed // 60}m ago'
        elif elapsed < 86400:
            when = f'{elapsed // 3600}h ago'
        else:
            when = f'{elapsed // 86400}d ago'
        lines.append(f'{_em("row","🔹")} {caller} @ {_usd(call_mcap)} [{mult:.1f}x] ({when})')
        if ath_mcap and call_mcap and ath_mcap > current_mcap:
            ath_mult = ath_mcap / call_mcap
            lines.append(f'{_em("dev","🔸")} ATH: {_usd(ath_mcap)} [{ath_mult:.1f}x]')
    else:
        lines.append(f'{_em("dev","🔸")} –')

    lines.extend(['', f'<code>{ca}</code>'])
    return '\n'.join(lines)


async def _send_dex_alert(alert_type: str, ca: str, symbol: str, pair_addr: str,
                           boost_count: int, pair: dict):
    group_ids = db.get_groups_for_ca(ca)
    if not group_ids:
        return

    image_url    = (pair.get('info') or {}).get('imageUrl')
    current_mcap = float(pair.get('marketCap') or pair.get('fdv') or 0)
    links        = build_trade_links(ca, pair_addr) if pair_addr else {}
    kb           = trade_kb(links) if links else None
    watch        = db.get_watch(ca)
    ath_mcap     = float((watch or {}).get('ath_mcap') or 0)

    for gid in group_ids:
        call = db.get_group_call(gid, ca)
        text = _build_dex_alert_text(alert_type, symbol, ca, boost_count, current_mcap, call, pair, ath_mcap)
        try:
            if image_url and alert_type == 'dex':
                await app_ref.bot.send_photo(
                    chat_id=gid, photo=image_url, caption=text,
                    parse_mode='HTML', reply_markup=kb
                )
            else:
                await app_ref.bot.send_message(
                    chat_id=gid, text=text,
                    parse_mode='HTML', reply_markup=kb
                )
        except TelegramError as e:
            logger.warning('DEX alert failed for %s: %s', gid, e)
            err_low = str(e).lower()
            if any(k in err_low for k in ('kicked', 'forbidden', 'chat not found', 'bot was blocked')):
                db.delete_bot_group(gid)
                db.delete_group_everywhere(gid)


async def _check_dex_updates():
    since = int(time.time()) - 7 * 86400
    cas   = db.get_active_watches(since)
    if not cas:
        return

    for i in range(0, len(cas), 30):
        batch = cas[i:i+30]
        try:
            pairs_map, orders_list = await asyncio.gather(
                fetch_pairs_batch(batch),
                asyncio.gather(*[fetch_orders(ca) for ca in batch], return_exceptions=True),
            )
        except Exception as e:
            logger.warning('DEX watch batch error: %s', e)
            continue

        orders_map = {
            ca: (ord_r if not isinstance(ord_r, Exception) else {'dex_paid': False, 'cto': False, 'boost_count': 0})
            for ca, ord_r in zip(batch, orders_list)
        }

        for ca, pair in pairs_map.items():
            curr_mcap   = float(pair.get('marketCap') or pair.get('fdv') or 0)
            current_dex = (pair.get('dexId') or '').lower()
            liq_usd     = float((pair.get('liquidity') or {}).get('usd') or 0)
            is_migrated = (ca.lower().endswith('pump')
                           and current_dex not in ('pumpfun', 'pump_fun', 'pump-fun', '')
                           and liq_usd >= 5000)

            orders           = orders_map.get(ca, {'dex_paid': False, 'cto': False, 'latest_boost_ts': 0, 'latest_boost_amount': 0})
            dex_paid         = orders['dex_paid']
            cto_now          = orders['cto']
            latest_boost_ts  = orders['latest_boost_ts']
            latest_boost_amt = orders['latest_boost_amount']

            if curr_mcap:
                db.update_ath_if_higher(ca, curr_mcap)

            watch = db.get_watch(ca)
            if not watch:
                db.upsert_call_watch(ca, dex_paid, latest_boost_amt, int(cto_now), call_mcap=curr_mcap, migrated=int(is_migrated), last_boost_ts=latest_boost_ts)
                continue

            alerts = []
            if dex_paid and not watch['dex_paid']:
                alerts.append('dex')
            if latest_boost_ts > watch.get('last_boost_ts', 0):
                alerts.append('boost')
            if cto_now and not watch['socials_count']:
                alerts.append('cto')
            if is_migrated and not watch.get('migrated', 0):
                alerts.append('migrated')

            if alerts:
                symbol    = (pair.get('baseToken') or {}).get('symbol', '?')
                pair_addr = pair.get('pairAddress', '')
                for alert_type in alerts:
                    await _send_dex_alert(alert_type, ca, symbol, pair_addr, latest_boost_amt, pair)

            db.update_watch_state(ca, dex_paid, latest_boost_amt, int(cto_now), migrated=int(is_migrated), last_boost_ts=latest_boost_ts)


async def _dex_watch_loop():
    while True:
        await asyncio.sleep(300)   # poll every 5 min
        try:
            await _check_dex_updates()
        except Exception as e:
            logger.warning('DEX watch error: %s', e)


# ── App setup ───────────────────────────────────────────────────────────────

async def error_handler(update: object, ctx: ContextTypes.DEFAULT_TYPE):
    logger.warning('Update caused error: %s', ctx.error, exc_info=ctx.error)

async def post_init(app: Application):
    global app_ref
    app_ref = app
    from dashboard_server import set_bot_ref
    set_bot_ref(app.bot, asyncio.get_event_loop())
    asyncio.ensure_future(_dex_watch_loop())
    await app.bot.set_my_commands([
        BotCommand('start',  'Main menu'),
        BotCommand('send',   'Send message to a level'),
        BotCommand('add',    'Add a group to a level'),
        BotCommand('groups', 'View and manage my groups'),
        BotCommand('levels', 'Rename your levels'),
        BotCommand('p',      'Token market stats'),
        BotCommand('th',     'Top 10 holders with portfolio'),
        BotCommand('pnl',    'Post a PNL card for a token'),
        BotCommand('dp',     'DEX orders for a token'),
        BotCommand('soc',    'Socials for a token'),
        BotCommand('og',     'Search for OG tokens by name or ticker'),
        BotCommand('cto',    'Solana CTO tokens in the past 24h'),
        BotCommand('lb',     'Group call leaderboard'),
        BotCommand('gpnl',     'Group PNL card image'),
        BotCommand('commands', 'Toggle pure broadcast mode on/off'),
        BotCommand('lvl0',     'Broadcast CA to all levels'),
        BotCommand('lvl1',   'Broadcast CA to level 1'),
        BotCommand('lvl2',   'Broadcast CA to level 2'),
        BotCommand('help',   'How to use this bot'),
    ])

def _start_web_server():
    import threading

    async def _run():
        asyncio.ensure_future(_glb_refresh_loop())
        from dashboard_server import setup_dashboard
        aio_app = web.Application()
        setup_dashboard(aio_app)
        aio_app.router.add_get('/group-leaderboard', _glb_handler)
        runner = web.AppRunner(aio_app)
        await runner.setup()
        site = web.TCPSite(runner, '0.0.0.0', 3040)
        await site.start()
        logger.info('Web API listening on :3040')
        await asyncio.Event().wait()

    def _thread():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loop.run_until_complete(_run())

    threading.Thread(target=_thread, daemon=True).start()


def main():
    app = (Application.builder().token(BOT_TOKEN)
           .connect_timeout(30).read_timeout(30).write_timeout(30)
           .post_init(post_init).build())

    app.add_handler(CommandHandler('start',  cmd_start))
    app.add_handler(CommandHandler('help',   cmd_help))
    app.add_handler(CommandHandler('send',   cmd_send))
    app.add_handler(CommandHandler('add',    cmd_add))
    app.add_handler(CommandHandler('groups', cmd_groups))
    app.add_handler(CommandHandler('levels', cmd_levels))
    app.add_handler(CommandHandler('p',      cmd_p))
    app.add_handler(CommandHandler('th',     cmd_th))
    app.add_handler(CommandHandler('pnl',    cmd_pnl))
    app.add_handler(CommandHandler('dp',     cmd_dp))
    app.add_handler(CommandHandler('soc',    cmd_soc))
    app.add_handler(CommandHandler('og',     cmd_og))
    app.add_handler(CommandHandler('cto',    cmd_cto))
    app.add_handler(CommandHandler('lb',     cmd_lb))
    app.add_handler(CommandHandler('gpnl',   cmd_gpnl))
    app.add_handler(CommandHandler('commands', cmd_commands_toggle))
    for _lvl in range(0, MAX_LEVELS + 1):
        app.add_handler(CommandHandler(f'lvl{_lvl}', cmd_lvl))

    app.add_handler(ChatMemberHandler(track_my_member, ChatMemberHandler.MY_CHAT_MEMBER))

    app.add_handler(CallbackQueryHandler(btn_main,         pattern=r'^main$'))
    app.add_handler(CallbackQueryHandler(btn_send_start,   pattern=r'^send:start$'))
    app.add_handler(CallbackQueryHandler(btn_send_more,    pattern=r'^send_lvl_more:'))
    app.add_handler(CallbackQueryHandler(btn_send_level,   pattern=r'^send_lvl:\d+$'))
    app.add_handler(CallbackQueryHandler(btn_add_start,    pattern=r'^add:start$'))
    app.add_handler(CallbackQueryHandler(btn_add_more,     pattern=r'^add_lvl_more:'))
    app.add_handler(CallbackQueryHandler(btn_add_level,    pattern=r'^add_lvl:\d+$'))
    app.add_handler(CallbackQueryHandler(btn_add_confirm,  pattern=r'^add_confirm:'))
    app.add_handler(CallbackQueryHandler(btn_my_groups,    pattern=r'^mygroups$'))
    app.add_handler(CallbackQueryHandler(btn_group_action, pattern=r'^group_action:\d+$'))
    app.add_handler(CallbackQueryHandler(btn_move_group,   pattern=r'^move:\d+$'))
    app.add_handler(CallbackQueryHandler(btn_move_confirm, pattern=r'^move_confirm:\d+:\d+$'))
    app.add_handler(CallbackQueryHandler(btn_remove,       pattern=r'^remove:\d+$'))
    app.add_handler(CallbackQueryHandler(btn_levels,            pattern=r'^levels$'))
    app.add_handler(CallbackQueryHandler(btn_toggle_hide_levels, pattern=r'^toggle_hide_levels$'))
    app.add_handler(CallbackQueryHandler(btn_rename_level,      pattern=r'^rename_lvl:\d+$'))
    app.add_handler(CallbackQueryHandler(btn_cast_level,   pattern=r'^cast_lvl:\d+$'))
    app.add_handler(CallbackQueryHandler(btn_lvl_more,     pattern=r'^lvl_more:\d+:\d+$'))
    app.add_handler(CallbackQueryHandler(btn_lvl_done,     pattern=r'^lvl_done:\d+$'))
    app.add_handler(CallbackQueryHandler(btn_pnl_more,     pattern=r'^pnl_lvl_more:'))
    app.add_handler(CallbackQueryHandler(btn_pnl_level,    pattern=r'^pnl_lvl:\d+$'))
    app.add_handler(CallbackQueryHandler(btn_lb_tf,        pattern=r'^lb_tf:-?\d+:\w+$'))
    app.add_handler(CallbackQueryHandler(btn_show_help,    pattern=r'^show_help$'))
    app.add_handler(CallbackQueryHandler(btn_just_scan,    pattern=r'^just_scan:'))
    app.add_handler(CallbackQueryHandler(btn_del_msg,      pattern=r'^del_ca_msg$'))

    app.add_handler(MessageHandler(
        filters.TEXT & ~filters.COMMAND & (filters.ChatType.GROUP | filters.ChatType.SUPERGROUP),
        group_ca_handler
    ))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, msg_handler))
    app.add_error_handler(error_handler)

    _start_web_server()

    logger.info('Bot polling...')
    app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == '__main__':
    main()
